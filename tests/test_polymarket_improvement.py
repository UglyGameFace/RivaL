"""Self-improvement loop for the composed engine (2026-12-16):
the promotion bar and its demotion mirror as pure reads, the
decision path's consult point (a standing promotion record prices
agreements on the calibrated probability; no record, a demoted
record, or a stale record prices on the raw probability exactly as
before), the evaluator's promote/demote transitions, and the
summary's trend read."""
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_improvement import (
    CALIBRATION_SUBJECT,
    ImprovementLoop,
    bar_passes,
    has_decayed,
    race_verdict,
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
    store = SQLiteHotStore(tmp_path / "imp.sqlite")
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


def _read(store, *, slug, probability=0.62):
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
             "polymarket", ISSUED.isoformat(), "UP", 0.77,
             "polymarket-fullcontext-logistic-v1", "ok", None,
             probability, "UP", "ab" * 32, 137, None,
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


def _evidence(store, slug):
    with store.connect() as conn:
        row = conn.execute(
            """SELECT evidence_json FROM rival_poly_composed_decisions
               WHERE slug=?""",
            (slug,),
        ).fetchone()
    return json.loads(row["evidence_json"])


def _promote(store, *, now, status="promoted"):
    # Phase 2: the consult reads the PER-SCOPE loop's record for
    # the decision's own scope — the fixture's reads are BTC/15.
    from parlay_bot.perpetuals.polymarket_scope_calibration import (
        ScopeImprovementLoop,
    )
    loop = ScopeImprovementLoop(store)
    loop._upsert_state(
        "BTC:15", CALIBRATION_SUBJECT, status,
        {"mapping": MAPPING, "promoted_at": now.isoformat()},
        now=now)
    return loop


# ---- the bar and its mirror -------------------------------------------


def test_bar_passes_requires_sample_and_both_comparisons():
    assert bar_passes(settled=150, raw_brier=0.20,
                      calibrated_brier=0.17, market_brier=0.18)
    # Below the house floor the same numbers are not a pass.
    assert not bar_passes(settled=149, raw_brier=0.20,
                          calibrated_brier=0.17, market_brier=0.18)
    # Calibrated must beat raw, and must close on the market.
    assert not bar_passes(settled=150, raw_brier=0.20,
                          calibrated_brier=0.21, market_brier=0.18)
    assert not bar_passes(settled=150, raw_brier=0.20,
                          calibrated_brier=0.19, market_brier=0.18)
    # Unreadable inputs never pass.
    assert not bar_passes(settled=150, raw_brier=None,
                          calibrated_brier=0.17, market_brier=0.18)


def test_has_decayed_is_the_mirror_with_the_same_floor():
    assert not has_decayed(settled=149, raw_brier=0.17,
                           calibrated_brier=0.25, market_brier=0.18)
    assert has_decayed(settled=150, raw_brier=0.17,
                       calibrated_brier=0.25, market_brier=0.18)
    # Still beating raw but now trailing the market also decays.
    assert has_decayed(settled=150, raw_brier=0.20,
                       calibrated_brier=0.19, market_brier=0.18)
    assert not has_decayed(settled=150, raw_brier=0.20,
                           calibrated_brier=0.17, market_brier=0.18)


def test_race_verdict_needs_both_legs_and_the_floor():
    assert race_verdict(settled=150, live_brier=0.17,
                        frozen_brier=0.19, live_net_cents=3.0,
                        frozen_net_cents=2.0) == "learning_confirmed"
    assert race_verdict(settled=150, live_brier=0.19,
                        frozen_brier=0.17, live_net_cents=2.0,
                        frozen_net_cents=3.0) == "learning_decaying"
    assert race_verdict(settled=150, live_brier=0.17,
                        frozen_brier=0.19, live_net_cents=2.0,
                        frozen_net_cents=3.0) == "mixed"
    assert race_verdict(settled=50, live_brier=0.17,
                        frozen_brier=0.19, live_net_cents=3.0,
                        frozen_net_cents=2.0) == "pending"


# ---- the consult point --------------------------------------------------
#
# The fixture agreement: raw probability 0.62 against a 0.77 entry —
# a negative-edge agreement the raw pricing records as a skip. The
# test mapping calibrates 0.62 up to 0.95, a positive edge.


def test_no_promotion_record_prices_on_raw(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "skip"
    evidence = _evidence(store, slug)
    assert evidence["calibration_promoted"] is False
    assert evidence["edge_probability_up"] == pytest.approx(0.62)


def test_promotion_record_prices_on_calibrated(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _promote(store, now=datetime.now(UTC))
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "agree"
    evidence = _evidence(store, slug)
    assert evidence["calibration_promoted"] is True
    assert evidence["edge_probability_up"] == pytest.approx(0.95)
    # The ledger row still carries the RAW probability — grading and
    # the gate's Brier pair read the learner's stated value.
    with store.connect() as conn:
        row = conn.execute(
            """SELECT probability_up FROM rival_poly_composed_decisions
               WHERE slug=?""",
            (slug,),
        ).fetchone()
    assert row["probability_up"] == pytest.approx(0.62)


def test_demoted_record_fails_safe_to_raw(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _promote(store, now=datetime.now(UTC), status="demoted")
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "skip"
    assert _evidence(store, slug)["calibration_promoted"] is False


def test_stale_promotion_record_fails_safe_to_raw(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _promote(store, now=datetime.now(UTC) - timedelta(days=3))
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.62)
    assert engine.compose_for_slug(slug) == "skip"
    assert _evidence(store, slug)["calibration_promoted"] is False


# ---- the evaluator's transitions ----------------------------------------


def _canned_shadow(monkeypatch, *, settled=200, raw=0.20, cal=0.17,
                   market=0.18):
    from parlay_bot.perpetuals import polymarket_calibration as cal_mod

    def fake_summary(self):
        return {
            "model": cal_mod.MODEL,
            "shadow_rows": settled,
            "fit": {"kind": "isotonic-pava", "n": 500, "blocks": 3,
                    "fitted_at": ISSUED.isoformat(),
                    "trained_through": None,
                    "train_raw_brier": raw,
                    "train_calibrated_brier": cal},
            "all_settled_agrees": {},
            "prospective_settled_agrees": {
                "settled": settled, "raw_brier": raw,
                "calibrated_brier": cal, "market_brier": market},
            "promotion_bar": "canned",
            "promoted": False,
        }

    monkeypatch.setattr(
        cal_mod.CalibrationShadowRecorder, "shadow_summary", fake_summary)


def test_evaluator_promotes_then_demotes(tmp_path, monkeypatch):
    store, _challenger, _engine = _store(tmp_path)
    loop = ImprovementLoop(store)
    monkeypatch.setattr(
        loop, "_latest_fit", lambda: (7, dict(MAPPING)))
    _canned_shadow(monkeypatch)
    result = loop.evaluate_once(now=datetime.now(UTC))
    assert result[CALIBRATION_SUBJECT]["status"] == "promoted"
    record = loop.calibration_promotion()
    assert record is not None
    assert record["evidence"]["mapping"] == MAPPING
    assert record["evidence"]["fit_id"] == 7
    # The transition is in the append-only log.
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT to_status FROM
                   rival_poly_composed_improvement_log
               WHERE subject=?""",
            (CALIBRATION_SUBJECT,),
        ).fetchall()
    assert [r["to_status"] for r in rows] == ["promoted"]
    # Decay on the post-promotion read demotes it, and the consult
    # closes with it.
    monkeypatch.setattr(
        loop, "_post_promotion_scores",
        lambda promoted_at: {
            "settled": 200, "raw_brier": 0.17,
            "calibrated_brier": 0.25, "market_brier": 0.18})
    result = loop.evaluate_once(now=datetime.now(UTC))
    assert result[CALIBRATION_SUBJECT]["status"] == "demoted"
    assert loop.calibration_promotion() is None
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT to_status FROM
                   rival_poly_composed_improvement_log
               WHERE subject=? ORDER BY id""",
            (CALIBRATION_SUBJECT,),
        ).fetchall()
    assert [r["to_status"] for r in rows] == ["promoted", "demoted"]


def test_evaluator_below_the_floor_promotes_nothing(tmp_path, monkeypatch):
    store, _challenger, _engine = _store(tmp_path)
    loop = ImprovementLoop(store)
    monkeypatch.setattr(
        loop, "_latest_fit", lambda: (7, dict(MAPPING)))
    _canned_shadow(monkeypatch, settled=50)
    result = loop.evaluate_once(now=datetime.now(UTC))
    assert result[CALIBRATION_SUBJECT]["status"] == "pending"
    assert loop.calibration_promotion() is None


# ---- the trend read -------------------------------------------------------


def test_summary_trend_and_improvement_fields(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger, entry=0.60)
    _read(store, slug=slug, probability=0.90)
    assert engine.compose_for_slug(slug) == "agree"
    _outcome(store, slug=slug, direction="UP")
    summary = engine.summary()
    window = summary["agreed_recent_window"]
    assert window["window"] == 150
    assert window["graded"] == 1
    assert window["mean_net_cents"] == pytest.approx(
        summary["agreed_after_fee_mean_net_cents"])
    # One settled call is not a trend.
    assert window["direction"] is None
    assert summary["improvement"]["calibration_promoted"] is False


# ---- the prospective split is per-row-fit -------------------------------


def test_shadow_summary_prospective_is_per_row_fit(tmp_path):
    from parlay_bot.perpetuals.polymarket_calibration import (
        CalibrationShadowRecorder,
    )
    store, _challenger, _engine = _store(tmp_path)
    recorder = CalibrationShadowRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_calibration_fits
               (model,fitted_at,trained_through,n,mapping_json)
               VALUES ('m','2026-12-10T00:00:00+00:00',
                       '2026-12-10T00:00:00+00:00',300,'{}')""")
        conn.execute(
            """INSERT INTO rival_poly_composed_calibration_fits
               (model,fitted_at,trained_through,n,mapping_json)
               VALUES ('m','2026-12-15T00:00:00+00:00',
                       '2026-12-15T00:00:00+00:00',400,'{}')""")
        fits = conn.execute(
            """SELECT id FROM rival_poly_composed_calibration_fits
               ORDER BY id"""
        ).fetchall()
        # Row 1: decided after ITS fit's window closed — prospective.
        # Row 2: decided before its (later) fit's window closed —
        # in-sample for the mapping that calibrated it, however the
        # latest fit's window would classify it.
        for i, (fit_id, decided) in enumerate([
                (fits[0]["id"], "2026-12-11T00:00:00+00:00"),
                (fits[1]["id"], "2026-12-12T00:00:00+00:00")]):
            slug = f"prospective-{i}"
            conn.execute(
                """INSERT INTO rival_poly_composed_calibration_shadow
                   (trigger_model,slug,decision,decided_at,recorded_at,
                    trigger_direction,raw_probability_up,
                    calibrated_probability_up,raw_side_probability,
                    calibrated_side_probability,fit_id)
                   VALUES ('tm',?,'agree',?,?,'UP',0.6,0.8,0.6,0.8,?)""",
                (slug, decided, decided, fit_id),
            )
            conn.execute(
                """INSERT INTO rival_polymarket_ai_outcomes
                   (slug,condition_id,direction,resolved_at,observed_at,
                    receipt_sha256,receipt_json)
                   VALUES (?,'c','UP','2026-12-16T00:00:00+00:00',
                           '2026-12-16T00:00:00+00:00','x','{}')""",
                (slug,),
            )
    summary = recorder.shadow_summary()
    assert summary["all_settled_agrees"]["settled"] == 2
    assert summary["prospective_settled_agrees"]["settled"] == 1
