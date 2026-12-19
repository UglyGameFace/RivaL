"""Desk feed relay — the Trading Desk's btc-15m-live calls in RivaL.

Operator order (2026-12-04): the Trading Desk's Bitcoin 15-minute live
trigger lane is giving better calls than the bot's own lanes, so its
calls are relayed into the bot as a labeled, separate feed — tracked
predictions plus, for anyone who opts in with one pick in the bot's
existing Track Next Predictions menu, a DM per live call — and the
operator trades them manually, outside the bot. CALLS ONLY: this
module relays records; it
places no orders, holds no execution path, and prepares no trades.

Origin and truth: the Desk ledger (the Trading Desk workspace's
``logs/lanes/btc-15m-live/calls.jsonl``, fed exactly-once by the Desk's
own sync from its Virginia watcher app) is the single source of truth.
The bot RELAYS the Desk's calls — it never re-decides, re-grades, or
re-times them, and a relayed call is never written into the bot's
trigger ledger or any model record. Relayed calls live only in the
``rival_desk_relay_*`` tables below, under the lane's own label.

Path (the engine rebuild S4 posture, reused — not forked): the sender
beside the Desk ledger holds NO database credential; it signs each
call with the shared HMAC secret and the signed lines travel to this
receiver (``tools/desk_feed_ingest_stdin.py``, or any transport that
hands lines to ``apply_signed_desk_records``). Signing, canonical
payloads, and record ids are the S4 functions imported from
``polymarket_trigger_ingest``; the shared secret is the same
``RIVAL_WATCHER_INGEST_SECRET`` env var the trigger ingest uses.

Exactly-once is a receiver-side property, matching S4 and the Desk
sync's standard:

* every record carries ``record_id`` = sha256 of its canonical
  payload; ids land in ``rival_desk_feed_ingest_seen`` (primary key,
  insert-or-ignore) and a record applies only the first time;
* underneath that, ``rival_desk_relay_calls`` is keyed on the Desk
  call's own identity (``call_id``) with insert-or-ignore, so even a
  re-signed duplicate of the same call cannot double-land.
"""

from __future__ import annotations

import hmac
import json
import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from parlay_bot.perpetuals.polymarket_trigger_ingest import (
    record_id_for,
    sign_record,
    summarize,
)

__all__ = [
    "EARLIEST_FIRE_S",
    "ENTRY_BAND",
    "LABEL",
    "LANE",
    "LANES",
    "PANEL_SOURCE",
    "WINDOW_SECONDS",
    "DeskRelayStore",
    "apply_signed_desk_records",
    "format_desk_call_message",
    "summarize",
    "validate_desk_payload",
]

_LOG = logging.getLogger("parlay_bot.desk_feed")

LANE = "btc-15m-live"
LABEL = "Trading Desk trigger lane"
WINDOW_SECONDS = 900
_ET = ZoneInfo("America/New_York")

# ---- The relayed lanes (owner correction 2026-12-05: Live 2 is the
# winner — the panel and its pings carry THESE calls, never RivaL's
# internal trigger-challenger variants, whose BTC 15m base record is
# negative). Every lane stays in this labeled store under its own
# identity; nothing here is pooled with the bot's own calls.
#
# * 5m: the v2 entry-band lanes (<asset>-5m-live2) — the [0.70, 0.90]
#   ask band is the lane's own construction, so the lane identity is
#   the band proof.
# * 15m: the live lanes gained the same [0.70, 0.90] ask band on
#   2026-12-04; only rows stamped "entry_band": [0.7, 0.9] are Live 2
#   calls (stamp_required). btc-15m-live's older unbanded rows remain
#   relayed for the record (the original feed) but never headline.
# * 60m: the live lanes keep only the 0.90 cap, no floor — relayed
#   and labeled as-is, never dressed as banded.
ENTRY_BAND = [0.7, 0.9]


def _lane_info(asset: str, horizon: int, lane: str, label: str, *,
               stamp_required: bool = False) -> dict:
    return {
        "asset": asset, "horizon": horizon,
        "window_seconds": horizon * 60, "lane": lane, "label": label,
        "stamp_required": stamp_required,
    }


