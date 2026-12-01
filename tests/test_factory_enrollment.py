"""Automatic shadow enrollment proof (FACTORY-SPEC step 6).

A fixture factory artifact imports and issues shadow forward rows;
with its kill switch off it issues zero rows; Path B's FamilyPromotion
reads the family's rows. Unknown digests and unregistered families are
refused at import.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.archive_model import (
    FactoryModelSet,
    factory_calls,
    factory_calls_all,
    issuance_enabled,
)
from parlay_bot.research import archive_features as v1
from parlay_bot.storage.hot import SQLiteHotStore

FAMILY = "factory_m3_btc_leads_alts_v1"
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _factory_doc(**overrides):
    doc = {
        "schema": "rival-archive-model-v1",
        "family": "archive_v1",
        "model_version": "archive-offline-v1",
        "feature_contract": v1.FEATURE_CONTRACT,
        "features": list(v1.FEATURES),
        "feature_digest": v1.FEATURE_DIGEST,
        "feature_groups_off": [],
        "weights": [0.01] * (len(v1.FEATURES) + 1),
        "standardizer": {"mean": [0.0] * len(v1.FEATURES),
                         "std": [1.0] * len(v1.FEATURES)},
        "calibration": {"status": "evaluated", "a": 1.0, "b": 0.0},
        "provenance": {
            "provider_sha256_by_month": {"2026-08": "a" * 64},
            "months_without_provider_hash": [],
            "training_window": {"start": "2026-08-01T00:00:00Z",
                                "end": "2026-10-01T00:00:00Z"},
        },
        "gates_passed": True,
        "asset": "ETH",
        "horizon_minutes": 15,
        "trained_through": "2026-10-01T00:00:00+00:00",
        "training_rows": 5000,
        "factory": {"method_id": "M3", "family": FAMILY},
    }
    doc.update(overrides)
    return doc


def _vector():
    return tuple([0.1] * len(v1.FEATURES)), tuple([1.0] * len(v1.FLAG_NAMES))


def test_factory_artifact_imports_and_issues(tmp_path):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        payload = json.dumps(_factory_doc()).encode()
        assert models.import_document("drive-file-1", payload) == 1
        assert models.import_document("drive-file-1", payload) == 0
        doc = models.active("ETH", 15, FAMILY, now=NOW)
        assert doc is not None and doc["_family"] == FAMILY
        items = factory_calls(models, family=FAMILY, asset="ETH", horizon=15,
                              vector=_vector(), now=NOW)
        assert len(items) == 1 and items[0]["family"] == FAMILY
        assert 0.02 <= items[0]["probability"] <= 0.98
        all_items = factory_calls_all(models, asset="ETH", horizon=15,
                                      vector=_vector(), now=NOW)
        assert [i["family"] for i in all_items] == [FAMILY]
    finally:
        store.close()


def test_kill_switch_stops_issuance(tmp_path, monkeypatch):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        models.import_document("drive-file-1", json.dumps(_factory_doc()).encode())
        monkeypatch.setenv("ISSUE_FACTORY_M3_BTC_LEADS_ALTS_V1_CHALLENGERS", "0")
        assert issuance_enabled(FAMILY) is False
        assert factory_calls(models, family=FAMILY, asset="ETH", horizon=15,
                             vector=_vector(), now=NOW) == []
        assert factory_calls_all(models, asset="ETH", horizon=15,
                                 vector=_vector(), now=NOW) == []
    finally:
        store.close()


def test_import_refuses_unknown_digest_and_unregistered_family(tmp_path):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        bad_digest = _factory_doc(feature_digest="0" * 64)
        with pytest.raises(ValueError, match="no known contract"):
            models.import_document("f1", json.dumps(bad_digest).encode())
        stranger = _factory_doc(factory={"method_id": "M3", "family": "factory_nope_v1"})
        with pytest.raises(ValueError, match="not in the registry"):
            models.import_document("f2", json.dumps(stranger).encode())
        holdout = _factory_doc()
        holdout["provenance"] = {**holdout["provenance"], "training_window": {
            "start": "2026-11-05T00:00:00Z", "end": "2026-11-20T00:00:00Z"}}
        with pytest.raises(ValueError, match="holdout"):
            models.import_document("f3", json.dumps(holdout).encode())
    finally:
        store.close()


def test_path_b_reads_factory_family_rows(tmp_path):
    from parlay_bot.perpetuals.family_governance import FamilyPromotion
    from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
    from parlay_bot.perpetuals.market_store import PerpetualMarketStore

    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        market = PerpetualMarketStore(store)
        ForwardAccuracyMonitor(market).initialize()
        with store.connect() as conn:
            for d in range(21):
                for i in range(8):
                    target = NOW - timedelta(days=20 - d) + timedelta(minutes=15 * i)
                    issued = target - timedelta(seconds=40)
                    settled = target + timedelta(minutes=6)
                    conn.execute(
                        """INSERT INTO rival_model_shadow_forecasts (
                          venue,contract,quote,asset,horizon_minutes,family,
                          reference_opened_at,issued_at,target_opened_at,
                          probability_up,incumbent_up,baseline_up,
                          training_count,training_sha256,settled_at,outcome_up,
                          model_brier,incumbent_brier,baseline_brier)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("hyperliquid", "ETH", "USDC", "ETH", 15, FAMILY,
                         (target - timedelta(minutes=5)).isoformat(),
                         issued.isoformat(), target.isoformat(),
                         .6, .5, .5, 300, "b" * 64, settled.isoformat(), 1,
                         .16, .25, .25),
                    )
        result = FamilyPromotion(store).evaluate(
            asset="ETH", venue="hyperliquid", contract="ETH", quote="USDC",
            horizon=15, now=NOW)
        assert FAMILY in result["families"]
    finally:
        store.close()
