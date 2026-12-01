"""Automatic retirement + champion board proof (FACTORY-SPEC step 8).

A fixture family meeting rule (a) and one meeting rule (b) are retired
with the reason recorded; a family meeting neither is untouched. The
champion board roll-up reads champions, factory challengers with
accrual counts, and retired families with kill reasons.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.model_competition import champion_board
from parlay_bot.research import factory, factory_trials
from parlay_bot.research.weekly_archive import run_retirement_pass
from parlay_bot.storage.hot import SQLiteHotStore

FAMILY = "factory_m3_btc_leads_alts_v1"


def test_rule_a_eight_consecutive_offline_failures():
    assert factory.retirement_decision(["rejected"] * 8) is not None
    assert factory.retirement_decision(["rejected"] * 7) is None
    # A pass inside the window breaks the streak.
    assert factory.retirement_decision(
        ["rejected"] * 4 + ["passed"] + ["blocked"] * 8) is not None
    assert factory.retirement_decision(
        ["blocked"] * 7 + ["passed"] + ["blocked"] * 3) is None


def test_rule_b_shadow_decay():
    assert factory.retirement_decision(
        [], shadow_days=90, settled_windows=150, paired_gain=-0.001) is not None
    assert factory.retirement_decision(
        [], shadow_days=89, settled_windows=150, paired_gain=-0.001) is None
    assert factory.retirement_decision(
        [], shadow_days=120, settled_windows=149, paired_gain=-0.001) is None
    assert factory.retirement_decision(
        [], shadow_days=120, settled_windows=200, paired_gain=0.001) is None


def test_apply_retirement_flips_only_the_target_family():
    text = factory.default_registry_path().read_text()
    updated = factory.apply_retirement(text, FAMILY, "test reason")
    registry = factory.validate_registry(factory.parse_registry_text(updated))
    assert registry.entry_for_family(FAMILY).status == "retired"
    assert registry.entry_for_family("factory_m7_vol_compression_v1").status == "active"
    assert "# retired: test reason" in updated
    with pytest.raises(factory.RegistryError):
        factory.apply_retirement(updated, FAMILY, "again")


def test_retirement_pass_records_decisions(tmp_path):
    out = tmp_path / "run"
    out.mkdir()
    for i in range(8):
        factory_trials.record_trial(
            out / "factory-trials.jsonl", method_id="M3", family=FAMILY,
            asset="ETH", horizon=15, run_id=f"r{i}", outcome="rejected")
    factory_trials.record_trial(
        out / "factory-trials.jsonl", method_id="M7",
        family="factory_m7_vol_compression_v1", asset="BTC", horizon=5,
        run_id="r0", outcome="passed")
    decisions = run_retirement_pass(out)
    assert FAMILY in decisions and "8 consecutive" in decisions[FAMILY]
    assert "factory_m7_vol_compression_v1" not in decisions
    recorded = json.loads((out / "factory-retirements.json").read_text())
    assert recorded == decisions
    proposed = factory.validate_registry(factory.parse_registry_text(
        (out / "factory_registry.proposed.yaml").read_text()))
    assert proposed.entry_for_family(FAMILY).status == "retired"


def test_champion_board_rollup(tmp_path):
    store = SQLiteHotStore(tmp_path / "board.sqlite")
    try:
        from parlay_bot.perpetuals.family_governance import FamilyPromotion
        from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
        from parlay_bot.perpetuals.market_store import PerpetualMarketStore

        FamilyPromotion(store).initialize()
        ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_family_promotion
                   (asset,venue,contract,quote,horizon_minutes,selected_family,
                    status,evaluated_at,reason,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                ("ETH", "hyperliquid", "ETH", "USDC", 15, FAMILY,
                 "promoted_paper", datetime.now(UTC).isoformat(), "proof", "{}"))
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (
                  venue,contract,quote,asset,horizon_minutes,family,
                  reference_opened_at,issued_at,target_opened_at,
                  probability_up,incumbent_up,baseline_up,
                  training_count,training_sha256,settled_at,outcome_up,
                  model_brier,incumbent_brier,baseline_brier)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("hyperliquid", "ETH", "USDC", "ETH", 15, FAMILY,
                 "2026-11-30T00:00:00+00:00", "2026-11-30T00:01:00+00:00",
                 "2026-11-30T00:05:00+00:00", .6, .5, .5, 10, "c" * 64,
                 "2026-11-30T00:10:00+00:00", 1, .16, .25, .25))
        board = champion_board(store)
        assert board["champions"][0]["family"] == FAMILY
        assert board["challengers"] == [
            {"family": FAMILY, "issued": 1, "settled": 1}]
        assert any(r["family"].startswith("pooled_") for r in board["retired"])
        assert all(r["reason"] for r in board["retired"])
    finally:
        store.close()
