"""Causal multi-model research, source matching and NO CALL guardrails."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import model_competition
from parlay_bot.perpetuals.features import LabeledExample
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import (
    FAMILIES,
    RETIRED_SHADOW_FAMILIES,
    ShadowModelCompetition,
    shadow_family_retired,
    shadow_predictions,
)


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the issuance/settlement machinery itself,
    through the families that machinery natively fits. The owner-ordered
    promotion-trial retirement (2026-12-12) is lifted here so the
    machinery is tested on its own terms; the retirement overlay has
    its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        model_competition, "promotion_family_retired", lambda family: False)
    monkeypatch.setattr(
        model_competition, "funnel_family_retired", lambda family: False)


def _samples(*, now, venue="hyperliquid"):
    examples = []
    for i in range(130):
        issued = now-timedelta(minutes=5*(140-i))
        outcome_known = issued+timedelta(minutes=5)
        features = tuple(float((i+j)%7-3)/3 for j in range(10))
        examples.append(LabeledExample(
            venue=venue, contract="BTC", quote="USDC", horizon_minutes=5,
            issued_at=issued, label_known_at=outcome_known,
            features=features, label_up=int(i % 3 == 0),
        ))
    return examples


def test_shadow_models_train_only_on_known_matching_source_and_are_deterministic():
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    samples = _samples(now=now)
    features = tuple(0.25 for _ in range(10))
    first = shadow_predictions(samples, features, as_of=now)
    assert set(first) == set(FAMILIES)
    assert all(0.02 <= p <= 0.98 for p in first.values())
    # Future labels cannot change predictions made at the original issuance.
    future = replace(samples[-1], issued_at=now+timedelta(minutes=5),
                     label_known_at=now+timedelta(minutes=10), label_up=1)
    assert shadow_predictions(samples+[future], features, as_of=now) == first
    with pytest.raises(ValueError, match="mix instruments"):
        shadow_predictions(samples+[replace(samples[0], venue="okx")],
                           features, as_of=now)
    assert shadow_predictions(samples[:20], features, as_of=now) == {}
    with pytest.raises(ValueError):
        shadow_predictions(samples, (float("nan"),)*10, as_of=now)


def test_model_competition_scores_only_verified_incumbent_future_outcomes(
    learning_store,
):
    # learning_store fixture itself exercises SQLite and isolated PostgreSQL.
    # Keep this test on both backends without creating production tables.
    hot = learning_store
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    opened = now-timedelta(minutes=5)
    target = now+timedelta(minutes=5)
    issued = now-timedelta(seconds=20)
    with hot.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,target_opened_at,
               probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid","BTC","USDC","BTC",5,MODEL,opened.isoformat(),
             100.,issued.isoformat(),target.isoformat(),.6,.45,100),
        )
        assert comp.issue(
            conn,samples=_samples(now=now),features=(.25,)*10,now=now,
            venue="hyperliquid",contract="BTC",quote="USDC",asset="BTC",
            horizon=5,reference_opened_at=opened,target_opened_at=target,
            issued_at=issued,incumbent_up=.6,baseline_up=.45,
        ) == 2
        # Reissued duplicate must never overwrite its prior probabilities.
        assert comp.issue(
            conn,samples=_samples(now=now),features=(-.25,)*10,now=now,
            venue="hyperliquid",contract="BTC",quote="USDC",asset="BTC",
            horizon=5,reference_opened_at=opened,target_opened_at=target,
            issued_at=issued,incumbent_up=.6,baseline_up=.45,
        ) == 0
    assert comp.settle(now=now+timedelta(minutes=8)) == 0
    with hot.connect() as conn:
        conn.execute(
            """UPDATE perp_forward_audit SET outcome_up=?, settled_at=?,
               model_brier=?,baseline_brier=? WHERE venue=?""",
            (1,(now+timedelta(minutes=6)).isoformat(),.16,.3025,"hyperliquid"),
        )
    # Even a broken legacy incumbent marked settled before the target
    # candle closes must never validate a challenger.
    assert comp.settle(now=now+timedelta(minutes=8)) == 0
    with hot.connect() as conn:
        conn.execute(
            "UPDATE perp_forward_audit SET settled_at=? WHERE venue=?",
            ((now+timedelta(minutes=11)).isoformat(), "hyperliquid"),
        )
    assert comp.settle(now=now+timedelta(minutes=12)) == 2
    assert comp.settle(now=now+timedelta(minutes=12)) == 0
    result = comp.report(asset="BTC",horizon=5,now=now+timedelta(minutes=13))
    assert all(x["targets"] == 1 and not x["qualified_research"]
               and not x["live_approved"] for x in result.values())
    with hot.connect() as conn:
        rows = conn.execute(
            "SELECT probability_up,model_brier,training_sha256,settled_at "
            "FROM rival_model_shadow_forecasts ORDER BY family"
        ).fetchall()
        assert len(rows) == 2
        assert all(x["settled_at"] and x["model_brier"] is not None
                   and len(x["training_sha256"]) == 64 for x in rows)


def test_opposite_exchange_outcomes_cannot_subsidize_bad_model(learning_store):
    """100+ targets on a good venue never prove skill on a bad one."""
    hot = learning_store
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 10, 30, 12, tzinfo=UTC)
    with hot.connect() as conn:
        for day in range(7):
            for index in range(16):
                target = now - timedelta(days=7-day) + timedelta(minutes=5*index)
                issued = target-timedelta(minutes=1)
                settled = target+timedelta(minutes=6)
                for venue,contract,quote,y in (
                    ("hyperliquid","BTC","USDC",1),
                    ("okx","BTC-USDT-SWAP","USDT",0),
                ):
                    p = 0.95
                    for family in FAMILIES:
                        conn.execute(
                            """INSERT INTO rival_model_shadow_forecasts (
                                venue,contract,quote,asset,horizon_minutes,family,
                                reference_opened_at,issued_at,target_opened_at,
                                probability_up,incumbent_up,baseline_up,
                                training_count,training_sha256,
                                settled_at,outcome_up,model_brier,
                                incumbent_brier,baseline_brier)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (venue,contract,quote,"BTC",5,family,
                             (issued-timedelta(minutes=4)).isoformat(),
                             issued.isoformat(),target.isoformat(),p,.5,.5,
                             250,"a"*64,settled.isoformat(),y,
                             (p-y)**2,.25,.25),
                        )
    report = comp.report(asset="BTC",horizon=5,now=now)
    for item in report.values():
        assert item["selected_source"] == "hyperliquid/BTC/USDC"
        assert item["targets"] == 112
        assert item["days"] == 7
        assert item["qualified_research"] is True
        assert item["live_approved"] is False
        assert item["qualified_sources"] == ["hyperliquid/BTC/USDC"]
        assert not item["by_venue"]["okx/BTC-USDT-SWAP/USDT"]["qualified_research"]
        assert item["by_regime"]["unknown"]["high_confidence_misses"] == 112


