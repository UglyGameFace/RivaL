"""Second-generation stock challenger (shadow only, 2026-12-30).

Built from the Phase 1 measurements over the lane's first 21
trading days (PHASE1-FINDINGS.md): the market price is the base,
the baseline gap is a real signal only at ~quarter strength and
only in the 13:00 window, prices lean slightly "yes", and no
>10-point disagreement bucket in either earlier model ever
added value. Pinned here: at zero samples the issued
probability IS the market price; the gap feature splits by
window; the deviation cap binds a learned tail; fallback rows
never issue; post-close mirrors are refused; learning is
exactly-once with an audit row per scope; pushes never teach;
the kill switch trips on a collapsed shadow score; and the
gate reads v2 under the unchanged floors.
"""
import json
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from parlay_bot.perpetuals.stock_gate import StockGate, render_learner2_lines
from parlay_bot.perpetuals.stock_learner_v2 import (
    DEVIATION_CAP,
    FEATURE_NAMES_V2,
    StockLearnerV2,
    apply_deviation_cap,
    build_features_v2,
    feature_vector_v2,
    initial_weights_v2,
    sgd_update_v2,
)
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 1)
T0935 = datetime(2026, 12, 1, 9, 35, tzinfo=ET).astimezone(UTC)
T1000 = datetime(2026, 12, 1, 10, 0, tzinfo=ET).astimezone(UTC)
T1300 = datetime(2026, 12, 1, 13, 0, tzinfo=ET).astimezone(UTC)
T2200 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
KALSHI_SPEC = {s.series_ticker: s for s in KALSHI_SERIES}
AM = "2026-12-01T10:00"
PM = "2026-12-01T13:00"


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _kalshi_market():
    return {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "title": "Will the S&P 500 be above 7344.45 on Dec 1, 2026?",
        "strike_type": "greater", "floor_strike": 7344.45,
        "cap_strike": None,
        "yes_bid_dollars": "0.8000", "yes_ask_dollars": "0.9000",
        "no_bid_dollars": "0.0300", "no_ask_dollars": "0.1000",
        "last_price_dollars": "0.9300",
        "open_time": "2026-12-01T01:00:00Z",
        "close_time": "2026-12-01T21:00:00Z",
        "rules_primary": "If the end-of-day price is above, resolves Yes.",
        "rules_secondary": "The target is the prior week's close.",
    }


def _seed_market(store):
    recorder = StockThresholdsRecorder(store)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    recorder.record_rows([row], snapshot_at=T0935)
    return recorder


def _seed_baseline_call(store, *, window=AM, market_yes=0.85,
                        baseline_yes=0.99,
                        reference_kind="venue_strike"):
    """Insert one baseline call row directly (market_key 1)."""
    from parlay_bot.perpetuals.stock_calls import StockCalls

    StockCalls(store).initialize()
    features = {"reference_kind": reference_kind,
                "sigma_daily": 0.01, "hours_to_close": 6.0,
                "window": window}
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_calls (market_key, model,"
            " issued_at, issued_window, direction, probability_yes,"
            " probability, market_yes_at_issue, price_kind,"
            " strike_used, underlying_level, features_json,"
            " features_sha256) VALUES (1, 'stock-baseline-v1', ?, ?,"
            " ?, ?, ?, ?, 'mid', 7344.45, 7600.0, ?, 'x')",
            ("2026-12-01T15:00:00+00:00", window,
             "yes" if baseline_yes >= 0.5 else "no", baseline_yes,
             baseline_yes if baseline_yes >= 0.5 else 1 - baseline_yes,
             market_yes, json.dumps(features)))
        row = conn.execute(
            "SELECT call_id FROM rival_stock_calls"
            " ORDER BY call_id DESC LIMIT 1").fetchone()
    return dict(row)["call_id"]


def _grade(store, call_id, outcome_value):
    from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler

    StockOutcomeSettler(store).initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_grades (call_id, market_key,"
            " graded_at, venue_result, outcome, outcome_value,"
            " brier_model, brier_market, edge_vs_market)"
            " VALUES (?, 1, '2026-12-01T21:05:00+00:00', ?, ?, ?,"
            " 0.1, 0.1, 0.0)",
            (call_id, "yes" if outcome_value == 1.0 else "no",
             "win" if outcome_value == 1.0 else "loss", outcome_value))


