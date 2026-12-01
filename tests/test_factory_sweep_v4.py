"""Factory sweep contract-v4 wiring (FACTORY migration PR 2 + M5 join).

The sweep builds contract-v4 frames once per lane and fits every
registry variant with native v4 masks. (Contract v4 is the v3
superset plus the book_depth group; these proofs began as the v3
wiring proofs and moved with the sweep's contract.) Two proofs:

- a capturing ``_fit`` stub pins the wiring: v4 frames (115 features),
  the contract object, ``allow_all_groups``, per-entry native masks,
  holdout exclusion, M5's book_depth group named unavailable when no
  depth frames are supplied (not silently dropped), and v4-digest
  trial rows;
- an UNMOCKED run of ``_sweep_factory`` drives the real
  ``archive_training.train_run`` for every BTC-lane variant -- the
  coverage whose absence hid the masking bug: before this migration
  every variant fit raised inside ``_masked_features`` and recorded
  trial outcome "error".
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features_v4 as v4
from parlay_bot.research import factory_trials, weekly_archive
from parlay_bot.research.factory import load_registry

PROV = {"provider_sha256_by_month": {"2025-01": "a" * 64},
        "months_without_provider_hash": []}


def _entry(registry, method_id):
    return next(e for e in registry.entries if e.method_id == method_id)


def _constant_frames():
    idx = pd.date_range("2026-10-20", "2026-12-01", freq="5min", tz="UTC")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)
    return {"binance|BTC": (candles, candles)}


@pytest.mark.asyncio
async def test_sweep_wires_v4_frames_masks_and_trial_digests(tmp_path, monkeypatch):
    seen = {}

    def fit(module, frames, training, **kwargs):
        if "groups_off" in kwargs:
            seen.setdefault("calls", []).append(kwargs)
            seen["frames"] = frames
            seen["training"] = training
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
        _constant_frames(), training=training, census={}, out=out, publish=False)
    assert result == 0

    registry = load_registry()
    # BTC/5m lane variants: M7, M8, M9, M5 -- each fit exactly once,
    # under the v4 contract with its native mask.
    assert len(seen["calls"]) == 4
    for call in seen["calls"]:
        assert call["contract"] is v4
        assert call["allow_all_groups"] is True
    m7_call = next(c for c in seen["calls"]
                   if c["groups_off"] == _entry(registry, "M7").groups_off_for(v4))
    assert "label_kind" not in m7_call
    m9_calls = [c for c in seen["calls"] if c.get("label_kind") == "leg_end_timing"]
    assert len(m9_calls) == 1
    assert m9_calls[0]["groups_off"] == _entry(registry, "M9").groups_off_for(v4)

    # Frames are v4: 115 features, built once from holdout-excluded candles.
    candles, features = seen["frames"]["binance|BTC"]
    assert list(features.columns) == list(v4.FEATURES)
    assert not ((candles.index >= "2026-11-03")
                & (candles.index <= "2026-11-30T23:59:59Z")).any()

    # Variant split boundaries derive from the excluded frames (the
    # run-level ones point into the locked holdout): same 28d/14d
    # scheme, anchored at the latest permitted bar.
    latest = features.index.max()
    assert seen["training"]["train_end"] == latest - pd.Timedelta(days=28)
    assert seen["training"]["test_start"] == latest - pd.Timedelta(days=14)

    # M5's book_depth group is named unavailable in its report (no
    # depth frames were supplied to this run), and every factory
    # trial row is stamped with the v4 digest.
    m5_report = json.loads(
        (out / "factory_m5_book_depth_v1-BTC-5m-report.json").read_text())
    assert m5_report["feature_groups_unavailable"] == ["book_depth"]
    rows = factory_trials.read_trials(out / "factory-trials.jsonl")
    factory_rows = [r for r in rows if r["family"].startswith("factory_")]
    assert factory_rows
    for row in factory_rows:
        if row["outcome"] == "blocked":  # daily track: no fit, no digest
            continue
        assert row["feature_digest"] == v4.FEATURE_DIGEST


def _walk_frame(n=14000, seed=3):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="5min", tz="UTC")
    r = np.zeros(n)
    for t in range(1, n):
        r[t] = 0.6 * r[t - 1] + rng.normal(0, 0.0015)
    close = 100 * np.exp(np.cumsum(r))
    volume = 1000 * (1 + np.abs(r) * 5000)
    return pd.DataFrame(
        {"open": np.concatenate([[close[0]], close[:-1]]),
         "high": close * 1.0002, "low": close * 0.9998, "close": close,
         "volume": volume, "trades": 10, "taker_buy_volume": volume * 0.5,
         "count": 100, "prem": 0.0001, "fund": 0.0001},
        index=idx)


@pytest.mark.asyncio
async def test_sweep_factory_unmocked_train_run_completes_variants(tmp_path):
    frames = {}
    for venue, seed in (("binance", 1), ("bitget", 2)):
        k = _walk_frame(seed=seed)
        frames[f"{venue}|BTC"] = (k, k)
    # Run-level boundaries deliberately sit AFTER the frames end --
    # the production shape, where they are computed from data the
    # variants may not see. The sweep must derive usable boundaries
    # from the permitted frames instead of blocking on empty splits.
    training = {"asset": "BTC", "horizon": 5,
                "train_end": datetime(2025, 3, 1, tzinfo=UTC),
                "test_start": datetime(2025, 3, 15, tzinfo=UTC),
                "trained_through": "2025-02-18T00:00:00+00:00",
                "provenance": PROV, "code_version": "test-sha"}
    out = tmp_path / "models"
    await weekly_archive._sweep_factory(
        load_registry(), common=frames, training=training, census={},
        out=out, drive=None, asset="BTC", horizon=5, run_id="v4-proof")

    rows = factory_trials.read_trials(out / "factory-trials.jsonl")
    by_family = {r["family"]: r for r in rows}
    # The pre-migration sweep recorded "error" for every one of these
    # (the mask raised before any fit). Now each fit completes the
    # real trainer: passed or rejected on gates -- never an exception
    # outcome, never an empty-split block.
    for family in ("factory_m7_vol_compression_v1", "factory_m8_swing_state_v1",
                   "factory_m9_leg_timing_v1", "factory_m5_book_depth_v1"):
        assert by_family[family]["outcome"] in ("passed", "rejected"), \
            by_family[family]
        assert by_family[family]["feature_digest"] == v4.FEATURE_DIGEST
    for family in ("factory_m2a_basis_daily_v1", "factory_m6_funding_extremes_v1"):
        assert by_family[family]["outcome"] == "blocked"

    m9_report = json.loads(
        (out / "factory_m9_leg_timing_v1-BTC-5m-report.json").read_text())
    assert m9_report["label_kind"] == "leg_end_timing"
    assert m9_report["feature_contract"] == v4.FEATURE_CONTRACT
    m5_report = json.loads(
        (out / "factory_m5_book_depth_v1-BTC-5m-report.json").read_text())
    assert m5_report["feature_groups_unavailable"] == ["book_depth"]
    assert m5_report["feature_contract"] == v4.FEATURE_CONTRACT


@pytest.mark.asyncio
async def test_sweep_factory_fits_despite_locked_trailing_holdout(
        tmp_path, monkeypatch):
    """Production regression: the run-level test_start lands inside
    the trailing locked holdout window (the 2026-12-01 live proof
    run blocked every variant with "split too small: test=0").
    Variants must still complete real fits on pre-holdout data, and
    no fitted split may reach into the locked window."""
    from parlay_bot.research import factory_holdout

    frame = _walk_frame(n=26000, seed=5)
    latest = frame.index.max()
    window = factory_holdout.HoldoutWindow(
        start=latest - pd.Timedelta(days=28),
        end=latest + pd.Timedelta(days=1),
        frame_index_sha256="0" * 64)
    manifest = factory_holdout.HoldoutManifest(version=1, windows=(window,))
    monkeypatch.setattr(factory_holdout, "load_manifest", lambda path=None: manifest)

    training = {"asset": "BTC", "horizon": 5,
                "train_end": latest - pd.Timedelta(days=28),
                "test_start": latest - pd.Timedelta(days=14),
                "trained_through": str(latest),
                "provenance": PROV, "code_version": "test-sha"}
    out = tmp_path / "models"
    await weekly_archive._sweep_factory(
        load_registry(), common={"binance|BTC": (frame, frame)},
        training=training, census={}, out=out, drive=None,
        asset="BTC", horizon=5, run_id="locked-tail")

    rows = factory_trials.read_trials(out / "factory-trials.jsonl")
    by_family = {r["family"]: r for r in rows}
    for family in ("factory_m7_vol_compression_v1", "factory_m9_leg_timing_v1"):
        assert by_family[family]["outcome"] in ("passed", "rejected"), \
            by_family[family]
        assert by_family[family]["feature_digest"] == v4.FEATURE_DIGEST
    m7_report = json.loads(
        (out / "factory_m7_vol_compression_v1-BTC-5m-report.json").read_text())
    assert pd.Timestamp(m7_report["evaluation"]["test_from"]) < window.start
