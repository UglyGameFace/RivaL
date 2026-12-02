"""PMUS target grading (slice 5): venue-published settlement ONLY.

Not-yet-settled -> no grade (the live 'Settlement not found' body is
a fixture); a resolved detail is the live BTC monthly-low detail
with its status/side prices set to the venue's final form; barrier
touches are never reconstructed from any proxy.
"""
import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from parlay_bot.perpetuals.pmus_target_outcomes import (
    PmusTargetOutcomeSettler,
    grade_values,
    parse_detail_resolution,
    parse_settlement,
)
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus_targets"
START = datetime(2026, 12, 1, 5, 0, 0, tzinfo=UTC)
END = datetime(2027, 1, 1, 5, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _seed(tmp_path, *, direction="yes", prob_yes=0.2, price=0.5, fee=0.11):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    settler = PmusTargetOutcomeSettler(store)
    settler.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_target_markets (slug, market_id, "
            "family, scope, asset, direction, strike, window_start, "
            "window_end, settlement_source, rules_text, fee_coefficient, "
            "discovered_at) VALUES ('cpc-btc-hit-l-m-2026-12-50000', "
            "'1', 'crypto_targets', 'targets_btceth', 'BTC', 'down', "
            "50000.0, ?, ?, 'cf_benchmarks_one_touch_trimmed_mean_60s:"
            "BRTI', 'rules', ?, ?)",
            (START.isoformat(), END.isoformat(), fee, START.isoformat()))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_target_markets").fetchone()[0]
        conn.execute(
            "INSERT INTO rival_pmus_target_calls (market_key, model, "
            "issued_at, issue_day, direction, probability_yes, "
            "probability, market_price_at_issue, price_kind, strike, "
            "underlying_level, method) VALUES (?, "
            "'pmus-target-baseline-v1', ?, '2026-12-01', ?, ?, ?, ?, "
            "'mid', 50000.0, 90000.0, 'kou_lite_gbm_first_passage_atm_iv')",
            (key, START.isoformat(), direction, prob_yes,
             prob_yes if direction == "yes" else 1 - prob_yes, price))
    return store


def _resolved_detail(yes_price):
    detail = copy.deepcopy(_fixture("detail_btc_hit_monthly_low.json"))
    market = detail["market"]
    market["status"] = "MARKET_STATUS_RESOLVED"
    for side in market["marketSides"]:
        if side.get("description") == "Yes":
            side["price"] = str(yes_price)
        elif side.get("description") == "No":
            side["price"] = str(1 - yes_price)
    return detail


# -- parsers -------------------------------------------------------------------


def test_parse_settlement_values():
    assert parse_settlement({"slug": "x", "settlement": 1}) == {
        "venue_result": "Yes", "outcome_value": 1.0}
    assert parse_settlement({"slug": "x", "settlement": 0}) == {
        "venue_result": "No", "outcome_value": 0.0}
    # The live pre-publication body carries no settlement key.
    assert parse_settlement(_fixture("settlement_not_found.json")) is None


def test_parse_detail_resolution_open_market_is_none():
    assert parse_detail_resolution(
        _fixture("detail_btc_hit_monthly_low.json")) is None


def test_parse_detail_resolution_final_prices():
    assert parse_detail_resolution(_resolved_detail(1)) == {
        "venue_result": "Yes", "outcome_value": 1.0}
    assert parse_detail_resolution(_resolved_detail(0)) == {
        "venue_result": "No", "outcome_value": 0.0}
    assert parse_detail_resolution(_resolved_detail(0.5)) == {
        "venue_result": "50-50", "outcome_value": 0.5}


def test_grade_values_math_and_push():
    call = {"probability_yes": 0.2, "market_price_at_issue": 0.5,
            "direction": "no"}
    market = {"fee_coefficient": 0.11}
    grade = grade_values(call, market, {"venue_result": "Yes",
                                        "outcome_value": 1.0})
    # direction 'no' wins when the outcome is No; a Yes outcome loses.
    assert grade["outcome"] == "loss"
    assert grade["brier_model"] == (0.2 - 1.0) ** 2
    assert grade["brier_market"] == (0.5 - 1.0) ** 2
    assert grade["edge_vs_market"] == grade["brier_market"] - grade["brier_model"]
    assert grade["fee_at_issue"] == 0.11 * 0.5 * 0.5
    assert grade["after_cost_edge"] == grade["edge_vs_market"] - grade["fee_at_issue"]
    push = grade_values(call, market, {"venue_result": "50-50",
                                       "outcome_value": 0.5})
    assert push["outcome"] == "push"
    no_fee = grade_values(call, {"fee_coefficient": None},
                          {"venue_result": "No", "outcome_value": 0.0})
    assert no_fee["outcome"] == "win"
    assert no_fee["after_cost_edge"] is None


# -- settler integration -----------------------------------------------------------


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                             base_url="https://gateway.polymarket.us")


def test_settle_via_settlement_endpoint_before_window_end(tmp_path):
    # One-touch markets may settle early: the market is due (started,
    # ungraded) even though NOW is before its window end.
    store = _seed(tmp_path)
    settler = PmusTargetOutcomeSettler(store)

    def handler(request):
        assert request.url.path.endswith("/settlement")
        return httpx.Response(200, json={
            "slug": "cpc-btc-hit-l-m-2026-12-50000", "settlement": 1})

    receipt = asyncio.run(settler.settle(_client(handler), now=NOW))
    assert receipt == {"due": 1, "resolved": 1, "graded": 1}
    (grade,) = settler.grades()
    assert grade["venue_result"] == "Yes" and grade["outcome"] == "win"


def test_settle_not_published_no_grade(tmp_path):
    store = _seed(tmp_path)
    settler = PmusTargetOutcomeSettler(store)

    def handler(request):
        if request.url.path.endswith("/settlement"):
            return httpx.Response(404, json=_fixture("settlement_not_found.json"))
        return httpx.Response(
            200, json=_fixture("detail_btc_hit_monthly_low.json"))

    receipt = asyncio.run(settler.settle(_client(handler), now=NOW))
    assert receipt["graded"] == 0 and settler.grades() == []


def test_settle_via_resolved_detail(tmp_path):
    store = _seed(tmp_path, direction="no")
    settler = PmusTargetOutcomeSettler(store)

    def handler(request):
        if request.url.path.endswith("/settlement"):
            return httpx.Response(404, json=_fixture("settlement_not_found.json"))
        return httpx.Response(200, json=_resolved_detail(0))

    receipt = asyncio.run(settler.settle(_client(handler), now=NOW))
    assert receipt["graded"] == 1
    (grade,) = settler.grades()
    assert grade["venue_result"] == "No" and grade["outcome"] == "win"
    # Idempotent: a second cycle grades nothing new.
    receipt = asyncio.run(settler.settle(_client(handler),
                                         now=NOW + timedelta(days=1)))
    assert receipt["graded"] == 0 and len(settler.grades()) == 1
