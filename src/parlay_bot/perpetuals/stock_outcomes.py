"""Venue-published settlement + grading for stock calls (Slice 2).

Mirrors ``ThresholdOutcomeSettler``: a market is graded only on its
venue's own published result -- Polymarket Gamma (``closed`` flag +
final ``outcomePrices`` decisiveness) and the Kalshi market record
(``result`` field only, plus ``expiration_value``). Anything not final
or not decisive stays ungraded, never guessed -- with one recorded
exception required by the venue's own rules: a Polymarket Daily
Up/Down market that closes at exactly 50-50 is a real venue outcome,
recorded verbatim as ``venue_result='50-50'`` with outcome
``push_fifty_fifty`` (outcome value 0.5). It is NOT counted as a win
or a loss anywhere (the stock gate reads decisive grades only).

Grades land in ``rival_stock_grades``, one row per call:

- ``brier_model = (probability_yes - outcome_value)^2``
- ``brier_market = (market_yes_at_issue - outcome_value)^2``
- ``edge_vs_market = brier_market - brier_model`` (positive = the
  baseline beat the market price frozen at issuance)
- After cost (Polymarket only): the taker fee on the winning side at
  issuance prices, ``fee = fee_rate * p * (1 - p)`` with ``p`` the
  winning side's market price at issuance (the formula is symmetric in
  p, so the fee is the same whichever side won). The fee is charged
  against the model's Brier edge: ``after_cost_edge = edge_vs_market
  - fee``. Kalshi markets store ``fee_rate`` NULL (Slice 1 never
  invents one), so their after-cost fields stay NULL and the gate
  reports that leg ``unknown``.
- ``settlement_disputed``: for Kalshi DUD, when ``expiration_value``
  is present and contradicts the published ``result`` against the
  stored strike (beyond an exact tie, where the venue's tie handling
  is its own), the grade is still written on the published result --
  with the flag set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime

import httpx

from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_thresholds import GAMMA_BASE, KALSHI_BASE

_LOG = logging.getLogger(__name__)

GRADES_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_stock_grades (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    graded_at TEXT NOT NULL,
    venue_result TEXT,
    expiration_value DOUBLE PRECISION,
    outcome TEXT,
    outcome_value DOUBLE PRECISION,
    brier_model DOUBLE PRECISION,
    brier_market DOUBLE PRECISION,
    edge_vs_market DOUBLE PRECISION,
    fee_rate_used DOUBLE PRECISION,
    fee_at_issue DOUBLE PRECISION,
    after_cost_edge DOUBLE PRECISION,
    settlement_disputed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_stock_grades_market
    ON rival_stock_grades (market_key);
"""

_GRADE_COLUMNS = (
    "call_id", "market_key", "graded_at", "venue_result",
    "expiration_value", "outcome", "outcome_value", "brier_model",
    "brier_market", "edge_vs_market", "fee_rate_used", "fee_at_issue",
    "after_cost_edge", "settlement_disputed",
)


def _parse_time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return at.astimezone(UTC)


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


# ---------------------------------------------------------------------------
# Venue resolution (pure payload parsers; replay tests drive these)
# ---------------------------------------------------------------------------


def parse_polymarket_resolution(market: dict) -> dict | None:
    """Resolution from a Gamma market payload, or None if not final.

    Returns {"venue_result": "yes"|"no"|"50-50",
    "outcome_value": 1.0|0.0|0.5}. Decisive means the YES price is
    >= 0.999 or <= 0.001; exactly 0.5 is the venue's 50-50 split.
    """
    if not isinstance(market, dict) or not market.get("closed"):
        return None
    prices = _json_list(market.get("outcomePrices"))
    if not prices:
        return None
    try:
        yes_price = float(prices[0])
    except (TypeError, ValueError):
        return None
    if yes_price >= 0.999:
        return {"venue_result": "yes", "outcome_value": 1.0}
    if yes_price <= 0.001:
        return {"venue_result": "no", "outcome_value": 0.0}
    if abs(yes_price - 0.5) <= 0.001:
        return {"venue_result": "50-50", "outcome_value": 0.5}
    return None  # not decisive (void / split unresolved): never guessed


def parse_kalshi_resolution(market: dict) -> dict | None:
    """Resolution from a Kalshi market payload (``result`` field only)."""
    if not isinstance(market, dict):
        return None
    result = str(market.get("result") or "").lower()
    if result not in ("yes", "no"):
        return None
    value = None
    try:
        raw = market.get("expiration_value")
        if raw not in (None, ""):
            value = float(raw)
    except (TypeError, ValueError):
        value = None
    return {"venue_result": result,
            "outcome_value": 1.0 if result == "yes" else 0.0,
            "expiration_value": value}


def kalshi_disputed(market_row: dict, resolution: dict) -> bool:
    """True when expiration_value contradicts result vs the strike.

    An exact tie (expiration_value == strike) never counts as a
    contradiction: the venue's own tie handling governs there.
    """
    value = resolution.get("expiration_value")
    strike = market_row.get("strike_low")
    if value is None or strike is None:
        return False
    if market_row.get("family") != "dud":
        return False
    if value == strike:
        return False
    expected = "yes" if value > strike else "no"
    return expected != resolution["venue_result"]


