"""Slice S5 — the composed engine in shadow: the Desk trigger (base
variant) proposes, the full-context learner decides from its S2 read,
disagreements are recorded as vetoes (never flips), cold reads are
recorded as cold (never as agreement, never as vetoes), and every
decision is keyed to the S2 read behind it — no read, no row."""
import hashlib
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    MODEL,
    PolymarketComposedEngine,
    decide,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000
ISSUED = datetime.fromtimestamp(WS + 181, UTC)


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "s5.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger, engine


def _slug(asset="BTC", window=900):
    unit = {300: "5m", 900: "15m", 3600: "1h"}[window]
    return f"{asset.lower()}-updown-{unit}-{WS}"


def _call(challenger, *, slug=None, direction="Up", entry=0.77,
          model=BASE_MODEL, asset="BTC", window=900):
    slug = slug or _slug(asset, window)
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction=direction, entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=0.24,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=model, asset=asset, window_seconds=window)
    assert inserted
    return slug


def _read(store, *, slug, state="ok", learner_direction="UP",
          probability=0.62, trigger_model=BASE_MODEL,
          trigger_direction="UP", entry=0.77, asset="BTC", horizon=15):
    evidence = canonical({"slug": slug, "state": state})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,evidence_sha256,
                evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trigger_model, slug, f"cond-{slug}", asset, horizon,
             "polymarket", ISSUED.isoformat(), trigger_direction, entry,
             "polymarket-fullcontext-logistic-v1", state,
             None if state == "ok" else "seeded", probability,
             learner_direction, "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _outcome(store, *, slug, direction):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", direction, ISSUED.isoformat(),
             ISSUED.isoformat(), "cd" * 32, "{}"),
        )


def _decisions(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_composed_decisions").fetchall()


def test_decide_semantics():
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP") == "agree"
    assert decide(learner_state="ok", learner_direction="DOWN",
                  trigger_direction="UP") == "veto"
    # A cold read never vetoes and never agrees — even when its
    # would-be direction opposes the proposal.
    assert decide(learner_state="cold", learner_direction="DOWN",
                  trigger_direction="UP") == "cold"
    assert decide(learner_state="cold", learner_direction="UP",
                  trigger_direction="UP") == "cold"
    for state in ("no_weights", "missing_features", "error"):
        assert decide(learner_state=state, learner_direction=None,
                      trigger_direction="UP") == "unavailable"


def test_compose_writes_exactly_one_row_chained_to_the_read(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    # Probability 0.90 against the 0.77 entry clears the zero-edge
    # skip bar, so this agreement stands as an agree.
    _read(store, slug=slug, probability=0.90)
    assert engine.compose_for_slug(slug) == "agree"
    rows = _decisions(store)
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL
    assert row["trigger_model"] == BASE_MODEL
    assert row["decision"] == "agree"
    assert row["entry_price"] == pytest.approx(0.77)
    assert row["probability_up"] == pytest.approx(0.90)
    assert row["learner_state"] == "ok"
    # Exactly-once: composing again is a no-op.
    assert engine.compose_for_slug(slug) is None
    assert len(_decisions(store)) == 1


def test_compose_copies_strike_source_from_the_read(tmp_path):
    # The 2026-12-16 records fix: the decision row carries the
    # strike source its read validated against, in its own column
    # and in its evidence, so settled agrees group by source with
    # one query. The decision itself is unchanged.
    import json as _json

    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.90)
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_poly_trigger_learner_reads "
            "SET strike_source='boundary_tick' WHERE slug=?", (slug,))
    assert engine.compose_for_slug(slug) == "agree"
    row = _decisions(store)[0]
    assert row["strike_source"] == "boundary_tick"
    assert _json.loads(row["evidence_json"])["strike_source"] == \
        "boundary_tick"
    # A read that never named a source composes a NULL, not a guess.
    slug_b = _call(challenger, slug=_slug(window=300), window=300)
    _read(store, slug=slug_b, probability=0.90, horizon=5)
    assert engine.compose_for_slug(slug_b) == "agree"
    rows = {r["slug"]: r for r in _decisions(store)}
    assert rows[slug_b]["strike_source"] is None


