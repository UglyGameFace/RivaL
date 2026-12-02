"""Live-vector contract dispatch for factory artifacts.

Before this wiring, the forward cycle built ONE v1 (32-feature)
vector and handed it to every factory family: v2/v3/v4 artifacts
raised a width mismatch inside the serve path, the failure was
swallowed, and the artifacts sat dark. Now the artifact's recorded
feature digest selects the contract, the live cycle builds each
needed contract's vector with that contract's own builder, and a
missing or wrong-width vector fails loud (counted + ERROR-logged)
instead of silently skipping.

Pins:
- v2/v3/v4 artifacts issue from vectors built by their own builders,
  with probabilities identical to archive_training.probability under
  their contract;
- the v4 book_depth group is NaN live (no live depth source) and the
  artifact still issues from its candle groups;
- the v1 factory path is bit-identical, bare tuple or mapping;
- missing/wrong-width contract vectors are counted serving failures;
- M9 (leg_end_timing label) never issues through factory_calls_all.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd

from parlay_bot.perpetuals.archive_model import (
    SERVING_FAILURES,
    FactoryModelSet,
    build_contract_vectors,
    factory_calls,
    factory_calls_all,
    serving_failure_counts,
)
from parlay_bot.research import archive_features as v1
from parlay_bot.research import archive_features_v2 as v2
from parlay_bot.research import archive_features_v3 as v3
from parlay_bot.research import archive_features_v4 as v4
from parlay_bot.research import archive_training
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 1, tzinfo=UTC)
M3 = "factory_m3_btc_leads_alts_v1"
M5 = "factory_m5_book_depth_v1"
M7 = "factory_m7_vol_compression_v1"
M8 = "factory_m8_swing_state_v1"
M9 = "factory_m9_leg_timing_v1"


def _doc(module, *, family, method_id, asset="BTC", horizon=15, **overrides):
    doc = {
        "schema": "rival-archive-model-v1",
        "family": "archive_v1",
        "model_version": archive_training._contract_model_version(module),
        "feature_contract": module.FEATURE_CONTRACT,
        "features": list(module.FEATURES),
        "feature_digest": module.FEATURE_DIGEST,
        "feature_groups_off": [],
        "weights": [0.01] * (len(module.FEATURES) + 1),
        "standardizer": {"mean": [0.0] * len(module.FEATURES),
                         "std": [1.0] * len(module.FEATURES)},
        "calibration": {"status": "evaluated", "a": 1.0, "b": 0.0},
        "provenance": {
            "provider_sha256_by_month": {"2026-08": "a" * 64},
            "months_without_provider_hash": [],
            "training_window": {"start": "2026-08-01T00:00:00Z",
                                "end": "2026-10-01T00:00:00Z"},
        },
        "gates_passed": True,
        "asset": asset,
        "horizon_minutes": horizon,
        "trained_through": "2026-10-01T00:00:00+00:00",
        "training_rows": 5000,
        "factory": {"method_id": method_id, "family": family},
    }
    doc.update(overrides)
    return doc


def _candles(n=1200, seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    frame = pd.DataFrame(
        {"open": close, "high": close * 1.001, "low": close * 0.999,
         "close": close, "volume": rng.uniform(10, 20, n)}, index=idx)
    return [SimpleNamespace(
        opened_at=t.to_pydatetime(), open_price=r.open, high_price=r.high,
        low_price=r.low, close_price=r.close, volume_base=r.volume,
        venue="binance", contract="BTCUSDT", quote="USDT")
        for t, r in zip(frame.index, frame.itertuples())]


def _imported(tmp_path, *docs):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    models = FactoryModelSet(store)
    for i, doc in enumerate(docs):
        assert models.import_document(f"drive-file-{i}",
                                      json.dumps(doc).encode()) == 1
    return store, models


def _failure_delta(before, key):
    return serving_failure_counts().get(key, 0) - before.get(key, 0)


def test_v3_artifact_issues_with_contract_dispatch(tmp_path):
    doc = _doc(v3, family=M8, method_id="M8")
    store, models = _imported(tmp_path, doc)
    try:
        candles = _candles()
        vectors = build_contract_vectors(
            candles, asset="BTC", digests={v3.FEATURE_DIGEST})
        assert set(vectors) == {v3.FEATURE_DIGEST}
        values, _flags = vectors[v3.FEATURE_DIGEST]
        assert len(values) == len(v3.FEATURES) == 100
        items = factory_calls(models, family=M8, asset="BTC", horizon=15,
                              vector=vectors, now=NOW)
        assert len(items) == 1 and items[0]["family"] == M8
        active = models.active("BTC", 15, M8, now=NOW)
        expected = archive_training.probability(active, values, contract=v3)
        assert items[0]["probability"] == expected
    finally:
        store.close()


def test_v4_artifact_issues_with_nan_depth_group(tmp_path):
    doc = _doc(v4, family=M5, method_id="M5")
    store, models = _imported(tmp_path, doc)
    try:
        candles = _candles()
        vectors = build_contract_vectors(
            candles, asset="BTC", digests={v4.FEATURE_DIGEST})
        values, flags = vectors[v4.FEATURE_DIGEST]
        assert len(values) == len(v4.FEATURES) == 115
        # No live depth source: the whole book_depth group is NaN and
        # its flag is 0, exactly as the v4 contract specifies.
        depth_values = values[len(v3.FEATURES):]
        assert all(math.isnan(x) for x in depth_values)
        assert flags[-1] == 0.0
        items = factory_calls(models, family=M5, asset="BTC", horizon=15,
                              vector=vectors, now=NOW)
        assert len(items) == 1 and items[0]["family"] == M5
        active = models.active("BTC", 15, M5, now=NOW)
        expected = archive_training.probability(active, values, contract=v4)
        assert items[0]["probability"] == expected
    finally:
        store.close()


def test_v2_artifact_issues_with_contract_dispatch(tmp_path):
    doc = _doc(v2, family=M7, method_id="M7")
    store, models = _imported(tmp_path, doc)
    try:
        candles = _candles()
        vectors = build_contract_vectors(
            candles, asset="BTC", digests={v2.FEATURE_DIGEST})
        values, _flags = vectors[v2.FEATURE_DIGEST]
        assert len(values) == len(v2.FEATURES) == 47
        items = factory_calls(models, family=M7, asset="BTC", horizon=15,
                              vector=vectors, now=NOW)
        assert len(items) == 1 and items[0]["family"] == M7
        active = models.active("BTC", 15, M7, now=NOW)
        expected = archive_training.probability(active, values, contract=v2)
        assert items[0]["probability"] == expected
    finally:
        store.close()


def test_v1_factory_probability_bit_identical_bare_and_mapping(tmp_path):
    doc = _doc(v1, family=M3, method_id="M3", asset="ETH")
    store, models = _imported(tmp_path, doc)
    try:
        vector = (tuple([0.1] * len(v1.FEATURES)),
                  tuple([1.0] * len(v1.FLAG_NAMES)))
        bare = factory_calls(models, family=M3, asset="ETH", horizon=15,
                             vector=vector, now=NOW)
        mapped = factory_calls(
            models, family=M3, asset="ETH", horizon=15,
            vector={v1.FEATURE_DIGEST: vector}, now=NOW)
        assert len(bare) == len(mapped) == 1
        assert bare[0]["probability"] == mapped[0]["probability"]
        active = models.active("ETH", 15, M3, now=NOW)
        assert bare[0]["probability"] == archive_training.probability(
            active, vector[0])
    finally:
        store.close()


def test_missing_contract_vector_fails_loud(tmp_path, caplog):
    doc = _doc(v3, family=M8, method_id="M8")
    store, models = _imported(tmp_path, doc)
    try:
        before = serving_failure_counts()
        v1_vector = (tuple([0.1] * len(v1.FEATURES)),
                     tuple([1.0] * len(v1.FLAG_NAMES)))
        with caplog.at_level(logging.ERROR,
                             logger="parlay_bot.perpetuals.archive_model"):
            items = factory_calls(models, family=M8, asset="BTC", horizon=15,
                                  vector=v1_vector, now=NOW)
        assert items == []
        assert _failure_delta(before, f"{M8}|contract_vector_missing") == 1
        assert any("serving failure" in r.message
                   and "contract_vector_missing" in r.message
                   for r in caplog.records)
    finally:
        store.close()


def test_width_mismatch_fails_loud(tmp_path):
    doc = _doc(v3, family=M8, method_id="M8")
    store, models = _imported(tmp_path, doc)
    try:
        before = serving_failure_counts()
        wrong = (tuple([0.1] * len(v1.FEATURES)),
                 tuple([1.0] * len(v3.FLAG_NAMES)))
        items = factory_calls(
            models, family=M8, asset="BTC", horizon=15,
            vector={v3.FEATURE_DIGEST: wrong}, now=NOW)
        assert items == []
        assert _failure_delta(before, f"{M8}|width_mismatch") == 1
    finally:
        store.close()


def test_factory_calls_all_never_issues_leg_timing(tmp_path):
    docs = [_doc(v3, family=M8, method_id="M8"),
            _doc(v3, family=M9, method_id="M9")]
    store, models = _imported(tmp_path, *docs)
    try:
        candles = _candles()
        vectors = build_contract_vectors(
            candles, asset="BTC", digests={v3.FEATURE_DIGEST})
        items = factory_calls_all(models, asset="BTC", horizon=15,
                                  vector=vectors, now=NOW)
        assert [i["family"] for i in items] == [M8]
    finally:
        store.close()


def test_active_digests_reports_enrolled_contracts(tmp_path):
    docs = [_doc(v1, family=M3, method_id="M3", asset="ETH"),
            _doc(v3, family=M8, method_id="M8"),
            _doc(v4, family=M5, method_id="M5")]
    store, models = _imported(tmp_path, *docs)
    try:
        assert models.active_digests("BTC", now=NOW) == {
            v3.FEATURE_DIGEST, v4.FEATURE_DIGEST}
        assert models.active_digests("ETH", now=NOW) == {v1.FEATURE_DIGEST}
        assert models.active_digests("SOL", now=NOW) == set()
    finally:
        store.close()


def test_build_contract_vectors_skips_unbuildable():
    # Far fewer candles than the v1 base window: every builder
    # returns None, so the mapping is empty (the artifact then fails
    # loud at serve time rather than sitting silently dark).
    assert build_contract_vectors(
        _candles(n=60), asset="BTC", digests={v3.FEATURE_DIGEST}) == {}


def test_serving_failures_counter_is_exposed():
    assert isinstance(SERVING_FAILURES, type(SERVING_FAILURES))
    counts = serving_failure_counts()
    assert isinstance(counts, dict)
    assert all(isinstance(k, str) and isinstance(v, int)
               for k, v in counts.items())
