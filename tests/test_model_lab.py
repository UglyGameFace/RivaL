"""The Model Lab: designs, live learning without look-ahead, review and refill."""
from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from parlay_bot.perpetuals import model_lab
from parlay_bot.perpetuals.features import LabeledExample
from parlay_bot.perpetuals.model_lab import (
    SEEDS,
    SLOTS_PER_HORIZON,
    SPACE,
    LabLearners,
    ModelLab,
    canonical,
    describe,
    family_of,
    propose,
    search_bar,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 11, 11, 12, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    s = SQLiteHotStore(tmp_path / "lab.sqlite")
    yield s
    s.close()


def _candles(n=60, trend=True):
    start = NOW - timedelta(minutes=5 * n)
    price, out = 100.0, []
    for i in range(n):
        price += 0.5 if trend else (0.5 if i % 2 else -0.5)
        opened = start + timedelta(minutes=5 * i)
        out.append(SimpleNamespace(opened_at=opened, observed_at=opened + timedelta(minutes=5),
                                   close_price=price))
    return out


def _samples(n=200, *, horizon=5, end=NOW):
    rng = random.Random(7)
    out = []
    for i in range(n):
        issued = end - timedelta(minutes=5 * (n - i) + horizon)
        f0 = rng.uniform(-2, 2)
        features = (f0, *[rng.uniform(-1, 1) for _ in range(9)])
        out.append(LabeledExample("okx", "BTC-USDT-SWAP", "USDT", horizon, issued,
                                  issued + timedelta(minutes=horizon), features,
                                  int(f0 > 0)))
    return out


def test_a_design_has_one_stable_name_and_a_plain_description():
    genome = dict(SEEDS[0])
    assert family_of(genome, 5) == family_of(dict(genome), 5)
    assert family_of(genome, 5) != family_of(genome, 15)
    assert family_of(genome, 5).startswith("lab_5m_") and len(family_of(genome, 60)) <= 64
    assert "every market" in describe(genome)
    with pytest.raises(ValueError):
        canonical({**genome, "lr": 0.3}, 5)          # outside the search space


def test_the_search_starts_with_seeds_then_never_repeats_a_design():
    tried, rng = [], random.Random(1)
    for _ in range(40):
        genome, _parent = propose(15, tried, rng)
        family = family_of(genome, 15)
        assert family not in {t["family"] for t in tried}
        assert all(genome[d] in SPACE[d] or tuple(genome[d]) in SPACE[d] for d in SPACE)
        tried.append({"family": family, "genome": canonical(genome, 15),
                      "fitness": rng.uniform(-0.01, 0.01)})
    assert [t["family"] for t in tried[:3]] == [family_of(s, 15) for s in SEEDS]


def test_the_search_mostly_builds_on_the_best_design():
    best = canonical(dict(SEEDS[2]), 5)
    tried = [{"family": family_of(s, 5), "genome": canonical(s, 5), "fitness": -0.01}
             for s in SEEDS[:2]]
    tried.append({"family": family_of(SEEDS[2], 5), "genome": best, "fitness": 0.02})
    parents = [propose(5, tried, random.Random(seed))[1] for seed in range(60)]
    from_best = sum(p == family_of(SEEDS[2], 5) for p in parents)
    assert from_best > 30                    # mostly small changes to the winner
    assert any(p is None for p in parents)   # and some fresh ideas


def test_trying_more_designs_needs_stronger_evidence():
    pairs = []
    for day in range(21):
        for k in range(10):
            stamp = (NOW - timedelta(days=day, minutes=5 * k)).isoformat()
            gain = 0.009 if day % 3 else -0.003
            pairs.append((stamp, 0.25 - gain, 0.25))
    one = search_bar(pairs, tried=1)
    many = search_bar(pairs, tried=500)
    assert one["z"] == pytest.approx(2.576, abs=0.01)
    assert many["z"] > one["z"] + 1
    assert one["passed"] and not many["passed"]


def test_a_learner_learns_only_from_graded_labels_and_abstains_off_regime(store):
    learners = LabLearners(store)
    genome = {"inputs": ("momentum",), "shape": "linear", "lr": 0.1, "l2": 0.0001,
              "regime": "any", "shrink": 1.0, "warm": "zero"}
    family = family_of(genome, 5)
    future = LabeledExample("okx", "BTC-USDT-SWAP", "USDT", 5, NOW - timedelta(minutes=1),
                            NOW + timedelta(minutes=4), (-5.0,) + (0.0,) * 9, 1)
    calls = learners.calls(genomes={family: genome}, candles=_candles(),
                           samples=[*_samples(), future], features=(2.0,) + (0.0,) * 9,
                           incumbent_weights=None, venue="okx", contract="BTC-USDT-SWAP",
                           quote="USDT", horizon=5, now=NOW)
    assert len(calls) == 1 and calls[0]["family"] == family
    assert calls[0]["probability"] > 0.8                # learned "momentum up = up"
    state = learners._states[("okx", "BTC-USDT-SWAP", "USDT", 5, family)]
    assert state["updates"] == 200                      # the ungraded label was skipped
    assert learners.flush() == 1 and learners.flush() == 0   # one save, then nothing new
    # Saved and restored after a restart: same weights.
    again = LabLearners(store)
    again._load(("okx", "BTC-USDT-SWAP", "USDT", 5), [family])
    restored = again._states[("okx", "BTC-USDT-SWAP", "USDT", 5, family)]
    assert restored["weights"] == pytest.approx(state["weights"])
    # A trend-only design stays quiet in a choppy market.
    quiet = {**genome, "regime": "trend"}
    assert learners.calls(genomes={family_of(quiet, 5): quiet}, candles=_candles(trend=False),
                          samples=_samples(), features=(2.0,) + (0.0,) * 9,
                          incumbent_weights=None, venue="okx", contract="BTC-USDT-SWAP",
                          quote="USDT", horizon=5, now=NOW) == []


def test_a_warm_start_copies_only_the_inputs_it_reads(store):
    learners = LabLearners(store)
    genome = {"inputs": ("volume",), "shape": "linear", "lr": 0.01, "l2": 0.0001,
              "regime": "any", "shrink": 1.0, "warm": "main"}
    family = family_of(genome, 5)
    learners.calls(genomes={family: genome}, candles=_candles(), samples=[],
                   features=(0.0,) * 10, incumbent_weights=tuple(range(11)),
                   venue="okx", contract="BTC-USDT-SWAP", quote="USDT", horizon=5, now=NOW)
    weights = learners._states[("okx", "BTC-USDT-SWAP", "USDT", 5, family)]["weights"]
    assert weights[0] == 0 and weights[5] == 5 and weights[10] == 10  # bias + volume inputs
    assert weights[1] == 0 and weights[6] == 0                          # others start at 0


def _shadow_rows(store, family, *, gain, days=3, per_day=150, venue="okx"):
    from parlay_bot.perpetuals.model_competition import ShadowModelCompetition

    ShadowModelCompetition(store).initialize()
    with store.connect() as conn:
        for day in range(days):
            for k in range(per_day):
                target = NOW - timedelta(days=day, minutes=5 * k + 10)
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                         horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                         probability_up,incumbent_up,baseline_up,training_count,
                         training_sha256,settled_at,outcome_up,model_brier,incumbent_brier)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (venue, "BTC-USDT-SWAP", "USDT", "BTC", 5, family,
                     (target - timedelta(minutes=5)).isoformat(),
                     (target - timedelta(minutes=1)).isoformat(), target.isoformat(),
                     .6, .5, .5, 100, "a" * 64, (target + timedelta(minutes=5)).isoformat(),
                     1, 0.25 - gain + (0.002 if k % 2 else -0.002), 0.25))




