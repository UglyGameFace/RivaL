"""End-to-end family learning, quote shadow and fail-closed paper promotion."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import family_governance
from parlay_bot.perpetuals.family_governance import (
    MAX_INVALID_RATE,
    QUOTE_RECORDER_START,
    FamilyPromotion,
    quote_recorder_start,
    valid_records_ok,
)


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the promotion gate's mechanics end to end.
    The owner-ordered promotion-trial retirement (2026-12-12) is lifted
    here so the gate is tested on its own terms; the retirement overlay
    has its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        family_governance, "promotion_family_retired", lambda family: False)
from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.live_quotes import (
    SOURCE_QUOTE_CURRENCIES,
    PerpReferenceBook,
)
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import FAMILIES


def _seed(store, now, *, quote_count=168, gross=350.0, venue="hyperliquid", horizon=5):
    market = PerpetualMarketStore(store)
    ForwardAccuracyMonitor(market).initialize()
    FamilyQuoteShadow(store).initialize()
    family = FAMILIES[0]
    with store.connect() as conn:
        for d in range(21):
            for i in range(8):
                target = now-timedelta(days=23-d)+timedelta(minutes=horizon*i)
                issued = target-timedelta(seconds=40)
                reference = target-timedelta(minutes=5)
                settled = target+timedelta(minutes=6)
                score = (.95-1.)**2
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (
                      venue,contract,quote,asset,horizon_minutes,family,
                      reference_opened_at,issued_at,target_opened_at,
                      probability_up,incumbent_up,baseline_up,
                      training_count,training_sha256,settled_at,outcome_up,
                      model_brier,incumbent_brier,baseline_brier)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (venue,"BTC","USDC","BTC",horizon,family,
                     reference.isoformat(),issued.isoformat(),target.isoformat(),
                     .95,.5,.5,300,"a"*64,settled.isoformat(),1,
                     score,.25,.25),
                )
                if d*8+i >= quote_count:
                    continue
                entry=issued+timedelta(seconds=10)
                exit_at=target+timedelta(minutes=5,seconds=20)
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
                    (venue,"BTC","USDC","BTC",horizon,family,
                     reference.isoformat(),issued.isoformat(),
                     (target+timedelta(minutes=5)).isoformat(),
                     "a"*64,.95,.5,"LONG","CASH",entry.isoformat(),
                     100.,100.1,.25,"EXIT_QUOTED",
                     exit_at.isoformat(),104.,104.1,gross,0.),
                )
    return family


def test_source_exact_family_paper_promotion_demotes_and_expires(learning_store):
    now=datetime(2026,12,20,16,tzinfo=UTC)
    family=_seed(learning_store,now)
    owner=FamilyPromotion(learning_store)
    kwargs={"asset":"BTC","venue":"hyperliquid","contract":"BTC",
            "quote":"USDC","horizon":5}
    result=owner.evaluate(now=now,**kwargs)
    assert result["selected_family"]==family
    assert result["status"]=="promoted_paper"
    evidence=result["families"][family]
    assert evidence["targets"]==168
    assert evidence["days"]==21
    assert evidence["closed_quotes"]==168
    assert evidence["quote_coverage"]==1.
    assert evidence["calibration_status"]=="research_screen_passed"
    assert evidence["cost_proof"]["severe"]["qualified"]
    assert not result["real_fills_verified"]
    assert owner.selected(now=now,**kwargs)==family
    assert owner.selected(now=now+timedelta(hours=49),**kwargs) is None
    proof=owner.venue_summary(now=now,model_version=family,**kwargs)
    assert proof["model_beats_baseline"] and proof["watch_evidence_passes"]
    assert not proof["real_fills_verified"]
    assert not owner.venue_summary(
        now=now,model_version="knn21_v1",**kwargs,
    )["watch_evidence_passes"]
    assert owner.selected(now=now,**{**kwargs,"venue":"okx"}) is None
    # Same forecast outcomes do not rescue the model when observed books
    # no longer prove favorable after-cost execution.
    with learning_store.connect() as conn:
        conn.execute(
            """UPDATE rival_family_quote_shadow SET challenger_gross_bps=1
               WHERE venue='hyperliquid'""",
        )
    reevaluated=owner.evaluate(now=now,**kwargs)
    assert reevaluated["status"]=="demoted"
    assert owner.selected(now=now,**kwargs) is None


def test_pre_recorder_targets_leave_the_coverage_denominator(learning_store):
    """Coverage-window alignment (policy audit decision 1): a target issued
    before its venue's quote recorder existed could never be covered, so it
    is excluded from the coverage denominator and the after-cost proof --
    while the paired legs still score it."""
    # Hyperliquid's recorder start is 2026-11-16T03:35:22Z. With
    # now=2026-11-20 the seed's 21 days span Oct 28 - Nov 17: only the
    # Nov 16/17 targets (2 days x 8) were issued after the start.
    now=datetime(2026,11,20,16,tzinfo=UTC)
    family=_seed(learning_store,now,quote_count=168)
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5,
    )
    evidence=result["families"][family]
    # Paired/calibration evidence still covers the full lookback.
    assert evidence["targets"]==168
    assert evidence["days"]==21
    # Quote accounting sees only the 16 post-start targets, all covered.
    assert evidence["eligible_quotes"]==16
    assert evidence["closed_quotes"]==16
    assert evidence["quote_coverage"]==1.
    assert evidence["missing_quote_windows"]==0
    assert evidence["quote_window_start"]=="2026-11-16T03:35:22+00:00"
    # The after-cost proof's target set is the same aligned set: its
    # windows span only the 2 post-start days, so the leg stays unproven
    # on days -- the 21-quote-day floor itself does not move.
    assert evidence["cost_proof"]["severe"]["windows"]==16
    assert evidence["cost_proof"]["severe"]["days"]==2
    assert not evidence["cost_proof"]["severe"]["qualified"]
    assert not evidence["qualified"]


def test_unmapped_venue_keeps_the_full_lookback_denominator(learning_store):
    """A venue with no recorded recorder start gets no alignment: every
    eligible target stays in the coverage denominator."""
    now=datetime(2026,11,20,16,tzinfo=UTC)
    family=_seed(learning_store,now,quote_count=100,venue="dydx")
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="dydx",contract="BTC",
        quote="USDC",horizon=5,
    )
    evidence=result["families"][family]
    assert evidence["eligible_quotes"]==168
    assert evidence["closed_quotes"]==100
    assert evidence["quote_coverage"]==100/168
    assert evidence["quote_window_start"] is None


def test_quote_reconciliation_breaks_down_the_eligible_denominator(learning_store):
    """Tracking audit 2026-11-30 §3.1/§8.2: eligible_quotes counts
    distinct settled forecast targets streamed from the shadow table
    (left joined to the quote table), NOT quote-table rows -- on the
    audited slot the recorded 1,041 was 977 EXIT_QUOTED + 26
    MISSED_EXIT + 38 targets with no quote row at all, while the quote
    table alone held only 1,003 rows in the recorder window. The
    recorded evidence now carries the breakdown so the denominator
    reproduces from the record itself."""
    now=datetime(2026,12,20,16,tzinfo=UTC)
    family=_seed(learning_store,now,quote_count=110)
    # Ten of the quoted rows never got an exit observation.
    with learning_store.connect() as conn:
        conn.execute(
            """UPDATE rival_family_quote_shadow SET state='MISSED_EXIT'
               WHERE reference_opened_at IN (
                   SELECT reference_opened_at FROM rival_family_quote_shadow
                   ORDER BY reference_opened_at LIMIT 10)""",
        )
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5,
    )
    evidence=result["families"][family]
    assert evidence["eligible_quotes"]==168
    assert evidence["closed_quotes"]==100
    reconciliation=evidence["quote_reconciliation"]
    assert reconciliation["forecast_source_table"]==(
        "rival_model_shadow_forecasts")
    assert reconciliation["quote_source_table"]==(
        "rival_family_quote_shadow")
    assert reconciliation["streamed_rows"]==168
    assert reconciliation["eligible_by_quote_state"]=={
        "EXIT_QUOTED":100,"MISSED_EXIT":10,"NO_QUOTE_ROW":58}
    # The reconciliation identity: the breakdown IS the denominator.
    assert sum(
        reconciliation["eligible_by_quote_state"].values()
    )==evidence["eligible_quotes"]
    assert reconciliation["eligible_quotes"]==evidence["eligible_quotes"]
    assert reconciliation["closed_quotes"]==evidence["closed_quotes"]
    assert reconciliation["missing_quote_windows"]==68
    assert evidence["missing_quote_windows"]==68


def test_quote_reconciliation_full_coverage_has_no_missing_states(learning_store):
    """A fully quoted family reconciles to a single EXIT_QUOTED line
    and the gate's verdict is unchanged by the added evidence."""
    now=datetime(2026,12,20,16,tzinfo=UTC)
    family=_seed(learning_store,now)
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5,
    )
    evidence=result["families"][family]
    assert evidence["quote_reconciliation"]["eligible_by_quote_state"]=={
        "EXIT_QUOTED":168}
    assert evidence["quote_reconciliation"]["streamed_rows"]==168
    assert result["selected_family"]==family
    assert result["status"]=="promoted_paper"


