"""Durable health record for the desk-trigger / learner / composed loop.

Why this exists (2026-12-15): the whole desk-trigger chain — trigger
fires, learner reads, composed decisions — wrote ZERO rows for
~3h55m (12:54:41Z to 16:22:18Z) while the rest of the bot stayed
alive writing to the same database. The loop-internal cause was
unprovable after the fact: the container's terminal holds only the
current boot's tail, the container writes no log files, and the
database recorded no error rows for the loop. The chain recovered
exactly at a bot reboot, which erased the only evidence.

This module is the in-loop record that stall lacked. Each component
of the chain (the trigger loop itself, every per-scope watcher, the
fire-moment learner read + composition, the read sweep, the composed
sweep) reports its current step as it works; a snapshot writer
persists those reports to ``rival_loop_health`` in the bot's own
database, which survives container restarts. After any future stall,
the newest rows say exactly where each component stopped, what it
last did, and what it last errored on.

Performance contract (the 2026-12-15 audit found event-loop
blocking faults, so this record must never become one):

- ``note()`` is a pure in-memory dict update under a lock — no I/O,
  no serialization beyond truncating two strings. It is safe to call
  from the event loop on the decision path and it never raises.
- The database write happens only in ``record_snapshot()``, which
  the bot runs in a worker thread (``asyncio.to_thread``) on a fixed
  cadence from a dedicated loop that touches nothing else.
- A failed snapshot is swallowed: the error is kept in memory and
  reported on the writer's own row at the next successful snapshot.
  A health write can never break or delay a decision.

Rows are append-only, one per registered component per snapshot, so
the accrual itself is the heartbeat: a component whose rows stop
advancing while others continue is the stalled one, and its last
row's step/action/error is the diagnosis.
"""
from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime

_LOG = logging.getLogger(__name__)

TABLE = "rival_loop_health"

# The bot's snapshot cadence: a stall becomes visible in the record
# within one interval, and the write volume stays trivial (one small
# row per component per interval).
SNAPSHOT_INTERVAL_SECONDS = 30.0

# Field caps keep every row cheap and bounded whatever a caller
# hands in (a full summary dict, a long exception message).
_MAX_ACTION = 500
_MAX_ERROR = 500
_MAX_STEP = 120
_MAX_LOOP = 120

WRITER_LOOP = "loop_health_writer"


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _clip(value, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[:limit]


class LoopHealthRecorder:
    """In-memory step registry + durable snapshot writer for one
    bot process. Components call :meth:`note` as they move between
    steps; the snapshot loop calls :meth:`record_snapshot`."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        # loop_name -> {step, action, error, error_at, iteration,
        #               noted_at}
        self._state: dict[str, dict] = {}
        self._snapshots = 0
        self._writer_error: str | None = None
        self._writer_error_at: str | None = None

    # ---- schema ------------------------------------------------------

    def initialize(self):
        """Create the health table if missing. Idempotent and
        additive only — safe against the live database."""
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            auto_id = self.store.database.auto_increment_primary_key
            with self.store.connect() as conn:
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS {TABLE} (
                        id {auto_id},
                        recorded_at TEXT NOT NULL,
                        loop_name TEXT NOT NULL,
                        step TEXT NOT NULL,
                        action TEXT,
                        error TEXT,
                        iteration INTEGER NOT NULL,
                        noted_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_loop_health_loop_id
                        ON {TABLE}(loop_name, id);
                    CREATE INDEX IF NOT EXISTS idx_loop_health_recorded
                        ON {TABLE}(recorded_at);
                """)
            self._initialized = True

    # ---- reporting (event-loop safe: memory only, never raises) ------

    def note(self, loop_name: str, step: str, *, action=None,
             error=None) -> None:
        """Record that ``loop_name`` is now at ``step``.

        ``action`` replaces the component's last-action text.
        ``error`` is sticky: once set it stays as the component's
        last error (with its timestamp) until a later note passes a
        new error — a component that recovered still shows what it
        last failed on, which is what a post-stall diagnosis needs.
        """
        try:
            now = _utcnow()
            loop_name = _clip(loop_name, _MAX_LOOP) or ""
            with self._lock:
                entry = self._state.get(loop_name)
                if entry is None:
                    entry = {
                        "step": "", "action": None, "error": None,
                        "error_at": None, "iteration": 0,
                        "noted_at": now,
                    }
                    self._state[loop_name] = entry
                entry["step"] = _clip(step, _MAX_STEP) or ""
                if action is not None:
                    entry["action"] = _clip(action, _MAX_ACTION)
                if error is not None:
                    entry["error"] = _clip(error, _MAX_ERROR)
                    entry["error_at"] = now
                entry["iteration"] += 1
                entry["noted_at"] = now
        except Exception:  # noqa: BLE001 - a health note never raises
            _LOG.debug("loop health note failed", exc_info=True)

    # ---- persistence (worker thread only) ----------------------------

    def record_snapshot(self) -> int:
        """Write one row per registered component (plus the writer's
        own row) and return how many rows landed. Never raises: a
        failed write is remembered and surfaced on the writer's row
        at the next successful snapshot."""
        try:
            self.initialize()
            with self._lock:
                self._snapshots += 1
                rows = [
                    (name, dict(entry))
                    for name, entry in sorted(self._state.items())
                ]
                writer_error = self._writer_error
                writer_error_at = self._writer_error_at
            recorded_at = _utcnow()
            payload = [
                (recorded_at, name, entry["step"], entry["action"],
                 entry["error"], entry["iteration"], entry["noted_at"])
                for name, entry in rows
            ]
            payload.append((
                recorded_at, WRITER_LOOP, "record_snapshot",
                f"snapshots={self._snapshots} components={len(rows)}",
                writer_error, self._snapshots, writer_error_at))
            with self.store.connect() as conn:
                for row in payload:
                    conn.execute(
                        f"INSERT INTO {TABLE} (recorded_at, loop_name,"
                        " step, action, error, iteration, noted_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)", row)
            with self._lock:
                self._writer_error = None
                self._writer_error_at = None
            return len(payload)
        except Exception as exc:  # noqa: BLE001 - failure-isolated
            with self._lock:
                self._writer_error = _clip(
                    f"{type(exc).__name__}: {exc}", _MAX_ERROR)
                self._writer_error_at = _utcnow()
            _LOG.warning("loop health snapshot failed: %s", exc)
            return 0

    # ---- read-back (diagnostics and tests) ---------------------------

    def latest(self) -> list[dict]:
        """The newest recorded row per component, oldest-stalled
        first — the one read that answers "where is the loop and
        what did it last do / err on"."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                f"SELECT h.recorded_at, h.loop_name, h.step, h.action,"
                f" h.error, h.iteration, h.noted_at FROM {TABLE} h"
                f" JOIN (SELECT loop_name, MAX(id) AS max_id"
                f"       FROM {TABLE} GROUP BY loop_name) newest"
                f" ON h.id = newest.max_id"
                f" ORDER BY h.recorded_at ASC").fetchall()
        return [dict(row) for row in rows]

    def recent(self, limit: int = 50) -> list[dict]:
        """The newest ``limit`` raw rows, newest first — the
        heartbeat accrual proof."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                f"SELECT recorded_at, loop_name, step, action, error,"
                f" iteration, noted_at FROM {TABLE}"
                f" ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(row) for row in rows]