def test_lab_scoring_gives_correlated_venue_forecasts_one_target_vote(store):
    """Popular streams cannot dominate fitness by issuing duplicate forecasts."""
    from parlay_bot.perpetuals.model_competition import ShadowModelCompetition

    ShadowModelCompetition(store).initialize()
    family = family_of(SEEDS[0], 5)
    with store.connect() as conn:
        for day in (1, 2):
            first = NOW - timedelta(days=day, hours=1)
            # One genuine target is favorable; the other is copied across
            # ten venues/assets. A row-weighted average would be negative,
            # but there are only two distinct target clocks on each day.
            for target, gain, copies in (
                (first, 0.02, 1),
                (first + timedelta(minutes=5), -0.01, 10),
            ):
                for n in range(copies):
                    asset = "ETH" if n == 9 else "BTC"
                    venue = f"test_venue_{n}"
                    contract = f"{asset}-PERP-{n}"
                    conn.execute(
                        """INSERT INTO rival_model_shadow_forecasts
                           (venue,contract,quote,asset,horizon_minutes,family,
                            reference_opened_at,issued_at,target_opened_at,
                            probability_up,incumbent_up,baseline_up,
                            training_count,training_sha256,settled_at,outcome_up,
                            model_brier,incumbent_brier)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (venue, contract, "USDT", asset, 5, family,
                         (target - timedelta(minutes=5)).isoformat(),
                         (target - timedelta(minutes=1)).isoformat(),
                         target.isoformat(), .5, .5, .5,
                         100, "b" * 64,
                         (target + timedelta(minutes=5)).isoformat(), 1,
                         .25 - gain, .25),
                    )
        # This future settlement must never alter an earlier review.
        future = NOW + timedelta(days=1)
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts
               (venue,contract,quote,asset,horizon_minutes,family,
                reference_opened_at,issued_at,target_opened_at,
                probability_up,incumbent_up,baseline_up,training_count,
                training_sha256,settled_at,outcome_up,model_brier,incumbent_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("test_future", "BTC-FUTURE", "USDT", "BTC", 5, family,
             (NOW - timedelta(minutes=5)).isoformat(), NOW.isoformat(),
             future.isoformat(), .5, .5, .5, 100, "b" * 64,
             future.isoformat(), 1, 1.0, .0),
        )
    lab = ModelLab(store)
    score = lab._scores([family], 5, (NOW - timedelta(days=3)).isoformat(),
                        through=NOW)[family]
    assert score["results"] == 22           # original raw rows are reported
    assert score["targets"] == 4            # only 2 independent targets per day
    assert score["days"] == 2
    assert score["gain"] == pytest.approx(.005)
    assert score["fitness"] is None         # no confident winner from 4 targets
    assert len(score["streams"]) == 10


def test_model_lab_keeps_inconclusive_designs_through_full_forward_window():
    record = {"opened_at": (NOW - timedelta(days=6)).isoformat()}
    uncertain = {"targets": 400, "results": 4000, "days": 6,
                 "gain": 0.001, "se": .01, "streams": {("okx", "BTC")}}
    assert ModelLab.verdict(record, uncertain, set(), now=NOW) is None
    # Even after 21 calendar days, a six-day source outage is not proof
    # that a full 21 days of prospective evaluation have occurred.
    record["opened_at"] = (NOW - timedelta(days=22)).isoformat()
    assert ModelLab.verdict(record, uncertain, set(), now=NOW) is None
    eligible = {**uncertain, "days": 21}
    assert ModelLab.verdict(record, eligible, set(), now=NOW) == (
        "no verified edge after 21 evaluated days"
    )
    losing = {**uncertain, "days": 2, "gain": -.025, "se": .001}
    assert ModelLab.verdict(record, losing, set(), now=NOW) == (
        "clearly losing to the main model"
    )


def test_model_lab_ignores_early_stop_on_unrelated_exchange():
    record = {"opened_at": (NOW - timedelta(days=1)).isoformat()}
    score = {"targets": 3, "results": 300, "days": 1,
             "gain": 0., "se": None, "streams": {("okx", "BTC")}}
    assert ModelLab.verdict(record, score, {("gate", "ETH")}, now=NOW) is None
    assert ModelLab.verdict(record, score, {("okx", "BTC")}, now=NOW) == (
        "cut by early stop on most exchanges"
    )



def test_review_fills_slots_closes_a_loser_and_replaces_it(store):
    lab = ModelLab(store, refill_enabled=True)
    opened = lab.review(NOW - timedelta(days=4))["opened"]
    assert len(opened) == SLOTS_PER_HORIZON * 3            # 3 timeframes
    five = sorted(lab.active(5))
    loser = five[0]
    _shadow_rows(store, loser, gain=-0.02)
    changed = lab.review(NOW)
    assert (loser, "clearly losing to the main model") in changed["closed"]
    assert loser not in lab.active(5) and len(lab.active(5)) == SLOTS_PER_HORIZON
    replacement = [f for f in changed["opened"] if f.startswith("lab_5m_")]
    assert len(replacement) == 1 and replacement[0] != loser
    assert loser in model_lab.closed_families()
    from parlay_bot.discord_app.trial_board import is_retired, short_name

    assert is_retired(loser) and not is_retired(replacement[0])
    assert short_name(loser) == "Choppy volume+RSI/MACD · fast"
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM rival_lab_genomes WHERE family=?", (loser,)).fetchone()
    assert row["status"] == "closed" and row["results"] == 450 and row["fitness"] < 0
    # The lab learned something about 5-minute designs.
    summary = lab.summary()[5]
    assert summary["tried"] == SLOTS_PER_HORIZON + 1 and summary["closed"] == 1
    assert summary["best"] is None        # a closed design is never named "best"


def test_review_closes_without_refill_at_the_default(store):
    """Price-first pivot invariant: with refill off (the shipped default),
    review() opens nothing — not even into a completely empty lab — while
    scoring and closing keep working exactly as before."""
    lab = ModelLab(store)  # refill_enabled defaults to False
    assert lab.review(NOW - timedelta(days=4))["opened"] == []
    assert lab.active(5) == {}

    lab_on = ModelLab(store, refill_enabled=True)
    opened = lab_on.review(NOW - timedelta(days=4))["opened"]
    assert len(opened) == SLOTS_PER_HORIZON * 3  # 3 timeframes
    five = sorted(lab_on.active(5))
    loser = five[0]
    _shadow_rows(store, loser, gain=-0.02)
    changed = lab.review(NOW)
    assert (loser, "clearly losing to the main model") in changed["closed"]
    assert changed["opened"] == []
    assert loser not in lab.active(5)
    assert len(lab.active(5)) == SLOTS_PER_HORIZON - 1


def test_a_design_that_passes_route_b_keeps_running_without_a_slot(store):
    lab = ModelLab(store, refill_enabled=True)
    lab.review(NOW - timedelta(days=1))
    winner = min(lab.active(15))
    from parlay_bot.perpetuals.family_governance import FAMILY_PROMOTION_SCHEMA

    with store.connect() as conn:
        conn.execute(FAMILY_PROMOTION_SCHEMA)
        conn.execute(
            """INSERT INTO rival_family_promotion (asset,venue,contract,quote,horizon_minutes,
                 selected_family,status,reason,evaluated_at,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("BTC", "okx", "BTC-USDT-SWAP", "USDT", 15, winner, "promoted_paper", "test",
             NOW.isoformat(), json.dumps({winner: {"qualified": True}})))
    changed = lab.review(NOW)
    assert changed["passed"] == [winner]
    assert winner in lab.active(15)                        # still issuing
    assert len(lab.active(15)) == SLOTS_PER_HORIZON + 1    # and its slot was refilled


def test_lab_designs_never_raise_regression_incidents():
    from parlay_bot.perpetuals.runtime_health import RuntimeHealthMonitor

    monitor = RuntimeHealthMonitor.__new__(RuntimeHealthMonitor)
    scores = [{"venue": "okx", "contract": "BTC", "quote": "USDT", "family": fam, "n": 500,
               "model_score": .30, "incumbent_score": .25,
               "last_issued": NOW.isoformat()} for fam in ("lab_5m_abcdef0123", "flow_v3")]
    faults = monitor._verdict(scores, NOW)
    assert list(faults) == ["regression:okx:BTC:flow_v3"]


def test_the_forecast_cycle_issues_lab_calls_beside_the_incumbent(tmp_path, monkeypatch):
    """End to end: the lab opens designs, the real cycle trains them on the
    stream's graded labels and stores their calls in the shared ledger."""
    from parlay_bot.perpetuals import forward_audit
    from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
    from parlay_bot.perpetuals.market_store import PerpetualMarketStore
    from tests.test_regime_live import _cycle_counts, _seed_shape_candles

    # Lab issuance is off by default since the price-first pivot; this test
    # exercises the on-path, so it opts in explicitly (house pattern).
    monkeypatch.setattr(forward_audit, "ISSUE_LAB_CHALLENGERS", True)
    monkeypatch.setattr(forward_audit, "ISSUE_COMPETITION_CHALLENGERS", True)
    # The lab classes are also funnel-retired (2026-12-12); lift that
    # overlay too -- the retirement has its own tests
    # (tests/test_dead_family_retirement.py).
    from parlay_bot.perpetuals import model_competition

    monkeypatch.setattr(
        model_competition, "funnel_family_retired", lambda family: False)
    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / "lab-cycle.sqlite")
    market = PerpetualMarketStore(store)
    market.model_lab = ModelLab(store, refill_enabled=True)
    try:
        _seed_shape_candles(market, now=now, shape="trend")
        monitor = ForwardAccuracyMonitor(market)
        monitor._model_lab().review(now)
        monitor.run_once(now=now)
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT family, horizon_minutes FROM rival_model_shadow_forecasts "
                "WHERE family LIKE 'lab_%'").fetchall()
            learners = conn.execute("SELECT COUNT(*) AS n FROM rival_lab_learners").fetchone()
        assert rows, "the lab issued no calls"
        assert all(r["family"].startswith(f"lab_{r['horizon_minutes']}m_") for r in rows)
        assert learners["n"] >= 1
        assert _cycle_counts(store, "regime_live_v1")[1] >= 1    # incumbent still ran
    finally:
        store.close()