def test_missing_quotes_or_partial_coverage_cannot_promote(learning_store):
    now=datetime(2026,12,20,16,tzinfo=UTC)
    _seed(learning_store,now,quote_count=110)
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5,
    )
    assert result["status"]=="held"
    evidence=result["families"][FAMILIES[0]]
    assert evidence["targets"]==168
    assert evidence["closed_quotes"]==110
    assert evidence["quote_coverage"]<.8
    assert not evidence["qualified"]
    assert not evidence["cost_proof"]["severe"]["qualified"]


def test_quote_observation_prices_incumbent_and_family_on_same_book(learning_store):
    now=datetime(2026,12,20,16,tzinfo=UTC)
    market=PerpetualMarketStore(learning_store)
    ForwardAccuracyMonitor(market).initialize()
    observer=FamilyQuoteShadow(learning_store)
    observer.initialize()
    family=FAMILIES[0]
    issued=now
    target=now+timedelta(minutes=5)
    reference=now
    with learning_store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts (
              venue,contract,quote,asset,horizon_minutes,family,
              reference_opened_at,issued_at,target_opened_at,
              probability_up,incumbent_up,baseline_up,
              training_count,training_sha256)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid","BTC","USDC","BTC",5,family,
             reference.isoformat(),issued.isoformat(),target.isoformat(),
             .85,.5,.5,300,"b"*64),
        )
    entry=now+timedelta(seconds=20)
    book=PerpReferenceBook(
        asset="BTC",venue="hyperliquid",bid=100,ask=100.1,
        bid_quantity=10,ask_quantity=10,
        exchange_at=entry,received_at=entry,
    )
    assert observer.observe(book,now=entry+timedelta(seconds=1))["opened"]==1
    assert observer.observe(book,now=entry+timedelta(seconds=1))["opened"]==0
    close=target+timedelta(minutes=5,seconds=20)
    ending=PerpReferenceBook(
        asset="BTC",venue="hyperliquid",bid=102,ask=102.1,
        bid_quantity=10,ask_quantity=10,
        exchange_at=close,received_at=close,
    )
    assert observer.observe(ending,now=close+timedelta(seconds=1))["closed"]==1
    with learning_store.connect() as conn:
        rows=conn.execute(
            """SELECT state,challenger_side,incumbent_side,
                      challenger_gross_bps,incumbent_gross_bps,
                      training_sha256 FROM rival_family_quote_shadow""",
        ).fetchall()
    assert len(rows)==1
    assert rows[0]["state"]=="EXIT_QUOTED"
    assert rows[0]["challenger_side"]=="LONG"
    assert rows[0]["incumbent_side"]=="CASH"
    assert rows[0]["challenger_gross_bps"]>0
    assert rows[0]["incumbent_gross_bps"]==0
    assert rows[0]["training_sha256"]=="b"*64