def test_strike_source_migration_backfills_from_the_read(tmp_path):
    # A decisions table created before the column existed:
    # initialize() adds it and backfills from the joined read's own
    # strike_source column.
    store = SQLiteHotStore(tmp_path / "legacy.sqlite")
    TriggerLearnerMeasurement(store).initialize()
    slug = _slug()
    evidence = canonical({"slug": slug, "state": "ok"})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,provenance,strike_source,
                evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, f"cond-{slug}", "BTC", 15,
             "polymarket", ISSUED.isoformat(), "UP", 0.77,
             "polymarket-fullcontext-logistic-v1", "ok", None, 0.90,
             "UP", "ab" * 32, 137, None, "fire_moment", "gamma",
             hashlib.sha256(evidence.encode()).hexdigest(), evidence))
        conn.executescript("""
            CREATE TABLE rival_poly_composed_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL,
                trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                read_recorded_at TEXT NOT NULL,
                trigger_direction TEXT NOT NULL,
                entry_price DOUBLE PRECISION,
                learner_model TEXT NOT NULL,
                learner_state TEXT NOT NULL,
                state_detail TEXT,
                probability_up DOUBLE PRECISION,
                learner_direction TEXT,
                weights_sha256 TEXT, weights_updates INTEGER,
                decision TEXT NOT NULL,
                read_provenance TEXT,
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                UNIQUE(trigger_model, slug)
            );
        """)
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (model,trigger_model,slug,condition_id,asset,horizon,
                resolution_source,decided_at,read_recorded_at,
                trigger_direction,entry_price,learner_model,
                learner_state,state_detail,probability_up,
                learner_direction,weights_sha256,weights_updates,
                decision,read_provenance,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (MODEL, BASE_MODEL, slug, f"cond-{slug}", "BTC", 15,
             "polymarket", ISSUED.isoformat(), ISSUED.isoformat(),
             "UP", 0.77, "polymarket-fullcontext-logistic-v1", "ok",
             None, 0.90, "UP", "ab" * 32, 137, "agree", "fire_moment",
             "cd" * 32, "{}"))
    PolymarketComposedEngine(store).initialize()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT strike_source FROM rival_poly_composed_decisions "
            "WHERE slug=?", (slug,)).fetchone()
    assert row["strike_source"] == "gamma"


