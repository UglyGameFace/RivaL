"""Standing family exclusions (collection cuts, 2026-12-08).

Proves: the census record persists with its evidence, recording is
idempotent, an excluded family issues no new shadow rows while every
other family is untouched, and a missing exclusions table can never
cost an issuance (the lookup fails open inside issue()).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import family_exclusion, model_competition
from parlay_bot.perpetuals.family_exclusion import FamilyExclusion
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from tests.test_model_competition import _samples


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the exclusion overlay on the issuance
    funnel: the funnel's own retirement filter (2026-12-12) is lifted
    here so exclusion is the only filter under test; the retirement
    overlay has its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        model_competition, "funnel_family_retired", lambda family: False)

_ENTRY = {"family": "lab_5m_deadbeef00", "settled": 148267,
          "model_brier": 0.25153, "baseline_brier": 0.25005,
          "note": "census 2026-12-08: never beat baseline"}


def _issue(hot, comp, *, now, reference, challengers=()):
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
    issued = now - timedelta(seconds=20)
    target = reference + timedelta(minutes=10)
    with hot.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,target_opened_at,
               probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid", "BTC", "USDC", "BTC", 5, MODEL,
             reference.isoformat(), 100., issued.isoformat(),
             target.isoformat(), .6, .45, 100),
        )
        return comp.issue(
            conn, samples=_samples(now=now), features=(.25,) * 10, now=now,
            venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
            horizon=5, reference_opened_at=reference, target_opened_at=target,
            issued_at=issued, incumbent_up=.6, baseline_up=.45,
            challengers=challengers)


def _families(hot):
    with hot.connect() as conn:
        return sorted(r["family"] for r in conn.execute(
            "SELECT family FROM rival_model_shadow_forecasts"))


def _lab_call(family="lab_5m_deadbeef00"):
    return {"family": family, "probability": 0.6,
            "training_rows": 100, "model_sha256": "b" * 64}


def test_record_persists_evidence_and_is_idempotent(learning_store):
    gate = FamilyExclusion(learning_store)
    now = datetime(2026, 12, 8, 5, tzinfo=UTC)
    assert gate.record([_ENTRY], now=now) == ["lab_5m_deadbeef00"]
    assert gate.record([_ENTRY], now=now) == []  # already recorded
    rows = gate.exclusions()
    assert len(rows) == 1
    row = rows[0]
    assert row["family"] == "lab_5m_deadbeef00"
    assert row["settled"] == 148267
    assert row["model_brier"] == 0.25153
    assert row["baseline_brier"] == 0.25005
    assert row["rule_version"] == family_exclusion.RULE_VERSION
    with learning_store.connect() as conn:
        assert family_exclusion.excluded_families(conn) == {
            "lab_5m_deadbeef00"}


def test_excluded_family_issues_no_rows_others_untouched(learning_store):
    FamilyExclusion(learning_store).record(
        [_ENTRY], now=datetime(2026, 12, 8, 5, tzinfo=UTC))
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5),
                   challengers=(_lab_call(), _lab_call("lab_5m_kept000000")))
    # The two built-in families plus the kept lab variant; the excluded
    # variant contributes nothing.
    assert saved == 3
    families = _families(learning_store)
    assert "lab_5m_deadbeef00" not in families
    assert "lab_5m_kept000000" in families


def test_missing_exclusions_table_fails_open(learning_store):
    # FamilyExclusion.initialize() never ran: the table does not exist,
    # so the lookup inside issue() must degrade to "no exclusions".
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5),
                   challengers=(_lab_call(),))
    assert saved == 3
    assert "lab_5m_deadbeef00" in _families(learning_store)
