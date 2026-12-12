"""Source-specific model improvement must remain explainable and fail closed."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app.research_dashboard import (
    _SECTIONS,
    ACCURACY_SECTIONS,
    ResearchDashboard,
)
from parlay_bot.perpetuals import family_governance
from parlay_bot.perpetuals.family_governance import FamilyPromotion
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.proof_progress import proof_progress, proof_progress_text
from tests.test_family_cost_promotion import _seed


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the promotion gate's mechanics end to end.
    The owner-ordered promotion-trial retirement (2026-12-12) is lifted
    here so the gate is tested on its own terms; the retirement overlay
    has its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        family_governance, "promotion_family_retired", lambda family: False)


def _scope():
    return {"asset": "BTC", "venue": "hyperliquid"}


def test_no_saved_evaluations_cannot_claim_profit(learning_store):
    result = proof_progress(learning_store, **_scope())
    assert result["status"] in ("no_evaluations", "unavailable")
    assert not result["evaluations"]
    assert "No" in proof_progress_text(result)


def test_only_exact_fresh_paper_candidate_can_pass_all_gates(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    winner = _seed(learning_store, now)
    decision = FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    assert decision["status"] == "promoted_paper"
    result = proof_progress(learning_store, now=now, **_scope())
    assert result["status"] == "recorded"
    example = result["evaluations"][0]
    assert example["candidate"]["name"] == winner
    assert example["candidate"]["targets"] == 168
    assert example["candidate"]["days"] == 21
    assert example["candidate"]["closed_quotes"] == 168
    assert all(example["candidate"]["checks"].values())
    assert example["paper_qualified"]
    assert example["evaluated_at"] == now.isoformat()
    assert example["age_seconds"] == 0
    readable = proof_progress_text(result)
    assert "outcomes ✓" in readable
    assert "baselines ✓" in readable
    assert "quotes ✓" in readable
    assert "cost ✓" in readable
    assert "records ✓" in readable
    assert "real fills and real profitability are NOT verified" in readable
    assert not proof_progress(learning_store, asset="ETH", venue="hyperliquid",
                              now=now)["evaluations"]
    assert not proof_progress(learning_store, asset="BTC", venue="okx",
                              now=now)["evaluations"]
    expired = proof_progress(
        learning_store, now=now+timedelta(hours=49), **_scope(),
    )
    assert not expired["evaluations"][0]["paper_qualified"]
    assert "expired" in proof_progress_text(expired)


def test_inadequate_quotes_show_missing_coverage_not_a_win(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    _seed(learning_store, now, quote_count=110)
    decision = FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    assert decision["status"] == "held"
    sample = proof_progress(learning_store, now=now, **_scope())["evaluations"][0]
    assert not sample["paper_qualified"]
    assert sample["candidate"]["targets"] == 168
    assert not sample["candidate"]["checks"]["quote_coverage"]
    assert not sample["candidate"]["checks"]["after_cost_paper"]
    assert "quote coverage" in sample["reason"]
    assert "quotes ✗ (65.5% coverage, 110/150 closed, 58 missing)" in proof_progress_text({"evaluations": [sample]})


def test_perfect_raw_quotes_are_not_full_qualification_without_minimum_counts(learning_store):
    """100% of 19 observed exits does not mean 150 qualified windows."""
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    winner = _seed(learning_store, now)
    FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    with learning_store.connect() as conn:
        saved = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion"
        ).fetchone()["evidence_json"]
        evidence = json.loads(saved)
        evidence[winner].update({
            "qualified": False, "targets": 19, "days": 1,
            "eligible_quotes": 19, "closed_quotes": 19,
            "quote_coverage": 1.0, "missing_quote_windows": 0,
            "challenger_trades": 19,
        })
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(evidence),),
        )
    result = proof_progress(learning_store, now=now, **_scope())
    candidate = result["evaluations"][0]["candidate"]
    assert candidate["name"] == winner and candidate["valid"]
    assert candidate["quote_coverage"] == 1.0
    assert candidate["checks"]["quote_coverage"] is False
    assert result["evaluations"][0]["paper_qualified"] is False
    readable = proof_progress_text(result)
    assert ("quotes ✗ (100.0% coverage, 19/150 eligible, "
            "19/150 closed, 19/50 trades)") in readable


def test_bad_saved_proof_never_becomes_qualified(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    _seed(learning_store, now)
    FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    with learning_store.connect() as conn:
        value = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion"
        ).fetchone()["evidence_json"]
        data = json.loads(value)
        name = next(iter(data))
        data[name]["closed_quotes"] += 9000
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(data),),
        )
    result = proof_progress(learning_store, now=now, **_scope())
    assert not result["evaluations"][0]["paper_qualified"]
    assert "invalid" in result["evaluations"][0]["reason"].lower()



def test_xmarket_candidate_keeps_its_own_source_exact_quote_verdict(learning_store):
    """The best incumbent rival cannot conceal XMarket's unqualified cost gap."""
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    winner = _seed(learning_store, now)
    verdict = FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    assert verdict["selected_family"] == winner
    with learning_store.connect() as conn:
        saved = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion"
        ).fetchone()["evidence_json"]
        evidence = json.loads(saved)
        # Simulate the evaluator's persisted family-specific result, not a
        # synthetic market or historical forecast added to production.
        xmarket = dict(evidence[winner])
        xmarket.update({
            "qualified": False, "days": 2, "targets": 42,
            "eligible_quotes": 42, "closed_quotes": 0,
            "challenger_trades": 0, "missing_quote_windows": 42,
            "quote_coverage": 0.0,
        })
        evidence["xmarket_v1"] = xmarket
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(evidence),),
        )

    result = proof_progress(learning_store, now=now, **_scope())
    row = result["evaluations"][0]
    assert row["candidate"]["name"] == winner  # Existing card preserved
    assert row["paper_qualified"] is True
    own = row["xmarket_v1"]
    assert own["name"] == "xmarket_v1"
    assert own["valid"] is True and own["qualified_paper"] is False
    assert own["targets"] == 42 and own["days"] == 2
    assert own["missing_quote_windows"] == 42
    assert own["checks"]["future_outcomes"] is False
    assert own["checks"]["quote_coverage"] is False
    assert proof_progress(learning_store, asset="ETH", venue="hyperliquid",
                          now=now)["evaluations"] == []

    stale = proof_progress(
        learning_store, now=now + timedelta(hours=49), **_scope(),
    )["evaluations"][0]
    assert stale["fresh"] is False
    assert stale["xmarket_v1"]["qualified_paper"] is False

    # An inconsistent saved quote denominator fails closed for XMarket only.
    evidence["xmarket_v1"]["closed_quotes"] = 999
    with learning_store.connect() as conn:
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(evidence),),
        )
    bad = proof_progress(learning_store, now=now, **_scope())["evaluations"][0]
    assert bad["candidate"]["name"] == winner
    assert bad["xmarket_v1"]["valid"] is False
    assert bad["xmarket_v1"].get("qualified_paper", False) is False


