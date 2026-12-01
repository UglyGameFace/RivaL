"""Factory sweep runner proof (FACTORY-SPEC step 4).

A fixture run trains the 4 ordinary families plus the registry
variants with failure isolation: one poisoned variant fails, its peers
still publish; trial rows exist for every variant; holdout rows are
excluded from variant frames; the daily track logs its readiness skip.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from parlay_bot.research import archive_training, factory_trials, gbm_training, weekly_archive


def _frames():
    idx = pd.date_range("2026-10-20", "2026-12-01", freq="5min", tz="UTC")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)
    return {"binance|BTC": (candles, candles)}


@pytest.mark.asyncio
async def test_sweep_trains_variants_with_failure_isolation(tmp_path, monkeypatch):
    seen_frames = {}

    def fit(module, frames, training, **kwargs):
        if module is gbm_training:
            return {"gates_passed": False, "gate_failures": ["fixture"]}, None, "blocked"
        if module is archive_training and "groups_off" in kwargs:
            seen_frames["variant"] = frames
            # M7 keeps candle+multi_horizon; M3 is not in the BTC lane.
            model = {"schema": "rival-archive-model-v1", "family": "archive_v1",
                     "provenance": {"provider_sha256_by_month": {"2026-10": "a" * 64}}}
            return {"gates_passed": True, "gate_failures": []}, model, "passed"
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

    # The M7 variant published a stamped model + report.
    model = json.loads(
        (out / "factory_m7_vol_compression_v1-BTC-5m-model.json").read_text())
    assert model["factory"] == {"method_id": "M7",
                                "family": "factory_m7_vol_compression_v1"}
    assert model["provenance"]["holdout_excluded"] is True
    # The variant's training window records the DERIVED boundary it
    # actually trained under (sweep fix after the 2026-12-01 proof
    # run): the fixture's latest permitted bar is 2026-12-01 00:00
    # (the manifest locks Nov 3-30), so train_end = latest - 28d.
    assert model["provenance"]["training_window"]["end"] == "2026-11-03 00:00:00+00:00"

    # Holdout rows (2026-11-03..2026-11-30) were excluded from the fit frames.
    variant_candles = seen_frames["variant"]["binance|BTC"][0]
    assert not ((variant_candles.index >= "2026-11-03")
                & (variant_candles.index <= "2026-11-30T23:59:59Z")).any()

    rows = factory_trials.read_trials(out / "factory-trials.jsonl")
    by_family = {}
    for row in rows:
        by_family.setdefault(row["family"], []).append(row)
    # Ordinary families recorded (step 2) plus every registry variant.
    assert by_family["archive_v1"][0]["outcome"] == "blocked"
    assert by_family["factory_m7_vol_compression_v1"][0]["outcome"] == "passed"
    assert by_family["factory_m7_vol_compression_v1"][0]["method_id"] == "M7"
    for daily in ("factory_m2a_basis_daily_v1", "factory_m6_funding_extremes_v1"):
        assert by_family[daily][0]["outcome"] == "blocked"
        assert by_family[daily][0]["gate_failures"] == [
            "daily_track: insufficient_context_history"]
    # M3 has no BTC lane, so it is not fit in this run.
    assert "factory_m3_btc_leads_alts_v1" not in by_family
