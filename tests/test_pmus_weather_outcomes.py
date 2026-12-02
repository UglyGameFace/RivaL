"""PMUS weather venue grading (lane slice 4, 2026-12-01).

Grading reads ONLY the venue's published result: the settlement
endpoint payload or a RESOLVED detail's final side prices. The
not-settled fixtures are live captures (the Dec-01 NYC market was
still OPEN with a 404 settlement body when captured); the resolved
detail fixture is constructed from that live capture's shape with
status/prices set final, and is labelled as such. A push (50-50 /
cancelled) is recorded, never a win or loss. After-cost uses the
per-market stored feeCoefficient (0.11 measured on daily weather).
"""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder
from parlay_bot.perpetuals.pmus_weather_calls import PmusWeatherCalls
from parlay_bot.perpetuals.pmus_weather_outcomes import (
    PmusWeatherOutcomeSettler,
    grade_values,
    parse_detail_resolution,
    parse_settlement,
)
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus_weather"
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def test_parse_settlement_values():
    assert parse_settlement({"slug": "s", "settlement": 1}) == {
        "venue_result": "Yes", "outcome_value": 1.0}
    assert parse_settlement({"slug": "s", "settlement": 0}) == {
        "venue_result": "No", "outcome_value": 0.0}
    # live pre-publication body: no settlement key -> not final
    assert parse_settlement(_fixture("settlement_dec01_lt43f.json")) is None


def test_parse_detail_not_settled_yields_none():
    # live capture: market still OPEN -> no grade, ever
    assert parse_detail_resolution(
        _fixture("detail_dec01_lt43f.json")) is None
    assert parse_detail_resolution(
        _fixture("detail_nychigh_lt57f.json")) is None


def test_parse_detail_resolved_yes_and_no():
    # constructed from the live capture's shape: status RESOLVED,
    # Yes side priced final.
    detail = _fixture("detail_dec01_lt43f.json")
    market = detail.get("market", detail)
    market["status"] = "MARKET_STATUS_RESOLVED"
    for side in market["marketSides"]:
        side["price"] = "1.0000" if side["description"] == "Yes" else "0.0000"
    assert parse_detail_resolution(detail) == {
        "venue_result": "Yes", "outcome_value": 1.0}
    for side in market["marketSides"]:
        side["price"] = "0.0000" if side["description"] == "Yes" else "1.0000"
    assert parse_detail_resolution(detail) == {
        "venue_result": "No", "outcome_value": 0.0}


def test_grade_values_brier_and_after_cost():
    call = {"probability_yes": 0.6, "market_price_at_issue": 0.42,
            "direction": "yes"}
    market = {"fee_coefficient": 0.11}
    values = grade_values(call, market,
                          {"venue_result": "Yes", "outcome_value": 1.0})
    assert values["outcome"] == "win"
    assert abs(values["brier_model"] - 0.16) < 1e-12
    assert abs(values["brier_market"] - 0.3364) < 1e-9
    fee = 0.11 * 0.42 * 0.58
    assert abs(values["fee_at_issue"] - fee) < 1e-12
    assert abs(values["after_cost_edge"]
               - (values["edge_vs_market"] - fee)) < 1e-12
    push = grade_values(call, market,
                        {"venue_result": "50-50", "outcome_value": 0.5})
    assert push["outcome"] == "push"
    no_fee = grade_values(call, {"fee_coefficient": None},
                          {"venue_result": "No", "outcome_value": 0.0})
    assert no_fee["outcome"] == "loss"
    assert no_fee["after_cost_edge"] is None  # never invented


def _seed(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus_weather.sqlite")
    PmusWeatherRecorder(store).initialize()
    PmusWeatherCalls(store).initialize()
    settler = PmusWeatherOutcomeSettler(store)
    settler.initialize()
    issued = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_weather_markets (slug, market_id, "
            "city, kind, local_date, bucket_low_f, bucket_high_f, "
            "station, settlement_source, fee_coefficient, end_date, "
            "discovered_at) VALUES "
            "('tc-temp-nychigh-2026-12-03-gte57lt58f', '1', 'NYC', "
            "'high', '2026-12-03', 57, 58, 'KNYC', "
            "'nws_climatological_report_daily', 0.11, "
            "'2026-12-04T10:00:00Z', ?)", (issued.isoformat(),))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_weather_markets"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO rival_pmus_weather_calls (market_key, model, "
            "issued_at, direction, probability_yes, probability, "
            "market_price_at_issue, price_kind, forecast_value_f, "
            "sigma_f, bias_f) VALUES (?, 'pmus-weather-baseline-v1', "
            "?, 'yes', 0.6, 0.6, 0.42, 'mid', 57.5, 2.5, 0.0)",
            (key, issued.isoformat()))
    return store, settler


class _Client:
    """Minimal httpx-shaped stub: settlement 404s, detail is OPEN."""

    async def get(self, url):
        request = httpx.Request("GET", url)
        if url.endswith("/settlement"):
            return httpx.Response(
                404, json={"code": 5, "message": "Settlement not found"},
                request=request)
        return httpx.Response(
            200, json=_fixture("detail_dec01_lt43f.json"), request=request)


def test_settle_not_published_grades_nothing(tmp_path):
    _store, settler = _seed(tmp_path)
    assert settler.due_count(NOW) == 1
    receipt = asyncio.run(settler.settle(_Client(), now=NOW))
    assert receipt["resolved"] == 0
    assert receipt["graded"] == 0
    assert settler.grades() == []
