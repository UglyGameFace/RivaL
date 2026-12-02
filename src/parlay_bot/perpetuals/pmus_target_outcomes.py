"""Venue-published settlement + grading for PMUS target calls (Slice 5).

A target market is graded ONLY on the venue's own published
result, exactly as the Up/Down lane grades: the settlement
endpoint (``GET /v1/markets/{slug}/settlement`` -> ``{"slug": ...,
"settlement": 1}`` once published, a ``Settlement not found``
error body before) and/or the market detail's
``MARKET_STATUS_RESOLVED`` status with its final Yes-side price.
Barrier touches are NEVER reconstructed from a spot, index or
surface proxy -- the trimmed-mean BRTI touch is the venue's call
to publish, and a one-touch market may settle EARLY (before its
window end) when the venue says it touched, so the settler polls
every started market with an ungraded call, not only expired ones.

The outcome is recorded verbatim as ``Yes`` / ``No``:

- settlement 1 (or the Yes side priced 1) -> Yes, outcome value 1.0
- settlement 0 (or the Yes side priced 0) -> No, outcome value 0.0
- a 50-50 split (Yes side priced 0.5) or a cancelled market is a
  ``push`` with value 0.5 -- evidence, never a win or loss.

Grades land in ``rival_pmus_target_grades``, one row per call:

- ``brier_model = (probability_yes - outcome_value)^2``
- ``brier_market = (market_price_at_issue - outcome_value)^2``
- ``edge_vs_market = brier_market - brier_model`` (positive = the
  baseline beat the market price frozen at issuance)
- after cost: ``fee = fee_coefficient * p * (1 - p)`` with ``p``
  the frozen Yes price and the coefficient stored per market at
  discovery; ``after_cost_edge = edge - fee``. A market with no
  stored coefficient leaves the after-cost fields NULL -- never
  invented.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime

import httpx

from parlay_bot.perpetuals.pmus_outcomes import _side_price
from parlay_bot.perpetuals.pmus_target_calls import PmusTargetCalls
from parlay_bot.perpetuals.pmus_targets import PMUS_BASE, PmusTargetsRecorder

_LOG = logging.getLogger(__name__)

GRADES_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_pmus_target_grades (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    graded_at TEXT NOT NULL,
    venue_result TEXT,
    outcome TEXT,
    outcome_value DOUBLE PRECISION,
    brier_model DOUBLE PRECISION,
    brier_market DOUBLE PRECISION,
    edge_vs_market DOUBLE PRECISION,
    fee_coefficient_used DOUBLE PRECISION,
    fee_at_issue DOUBLE PRECISION,
    after_cost_edge DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_pmus_target_grades_market
    ON rival_pmus_target_grades (market_key);
"""

_GRADE_COLUMNS = (
    "call_id", "market_key", "graded_at", "venue_result", "outcome",
    "outcome_value", "brier_model", "brier_market", "edge_vs_market",
    "fee_coefficient_used", "fee_at_issue", "after_cost_edge",
)


def _parse_time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return at.astimezone(UTC)


# ---------------------------------------------------------------------------
# Venue resolution (pure payload parsers; replay tests drive these)
# ---------------------------------------------------------------------------


def parse_detail_resolution(detail: dict) -> dict | None:
    """Resolution from a target market detail payload, or None.

    Returns {"venue_result": "Yes"|"No"|"50-50",
    "outcome_value": 1.0|0.0|0.5}. Final means the detail status is
    MARKET_STATUS_RESOLVED; the Yes side's final price decides, with
    exactly 0.5 the venue's 50-50 split.
    """
    if not isinstance(detail, dict):
        return None
    market = detail.get("market") if isinstance(detail.get("market"), dict) else detail
    if not isinstance(market, dict):
        return None
    status = str(market.get("status") or "")
    if status == "MARKET_STATUS_CANCELLED":
        return {"venue_result": "cancelled", "outcome_value": 0.5}
    if status != "MARKET_STATUS_RESOLVED":
        return None
    yes = _side_price(market, "Yes")
    if yes is None:
        return None
    if yes >= 0.999:
        return {"venue_result": "Yes", "outcome_value": 1.0}
    if yes <= 0.001:
        return {"venue_result": "No", "outcome_value": 0.0}
    if abs(yes - 0.5) <= 0.001:
        return {"venue_result": "50-50", "outcome_value": 0.5}
    return None  # resolved but not decisive in the payload: never guessed


def parse_settlement(payload: dict) -> dict | None:
    """Resolution from the settlement endpoint payload, or None.

    ``{"slug": ..., "settlement": 1}`` once published (1 = Yes,
    0 = No); the pre-publication error body carries no settlement
    key and yields None.
    """
    if not isinstance(payload, dict) or "settlement" not in payload:
        return None
    value = payload.get("settlement")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if float(value) == 1.0:
        return {"venue_result": "Yes", "outcome_value": 1.0}
    if float(value) == 0.0:
        return {"venue_result": "No", "outcome_value": 0.0}
    if float(value) == 0.5:
        return {"venue_result": "50-50", "outcome_value": 0.5}
    return None