# -- pure pieces ---------------------------------------------------------------


def test_initial_weights_reproduce_market_price():
    from parlay_bot.perpetuals.stock_learner_v2 import _sigmoid

    weights = initial_weights_v2()
    assert len(weights) == len(FEATURE_NAMES_V2)
    for window in (AM, PM):
        features = build_features_v2(
            market_yes=0.85, baseline_yes=0.40, window_label=window)
        raw = _sigmoid(sum(
            w * x for w, x in zip(
                weights, feature_vector_v2(features), strict=True)))
        assert raw == pytest.approx(0.85, abs=1e-9)


def test_gap_feature_splits_by_window():
    am = build_features_v2(market_yes=0.50, baseline_yes=0.75,
                           window_label=AM)
    pm = build_features_v2(market_yes=0.50, baseline_yes=0.75,
                           window_label=PM)
    assert am["gap_am"] == pytest.approx(1.0)
    assert am["gap_pm"] == 0.0
    assert pm["gap_am"] == 0.0
    assert pm["gap_pm"] == pytest.approx(1.0)


def test_deviation_cap_bounds_both_sides():
    assert apply_deviation_cap(0.99, 0.60) == pytest.approx(
        0.60 + DEVIATION_CAP)
    assert apply_deviation_cap(0.01, 0.60) == pytest.approx(
        0.60 - DEVIATION_CAP)
    assert apply_deviation_cap(0.65, 0.60) == pytest.approx(0.65)
    # The [0.01, 0.99] bound still applies inside the cap.
    assert apply_deviation_cap(0.999, 0.995) == pytest.approx(0.99)


def test_sgd_moves_only_the_active_window_gap():
    weights = initial_weights_v2()
    pm = build_features_v2(market_yes=0.50, baseline_yes=0.75,
                           window_label=PM)
    after, _lr = sgd_update_v2(
        weights, feature_vector_v2(pm), raw_prob=0.5, outcome=1.0,
        n_updates=0)
    idx = {n: i for i, n in enumerate(FEATURE_NAMES_V2)}
    assert after[idx["gap_pm"]] > weights[idx["gap_pm"]]
    assert after[idx["gap_am"]] == weights[idx["gap_am"]]


# -- issuance --------------------------------------------------------------------


