"""Learner-race revert wire (owner order 2026-12-16): when the
improvement evaluator's race verdict is learning_decaying under
the unchanged bar, the live full-context learner's weights revert
automatically to the race freeze — backup first, freeze verified
before use, never twice on the same evidence, and learning
continues from the freeze as a starting point, not a stop."""
import hashlib
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_improvement import (
    RACE_SUBJECT,
    ImprovementLoop,
)
from parlay_bot.perpetuals.polymarket_learner_race import (
    LearnerRaceRecorder,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000
ISSUED = datetime.fromtimestamp(WS + 181, UTC)
FREEZE_AT = datetime.fromtimestamp(WS - 3600, UTC)
SCOPE = ("BTC", 15, "polymarket")
NOW = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)


def _weights(first_weight, n=21):
    weights = [0.0] * n
    weights[1] = first_weight
    return weights


def _seed_weights(store, weights, *, updates=500):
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
            (*SCOPE, LEARNER_MODEL, encoded,
             hashlib.sha256(encoded.encode()).hexdigest(), updates,
             ISSUED.isoformat()),
        )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _live_row(store):
    with store.connect() as conn:
        return conn.execute(
            """SELECT weights_json,weights_sha256,updates
               FROM rival_poly_fullctx_weights
               WHERE asset=? AND horizon=? AND resolution_source=?
                 AND model_version=?""",
            (*SCOPE, LEARNER_MODEL),
        ).fetchone()


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "revert.sqlite")
    PolymarketFullContextChallenger(store).initialize()
    race = LearnerRaceRecorder(store)
    race.initialize()
    loop = ImprovementLoop(store)
    loop.initialize()
    return store, race, loop


def _freeze_then_decay(store, race):
    """Freeze the good weights, then move the live weights on —
    the standing live situation the wire exists for."""
    frozen_sha = _seed_weights(store, _weights(2.0), updates=500)
    assert race.freeze_once(now=FREEZE_AT)["frozen"] is True
    decayed_sha = _seed_weights(store, _weights(-3.0), updates=900)
    return frozen_sha, decayed_sha


def _canned_race(monkeypatch, race, *, mode):
    """Stand in for the race summary: decaying on the full forward
    window, pending once the judged window restarts at a revert
    (the post-revert window starts empty), confirmed on request."""
    def fake_summary(self, *, forward_since=None):
        freeze = race.freeze_status()
        base = {"paired_ok_settled": 0, "live_brier": None,
                "frozen_brier": None,
                "live_mean_net_cents_per_paired_window": None,
                "frozen_mean_net_cents_per_paired_window": None,
                "freeze": freeze,
                "forward_since": (forward_since.isoformat()
                                  if forward_since else None)}
        if mode == "confirmed":
            return {**base, "paired_ok_settled": 200,
                    "live_brier": 0.17, "frozen_brier": 0.19,
                    "live_mean_net_cents_per_paired_window": 3.0,
                    "frozen_mean_net_cents_per_paired_window": 2.0}
        if forward_since is not None:
            return base
        return {**base, "paired_ok_settled": 200,
                "live_brier": 0.21, "frozen_brier": 0.19,
                "live_mean_net_cents_per_paired_window": -1.5,
                "frozen_mean_net_cents_per_paired_window": -0.07}

    monkeypatch.setattr(LearnerRaceRecorder, "summary", fake_summary)


def _backups(store):
    with store.connect() as conn:
        return conn.execute(
            """SELECT * FROM rival_poly_fullctx_weight_backups
               ORDER BY id"""
        ).fetchall()


