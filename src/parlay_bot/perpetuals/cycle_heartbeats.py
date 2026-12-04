"""Persisted forecast/learning cycle heartbeats: two tiny point reads.

These readers are the acceptance core of the learning-cycle receipt:
each reads the newest row of one persisted cycle table (a LIMIT 1
point lookup, no training, no registry work). They lived in
``parlay_bot.discord_app.home`` until 2026-12-03, which made the
receipt module unimportable outside the Discord app -- the RivaL
Worker app ships without discord.py, so the receipt could only ever
run inside the bot container. They live here, in a module with no
Discord dependency, so the bot's Performance surface and the Worker's
learning receipt feed read the same heartbeats through the same code.
``discord_app.home`` re-exports them for its existing callers.
"""
from __future__ import annotations

import logging
from datetime import datetime

_LOG = logging.getLogger(__name__)


def _latest_learning_cycle(market: object) -> dict | None:
    """Tiny persisted heartbeat query; no offline registry or Drive work in Discord."""
    try:
        with market.store.connect() as conn:
            row = conn.execute(
                "SELECT completed_at, math_ok, model_review_ok, math_issued, math_settled "
                "FROM perp_learning_cycle_health ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
    except Exception:  # noqa: BLE001 - a missing/busy table is not a healthy cycle
        _LOG.exception("Performance learning heartbeat read unavailable")
        return {"status": "unavailable"}
    if row is None:
        return None
    try:
        when = datetime.fromisoformat(str(row["completed_at"]))
        if when.tzinfo is None:
            raise ValueError("heartbeat timestamp has no timezone")
        return {
            "status": "recorded", "checked_at": when,
            "math_ok": bool(int(row["math_ok"])),
            "model_review_ok": bool(int(row["model_review_ok"])),
            "issued": int(row["math_issued"]), "settled": int(row["math_settled"]),
        }
    except (TypeError, ValueError, OverflowError, KeyError):
        _LOG.warning("Performance learning heartbeat contains invalid data")
        return {"status": "unavailable"}


def _performance_cycles(market: object) -> dict:
    """Read independent persisted worker heartbeats without expensive training."""
    # Each reader owns its own database checkout. A failed/missing forecast
    # receipt must never erase an independently persisted learning receipt.
    return {
        "forecast": _latest_forward_cycle(market),
        "learning": _latest_learning_cycle(market),
    }


def _latest_forward_cycle(market: object) -> dict | None:
    """Most recent forecast issuance cycle; never infer health from fresh feeds."""
    try:
        with market.store.connect() as conn:
            row = conn.execute(
                "SELECT checked_at, issued_forecasts, target_expired "
                "FROM perp_forward_cycle_diagnostics "
                "ORDER BY checked_at DESC LIMIT 1"
            ).fetchone()
    except Exception:  # noqa: BLE001 - operational failure is not zero activity
        _LOG.exception("Forward-cycle diagnostics read failed")
        return {"status": "unavailable"}
    if row is None:
        return None
    try:
        checked = datetime.fromisoformat(str(row["checked_at"]))
        if checked.tzinfo is None:
            raise ValueError("forecast heartbeat timestamp has no timezone")
        issued, expired = int(row["issued_forecasts"] or 0), int(row["target_expired"] or 0)
        if issued < 0 or expired < 0:
            raise ValueError("negative forecast diagnostics")
    except (ValueError, TypeError, OverflowError, KeyError):
        _LOG.warning("Invalid forecast-cycle diagnostics row")
        return {"status": "unavailable"}
    return {"status": "recorded", "checked_at": checked, "issued": issued, "expired": expired}