def test_bot_performance_names_the_best_model_per_timeframe_and_the_lab(monkeypatch):
    from parlay_bot.discord_app.home import _best_text
    from parlay_bot.discord_app.trial_board import TrialRow, best
    from parlay_bot.perpetuals import forward_audit

    ahead = TrialRow(name="Trend learn", days=3, results=140, gain=.0071, ahead=1,
                     exchanges=1, stopped=0, passed=False, after_fees_bps=None)
    small = TrialRow(name="Calibrated", days=8, results=1855, gain=.0019, ahead=1,
                     exchanges=1, stopped=0, passed=False, after_fees_bps=None)
    behind = TrialRow(name="Naive Bayes", days=12, results=2873, gain=-.0053, ahead=0,
                      exchanges=1, stopped=0, passed=False, after_fees_bps=None)
    assert best([small, ahead, behind]) is ahead
    assert best([behind]) is None
    lab = {h: {"tried": 4, "active": [{}, {}, {}], "closed": 1, "passed": [],
               "best": ({"family": "lab_5m_3f9a2c11aa", "fitness": .002} if h == 5 else None),
               "learned": {}} for h in (5, 15, 60)}
    # Lab issuance on: the live-testing copy renders as before.
    monkeypatch.setattr(forward_audit, "ISSUE_LAB_CHALLENGERS", True)
    text = _best_text({"best": {"best": {5: ahead, 15: None, 60: "error"}, "lab": lab}})
    lines = text.splitlines()
    assert lines[0] == "**5m** · **Trend learn** +7.1 edge · 140 results over 3 days, not proven yet"
    # Step 4.5: the comparison headline is the market, not the main model.
    assert lines[1] == "**15m** · no test model is ahead yet"
    assert lines[2] == "**60m** · couldn't load right now"
    assert lines[3].startswith("🧬 Model Lab: 9 designs testing, 3 closed so far")
    assert "Leading so far (all coins): **Design unavailable** on 5-min (early" in lines[3]
    assert _best_text({"best": RuntimeError("slow")}) is None
    assert _best_text({"best": {"best": {5: None, 15: None, 60: None}}}) is None

    # Lab issuance off (the production state since the price-first stop,
    # PR #704): the field states the freeze and never implies the designs
    # are testing or can finish and close on new evidence.
    monkeypatch.setattr(forward_audit, "ISSUE_LAB_CHALLENGERS", False)
    frozen = _best_text({"best": {"best": {5: ahead, 15: None, 60: "error"}, "lab": lab}})
    lab_line = frozen.splitlines()[3]
    assert lab_line.startswith("🧬 Model Lab: paused — issuance is off")
    assert "its 9 open designs are frozen" in lab_line
    assert "no new evidence is accruing" in lab_line
    assert "3 closed so far" in lab_line
    assert "designs testing" not in lab_line and "finish and close" not in lab_line
    assert ("Frozen record — leading so far (all coins): "
            "**Design unavailable** on 5-min (early") in lab_line
    assert "Full evidence" not in lab_line


