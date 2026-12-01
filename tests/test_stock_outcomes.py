"""Stock outcome settlement + grading (lane slice 2, 2026-12-01).

Grading uses only the venue's published result: Gamma closed +
outcomePrices decisiveness for Polymarket (with the venue's own
50-50 split recorded verbatim as a push, never a win/loss), and the
Kalshi ``result`` field. Replay tests drive the parsers from the
probe's saved raw fixtures, then pin the tie and dispute rules on
modified copies of those real payloads.
"""
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_outcomes import (
    StockOutcomeSettler,
    grade_values,
    kalshi_disputed,
    parse_kalshi_resolution,
    parse_polymarket_resolution,
)
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
    poly_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

RAW = (Path(__file__).resolve().parents[2]
       / "rival-stock-prediction-probe-20261201" / "raw")
requires_raw = pytest.mark.skipif(
    not RAW.is_dir(), reason="probe raw fixtures not present")

NOW = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)  # after the 21:00Z close
KALSHI_SPEC = {s.series_ticker: s for s in KALSHI_SERIES}


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _raw(name):
    return json.loads((RAW / name).read_text())


def _kalshi_market(**overrides):
    market = {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "title": "Will the S&P 500 be above 7344.45 on Dec 1, 2026?",
        "strike_type": "greater", "floor_strike": 7344.45,
        "cap_strike": None,
        "yes_bid_dollars": "0.8000", "yes_ask_dollars": "0.9000",
        "no_bid_dollars": "0.0300", "no_ask_dollars": "0.1000",
        "last_price_dollars": "0.9300",
        "open_time": "2026-12-01T01:00:00Z",
        "close_time": "2026-12-01T21:00:00Z",
        "rules_primary": "If the end-of-day price is above, resolves Yes.",
        "rules_secondary": "The target is the prior week's close.",
    }
    market.update(overrides)
    return market


def _poly_market(**overrides):
    market = {
        "conditionId": "0xabc",
        "question": "NVIDIA (NVDA) Up or Down on December 1?",
        "description": "Resolves on the Pyth Close.",
        "endDate": "2026-12-01T21:00:00Z",
        "resolutionSource": "https://pythdata.app/explore/Equity.US.NVDA%2FUSD",
        "bestBid": 0.40, "bestAsk": 0.44, "lastTradePrice": 0.42,
        "outcomePrices": "[\"0.42\", \"0.58\"]",
        "clobTokenIds": "[\"111\", \"222\"]",
        "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True,
                        "rebateRate": 0.25},
    }
    market.update(overrides)
    return market


def _seed_call(store, row, *, prob_yes=0.9, market_yes=0.42,
               direction="yes"):
    recorder = StockThresholdsRecorder(store)
    stamp = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    recorder.record_rows([row], snapshot_at=stamp)
    market_key = recorder.markets()[0]["market_key"]
    calls = StockCalls(store)
    calls.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_calls (market_key, model, issued_at,"
            " issued_window, direction, probability_yes, probability,"
            " market_yes_at_issue, price_kind, strike_used,"
            " underlying_level, features_json, features_sha256) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (market_key, "stock-baseline-v1", "2026-12-01T15:00:00+00:00",
             "2026-12-01T10:00", direction, prob_yes,
             prob_yes if direction == "yes" else 1 - prob_yes, market_yes,
             "mid", row["strike_low"], None, "{}", None))
    return market_key


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# -- pure grading math ---------------------------------------------------------


def test_grade_values_brier_and_edge():
    call = {"direction": "yes", "probability_yes": 0.9,
            "market_yes_at_issue": 0.42}
    market = {"fee_rate": 0.05, "family": "dud", "strike_low": None}
    values = grade_values(call, market,
                          {"venue_result": "yes", "outcome_value": 1.0})
    assert values["outcome"] == "win"
    assert values["brier_model"] == pytest.approx(0.01)
    assert values["brier_market"] == pytest.approx(0.58 ** 2)
    assert values["edge_vs_market"] == pytest.approx(0.58 ** 2 - 0.01)
    # Taker fee on the winning side: rate * p * (1-p) at market price.
    assert values["fee_at_issue"] == pytest.approx(0.05 * 0.42 * 0.58)
    assert values["after_cost_edge"] == pytest.approx(
        values["edge_vs_market"] - values["fee_at_issue"])


def test_grade_values_kalshi_after_cost_unknown():
    call = {"direction": "no", "probability_yes": 0.2,
            "market_yes_at_issue": 0.85}
    market = {"fee_rate": None, "family": "dud", "strike_low": 7344.45}
    values = grade_values(call, market,
                          {"venue_result": "no", "outcome_value": 0.0,
                           "expiration_value": 7300.0})
    assert values["outcome"] == "win"  # direction 'no', result no
    assert values["fee_rate_used"] is None
    assert values["fee_at_issue"] is None
    assert values["after_cost_edge"] is None


def test_grade_values_push_uses_half_outcome():
    call = {"direction": "yes", "probability_yes": 0.9,
            "market_yes_at_issue": 0.42}
    market = {"fee_rate": 0.05, "family": "dud", "strike_low": None}
    values = grade_values(call, market,
                          {"venue_result": "50-50", "outcome_value": 0.5})
    assert values["outcome"] == "push_fifty_fifty"
    assert values["brier_model"] == pytest.approx(0.4 ** 2)
    assert values["brier_market"] == pytest.approx(0.08 ** 2)


# -- replay: decisiveness + tie rules from the raw probe payloads ----------------


