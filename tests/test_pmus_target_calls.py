"""PMUS target baseline issuance (slice 5): Kou-lite first-passage math,
the frozen wedge/call rule, and one call per contract per UTC day.

The method label is honest by construction: no Kou calibration code
exists in-repo, so the baseline is the Kou (2002) DEJD at jump
intensity zero (GBM) with the ATM IV off the lane's own Deribit
surface snapshot, and every issued row's features say so.
"""
import asyncio
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from parlay_bot.perpetuals.pmus_target_calls import (
    METHOD,
    PmusTargetCalls,
    atm_implied_vol,
    call_decision,
    fee_amount,
    one_touch_probability,
    surface_spot,
)
from parlay_bot.perpetuals.pmus_targets import (
    PmusTargetsRecorder,
    surface_rows,
    target_market_row,
)
from parlay_bot.perpetuals.pmus_updown import parse_bbo
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus_targets"
NOW = datetime(2026, 12, 1, 23, 40, 0, tzinfo=UTC)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


# -- one-touch math sanity -------------------------------------------------------


def test_higher_strike_lower_hit_probability():
    probs = [one_touch_probability(spot=100.0, barrier=b, sigma=0.5,
                                   years=0.25, direction="up")
             for b in (110.0, 130.0, 160.0, 200.0)]
    assert all(a > b for a, b in itertools.pairwise(probs))
    assert all(0.0 < p < 1.0 for p in probs)


def test_longer_horizon_higher_hit_probability():
    probs = [one_touch_probability(spot=100.0, barrier=130.0, sigma=0.5,
                                   years=t, direction="up")
             for t in (0.02, 0.1, 0.5, 1.0)]
    assert all(a < b for a, b in itertools.pairwise(probs))


def test_down_barrier_mirrors_up():
    up = one_touch_probability(spot=100.0, barrier=125.0, sigma=0.5,
                               years=0.25, direction="up")
    down = one_touch_probability(spot=100.0, barrier=80.0, sigma=0.5,
                                 years=0.25, direction="down")
    assert down > up  # 80 is closer in log terms than 125
    assert one_touch_probability(spot=100.0, barrier=90.0, sigma=0.5,
                                 years=0.25, direction="down") > down


def test_barrier_already_reached_and_degenerate():
    assert one_touch_probability(spot=150.0, barrier=100.0, sigma=0.5,
                                 years=0.25, direction="up") == 1.0
    assert one_touch_probability(spot=50.0, barrier=100.0, sigma=0.5,
                                 years=0.25, direction="down") == 1.0
    assert one_touch_probability(spot=100.0, barrier=130.0, sigma=0.0,
                                 years=0.25, direction="up") == 0.0
    with pytest.raises(ValueError):
        one_touch_probability(spot=-1.0, barrier=130.0, sigma=0.5,
                              years=0.25, direction="up")


# -- wedge / call rule boundaries ---------------------------------------------------


def test_call_decision_boundaries():
    # fee at p=0.5 with the live 0.11 coefficient: 0.11*0.25 = 0.0275.
    fee = fee_amount(0.11, 0.5)
    assert fee == pytest.approx(0.0275)
    # 2.9pp wedge: below the 3pp bar, no call either side.
    assert call_decision(wedge=0.029, fee=0.001) is None
    assert call_decision(wedge=-0.029, fee=0.001) is None
    # 3.1pp wedge but net of fee below 2pp: no call.
    assert call_decision(wedge=0.031, fee=0.012) is None
    # 3.1pp wedge, net >= 2pp: cheap side only.
    assert call_decision(wedge=0.031, fee=0.010) == "no"
    assert call_decision(wedge=-0.031, fee=0.010) == "yes"
    # Exactly at both bars issues.
    assert call_decision(wedge=0.03, fee=0.01) == "no"
    # Unknown fee never issues.
    assert call_decision(wedge=0.50, fee=None) is None
    assert fee_amount(None, 0.5) is None


# -- surface helpers -------------------------------------------------------------------


