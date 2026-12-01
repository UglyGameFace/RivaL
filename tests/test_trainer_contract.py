"""Trainer contract parameterization (factory migration PR 1).

The factory sweep could not complete any registry variant fit: every
active entry's v1 mask includes groups outside the trainer's legacy
ablation pair, so ``_masked_features`` raised and the sweep recorded
trial outcome "error" for all of them (the sweep tests stubbed the
fit, so nothing caught it). These tests pin the contract plumbing
that fixes it: registry masks resolve natively under contract v3,
the trainer validates/serves contract-aware, and the v1 default path
is bit-identical.
"""
from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features as v1
from parlay_bot.research import archive_features_v3 as v3
from parlay_bot.research import archive_training, factory_trials
from parlay_bot.research.factory import RegistryError, load_registry

PROV = {
    "provider_sha256_by_month": {"2025-01": "a" * 64},
    "months_without_provider_hash": [],
}


def _entry(registry, method_id):
    return next(e for e in registry.entries if e.method_id == method_id)


# --- the masking bug, pinned -------------------------------------------

def test_legacy_mask_still_rejects_non_pair_groups():
    assert archive_training._masked_features(("premium",)) == tuple(
        v1.FEATURES[i] for i in v1.GROUPS["premium"])
    with pytest.raises(ValueError, match="unsupported archive feature ablation"):
        archive_training._masked_features(("calendar",))


def test_every_registry_v1_mask_raises_under_the_legacy_call():
    # The measured defect: M3/M7/M8/M9 all mask groups outside the
    # legacy pair, so the pre-migration sweep errored every variant.
    registry = load_registry()
    for method_id in ("M3", "M7", "M8", "M9"):
        with pytest.raises(ValueError, match="unsupported archive feature ablation"):
            archive_training._masked_features(_entry(registry, method_id).v1_groups_off())


def test_registry_masks_resolve_natively_under_v3():
    registry = load_registry()
    for method_id in ("M3", "M7", "M8", "M9"):
        entry = _entry(registry, method_id)
        off = entry.groups_off_for(v3)
        assert set(off) == set(v3.GROUPS) - set(entry.feature_groups)
        names = archive_training._masked_features(off, v3, allow_all_groups=True)
        expected = tuple(
            v3.FEATURES[i] for group in off for i in v3.GROUPS[group])
        assert names == expected
        kept = {n for n in v3.FEATURES if n not in names}
        assert kept == {v3.FEATURES[i]
                        for group in entry.feature_groups
                        for i in v3.GROUPS[group]}


def test_groups_off_for_rejects_contract_missing_registry_groups():
    registry = load_registry()
    m7 = _entry(registry, "M7")  # keeps vol_compression, absent in v1
    with pytest.raises(RegistryError, match="vol_compression"):
        m7.groups_off_for(v1)


# --- contract-aware validate / serve ------------------------------------

def _v3_doc() -> dict:
    registry = load_registry()
    m9 = _entry(registry, "M9")
    return {
        "schema": "rival-archive-model-v1",
        "family": "archive_v1",
        "model_version": "archive-offline-v3",
        "feature_contract": v3.FEATURE_CONTRACT,
        "features": list(v3.FEATURES),
        "feature_digest": v3.FEATURE_DIGEST,
        "feature_groups_off": list(m9.groups_off_for(v3)),
        "weights": [0.0] * (len(v3.FEATURES) + 1),
        "standardizer": {"mean": [0.0] * len(v3.FEATURES),
                         "std": [1.0] * len(v3.FEATURES)},
        "calibration": {"status": "evaluated", "a": 1.0, "b": 0.0},
        "provenance": PROV,
        "gates_passed": True,
        "evaluation_status": "held-out evaluated",
        "trained_through": "2025-01-01T00:00:00+00:00",
    }


def test_validate_is_contract_aware():
    doc = _v3_doc()
    assert archive_training.validate(doc, contract=v3) is doc
    # The same document must fail the v1 import path closed.
    with pytest.raises(ValueError):
        archive_training.validate(doc)
    assert archive_training.usable(
        doc, now=datetime(2025, 3, 2, tzinfo=UTC), contract=v3)
    assert not archive_training.usable(doc, now=datetime(2025, 3, 2, tzinfo=UTC))