def test_overlapping_targets_cannot_manufacture_quote_coverage(learning_store):
    """Later forecasts of the same outcome are not 80 independent new fills."""
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    family = _seed(learning_store, now, quote_count=120, horizon=15)
    with learning_store.connect() as conn:
        for index in range(80):
            d, i = divmod(index, 8)
            target = now-timedelta(days=23-d)+timedelta(minutes=15*i)
            # A 15m forecast can issue from more than one 5m reference bar.
            # Later issuance has its own quote, but NOT its own outcome.
            reference = target-timedelta(minutes=10)
            issued = target-timedelta(seconds=20)
            settled = target+timedelta(minutes=6)
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (
                  venue,contract,quote,asset,horizon_minutes,family,
                  reference_opened_at,issued_at,target_opened_at,
                  probability_up,incumbent_up,baseline_up,
                  training_count,training_sha256,settled_at,outcome_up,
                  model_brier,incumbent_brier,baseline_brier)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("hyperliquid","BTC","USDC","BTC",15,family,
                 reference.isoformat(),issued.isoformat(),target.isoformat(),
                 .95,.5,.5,300,"a"*64,settled.isoformat(),1,
                 .0025,.25,.25),
            )
            entry = issued+timedelta(seconds=10)
            exit_at = target+timedelta(minutes=5,seconds=20)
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
                ("hyperliquid","BTC","USDC","BTC",15,family,
                 reference.isoformat(),issued.isoformat(),
                 (target+timedelta(minutes=5)).isoformat(),
                 "a"*64,.95,.5,"LONG","CASH",entry.isoformat(),
                 100.,100.1,.25,"EXIT_QUOTED",exit_at.isoformat(),
                 104.,104.1,350.,0.),
            )
    owner = FamilyPromotion(learning_store)
    proof = owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=15,
    )
    candidate = proof["families"][family]
    assert proof["status"] == "held"
    assert proof["selected_family"] is None
    assert candidate["targets"] == 168
    assert candidate["eligible_quotes"] == 168
    assert candidate["closed_quotes"] == 120
    assert candidate["missing_quote_windows"] == 48
    assert candidate["duplicate_target_rows"] == 80
    assert candidate["quote_coverage"] == 120/168
    assert not candidate["cost_proof"]["severe"]["qualified"]
    assert not candidate["qualified"]