@pytest.mark.asyncio
async def test_progress_is_a_lightweight_navigable_results_section(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    _seed(learning_store, now, quote_count=110)
    FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    panel = ResearchDashboard(
        owner_id=42, market=PerpetualMarketStore(learning_store),
        venues=("hyperliquid", "okx"),
    )
    panel.screen = "accuracy"
    panel.section = "progress"
    # Audit Step 3: proof is the detail topic inside "Is anything better?".
    panel.detail = "progress"
    panel.selected_venue = "hyperliquid"
    panel._rebuild()
    try:
        assert "progress" in ACCURACY_SECTIONS["better"]
        assert "progress" not in dict(_SECTIONS["accuracy"])
        assert any(item.custom_id == "rival:research:venue" for item in panel.children)
        result = await panel.render()
        fields = {field.name: field.value for field in result.fields}
        assert "Future model proof" in fields
        # Audit Step 2: the card answers first — "Not yet" is the honest
        # verdict for an evaluated-but-unqualified candidate, not a "No".
        assert fields["Future model proof"].split("\n")[0] == (
            "Not yet — no test model passed proof.")
        assert "real profitability" in fields["Future model proof"]
        assert len(fields["Future model proof"]) <= 1024
    finally:
        panel.stop()

def test_quote_gap_and_overlap_evidence_is_visible_and_fail_closed(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    _seed(learning_store, now, quote_count=110)
    FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    with learning_store.connect() as conn:
        saved = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion"
        ).fetchone()
        data = json.loads(saved["evidence_json"])
        name = next(iter(data))
        assert data[name]["missing_quote_windows"] == 58
        data[name]["duplicate_target_rows"] = 3
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(data),),
        )
    progress = proof_progress(learning_store, now=now, **_scope())
    candidate = progress["evaluations"][0]["candidate"]
    assert candidate["valid"]
    assert candidate["missing_quote_windows"] == 58
    assert candidate["duplicate_target_rows"] == 3
    text = proof_progress_text(progress)
    assert "65.5% coverage, 110/150 closed, 58 missing, 3 dup)" in text
    assert "quotes ✗" in text
    # A corrupt persisted summary is never silently shown as qualified.
    data[name]["missing_quote_windows"] = 0
    with learning_store.connect() as conn:
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(data),),
        )
    invalid = proof_progress(learning_store, now=now, **_scope())
    assert not invalid["evaluations"][0]["candidate"]["valid"]
    assert not invalid["evaluations"][0]["paper_qualified"]



def test_saved_proof_with_tolerated_invalid_row_still_passes_records(learning_store):
    """The proof screen mirrors the gate's rate leg (policy audit
    decision 3): a saved evaluation whose single invalid row sits
    under the 0.1% bar at scale still shows records passing -- the
    display never applies a stricter zero-tolerance re-check than
    the gate itself used."""
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    winner = _seed(learning_store, now)
    FamilyPromotion(learning_store).evaluate(
        now=now, contract="BTC", quote="USDC", horizon=5, **_scope(),
    )
    with learning_store.connect() as conn:
        saved = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion"
        ).fetchone()["evidence_json"]
        evidence = json.loads(saved)
        evidence[winner].update({
            "targets": 5280, "invalid_rows": 1,
            "invalid_rate": 1/5281,
        })
        conn.execute(
            "UPDATE rival_family_promotion SET evidence_json=?",
            (json.dumps(evidence),),
        )
    result = proof_progress(learning_store, now=now, **_scope())
    candidate = result["evaluations"][0]["candidate"]
    assert candidate["name"] == winner and candidate["valid"]
    assert candidate["checks"]["valid_records"] is True
    assert result["evaluations"][0]["paper_qualified"] is True
    assert "records ✓" in proof_progress_text(result)
