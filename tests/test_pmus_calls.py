"""PMUS baseline issuance (lane slice 2, 2026-12-01).

Pins the deterministic digital fair value, the trailing realized-vol
rule (no issue below 20 usable returns), the issuance band
[window_start+60s, window_end-60s], the frozen market price (BBO mid,
else last), and one-call-per-market idempotence through
UNIQUE(market_key, model).
"""
import asyncio
import math
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.pmus_calls import (
    MIN_VOL_SAMPLES,
    MODEL,
    PmusCalls,
    digital_fair_value,
    issue_eligible,
    normal_cdf,
    realized_vol_per_sqrt_second,
)
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.storage.hot import SQLiteHotStore

START = datetime(2026, 12, 1, 23, 15, 0, tzinfo=UTC)
END = datetime(2026, 12, 1, 23, 30, 0, tzinfo=UTC)
ISSUE_AT = START + timedelta(seconds=120)


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "pmus.sqlite")


def _seed(store, *, samples=40, level=100.0, bid=0.40, ask=0.44,
          last=0.41, window_start=START, window_end=END):
    recorder = PmusUpDownRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_markets (slug, market_id, family, "
            "asset, horizon, window_start, window_end, index_symbol, "
            "price_to_beat, rounding_dp, settlement_source, "
            "fee_coefficient, discovered_at) VALUES "
            "('cpc-btc-updown-15m-x', '1', 'crypto_updown', 'BTC', "
            "'15m', ?, ?, 'BRTI', 100.0, 2, "
            "'cf_benchmarks_rti:BRTI', 0.095, ?)",
            (window_start.isoformat(), window_end.isoformat(),
             START.isoformat()))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_markets").fetchone()[0]
        conn.execute(
            "INSERT INTO rival_pmus_market_snapshots (market_key, "
            "snapshot_at, best_bid, best_ask, last_price) VALUES "
            "(?, ?, ?, ?, ?)",
            (key, (START + timedelta(seconds=90)).isoformat(), bid, ask, last))
    base = START - timedelta(hours=2)
    levels = []
    for i in range(samples):
        levels.append({"asset": "BTC",
                       "level": level * (1.0 + 0.001 * math.sin(i / 3.0)),
                       "source": "coinbase_spot"})
        recorder.record_underlyings(
            levels[-1:], snapshot_at=base + timedelta(seconds=30 * i))
    return key


# -- fair value (pure) ---------------------------------------------------------


def test_normal_cdf_and_fair_value():
    assert normal_cdf(0.0) == pytest.approx(0.5)
    # Level above the strike with time/vol left: probability > 0.5.
    p = digital_fair_value(level=101.0, strike=100.0,
                           sigma_per_sqrt_second=0.0001, seconds_to_end=900)
    assert 0.5 < p < 1.0
    # Level at the strike: near 0.5 (slightly below, zero-drift digital).
    p_at = digital_fair_value(level=100.0, strike=100.0,
                              sigma_per_sqrt_second=0.0001,
                              seconds_to_end=900)
    assert p_at == pytest.approx(0.5, abs=0.05)
    # No time/vol left: degenerate to the comparison itself.
    assert digital_fair_value(level=101.0, strike=100.0,
                              sigma_per_sqrt_second=0.0,
                              seconds_to_end=0) == 1.0
    assert digital_fair_value(level=99.0, strike=100.0,
                              sigma_per_sqrt_second=0.0,
                              seconds_to_end=0) == 0.0
    with pytest.raises(ValueError):
        digital_fair_value(level=0.0, strike=100.0,
                           sigma_per_sqrt_second=0.1, seconds_to_end=10)


def test_realized_vol_min_samples():
    t0 = datetime(2026, 12, 1, 20, 0, 0, tzinfo=UTC)
    few = [(t0 + timedelta(seconds=30 * i), 100.0 + (i % 3))
           for i in range(MIN_VOL_SAMPLES)]  # 19 returns: too few
    assert realized_vol_per_sqrt_second(few) is None
    many = [(t0 + timedelta(seconds=30 * i), 100.0 + (i % 3))
            for i in range(MIN_VOL_SAMPLES + 5)]
    vol = realized_vol_per_sqrt_second(many)
    assert vol is not None and vol > 0


def test_issue_window_band():
    market = {"window_start": START.isoformat(), "window_end": END.isoformat()}
    assert not issue_eligible(market, START + timedelta(seconds=59))
    assert issue_eligible(market, START + timedelta(seconds=60))
    assert issue_eligible(market, END - timedelta(seconds=60))
    assert not issue_eligible(market, END - timedelta(seconds=59))
    assert not issue_eligible(market, END + timedelta(seconds=1))


# -- issuance ---------------------------------------------------------------------


def test_issue_records_frozen_call(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    calls = PmusCalls(store)
    receipt = asyncio.run(calls.issue(now=ISSUE_AT))
    assert receipt["issued"] == 1
    rows = calls.calls()
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL == "pmus-baseline-v1"
    assert row["market_price_at_issue"] == pytest.approx(0.42)  # mid
    assert row["price_kind"] == "mid"
    assert row["price_to_beat"] == pytest.approx(100.0)
    assert row["reference_kind"] == "coinbase_spot_proxy"
    assert row["direction"] in ("up", "down")
    assert row["features_sha256"]


def test_issue_idempotent(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    calls = PmusCalls(store)
    assert asyncio.run(calls.issue(now=ISSUE_AT))["issued"] == 1
    second = asyncio.run(calls.issue(now=ISSUE_AT + timedelta(seconds=30)))
    assert second["issued"] == 0
    assert len(calls.calls()) == 1


def test_issue_skips_when_vol_unmeasurable(tmp_path):
    store = _store(tmp_path)
    _seed(store, samples=5)
    calls = PmusCalls(store)
    receipt = asyncio.run(calls.issue(now=ISSUE_AT))
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["vol_unmeasurable"]


def test_issue_skips_outside_window(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    calls = PmusCalls(store)
    receipt = asyncio.run(calls.issue(now=START + timedelta(seconds=10)))
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["outside_issue_window"]


def test_issue_falls_back_to_last_price(tmp_path):
    store = _store(tmp_path)
    _seed(store, bid=None, ask=None, last=0.37)
    calls = PmusCalls(store)
    assert asyncio.run(calls.issue(now=ISSUE_AT))["issued"] == 1
    row = calls.calls()[0]
    assert row["price_kind"] == "last"
    assert row["market_price_at_issue"] == pytest.approx(0.37)