def test_research_only_venue_can_never_promote_or_serve(learning_store):
    """Policy audit decision 2 (owner-approved 2026-11-29): dYdX is
    scoped research-only. Even a synthetic family that satisfies every
    measured leg there is recorded with promotion_scope research_only,
    is not qualified, is not selected, and selected() refuses to serve
    it even from a directly-written promoted row."""
    now = datetime(2026, 12, 20, 16, tzinfo=UTC)
    family = _seed(learning_store, now, venue="dydx")
    owner = FamilyPromotion(learning_store)
    result = owner.evaluate(
        now=now, asset="BTC", venue="dydx", contract="BTC",
        quote="USDC", horizon=5)
    assert result["status"] == "held"
    assert result["selected_family"] is None
    evidence = result["families"][family]
    assert evidence["promotion_scope"] == "research_only"
    assert evidence["qualified"] is False
    # The legs are still measured and recorded honestly.
    assert evidence["targets"] == 168
    assert evidence["quote_coverage"] == 1.0
    assert owner.selected(
        now=now, asset="BTC", venue="dydx", contract="BTC",
        quote="USDC", horizon=5) is None
    # Even a directly-written promoted row cannot serve there.
    with learning_store.connect() as conn:
        conn.execute(
            "UPDATE rival_family_promotion SET status='promoted_paper', "
            "selected_family=? WHERE venue='dydx'", (family,))
    assert owner.selected(
        now=now, asset="BTC", venue="dydx", contract="BTC",
        quote="USDC", horizon=5) is None



def test_valid_records_rate_boundaries():
    """Policy audit decision 3 (owner-approved 2026-11-29): the
    valid-records leg is a rate -- the invalid share of examined
    evidence (scored targets + invalid rows) must be at most 0.1%."""
    assert MAX_INVALID_RATE == pytest.approx(0.001)
    assert valid_records_ok(0, 0)
    assert valid_records_ok(0, 5280)
    # The audit's measured case: 1 invalid row among 5,280 targets.
    assert valid_records_ok(1, 5279)
    # Boundary: exactly 0.1% passes (the bar is <=).
    assert valid_records_ok(1, 999)
    # Just over the bar fails.
    assert not valid_records_ok(1, 998)
    # At small scale a single bad row still vetoes.
    assert not valid_records_ok(1, 167)
    # Nothing scored and rows invalid: the leg cannot pass.
    assert not valid_records_ok(5, 0)