def grade_values(call: dict, market_row: dict, resolution: dict) -> dict:
    """The grade fields for one call (pure; no store access)."""
    outcome_value = float(resolution["outcome_value"])
    prob_yes = float(call["probability_yes"])
    market_price = float(call["market_price_at_issue"])
    brier_model = (prob_yes - outcome_value) ** 2
    brier_market = (market_price - outcome_value) ** 2
    edge = brier_market - brier_model
    if outcome_value == 0.5:
        outcome = "push"
    else:
        won = (outcome_value == 1.0) == (call["direction"] == "yes")
        outcome = "win" if won else "loss"
    coefficient = market_row.get("fee_coefficient")
    fee = after_cost = None
    if coefficient is not None:
        fee = float(coefficient) * market_price * (1.0 - market_price)
        after_cost = edge - fee
    return {
        "venue_result": resolution["venue_result"],
        "outcome": outcome,
        "outcome_value": outcome_value,
        "brier_model": brier_model,
        "brier_market": brier_market,
        "edge_vs_market": edge,
        "fee_coefficient_used": (float(coefficient)
                                 if coefficient is not None else None),
        "fee_at_issue": fee,
        "after_cost_edge": after_cost,
    }


# ---------------------------------------------------------------------------
# Settler
# ---------------------------------------------------------------------------


class PmusTargetOutcomeSettler:
    """Resolves started PMUS target markets and grades their calls."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self.calls = PmusTargetCalls(store)
        self._recorder = PmusTargetsRecorder(store)

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            self.calls.initialize()
            with self.store.connect() as conn:
                conn.executescript(GRADES_SCHEMA)
            self._ready = True

    # -- due discovery ---------------------------------------------------------

    def _due(self, now: datetime) -> list[dict]:
        """Started markets with at least one ungraded call.

        One-touch markets may settle early on a touch, so due is
        not gated on window end; an unpublished market simply
        resolves to None and stays ungraded.
        """
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_pmus_target_markets m WHERE "
                "EXISTS (SELECT 1 FROM rival_pmus_target_calls c "
                "WHERE c.market_key = m.market_key AND NOT EXISTS "
                "(SELECT 1 FROM rival_pmus_target_grades g WHERE "
                "g.call_id = c.call_id)) ORDER BY m.market_key")]
        return [r for r in rows
                if (start := _parse_time(r["window_start"])) is not None
                and start <= now]

    def due_count(self, now: datetime) -> int:
        return len(self._due(now))

    def _ungraded_calls(self, market_key: int) -> list[dict]:
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT c.* FROM rival_pmus_target_calls c WHERE "
                "c.market_key=? AND NOT EXISTS (SELECT 1 FROM "
                "rival_pmus_target_grades g WHERE g.call_id = "
                "c.call_id) ORDER BY c.call_id", (market_key,))]

    # -- venue reads -------------------------------------------------------------

    async def _resolve(self, client: httpx.AsyncClient,
                       market_row: dict) -> dict | None:
        """Venue-published result: settlement endpoint, else detail."""
        slug = market_row["slug"]
        try:
            response = await client.get(
                PMUS_BASE + f"/v1/markets/{slug}/settlement")
            if response.status_code == 200:
                resolution = parse_settlement(response.json())
                if resolution is not None:
                    return resolution
        except Exception as exc:  # noqa: BLE001 - fall through to detail
            _LOG.warning("pmus target settlement read failed slug=%s "
                         "error=%s", slug, type(exc).__name__)
        response = await client.get(PMUS_BASE + f"/v1/market/slug/{slug}")
        response.raise_for_status()
        return parse_detail_resolution(response.json())

    # -- grading -------------------------------------------------------------------

    def _record_grade(self, call: dict, market_row: dict,
                      resolution: dict, *, now: datetime) -> bool:
        values = grade_values(call, market_row, resolution)
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_target_grades ("
                + ", ".join(_GRADE_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _GRADE_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING call_id",
                (call["call_id"], call["market_key"],
                 now.astimezone(UTC).isoformat(), values["venue_result"],
                 values["outcome"], values["outcome_value"],
                 values["brier_model"], values["brier_market"],
                 values["edge_vs_market"], values["fee_coefficient_used"],
                 values["fee_at_issue"], values["after_cost_edge"])
                ).fetchall()
        return bool(landed)

    async def settle(self, client: httpx.AsyncClient, *,
                     now: datetime) -> dict:
        """One cycle: resolve due markets, failure-isolated per market."""
        self.initialize()
        due = await asyncio.to_thread(self._due, now)
        receipt: dict = {"due": len(due), "resolved": 0, "graded": 0}
        for market_row in due:
            try:
                resolution = await self._resolve(client, market_row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one market stays local
                _LOG.warning("pmus target outcome resolve failed "
                             "slug=%s error=%s", market_row["slug"],
                             type(exc).__name__)
                continue
            if resolution is None:
                continue
            receipt["resolved"] += 1
            calls = await asyncio.to_thread(
                self._ungraded_calls, market_row["market_key"])
            for call in calls:
                if await asyncio.to_thread(
                        self._record_grade, call, market_row, resolution,
                        now=now):
                    receipt["graded"] += 1
        return receipt

    def grades(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_pmus_target_grades ORDER BY call_id")]


__all__ = [
    "PmusTargetOutcomeSettler",
    "grade_values",
    "parse_detail_resolution",
    "parse_settlement",
]