LANES: dict[str, dict] = {}
for _asset in ("BTC", "ETH", "SOL", "XRP"):
    _a = _asset.lower()
    LANES[f"{_a}-5m-live2"] = _lane_info(
        _asset, 5, f"{_a}-5m-live2",
        "Desk Live 2 · 5-minute banded trigger")
    LANES[f"{_a}-15m-live"] = _lane_info(
        _asset, 15, f"{_a}-15m-live",
        "Desk Live 2 · 15-minute banded trigger", stamp_required=True)
    LANES[f"{_a}-60m-live"] = _lane_info(
        _asset, 60, f"{_a}-60m-live",
        "Desk live trigger · 0.90 cap only")
del _asset, _a

# (asset, horizon) -> the lane whose calls headline that panel scope.
PANEL_SOURCE: dict[tuple[str, int], str] = {
    (info["asset"], info["horizon"]): lane for lane, info in LANES.items()
}

# Earliest-fire points of the panel lanes, seconds into the window
# (5m-live2: 40s; 15m-live: 120s; 60m-live: 480s) — the panel's
# no-call-yet line names when a call can first appear.
EARLIEST_FIRE_S = {5: 40, 15: 120, 60: 480}

DDL = """
CREATE TABLE IF NOT EXISTS rival_desk_relay_calls (
    call_id TEXT PRIMARY KEY,
    lane TEXT NOT NULL,
    asset TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    direction TEXT NOT NULL,
    entry_price REAL NOT NULL,
    mid_price REAL,
    fired_at TEXT,
    replay INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    notify_state TEXT NOT NULL DEFAULT 'pending',
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rival_desk_feed_ingest_seen (
    record_id TEXT PRIMARY KEY,
    call_id TEXT,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rival_desk_relay_notifications (
    call_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel_id TEXT,
    message_id TEXT,
    notified_at TEXT NOT NULL,
    PRIMARY KEY (call_id, user_id)
);
CREATE TABLE IF NOT EXISTS rival_desk_feed_subscriptions (
    user_id TEXT PRIMARY KEY,
    lane TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
"""

