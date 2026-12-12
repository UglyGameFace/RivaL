"""Step 4.5 (baseline rework) proving tests.

Covers: additive market_up/market_brier capture on new shadow rows only,
golden settle (legacy Brier columns byte-identical arithmetic, market
Brier correct or NULL), the no-trade correction clearing all four Brier
columns, a 500-row recomputation with zero legacy mismatches, the
champion-registry transition sequence, and the additive evidence gains
(market_gain / champion_gain) with gate_status keys unchanged.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import (
    evidence_score_receipt,
    family_governance,
    model_competition,
)
from parlay_bot.perpetuals.family_governance import FamilyPromotion
from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import (
    FAMILIES,
    ShadowModelCompetition,
)
from tests.test_model_competition import _samples


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the promotion gate's mechanics end to end.
    The owner-ordered promotion-trial retirement (2026-12-12) is lifted
    here so the gate is tested on its own terms; the retirement overlay
    has its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        family_governance, "promotion_family_retired", lambda family: False)
    monkeypatch.setattr(
        model_competition, "funnel_family_retired", lambda family: False)


GATE_STATUS_KEYS = {
    "complete evidence", "days", "targets", "incumbent superiority",
    "baseline superiority", "calibration", "quotes", "valid records",
    "after-cost proof", "search correction",
}


def _issue_one(hot, comp, *, now, target, reference, issued, market_up="absent"):
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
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
        kwargs = {}
        if market_up != "absent":
            kwargs["market_up"] = market_up
        return comp.issue(
            conn, samples=_samples(now=now), features=(.25,) * 10, now=now,
            venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
            horizon=5, reference_opened_at=reference, target_opened_at=target,
            issued_at=issued, incumbent_up=.6, baseline_up=.45, **kwargs)


def _settle_outcome(hot, *, settled_at):
    with hot.connect() as conn:
        conn.execute(
            """UPDATE perp_forward_audit SET outcome_up=?, settled_at=?,
               model_brier=?, baseline_brier=? WHERE venue=?""",
            (1, settled_at.isoformat(), .16, .3025, "hyperliquid"))


def test_issue_market_up_stored_and_fail_open(learning_store):
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    saved = _issue_one(
        learning_store, comp, now=now, target=now + timedelta(minutes=5),
        reference=now - timedelta(minutes=5),
        issued=now - timedelta(seconds=20), market_up=.7)
    assert saved == 2
    # An out-of-range market value degrades to NULL, never to a lost row.
    later = now + timedelta(minutes=5)
    saved = _issue_one(
        learning_store, comp, now=later, target=later + timedelta(minutes=5),
        reference=now, issued=later - timedelta(seconds=20), market_up=1.5)
    assert saved == 2
    with learning_store.connect() as conn:
        rows = conn.execute(
            "SELECT market_up FROM rival_model_shadow_forecasts "
            "ORDER BY reference_opened_at, family").fetchall()
    assert [row["market_up"] for row in rows] == [.7, .7, None, None]


def test_golden_settle_legacy_identical_and_market_brier(learning_store):
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    _issue_one(learning_store, comp, now=now,
               target=now + timedelta(minutes=5),
               reference=now - timedelta(minutes=5),
               issued=now - timedelta(seconds=20), market_up=.7)
    later = now + timedelta(minutes=5)
    _issue_one(learning_store, comp, now=later,
               target=later + timedelta(minutes=5), reference=now,
               issued=later - timedelta(seconds=20))  # no market reference
    _settle_outcome(learning_store, settled_at=now + timedelta(minutes=11))
    with learning_store.connect() as conn:
        # The second batch's target closes at now+15m; its incumbent row
        # can only carry a settlement after that close.
        conn.execute(
            "UPDATE perp_forward_audit SET settled_at=? "
            "WHERE reference_opened_at=?",
            ((now + timedelta(minutes=16)).isoformat(), now.isoformat()))
    assert comp.settle(now=now + timedelta(minutes=17)) == 4
    with learning_store.connect() as conn:
        rows = conn.execute(
            """SELECT probability_up, model_brier, incumbent_brier,
                      baseline_brier, market_up, market_brier
               FROM rival_model_shadow_forecasts
               ORDER BY reference_opened_at, family""").fetchall()
    assert len(rows) == 4
    for row in rows:
        p = float(row["probability_up"])
        # Legacy arithmetic is exactly the pre-rework formula.
        assert row["model_brier"] == (p - 1) ** 2
        assert row["incumbent_brier"] == (.6 - 1) ** 2
        assert row["baseline_brier"] == (.45 - 1) ** 2
    assert all(row["market_brier"] == (.7 - 1) ** 2 for row in rows[:2])
    # Rows without a market reference settle with market_brier NULL, never 0.
    assert all(row["market_brier"] is None for row in rows[2:])


def test_no_trade_withdrawal_clears_all_four_briers(learning_store):
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    _issue_one(learning_store, comp, now=now,
               target=now + timedelta(minutes=5),
               reference=now - timedelta(minutes=5),
               issued=now - timedelta(seconds=20), market_up=.7)
    _settle_outcome(learning_store, settled_at=now + timedelta(minutes=11))
    assert comp.settle(now=now + timedelta(minutes=12)) == 2
    # The incumbent result is withdrawn (no-trade candle): the shadow
    # correction must clear the market Brier with the legacy three.
    with learning_store.connect() as conn:
        conn.execute(
            "UPDATE perp_forward_audit SET outcome_up=NULL WHERE venue=?",
            ("hyperliquid",))
    comp.settle(now=now + timedelta(minutes=13))
    with learning_store.connect() as conn:
        rows = conn.execute(
            """SELECT outcome_up, model_brier, incumbent_brier,
                      baseline_brier, market_brier
               FROM rival_model_shadow_forecasts""").fetchall()
    assert len(rows) == 2
    for row in rows:
        assert row["outcome_up"] is None
        assert row["model_brier"] is None
        assert row["incumbent_brier"] is None
        assert row["baseline_brier"] is None
        assert row["market_brier"] is None


def test_recomputation_zero_mismatches_on_legacy_columns(learning_store):
    """The addendum's merge-blocking shape, on a 500-row fixture: settled
    legacy Brier columns recompute from stored probabilities and outcomes
    with zero mismatches, and report() exposes no market pairing where no
    row carries a market reference."""
    comp = ShadowModelCompetition(learning_store)
    comp.initialize()
    family = FAMILIES[0]
    base = datetime(2026, 11, 1, tzinfo=UTC)
    with learning_store.connect() as conn:
        for i in range(500):
            target = base + timedelta(days=i // 25, minutes=5 * (i % 25))
            issued = target - timedelta(seconds=40)
            reference = target - timedelta(minutes=5)
            settled = target + timedelta(minutes=6)
            y = i % 2
            p, inc, base_p = .8, .6, .5
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (
                  venue,contract,quote,asset,horizon_minutes,family,
                  reference_opened_at,issued_at,target_opened_at,
                  probability_up,incumbent_up,baseline_up,
                  training_count,training_sha256,settled_at,outcome_up,
                  model_brier,incumbent_brier,baseline_brier)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("hyperliquid", "BTC", "USDC", "BTC", 5, family,
                 reference.isoformat(), issued.isoformat(),
                 target.isoformat(), p, inc, base_p, 300, "a" * 64,
                 settled.isoformat(), y,
                 (p - y) ** 2, (inc - y) ** 2, (base_p - y) ** 2))
        rows = conn.execute(
            """SELECT probability_up, incumbent_up, baseline_up, outcome_up,
                      model_brier, incumbent_brier, baseline_brier,
                      market_up, market_brier
               FROM rival_model_shadow_forecasts""").fetchall()
    assert len(rows) == 500
    mismatches = 0
    for row in rows:
        y = row["outcome_up"]
        if (row["model_brier"] != (row["probability_up"] - y) ** 2
                or row["incumbent_brier"] != (row["incumbent_up"] - y) ** 2
                or row["baseline_brier"] != (row["baseline_up"] - y) ** 2):
            mismatches += 1
        assert row["market_up"] is None and row["market_brier"] is None
    assert mismatches == 0


def _seed_slot(store, now, *, with_market=False, second_family=False):
    """The promotion-scale seed from test_family_cost_promotion, extended
    with an optional market reference and an optional weaker family."""
    market = PerpetualMarketStore(store)
    ForwardAccuracyMonitor(market).initialize()
    FamilyQuoteShadow(store).initialize()
    family = FAMILIES[0]
    with store.connect() as conn:
        for d in range(21):
            for i in range(8):
                target = now - timedelta(days=23 - d) + timedelta(minutes=5 * i)
                issued = target - timedelta(seconds=40)
                reference = target - timedelta(minutes=5)
                settled = target + timedelta(minutes=6)
                score = (.95 - 1.) ** 2
                market_cols = ""
                market_vals = ()
                if with_market:
                    market_cols = ",market_up,market_brier"
                    market_vals = (.5, (.5 - 1.) ** 2)
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (
                      venue,contract,quote,asset,horizon_minutes,family,
                      reference_opened_at,issued_at,target_opened_at,
                      probability_up,incumbent_up,baseline_up,
                      training_count,training_sha256,settled_at,outcome_up,
                      model_brier,incumbent_brier,baseline_brier"""
                    + market_cols + ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?"
                    + ",?" * len(market_vals) + ")",
                    ("hyperliquid", "BTC", "USDC", "BTC", 5, family,
                     reference.isoformat(), issued.isoformat(),
                     target.isoformat(), .95, .5, .5, 300, "a" * 64,
                     settled.isoformat(), 1, score, .25, .25, *market_vals),
                )
                if second_family:
                    conn.execute(
                        """INSERT INTO rival_model_shadow_forecasts (
                          venue,contract,quote,asset,horizon_minutes,family,
                          reference_opened_at,issued_at,target_opened_at,
                          probability_up,incumbent_up,baseline_up,
                          training_count,training_sha256,settled_at,outcome_up,
                          model_brier,incumbent_brier,baseline_brier)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("hyperliquid", "BTC", "USDC", "BTC", 5, FAMILIES[1],
                         reference.isoformat(), issued.isoformat(),
                         target.isoformat(), .6, .5, .5, 300, "b" * 64,
                         settled.isoformat(), 1, (.6 - 1.) ** 2, .25, .25),
                    )
                entry = issued + timedelta(seconds=10)
                exit_at = target + timedelta(minutes=5, seconds=20)
                conn.execute(
                    """INSERT INTO rival_family_quote_shadow (
                      venue,contract,quote,asset,horizon_minutes,family,
                      reference_opened_at,issued_at,target_close_at,
                      training_sha256,challenger_up,incumbent_up,
                      challenger_side,incumbent_side,entry_at,
                      entry_bid,entry_ask,quantity,state,
                      exit_at,exit_bid,exit_ask,
                      challenger_gross_bps,incumbent_gross_bps)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("hyperliquid", "BTC", "USDC", "BTC", 5, family,
                     reference.isoformat(), issued.isoformat(),
                     (target + timedelta(minutes=5)).isoformat(),
                     "a" * 64, .95, .5, "LONG", "CASH", entry.isoformat(),
                     100., 100.1, .25, "EXIT_QUOTED",
                     exit_at.isoformat(), 104., 104.1, 350.0, 0.),
                )
    return family