def test_no_read_no_row(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    assert engine.compose_for_slug(slug) == "no_read"
    assert _decisions(store) == []
    coverage = engine.coverage()
    assert coverage["base_trigger_calls"] == 1
    assert coverage["calls_without_read"] == 1
    assert coverage["decisions_without_read"] == 0


def test_only_the_base_variant_is_composed(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger, model="polymarket-desk-trigger-cap80-v1")
    _read(store, slug=slug, trigger_model="polymarket-desk-trigger-cap80-v1")
    assert engine.compose_for_slug(slug) == "no_read"
    counts = engine.compose_pending()
    assert counts["composed"] == 0
    assert _decisions(store) == []


def test_cold_opposition_is_cold_not_veto(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    _read(store, slug=slug, state="cold", learner_direction="DOWN",
          probability=0.43832)
    assert engine.compose_for_slug(slug) == "cold"
    summary = engine.summary()
    assert summary["by_decision"]["cold"] == 1
    assert summary["by_decision"]["veto"] == 0
    assert summary["by_decision"]["agree"] == 0
    assert summary["by_learner_state"]["cold"] == 1
    assert summary["promoted"] is False
    assert summary["callmaker"] is False


def test_compose_pending_replays_the_backlog_once(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug_a = _call(challenger, slug=_slug("BTC", 900))
    _read(store, slug=slug_a, probability=0.90)
    slug_b = _call(challenger, slug=_slug("ETH", 900), asset="ETH")
    _read(store, slug=slug_b, state="ok", learner_direction="DOWN",
          trigger_direction="UP")
    slug_c = _call(challenger, slug=_slug("SOL", 900), asset="SOL")
    _read(store, slug=slug_c, state="missing_features",
          learner_direction=None, probability=None)
    counts = engine.compose_pending()
    assert counts == {"agree": 1, "veto": 1, "skip": 0, "cold": 0,
                      "unavailable": 1, "capped": 0, "composed": 3}
    assert engine.compose_pending()["composed"] == 0
    coverage = engine.coverage()
    assert coverage["composed_decisions"] == 3
    assert coverage["reads_without_decision"] == 0
    assert coverage["decisions_without_read"] == 0


def test_grading_agrees_grade_vetoes_are_evidence_only(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug_a = _call(challenger, slug=_slug("BTC", 900), entry=0.77)
    _read(store, slug=slug_a, learner_direction="UP", probability=0.90)
    slug_b = _call(challenger, slug=_slug("ETH", 900), asset="ETH",
                   entry=0.60)
    _read(store, slug=slug_b, learner_direction="DOWN",
          trigger_direction="UP", probability=0.31, asset="ETH")
    engine.compose_pending()
    _outcome(store, slug=slug_a, direction="UP")    # agreed call wins
    _outcome(store, slug=slug_b, direction="DOWN")  # vetoed call would lose
    summary = engine.summary()
    assert summary["agrees"] == 1 and summary["vetoes"] == 1
    assert summary["agreed_graded"] == 1 and summary["agreed_wins"] == 1
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=15, issued_at=ISSUED)
    expected_agree = (1.0 - 0.77 - polymarket_fee(0.77, rate)) * 100
    assert summary["agreed_after_fee_mean_net_cents"] == \
        pytest.approx(expected_agree)
    rate_b = polymarket_scheduled_fee_rate(
        asset="ETH", horizon=15, issued_at=ISSUED)
    expected_vetoed = (0.0 - 0.60 - polymarket_fee(0.60, rate_b)) * 100
    assert summary["vetoed_graded"] == 1
    assert summary["vetoed_would_be_after_fee_mean_net_cents"] == \
        pytest.approx(expected_vetoed)
    # The vetoed candidate is never counted as an engine call.
    assert summary["agreed_pending"] == 0


def test_flags_default_to_shadow_only():
    from parlay_bot.config import Settings

    fields = Settings.model_fields
    assert fields["rival_composed_engine_enabled"].default is False
    assert fields["rival_composed_engine_callmaker"].default is False
    assert fields["rival_composed_entry_price_cap_enabled"].default \
        is False


def test_decide_skip_semantics():
    # An agreement priced as a loser by the learner's own probability
    # is a skip; at the zero-edge boundary it is still a skip.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=-0.01) == "skip"
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.0) == "skip"
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.01) == "agree"
    # An unpriceable agreement is never a fabricated skip.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=None) == "agree"
    # The skip judges agreements only: opposition stays a veto at any
    # edge, and a cold read stays cold.
    assert decide(learner_state="ok", learner_direction="DOWN",
                  trigger_direction="UP", edge=-1.0) == "veto"
    assert decide(learner_state="cold", learner_direction="UP",
                  trigger_direction="UP", edge=-1.0) == "cold"


def test_agreement_edge_uses_the_scheduled_fee():
    from parlay_bot.perpetuals.polymarket_composed import agreement_edge

    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=15, issued_at=ISSUED)
    edge, fee = agreement_edge(
        probability_up=0.62, direction="UP", entry_price=0.77,
        asset="BTC", horizon=15, issued_at=ISSUED)
    assert fee == pytest.approx(polymarket_fee(0.77, rate))
    assert edge == pytest.approx(0.62 - 0.77 - fee)
    # The DOWN side prices off 1 - probability_up.
    edge_down, _ = agreement_edge(
        probability_up=0.30, direction="DOWN", entry_price=0.60,
        asset="BTC", horizon=15, issued_at=ISSUED)
    assert edge_down == pytest.approx(
        0.70 - 0.60 - polymarket_fee(0.60, rate))
    # Unpriceable inputs yield no edge, never an invented one.
    assert agreement_edge(
        probability_up=None, direction="UP", entry_price=0.77,
        asset="BTC", horizon=15, issued_at=ISSUED) == (None, None)
    assert agreement_edge(
        probability_up=0.62, direction="UP", entry_price=None,
        asset="BTC", horizon=15, issued_at=ISSUED) == (None, None)


