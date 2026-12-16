"""Learner race (owner order 2026-12-15): freeze the full-context
learner's current weights once, then pair every composed decision
with the frozen copy's would-be output on the SAME recorded
features, graded on the same settlement. The freeze never moves,
the frozen copy never touches a live decision, and the live
learner never writes into the freeze."""
import hashlib
import math
from datetime import UTC, datetime

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_learner_race import (
    LearnerRaceRecorder,
    freeze_fingerprint,
    frozen_read,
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
# The freeze is stamped an hour before the fixture fires, so the
# fixture windows count as FORWARD pairs (fired at/after the freeze).
FREEZE_AT = datetime.fromtimestamp(WS - 3600, UTC)
FEATURES = [0.8] + [0.05 * (i % 5) for i in range(19)]
SCOPE = ("BTC", 15, "polymarket")


def _weights(first_weight, updates=500):
    weights = [0.0] * 21
    weights[1] = first_weight
    return weights


def _seed_weights(store, weights, *, updates=500, scope=SCOPE):
    encoded = canonical(weights)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_fullctx_weights
               (asset,horizon,resolution_source,model_version,
                weights_json,weights_sha256,updates,trained_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(asset,horizon,resolution_source,model_version)
               DO UPDATE SET weights_json=excluded.weights_json,
                             weights_sha256=excluded.weights_sha256,
                             updates=excluded.updates,
                             trained_at=excluded.trained_at""",
            (*scope, LEARNER_MODEL, encoded,
             hashlib.sha256(encoded.encode()).hexdigest(), updates,
             ISSUED.isoformat()),
        )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "race.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    PolymarketFullContextChallenger(store).initialize()
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    race = LearnerRaceRecorder(store)
    race.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger, engine, race


def _slug(window=900, start=WS):
    unit = {300: "5m", 900: "15m", 3600: "1h"}[window]
    return f"btc-updown-{unit}-{start}"


def _call(challenger, *, slug, direction="Up", entry=0.55, start=WS):
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=start,
        issued_at=datetime.fromtimestamp(start + 181, UTC),
        direction=direction, entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=0.46,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset="BTC", window_seconds=900)
    assert inserted


def _read(store, *, slug, probability, learner_direction="UP",
          features=FEATURES, state="ok"):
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
            (BASE_MODEL, slug, f"cond-{slug}", "BTC", 15,
             "polymarket", ISSUED.isoformat(), "UP", 0.55,
             LEARNER_MODEL, state, None if state == "ok" else "seeded",
             probability, learner_direction, "ab" * 32, 700,
             canonical(features) if features is not None else None,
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


def _race_rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_learner_race_rows "
            "ORDER BY slug").fetchall()


def test_freeze_is_one_time_and_verbatim(tmp_path):
    store, _challenger, _engine, race = _store(tmp_path)
    sha = _seed_weights(store, _weights(2.0), updates=500)
    first = race.freeze_once(now=FREEZE_AT)
    assert first["frozen"] is True
    assert first["freeze_id"] == freeze_fingerprint(first["scopes"])
    assert first["scopes"][0]["weights_sha256"] == sha
    assert first["scopes"][0]["weights_updates"] == 500
    # The live learner keeps learning; the freeze must not move.
    _seed_weights(store, _weights(-3.0), updates=900)
    second = race.freeze_once(now=FREEZE_AT)
    assert second["frozen"] is False and second["already"] is True
    assert second["freeze_id"] == first["freeze_id"]
    assert second["scopes"][0]["weights_sha256"] == sha
    assert second["scopes"][0]["weights_updates"] == 500


def test_frozen_read_scores_frozen_weights_only():
    weights = _weights(2.0)
    row = {"weights_json": canonical(weights),
           "weights_sha256": hashlib.sha256(
               canonical(weights).encode()).hexdigest(),
           "weights_updates": 500}
    read = frozen_read(row, FEATURES)
    expected = _sigmoid(sum(w * x for w, x in zip(weights, (1., *FEATURES))))
    assert read["state"] == "ok"
    assert read["probability_up"] == expected
    assert read["direction"] == "UP"
    assert frozen_read(None, FEATURES)["state"] == "no_weights"
    corrupt = dict(row, weights_sha256="00" * 32)
    assert frozen_read(corrupt, FEATURES)["state"] == "error"


def test_race_pairs_live_decision_with_frozen_output(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    frozen_sha = _seed_weights(store, _weights(2.0), updates=500)
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    # The freeze lands (first sweep after deploy), THEN the live
    # weights move on before the pairing sweep runs.
    assert race.freeze_once(now=FREEZE_AT)["frozen"] is True
    _seed_weights(store, _weights(-3.0), updates=900)
    counts = race.race_pending()
    assert counts["recorded"] == 1
    assert counts["by_frozen_state"] == {"ok": 1}
    row = _race_rows(store)[0]
    assert row["live_decision"] == "agree"
    assert row["live_probability_up"] == 0.62
    # The frozen side scored the FROZEN weights on the read's own
    # features — not the moved live weights, not a recomputation.
    expected = _sigmoid(sum(
        w * x for w, x in zip(_weights(2.0), (1., *FEATURES))))
    assert math.isclose(row["frozen_probability_up"], expected)
    assert row["frozen_weights_sha256"] == frozen_sha
    assert row["frozen_decision"] == "agree"
    assert row["freeze_id"] == counts["freeze"]["freeze_id"]
    # Exactly once: a second sweep records nothing new.
    assert race.race_pending()["recorded"] == 0


def test_frozen_veto_when_frozen_direction_disagrees(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    _seed_weights(store, _weights(-2.0), updates=500)
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    race.race_pending()
    row = _race_rows(store)[0]
    assert row["frozen_direction"] == "DOWN"
    assert row["frozen_decision"] == "veto"
    assert row["live_decision"] == "agree"


def test_race_records_unscorable_pairs_honestly(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    _seed_weights(store, _weights(2.0), updates=500)
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=None, learner_direction=None,
          features=None, state="missing_features")
    assert engine.compose_for_slug(slug) == "unavailable"
    counts = race.race_pending()
    assert counts["by_frozen_state"] == {"no_features": 1}
    row = _race_rows(store)[0]
    assert row["frozen_probability_up"] is None
    assert row["frozen_decision"] is None


def test_cold_frozen_scope_decides_cold(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    _seed_weights(store, _weights(2.0), updates=50)
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    race.race_pending()
    row = _race_rows(store)[0]
    assert row["frozen_state"] == "cold"
    assert row["frozen_decision"] == "cold"
    assert row["frozen_probability_up"] is not None


def test_summary_grades_both_sides_on_same_windows(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    _seed_weights(store, _weights(2.0), updates=500)
    assert race.freeze_once(now=FREEZE_AT)["frozen"] is True
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    race.race_pending()
    _outcome(store, slug=slug, direction="UP")
    summary = race.summary()
    assert summary["rows"] == 1
    assert summary["paired_ok_settled"] == 1
    frozen_p = _sigmoid(sum(
        w * x for w, x in zip(_weights(2.0), (1., *FEATURES))))
    assert math.isclose(summary["live_brier"], (0.62 - 1.0) ** 2)
    assert math.isclose(summary["frozen_brier"], (frozen_p - 1.0) ** 2)
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=15, issued_at=ISSUED)
    net_cents = (1.0 - 0.55 - polymarket_fee(0.55, rate)) * 100
    # Both sides agreed on this window, so both net the same call.
    assert math.isclose(
        summary["live_mean_net_cents_per_paired_window"], net_cents)
    assert math.isclose(
        summary["frozen_mean_net_cents_per_paired_window"], net_cents)
    assert summary["decision_agreement_rate"] == 1.0
    assert summary["promoted"] is False
    assert summary["freeze"]["scopes"][0]["weights_updates"] == 500
    # The single pair is forward, so the drift block matches it.
    assert summary["all_windows"]["paired_ok_settled"] == 1


def test_summary_headline_is_forward_only(tmp_path):
    store, challenger, engine, race = _store(tmp_path)
    _seed_weights(store, _weights(2.0), updates=500)
    slug = _slug()
    _call(challenger, slug=slug)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    race.race_pending()
    _outcome(store, slug=slug, direction="UP")
    summary = race.summary()
    # The freeze was taken by the sweep at real now — long after
    # the fixture fire — so the pair is backlog: present in the
    # drift read, absent from the forward headline.
    assert summary["paired_ok_settled"] == 0
    assert summary["live_brier"] is None
    assert summary["all_windows"]["paired_ok_settled"] == 1
    assert summary["all_windows"]["live_brier"] is not None
