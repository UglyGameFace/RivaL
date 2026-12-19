"""Per-scope calibration (Phase 2 of the per-slot tournament
rebuild, 2026-12-19): fits are per scope and never pooled, the
evaluator promotes/demotes per scope with the pooled loop's own
bar, a demote in one scope leaves the others standing, the
learner-race revert rewrites only the decaying scope's weights,
and the composed consult prices a decision only on ITS scope's
promotion record."""
import hashlib
import json
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_improvement import (
    ImprovementLoop,
)
from parlay_bot.perpetuals.polymarket_scope_calibration import (
    CALIBRATION_SUBJECT,
    ScopeCalibrationShadowRecorder,
    ScopeImprovementLoop,
)
from parlay_bot.perpetuals.polymarket_tournament import (
    INCUMBENT_ENGINE_ID,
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
MAPPING = {"kind": "isotonic-pava", "n": 500,
           "blocks": [[0.0, 1.0, 0.95]]}


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "scope.sqlite")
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
            CREATE TABLE IF NOT EXISTS rival_poly_tournament_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                engine_id TEXT NOT NULL, scope_key TEXT NOT NULL,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                slug TEXT NOT NULL, condition_id TEXT,
                window_start INTEGER NOT NULL, decided_at TEXT NOT NULL,
                state TEXT NOT NULL, state_detail TEXT,
                direction TEXT, entry_price DOUBLE PRECISION,
                probability_up DOUBLE PRECISION,
                market_probability_up DOUBLE PRECISION,
                call_issued_at TEXT, outcome TEXT,
                fee DOUBLE PRECISION, net DOUBLE PRECISION,
                grading_basis TEXT NOT NULL, source_ref TEXT NOT NULL,
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL, projected_at TEXT NOT NULL,
                UNIQUE(engine_id, slug)
            );
        """)
    return store, challenger, engine


def _tournament_row(store, *, asset, horizon, slug, probability,
                    direction="UP", outcome="UP"):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_tournament_rows
               (engine_id,scope_key,asset,horizon,slug,condition_id,
                window_start,decided_at,state,state_detail,direction,
                entry_price,probability_up,market_probability_up,
                call_issued_at,outcome,fee,net,grading_basis,
                source_ref,evidence_sha256,evidence_json,projected_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (INCUMBENT_ENGINE_ID, f"{asset}:{horizon}", asset, horizon,
             slug, f"cond-{slug}", WS, ISSUED.isoformat(), "fired", None,
             direction, 0.77, probability, 0.5, ISSUED.isoformat(),
             outcome, 0.001, 0.2, "call", "test", "ef" * 32, "{}",
             ISSUED.isoformat()),
        )


def _slug(asset="BTC", window=900):
    unit = {300: "5m", 900: "15m", 3600: "1h"}[window]
    return f"{asset.lower()}-updown-{unit}-{WS}"


def _call(challenger, *, slug=None, direction="Up", entry=0.77,
          asset="BTC", window=900):
    slug = slug or _slug(asset, window)
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction=direction, entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=0.24,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset=asset,
        window_seconds=window)
    assert inserted
    return slug


def _read(store, *, slug, asset, horizon, probability=0.62):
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
            (BASE_MODEL, slug, f"cond-{slug}", asset, horizon,
             "polymarket", ISSUED.isoformat(), "UP", 0.77,
             LEARNER_MODEL, "ok", None, probability, "UP",
             "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _evidence(store, slug):
    with store.connect() as conn:
        row = conn.execute(
            """SELECT evidence_json FROM rival_poly_composed_decisions
               WHERE slug=?""",
            (slug,),
        ).fetchone()
    return json.loads(row["evidence_json"])


# ---- fit isolation: no pooled fit anywhere ------------------------------


def test_fit_uses_only_the_scope_rows(tmp_path):
    store, _challenger, _engine = _store(tmp_path)
    for i in range(210):
        _tournament_row(store, asset="BTC", horizon=15,
                        slug=f"btc-fit-{i}", probability=0.6,
                        outcome="UP")
    for i in range(210):
        _tournament_row(store, asset="ETH", horizon=5,
                        slug=f"eth-fit-{i}", probability=0.6,
                        outcome="DOWN")
    recorder = ScopeCalibrationShadowRecorder(store)
    btc = recorder.ensure_mapping("BTC:15")
    eth = recorder.ensure_mapping("ETH:5")
    # Each fit saw exactly its own scope's 210 rows — a pooled fit
    # would report 420 — and the two fits learned opposite lessons
    # from the same stated probability.
    assert btc["n"] == 210
    assert eth["n"] == 210
    from parlay_bot.perpetuals.polymarket_calibration import calibrate
    assert calibrate(btc, 0.6) == pytest.approx(1.0)
    assert calibrate(eth, 0.6) == pytest.approx(0.0)


def test_scope_with_no_rows_gets_identity_not_another_scopes_fit(tmp_path):
    store, _challenger, _engine = _store(tmp_path)
    for i in range(210):
        _tournament_row(store, asset="BTC", horizon=15,
                        slug=f"btc-only-{i}", probability=0.6,
                        outcome="UP")
    recorder = ScopeCalibrationShadowRecorder(store)
    assert recorder.ensure_mapping("BTC:15")["n"] == 210
    empty = recorder.ensure_mapping("SOL:60")
    assert empty["kind"] == "identity"
    assert empty["blocks"] == []


# ---- the consult is per scope --------------------------------------------


def _promote_scope(store, key, *, now, status="promoted"):
    loop = ScopeImprovementLoop(store)
    loop._upsert_state(
        key, CALIBRATION_SUBJECT, status,
        {"mapping": MAPPING, "promoted_at": now.isoformat()},
        now=now)
    return loop


def test_promotion_prices_only_its_own_scope(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _promote_scope(store, "BTC:15", now=datetime.now(UTC))
    # BTC:15 prices on the calibrated probability (0.62 -> 0.95).
    slug = _call(challenger, asset="BTC", window=900)
    _read(store, slug=slug, asset="BTC", horizon=15, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    evidence = _evidence(store, slug)
    assert evidence["calibration_promoted"] is True
    assert evidence["edge_probability_up"] == pytest.approx(0.95)
    # ETH:5 has no promotion: the same raw agreement prices raw
    # and skips, untouched by BTC:15's record.
    slug = _call(challenger, asset="ETH", window=300)
    _read(store, slug=slug, asset="ETH", horizon=5, probability=0.62)
    assert engine.compose_for_slug(slug) == "skip"
    evidence = _evidence(store, slug)
    assert evidence["calibration_promoted"] is False
    assert evidence["edge_probability_up"] == pytest.approx(0.62)


# ---- the evaluator judges per scope ---------------------------------------


def _canned_shadow(monkeypatch, *, passing):
    from parlay_bot.perpetuals import (
        polymarket_scope_calibration as scope_mod,
    )

    def fake_summary(self, key):
        if key in passing:
            prospective = {"settled": 200, "raw_brier": 0.20,
                           "calibrated_brier": 0.17,
                           "market_brier": 0.18}
        else:
            prospective = {"settled": 0, "raw_brier": None,
                           "calibrated_brier": None,
                           "market_brier": None}
        return {
            "model": scope_mod.MODEL, "scope": key, "shadow_rows": 0,
            "fit": {"kind": "isotonic-pava", "n": 500, "blocks": 3,
                    "fitted_at": ISSUED.isoformat(),
                    "trained_through": None,
                    "train_raw_brier": 0.20,
                    "train_calibrated_brier": 0.17},
            "all_settled_agrees": {},
            "prospective_settled_agrees": prospective,
            "promoted": False,
        }

    monkeypatch.setattr(
        scope_mod.ScopeCalibrationShadowRecorder, "shadow_summary",
        fake_summary)
    monkeypatch.setattr(
        scope_mod.ScopeCalibrationShadowRecorder, "latest_fit",
        lambda self, key: (7, dict(MAPPING)))


def test_evaluator_promotes_a_scope_while_another_fails(tmp_path,
                                                       monkeypatch):
    store, _challenger, _engine = _store(tmp_path)
    loop = ScopeImprovementLoop(store)
    _canned_shadow(monkeypatch, passing={"BTC:15"})
    result = loop.evaluate_once(now=datetime.now(UTC))
    assert result["BTC:15"][CALIBRATION_SUBJECT]["status"] == "promoted"
    assert result["ETH:5"][CALIBRATION_SUBJECT]["status"] == "pending"
    assert loop.calibration_promotion("BTC:15") is not None
    assert loop.calibration_promotion("ETH:5") is None
    # The transition log carries the scope on the row: exactly
    # one promotion, in BTC:15 only.
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT scope_key, to_status FROM
                   rival_poly_scope_improvement_log
               WHERE subject=? AND to_status='promoted'""",
            (CALIBRATION_SUBJECT,),
        ).fetchall()
    assert [(r["scope_key"], r["to_status"]) for r in rows] == [
        ("BTC:15", "promoted")]