def test_skip_is_recorded_and_graded_per_scope(tmp_path):
    import json as _json

    store, challenger, engine = _store(tmp_path)
    # BTC 15m: the learner agrees at 0.62 against a 0.77 entry — a
    # negative-edge agreement, recorded as a skip.
    slug_a = _call(challenger, slug=_slug("BTC", 900), entry=0.77)
    _read(store, slug=slug_a, learner_direction="UP", probability=0.62)
    # ETH 15m: agreement at 0.90 against a 0.60 entry — kept.
    slug_b = _call(challenger, slug=_slug("ETH", 900), asset="ETH",
                   entry=0.60)
    _read(store, slug=slug_b, learner_direction="UP", probability=0.90,
          asset="ETH")
    assert engine.compose_for_slug(slug_a) == "skip"
    assert engine.compose_for_slug(slug_b) == "agree"
    rows = {row["slug"]: row for row in _decisions(store)}
    evidence = _json.loads(rows[slug_a]["evidence_json"])
    rate_a = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=15, issued_at=ISSUED)
    expected_edge = 0.62 - 0.77 - polymarket_fee(0.77, rate_a)
    assert evidence["skip_edge"] == pytest.approx(expected_edge)
    assert evidence["skip_fee"] == pytest.approx(
        polymarket_fee(0.77, rate_a))
    assert evidence["skip_min_edge"] == 0.0
    # Both windows resolve UP: the skip would have won, the kept
    # agreement did win — the summary prices both, per scope.
    _outcome(store, slug=slug_a, direction="UP")
    _outcome(store, slug=slug_b, direction="UP")
    summary = engine.summary()
    assert summary["skips"] == 1 and summary["agrees"] == 1
    assert summary["by_decision"]["skip"] == 1
    assert summary["skipped_graded"] == 1
    expected_skip_net = (1.0 - 0.77 - polymarket_fee(0.77, rate_a)) * 100
    assert summary["skipped_would_be_after_fee_mean_net_cents"] == \
        pytest.approx(expected_skip_net)
    btc = summary["by_scope"]["BTC:15"]
    eth = summary["by_scope"]["ETH:15"]
    assert btc["by_decision"]["skip"] == 1
    assert btc["skipped_graded"] == 1
    assert btc["skipped_would_be_after_fee_mean_net_cents"] == \
        pytest.approx(expected_skip_net)
    assert btc["agreed_graded"] == 0
    rate_b = polymarket_scheduled_fee_rate(
        asset="ETH", horizon=15, issued_at=ISSUED)
    expected_agree_net = (1.0 - 0.60 - polymarket_fee(0.60, rate_b)) * 100
    assert eth["by_decision"]["agree"] == 1
    assert eth["agreed_after_fee_mean_net_cents"] == \
        pytest.approx(expected_agree_net)
    assert eth["skipped_graded"] == 0


def _seed_window(challenger, store, *, start, state, entry=0.77,
                 probability=0.62):
    slug = f"btc-updown-15m-{start}"
    assert challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=start,
        issued_at=datetime.fromtimestamp(start + 60, UTC),
        direction="Up", entry_price=entry, mid_price=entry - 0.005,
        up_ask=entry, down_ask=0.24, displacement=0.001,
        reference_price=100.0, spot_price=100.1, trigger_meta={},
        model=BASE_MODEL, asset="BTC", window_seconds=900)
    _read(store, slug=slug, state=state, probability=probability,
          entry=entry)
    return slug


