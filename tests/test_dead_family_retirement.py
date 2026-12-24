"""Owner-ordered retirement of the dead perp promotion trial (2026-12-12).

The trial's verdicts were already in -- the pooled designs failed the
unchanged promotion gate on merit on 2026-11-29, the day-21 reads
completed 2026-12-11 with every scope held, and the live record at the
order measured 110 scopes, 0 ever promoted, 0 ever selected. These
tests pin the retirement's three halves against the production
bindings (no overlay lifted):

* the retired set is exactly the measured dead set -- every family in
  the live promotion evidence at the order, named or by artifact
  prefix -- and nothing outside it;
* production issuance stops by the two mechanisms the code already
  has: the funnel-retired subset (the base competition pair and the
  lab / pooled / boosted artifact classes) issues no new shadow rows
  through the issuance funnel, while the named challenger families are
  stopped at their own ISSUE_* switches in forward_audit -- and a
  family outside the set still issues through the funnel;
* FamilyPromotion.evaluate() writes no promotion row for a scope whose
  families are all retired (the driver then idles, canary included),
  while a scope with a live family evaluates and writes as before;
* the Models board strips retired families from the evidence at
  render: live table, stopped record and counts, immediately.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app import trial_board
from parlay_bot.perpetuals import forward_audit
from parlay_bot.perpetuals import promotion_driver as driver
from parlay_bot.perpetuals.family_governance import FamilyPromotion
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import (
    RETIRED_PROMOTION_FAMILIES,
    ShadowModelCompetition,
    promotion_family_retired,
)
from parlay_bot.storage.hot import SQLiteHotStore
from tests.test_family_cost_promotion import _seed
from tests.test_promotion_driver import NOW, _scope_row, _seed_candle

# Every family key present in the live rival_family_promotion evidence
# on 2026-12-12, measured in production at the owner's order.
EVIDENCE_FAMILIES = (
    "calib_incumbent_v1", "cross_all_v1", "cross_v1", "gaussian_nb_v1",
    "knn21_v1", "lab_15m_2e87c2096f", "lab_15m_671c4bc494",
    "lab_15m_dbe2acdd72", "lab_15m_e156a9f8e4", "lab_15m_e75e1e9e49",
    "lab_5m_24a17f9781", "lab_5m_7350e77a31", "lab_5m_b8a8b1dd38",
    "lab_5m_d91792a758", "lab_60m_50ca1de818", "lab_60m_d884e124bc",
    "lab_60m_db479e743e", "lab_60m_ee71b71dd7",
    "pooled_15m_1a10acfb6945", "pooled_15m_6adbebe5f234",
    "pooled_5m_1273de73aa15", "pooled_60m_af45f2997b70",
    "regime_live_fast_v1", "regime_live_v1", "regime_v1",
    "regime_wild_v1", "xmarket_v1",
    # Still issuing at the order, same trial funnel, same dead class.
    "boosted_catboost_c47c2a343862", "boosted_lightgbm_ec743bc0d189",
    "boosted_xgboost_35868b765e53",
)


def test_every_family_in_the_live_evidence_is_retired():
    for family in EVIDENCE_FAMILIES:
        assert promotion_family_retired(family), family


def test_the_named_set_is_exact():
    assert RETIRED_PROMOTION_FAMILIES == frozenset((
        "calib_incumbent_v1", "cross_all_v1", "cross_v1",
        "gaussian_nb_v1", "knn21_v1", "regime_live_fast_v1",
        "regime_live_v1", "regime_v1", "regime_wild_v1", "xmarket_v1",
    ))


def test_families_outside_the_dead_set_are_not_retired():
    """The offline pins, flow/liq, the factory timing challengers and
    the screened historical intake keep their own paths: the
    retirement is the measured dead set, not the whole funnel."""
    for family in ("archive_v1", "gbm_v1", "regime_v2", "volcal_v1",
                   "flow_v1", "flow_v3", "liq_v1",
                   "historical_abcdefabcdefabcdefabcdefabcdefabcdefabcd",
                   "factory_15m_probe", "incumbent", "some_future_family"):
        assert not promotion_family_retired(family), family


# --- Issuance ---------------------------------------------------------------


def _issue(comp, conn, *, prepared_predictions=None, challengers=(),
           pooled=()):
    now = datetime(2026, 12, 12, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    return comp.issue(
        conn, samples=[], features=(0.25,) * 10, now=now,
        venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
        horizon=5, reference_opened_at=opened,
        target_opened_at=opened + timedelta(minutes=5),
        issued_at=now - timedelta(seconds=20),
        incumbent_up=0.6, baseline_up=0.45,
        challengers=challengers, pooled=pooled,
        prepared={"predictions": prepared_predictions or {},
                  "training_count": 0, "fingerprint": "0" * 64},
    )


def _issued_families(hot):
    with hot.connect() as conn:
        return [row["family"] for row in conn.execute(
            "SELECT family FROM rival_model_shadow_forecasts ORDER BY family")]


def _competition(hot):
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    return comp


@pytest.mark.parametrize("family", [
    "lab_5m_7350e77a31", "boosted_xgboost_35868b765e53",
    "pooled_5m_000000000000",
])
def test_funnel_retired_families_issue_no_shadow_rows(learning_store, family):
    """Through the challenger entry point of the funnel -- including a
    never-before-seen pooled artifact name, retired by prefix. Only
    the funnel-retired subset is filtered here; the named challenger
    families are stopped at their own cycle switches instead (pinned
    by the switch test below)."""
    hot = learning_store
    comp = _competition(hot)
    item = {"family": family, "probability": 0.55,
            "training_rows": 10, "model_sha256": "b" * 64}
    with hot.connect() as conn:
        assert _issue(comp, conn, challengers=(item,)) == 0
    assert _issued_families(hot) == []


def test_retired_base_pair_issues_no_shadow_rows(learning_store):
    """The base competition pair enters predictions through prepare(),
    not the challenger loop: the assembled-dict filter covers it."""
    hot = learning_store
    comp = _competition(hot)
    with hot.connect() as conn:
        assert _issue(comp, conn, prepared_predictions={
            "gaussian_nb_v1": 0.55, "knn21_v1": 0.45}) == 0
    assert _issued_families(hot) == []


def test_a_live_family_on_the_same_call_still_issues(learning_store):
    """The filter is family-exact: a non-retired challenger riding the
    same issuance call as retired families keeps its row."""
    hot = learning_store
    comp = _competition(hot)
    live = {"family": "flow_v1", "probability": 0.55,
            "training_rows": 10, "model_sha256": "e" * 64}
    dead = {"family": "lab_5m_7350e77a31", "probability": 0.55,
            "training_rows": 10, "model_sha256": "b" * 64}
    with hot.connect() as conn:
        assert _issue(comp, conn, challengers=(dead, live)) == 1
    assert _issued_families(hot) == ["flow_v1"]


def test_retired_named_families_are_stopped_at_their_cycle_switches():
    """The named challenger families are prepared by the bot cycle
    under their own ISSUE_* switches; the retirement flips those
    switches off (xmarket's was already off since 2026-11-30). The
    2026-12-24 owner kill order (pipes audit) added the perp
    programme's two remaining issuance switches -- the competition
    funnel's master switch and the pooled switch -- to the off list.
    The switches of everything outside the dead set stay on,
    including the factory timing switch (M9's own ledger) and the
    archive / gbm / volcal switches (the live-vector path M9's
    timing issuance rides)."""
    for name in (
        "ISSUE_CALIBRATED_CHALLENGERS",
        "ISSUE_CROSS_V1_CHALLENGERS",
        "ISSUE_REGIME_V1_CHALLENGERS",
        "ISSUE_REGIME_WILD_V1_CHALLENGERS",
        "ISSUE_REGIME_LIVE_V1_CHALLENGERS",
        "ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS",
        "ISSUE_LAB_CHALLENGERS",
        "ISSUE_XMARKET_V1_CHALLENGERS",
        "ISSUE_COMPETITION_CHALLENGERS",
        "ISSUE_POOLED_CHALLENGERS",
    ):
        assert getattr(forward_audit, name) is False, name
    for name in (
        "ISSUE_ARCHIVE_V1_CHALLENGERS",
        "ISSUE_GBM_V1_CHALLENGERS",
        "ISSUE_VOLCAL_V1_CHALLENGERS",
        "ISSUE_FACTORY_TIMING_CHALLENGERS",
    ):
        assert getattr(forward_audit, name) is True, name


def test_switch_gated_family_is_not_funnel_filtered(learning_store):
    """A direct issue() call for a switch-gated retired family still
    writes: the funnel deliberately leaves those families to their
    switches, so their machinery (learners, recovery paths) keeps
    working in tests and under a future owner-ordered switch flip.
    Production stops because the cycle never prepares them."""
    hot = learning_store
    comp = _competition(hot)
    item = {"family": "cross_v1", "probability": 0.55,
            "training_rows": 10, "model_sha256": "b" * 64}
    with hot.connect() as conn:
        assert _issue(comp, conn, challengers=(item,)) == 1
    assert _issued_families(hot) == ["cross_v1"]


# --- Evaluation / driver ------------------------------------------------------


def _seed_forecast(store, *, family, asset="BTC", venue="hyperliquid",
                   horizon=5, now):
    target = now - timedelta(hours=1)
    issued = target - timedelta(seconds=40)
    reference = target - timedelta(minutes=5)
    settled = target + timedelta(minutes=6)
    score = (.95 - 1.) ** 2
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts (
              venue,contract,quote,asset,horizon_minutes,family,
              reference_opened_at,issued_at,target_opened_at,
              probability_up,incumbent_up,baseline_up,
              training_count,training_sha256,settled_at,outcome_up,
              model_brier,incumbent_brier,baseline_brier)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (venue, asset, "USDC", asset, horizon, family,
             reference.isoformat(), issued.isoformat(), target.isoformat(),
             .95, .5, .5, 300, "a" * 64, settled.isoformat(), 1,
             score, .25, .25),
        )


def _promotion_rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM rival_family_promotion"
        ).fetchone()["n"]


def test_evaluate_writes_no_row_when_every_family_is_retired(tmp_path):
    store = SQLiteHotStore(tmp_path / "retired-eval.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        now = datetime(2026, 12, 12, 12, tzinfo=UTC)
        _seed_forecast(store, family="cross_v1", now=now)
        result = FamilyPromotion(store).evaluate(
            asset="BTC", venue="hyperliquid", contract="BTC",
            quote="USDC", horizon=5, now=now)
        assert result["status"] == "retired"
        assert result["selected_family"] is None
        assert result["families"] == {}
        assert _promotion_rows(store) == 0
    finally:
        store.close()


def test_evaluate_still_writes_for_a_live_family(tmp_path):
    store = SQLiteHotStore(tmp_path / "live-eval.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        now = datetime(2026, 12, 12, 12, tzinfo=UTC)
        _seed_forecast(store, family="cross_v1", now=now)
        _seed_forecast(store, family="flow_v3", asset="ETH", now=now)
        result = FamilyPromotion(store).evaluate(
            asset="ETH", venue="hyperliquid", contract="ETH",
            quote="USDC", horizon=5, now=now)
        assert result["status"] == "held"
        assert set(result["families"]) == {"flow_v3"}
        assert _promotion_rows(store) == 1
    finally:
        store.close()


def test_driver_idles_on_a_retired_scope(tmp_path):
    """End to end through the worker's driver: the slot's scope is
    selected as before, evaluate() writes nothing, the cycle reports
    the retired skip, and the shadow canary agrees -- no error, no
    row, no restore churn."""
    store = SQLiteHotStore(tmp_path / "retired-driver.sqlite")
    try:
        _seed_candle(store, observed_at=NOW)
        slot, scope = driver.select_proof_scope(store, NOW)
        assert scope is not None
        _seed(store, NOW, quote_count=0, horizon=scope[3])
        report = driver.run_promotion_cycle(store, now=NOW, shadow=False)
        assert report["scope"] == scope
        assert report["status"] == "retired"
        assert report["error"] is None
        assert _scope_row(store, scope) is None
        canary = driver.run_shadow_canary(store, slot=slot)
        assert canary["canary_status"] == "RETIRED"
        assert _scope_row(store, scope) is None
    finally:
        store.close()


# --- Board --------------------------------------------------------------------


def _info(days, targets, gain, **extra):
    return {"days": days, "targets": targets, "forward_gain": gain, **extra}


def _board_store(tmp_path, evidence, name="board.sqlite"):
    from parlay_bot.perpetuals.early_stop import SCHEMA
    from parlay_bot.perpetuals.family_governance import (
        FAMILY_PROMOTION_SCHEMA,
    )

    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / name)
    ShadowModelCompetition(store).initialize()
    with store.connect() as conn:
        conn.executescript(FAMILY_PROMOTION_SCHEMA)
        conn.execute(SCHEMA)
        conn.execute(
            """INSERT INTO rival_family_promotion
               (venue,contract,quote,asset,horizon_minutes,evaluated_at,
                selected_family,status,reason,evidence_json)
               VALUES ('okx','BTC-okx','USDT','BTC',5,?,NULL,'held','test',?)""",
            (now.isoformat(), json.dumps(evidence)),
        )
    return store, now


def test_board_strips_retired_families_at_render(tmp_path):
    store, now = _board_store(tmp_path, {
        "cross_v1": _info(22, 5400, .002),
        "lab_5m_24a17f9781": _info(22, 5400, .004),
        "pooled_5m_1273de73aa15": _info(22, 5400, -.002),
        "archive_v1": _info(12, 300, .003),
    })
    try:
        board = trial_board.read(store, asset="BTC", horizon=5, now=now)
        assert [r.family for r in board["rows"]] == ["archive_v1"]
        assert [r.family for r in board["all_rows"]] == ["archive_v1"]
        assert board["trials"] == 1 and board["trials_all"] == 1
        assert board["unavailable"] is False
    finally:
        store.close()


def test_board_with_only_retired_families_is_plainly_empty(tmp_path):
    store, now = _board_store(tmp_path, {
        "gaussian_nb_v1": _info(22, 5500, -.006),
        "regime_v1": _info(22, 5400, .002),
    }, name="empty.sqlite")
    try:
        board = trial_board.read(store, asset="BTC", horizon=5, now=now)
        assert board["rows"] == [] and board["all_rows"] == []
        assert board["trials"] == 0 and board["trials_all"] == 0
        assert board["unavailable"] is False
        from parlay_bot.discord_app.home import _trials_sections

        section = _trials_sections({"trials": board})
        assert section["count"] == 0
        assert section["leader"].startswith(
            "No active scored model comparisons here.")
        assert "No model is on trial here right now" in section["proving"]
    finally:
        store.close()