def test_probability_serves_a_v3_vector():
    doc = _v3_doc()
    # Zero weights + identity Platt => the serve clamp midpoint.
    assert archive_training.probability(doc, [0.25] * len(v3.FEATURES),
                                        contract=v3) == pytest.approx(0.5)
    # The v1 default path refuses the v3 document (identity mismatch).
    with pytest.raises(ValueError, match="identity mismatch"):
        archive_training.probability(doc, [0.25] * len(v3.FEATURES))


# --- train_run contract plumbing -----------------------------------------

def _walk_frame(n=6000, seed=3):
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


def _v3_frames():
    out = {}
    for venue, seed in (("binance", 1), ("bitget", 2)):
        k = _walk_frame(seed=seed)
        out[f"{venue}|BTC"] = (k, v3.frame_features(k, None, "BTC"))
    return out


def _splits():
    return (datetime(2025, 1, 15, tzinfo=UTC), datetime(2025, 1, 20, tzinfo=UTC),
            "2025-01-21T00:00:00+00:00")


def test_train_run_v3_contract_plumbing():
    registry = load_registry()
    m7 = _entry(registry, "M7")
    train_end, test_start, through = _splits()
    result = archive_training.train_run(
        _v3_frames(), asset="BTC", horizon=5,
        train_end=train_end, test_start=test_start, trained_through=through,
        provenance=PROV, code_version="test-sha",
        groups_off=m7.groups_off_for(v3),
        contract=v3, allow_all_groups=True)
    report = result["report"]
    assert report["feature_contract"] == v3.FEATURE_CONTRACT
    assert report["feature_groups_off"] == list(m7.groups_off_for(v3))
    if result["artifact"] is not None:
        doc = archive_training.validate(result["artifact"], contract=v3)
        assert doc["feature_digest"] == v3.FEATURE_DIGEST
        assert doc["model_version"] == "archive-offline-v3"
        assert len(doc["weights"]) == len(v3.FEATURES) + 1
        assert set(doc["feature_sources"]) == set(v3.FEATURES)
        with pytest.raises(ValueError):
            archive_training.validate(result["artifact"])


def test_train_run_default_contract_is_v1_unchanged():
    frames = {}
    for venue, seed in (("binance", 1), ("bitget", 2)):
        k = _walk_frame(seed=seed)
        frames[f"{venue}|BTC"] = (k, v1.frame_features(k, None, "BTC"))
    train_end, test_start, through = _splits()
    result = archive_training.train_run(
        frames, asset="BTC", horizon=5,
        train_end=train_end, test_start=test_start, trained_through=through,
        provenance=PROV, code_version="test-sha")
    assert result["report"]["feature_contract"] == v1.FEATURE_CONTRACT
    if result["artifact"] is not None:
        doc = archive_training.validate(result["artifact"])
        assert doc["feature_digest"] == v1.FEATURE_DIGEST
        assert doc["model_version"] == v1.MODEL_VERSION


def test_m9_leg_end_labels_through_train_run_with_v3_contract():
    registry = load_registry()
    m9 = _entry(registry, "M9")
    train_end, test_start, through = _splits()
    result = archive_training.train_run(
        _v3_frames(), asset="BTC", horizon=5,
        train_end=train_end, test_start=test_start, trained_through=through,
        provenance=PROV, code_version="test-sha",
        groups_off=m9.groups_off_for(v3), label_kind="leg_end_timing",
        contract=v3, allow_all_groups=True)
    assert result["report"]["label_kind"] == "leg_end_timing"
    assert result["report"]["feature_contract"] == v3.FEATURE_CONTRACT


# --- trial ledger digest --------------------------------------------------

def test_trial_row_carries_feature_digest_only_when_stamped(tmp_path):
    path = tmp_path / "factory-trials.jsonl"
    plain = factory_trials.record_trial(
        path, method_id="M7", family="factory_m7_vol_compression_v1",
        asset="BTC", horizon=5, run_id="r1", outcome="rejected")
    assert "feature_digest" not in plain
    stamped = factory_trials.record_trial(
        path, method_id="M7", family="factory_m7_vol_compression_v1",
        asset="BTC", horizon=5, run_id="r2", outcome="rejected",
        feature_digest=v3.FEATURE_DIGEST)
    assert stamped["feature_digest"] == v3.FEATURE_DIGEST
    rows = factory_trials.read_trials(path)
    assert "feature_digest" not in rows[0]
    assert rows[1]["feature_digest"] == v3.FEATURE_DIGEST