def test_unavailable_streak_alerts_at_three_and_resets(
        tmp_path, caplog):
    import logging

    store, challenger, engine = _store(tmp_path)
    logger = "parlay_bot.perpetuals.polymarket_composed"

    def alerts():
        return [r for r in caplog.records
                if "unavailable streak" in r.getMessage()]

    with caplog.at_level(logging.WARNING, logger=logger):
        # Two silent windows: no alert yet.
        for i in range(2):
            slug = _seed_window(
                challenger, store, start=WS + i * 900,
                state="missing_features")
            assert engine.compose_for_slug(slug) == "unavailable"
        assert alerts() == []
        # The third straight unavailable window alerts, grouped per
        # stream for the problem log's rollup.
        slug = _seed_window(
            challenger, store, start=WS + 2 * 900,
            state="missing_features")
        assert engine.compose_for_slug(slug) == "unavailable"
        assert len(alerts()) == 1
        assert "streak=3" in alerts()[0].getMessage()
        assert alerts()[0].problem_group == "BTC-15m"
        # A duplicate composition writes nothing and does not count.
        assert engine.compose_for_slug(slug) is None
        # Windows four and five stay quiet; the sixth alerts again.
        for i in range(3, 5):
            slug = _seed_window(
                challenger, store, start=WS + i * 900,
                state="missing_features")
            assert engine.compose_for_slug(slug) == "unavailable"
        assert len(alerts()) == 1
        slug = _seed_window(
            challenger, store, start=WS + 5 * 900,
            state="missing_features")
        assert engine.compose_for_slug(slug) == "unavailable"
        assert len(alerts()) == 2
        assert "streak=6" in alerts()[1].getMessage()
        # A decided window resets the streak: three more unavailable
        # windows are needed before the next alert.
        slug = _seed_window(
            challenger, store, start=WS + 6 * 900, state="ok",
            entry=0.50, probability=0.90)
        assert engine.compose_for_slug(slug) == "agree"
        for i in range(7, 9):
            slug = _seed_window(
                challenger, store, start=WS + i * 900,
                state="missing_features")
            assert engine.compose_for_slug(slug) == "unavailable"
        assert len(alerts()) == 2
        slug = _seed_window(
            challenger, store, start=WS + 9 * 900,
            state="missing_features")
        assert engine.compose_for_slug(slug) == "unavailable"
        assert len(alerts()) == 3
        assert "streak=3" in alerts()[2].getMessage()


def test_summary_brier_scores_the_stated_probability(tmp_path):
    store, challenger, engine = _store(tmp_path)
    # A kept agreement the learner stated at 0.51 against a 0.40
    # entry; the market baseline is 0.40 / (0.40 + 0.24) = 0.625.
    slug = _call(challenger, entry=0.40)
    _read(store, slug=slug, learner_direction="UP", probability=0.51,
          entry=0.40)
    assert engine.compose_for_slug(slug) == "agree"
    _outcome(store, slug=slug, direction="UP")  # the 0.51 call wins
    summary = engine.summary()
    # Probability Brier: (0.51 - 1)^2 — NOT the hard-direction 0.0
    # the old fold scored for any win.
    assert summary["agreed_call_brier"] == pytest.approx(0.2401)
    assert summary["agreed_market_baseline_brier"] == \
        pytest.approx((0.625 - 1.0) ** 2)
    assert summary["agreed_brier_paired_n"] == 1
    assert summary["agreed_brier_excluded_n"] == 0
    # The hard number survives only as the direction error rate.
    assert summary["agreed_direction_error_rate"] == pytest.approx(0.0)


