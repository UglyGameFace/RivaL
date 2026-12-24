"""Trial issuance: stopped 2026-11-19 (price-first pivot, PR #704),
resumed 2026-11-25 on the owner's direct order.

Pins the resumed state at the shipped defaults:
(i) the config defaults reopen the feeding intakes the stop closed
    (Model Lab refill, scheduled variants) while Track 1 convergence
    collection and the research loop's advancing stay on, as they were
    throughout;
(ii) every issuance switch the stop turned off defaults ON again, and
    the families retired on their own graded records (flow_v1-v3,
    liq_v1, regime_v2 before the stop; xmarket_v1 on 2026-11-30 under
    the owner's waste-stop directive) stay OFF;
(iii) a forecast cycle at the default issuance switches issues the live
    per-stream logistic AND shadow-family rows;
(iv) settlement and grading of already-issued forecasts (incumbent and
    shadow alike) keep processing;
(v) the research-loop driver opens new scheduled variants at the
    default, and opens nothing when they are explicitly disabled.

Promotion gates are untouched by the resume: issuance only lets
evidence accrue again.

Update 2026-12-08 (variation freeze, the owner's direct order): the
pooled short-horizon direction model measured below its own
historical UP-rate baseline over the latest 7-day exchange sample,
so the two new-variation intakes (Model Lab refill, scheduled
variants) are frozen at the shipped defaults again while the
registered late-window test finishes under its frozen rules. The
tests below pin the frozen defaults; experiments and families
already open still advance, score and close, and settlement and
grading of already-issued forecasts are untouched.

Update 2026-12-12 (dead-family retirement, the owner's direct
order): the promotion trial's families are retired as a set -- their
verdicts were in (pooled gate FAIL 2026-11-29; day-21 reads
2026-12-11 all held; 110 scopes, 0 ever promoted). The issuance
switches below still default as pinned, but a retired family issues
no shadow rows at any switch setting: the retirement filter sits in
the issuance funnel itself (model_competition.RETIRED_PROMOTION_*).
Test (iii) now pins the retired state: a default cycle issues the
live logistic and no retired-trial shadow rows. Settlement and
grading of already-issued forecasts are untouched, as before.

Update 2026-12-17 (Model Lab refill resumed): the 2026-12-08 freeze
on the lab intake was conditioned on the registered late-window test
finishing under its frozen rules; that lane was retired on
2026-12-15, and by 2026-12-17 the lab roster had drained to 1 active
design of 12 slots with only 15 designs ever tried out of 6,480
combinations per timeframe -- a pipeline that opens nothing can
never produce a candidate. rival_lab_refill_enabled therefore
defaults ON again. The scheduled-variants intake stays frozen, and
no passing bar or promotion gate changes.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.config import Settings
from parlay_bot.perpetuals import forward_audit
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.perpetuals.model_lab import ModelLab
from parlay_bot.research.research_loop_driver import drive_research_loop_tick
from parlay_bot.storage.hot import SQLiteHotStore
from tests.test_autoloop_variants import NOW, _FakeDrive, _store
from tests.test_regime_live import _seed_shape_candles

_FLAG_ENV = (
    "RIVAL_LAB_REFILL_ENABLED",
    "RIVAL_SCHEDULED_VARIANTS_ENABLED",
    "RIVAL_LLM_HYPOTHESES_ENABLED",
    "RIVAL_CONVERGENCE_QUOTES_ENABLED",
    "RIVAL_RESEARCH_LOOP_ENABLED",
)


def test_config_defaults_freeze_the_variation_intakes(monkeypatch):
    for name in _FLAG_ENV:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    # The 2026-12-08 variation freeze closed the two new-variation
    # intakes at the shipped defaults. The Model Lab intake resumed
    # 2026-12-17 (see the module docstring); the scheduled-variants
    # intake stays frozen.
    assert settings.rival_lab_refill_enabled is True
    assert settings.rival_scheduled_variants_enabled is False
    # Track 1 convergence collection stays on, untouched.
    assert settings.rival_convergence_quotes_enabled is True
    # The research loop still advances and closes open experiments.
    assert settings.rival_research_loop_enabled is True


def test_issuance_switches_default_to_issuing():
    # Archive / gbm / volcal stay on: the live vector they gate is
    # the same one M9's factory-timing issuance rides, so the
    # 2026-12-24 perp-programme kill could not flip them without
    # stopping a protected test. Pooled + competition moved to the
    # retired list in test_retired_families_stay_off below.
    for name in (
        "ISSUE_ARCHIVE_V1_CHALLENGERS",
        "ISSUE_GBM_V1_CHALLENGERS",
        "ISSUE_VOLCAL_V1_CHALLENGERS",
    ):
        assert getattr(forward_audit, name) is True, name


def test_pipe_kill_flags_default_off(monkeypatch):
    """Owner kill order 2026-12-24 (pipes audit): the Kalshi
    up/down forecast loop and the advance-forecast stage ship
    retired — their Settings flags default off, and only an
    explicit env opt-in revives them."""
    for name in ("RIVAL_KALSHI_UPDOWN_ENABLED",
                 "RIVAL_ADVANCE_FORECASTS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.rival_kalshi_updown_enabled is False
    assert settings.rival_advance_forecasts_enabled is False


def test_retired_families_stay_off():
    # Retired on their own graded records before the 2026-11-19 stop;
    # the resume does not revive them. XMarket joined them on
    # 2026-11-30 (owner's waste-stop directive, cleanup audit A5):
    # fits frozen at 2026-11-13, 0 of 40 scopes qualified. The
    # 2026-12-12 dead-family retirement added the remaining promotion
    # trial families' own switches to the off list. The 2026-12-24
    # owner kill order (pipes audit, perp programme) added the
    # pooled and competition issuance switches.
    for name in (
        "ISSUE_FLOW_CHALLENGERS",
        "ISSUE_FLOW_V3_CHALLENGERS",
        "ISSUE_LIQ_V1_CHALLENGERS",
        "ISSUE_REGIME_V2_CHALLENGERS",
        "ISSUE_XMARKET_V1_CHALLENGERS",
        "ISSUE_REGIME_V1_CHALLENGERS",
        "ISSUE_REGIME_WILD_V1_CHALLENGERS",
        "ISSUE_REGIME_LIVE_V1_CHALLENGERS",
        "ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS",
        "ISSUE_CROSS_V1_CHALLENGERS",
        "ISSUE_LAB_CHALLENGERS",
        "ISSUE_CALIBRATED_CHALLENGERS",
        "ISSUE_POOLED_CHALLENGERS",
        "ISSUE_COMPETITION_CHALLENGERS",
    ):
        assert getattr(forward_audit, name) is False, name


def _counts(store):
    with store.connect() as conn:
        shadow = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts").fetchone()["n"]
        incumbent = conn.execute(
            "SELECT COUNT(*) AS n FROM perp_forward_audit WHERE model_version=?",
            (MODEL,)).fetchone()["n"]
    return shadow, incumbent


def test_cycle_at_defaults_issues_incumbent_and_no_retired_shadow_rows(tmp_path):
    # Fixed past stamp (as in test_model_lab's cycle test) so the +5/+10
    # minute cycles stay behind the wall clock the cycle validates against.
    now = datetime(2026, 11, 11, 12, tzinfo=UTC)
    store = SQLiteHotStore(tmp_path / "resumed-cycle.sqlite")
    market = PerpetualMarketStore(store)
    try:
        _seed_shape_candles(market, now=now, shape="trend")
        # A full lab roster is open, but every family that roster
        # could issue belongs to the retired promotion trial
        # (2026-12-12) and lab issuance is off at the defaults, so the
        # cycle proves the retirement end to end: the live logistic
        # issues, and no retired family lands a shadow row.
        market.model_lab = ModelLab(store, refill_enabled=True)
        market.model_lab.review(now)
        assert market.model_lab.active(5)
        monitor = ForwardAccuracyMonitor(market)
        monitor.run_once(now=now)
        monitor.run_once(now=now + timedelta(minutes=5))
        monitor.run_once(now=now + timedelta(minutes=10))
        _, incumbent = _counts(store)
        assert incumbent >= 1  # the live logistic is untouched
        # The retired trial issues nothing: not one shadow row belongs
        # to a retired family, whatever else the cycle may issue.
        from parlay_bot.perpetuals.model_competition import (
            promotion_family_retired,
        )

        with store.connect() as conn:
            issued_families = [row["family"] for row in conn.execute(
                "SELECT DISTINCT family FROM rival_model_shadow_forecasts")]
        assert not [f for f in issued_families if promotion_family_retired(f)]
    finally:
        store.close()


def test_cycle_still_settles_preexisting_forecasts(tmp_path):
    now = datetime.now(UTC)
    boundary = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    reference = boundary - timedelta(minutes=65)
    target = boundary - timedelta(minutes=60)
    issued = reference + timedelta(minutes=5)
    store = SQLiteHotStore(tmp_path / "resumed-settle.sqlite")
    market = PerpetualMarketStore(store)
    try:
        _seed_shape_candles(market, now=now, shape="trend")
        monitor = ForwardAccuracyMonitor(market)
        monitor.initialize()
        ShadowModelCompetition(store).initialize()
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO perp_forward_audit (
                     venue,contract,quote,asset,horizon_minutes,model_version,
                     reference_opened_at,reference_close,issued_at,target_opened_at,
                     probability_up,baseline_up,training_evaluated,settled_at,outcome_up)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("hyperliquid", "BTC", "USDC", "BTC", 5, MODEL,
                 reference.isoformat(), 100.0, issued.isoformat(),
                 target.isoformat(), 0.6, 0.45, 100, None, None),
            )
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts
                   (venue,contract,quote,asset,horizon_minutes,family,
                    reference_opened_at,issued_at,target_opened_at,
                    probability_up,incumbent_up,baseline_up,
                    training_count,training_sha256,settled_at,outcome_up,
                    model_brier,incumbent_brier,baseline_brier)
                   VALUES ('hyperliquid','BTC','USDC','BTC',5,?,?,?,?,?,?,?,100,?,
                           ?,?,?,?,?)""",
                ("gaussian_nb_v1", reference.isoformat(), issued.isoformat(),
                 target.isoformat(), 0.6, 0.6, 0.45, "a" * 64,
                 None, None, None, None, None),
            )
        monitor.run_once(now=now)
        with store.connect() as conn:
            incumbent = conn.execute(
                "SELECT settled_at, outcome_up FROM perp_forward_audit "
                "WHERE model_version=?", (MODEL,)).fetchall()
            shadow = conn.execute(
                "SELECT issued_at, settled_at, outcome_up "
                "FROM rival_model_shadow_forecasts"
            ).fetchall()
        # The pre-existing pair settled and graded.
        assert any(row["settled_at"] is not None and row["outcome_up"] is not None
                   for row in incumbent)
        preexisting = [row for row in shadow
                       if row["issued_at"] == issued.isoformat()]
        assert len(preexisting) == 1
        assert preexisting[0]["settled_at"] is not None
        assert preexisting[0]["outcome_up"] is not None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_tick_opens_at_default_and_nothing_when_disabled(tmp_path, monkeypatch):
    for name in _FLAG_ENV:
        monkeypatch.delenv(name, raising=False)
    # Disabled leg (fresh store): the tick opens nothing.
    (tmp_path / "disabled").mkdir()
    store = _store(tmp_path / "disabled")
    try:
        drive = _FakeDrive()
        out = await drive_research_loop_tick(
            store, drive=drive, now=NOW, scheduled_variants_enabled=False)
        assert out["status"] == "nothing_to_advance", out
        with store.connect() as conn:
            tables = {row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            opened = 0
            if "research_experiments" in tables:
                opened = conn.execute(
                    "SELECT COUNT(*) AS n FROM research_experiments"
                ).fetchone()["n"]
        assert opened == 0
    finally:
        store.close()
    # Default leg (fresh store): production wires the driver's flag
    # from Settings (bot.py); under the 2026-12-08 variation freeze
    # the shipped default is off, so the same tick opens nothing.
    # Explicitly enabled, the tick still opens as before.
    (tmp_path / "default").mkdir()
    store = _store(tmp_path / "default")
    try:
        out = await drive_research_loop_tick(
            store, drive=_FakeDrive(), now=NOW,
            scheduled_variants_enabled=(
                Settings(_env_file=None).rival_scheduled_variants_enabled))
        assert out["status"] == "nothing_to_advance", out
        out = await drive_research_loop_tick(
            store, drive=_FakeDrive(), now=NOW,
            scheduled_variants_enabled=True)
        assert out["status"] == "opened", out
    finally:
        store.close()