def test_per_scope_demote_does_not_touch_other_scopes(tmp_path,
                                                      monkeypatch):
    store, _challenger, _engine = _store(tmp_path)
    loop = ScopeImprovementLoop(store)
    now = datetime.now(UTC)
    _promote_scope(store, "BTC:15", now=now)
    _promote_scope(store, "ETH:5", now=now)
    _canned_shadow(monkeypatch, passing=set())
    from parlay_bot.perpetuals import (
        polymarket_scope_calibration as scope_mod,
    )

    def fake_post(self, key, promoted_at):
        if key == "BTC:15":
            return {"settled": 200, "raw_brier": 0.17,
                    "calibrated_brier": 0.25, "market_brier": 0.18}
        return {"settled": 200, "raw_brier": 0.20,
                "calibrated_brier": 0.17, "market_brier": 0.18}

    monkeypatch.setattr(
        scope_mod.ScopeCalibrationShadowRecorder,
        "post_promotion_scores", fake_post)
    result = loop.evaluate_once(now=now)
    assert result["BTC:15"][CALIBRATION_SUBJECT]["status"] == "demoted"
    assert result["ETH:5"][CALIBRATION_SUBJECT]["status"] == "promoted"
    assert loop.calibration_promotion("BTC:15") is None
    assert loop.calibration_promotion("ETH:5") is not None