def _insert_scored(store, family, target, gain=0.01):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts
               (venue,contract,quote,asset,horizon_minutes,family,
                reference_opened_at,issued_at,target_opened_at,
                probability_up,incumbent_up,baseline_up,training_count,
                training_sha256,settled_at,outcome_up,model_brier,incumbent_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, family,
             (target - timedelta(minutes=5)).isoformat(),
             (target - timedelta(minutes=1)).isoformat(), target.isoformat(),
             .6, .5, .5, 100, "a" * 64,
             (target + timedelta(minutes=5)).isoformat(), 1,
             0.25 - gain, 0.25))


def test_scores_cache_reuses_only_while_watermark_is_unchanged(store):
    """Workstream E: the frozen-ledger score read runs once per watermark.

    SQLite has no pg_stat, so the watermark is stubbed: a stable stub
    must serve the second call from cache even after a new scored row
    lands (the cache, not the table, answered), and a changed stub
    must force a recompute that sees the new row.
    """
    from parlay_bot.perpetuals.model_competition import ShadowModelCompetition

    ShadowModelCompetition(store).initialize()
    family = family_of(SEEDS[0], 5)
    _insert_scored(store, family, NOW - timedelta(days=1))
    lab = ModelLab(store)
    since = (NOW - timedelta(days=3)).isoformat()
    lab._scores_watermark = lambda f, h, s: (1, "2026-11-10T00:00:00+00:00",
                                             "2026-11-10T00:00:00+00:00", 0, 0, 0)
    first = lab._scores([family], 5, since, through=NOW)
    assert first[family]["results"] == 1
    _insert_scored(store, family, NOW - timedelta(days=1, minutes=5))
    cached = lab._scores([family], 5, since, through=NOW)
    assert cached[family]["results"] == 1          # watermark unchanged: cache hit
    lab._scores_watermark = lambda f, h, s: (2, "2026-11-10T01:00:00+00:00",
                                             "2026-11-10T01:00:00+00:00", 1, 0, 0)
    fresh = lab._scores([family], 5, since, through=NOW)
    assert fresh[family]["results"] == 2           # watermark changed: recomputed


def test_scores_without_watermark_never_cache(store):
    """No proof (SQLite/pg_stat unavailable) means compute every call."""
    from parlay_bot.perpetuals.model_competition import ShadowModelCompetition

    ShadowModelCompetition(store).initialize()
    family = family_of(SEEDS[0], 5)
    _insert_scored(store, family, NOW - timedelta(days=1))
    lab = ModelLab(store)
    since = (NOW - timedelta(days=3)).isoformat()
    assert lab._scores_watermark([family], 5, since) is None
    assert lab._scores([family], 5, since, through=NOW)[family]["results"] == 1
    _insert_scored(store, family, NOW - timedelta(days=1, minutes=5))
    assert lab._scores([family], 5, since, through=NOW)[family]["results"] == 2
