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
    "LABEL",
    "LANE",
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

    def initialize(self) -> None:
        with self.store.connect() as conn:
            conn.executescript(DDL)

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
    ValueError on anything that is not exactly a btc-15m-live fired
    call — the relay never repairs, re-times, or re-prices a call."""
    if payload.get("kind") != "desk_call":
        raise ValueError("kind is not desk_call")
    if payload.get("lane") != LANE:
        raise ValueError("lane is not btc-15m-live")
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("call_id missing")
    window_start = payload.get("window_start")
    window_end = payload.get("window_end")
    if not isinstance(window_start, int) \
            or not isinstance(window_end, int) \
            or window_end != window_start + WINDOW_SECONDS:
        raise ValueError("window is not a 900s window")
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
    return {
        "call_id": call_id,
        "lane": LANE,
        "asset": str(payload.get("asset") or "BTC"),
        "window_start": window_start,
        "window_end": window_end,
        "direction": direction,
        "entry_price": float(entry_price),
        "mid_price": (float(payload["mid_price"])
                      if isinstance(payload.get("mid_price"),
                                    (int, float)) else None),
        "fired_at": payload.get("fired_at"),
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


def _et(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).astimezone(_ET).strftime(
        "%I:%M %p").lstrip("0")


def _price(value: float) -> str:
    return f"{float(value):g}"


def format_desk_call_message(call: dict) -> str:
    """The operator-facing DM text for one relayed Desk call. The
    call-reporting rule binds: coin, window length, the window's clock
    times, direction, and entry price in plain words, under the Desk
    lane's label — never only a lane code, never dressed as a RivaL
    model call."""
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
    lines.append(
        "Relayed by RivaL from the Trading Desk's live trigger lane. "
        "Not a RivaL model call. Paper call — no order was placed.")
    return "\n".join(lines)
