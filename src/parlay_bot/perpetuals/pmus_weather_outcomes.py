"""Venue-published settlement + grading for PMUS weather calls.

Mirrors ``pmus_outcomes.py``: a market is graded ONLY on the venue's
own published result -- the settlement endpoint
(``GET /v1/markets/{slug}/settlement`` returns ``{"slug": ...,
"settlement": 1}`` once published and a 404 ``Settlement not found``
body before; measured live 2026-12-01) and/or the market detail's
``MARKET_STATUS_RESOLVED`` status with its final market-side prices.
Anything not final stays ungraded, never guessed from the forecast
or from any station feed -- no forecast-based grading, ever. (The
NWS Climatological Report is the venue's settlement source, but the
grade reads the VENUE's published result, verbatim.)

The outcome is recorded verbatim as ``Yes`` / ``No`` for the bucket
question the market asks:

- ``settlement`` 1 (or the Yes side priced 1) -> Yes, value 1.0
- ``settlement`` 0 (or the Yes side priced 0) -> No, value 0.0
- a 50-50 split (Yes side priced 0.5) or a cancelled market is
  recorded as outcome ``push`` with value 0.5.

Grades land in ``rival_pmus_weather_grades``, one row per call, with
the same Brier/edge/after-cost shape as the PMUS Up/Down lane:
``fee = fee_coefficient * p * (1 - p)`` with ``p`` the market price
frozen at issuance and the coefficient the one stored per market at
discovery (measured 0.11 on daily weather); when a market stored no
coefficient the after-cost fields stay NULL -- never invented.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime

import httpx

from parlay_bot.perpetuals.pmus_weather import PMUS_BASE
from parlay_bot.perpetuals.pmus_weather_calls import PmusWeatherCalls

_LOG = logging.getLogger(__name__)

GRADES_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_pmus_weather_grades (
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
CREATE INDEX IF NOT EXISTS idx_pmus_weather_grades_market
    ON rival_pmus_weather_grades (market_key);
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


def _side_price(market: dict, description: str) -> float | None:
    for side in market.get("marketSides") or []:
        if isinstance(side, dict) and side.get("description") == description:
            try:
                return float(side.get("price"))
            except (TypeError, ValueError):
                return None
    return None


# ---------------------------------------------------------------------------
# Venue resolution (pure payload parsers; replay tests drive these)
# ---------------------------------------------------------------------------


def parse_detail_resolution(detail: dict) -> dict | None:
    """Resolution from a market detail payload, or None if not final.

    Returns {"venue_result": "Yes"|"No"|"50-50"|"cancelled",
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


class PmusWeatherOutcomeSettler:
    """Resolves due weather markets and grades their ungraded calls."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self.calls = PmusWeatherCalls(store)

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
        """Markets past their venue end_date with an ungraded call."""
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_pmus_weather_markets m WHERE "
                "EXISTS (SELECT 1 FROM rival_pmus_weather_calls c WHERE "
                "c.market_key = m.market_key AND NOT EXISTS (SELECT 1 "
                "FROM rival_pmus_weather_grades g WHERE g.call_id = "
                "c.call_id)) ORDER BY m.market_key")]
        return [r for r in rows
                if (end := _parse_time(r["end_date"])) is not None
                and end < now]

    def due_count(self, now: datetime) -> int:
        return len(self._due(now))

    def _ungraded_calls(self, market_key: int) -> list[dict]:
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT c.* FROM rival_pmus_weather_calls c WHERE "
                "c.market_key=? AND NOT EXISTS (SELECT 1 FROM "
                "rival_pmus_weather_grades g WHERE g.call_id = c.call_id) "
                "ORDER BY c.call_id", (market_key,))]

    # -- venue reads -------------------------------------------------------------

    async def _resolve(self, client: httpx.AsyncClient,
                       market_row: dict) -> dict | None:
        """Venue-published result: settlement endpoint, else detail.

        The settlement endpoint answers 404 (code 5) before the venue
        publishes; that is not an error, just not final yet.
        """
        slug = market_row["slug"]
        try:
            response = await client.get(
                PMUS_BASE + f"/v1/markets/{slug}/settlement")
            if response.status_code == 200:
                resolution = parse_settlement(response.json())
                if resolution is not None:
                    return resolution
        except Exception as exc:  # noqa: BLE001 - fall through to detail
            _LOG.warning("pmus weather settlement read failed slug=%s "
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
                "INSERT INTO rival_pmus_weather_grades ("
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
                _LOG.warning("pmus weather outcome resolve failed slug=%s "
                             "error=%s", market_row["slug"],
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
                "SELECT * FROM rival_pmus_weather_grades ORDER BY call_id")]


__all__ = [
    "PmusWeatherOutcomeSettler",
    "grade_values",
    "parse_detail_resolution",
    "parse_settlement",
]
