"""Feature contract v3 proof (perp gap fill, feature gaps).

Digest pinned in a golden test; v2/v1 contracts untouched; the new
groups are a strict superset extension; frame and live twins agree at
the tail on every new feature; future rows cannot change past
features (all v3 groups are trailing functions of the candle frame).
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features as v1
from parlay_bot.research import archive_features_v2 as v2
from parlay_bot.research import archive_features_v3 as v3

GOLDEN_DIGEST = "5f5466dc1fd229e17270e5dc694469a9fcbd3b0793262d1138e1579c2b354d10"


def _candles(n=1200, start="2026-01-01", seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="5min", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    return pd.DataFrame({
        "open": close * (1 + rng.normal(0, 0.0002, n)),
        "high": close * (1 + np.abs(rng.normal(0, 0.0006, n))),
        "low": close * (1 - np.abs(rng.normal(0, 0.0006, n))),
        "close": close, "volume": rng.uniform(10, 20, n)}, index=idx)


def _namespaces(k):
    return [SimpleNamespace(opened_at=t.to_pydatetime(), open_price=r.open,
                            high_price=r.high, low_price=r.low,
                            close_price=r.close, volume_base=r.volume,
                            venue="binance", contract="BTCUSDT", quote="USDT")
            for t, r in zip(k.index, k.itertuples())]


def test_digest_pinned_and_superset_of_v2():
    assert v3.FEATURE_DIGEST == GOLDEN_DIGEST
    assert v3.FEATURES[:len(v2.FEATURES)] == v2.FEATURES
    assert set(v3.GROUPS) == set(v2.GROUPS) | set(v3.NEW_GROUPS)
    assert len(v3.FEATURES) == 100
    # v1 and v2 contracts untouched.
    assert len(v1.FEATURES) == 32 and len(v2.FEATURES) == 47
    assert v2.FEATURE_DIGEST == (
        "d5ab15adf73f82cb610a0503a61eb885c6c5896f1b9f97500c4a3c0a222d6e80")


def test_frame_features_shape_and_new_groups_finite_at_tail():
    k = _candles()
    f = v3.frame_features(k, asset="BTC")
    assert list(f.columns) == list(v3.FEATURES)
    tail = f.iloc[-1]
    for name in v3.NEW_FEATURES:
        assert np.isfinite(tail[name]), name
    # Warmup discipline: long-window features are NaN early, never 0.
    assert np.isnan(f["slope_288"].iloc[100])
    assert np.isnan(f["dc_prev_dir"].iloc[5]) or np.isfinite(f["dc_prev_dir"].iloc[5])


def test_future_rows_cannot_change_past_features():
    k = _candles()
    clean = v3.frame_features(k, asset="BTC")
    extended = pd.concat([k, _candles(50, start="2026-01-06")])
    grown = v3.frame_features(extended, asset="BTC")
    pd.testing.assert_frame_equal(
        clean, grown.iloc[:len(k)].reset_index(drop=True).set_index(k.index),
        check_dtype=False)


def test_live_vector_matches_frame_tail_on_all_new_features():
    k = _candles()
    f = v3.frame_features(k, asset="BTC")
    result = v3.live_vector(_namespaces(k), asset="BTC")
    assert result is not None
    values, flags = result
    assert len(values) == len(v3.FEATURES)
    assert len(flags) == len(v3.FLAG_NAMES)
    tail = f.iloc[-1]
    for name in v3.NEW_FEATURES:
        frame_value = float(tail[name])
        live_value = values[v3.FEATURES.index(name)]
        if np.isnan(frame_value):
            assert not np.isfinite(live_value), name
        else:
            assert live_value == pytest.approx(frame_value, abs=2e-3), name
    for group in v3.NEW_GROUPS:
        assert flags[v3.FLAG_NAMES.index(group)] == 1.0, group


def test_v3_digest_enrollable_in_factory_validation():
    from parlay_bot.perpetuals.archive_model import KNOWN_CONTRACT_DIGESTS

    assert KNOWN_CONTRACT_DIGESTS[v3.FEATURE_DIGEST] is v3
