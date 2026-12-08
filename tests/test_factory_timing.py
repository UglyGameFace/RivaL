"""Factory leg-timing lane proof (M9 prospective shadow issuance).

Pins the three pieces that put M9 live without touching the
directional lane:

- the import loop routes a factory document to the factory set (and
  the classifier claims it before the archive probe can, because
  factory documents carry the archive schema string);
- timing issuance serves leg_end_timing families into the timing
  ledger only -- the directional serving path still never serves
  them, and the timing path never serves a directional family;
- the settler replays the DC leg series over fixture candles and
  grades each forecast exactly once, matching the offline label rule
  bar-for-bar.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from parlay_bot.perpetuals.archive_model import (
    FactoryModelSet,
    factory_calls_all,
    factory_timing_calls_all,
    is_factory_document,
)
from parlay_bot.perpetuals.factory_timing import (
    FactoryTimingLedger,
    leg_state_at,
)
from parlay_bot.research import archive_features as v1
from parlay_bot.research.volcal_features import dc_leg_series
from parlay_bot.storage.hot import SQLiteHotStore

M9 = "factory_m9_leg_timing_v1"
M8 = "factory_m8_swing_state_v1"
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _factory_doc(family=M9, method_id="M9", **overrides):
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
        "asset": "BTC",
        "horizon_minutes": 15,
        "trained_through": "2026-10-01T00:00:00+00:00",
        "training_rows": 5000,
        "factory": {"method_id": method_id, "family": family},
    }
    doc.update(overrides)
    return doc


def _vector():
    return tuple([0.1] * len(v1.FEATURES)), tuple([1.0] * len(v1.FLAG_NAMES))


def test_classifier_claims_factory_before_archive():
    payload = json.dumps(_factory_doc()).encode()
    assert is_factory_document(payload) is True
    # A plain archive artifact (same schema string, no factory block)
    # is not a factory document and still routes to the archive set.
    plain = _factory_doc()
    del plain["factory"]
    assert is_factory_document(json.dumps(plain).encode()) is False
    assert is_factory_document(b"verified") is False
    assert is_factory_document(b"") is False


@pytest.mark.asyncio
async def test_factory_artifact_imported_by_actual_worker(tmp_path, monkeypatch):
    """The real candidate-import loop enrolls a factory artifact."""
    import parlay_bot.discord_app.bot as bot_module
    from parlay_bot.discord_app.bot import RivalDiscordClient

    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        payload = json.dumps(_factory_doc(), sort_keys=True).encode()

        class Registry:
            def initialize(self):
                pass

            def fully_imported_file_ids(self):
                return frozenset()

            def inventory_receipt(self):
                return {"total": 0, "compatible": 0, "passed": 0,
                        "missing_artifacts": 0}

        class VerifiedDrive:
            async def read_verified_research_candidates(self, **kwargs):
                assert kwargs["limit"] == 20
                assert kwargs["known_ids"] == frozenset()
                return [("verifiedFactoryModelFile", payload)], None

        class Client:
            offline_registry = Registry()
            research_drive = VerifiedDrive()
            _candidate_inventory_cursor = None
            candidate_sync_checked_at = None
            candidate_sync_status = "pending"
            closed = False

            async def wait_until_ready(self):
                pass

            def is_closed(self):
                return self.closed

            def _pooled_model_set(self):
                return None

            def _archive_model_set(self):
                return None

            def _gbm_model_set(self):
                return None

            def _regime2_model_set(self):
                return None

            def _xmarket_model_set(self):
                return None

            def _factory_model_set(self):
                return models

        client = Client()
        waits = []

        async def stop_after_import(delay):
            waits.append(delay)
            client.closed = True

        monkeypatch.setattr(
            bot_module.host_memory, "snapshot",
            lambda: SimpleNamespace(pressure=False),
        )
        monkeypatch.setattr(bot_module.asyncio, "sleep", stop_after_import)

        await RivalDiscordClient._candidate_import_loop(client)
        assert waits == [3600]
        assert models.imported_file_ids() == frozenset(
            {"verifiedFactoryModelFile"})
        assert models.import_document("verifiedFactoryModelFile", payload) == 0
        assert models.active("BTC", 15, M9, now=NOW) is not None
    finally:
        store.close()


def test_timing_issuance_records_forecast_and_never_direction(tmp_path):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        models.import_document("f-m9", json.dumps(_factory_doc()).encode())
        # The directional path still refuses the timing family...
        assert factory_calls_all(
            models, asset="BTC", horizon=15, vector=_vector(), now=NOW) == []
        # ...and the timing path serves it.
        items = factory_timing_calls_all(
            models, asset="BTC", horizon=15, vector=_vector(), now=NOW)
        assert [i["family"] for i in items] == [M9]

        ledger = FactoryTimingLedger(store)
        anchor = datetime(2026, 12, 1, 14, 45, tzinfo=UTC)
        closes = [100.0 + i * 0.01 for i in range(400)]
        added = ledger.record_calls(
            items, venue="binance", contract="BTC", quote="USDT",
            asset="BTC", horizon=15, anchor_at=anchor, issued_at=anchor,
            leg_state=leg_state_at(closes))
        assert added == 1
        # Same window again: the primary key is the backstop.
        assert ledger.record_calls(
            items, venue="binance", contract="BTC", quote="USDT",
            asset="BTC", horizon=15, anchor_at=anchor, issued_at=anchor,
            leg_state=leg_state_at(closes)) == 0
        summary = ledger.summary(now=NOW)
        assert summary["issued"] == 1
        assert summary["settled"] == 0
        assert summary["distinct_days"] == 1
        assert summary["by_scope"] == {f"{M9}|BTC|15m":
                                       {"issued": 1, "settled": 0}}
        with store.connect() as conn:
            row = conn.execute(
                "SELECT leg_state,probability,model_sha256 "
                "FROM rival_factory_timing_forecasts").fetchone()
        state = json.loads(row["leg_state"])
        assert set(state) == {"dc_age_log1p_bars", "dc_retrace_sigma",
                              "dc_confirmed_at_anchor"}
        assert row["model_sha256"] == items[0]["model_sha256"]
        assert 0.0 < row["probability"] < 1.0
    finally:
        store.close()


def test_timing_path_never_serves_directional_family(tmp_path):
    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        models = FactoryModelSet(store)
        models.import_document(
            "f-m8", json.dumps(_factory_doc(
                family=M8, method_id="M8")).encode())
        assert factory_timing_calls_all(
            models, asset="BTC", horizon=15, vector=_vector(), now=NOW) == []
        directional = factory_calls_all(
            models, asset="BTC", horizon=15, vector=_vector(), now=NOW)
        assert [i["family"] for i in directional] == [M8]
    finally:
        store.close()


def _walk_candles(n=900, seed=5):
    rng = np.random.default_rng(seed)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    return [
        SimpleNamespace(
            opened_at=start + timedelta(minutes=5 * i),
            close_price=float(closes[i]))
        for i in range(n)
    ]


def test_settler_grades_leg_end_exactly_once(tmp_path):
    candles = _walk_candles()
    closes = [c.close_price for c in candles]
    _, _, confirmed = dc_leg_series(closes)
    conf = np.asarray(confirmed)
    step = 3  # 15 minutes of 5-minute bars
    hit = next(i for i in range(len(closes) - step)
               if conf[i + 1:i + step + 1].sum() > 0)
    miss = next(i for i in range(len(closes) - step)
                if conf[i + 1:i + step + 1].sum() == 0)
    first_confirm = hit + 1 + int(np.argmax(conf[hit + 1:hit + step + 1]))

    store = SQLiteHotStore(tmp_path / "factory.sqlite")
    try:
        ledger = FactoryTimingLedger(store)
        state = {"dc_age_log1p_bars": 0.0, "dc_retrace_sigma": 0.0,
                 "dc_confirmed_at_anchor": 0.0}
        anchors = {}
        for idx in (hit, miss):
            anchor = candles[idx].opened_at + timedelta(minutes=5)
            anchors[idx] = anchor
            assert ledger.record(
                family=M9, venue="binance", contract="BTC", quote="USDT",
                asset="BTC", horizon=15, anchor_at=anchor, issued_at=anchor,
                probability=0.4, training_rows=10, model_sha256="a" * 64,
                leg_state=state) == 1
        # Not yet due: at the earlier anchor neither outcome window
        # (anchor + 15 minutes) has elapsed.
        early = min(anchors.values())
        result = ledger.settle_due(lambda v, c, q, as_of: candles, now=early)
        assert result == {"due": 0, "settled": 0, "skipped": 0}

        due_at = max(anchors.values()) + timedelta(minutes=15)
        result = ledger.settle_due(lambda v, c, q, as_of: candles, now=due_at)
        assert result == {"due": 2, "settled": 2, "skipped": 0}
        with store.connect() as conn:
            rows = {
                r["anchor_at"]: r for r in conn.execute(
                    "SELECT anchor_at,outcome,leg_end_at "
                    "FROM rival_factory_timing_forecasts").fetchall()}
        hit_anchor = (candles[hit].opened_at + timedelta(minutes=5)).isoformat()
        miss_anchor = (candles[miss].opened_at + timedelta(minutes=5)).isoformat()
        assert rows[hit_anchor]["outcome"] == 1
        assert rows[hit_anchor]["leg_end_at"] == (
            candles[first_confirm].opened_at + timedelta(minutes=5)
        ).isoformat()
        assert rows[miss_anchor]["outcome"] == 0
        assert rows[miss_anchor]["leg_end_at"] is None
        # Exactly once: a second pass settles nothing.
        result = ledger.settle_due(lambda v, c, q, as_of: candles, now=due_at)
        assert result == {"due": 0, "settled": 0, "skipped": 0}
        summary = ledger.summary(now=due_at)
        assert summary["settled"] == 2
        assert summary["calibration"]["base_rate"] == 0.5
    finally:
        store.close()