async def test_issue_at_zero_samples_equals_market(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    _seed_baseline_call(store, market_yes=0.85, baseline_yes=0.99)
    learner = StockLearnerV2(store)
    receipt = await learner.issue_shadow(now=T1000, window_label=AM)
    assert receipt["issued"] == 1
    calls = learner.calls()
    assert len(calls) == 1
    assert calls[0]["probability_yes"] == pytest.approx(0.85)
    assert calls[0]["venue"] == "kalshi"
    assert calls[0]["underlying"] == "SPX"


async def test_issue_refuses_fallback_reference(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    _seed_baseline_call(store, reference_kind="session_first_stamp")
    learner = StockLearnerV2(store)
    receipt = await learner.issue_shadow(now=T1000, window_label=AM)
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == [
        "fallback_reference_excluded"]
    assert learner.calls() == []


async def test_issue_refuses_after_close(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    _seed_baseline_call(store)
    learner = StockLearnerV2(store)
    receipt = await learner.issue_shadow(now=T2200, window_label=AM)
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_closed"]


async def test_cap_binds_a_learned_tail(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    _seed_baseline_call(store, window=PM, market_yes=0.50,
                        baseline_yes=0.99)
    learner = StockLearnerV2(store)
    learner.initialize()
    # A scope that has (hypothetically) learned to trust the gap
    # completely, with enough samples that blending no longer
    # shrinks it: the cap must still hold the issued probability
    # within +/-0.10 of the market.
    weights = initial_weights_v2()
    weights[FEATURE_NAMES_V2.index("gap_pm")] = 6.0
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_learner2_state (scope,"
            " weights_json, n_updates, disabled, updated_at) VALUES"
            " ('kalshi:SPX', ?, 100000, 0, '2026-12-01T00:00:00+00:00')",
            (json.dumps(weights),))
    receipt = await learner.issue_shadow(now=T1300, window_label=PM)
    assert receipt["issued"] == 1
    call = learner.calls()[0]
    assert call["raw_probability_yes"] > 0.90
    assert call["probability_yes"] == pytest.approx(0.60)


# -- learning ----------------------------------------------------------------------


async def test_learn_updates_exactly_once_with_audit(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    call_id = _seed_baseline_call(store, window=PM, market_yes=0.50,
                                  baseline_yes=0.75)
    learner = StockLearnerV2(store)
    await learner.issue_shadow(now=T1300, window_label=PM)
    _grade(store, call_id, 1.0)
    receipt = learner.learn(now=T2200)
    assert receipt["updated_calls"] == 1
    assert receipt["scope_updates"] == 2
    states = {s["scope"]: s for s in learner.states()}
    assert states["kalshi:SPX"]["n_updates"] == 1
    assert states["kalshi:ALL"]["n_updates"] == 1
    with store.connect() as conn:
        audits = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_stock_learner2_updates"
        ).fetchone()
    assert dict(audits)["n"] == 2
    # The afternoon gap weight moved up after a win the gap
    # pointed at; the morning weight is untouched.
    weights = json.loads(states["kalshi:SPX"]["weights_json"])
    idx = {n: i for i, n in enumerate(FEATURE_NAMES_V2)}
    assert weights[idx["gap_pm"]] > 0
    assert weights[idx["gap_am"]] == 0
    # Exactly once: a second pass consumes nothing.
    again = learner.learn(now=T2200)
    assert again["updated_calls"] == 0
    assert again["scope_updates"] == 0


async def test_push_never_teaches(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    call_id = _seed_baseline_call(store)
    learner = StockLearnerV2(store)
    await learner.issue_shadow(now=T1000, window_label=AM)
    _grade(store, call_id, 0.5)
    receipt = learner.learn(now=T2200)
    assert receipt["updated_calls"] == 0
    assert learner.calls()[0]["outcome_value"] is None


async def test_kill_switch_trips_on_collapse(tmp_path):
    from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler

    store = _store(tmp_path)
    _seed_market(store)
    StockOutcomeSettler(store).initialize()
    learner = StockLearnerV2(store)
    learner.initialize()
    with store.connect() as conn:
        for i in range(30):
            conn.execute(
                "INSERT INTO rival_stock_learner2_calls"
                " (baseline_call_id, market_key, venue, underlying,"
                " family, issued_at, issued_window, direction,"
                " probability_yes, raw_probability_yes,"
                " market_yes_at_issue, baseline_probability_yes,"
                " features_json, outcome_value, graded_at,"
                " brier_learner, brier_market) VALUES (?, 1,"
                " 'kalshi', 'SPX', 'dud', '2026-12-01T15:00:00+00:00',"
                " ?, 'yes', 0.9, 0.9, 0.5, 0.5, '{}', 0.0,"
                " '2026-12-01T21:05:00+00:00', 0.81, 0.25)",
                (9000 + i, AM))
    receipt = learner.learn(now=T2200)
    assert receipt["killed"] is True
    receipt = await learner.issue_shadow(now=T1000, window_label=AM)
    assert receipt.get("disabled") is True
    assert receipt["issued"] == 0


# -- gate ----------------------------------------------------------------------------


async def test_gate_reads_v2_under_unchanged_floors(tmp_path):
    store = _store(tmp_path)
    _seed_market(store)
    call_id = _seed_baseline_call(store, window=PM, market_yes=0.50,
                                  baseline_yes=0.75)
    learner = StockLearnerV2(store)
    await learner.issue_shadow(now=T1300, window_label=PM)
    _grade(store, call_id, 1.0)
    learner.learn(now=T2200)
    summary = StockGate(store).learner2_summary()
    scope = summary["scopes"]["kalshi:dud"]
    assert scope["settled"] == 1
    assert scope["trading_days"] == 1
    assert scope["verdict"] == "collecting"
    assert scope["legs"]["floors"] is False
    lines = render_learner2_lines(summary)
    assert len(lines) == 1
    assert "learner v2" in lines[0]