def test_summary_brier_pairs_engine_and_market_on_identical_rows(
        tmp_path):
    store, challenger, engine = _store(tmp_path)
    # Row 1: complete — the only row the Brier pair may score.
    slug_a = _call(challenger, slug=_slug("BTC", 900), entry=0.40)
    _read(store, slug=slug_a, learner_direction="UP", probability=0.51,
          entry=0.40)
    # Row 2: an unpriceable agreement — probability_up is NULL.
    slug_b = _call(challenger, slug=_slug("ETH", 900), asset="ETH",
                   entry=0.40)
    _read(store, slug=slug_b, learner_direction="UP", probability=None,
          entry=0.40, asset="ETH")
    # Row 3: the trigger call carries no market baseline (no asks).
    slug_c = _slug("SOL", 900)
    assert challenger.record_call(
        slug=slug_c, condition_id=f"cond-{slug_c}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction="Up", entry_price=0.40,
        mid_price=0.395, up_ask=None, down_ask=None, displacement=0.001,
        reference_price=100.0, spot_price=100.1, trigger_meta={},
        model=BASE_MODEL, asset="SOL", window_seconds=900)
    _read(store, slug=slug_c, learner_direction="UP", probability=0.90,
          entry=0.40, asset="SOL")
    counts = engine.compose_pending()
    assert counts["agree"] == 3
    for slug in (slug_a, slug_b, slug_c):
        _outcome(store, slug=slug, direction="UP")
    summary = engine.summary()
    assert summary["agreed_graded"] == 3
    # Both Briers still describe row 1 alone; rows 2 and 3 are
    # excluded from both sums and counted.
    assert summary["agreed_brier_paired_n"] == 1
    assert summary["agreed_brier_excluded_n"] == 2
    assert summary["agreed_call_brier"] == pytest.approx(0.2401)
    assert summary["agreed_market_baseline_brier"] == \
        pytest.approx((0.625 - 1.0) ** 2)
    assert summary["agreed_direction_error_rate"] == pytest.approx(0.0)


def test_decide_price_cap_semantics():
    # The cap refuses only cleared agreements priced above $0.75,
    # and only while enabled. An entry at exactly the cap stands.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.20, entry_price=0.70,
                  price_cap_enabled=True) == "agree"
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.20, entry_price=0.75,
                  price_cap_enabled=True) == "agree"
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.14, entry_price=0.76,
                  price_cap_enabled=True) == "capped"
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.14, entry_price=0.80,
                  price_cap_enabled=True) == "capped"
    # Cap off: the same agreement stands, exactly as before the cap.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.14, entry_price=0.80,
                  price_cap_enabled=False) == "agree"
    # No recorded entry price: never capped.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=0.14, entry_price=None,
                  price_cap_enabled=True) == "agree"
    # The skip rule judges first: a negative-edge agreement above
    # the cap is a skip, so a capped row is always a would-be agree
    # refused on price alone.
    assert decide(learner_state="ok", learner_direction="UP",
                  trigger_direction="UP", edge=-0.01, entry_price=0.90,
                  price_cap_enabled=True) == "skip"
    # The cap judges agreements only: opposition stays a veto at
    # any price, and a cold read stays cold.
    assert decide(learner_state="ok", learner_direction="DOWN",
                  trigger_direction="UP", entry_price=0.90,
                  price_cap_enabled=True) == "veto"
    assert decide(learner_state="cold", learner_direction="UP",
                  trigger_direction="UP", entry_price=0.90,
                  price_cap_enabled=True) == "cold"


def _capped_store(tmp_path):
    store, challenger, _engine = _store(tmp_path)
    engine = PolymarketComposedEngine(store, entry_price_cap_enabled=True)
    engine.initialize()
    return store, challenger, engine