def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class DeskRelayStore:
    """The dedicated, labeled store for Desk-relayed calls. Wraps the
    bot's hot store; touches only the ``rival_desk_relay_*`` /
    ``rival_desk_feed_*`` tables."""

    def __init__(self, store) -> None:
        self.store = store
        self._initialized = False

    def initialize(self) -> None:
        if self._initialized:
            return
        with self.store.connect() as conn:
            conn.executescript(DDL)
            conn.executescript(
                "CREATE INDEX IF NOT EXISTS idx_desk_relay_lane_window "
                "ON rival_desk_relay_calls(lane, window_start);")
        self._initialized = True

    # -- ingest seen-table -------------------------------------------
    def is_seen(self, record_id: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM rival_desk_feed_ingest_seen "
                "WHERE record_id=?", (record_id,)).fetchone() is not None

    def mark_seen(self, record_id: str, call_id: str | None) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_desk_feed_ingest_seen "
                "(record_id, call_id, applied_at) VALUES (?,?,?) "
                "ON CONFLICT(record_id) DO NOTHING",
                (record_id, call_id, _now_iso()))

    # -- calls ---------------------------------------------------------
    def insert_call(self, payload: dict) -> bool:
        """Insert one validated Desk call; False when the call_id is
        already stored (the second dedupe layer)."""
        with self.store.connect() as conn:
            cursor = conn.execute(
                "INSERT INTO rival_desk_relay_calls "
                "(call_id, lane, asset, window_start, window_end, "
                "direction, entry_price, mid_price, fired_at, replay, "
                "received_at, notify_state, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(call_id) DO NOTHING",
                (payload["call_id"], payload["lane"], payload["asset"],
                 payload["window_start"], payload["window_end"],
                 payload["direction"], payload["entry_price"],
                 payload.get("mid_price"), payload.get("fired_at"),
                 1 if payload.get("replay") else 0,
                 _now_iso(), "pending",
                 json.dumps(payload, sort_keys=True)))
            return cursor.rowcount > 0

    def get_call(self, call_id: str) -> dict | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM rival_desk_relay_calls WHERE call_id=?",
                (call_id,)).fetchone()
        return _row_dict(row) if row is not None else None

    def panel_call(self, asset: str, horizon: int,
                   window_start: int) -> dict | None:
        """The Live 2 call headlining one panel scope's contract.

        One indexed (lane, window_start) lookup against the scope's
        own lane — never a scan, never another lane, never the bot's
        own ledgers. For the 15m lanes only a row stamped with the
        [0.70, 0.90] entry band is a Live 2 call; an unbanded row
        (pre-band history) is stored for the record but is not
        returned here."""
        self.initialize()
        lane = PANEL_SOURCE.get((asset, horizon))
        if lane is None:
            return None
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM rival_desk_relay_calls "
                "WHERE lane=? AND window_start=?",
                (lane, window_start)).fetchone()
        if row is None:
            return None
        call = _row_dict(row)
        payload = call.get("payload")
        payload = json.loads(payload) if isinstance(payload, str) else {}
        info = LANES[lane]
        if info["stamp_required"] and payload.get("entry_band") != ENTRY_BAND:
            return None
        trigger = payload.get("trigger") or {}
        return {
            "call_id": call["call_id"],
            "lane": lane,
            "label": info["label"],
            "asset": call["asset"],
            "horizon": horizon,
            "direction": call["direction"],
            "entry_price": float(call["entry_price"]),
            "window_start": int(call["window_start"]),
            "window_end": int(call["window_end"]),
            "fired_at": call.get("fired_at"),
            "elapsed_s": trigger.get("elapsed_at_trigger_s"),
            "replay": bool(call["replay"]),
            "received_at": call["received_at"],
        }

    def recent_calls(self, limit: int = 10) -> list[dict]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rival_desk_relay_calls "
                "ORDER BY window_start DESC LIMIT ?",
                (limit,)).fetchall()
        return [_row_dict(row) for row in rows]

    def pending_calls(self) -> list[dict]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rival_desk_relay_calls "
                "WHERE notify_state='pending' "
                "ORDER BY window_start ASC").fetchall()
        return [_row_dict(row) for row in rows]

    def set_notify_state(self, call_id: str, state: str) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE rival_desk_relay_calls SET notify_state=? "
                "WHERE call_id=?", (state, call_id))

    def record_notification(self, call_id: str, user_id: str,
                            channel_id: str | None,
                            message_id: str | None) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_desk_relay_notifications "
                "(call_id, user_id, channel_id, message_id, "
                "notified_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(call_id, user_id) DO NOTHING",
                (call_id, user_id, channel_id, message_id, _now_iso()))

    def notified_user_ids(self, call_id: str) -> set[str]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT user_id FROM rival_desk_relay_notifications "
                "WHERE call_id=?", (call_id,)).fetchall()
        return {str(row["user_id"]) for row in rows}

    # -- subscriptions (the one-tap opt-in) ----------------------------
    def is_subscribed(self, user_id: str) -> bool:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT active FROM rival_desk_feed_subscriptions "
                "WHERE user_id=?", (str(user_id),)).fetchone()
        return row is not None and bool(row["active"])

    def toggle_subscription(self, user_id: str) -> bool:
        """Flip one user's Desk-feed subscription; returns the new
        state (True = call DMs on)."""
        active = not self.is_subscribed(user_id)
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_desk_feed_subscriptions "
                "(user_id, lane, active, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET active=excluded.active, "
                "updated_at=excluded.updated_at",
                (str(user_id), LANE, 1 if active else 0, _now_iso()))
        return active

    def subscribed_user_ids(self) -> list[str]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT user_id FROM rival_desk_feed_subscriptions "
                "WHERE active=1 ORDER BY user_id").fetchall()
        return [str(row["user_id"]) for row in rows]


def _row_dict(row) -> dict:
    # Both hot-store backends yield name-addressable rows (dict_row on
    # Postgres, sqlite3.Row on SQLite); dict() normalizes either.
    return dict(row)