def _log_statuses(store):
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT to_status FROM
                   rival_poly_composed_improvement_log
               WHERE subject=? ORDER BY id""",
            (RACE_SUBJECT,),
        ).fetchall()
    return [r["to_status"] for r in rows]


def test_decaying_verdict_reverts_to_freeze_with_backup_first(
        tmp_path, monkeypatch):
    store, race, loop = _store(tmp_path)
    frozen_sha, decayed_sha = _freeze_then_decay(store, race)
    _canned_race(monkeypatch, race, mode="decaying")
    result = loop.evaluate_once(now=NOW)[RACE_SUBJECT]
    assert result["status"] == "learning_decaying"
    assert result["revert"]["fired"] is True
    # Post-revert live weights ARE the freeze, updates included.
    live = _live_row(store)
    assert live["weights_sha256"] == frozen_sha
    assert live["updates"] == 500
    # The backup was taken and holds the PRE-revert (decayed) weights.
    backups = _backups(store)
    assert len(backups) == 1
    assert backups[0]["weights_sha256"] == decayed_sha
    assert backups[0]["weights_updates"] == 900
    assert backups[0]["reason"] == "pre_revert_to_freeze"
    assert backups[0]["backup_id"] == \
        result["revert"]["record"]["backup_id"]
    # The revert is in the same transitions log as promotions.
    assert "reverted_to_freeze" in _log_statuses(store)
    # The state evidence carries the revert record + new window start.
    state = loop.state(RACE_SUBJECT)
    assert state["evidence"]["revert"]["freeze_id"] is not None
    assert state["evidence"]["revert"]["judged_settled"] == 200


def test_non_decaying_verdict_touches_nothing(tmp_path, monkeypatch):
    store, race, loop = _store(tmp_path)
    _frozen_sha, decayed_sha = _freeze_then_decay(store, race)
    _canned_race(monkeypatch, race, mode="confirmed")
    result = loop.evaluate_once(now=NOW)[RACE_SUBJECT]
    assert result["status"] == "learning_confirmed"
    assert "revert" not in result
    assert _live_row(store)["weights_sha256"] == decayed_sha
    assert _backups(store) == []
    assert "reverted_to_freeze" not in _log_statuses(store)


def test_second_evaluation_does_not_revert_again_on_same_evidence(
        tmp_path, monkeypatch):
    store, race, loop = _store(tmp_path)
    _freeze_then_decay(store, race)
    _canned_race(monkeypatch, race, mode="decaying")
    first = loop.evaluate_once(now=NOW)[RACE_SUBJECT]
    assert first["revert"]["fired"] is True
    # The live learner "decays again" from the freeze (weights move
    # on); the next evaluation judges the restarted window, which
    # is empty — no second revert, no second backup.
    _seed_weights(store, _weights(-4.0), updates=950)
    second = loop.evaluate_once(
        now=NOW + timedelta(minutes=10))[RACE_SUBJECT]
    assert second["status"] == "pending"
    assert len(_backups(store)) == 1
    assert _log_statuses(store).count("reverted_to_freeze") == 1
    assert _live_row(store)["updates"] == 950


def test_corrupt_freeze_fails_closed_and_logs(tmp_path, monkeypatch):
    store, race, loop = _store(tmp_path)
    _frozen_sha, decayed_sha = _freeze_then_decay(store, race)
    with store.connect() as conn:
        conn.execute(
            """UPDATE rival_poly_learner_race_freeze
               SET weights_json=?""",
            (canonical(_weights(9.0)),),
        )
    _canned_race(monkeypatch, race, mode="decaying")
    result = loop.evaluate_once(now=NOW)[RACE_SUBJECT]
    assert result["status"] == "learning_decaying"
    assert result["revert"]["fired"] is False
    assert "freeze_unverifiable" in result["revert"]["reason"]
    # Live weights untouched, no backup taken, failure logged.
    assert _live_row(store)["weights_sha256"] == decayed_sha
    assert _backups(store) == []
    assert "revert_failed" in _log_statuses(store)
    assert "reverted_to_freeze" not in _log_statuses(store)


def test_missing_freeze_fails_closed_and_logs(tmp_path, monkeypatch):
    store, race, loop = _store(tmp_path)
    decayed_sha = _seed_weights(store, _weights(-3.0), updates=900)
    _canned_race(monkeypatch, race, mode="decaying")
    result = loop.evaluate_once(now=NOW)[RACE_SUBJECT]
    assert result["revert"]["fired"] is False
    assert result["revert"]["reason"] == "no_freeze"
    assert _live_row(store)["weights_sha256"] == decayed_sha
    assert _backups(store) == []
    assert "revert_failed" in _log_statuses(store)


def test_summary_forward_since_restarts_the_judged_window(tmp_path):
    """The real race summary: a pair fired before the window start
    counts in all_windows but not in the forward block, so a
    reverted learner is never re-judged on pre-revert pairs."""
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
    store = SQLiteHotStore(tmp_path / "window.sqlite")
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
    _seed_weights(store, _weights(2.0), updates=500)
    slug = f"btc-updown-15m-{WS}"
    assert challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction="Up", entry_price=0.55,
        mid_price=0.545, up_ask=0.55, down_ask=0.46,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset="BTC",
        window_seconds=900)
    features = [0.8] + [0.05 * (i % 5) for i in range(19)]
    evidence = canonical({"slug": slug, "state": "ok"})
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
             LEARNER_MODEL, "ok", None, 0.62, "UP", "ab" * 32, 700,
             canonical(features),
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", "UP", ISSUED.isoformat(),
             ISSUED.isoformat(), "cd" * 32, "{}"),
        )
    assert engine.compose_for_slug(slug) == "agree"
    assert race.freeze_once(now=FREEZE_AT)["frozen"] is True
    assert race.race_pending()["recorded"] == 1
    full = race.summary()
    assert full["paired_ok_settled"] == 1
    restarted = race.summary(
        forward_since=ISSUED + timedelta(hours=1))
    assert restarted["paired_ok_settled"] == 0
    assert restarted["all_windows"]["paired_ok_settled"] == 1
    assert restarted["forward_since"] == \
        (ISSUED + timedelta(hours=1)).isoformat()