def test_shadow_batch_preserves_duplicates_and_sqlite_parameter_limit(learning_store):
    """Many candidate rows commit together on SQLite and PostgreSQL."""
    hot = learning_store
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    target = now + timedelta(minutes=5)
    issued = now - timedelta(seconds=20)
    pooled = [
        {"family": f"pooled_batch_{i}", "probability": 0.51,
         "training_rows": 100, "model_sha256": f"{i:064x}"}
        for i in range(52)
    ]
    writes = []

    class RecordingConnection:
        def __init__(self, underlying):
            self.underlying = underlying

        def execute(self, sql, params=()):
            if sql.startswith("INSERT INTO rival_model_shadow_forecasts"):
                writes.append(sql)
            return self.underlying.execute(sql, params)

    with hot.connect() as conn:
        recorded = RecordingConnection(conn)
        arguments = {
            "samples": _samples(now=now), "features": (0.25,) * 10, "now": now,
            "venue": "hyperliquid", "contract": "BTC", "quote": "USDC", "asset": "BTC",
            "horizon": 5, "reference_opened_at": opened, "target_opened_at": target,
            "issued_at": issued, "incumbent_up": 0.6, "baseline_up": 0.45,
            "pooled": pooled,
        }
        assert comp.issue(recorded, **arguments) == 54  # 52 pooled + 2 live
        assert len(writes) == 2  # 50 rows + 4, never 54 roundtrips
        assert comp.issue(recorded, **arguments) == 0
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts"
        ).fetchone()
        assert count["n"] == 54