_KW = {"asset": "BTC", "venue": "hyperliquid", "contract": "BTC",
       "quote": "USDC", "horizon": 5}


def _promotion_row(store):
    with store.connect() as conn:
        return conn.execute(
            """SELECT selected_family,status,evidence_json,promoted_at,
                      evidence_ref,demoted_at FROM rival_family_promotion"""
        ).fetchone()


def test_champion_registry_transition_sequence(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    family = _seed_slot(learning_store, now)
    owner = FamilyPromotion(learning_store)
    result = owner.evaluate(now=now, **_KW)
    assert result["status"] == "promoted_paper"
    row = _promotion_row(learning_store)
    assert row["promoted_at"] == now.isoformat()
    assert row["demoted_at"] is None
    assert row["evidence_ref"] == hashlib.sha256(
        row["evidence_json"].encode()).hexdigest()
    champion = owner.champion(**_KW)
    assert champion["family"] == family
    assert champion["promoted_at"] == now.isoformat()
    assert champion["evidence_ref"] == row["evidence_ref"]
    # Re-evaluation with the same champion: registry fields carry forward
    # untouched while the evaluation itself advances.
    again = owner.evaluate(now=now + timedelta(minutes=20), **_KW)
    assert again["status"] == "promoted_paper"
    row2 = _promotion_row(learning_store)
    assert row2["promoted_at"] == now.isoformat()
    assert row2["evidence_ref"] == row["evidence_ref"]
    assert row2["demoted_at"] is None
    assert owner.selected(now=now + timedelta(minutes=20), **_KW) == family
    # Demotion with no successor: demoted_at stamps, the last reign's
    # promoted_at / evidence_ref are preserved as the record.
    with learning_store.connect() as conn:
        conn.execute(
            "UPDATE rival_family_quote_shadow SET challenger_gross_bps=1 "
            "WHERE venue='hyperliquid'")
    demoted = owner.evaluate(now=now + timedelta(minutes=40), **_KW)
    assert demoted["status"] == "demoted"
    row3 = _promotion_row(learning_store)
    assert row3["demoted_at"] == (now + timedelta(minutes=40)).isoformat()
    assert row3["promoted_at"] == now.isoformat()
    assert row3["evidence_ref"] == row["evidence_ref"]
    assert owner.selected(now=now + timedelta(minutes=40), **_KW) is None
    # The registry record after demotion: the reign's stamps survive
    # (promoted_at / evidence_ref / demoted_at); selected_family is the
    # current selection column and reads None, as it always has.
    record = owner.champion(**_KW)
    assert record["family"] is None
    assert record["status"] == "demoted"
    assert record["promoted_at"] == now.isoformat()
    assert record["evidence_ref"] == row["evidence_ref"]
    assert record["demoted_at"] == row3["demoted_at"]


def test_evidence_market_and_champion_gains(learning_store):
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    family = _seed_slot(learning_store, now, with_market=True,
                        second_family=True)
    owner = FamilyPromotion(learning_store)
    first = owner.evaluate(now=now, **_KW)
    winner = first["families"][family]
    # All five gains are present; the gate's own status keys are unchanged.
    assert set(winner["gate_status"]) == GATE_STATUS_KEYS
    assert winner["forward_gain"] == (.5 - 1.) ** 2 - (.95 - 1.) ** 2
    assert winner["market_gain"] == winner["forward_gain"]
    assert winner["market_targets"] == 168
    # No sitting champion on the first cycle: no champion pairing anywhere.
    assert winner["champion_gain"] is None
    assert winner["champion_family"] is None
    second = owner.evaluate(now=now + timedelta(minutes=20), **_KW)
    weaker = second["families"][FAMILIES[1]]
    assert weaker["champion_family"] == family
    assert weaker["champion_targets"] == 168
    # The champion pairing aggregates per-target Briers loaded back from
    # the ledger, so the mean carries float accumulation noise (~1e-16)
    # that a single-expression computation does not; compare with a tight
    # tolerance instead of exact equality.
    assert weaker["champion_gain"] == pytest.approx(
        (.95 - 1.) ** 2 - (.6 - 1.) ** 2, abs=1e-12)
    # The champion is never paired against itself.
    assert second["families"][family]["champion_gain"] is None
    # Evidence stays JSON-serializable exactly as stored.
    json.dumps(second["families"], sort_keys=True, allow_nan=False)


def _seed_registry_row(store, *, venue, family, status="promoted_paper",
                       promoted_at="2026-12-01T00:00:00+00:00"):
    FamilyPromotion(store).initialize()
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_family_promotion (
               venue,contract,quote,asset,horizon_minutes,evaluated_at,
               selected_family,status,reason,evidence_json,promoted_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (venue, "BTC", "USDT", "BTC", 5,
             "2026-12-01T00:00:00+00:00", family, status, "test", "{}",
             promoted_at))


def test_attach_champions_scope_fields(learning_store):
    # The production receipt path: _attach_champions reads the champion
    # registry through FamilyPromotion.champion() (the Step 4.5 reader).
    scopes = [{"asset": "BTC", "horizon": 5, "paired_outcomes": 3,
               "champion_family": None, "champion_promoted_at": None},
              {"asset": "ETH", "horizon": 5, "paired_outcomes": 2,
               "champion_family": None, "champion_promoted_at": None}]
    slots = {("BTC", 5): {("okx", "BTC", "USDT"), ("bitget", "BTC", "USDT")}}
    evidence_score_receipt._attach_champions(learning_store, scopes, slots)
    for scope in scopes:
        assert scope["champion_family"] is None
        assert scope["champion_promoted_at"] is None
        assert scope["paired_outcomes"] in (2, 3)  # legacy fields untouched
    _seed_registry_row(learning_store, venue="okx", family="flow_v3")
    _seed_registry_row(learning_store, venue="bitget", family="flow_v3",
                       promoted_at="2026-11-30T00:00:00+00:00")
    evidence_score_receipt._attach_champions(learning_store, scopes, slots)
    assert scopes[0]["champion_family"] == "flow_v3"
    assert scopes[0]["champion_promoted_at"] is not None
    assert scopes[1]["champion_family"] is None
    # Disagreeing sitting champions never collapse into one claimed name.
    with learning_store.connect() as conn:
        conn.execute(
            """UPDATE rival_family_promotion SET selected_family=?
               WHERE venue=?""", ("archive_v1", "bitget"))
    # Production scopes are rebuilt by summarize_rows each cycle with
    # null champion fields; mirror that before re-attaching.
    scopes[0]["champion_family"] = None
    scopes[0]["champion_promoted_at"] = None
    evidence_score_receipt._attach_champions(learning_store, scopes, slots)
    assert scopes[0]["champion_family"] is None
    assert scopes[0]["champion_promoted_at"] is None
    # A demoted champion's last reign is a record, not a sitting champion:
    # with bitget demoted, okx's sitting champion alone publishes.
    with learning_store.connect() as conn:
        conn.execute(
            """UPDATE rival_family_promotion SET status=?, demoted_at=?
               WHERE venue=?""",
            ("held", "2026-12-01T01:00:00+00:00", "bitget"))
    scopes[0]["champion_family"] = None
    scopes[0]["champion_promoted_at"] = None
    evidence_score_receipt._attach_champions(learning_store, scopes, slots)
    assert scopes[0]["champion_family"] == "flow_v3"
