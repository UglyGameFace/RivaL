"""PMUS venue-published grading (lane slice 2, 2026-12-01).

Pins: grading ONLY on the venue's published result (detail status
MARKET_STATUS_RESOLVED with final side prices, or the settlement
endpoint value), not-yet-settled -> no grade, the 50-50/cancelled
push, and the after-cost math fee = fee_coefficient * p * (1 - p).
The resolved detail fixture is a real captured payload (natural gas
15m, settled Up).
"""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals.pmus_calls import PmusCalls
from parlay_bot.perpetuals.pmus_outcomes import (
    PmusOutcomeSettler,
    grade_values,
    parse_detail_resolution,
    parse_settlement,
)
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus"
START = datetime(2026, 12, 1, 23, 15, 0, tzinfo=UTC)
END = datetime(2026, 12, 1, 23, 30, 0, tzinfo=UTC)
AFTER = END + timedelta(minutes=5)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _seed(tmp_path, *, direction="up", prob_up=0.7, price=0.42,
          fee=0.095):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    PmusUpDownRecorder(store).initialize()
    PmusCalls(store).initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_markets (slug, market_id, family, "
            "asset, horizon, window_start, window_end, index_symbol, "
            "price_to_beat, rounding_dp, settlement_source, "
            "fee_coefficient, discovered_at) VALUES "
            "('cpngf-natgas-updown-15m-2026-11-19-1300z', '2692122', "
            "'gas_updown', 'NATGAS', '15m', ?, ?, '', 3.3056, 4, "
            "'chainlink_futures_mid:NatGas/USD', ?, ?)",
            (START.isoformat(), END.isoformat(), fee, START.isoformat()))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_markets").fetchone()[0]
        conn.execute(
            "INSERT INTO rival_pmus_calls (market_key, model, issued_at, "
            "direction, probability_up, probability, "
            "market_price_at_issue, price_kind, price_to_beat, "
            "underlying_level, reference_kind) VALUES (?, "
            "'pmus-baseline-v1', ?, ?, ?, ?, ?, 'mid', 3.3056, 3.40, "
            "'yahoo_futures')",
            (key, START.isoformat(), direction, prob_up,
             prob_up if direction == "up" else 1 - prob_up, price))
    return store


# -- parsers (pure) ---------------------------------------------------------------


def test_parse_detail_resolution_resolved_fixture():
    resolution = parse_detail_resolution(
        _fixture("detail_natgas_resolved.json"))
    assert resolution == {"venue_result": "Up", "outcome_value": 1.0}


def test_parse_detail_resolution_not_final():
    detail = _fixture("detail_btc_15m.json")
    assert detail["market"]["status"] == "MARKET_STATUS_OPEN"
    assert parse_detail_resolution(detail) is None


def test_parse_settlement_endpoint():
    assert parse_settlement(_fixture("settlement_natgas.json")) == {
        "venue_result": "Up", "outcome_value": 1.0}
    assert parse_settlement({"slug": "x", "settlement": 0}) == {
        "venue_result": "Down", "outcome_value": 0.0}
    # The pre-publication error body carries no settlement key.
    assert parse_settlement(
        {"code": 5, "message": "Settlement not found"}) is None


def test_grade_values_after_cost_math():
    call = {"probability_up": 0.7, "market_price_at_issue": 0.42,
            "direction": "up"}
    market = {"fee_coefficient": 0.095}
    values = grade_values(call, market,
                          {"venue_result": "Up", "outcome_value": 1.0})
    assert values["outcome"] == "win"
    assert values["brier_model"] == pytest.approx(0.09)
    assert values["brier_market"] == pytest.approx((0.42 - 1.0) ** 2)
    assert values["edge_vs_market"] == pytest.approx(
        values["brier_market"] - values["brier_model"])
    expected_fee = 0.095 * 0.42 * (1 - 0.42)
    assert values["fee_at_issue"] == pytest.approx(expected_fee)
    assert values["after_cost_edge"] == pytest.approx(
        values["edge_vs_market"] - expected_fee)


def test_grade_values_push_and_unknown_fee():
    call = {"probability_up": 0.7, "market_price_at_issue": 0.5,
            "direction": "up"}
    values = grade_values(call, {"fee_coefficient": None},
                          {"venue_result": "50-50", "outcome_value": 0.5})
    assert values["outcome"] == "push"
    assert values["fee_at_issue"] is None
    assert values["after_cost_edge"] is None


# -- settler ------------------------------------------------------------------------


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_settle_grades_from_settlement_endpoint(tmp_path):
    store = _seed(tmp_path)

    def handler(request):
        if request.url.path.endswith("/settlement"):
            return httpx.Response(200, json={"slug": "x", "settlement": 1})
        raise AssertionError("detail must not be needed")

    settler = PmusOutcomeSettler(store)
    receipt = asyncio.run(settler.settle(_client(handler), now=AFTER))
    assert receipt == {"due": 1, "resolved": 1, "graded": 1}
    grade = settler.grades()[0]
    assert grade["venue_result"] == "Up"
    assert grade["outcome"] == "win"
    # Idempotent: a second cycle grades nothing new.
    receipt = asyncio.run(settler.settle(_client(handler), now=AFTER))
    assert receipt["graded"] == 0
    assert len(settler.grades()) == 1


def test_settle_not_yet_published_no_grade(tmp_path):
    store = _seed(tmp_path)

    def handler(request):
        if request.url.path.endswith("/settlement"):
            return httpx.Response(
                404, json={"code": 5, "message": "Settlement not found"})
        return httpx.Response(200, json=_fixture("detail_btc_15m.json"))

    settler = PmusOutcomeSettler(store)
    receipt = asyncio.run(settler.settle(_client(handler), now=AFTER))
    assert receipt["graded"] == 0
    assert settler.grades() == []


def test_settle_before_window_end_not_due(tmp_path):
    store = _seed(tmp_path)
    settler = PmusOutcomeSettler(store)
    assert settler.due_count(START + timedelta(minutes=5)) == 0