def validate_desk_payload(payload: dict) -> dict:
    """Validate one Desk call payload and return it normalized. Raises
    ValueError on anything that is not exactly a fired call from one
    of the relayed lanes (LANES) — the relay never repairs, re-times,
    or re-prices a call. The lane fixes the asset and the window
    length; a payload that disagrees with its lane is rejected."""
    if payload.get("kind") != "desk_call":
        raise ValueError("kind is not desk_call")
    lane = payload.get("lane")
    info = LANES.get(lane) if isinstance(lane, str) else None
    if info is None:
        raise ValueError("lane is not a relayed lane")
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("call_id missing")
    window_start = payload.get("window_start")
    window_end = payload.get("window_end")
    if not isinstance(window_start, int) \
            or not isinstance(window_end, int) \
            or window_end != window_start + info["window_seconds"]:
        raise ValueError("window does not match the lane's window")
    if payload.get("asset") not in (None, info["asset"]):
        raise ValueError("asset does not match the lane")
    direction = payload.get("direction")
    if direction not in ("Up", "Down"):
        raise ValueError("direction is not Up/Down")
    entry_price = payload.get("entry_price")
    if not isinstance(entry_price, (int, float)) \
            or not 0 < float(entry_price) < 1:
        raise ValueError("entry_price missing or out of range")
    trigger = payload.get("trigger") or {}
    if not isinstance(trigger, dict):
        raise TypeError("trigger is not an object")
    band = payload.get("entry_band")
    entry_band = (
        [float(band[0]), float(band[1])]
        if isinstance(band, (list, tuple)) and len(band) == 2
        and all(isinstance(x, (int, float)) for x in band) else None)
    return {
        "call_id": call_id,
        "lane": lane,
        "asset": info["asset"],
        "window_start": window_start,
        "window_end": window_end,
        "direction": direction,
        "entry_price": float(entry_price),
        "mid_price": (float(payload["mid_price"])
                      if isinstance(payload.get("mid_price"),
                                    (int, float)) else None),
        "fired_at": payload.get("fired_at"),
        "entry_band": entry_band,
        "trigger": {
            "elapsed_at_trigger_s": trigger.get("elapsed_at_trigger_s"),
            "displacement_pct": trigger.get("displacement_pct"),
            "feed": trigger.get("feed"),
        },
        "replay": bool(payload.get("replay")),
    }


def apply_signed_desk_records(lines, relay: DeskRelayStore, *,
                              secret: str) -> list[dict]:
    """Verify and apply signed Desk-feed lines. One status dict per
    line: inserted / duplicate / bad_signature / bad_record / error.
    A bad line never blocks the rest; a record that fails to apply is
    not marked seen, so a later retry can still land it."""
    relay.initialize()
    results: list[dict] = []
    for line in lines:
        if not line or not line.strip():
            continue
        try:
            envelope = json.loads(line)
            payload = envelope["payload"]
            sig = str(envelope["sig"])
            if payload["record_id"] != record_id_for(
                    {k: v for k, v in payload.items()
                     if k != "record_id"}):
                raise ValueError("record_id mismatch")
        except Exception:  # noqa: BLE001 - malformed: named, skipped
            results.append({"status": "bad_record"})
            continue
        if not hmac.compare_digest(sig, sign_record(secret, payload)):
            results.append({"status": "bad_signature",
                            "call_id": payload.get("call_id")})
            continue
        if relay.is_seen(payload["record_id"]):
            results.append({"status": "duplicate",
                            "call_id": payload.get("call_id")})
            continue
        try:
            call = validate_desk_payload(payload)
            inserted = relay.insert_call(call)
        except Exception as exc:  # noqa: BLE001 - per-record isolation
            _LOG.warning("desk feed apply failed for %s: %s",
                         payload.get("call_id"), exc)
            results.append({"status": "error",
                            "call_id": payload.get("call_id"),
                            "error": str(exc)})
            continue
        relay.mark_seen(payload["record_id"], call["call_id"])
        results.append({"status": "inserted" if inserted else "duplicate",
                        "call_id": call["call_id"]})
    return results