def test_price_cap_records_capped_and_grades_it(tmp_path):
    import json as _json

    from parlay_bot.perpetuals.polymarket_composed import presents

    store, challenger, engine = _capped_store(tmp_path)
    # Below the cap: a cleared agreement still issues as a call.
    slug_low = _call(challenger, slug=_slug("BTC", 900), entry=0.70)
    _read(store, slug=slug_low, probability=0.90, entry=0.70)
    # At exactly the cap: the boundary entry still issues.
    slug_edge = _call(challenger, slug=_slug("ETH", 900), asset="ETH",
                      entry=0.75)
    _read(store, slug=slug_edge, probability=0.95, entry=0.75,
          asset="ETH")
    # Above the cap: a cleared agreement is refused on price alone.
    slug_high = _call(challenger, slug=_slug("SOL", 900), asset="SOL",
                      entry=0.80)
    _read(store, slug=slug_high, probability=0.95, entry=0.80,
          asset="SOL")
    assert engine.compose_for_slug(slug_low) == "agree"
    assert engine.compose_for_slug(slug_edge) == "agree"
    assert engine.compose_for_slug(slug_high) == "capped"
    rows = {row["slug"]: row for row in _decisions(store)}
    assert rows[slug_high]["decision"] == "capped"
    assert rows[slug_high]["entry_price"] == pytest.approx(0.80)
    # A capped decision is simply not a call, on every surface.
    assert presents(rows[slug_high]["decision"]) is False
    assert presents(rows[slug_low]["decision"]) is True
    found = engine.decision_for_window(
        asset="SOL", horizon=15, window_start=WS)
    assert found["decision"] == "capped"
    # The row's evidence names the cap it was refused under.
    evidence = _json.loads(rows[slug_high]["evidence_json"])
    assert evidence["entry_price_cap"] == pytest.approx(0.75)
    assert evidence["entry_price_cap_enabled"] is True
    # The refused call grades as evidence, like a skip: the summary
    # carries its would-be net beside the kept agreements.
    _outcome(store, slug=slug_low, direction="UP")
    _outcome(store, slug=slug_edge, direction="UP")
    _outcome(store, slug=slug_high, direction="UP")
    summary = engine.summary()
    assert summary["agrees"] == 2
    assert summary["capped"] == 1
    assert summary["by_decision"]["capped"] == 1
    assert summary["capped_graded"] == 1
    rate = polymarket_scheduled_fee_rate(
        asset="SOL", horizon=15, issued_at=ISSUED)
    expected_capped = (1.0 - 0.80 - polymarket_fee(0.80, rate)) * 100
    assert summary["capped_would_be_after_fee_mean_net_cents"] == \
        pytest.approx(expected_capped)
    sol = summary["by_scope"]["SOL:15"]
    assert sol["by_decision"]["capped"] == 1
    assert sol["capped_graded"] == 1
    assert sol["capped_would_be_after_fee_mean_net_cents"] == \
        pytest.approx(expected_capped)


def test_price_cap_off_by_default_composes_uncapped(tmp_path):
    # The engine as every existing caller builds it (no cap wired)
    # agrees above $0.75 exactly as it did before the cap existed.
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger, entry=0.80)
    _read(store, slug=slug, probability=0.95, entry=0.80)
    assert engine.compose_for_slug(slug) == "agree"
    summary = engine.summary()
    assert summary["agrees"] == 1
    assert summary["capped"] == 0


def test_gate_calibration_leg_reads_probability_brier_only():
    from parlay_bot.perpetuals.polymarket_composed import (
        _unpassed_gate_leg,
    )

    base = {"agreed_graded": 200,
            "agreed_after_fee_mean_net_cents": 1.0}
    # Probability Brier beats the market: the leg passes even with
    # a dreadful direction error rate beside it.
    assert _unpassed_gate_leg({
        **base, "agreed_call_brier": 0.17,
        "agreed_market_baseline_brier": 0.18,
        "agreed_direction_error_rate": 0.90}) is None
    # Probability Brier trails the market: the leg fails even with
    # a perfect direction error rate beside it.
    assert _unpassed_gate_leg({
        **base, "agreed_call_brier": 0.19,
        "agreed_market_baseline_brier": 0.18,
        "agreed_direction_error_rate": 0.0}) == "calibration"