def _corrupt_one_forecast(store):
    """Make exactly one seeded forecast invalid at the scoring stage:
    its recorded Brier no longer matches its forecast and outcome, so
    the evaluator counts it invalid and excludes it from scoring.
    Addressed by natural key so it runs on both test dialects."""
    with store.connect() as conn:
        row = conn.execute(
            """SELECT venue, family, reference_opened_at
               FROM rival_model_shadow_forecasts
               ORDER BY target_opened_at, reference_opened_at
               LIMIT 1""",
        ).fetchone()
        conn.execute(
            """UPDATE rival_model_shadow_forecasts SET model_brier=0.5
               WHERE venue=? AND family=? AND reference_opened_at=?""",
            (row["venue"], row["family"], row["reference_opened_at"]),
        )


def test_single_invalid_row_still_vetoes_at_small_scale(learning_store):
    """Decision 3 changes the calibration, not the protection: at 168
    examined targets one invalid row is ~0.6% of the evidence -- over
    the 0.1% bar -- so the leg still fails and nothing promotes."""
    now=datetime(2026,12,20,16,tzinfo=UTC)
    family=_seed(learning_store,now)
    _corrupt_one_forecast(learning_store)
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5)
    evidence=result["families"][family]
    assert evidence["invalid_rows"]==1
    # The corrupt row is excluded from scoring, exactly as before.
    assert evidence["targets"]==167
    assert evidence["invalid_rate"]==pytest.approx(1/168)
    assert evidence["gate_status"]["valid records"] is False
    assert evidence["qualified"] is False
    assert result["status"]=="held"
    assert owner.selected(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5) is None


def _seed_dense(store, now, *, per_day=50, horizon=5):
    """The _seed shape at promotion scale: 21 days x per_day
    fully-quoted targets for the first family (1,050 at per_day=50)."""
    market = PerpetualMarketStore(store)
    ForwardAccuracyMonitor(market).initialize()
    FamilyQuoteShadow(store).initialize()
    family = FAMILIES[0]
    with store.connect() as conn:
        for d in range(21):
            for i in range(per_day):
                target = now-timedelta(days=23-d)+timedelta(minutes=horizon*i)
                issued = target-timedelta(seconds=40)
                reference = target-timedelta(minutes=5)
                settled = target+timedelta(minutes=6)
                score = (.95-1.)**2
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (
                      venue,contract,quote,asset,horizon_minutes,family,
                      reference_opened_at,issued_at,target_opened_at,
                      probability_up,incumbent_up,baseline_up,
                      training_count,training_sha256,settled_at,outcome_up,
                      model_brier,incumbent_brier,baseline_brier)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("hyperliquid","BTC","USDC","BTC",horizon,family,
                     reference.isoformat(),issued.isoformat(),target.isoformat(),
                     .95,.5,.5,300,"a"*64,settled.isoformat(),1,
                     score,.25,.25),
                )
                entry=issued+timedelta(seconds=10)
                exit_at=target+timedelta(minutes=5,seconds=20)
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
                    ("hyperliquid","BTC","USDC","BTC",horizon,family,
                     reference.isoformat(),issued.isoformat(),
                     (target+timedelta(minutes=5)).isoformat(),
                     "a"*64,.95,.5,"LONG","CASH",entry.isoformat(),
                     100.,100.1,.25,"EXIT_QUOTED",
                     exit_at.isoformat(),104.,104.1,350.0,0.),
                )
    return family


