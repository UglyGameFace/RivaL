"""Calibration shadow layer (2026-12-15): a monotone fit on graded
history, a shadow row per composed decision carrying raw + calibrated
probabilities, and Brier scoring of both on the same settled calls.
Nothing here may change a decision: the composed decisions written
with the shadow recorder attached are asserted identical in kind and
probability to the raw rule."""
import hashlib
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_calibration import (
    MIN_FIT_N,
    CalibrationShadowRecorder,
    brier,
    calibrate,
    calibrate_up,
    fit_isotonic,
    side_probability,
)
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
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
    store = SQLiteHotStore(tmp_path / "cal.sqlite")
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


def _seed_agree(store, engine, *, slug, probability, won):
    """One settled agree directly in the decisions ledger, for fit
    training: trigger UP, learner agrees at ``probability``."""
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (model,trigger_model,slug,condition_id,asset,horizon,
                resolution_source,decided_at,read_recorded_at,
                trigger_direction,entry_price,learner_model,
                learner_state,state_detail,probability_up,
                learner_direction,weights_sha256,weights_updates,
                decision,read_provenance,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("polymarket-composed-engine-v1", BASE_MODEL, slug,
             f"cond-{slug}", "BTC", 15, "polymarket",
             ISSUED.isoformat(), ISSUED.isoformat(), "UP", 0.5,
             "polymarket-fullcontext-logistic-v1", "ok", None,
             probability, "UP", "ab" * 32, 10, "agree", "fire_moment",
             "ef" * 32, "{}"))
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json) VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", "UP" if won else "DOWN",
             ISSUED.isoformat(), ISSUED.isoformat(), "cd" * 32, "{}"))


def test_side_probability_and_brier():
    assert side_probability(0.7, "UP") == 0.7
    assert abs(side_probability(0.7, "DOWN") - 0.3) < 1e-12
    assert side_probability(None, "UP") is None
    assert brier([(1.0, True), (0.0, False)]) == 0.0
    assert brier([]) is None


def test_fit_is_identity_below_floor():
    artifact = fit_isotonic([(0.9, True)] * 10)
    assert artifact["kind"] == "identity"
    assert calibrate(artifact, 0.9) == 0.9


def test_fit_is_monotone_and_pulls_overconfidence_down():
    # Stated 0.9 wins only half the time; stated 0.6 wins 60%.
    pairs = ([(0.9, i % 2 == 0) for i in range(200)]
             + [(0.6, i % 5 < 3) for i in range(200)])
    assert len(pairs) >= MIN_FIT_N
    artifact = fit_isotonic(pairs)
    assert artifact["kind"] == "isotonic-pava"
    lo = calibrate(artifact, 0.6)
    hi = calibrate(artifact, 0.9)
    assert lo <= hi  # monotone
    assert hi < 0.9  # overconfidence corrected downward
    assert artifact["train_calibrated_brier"] < artifact["train_raw_brier"]


def test_calibrate_up_round_trips_down_side():
    artifact = fit_isotonic(
        [(0.9, i % 2 == 0) for i in range(200)]
        + [(0.6, i % 5 < 3) for i in range(200)])
    # DOWN agreement with probability_up=0.1 has side probability 0.9.
    cal_up = calibrate_up(artifact, 0.1, "DOWN")
    assert abs(cal_up - (1.0 - calibrate(artifact, 0.9))) < 1e-12
    assert calibrate_up(artifact, None, "UP") is None


def test_shadow_row_written_per_decision_and_decision_unchanged(
        tmp_path):
    store, challenger, engine = _store(tmp_path)
    # Training history: enough settled agrees for a real fit.
    for i in range(240):
        _seed_agree(store, engine, slug=f"train-{i}",
                    probability=0.9, won=i % 2 == 0)
    slug = "btc-updown-15m-1796184000"
    challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction="Up", entry_price=0.5,
        mid_price=0.495, up_ask=0.5, down_ask=0.51,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset="BTC", window_seconds=900)
    evidence = canonical({"slug": slug, "state": "ok"})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,evidence_sha256,
                evidence_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, f"cond-{slug}", "BTC", 15, "polymarket",
             ISSUED.isoformat(), "UP", 0.5,
             "polymarket-fullcontext-logistic-v1", "ok", None, 0.9,
             "UP", "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence))
    decision = engine.compose_for_slug(slug)
    assert decision == "agree"
    with store.connect() as conn:
        shadow = conn.execute(
            "SELECT * FROM rival_poly_composed_calibration_shadow"
        ).fetchall()
        decided = conn.execute(
            "SELECT * FROM rival_poly_composed_decisions WHERE slug=?",
            (slug,)).fetchone()
    assert len(shadow) == 1
    row = shadow[0]
    assert row["slug"] == slug and row["decision"] == "agree"
    assert row["raw_probability_up"] == 0.9
    # The live decision row still carries the RAW probability.
    assert decided["probability_up"] == 0.9
    # The fit saw stated-0.9 agrees winning half the time, so the
    # calibrated value is pulled well below the raw one.
    assert row["calibrated_probability_up"] < 0.9
    assert row["fit_id"] is not None
    # Exactly-once: composing again writes no second shadow row.
    assert engine.compose_for_slug(slug) is None
    with store.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "rival_poly_composed_calibration_shadow"
        ).fetchone()["n"] == 1


