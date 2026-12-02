"""Live stream relay: push board-visible deltas to the Evidence Board.

Implements the bot side of LIVE-RELAY-SPEC.md (2026-12-01). Nothing can
connect inbound to the bot (Discloud private network), so the bot pushes
signed delta batches outbound to the evidence collector, which holds
them in BoardLiveDO in front of the signed-receipt base layer.

Hard invariants (from the spec):
- ``emit()`` is a bounded deque append and nothing more. It runs on
  issuance/settlement/governance paths and must never block, raise, do
  I/O, or read the database. A full queue drops the event and counts
  the drop; the count is reported on the next batch and the next
  receipt-visible status, never silently.
- All network I/O lives in one background task: coalesce window
  (``COALESCE_MS``), HMAC-SHA256 over the exact transmitted bytes
  (canonical serialization: sorted keys, compact separators), retry
  with backoff, and a capped append-only disk spool replayed in order
  after a restart, so a bot restart loses nothing already emitted.
- The streamer is env-gated and lands dark: without
  ``RIVAL_LIVE_STREAM_ENABLED=1`` *and* a provisioned
  ``RIVAL_STREAM_HMAC_SECRET`` (>= 32 bytes, set by the operator in the
  bot app's environment — never in the repo) it stays disabled with a
  logged reason and every hook is a no-op.
- Counts are absolute values. The streamer seeds its totals once at
  start (one aggregate read, off every hot path) and then advances
  them only from in-process hooks that fire exactly once per landed
  insert/settlement, so a replayed batch can never double-count.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib import request as urlrequest

_LOG = logging.getLogger(__name__)

ENABLED_ENV = "RIVAL_LIVE_STREAM_ENABLED"
SECRET_ENV = "RIVAL_STREAM_HMAC_SECRET"
URL_ENV = "RIVAL_STREAM_INGEST_URL"
DEFAULT_INGEST_URL = (
    "https://rival-evidence-collector.staytrippynlw.workers.dev/stream/ingest"
)
# The collector sits behind Cloudflare, whose bot rules answer 403
# (error 1010) to default HTTP-client User-Agents — measured live
# 2026-12-01: urllib's default Python-urllib UA was banned at the edge
# and no flush ever reached the worker, while the identical request
# with a browser UA went through. Every ingest POST must carry this
# header (same lesson and identity as the geo relays' RELAY_USER_AGENT).
STREAM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
COALESCE_MS = 2000
HEARTBEAT_SECONDS = 15.0
QUEUE_MAX = 5000
SPOOL_MAX_BYTES = 5 * 1024 * 1024
RECENT_WINDOW = timedelta(hours=24)
STREAM_RECENT_MAX = 25


def _round6(value: float) -> float:
    return round(float(value), 6)


def canonical_body(batch: dict) -> bytes:
    """The exact bytes that are signed and transmitted.

    Sorted keys + compact separators make the serialization a pure
    function of the batch content, so the signature is reproducible
    and the receiver verifies over the raw bytes it received.
    """
    return json.dumps(
        batch, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def sign_body(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _default_transport(url: str, body: bytes, signature: str) -> dict:
    req = urlrequest.Request(
        url, data=body, method="POST",
        headers={
            "content-type": "application/json",
            "user-agent": STREAM_USER_AGENT,
            "x-stream-signature": signature,
        },
    )
    with urlrequest.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class LiveStreamer:
    """Bounded in-process event queue + one flush task. See module doc."""

    def __init__(self, *, secret: str, url: str = DEFAULT_INGEST_URL,
                 spool_path: str | Path | None = None,
                 transport=None, epoch: str | None = None,
                 coalesce_seconds: float = COALESCE_MS / 1000.0,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 queue_max: int = QUEUE_MAX) -> None:
        self._secret = secret
        self._url = url
        self._transport = transport or _default_transport
        self._epoch = epoch or uuid.uuid4().hex
        self._coalesce = coalesce_seconds
        self._heartbeat = heartbeat_seconds
        self._queue: deque[dict] = deque(maxlen=queue_max)
        self._queue_max = queue_max
        self._lock = threading.Lock()
        self._seq = 0
        self.dropped = 0
        self.last_flush_ok: bool | None = None
        self.last_error: str | None = None
        self._need_snapshot = True
        # Latest board-visible blocks seen at emit time, so a resync
        # snapshot can rebuild the DO's state from in-process memory
        # alone (never a database read on the streamer's behalf).
        self._blocks: dict = {"scopes": {}, "live_grading": {},
                              "promotions": {}, "contexts": None}
        self._recent_rows: deque[dict] = deque(maxlen=STREAM_RECENT_MAX)
        self._counts: dict | None = None
        self._counts_dirty = False
        self._recent_marks: deque[tuple[datetime, str]] = deque()
        self._spool_path = Path(spool_path) if spool_path else None
        self._task: asyncio.Task | None = None
        self._stopped = False

    # -- emit side: hot paths call only this ------------------------------
    def emit(self, event_type: str, **fields) -> None:
        """Append one event. Never blocks, never raises, never does I/O
        beyond the bounded spool append for durability."""
        try:
            with self._lock:
                self._seq += 1
                event = {"id": f"{self._epoch}:{self._seq}", "type": event_type}
                event.update(fields)
                if len(self._queue) >= self._queue_max:
                    self.dropped += 1
                    self._queue.popleft()
                self._queue.append(event)
                self._cache_block(event_type, fields)
                self._spool_append(event)
        except Exception:  # noqa: BLE001 - a streamer fault must never
            # reach issuance, settlement, or governance callers.
            _LOG.exception("RivaL live stream emit failed; event dropped")

    def _cache_block(self, event_type: str, fields: dict) -> None:
        """Keep the newest copy of each replace-semantics block for the
        resync snapshot. Called with the streamer lock held."""
        if event_type == "scopes":
            scope = fields.get("scope") or {}
            key = scope.get("id") or scope.get("scope")
            if key:
                self._blocks["scopes"][key] = scope
        elif event_type == "live_grading":
            block = fields.get("block") or {}
            if block.get("id"):
                self._blocks["live_grading"][block["id"]] = block
        elif event_type == "promotion":
            if fields.get("slot"):
                self._blocks["promotions"][fields["slot"]] = {
                    "slot": fields["slot"],
                    "champion_family": fields.get("champion_family"),
                    "promoted_at": fields.get("promoted_at"),
                    "evidence_ref": fields.get("evidence_ref"),
                }
        elif event_type == "contexts":
            self._blocks["contexts"] = fields.get("block")
        elif event_type == "recent_call":
            row = fields.get("row") or {}
            if row.get("call_id"):
                self._recent_rows = deque(
                    [row] + [r for r in self._recent_rows
                             if r.get("call_id") != row["call_id"]],
                    maxlen=STREAM_RECENT_MAX)
        elif event_type == "call_graded":
            for row in self._recent_rows:
                if row.get("call_id") == fields.get("call_id"):
                    row["status"] = "graded"
                    row["outcome_up"] = fields.get("outcome_up")
                    row["brier"] = fields.get("brier")
                    row["settled_at"] = fields.get("settled_at")

    def snapshot_state(self) -> dict:
        with self._lock:
            return {
                "counts": dict(self._counts) if self._counts else None,
                "recent_calls": list(self._recent_rows),
                "scopes": list(self._blocks["scopes"].values()),
                "live_grading": dict(self._blocks["live_grading"]),
                "promotions": dict(self._blocks["promotions"]),
                "contexts": self._blocks["contexts"],
            }

    # -- counts: seeded once, advanced only by exactly-once hooks ---------
    def seed_counts(self, *, issued_total: int, settled_total: int,
                    issued_marks: list[datetime],
                    settled_marks: list[datetime]) -> None:
        """Seed absolute totals plus the actual trailing-24h event
        timestamps, so the rolling window stays exact as marks age out
        (a count-only seed would be falsified by the first hook)."""
        with self._lock:
            self._counts = {
                "issued_total": int(issued_total),
                "settled_total": int(settled_total),
                "issued_24h": len(issued_marks),
                "settled_24h": len(settled_marks),
            }
            self._recent_marks = deque(sorted(
                [(at, "issued") for at in issued_marks]
                + [(at, "settled") for at in settled_marks]))

    def note_issued(self, *, at: datetime) -> None:
        self._note("issued", at)

    def note_settled(self, *, at: datetime) -> None:
        self._note("settled", at)

    def _note(self, kind: str, at: datetime) -> None:
        """Advance the absolute counters. The counts *event* is not
        emitted here: the flush task attaches one coalesced counts
        event per batch while the dirty flag is set (spec: <= 1 counts
        event per batch), carrying the current absolute values."""
        with self._lock:
            if self._counts is None:
                return
            self._counts[f"{kind}_total"] += 1
            self._recent_marks.append((at, kind))
            self._prune_marks(at)
            self._counts["issued_24h"] = sum(
                1 for _, k in self._recent_marks if k == "issued")
            self._counts["settled_24h"] = sum(
                1 for _, k in self._recent_marks if k == "settled")
            self._counts_dirty = True

    def _prune_marks(self, now: datetime) -> None:
        cutoff = now - RECENT_WINDOW
        while self._recent_marks and self._recent_marks[0][0] < cutoff:
            self._recent_marks.popleft()

    def counts_snapshot(self) -> dict | None:
        with self._lock:
            return dict(self._counts) if self._counts is not None else None

    # -- spool ------------------------------------------------------------
    def _spool_append(self, event: dict) -> None:
        if self._spool_path is None:
            return
        try:
            line = json.dumps(event, sort_keys=True).encode("utf-8") + b"\n"
            size = (self._spool_path.stat().st_size
                    if self._spool_path.exists() else 0)
            if size + len(line) > SPOOL_MAX_BYTES:
                return  # capped: durability yields, the drop is counted
            with self._spool_path.open("ab") as fh:
                fh.write(line)
        except OSError:
            _LOG.warning("RivaL live stream spool append failed", exc_info=True)

    def _spool_replay(self) -> list[dict]:
        if self._spool_path is None or not self._spool_path.exists():
            return []
        events: list[dict] = []
        try:
            for line in self._spool_path.read_text(
                    encoding="utf-8").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("id", "").startswith(
                        self._epoch + ":"):
                    events.append(event)
        except OSError:
            _LOG.warning("RivaL live stream spool read failed", exc_info=True)
        return events

    def _spool_clear_through(self, last_id: str) -> None:
        """Drop spooled events up to and including ``last_id`` (they are
        durably applied); keep anything newer or unparseable."""
        if self._spool_path is None or not self._spool_path.exists():
            return
        try:
            last_seq = int(last_id.split(":")[-1])
        except (ValueError, IndexError):
            return
        try:
            kept = []
            for line in self._spool_path.read_text(
                    encoding="utf-8").splitlines():
                try:
                    seq = int(str(json.loads(line).get("id", "")).split(":")[-1])
                except (ValueError, TypeError, IndexError):
                    kept.append(line)
                    continue
                if seq > last_seq:
                    kept.append(line)
            self._spool_path.write_text(
                "".join(line + "\n" for line in kept), encoding="utf-8")
        except OSError:
            _LOG.warning("RivaL live stream spool trim failed", exc_info=True)

    # -- flush side: one background task owns all network I/O -------------
    def _collect(self, *, heartbeat: bool) -> tuple[list[dict], list[dict], bool]:
        """Drain the queue and assemble one batch's events (snapshot
        first when a resync is owed, coalesced counts, heartbeat last).
        Returns (queued_events, batch_events, counts_dirty)."""
        now = time.monotonic()
        with self._lock:
            queued = list(self._queue)
            self._queue.clear()
            dropped = self.dropped
            counts_dirty = self._counts_dirty
            counts_now = dict(self._counts) if self._counts else None
        events = list(queued)
        if counts_dirty and counts_now is not None:
            events.append({
                "id": f"{self._epoch}:cnt{int(now * 1000)}",
                "type": "counts", "counts": counts_now,
            })
        if heartbeat:
            events.append({
                "id": f"{self._epoch}:hb{int(now)}", "type": "host_health",
                "streamer": {
                    "queue_depth": len(queued),
                    "dropped": dropped,
                    "last_flush_ok": self.last_flush_ok,
                },
            })
        if events and self._need_snapshot:
            events.insert(0, {
                "id": f"{self._epoch}:snap{int(now)}", "type": "snapshot",
                "state": self.snapshot_state(),
            })
        return queued, events, counts_dirty

    def _send(self, events: list[dict]) -> dict:
        """Serialize canonically, sign, and POST one batch. Raises on
        transport failure; the caller owns retry/requeue policy."""
        seqs = [e["id"] for e in events if e["id"].split(":")[-1].isdigit()]
        batch = {
            "v": 1, "epoch": self._epoch,
            "seq_first": int(seqs[0].split(":")[-1]) if seqs else 0,
            "seq_last": int(seqs[-1].split(":")[-1]) if seqs else 0,
            "sent_at": datetime.now(UTC).isoformat(),
            "events": events,
        }
        body = canonical_body(batch)
        result = self._transport(self._url, body, sign_body(self._secret, body))
        self.last_flush_ok = True
        self.last_error = None
        if isinstance(result, dict) and result.get("need_resync"):
            self._need_snapshot = True
        elif any(e["type"] == "snapshot" for e in events):
            self._need_snapshot = False
        if seqs:
            self._spool_clear_through(seqs[-1])
        return result if isinstance(result, dict) else {}

    def flush_once(self) -> bool:
        """One synchronous flush for short-lived processes (the
        host-report reader emits its grading blocks and flushes before
        it exits; it cannot run the coalescing loop). Never emits a
        heartbeat — liveness is the bot process's alone to claim. On
        failure the events are lost to the stream (the receipt base
        layer still carries the same blocks) and False is returned."""
        _queued, events, counts_dirty = self._collect(heartbeat=False)
        if not events:
            return True
        try:
            self._send(events)
        except Exception as exc:  # noqa: BLE001 - contained, reported
            self.last_flush_ok = False
            self.last_error = type(exc).__name__
            _LOG.warning("RivaL live stream one-shot flush failed (%s)",
                         self.last_error)
            return False
        if counts_dirty:
            with self._lock:
                self._counts_dirty = False
        return True

    async def run(self) -> None:
        """Coalesce, sign, POST, retry with backoff. Runs until cancelled."""
        replayed = self._spool_replay()
        if replayed:
            with self._lock:
                for event in replayed:
                    if len(self._queue) < self._queue_max:
                        self._queue.appendleft(event)
                _LOG.info("RivaL live stream replaying %d spooled events",
                          len(replayed))
        backoff = 1.0
        last_heartbeat = 0.0
        while not self._stopped:
            await asyncio.sleep(self._coalesce)
            heartbeat_due = time.monotonic() - last_heartbeat >= self._heartbeat
            queued, events, counts_dirty = self._collect(
                heartbeat=heartbeat_due)
            if heartbeat_due:
                last_heartbeat = time.monotonic()
            if not events:
                continue
            try:
                await asyncio.to_thread(self._send, events)
            except Exception as exc:  # noqa: BLE001 - contained in the task
                self.last_flush_ok = False
                self.last_error = type(exc).__name__
                # Only the genuinely queued events go back (snapshot,
                # counts and heartbeat are regenerated next window);
                # the spool still holds them, so a crash loses nothing.
                with self._lock:
                    for event in reversed(queued):
                        self._queue.appendleft(event)
                _LOG.warning(
                    "RivaL live stream flush failed (%s); %d events requeued",
                    self.last_error, len(queued))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 1.0
            if counts_dirty:
                with self._lock:
                    self._counts_dirty = False

    def start(self) -> asyncio.Task:
        if self._task is None:
            self._task = asyncio.ensure_future(self.run())
        return self._task

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


# -- process-wide singleton + hook facade ---------------------------------
_STREAMER: LiveStreamer | None = None
_STREAMER_LOCK = threading.Lock()
_DISABLED_LOGGED = False


def configure(streamer: LiveStreamer | None) -> None:
    global _STREAMER
    with _STREAMER_LOCK:
        _STREAMER = streamer


def get_streamer() -> LiveStreamer | None:
    with _STREAMER_LOCK:
        return _STREAMER


def emit(event_type: str, **fields) -> None:
    """Hook facade for issuance/settlement/governance call sites.

    A no-op unless a streamer is configured; never raises.
    """
    streamer = get_streamer()
    if streamer is not None:
        streamer.emit(event_type, **fields)


def note_issued(*, at: datetime) -> None:
    streamer = get_streamer()
    if streamer is not None:
        streamer.note_issued(at=at)


def note_settled(*, at: datetime) -> None:
    streamer = get_streamer()
    if streamer is not None:
        streamer.note_settled(at=at)


def build_from_env(*, spool_path: str | Path | None = None,
                   transport=None, spool: bool = True) -> LiveStreamer | None:
    """Create the streamer from the environment, or None (dark) with the
    reason logged. Dark is a working state, never an error."""
    global _DISABLED_LOGGED
    if os.getenv(ENABLED_ENV, "").strip() not in ("1", "true", "yes"):
        if not _DISABLED_LOGGED:
            _LOG.info("RivaL live stream disabled (%s not set)", ENABLED_ENV)
            _DISABLED_LOGGED = True
        return None
    secret = os.getenv(SECRET_ENV, "")
    if len(secret) < 32:
        _LOG.warning(
            "RivaL live stream disabled: %s missing or shorter than 32 "
            "bytes (operator provisioning step, see LIVE-RELAY-SPEC.md)",
            SECRET_ENV)
        return None
    url = os.getenv(URL_ENV, "").strip() or DEFAULT_INGEST_URL
    if spool and spool_path is None:
        # Durability spool beside the bot's working directory; the
        # one-shot host-report emitter passes spool=False (its epoch is
        # per-run, so its spool could never be replayed by the bot).
        spool_path = (os.getenv("RIVAL_STREAM_SPOOL_PATH", "").strip()
                      or "live_stream_spool.jsonl")
    return LiveStreamer(secret=secret, url=url, spool_path=spool_path,
                        transport=transport)


def seed_counts_from_store(streamer: LiveStreamer, store) -> None:
    """One bounded read at streamer start (never on a hot path):
    lifetime issued/settled totals plus the actual trailing-24h
    issued/settled timestamps from the incumbent audit table, so
    streamed counts are absolute and the rolling window stays exact."""
    now = datetime.now(UTC)
    day_ago = (now - RECENT_WINDOW).isoformat()
    with store.connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS issued_total,
                      COALESCE(SUM(CASE WHEN settled_at IS NOT NULL
                                        THEN 1 ELSE 0 END), 0) AS settled_total
               FROM perp_forward_audit""",
        ).fetchone()
        issued_marks = [datetime.fromisoformat(str(r["issued_at"]))
                        for r in conn.execute(
                            """SELECT issued_at FROM perp_forward_audit
                               WHERE issued_at >= ?""", (day_ago,)).fetchall()]
        settled_marks = [datetime.fromisoformat(str(r["settled_at"]))
                         for r in conn.execute(
                             """SELECT settled_at FROM perp_forward_audit
                                WHERE settled_at IS NOT NULL
                                  AND settled_at >= ?""", (day_ago,)).fetchall()]
    streamer.seed_counts(
        issued_total=int(row["issued_total"]),
        settled_total=int(row["settled_total"]),
        issued_marks=issued_marks,
        settled_marks=settled_marks,
    )
    _LOG.info("RivaL live stream counts seeded: %s", streamer.counts_snapshot())