def test_single_invalid_row_tolerated_at_promotion_scale(learning_store):
    """The audit's case at scale: 1 invalid row among 1,050 examined
    targets is ~0.095% -- under the 0.1% bar -- so the valid-records
    leg passes and the family still promotes on its other legs."""
    now=datetime(2026,12,20,16,tzinfo=UTC)
    family=_seed_dense(learning_store,now)
    _corrupt_one_forecast(learning_store)
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="hyperliquid",contract="BTC",
        quote="USDC",horizon=5)
    evidence=result["families"][family]
    assert evidence["invalid_rows"]==1
    assert evidence["targets"]==1049
    assert evidence["invalid_rate"]==pytest.approx(1/1050)
    assert evidence["gate_status"]["valid records"] is True
    assert evidence["qualified"] is True
    assert result["status"]=="promoted_paper"
    assert result["selected_family"]==family


def test_recorder_start_map_covers_every_quote_source_venue():
    """Correction 3 completeness (2026-12-09): every venue that can
    supply an executable quote has a recorded recorder start, so no
    quote-source venue silently keeps the full-lookback denominator.
    A future venue added to SOURCE_QUOTE_CURRENCIES fails this test
    until its measured start is recorded in the map."""
    assert set(QUOTE_RECORDER_START) == set(SOURCE_QUOTE_CURRENCIES)
    for venue, start in QUOTE_RECORDER_START.items():
        assert start.tzinfo is not None
        assert quote_recorder_start(venue) == start
        assert quote_recorder_start(venue.upper()) == start
    # Venues with no quote source have no start and get no alignment.
    assert quote_recorder_start("dydx") is None
    assert quote_recorder_start("bybit") is None


def test_binance_recorder_start_boundary(learning_store):
    """Binance's recorder start (2026-11-30T22:45:39Z, measured live
    2026-12-09: the first binance target ever issued is the first one
    the recorder demonstrably served). Targets issued before it leave
    the coverage denominator even when covered; a target issued
    exactly at it stays in."""
    # Seed days land Nov 10 - Dec 1: the Nov 30 seed day is issued
    # ~00:29-01:04Z (before the start) and the Dec 1 day after it.
    # quote_count=160 covers exactly the 160 pre-start targets.
    now=datetime(2026,12,4,0,30,tzinfo=UTC)
    family=_seed(learning_store,now,quote_count=160,venue="binance")
    start=datetime(2026,11,30,22,45,39,tzinfo=UTC)
    target=datetime(2026,11,30,22,50,tzinfo=UTC)
    reference=target-timedelta(minutes=5)
    score=(.95-1.)**2
    with learning_store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts (
              venue,contract,quote,asset,horizon_minutes,family,
              reference_opened_at,issued_at,target_opened_at,
              probability_up,incumbent_up,baseline_up,
              training_count,training_sha256,settled_at,outcome_up,
              model_brier,incumbent_brier,baseline_brier)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("binance","BTC","USDC","BTC",5,family,
             reference.isoformat(),start.isoformat(),target.isoformat(),
             .95,.5,.5,300,"a"*64,
             (target+timedelta(minutes=6)).isoformat(),1,
             score,.25,.25),
        )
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
            ("binance","BTC","USDC","BTC",5,family,
             reference.isoformat(),start.isoformat(),
             (target+timedelta(minutes=5)).isoformat(),
             "a"*64,.95,.5,"LONG","CASH",
             (start+timedelta(seconds=10)).isoformat(),
             100.,100.1,.25,"EXIT_QUOTED",
             (target+timedelta(minutes=5,seconds=20)).isoformat(),
             104.,104.1,350.0,0.),
        )
    owner=FamilyPromotion(learning_store)
    result=owner.evaluate(
        now=now,asset="BTC",venue="binance",contract="BTC",
        quote="USDC",horizon=5)
    evidence=result["families"][family]
    # Paired evidence still scores the full lookback (169 targets).
    assert evidence["targets"]==169
    # Quote accounting: the 8 post-start seed targets (uncovered) plus
    # the one target issued exactly at the start (covered). The 160
    # covered pre-start targets count in neither side.
    assert evidence["eligible_quotes"]==9
    assert evidence["closed_quotes"]==1
    assert evidence["quote_coverage"]==pytest.approx(1/9)
    assert evidence["quote_window_start"]=="2026-11-30T22:45:39+00:00"
    assert evidence["cost_proof"]["severe"]["windows"]==1