@requires_raw
def test_replay_gamma_raw_markets_are_not_yet_decisive():
    for name in ("gamma_event_nvda-up-or-down-on-december-1-2026.json",
                 "gamma_event_spx-up-or-down-on-december-1-2026.json"):
        market = _raw(name)[0]["markets"][0]
        assert market["closed"] is False  # captured pre-close
        assert parse_polymarket_resolution(market) is None


@requires_raw
def test_replay_gamma_tie_rule_fifty_fifty_is_a_push():
    market = dict(_raw(
        "gamma_event_nvda-up-or-down-on-december-1-2026.json"
    )[0]["markets"][0])
    market["closed"] = True
    market["outcomePrices"] = "[\"0.5\", \"0.5\"]"
    resolution = parse_polymarket_resolution(market)
    assert resolution == {"venue_result": "50-50", "outcome_value": 0.5}
    market["outcomePrices"] = "[\"1\", \"0\"]"
    assert parse_polymarket_resolution(market)["venue_result"] == "yes"
    market["outcomePrices"] = "[\"0\", \"1\"]"
    assert parse_polymarket_resolution(market)["venue_result"] == "no"
    market["outcomePrices"] = "[\"0.62\", \"0.38\"]"  # not decisive
    assert parse_polymarket_resolution(market) is None


@requires_raw
def test_replay_kalshi_raw_result_empty_then_published():
    market = _raw("kalshi_markets_KXINXDUD.json")["markets"][0]
    assert market["result"] == ""  # captured pre-settlement
    assert parse_kalshi_resolution(market) is None
    settled = dict(market, result="yes", expiration_value="7400.12")
    resolution = parse_kalshi_resolution(settled)
    assert resolution["venue_result"] == "yes"
    assert resolution["expiration_value"] == 7400.12
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], market)
    assert kalshi_disputed(row, resolution) is False
    # Expiration below the strike but result 'yes': disputed, still graded
    # on the published result.
    contradicted = dict(market, result="yes", expiration_value="7300.0")
    assert kalshi_disputed(
        row, parse_kalshi_resolution(contradicted)) is True
    # Exact tie never counts as a contradiction.
    tied = dict(market, result="no", expiration_value="7344.45")
    assert kalshi_disputed(row, parse_kalshi_resolution(tied)) is False


# -- settler end to end (mock transport) ------------------------------------------


async def test_settle_polymarket_grades_and_records_push(tmp_path):
    store = _store(tmp_path)
    market = _poly_market()
    event = {"slug": "nvda-up-or-down-on-december-1-2026",
             "startDate": "2026-11-30T13:00:00Z",
             "endDate": "2026-12-01T21:00:00Z", "markets": [market]}
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down", event, market)
    _seed_call(store, row)

    def handler(request):
        assert request.url.params["closed"] == "true"
        return httpx.Response(200, json=[dict(
            market, closed=True, outcomePrices="[\"1\", \"0\"]")])

    settler = StockOutcomeSettler(store)
    async with _client(handler) as client:
        receipt = await settler.settle(client, now=NOW)
    assert receipt == {"due": 1, "resolved": 1, "graded": 1}
    grade = settler.grades()[0]
    assert grade["venue_result"] == "yes"
    assert grade["outcome"] == "win"
    assert grade["edge_vs_market"] == pytest.approx(0.58 ** 2 - 0.01)
    assert grade["after_cost_edge"] is not None
    # Second cycle: nothing left due.
    async with _client(handler) as client:
        receipt = await settler.settle(client, now=NOW)
    assert receipt["due"] == 0


async def test_settle_polymarket_fifty_fifty_push_not_win_loss(tmp_path):
    store = _store(tmp_path)
    market = _poly_market()
    event = {"slug": "nvda-up-or-down-on-december-1-2026",
             "startDate": "2026-11-30T13:00:00Z",
             "endDate": "2026-12-01T21:00:00Z", "markets": [market]}
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down", event, market)
    _seed_call(store, row)

    def handler(request):
        return httpx.Response(200, json=[dict(
            market, closed=True, outcomePrices="[\"0.5\", \"0.5\"]")])

    settler = StockOutcomeSettler(store)
    async with _client(handler) as client:
        await settler.settle(client, now=NOW)
    grade = settler.grades()[0]
    assert grade["venue_result"] == "50-50"  # recorded verbatim
    assert grade["outcome"] == "push_fifty_fifty"
    assert grade["outcome_value"] == 0.5


async def test_settle_kalshi_result_only_and_disputed_flag(tmp_path):
    store = _store(tmp_path)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    _seed_call(store, row, market_yes=0.85)

    def handler(request):
        return httpx.Response(200, json={"market": dict(
            _kalshi_market(), result="yes", expiration_value="7300.0")})

    settler = StockOutcomeSettler(store)
    async with _client(handler) as client:
        receipt = await settler.settle(client, now=NOW)
    assert receipt["graded"] == 1
    grade = settler.grades()[0]
    assert grade["venue_result"] == "yes"  # graded on published result
    assert grade["expiration_value"] == 7300.0
    assert grade["settlement_disputed"] == 1  # 7300 < strike, result yes
    assert grade["after_cost_edge"] is None  # Kalshi fee unknown


async def test_settle_leaves_unresolved_market_ungraded(tmp_path):
    store = _store(tmp_path)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    _seed_call(store, row)

    def handler(request):
        return httpx.Response(200, json={"market": dict(
            _kalshi_market(), result="", expiration_value="")})

    settler = StockOutcomeSettler(store)
    async with _client(handler) as client:
        receipt = await settler.settle(client, now=NOW)
    assert receipt == {"due": 1, "resolved": 0, "graded": 0}
    assert settler.grades() == []
    assert settler.due_count(NOW) == 1  # still due next cycle