def _seed_settled(hot, *, start, count, families, outcome=1):
    """Settled incumbent forecasts with unsettled shadow rows on the same target."""
    with hot.connect() as conn:
        for i in range(count):
            reference = start + timedelta(minutes=5 * i)
            target = reference + timedelta(minutes=5)
            issued = reference + timedelta(minutes=5, seconds=20)
            settled = target + timedelta(minutes=6)
            conn.execute(
                """INSERT INTO perp_forward_audit (venue,contract,quote,asset,horizon_minutes,
                     model_version,reference_opened_at,reference_close,issued_at,
                     target_opened_at,probability_up,baseline_up,training_evaluated,
                     settled_at,outcome_up,realized_close,model_brier,baseline_brier)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("hyperliquid", "BTC", "USDC", "BTC", 5, MODEL, reference.isoformat(),
                 100.0, issued.isoformat(), target.isoformat(), .6, .5, 50,
                 settled.isoformat(), outcome, 100.0 if outcome is None else 101.0,
                 None if outcome is None else (.6 - outcome) ** 2,
                 None if outcome is None else (.5 - outcome) ** 2))
            for family in families:
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                         horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                         probability_up,incumbent_up,baseline_up,training_count,training_sha256)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("hyperliquid", "BTC", "USDC", "BTC", 5, family, reference.isoformat(),
                     issued.isoformat(), target.isoformat(), .55, .6, .5, 100, "0" * 64))


def _unsettled(hot):
    with hot.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts WHERE settled_at IS NULL"
        ).fetchone()["n"]


def test_settle_grades_more_than_one_batch_per_cycle(learning_store):
    """Several shadow rows per forecast must not outgrow one 240-row batch."""
    from parlay_bot.perpetuals.model_competition import SETTLE_BATCH

    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 11, 4, 20, tzinfo=UTC)
    _seed_settled(hot, start=now - timedelta(hours=12), count=100,
                  families=("knn21_v1", "gaussian_nb_v1", "flow_v1"))
    assert 300 > SETTLE_BATCH
    assert comp.settle(now=now, since=now - timedelta(days=3)) == 300
    assert _unsettled(hot) == 0
    assert comp.settle(now=now) == 0


def test_withdrawn_old_targets_stay_unsettled_and_outside_the_fast_pass(learning_store):
    """No-trade incumbents never settle a shadow row; the fast pass skips them."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 11, 4, 20, tzinfo=UTC)
    _seed_settled(hot, start=now - timedelta(days=10), count=5,
                  families=("knn21_v1",), outcome=None)
    _seed_settled(hot, start=now - timedelta(hours=2), count=4, families=("knn21_v1",))
    assert comp.settle(now=now, since=now - timedelta(days=3)) == 4
    # The full pass still never grades a withdrawn result.
    assert comp.settle(now=now) == 0
    assert _unsettled(hot) == 5


def test_schema_setup_runs_once_per_store(learning_store):
    hot = learning_store
    ShadowModelCompetition(hot).initialize()
    calls = []
    real = hot.connect

    def counted():
        calls.append(1)
        return real()

    hot.connect = counted
    try:
        ShadowModelCompetition(hot).initialize()
        ShadowModelCompetition(hot).initialize()
    finally:
        hot.connect = real
    assert calls == []


def test_batched_settlement_writes_the_same_scores_as_per_row(learning_store):
    """Set-based updates: each row's Brier scores come from its own probabilities."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    now = datetime(2026, 11, 4, 20, tzinfo=UTC)
    _seed_settled(hot, start=now - timedelta(hours=3), count=3,
                  families=("knn21_v1", "flow_v1"), outcome=0)
    with hot.connect() as conn:  # give each shadow row its own probability
        conn.execute("UPDATE rival_model_shadow_forecasts SET probability_up=.31 "
                     "WHERE family='flow_v1'")
    assert ShadowModelCompetition(hot).settle(now=now) == 6
    with hot.connect() as conn:
        rows = conn.execute(
            "SELECT family,outcome_up,model_brier,incumbent_brier,baseline_brier,settled_at "
            "FROM rival_model_shadow_forecasts").fetchall()
    for row in rows:
        p = .31 if row["family"] == "flow_v1" else .55
        assert row["outcome_up"] == 0 and row["settled_at"] is not None
        assert row["model_brier"] == pytest.approx(p ** 2, abs=1e-12)
        assert row["incumbent_brier"] == pytest.approx(.36, abs=1e-12)
        assert row["baseline_brier"] == pytest.approx(.25, abs=1e-12)


def _issue_probe(comp, conn, *, venue, asset, horizon):
    """One pooled challenger call through the real issuance path."""
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    return comp.issue(
        conn, samples=[], features=(0.25,) * 10, now=now,
        venue=venue, contract=asset, quote="USDC", asset=asset,
        horizon=horizon, reference_opened_at=opened,
        target_opened_at=opened + timedelta(minutes=horizon),
        issued_at=now - timedelta(seconds=20),
        incumbent_up=0.6, baseline_up=0.45,
        challengers=({"family": "pooled_probe", "probability": 0.55,
                      "training_rows": 10, "model_sha256": "a" * 64},),
        prepared={"predictions": {}, "training_count": 0,
                  "fingerprint": "0" * 64},
    )


def _shadow_count(hot):
    with hot.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts"
        ).fetchone()["n"]


@pytest.mark.parametrize("asset,horizon", [
    ("XRP", 5), ("XRP", 15), ("XRP", 60), ("SOL", 60),
])
def test_pruned_dydx_cells_issue_no_shadow_forecasts(learning_store, asset, horizon):
    """Owner-approved prune (Bucket C audit P1/P2): dYdX XRP at every
    horizon and dYdX SOL 60m cannot produce verdict-grade evidence
    (void shares 80.4-91.2% and 51.6%), so challengers issue nothing."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    with hot.connect() as conn:
        assert _issue_probe(comp, conn, venue="dydx", asset=asset,
                            horizon=horizon) == 0
    assert _shadow_count(hot) == 0


@pytest.mark.parametrize("venue,asset,horizon", [
    ("hyperliquid", "XRP", 60), ("hyperliquid", "SOL", 60),
    ("hyperliquid", "SOL", 5), ("hyperliquid", "BTC", 60),
])
def test_unpruned_cells_still_issue_shadow_forecasts(
        learning_store, venue, asset, horizon):
    """The prune is cell-exact: the same assets on other venues keep
    issuing challenger rows. (The dYdX cells that used to ride this
    list left it with the venue's retirement on 2026-12-21 -- every
    dYdX cell now issues nothing, pinned in
    test_dydx_venue_retirement.py.)"""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    with hot.connect() as conn:
        assert _issue_probe(comp, conn, venue=venue, asset=asset,
                            horizon=horizon) == 1
    assert _shadow_count(hot) == 1


def test_pruned_cell_leaves_the_incumbent_row_untouched(learning_store):
    """Shadow issuance runs inside the incumbent's transaction; a pruned
    cell must skip only the shadow rows, never the incumbent's own row."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    target = opened + timedelta(minutes=60)
    issued = now - timedelta(seconds=20)
    with hot.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,target_opened_at,
               probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("dydx", "XRP", "USDC", "XRP", 60, MODEL, opened.isoformat(),
             100., issued.isoformat(), target.isoformat(), .6, .45, 100),
        )
        assert _issue_probe(comp, conn, venue="dydx", asset="XRP",
                            horizon=60) == 0
        incumbents = conn.execute(
            "SELECT COUNT(*) AS n FROM perp_forward_audit WHERE venue='dydx'"
        ).fetchone()["n"]
    assert incumbents == 1
    assert _shadow_count(hot) == 0


def _issue_design_probe(comp, conn, *, family, via, horizon=5):
    """One design call through the real issuance path, by family name."""
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    item = {"family": family, "probability": 0.55,
            "training_rows": 10, "model_sha256": "b" * 64}
    entry = {"pooled": (item,)} if via == "pooled" else {"challengers": (item,)}
    return comp.issue(
        conn, samples=[], features=(0.25,) * 10, now=now,
        venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
        horizon=horizon, reference_opened_at=opened,
        target_opened_at=opened + timedelta(minutes=horizon),
        issued_at=now - timedelta(seconds=20),
        incumbent_up=0.6, baseline_up=0.45,
        prepared={"predictions": {}, "training_count": 0,
                  "fingerprint": "0" * 64},
        **entry,
    )


def _shadow_families(hot):
    with hot.connect() as conn:
        return [row["family"] for row in conn.execute(
            "SELECT family FROM rival_model_shadow_forecasts ORDER BY family")]


@pytest.mark.parametrize("family", sorted(RETIRED_SHADOW_FAMILIES))
@pytest.mark.parametrize("via", ["pooled", "challengers"])
def test_retired_pooled_designs_issue_no_shadow_forecasts(
        learning_store, family, via):
    """Owner-ordered retirement (2026-11-29): the four pooled designs
    failed the promotion gate on merit with their floors met, so they
    issue nothing through either entry point of the issuance path."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    horizon = int(family.split("_")[1].rstrip("m"))
    with hot.connect() as conn:
        assert _issue_design_probe(comp, conn, family=family, via=via,
                                   horizon=horizon) == 0
    assert _shadow_count(hot) == 0


def test_retirement_is_design_exact(learning_store):
    """Only the four named designs stop: another pooled design and a
    lab design riding the same issuance call still issue their rows."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    items = (
        {"family": "pooled_5m_1273de73aa15", "probability": 0.55,
         "training_rows": 10, "model_sha256": "b" * 64},
        {"family": "pooled_5m_000000000000", "probability": 0.55,
         "training_rows": 10, "model_sha256": "c" * 64},
        {"family": "lab_design_probe", "probability": 0.55,
         "training_rows": 10, "model_sha256": "d" * 64},
    )
    with hot.connect() as conn:
        saved = comp.issue(
            conn, samples=[], features=(0.25,) * 10, now=now,
            venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
            horizon=5, reference_opened_at=opened,
            target_opened_at=opened + timedelta(minutes=5),
            issued_at=now - timedelta(seconds=20),
            incumbent_up=0.6, baseline_up=0.45, pooled=items,
            prepared={"predictions": {}, "training_count": 0,
                      "fingerprint": "0" * 64})
    assert saved == 2
    assert _shadow_families(hot) == [
        "lab_design_probe", "pooled_5m_000000000000"]


def test_retired_set_names_exactly_the_four_pooled_designs():
    assert RETIRED_SHADOW_FAMILIES == frozenset((
        "pooled_5m_1273de73aa15", "pooled_15m_1a10acfb6945",
        "pooled_15m_6adbebe5f234", "pooled_60m_af45f2997b70"))
    assert shadow_family_retired("pooled_5m_1273de73aa15")
    assert shadow_family_retired("pooled_60m_af45f2997b70")
    assert not shadow_family_retired("pooled_5m_000000000000")
    assert not shadow_family_retired("lab_design_probe")
    assert not shadow_family_retired("gaussian_nb_v1")


def test_rows_issued_before_retirement_still_settle(learning_store):
    """Retirement stops issuance only: rows a retired design already
    issued keep grading against their settled incumbent outcome."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    now = datetime(2026, 11, 29, 20, tzinfo=UTC)
    _seed_settled(hot, start=now - timedelta(hours=3), count=3,
                  families=("pooled_5m_1273de73aa15",), outcome=1)
    assert comp.settle(now=now) == 3
    assert _unsettled(hot) == 0


def test_a_row_issued_seconds_after_its_incumbent_is_still_graded(learning_store):
    """Nov 11: cross-exchange rows are issued after the per-stream loop, so
    their issued_at is a few seconds after the incumbent's. They must grade
    (they never did: every cross row stayed unsettled)."""
    hot = learning_store
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    now = datetime(2026, 11, 4, 20, tzinfo=UTC)
    _seed_settled(hot, start=now - timedelta(hours=2), count=3, families=("cross_all_v1",))
    with hot.connect() as conn:
        conn.execute("""UPDATE rival_model_shadow_forecasts SET issued_at=
                          REPLACE(issued_at, ':20+00:00', ':27+00:00')""")
    assert comp.settle(now=now, since=now - timedelta(hours=6)) == 3
    assert _unsettled(hot) == 0