def test_shadow_summary_scores_raw_and_calibrated(tmp_path):
    store, _challenger, engine = _store(tmp_path)
    for i in range(240):
        _seed_agree(store, engine, slug=f"train-{i}",
                    probability=0.9, won=i % 2 == 0)
    recorder = CalibrationShadowRecorder(store)
    for i in range(240):
        recorder.record(
            trigger_model=BASE_MODEL, slug=f"train-{i}", decision="agree",
            decided_at=ISSUED.isoformat(), trigger_direction="UP",
            probability_up=0.9)
    summary = recorder.shadow_summary()
    assert summary["promoted"] is False
    assert summary["fit"]["n"] >= MIN_FIT_N
    settled = summary["all_settled_agrees"]
    assert settled["settled"] == 240
    assert settled["raw_brier"] is not None
    assert settled["calibrated_brier"] < settled["raw_brier"]


class _NoLastRowIdCursor:
    """A sqlite cursor wearing a psycopg cursor's shape for the one
    attribute that differs: psycopg cursors have no ``lastrowid``.
    The 2026-12-15 fit write reached for it, raised AttributeError
    inside the composed engine's guarded record call, and silently
    shadowed nothing — while every sqlite-backed test passed,
    because sqlite cursors DO have lastrowid. Any write path that
    reaches for it here raises exactly as it did live."""

    def __init__(self, raw):
        self._raw = raw

    def __getattr__(self, name):
        # Not a property: a property whose getter raises
        # AttributeError falls through to __getattr__ and would
        # delegate to the raw cursor, handing back a real lastrowid.
        if name == "lastrowid":
            raise AttributeError(
                "'Cursor' object has no attribute 'lastrowid'")
        return getattr(self._raw, name)


class _PsycopgShapedConnection:
    def __init__(self, raw):
        self._raw = raw

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, *exc):
        return self._raw.__exit__(*exc)

    def execute(self, sql, params=()):
        return _NoLastRowIdCursor(self._raw.execute(sql, params))

    def __getattr__(self, name):
        return getattr(self._raw, name)


class _PsycopgShapedStore:
    """Store facade whose cursors look like the live psycopg ones."""

    def __init__(self, inner):
        self._inner = inner

    def connect(self, *args, **kwargs):
        return _PsycopgShapedConnection(
            self._inner.connect(*args, **kwargs))

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_shadow_fit_write_survives_a_psycopg_shaped_cursor(tmp_path):
    # Regression (scan 73, 2026-12-16): the calibration fit insert
    # used cursor.lastrowid, which the live psycopg store does not
    # have; 11 shadow writes failed on the first live slugs before
    # the write moved to RETURNING. Drive the recorder through a
    # store whose cursors raise on lastrowid, exactly like psycopg.
    store, _challenger, engine = _store(tmp_path)
    for i in range(240):
        _seed_agree(store, engine, slug=f"train-{i}",
                    probability=0.9, won=i % 2 == 0)
    recorder = CalibrationShadowRecorder(_PsycopgShapedStore(store))
    written = recorder.record(
        trigger_model=BASE_MODEL, slug="eth-updown-5m-1797391500",
        decision="agree", decided_at=ISSUED.isoformat(),
        trigger_direction="UP", probability_up=0.9)
    assert written is True
    with store.connect() as conn:
        shadow = conn.execute(
            "SELECT * FROM rival_poly_composed_calibration_shadow"
        ).fetchall()
        fits = conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "rival_poly_composed_calibration_fits").fetchone()
    assert len(shadow) == 1
    assert shadow[0]["fit_id"] is not None
    assert fits["n"] >= 1