def callmaker_gate(engine, call: dict) -> tuple[str, str | None]:
    """The S6 gate for one relayed call, as (action, proving_note).

    ``send`` — the composed engine's decision for the call's window
    is an agree; present it, with the engine's PROVING standing note.
    ``skip`` — a decision exists and is not an agree (veto / skip /
    cold / unavailable / capped): never present this call. ``wait`` — no
    decision yet: leave the call pending, because composition may
    still land inside the window.

    Correction 2's off-ramp rides in front of the per-call gate:
    while the engine's presentation state is off (its running mean
    net on the last 150 settled outcomes turned negative, or the
    standing cannot be read), every call reads as ``skip`` — nothing
    is presented at all. An engine without a presentation read (a
    test double) is judged by the per-call gate alone.

    The engine is duck-typed (``decision_for_window`` /
    ``proving_note``, the composed engine's presentation reads) so
    this module keeps no import of it. Recording is never gated
    here: relayed calls land in the store exactly as they do with
    the callmaker flag off; only presentation consults the gate."""
    presentation_state = getattr(engine, "presentation_state", None)
    if callable(presentation_state):
        try:
            standing = presentation_state()
        except Exception:  # noqa: BLE001 - unreadable standing is off
            return "skip", None
        if not standing.get("on"):
            return "skip", None
    info = LANES.get(str(call.get("lane") or ""))
    if info is None:
        return "skip", None
    found = engine.decision_for_window(
        asset=str(call["asset"]), horizon=int(info["horizon"]),
        window_start=int(call["window_start"]))
    if found is None:
        return "wait", None
    if found.get("decision") != "agree":
        return "skip", None
    return "send", engine.proving_note()


def _et(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).astimezone(_ET).strftime(
        "%I:%M %p").lstrip("0")


def _price(value: float) -> str:
    return f"{float(value):g}"


def format_desk_call_message(call: dict, *,
                             proving: str | None = None) -> str:
    """The operator-facing DM text for one relayed Desk call. The
    call-reporting rule binds: coin, window length, the window's clock
    times, direction, and entry price in plain words, under the Desk
    lane's label — never only a lane code, never dressed as a RivaL
    model call.

    ``proving`` is the S6 callmaker's standing line: it is passed
    only when the composed engine agreed with this call and is
    therefore the reason the call is presented at all, and the
    closing line says exactly that instead of the relay-only one."""
    start = _et(int(call["window_start"]))
    end = _et(int(call["window_end"]))
    direction = str(call["direction"])
    arrow = "📈" if direction == "Up" else "📉"
    lines = [
        f"{arrow} **Bitcoin 15-minute call — {LABEL}**",
        (f"Bitcoin (BTC), 15-minute window **{start} – {end} ET**: "
         f"**{direction}** at entry price **{_price(call['entry_price'])}**."),
    ]
    payload = call.get("payload")
    trigger = {}
    if isinstance(payload, str) and payload:
        try:
            trigger = json.loads(payload).get("trigger") or {}
        except ValueError:
            trigger = {}
    elif isinstance(call.get("trigger"), dict):
        trigger = call["trigger"]
    elapsed = trigger.get("elapsed_at_trigger_s")
    if isinstance(elapsed, (int, float)) and elapsed >= 60:
        lines.append(
            f"Fired by the Desk's live trigger "
            f"{int(elapsed // 60)} minutes into the window.")
    elif isinstance(elapsed, (int, float)):
        lines.append(
            f"Fired by the Desk's live trigger "
            f"{int(elapsed)} seconds into the window.")
    if call.get("replay"):
        lines.append(
            "This call's window had already ended when the relay "
            "carried it — relayed for the record (replay).")
    if proving is not None:
        lines.append(proving)
        lines.append(
            "Relayed by RivaL from the Trading Desk's live trigger "
            "lane and presented because RivaL's composed engine "
            "agreed with it. Paper call — no order was placed.")
    else:
        lines.append(
            "Relayed by RivaL from the Trading Desk's live trigger lane. "
            "Not a RivaL model call. Paper call — no order was placed.")
    return "\n".join(lines)
