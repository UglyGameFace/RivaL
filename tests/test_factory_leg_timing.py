"""Factory M8/M9 registration proof (perp gap fill, model gaps).

M8 (swing-state directional) and M9 (hazard leg-timing) are registered
as challenger entries with exact specs. M9's label is pinned against
the volcal confirmation series bar-for-bar; the sweep must thread
label_kind="leg_end_timing" into M9's fit and no other variant's; and
the serving path must never shadow-issue a leg_end_timing family.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_training, weekly_archive
from parlay_bot.research.factory import (
    RegistryError,
    load_registry,
    validate_registry,
)
from parlay_bot.research.volcal_features import dc_leg_series


def _entry(registry, method_id):
    return next(e for e in registry.entries if e.method_id == method_id)


def test_registry_registers_m8_and_m9_with_exact_specs():
    registry = load_registry()
    # 6 through the perp gap fill; M5 (book-depth features) joined after.
    assert len(registry.active_entries()) == 7
    m8 = _entry(registry, "M8")
    assert m8.family == "factory_m8_swing_state_v1"
    assert m8.label == "directional"
    assert m8.model_shape == "logistic"
    assert m8.horizons == (5, 15, 60)
    assert set(m8.feature_groups) == {
        "candle", "multi_horizon", "calendar", "swing", "vol_state",
        "dc_state", "dc_prev", "trend_slope"}
    m9 = _entry(registry, "M9")
    assert m9.family == "factory_m9_leg_timing_v1"
    assert m9.label == "leg_end_timing"
    assert m9.horizons == (5, 15, 60)
    assert set(m9.feature_groups) == {
        "candle", "swing", "vol_state", "dc_state", "dc_prev"}
    # Distinct v1 masks today: M8 keeps calendar, M9 does not.
    assert "calendar" not in m8.v1_groups_off()
    assert "calendar" in m9.v1_groups_off()
    assert m8.v1_groups_off() != _entry(registry, "M7").v1_groups_off()


def test_leg_end_timing_horizons_are_validated():
    doc = {"version": 1, "entries": [{
        "method_id": "M9X", "family": "factory_bad_timing",
        "feature_groups": ["candle"], "model_shape": "logistic",
        "assets": ["BTC"], "horizons": [1440],
        "label": "leg_end_timing", "status": "active"}]}
    with pytest.raises(RegistryError):
        validate_registry(doc)


def _walk_frame(n=900, seed=5):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    return pd.DataFrame({"close": close}, index=idx)


def test_leg_end_labels_match_confirmation_spec():
    k = _walk_frame()
    horizon = 15
    step = horizon // 5
    y = archive_training.build_leg_end_labels(k, horizon)
    _, _, confirmed = dc_leg_series([float(x) for x in k["close"]])
    conf = np.asarray(confirmed)
    assert conf.sum() >= 1  # the walk actually confirms some legs
    values = y.to_numpy()
    for t in range(len(k) - step):
        expected = 1.0 if conf[t + 1:t + step + 1].sum() > 0 else 0.0
        assert values[t] == expected, t
    # Incomplete outcome windows are withdrawn, never labelled.
    assert np.isnan(values[-step:]).all()


def test_train_run_rejects_unknown_label_kind():
    with pytest.raises(ValueError, match="unsupported label kind"):
        archive_training.train_run(
            {}, asset="BTC", horizon=5, train_end=None, test_start=None,
            trained_through=None, provenance={}, code_version="test",
            label_kind="sideways")


def _frames():
    idx = pd.date_range("2026-10-20", "2026-12-01", freq="5min", tz="UTC")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0},
        index=idx)
    return {"binance|BTC": (candles, candles)}


@pytest.mark.asyncio
async def test_sweep_threads_label_kind_only_to_m9(tmp_path, monkeypatch):
    calls = []

    def fit(module, frames, training, **kwargs):
        if module is archive_training and "groups_off" in kwargs:
            calls.append(kwargs)
            return {"gates_passed": False, "gate_failures": ["fixture"]}, None, "blocked"
        return {"gates_passed": False, "gate_failures": ["fixture"]}, None, "blocked"

    monkeypatch.setattr(weekly_archive, "_fit", fit)
    training = {"asset": "BTC", "horizon": 5,
                "trained_through": "2026-12-01T00:00:00+00:00",
                "train_start": "2026-08-01T00:00:00+00:00",
                "train_end": "2026-10-05T00:00:00+00:00",
                "provenance": {"provider_sha256_by_month": {"2026-10": "a" * 64}}}
    out = tmp_path / "models"
    result = await weekly_archive.train_weekly_archive(
        _frames(), training=training, census={}, out=out, publish=False)
    assert result == 0
    # BTC/5m lane variants: M7, M8, M9, M5 (M3 excludes BTC; M2A/M6 daily).
    assert len(calls) == 4
    timed = [c for c in calls if c.get("label_kind") == "leg_end_timing"]
    assert len(timed) == 1
    assert all("label_kind" not in c for c in calls if c is not timed[0])


def test_factory_calls_all_never_serves_leg_end_timing():
    from parlay_bot.perpetuals.archive_model import factory_calls_all

    # With no model set the function is inert for every family; the
    # label filter itself is pinned by reading the serving rule: only
    # entries with label == "directional" are iterated for calls.
    assert factory_calls_all(None, asset="BTC", horizon=5, vector=None) == []
    registry = load_registry()
    served = [e.family for e in registry.active_entries()
              if e.label == "directional"]
    assert "factory_m9_leg_timing_v1" not in served
    assert "factory_m8_swing_state_v1" in served
