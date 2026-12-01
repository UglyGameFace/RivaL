"""Feature contract v2 proof (FACTORY-SPEC step 3).

Digest pinned in a golden test; v1 contract untouched; the leakage
test proves future perp-context / prediction-market rows cannot change
past features; the market_store read APIs never return future rows.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features as v1
from parlay_bot.research import archive_features_v2 as v2

GOLDEN_DIGEST = "d5ab15adf73f82cb610a0503a61eb885c6c5896f1b9f97500c4a3c0a222d6e80"


def _candles(n=600, start="2026-01-01", seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="5min", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    return pd.DataFrame({
        "open": close, "high": close * 1.001, "low": close * 0.999,
        "close": close, "volume": rng.uniform(10, 20, n)}, index=idx)


def _contexts(k, *, future=False):
    rows = []
    for venue, fund in (("bitget", 0.0001), ("deribit", 0.0002), ("kucoin", 0.00015)):
        for t in k.index[::12]:
            rows.append({"venue": venue, "observed_at": t.isoformat(),
                         "mark_price": 100.5, "oracle_price": 100.0,
                         "funding_rate": fund, "open_interest_base": 50.0})
    if future:
        t = k.index[-1] + pd.Timedelta(days=2)
        rows.append({"venue": "bitget", "observed_at": t.isoformat(),
                     "mark_price": 999.0, "oracle_price": 1.0,
                     "funding_rate": 9.9, "open_interest_base": 1e9})
    return rows


def _market(k, *, future=False):
    points = {"polymarket": [], "kalshi": []}
    for t in k.index[::12]:
        points["polymarket"].append(
            {"at": t.isoformat(), "observed_at": t.isoformat(), "price": 0.55})
        points["kalshi"].append(
            {"at": t.isoformat(), "observed_at": t.isoformat(), "price": 0.50})
    if future:
        t = (k.index[-1] + pd.Timedelta(days=2)).isoformat()
        points["polymarket"].append({"at": t, "observed_at": t, "price": 0.99})
    return points


def test_digest_pinned_and_superset_of_v1():
    assert v2.FEATURE_DIGEST == GOLDEN_DIGEST
    assert v2.FEATURES[:len(v1.FEATURES)] == v1.FEATURES
    assert set(v2.GROUPS) == set(v1.GROUPS) | set(v2.NEW_GROUPS)
    # v1 contract untouched.
    assert v1.FEATURE_CONTRACT == "archive-candle-premium-calendar-v1"
    assert len(v1.FEATURES) == 32


def test_frame_features_shape_and_groups_present():
    k = _candles()
    f = v2.frame_features(k, asset="BTC", contexts=_contexts(k), market=_market(k),
                          venues={"bitget": k["close"], "deribit": k["close"] * 1.001})
    assert list(f.columns) == list(v2.FEATURES)
    tail = f.iloc[-1]
    assert np.isfinite(tail["pc_funding"]) and np.isfinite(tail["pc_basis"])
    assert tail["pm_prob"] == pytest.approx(0.55)
    assert tail["pm_kalshi_gap"] == pytest.approx(0.05)
    assert np.isfinite(tail["btc_ret_24"]) and np.isfinite(tail["range_compression"])


def test_future_rows_cannot_change_past_features():
    k = _candles()
    clean = v2.frame_features(k, asset="BTC", contexts=_contexts(k), market=_market(k))
    poisoned = v2.frame_features(k, asset="BTC", contexts=_contexts(k, future=True),
                                 market=_market(k, future=True))
    pd.testing.assert_frame_equal(clean, poisoned)


def test_late_observed_market_point_is_not_knowable_early():
    k = _candles()
    market = _market(k)
    # A point stamped at bar 100 but only observed at bar 500 must not
    # appear in features before bar 500.
    late_at = k.index[100]
    late_obs = k.index[500]
    market["polymarket"] = [
        {"at": late_at.isoformat(), "observed_at": late_obs.isoformat(), "price": 0.9}]
    market["kalshi"] = []
    f = v2.frame_features(k, asset="BTC", market=market)
    assert np.isnan(f["pm_prob"].iloc[499])
    assert f["pm_prob"].iloc[500] == pytest.approx(0.9)


def test_live_vector_matches_frame_tail():
    k = _candles()
    f = v2.frame_features(k, asset="BTC", contexts=_contexts(k), market=_market(k))
    from types import SimpleNamespace

    candles = [SimpleNamespace(opened_at=t.to_pydatetime(), open_price=r.open,
                               high_price=r.high, low_price=r.low,
                               close_price=r.close, volume_base=r.volume,
                               venue="binance", contract="BTCUSDT", quote="USDT")
               for t, r in zip(k.index, k.itertuples())]
    result = v2.live_vector(
        candles, asset="BTC",
        perp_context={"funding": 0.00015, "funding_chg_24h": 0.0,
                      "funding_xdisp": 0.00004, "basis": 0.005, "oi_chg_24h": 0.0},
        market_probs={"polymarket": 0.55, "kalshi": 0.50})
    assert result is not None
    values, flags = result
    assert len(values) == len(v2.FEATURES) and len(flags) == len(v2.FLAG_NAMES)
    tail = f.iloc[-1]
    for name in ("btc_ret_3", "btc_ret_24", "range_compression", "pm_prob", "pc_basis"):
        assert values[v2.FEATURES.index(name)] == pytest.approx(
            float(tail[name]), abs=1e-4), name
    assert flags[v2.FLAG_NAMES.index("perp_context")] == 1.0
    assert flags[v2.FLAG_NAMES.index("cross_venue")] == 0.0


def test_market_store_context_readers_are_point_in_time(tmp_path):
    from parlay_bot.perpetuals.market_store import (
        PerpetualMarketStore,
        context_history,
        read_contexts,
    )
    from parlay_bot.storage.hot import SQLiteHotStore

    store = SQLiteHotStore(tmp_path / "ctx.sqlite")
    try:
        market = PerpetualMarketStore(store)
        market.initialize()
        with store.connect() as conn:
            for day in ("2026-11-01", "2026-11-02", "2026-12-25"):
                conn.execute(
                    "INSERT INTO perp_market_contexts VALUES (?,?,?,?,?,?,?,?)",
                    ("bitget", "BTCUSDT", "USDT", f"{day}T00:00:00+00:00",
                     100.5, 100.0, 0.0001, 50.0))
        rows = read_contexts(store, until="2026-11-15T00:00:00+00:00")
        assert len(rows) == 2
        assert all(r["observed_at"] <= "2026-11-15" for r in rows)
        history = context_history(store)
        assert history["venues"]["bitget"]["days"] == 3
        assert history["venues_with_28_days"] == 0
    finally:
        store.close()
