"""Phase 2 / boosted-history blind spot: the production evidence
reader must count boosted families that promotion evidence never sees.

Before the fix, boosted_production_evidence discovered families only
from rival_family_promotion evidence (last 48h). Promotion evaluations
never run for venues without an on-host quote observer (dYdX), so when
the promotion table held any recent row for the coin, discovery
returned an empty list and the history screen reported 0 forecasts
while boosted families were actively issuing on dYdX. Discovery now
falls back to the families' own shadow rows.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.family_governance import FamilyPromotion
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.research.candidate_registry import ResearchCandidateRegistry
from tests.test_portable_boosted_forward import _bytes, _document


def test_boosted_counts_include_families_invisible_to_promotion(learning_store):
    store = learning_store
    now = datetime(2026, 10, 31, 15, tzinfo=UTC)
    monitor = ForwardAccuracyMonitor(PerpetualMarketStore(store))
    monitor.initialize()
    FamilyPromotion(store).initialize()
    document = _document()
    candidate = ResearchCandidateRegistry(store).import_verified(
        "evidenceCanary1", _bytes(document), now=now - timedelta(days=2),
    )
    family = "boosted_lightgbm_" + candidate["model_sha256"][:12]
    issued = now - timedelta(minutes=15)
    target = issued + timedelta(minutes=5)
    reference = issued - timedelta(minutes=5)
    settled = target + timedelta(minutes=6)
    with store.connect() as conn:
        # A recent promotion row for BTC whose evidence names only a
        # non-boosted family: the old discovery returned [] here.
        conn.execute(
            """INSERT INTO rival_family_promotion (
               venue,contract,quote,asset,horizon_minutes,evaluated_at,
               selected_family,status,reason,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("binance", "BTCUSDT", "USDT", "BTC", 5,
             (now - timedelta(hours=1)).isoformat(),
             "pooled_5m_1a10acfb6945", "not_qualified", "still proving",
             json.dumps({"pooled_5m_1a10acfb6945": {"targets": 10}})),
        )
        # The boosted family issues on dYdX, which promotion evidence
        # never covers.
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts (
               venue,contract,quote,asset,horizon_minutes,family,
               reference_opened_at,issued_at,target_opened_at,
               probability_up,incumbent_up,baseline_up,
               training_count,training_sha256,settled_at,outcome_up,
               model_brier,incumbent_brier,baseline_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("dydx", "BTC-USD", "USD", "BTC", 5, family,
             reference.isoformat(), issued.isoformat(), target.isoformat(),
             .8, .6, .5, 0, candidate["model_sha256"], settled.isoformat(), 1,
             .04, .16, .25),
        )
    evidence = monitor.boosted_production_evidence(asset="BTC", now=now)
    assert evidence["issued"] == 1
    assert evidence["settled"] == 1
    assert evidence["scopes_count"] == 1
    assert evidence["scopes"][0]["venue"] == "dydx"
    assert evidence["scopes"][0]["family"] == family
    assert "await source-matched genuine future" not in evidence["status_reason"]


def test_boosted_counts_stay_zero_when_no_rows_exist(learning_store):
    store = learning_store
    now = datetime(2026, 10, 31, 15, tzinfo=UTC)
    monitor = ForwardAccuracyMonitor(PerpetualMarketStore(store))
    monitor.initialize()
    FamilyPromotion(store).initialize()
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_family_promotion (
               venue,contract,quote,asset,horizon_minutes,evaluated_at,
               selected_family,status,reason,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("binance", "BTCUSDT", "USDT", "BTC", 5,
             (now - timedelta(hours=1)).isoformat(),
             "pooled_5m_1a10acfb6945", "not_qualified", "still proving",
             json.dumps({"pooled_5m_1a10acfb6945": {"targets": 10}})),
        )
    evidence = monitor.boosted_production_evidence(asset="BTC", now=now)
    assert evidence["issued"] == evidence["settled"] == 0
    assert evidence["scopes"] == []