def grade_values(call: dict, market_row: dict, resolution: dict) -> dict:
    """The grade fields for one call (pure; no store access)."""
    outcome_value = float(resolution["outcome_value"])
    prob_yes = float(call["probability_yes"])
    market_yes = float(call["market_yes_at_issue"])
    brier_model = (prob_yes - outcome_value) ** 2
    brier_market = (market_yes - outcome_value) ** 2
    edge = brier_market - brier_model
    if outcome_value == 0.5:
        outcome = "push_fifty_fifty"
    else:
        won = (outcome_value == 1.0) == (call["direction"] == "yes")
        outcome = "win" if won else "loss"
    fee_rate = market_row.get("fee_rate")
    fee = after_cost = None
    if fee_rate is not None:
        fee = float(fee_rate) * market_yes * (1.0 - market_yes)
        after_cost = edge - fee
    return {
        "venue_result": resolution["venue_result"],
        "expiration_value": resolution.get("expiration_value"),
        "outcome": outcome,
        "outcome_value": outcome_value,
        "brier_model": brier_model,
        "brier_market": brier_market,
        "edge_vs_market": edge,
        "fee_rate_used": float(fee_rate) if fee_rate is not None else None,
        "fee_at_issue": fee,
        "after_cost_edge": after_cost,
        "settlement_disputed": 1 if kalshi_disputed(
            market_row, resolution) else 0,
    }


# ---------------------------------------------------------------------------
# Settler
# ---------------------------------------------------------------------------


class StockOutcomeSettler:
    """Resolves due stock markets and grades their ungraded calls."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self.calls = StockCalls(store)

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
        """Markets past close with at least one ungraded call."""
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_stock_markets m WHERE EXISTS ("
                " SELECT 1 FROM rival_stock_calls c WHERE c.market_key = "
                " m.market_key AND NOT EXISTS (SELECT 1 FROM "
                " rival_stock_grades g WHERE g.call_id = c.call_id)) "
                "ORDER BY m.market_key")]
        return [r for r in rows
                if (close := _parse_time(r["close_at"])) is not None
                and close < now]

    def due_count(self, now: datetime) -> int:
        return len(self._due(now))

    def _ungraded_calls(self, market_key: int) -> list[dict]:
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT c.* FROM rival_stock_calls c WHERE c.market_key=? "
                "AND NOT EXISTS (SELECT 1 FROM rival_stock_grades g "
                "WHERE g.call_id = c.call_id) ORDER BY c.call_id",
                (market_key,))]

    # -- venue reads -------------------------------------------------------------

    async def _resolve_polymarket(self, client: httpx.AsyncClient,
                                  market_row: dict) -> dict | None:
        response = await client.get(
            GAMMA_BASE + "/markets",
            params={"condition_ids": market_row["market_id"],
                    "closed": "true"})
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list) or not payload:
            return None
        return parse_polymarket_resolution(payload[0])

    async def _resolve_kalshi(self, client: httpx.AsyncClient,
                              market_row: dict) -> dict | None:
        response = await client.get(
            KALSHI_BASE + f"/markets/{market_row['market_id']}")
        response.raise_for_status()
        payload = response.json()
        market = payload.get("market") if isinstance(payload, dict) else None
        return parse_kalshi_resolution(market) if market else None

    # -- grading -------------------------------------------------------------------

    def _record_grade(self, call: dict, market_row: dict,
                      resolution: dict, *, now: datetime) -> bool:
        values = grade_values(call, market_row, resolution)
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_stock_grades ("
                + ", ".join(_GRADE_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _GRADE_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING call_id",
                (call["call_id"], call["market_key"], now.astimezone(UTC)
                 .isoformat(), values["venue_result"],
                 values["expiration_value"], values["outcome"],
                 values["outcome_value"], values["brier_model"],
                 values["brier_market"], values["edge_vs_market"],
                 values["fee_rate_used"], values["fee_at_issue"],
                 values["after_cost_edge"],
                 values["settlement_disputed"])).fetchall()
        return bool(landed)

    async def settle(self, client: httpx.AsyncClient, *,
                     now: datetime) -> dict:
        """One cycle: resolve due markets per venue, failure-isolated."""
        self.initialize()
        due = await asyncio.to_thread(self._due, now)
        receipt: dict = {"due": len(due), "resolved": 0, "graded": 0}
        for market_row in due:
            resolver = (self._resolve_polymarket
                        if market_row["venue"] == "polymarket"
                        else self._resolve_kalshi)
            try:
                resolution = await resolver(client, market_row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one market stays local
                _LOG.warning("stock outcome resolve failed venue=%s "
                             "market=%s error=%s", market_row["venue"],
                             market_row["market_id"], type(exc).__name__)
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
                "SELECT * FROM rival_stock_grades ORDER BY call_id")]


__all__ = [
    "StockOutcomeSettler",
    "grade_values",
    "kalshi_disputed",
    "parse_kalshi_resolution",
    "parse_polymarket_resolution",
]