# ---- the revert wire is scoped --------------------------------------------


def _weights(store, *, freeze_weights, live_weights):
    """Freeze + live weight rows for BTC/15 and ETH/5."""
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_poly_learner_race_freeze (
                freeze_id TEXT NOT NULL, asset TEXT NOT NULL,
                horizon INTEGER NOT NULL, resolution_source TEXT NOT NULL,
                weights_json TEXT NOT NULL, weights_sha256 TEXT NOT NULL,
                weights_updates INTEGER NOT NULL,
                live_trained_at TEXT NOT NULL, frozen_at TEXT NOT NULL,
                learner_model TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rival_poly_fullctx_weights (
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                model_version TEXT NOT NULL, weights_json TEXT NOT NULL,
                weights_sha256 TEXT NOT NULL, updates INTEGER NOT NULL,
                trained_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS
                rival_poly_fullctx_weight_backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                backup_id TEXT NOT NULL, backed_up_at TEXT NOT NULL,
                reason TEXT NOT NULL, freeze_id TEXT,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                learner_model TEXT NOT NULL, weights_json TEXT NOT NULL,
                weights_sha256 TEXT NOT NULL,
                weights_updates INTEGER NOT NULL, trained_at TEXT NOT NULL
            );
        """)
        for asset, horizon in (("BTC", 15), ("ETH", 5)):
            frozen = freeze_weights
            conn.execute(
                """INSERT INTO rival_poly_learner_race_freeze
                   (freeze_id,asset,horizon,resolution_source,
                    weights_json,weights_sha256,weights_updates,
                    live_trained_at,frozen_at,learner_model)
                   VALUES ('freeze-1',?,?, 'polymarket',?,?,?,?,?,?)""",
                (asset, horizon, json.dumps(frozen),
                 hashlib.sha256(canonical(frozen).encode()).hexdigest(),
                 10, ISSUED.isoformat(), ISSUED.isoformat(),
                 LEARNER_MODEL),
            )
            live = live_weights
            conn.execute(
                """INSERT INTO rival_poly_fullctx_weights
                   (asset,horizon,resolution_source,model_version,
                    weights_json,weights_sha256,updates,trained_at)
                   VALUES (?,?, 'polymarket',?,?,?,?,?)""",
                (asset, horizon, LEARNER_MODEL, json.dumps(live),
                 hashlib.sha256(canonical(live).encode()).hexdigest(),
                 99, ISSUED.isoformat()),
            )


def test_scoped_revert_rewrites_only_the_decaying_scope(tmp_path):
    store, _challenger, _engine = _store(tmp_path)
    _weights(store, freeze_weights=[0.5, -0.25],
             live_weights=[9.0, 9.0])
    loop = ImprovementLoop(store)
    outcome = loop.revert_live_weights_to_freeze(
        datetime.now(UTC), scope=("BTC", 15))
    assert outcome["fired"] is True
    assert {s["asset"] for s in outcome["scopes"]} == {"BTC"}
    assert "ETH/5/polymarket" in outcome["untouched_live_scopes"]
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT asset, weights_json FROM
                   rival_poly_fullctx_weights ORDER BY asset"""
        ).fetchall()
        backups = conn.execute(
            """SELECT DISTINCT asset FROM
                   rival_poly_fullctx_weight_backups"""
        ).fetchall()
    by_asset = {r["asset"]: json.loads(r["weights_json"]) for r in rows}
    assert by_asset["BTC"] == [0.5, -0.25]  # reverted to the freeze
    assert by_asset["ETH"] == [9.0, 9.0]    # untouched
    assert [r["asset"] for r in backups] == ["BTC"]