def test_surface_helpers_from_live_fixture():
    rows, _ = surface_rows(_fixture("deribit_btc_summary.json"), asset="BTC")
    spot = surface_spot(rows)
    assert spot is not None and spot > 0
    atm = atm_implied_vol(rows, spot=spot,
                          window_end=datetime(2027, 1, 1, tzinfo=UTC))
    assert atm is not None and 0.05 < atm["sigma"] < 3.0


# -- issuance integration ----------------------------------------------------------------


def _seed(tmp_path, *, fee=0.11, bid=0.48, ask=0.52):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    recorder = PmusTargetsRecorder(store)
    from parlay_bot.perpetuals.pmus_targets import SERIES_SPECS
    spec = {s.asset: s for s in SERIES_SPECS}["BTC"]
    detail = _fixture("detail_btc_hit_monthly_low.json")
    row = target_market_row(spec, {"slug": detail["market"]["slug"]}, detail)
    if fee is None:
        row = dict(row, fee_coefficient=None)
        # record_market writes the row dict as given; emulate a market
        # whose detail carried no coefficient by direct update below.
    key = recorder.record_market(row, snapshot_at=NOW)
    if fee is None:
        with store.connect() as conn:
            conn.execute(
                "UPDATE rival_pmus_target_markets SET fee_coefficient="
                "NULL WHERE market_key=?", (key,))
    bbo = parse_bbo({"marketData": {
        "bestBid": {"value": str(bid)}, "bestAsk": {"value": str(ask)},
        "lastTradePx": {"value": "0.50"}, "state": "MARKET_STATE_OPEN"}})
    assert recorder.record_snapshot(key, bbo, snapshot_at=NOW)
    rows, _ = surface_rows(_fixture("deribit_btc_summary.json"), asset="BTC")
    assert recorder.record_surface(rows, snapshot_at=NOW)
    return store


def test_issue_cheap_side_and_freezes_features(tmp_path):
    store = _seed(tmp_path)
    calls = PmusTargetCalls(store)
    receipt = asyncio.run(calls.issue(now=NOW))
    assert receipt["issued"] == 1
    (call,) = calls.calls()
    # Market mid 0.50 vs a far-down 50k barrier: Yes is overpriced,
    # so the cheap side is No.
    assert call["direction"] == "no"
    assert call["method"] == METHOD
    assert call["issue_day"] == "2026-12-01"
    features = json.loads(call["features_json"])
    assert features["method"] == METHOD
    assert features["kou_full_calibration"] is False
    assert features["jump_intensity"] == 0.0
    assert features["fee_coefficient"] == 0.11
    assert abs(features["wedge"]) >= 0.03
    assert abs(features["wedge"]) - features["fee_at_issue_price"] >= 0.02
    import hashlib
    assert call["features_sha256"] == hashlib.sha256(
        call["features_json"].encode()).hexdigest()


def test_issue_is_one_per_contract_per_day(tmp_path):
    store = _seed(tmp_path)
    calls = PmusTargetCalls(store)
    assert asyncio.run(calls.issue(now=NOW))["issued"] == 1
    assert asyncio.run(calls.issue(now=NOW))["issued"] == 0
    assert len(calls.calls()) == 1


def test_issue_skips_when_fee_unknown(tmp_path):
    store = _seed(tmp_path, fee=None)
    calls = PmusTargetCalls(store)
    receipt = asyncio.run(calls.issue(now=NOW))
    assert receipt["issued"] == 0
    assert set(receipt["skipped"].values()) == {"fee_unknown"}


def test_issue_skips_without_surface(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    recorder = PmusTargetsRecorder(store)
    from parlay_bot.perpetuals.pmus_targets import SERIES_SPECS
    spec = {s.asset: s for s in SERIES_SPECS}["BTC"]
    detail = _fixture("detail_btc_hit_monthly_low.json")
    row = target_market_row(spec, {"slug": detail["market"]["slug"]}, detail)
    key = recorder.record_market(row, snapshot_at=NOW)
    bbo = parse_bbo(_fixture("bbo_btc_hit_monthly_low.json"))
    assert recorder.record_snapshot(key, bbo, snapshot_at=NOW)
    calls = PmusTargetCalls(store)
    receipt = asyncio.run(calls.issue(now=NOW))
    assert receipt["issued"] == 0
    assert set(receipt["skipped"].values()) == {"no_surface_snapshot"}
