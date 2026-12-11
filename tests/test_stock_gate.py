"""Stock gate evaluation (lane slice 2, 2026-12-01).

Evaluation only: the gate reads settled decisive grades per
(venue, family), applies the 150-call / 21-trading-day floors plus
coverage, superiority, after-cost and calibration legs, and reports
``would_promote`` -- it writes nothing and promotes nothing. Kalshi's
after-cost leg is 'unknown' (no stored fee rate) and neither blocks
nor passes.
"""
import pytest

from parlay_bot.perpetuals.stock_gate import StockGate, render_lines
from parlay_bot.perpetuals.stock_thresholds import StockThresholdsRecorder
from parlay_bot.storage.hot import SQLiteHotStore


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _seed_scope(store, *, venue="polymarket", family="dud", days=21,
                per_day=8, edge=0.02, after=0.01, probability=0.95,
                win_share=1.0, grade_share=1.0):
    """Insert markets/calls/grades for one scope; returns issued count."""
    recorder = StockThresholdsRecorder(store)
    recorder.initialize()
    gate = StockGate(store)
    gate.initialize()
    issued = 0
    with store.connect() as conn:
        for day_index in range(days):
            day = 2 + day_index  # Nov 2.. onward, all distinct ET dates
            close_at = f"2026-11-{day:02d}T21:00:00+00:00"
            conn.execute(
                "INSERT INTO rival_stock_markets (venue, market_id,"
                " event_id, series, underlying, family, strike_type,"
                " strike_low, strike_high, open_at, close_at,"
                " settlement_source, tie_rule, fee_rate,"
                " fee_schedule_json, title, rules_primary,"
                " rules_secondary, rules_sha256, discovered_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (venue, f"{venue}-{day_index}", None, "series", "SPX",
                 family, None, None, None, None, close_at,
                 "venue_published_result", "fifty_fifty",
                 0.05 if venue == "polymarket" else None, None, None,
                 None, None, None, "2026-11-01T00:00:00+00:00"))
            market_key = conn.execute(
                "SELECT market_key FROM rival_stock_markets WHERE "
                "venue=? AND market_id=?",
                (venue, f"{venue}-{day_index}")).fetchone()["market_key"]
            for i in range(per_day):
                issued += 1
                conn.execute(
                    "INSERT INTO rival_stock_calls (market_key, model,"
                    " issued_at, issued_window, direction,"
                    " probability_yes, probability, market_yes_at_issue,"
                    " price_kind) VALUES (?,?,?,?,?,?,?,?,?)",
                    (market_key, "stock-baseline-v1",
                     f"2026-11-{day:02d}T15:00:00+00:00",
                     f"2026-11-{day:02d}T10:{i:02d}", "yes", probability,
                     probability, 0.5, "mid"))
                call_id = conn.execute(
                    "SELECT MAX(call_id) AS c FROM rival_stock_calls"
                ).fetchone()["c"]
                should_grade = grade_share >= 1.0 or issued <= (
                    days * per_day * grade_share)
                if not should_grade:
                    continue
                win = (i / per_day) < win_share
                conn.execute(
                    "INSERT INTO rival_stock_grades (call_id, market_key,"
                    " graded_at, venue_result, outcome, outcome_value,"
                    " brier_model, brier_market, edge_vs_market,"
                    " fee_rate_used, fee_at_issue, after_cost_edge,"
                    " settlement_disputed) VALUES (?,?,?,?,?,?,?,?,?,?,"
                    "?,?,?)",
                    (call_id, market_key, "2026-12-01T00:00:00+00:00",
                     "yes" if win else "no", "win" if win else "loss",
                     1.0 if win else 0.0, 0.1, 0.1 + edge, edge,
                     0.05 if after is not None else None, None, after, 0))
    return issued


def _scope(store, key="polymarket:dud"):
    return StockGate(store).summary()["scopes"][key]


def test_empty_gate_is_collecting(tmp_path):
    summary = StockGate(_store(tmp_path)).summary()
    assert summary == {"scopes": {}}
    assert render_lines(summary) == []


def test_floors_not_met_is_collecting(tmp_path):
    store = _store(tmp_path)
    _seed_scope(store, days=3, per_day=8)  # 24 settled, 3 days
    scope = _scope(store)
    assert scope["settled"] == 24
    assert scope["verdict"] == "collecting"
    assert scope["would_promote"] is False
    assert scope["legs"]["floors"] is False
    assert scope["legs"]["coverage"] is None  # legs not evaluated yet


def test_full_floors_positive_edge_would_promote(tmp_path):
    store = _store(tmp_path)
    issued = _seed_scope(store)  # 21 days x 8 = 168 settled
    assert issued == 168
    scope = _scope(store)
    assert scope["settled"] == 168 and scope["trading_days"] == 21
    assert scope["coverage"] == 1.0
    assert scope["mean_edge_vs_market"] == pytest.approx(0.02)
    assert scope["mean_after_cost_edge"] == pytest.approx(0.01)
    assert scope["after_cost_status"] == "known"
    assert scope["calibration_gap"] == pytest.approx(0.05)
    assert scope["verdict"] == "would_promote"
    assert scope["would_promote"] is True
    lines = render_lines(StockGate(store).summary())
    assert len(lines) == 1 and "would_promote" in lines[0]
    assert "no promotion effect" in lines[0]


def test_negative_edge_would_not_promote(tmp_path):
    store = _store(tmp_path)
    _seed_scope(store, edge=-0.02, after=-0.03)
    scope = _scope(store)
    assert scope["legs"]["superiority"] is False
    assert scope["verdict"] == "would_not_promote"
    assert scope["would_promote"] is False


def test_kalshi_after_cost_unknown_neither_blocks_nor_passes(tmp_path):
    store = _store(tmp_path)
    _seed_scope(store, venue="kalshi", after=None)
    scope = _scope(store, "kalshi:dud")
    assert scope["after_cost_status"] == "unknown"
    assert scope["mean_after_cost_edge"] is None
    assert scope["legs"]["after_cost"] == "unknown"
    # All other legs pass, so the verdict is reached without the
    # unknown leg -- it did not block. (And it cannot pass a scope on
    # its own: with a negative edge the same scope fails, below.)
    assert scope["would_promote"] is True

    store2 = _store(tmp_path / "second")
    _seed_scope(store2, venue="kalshi", after=None, edge=-0.01)
    scope2 = _scope(store2, "kalshi:dud")
    assert scope2["after_cost_status"] == "unknown"
    assert scope2["would_promote"] is False


def test_low_coverage_blocks(tmp_path):
    store = _store(tmp_path)
    # 168 issued over 21 days but only ~60% graded decisive.
    _seed_scope(store, grade_share=0.6)
    scope = _scope(store)
    assert scope["settled"] >= 100
    if scope["settled"] >= 150:
        assert scope["legs"]["coverage"] is False
        assert scope["would_promote"] is False
    else:
        # Coverage shortfall also starves the settled floor here.
        assert scope["verdict"] == "collecting"


def test_pushes_do_not_count_as_settled(tmp_path):
    store = _store(tmp_path)
    _seed_scope(store, days=2, per_day=2)
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_stock_grades SET outcome='push_fifty_fifty',"
            " outcome_value=0.5, venue_result='50-50'")
    scope = _scope(store)
    assert scope["settled"] == 0
    assert scope["pushes"] == 4
    assert scope["verdict"] == "collecting"


def _seed_learner_scope(store, *, venue="polymarket", family="dud",
                        days=21, per_day=8, edge=0.02, probability=0.95,
                        win_share=1.0, id_offset=0):
    """Markets + learner shadow calls for one scope; returns issued.

    Mirrors ``_seed_scope`` but writes learner calls (graded by
    their stored outcome/Brier columns) instead of baseline calls
    and grades. The learner edge per call is brier_market -
    brier_learner, the same definition as the baseline's grades.
    """
    from parlay_bot.perpetuals.stock_learner import StockLearner

    recorder = StockThresholdsRecorder(store)
    recorder.initialize()
    StockLearner(store).initialize()
    issued = 0
    with store.connect() as conn:
        for day_index in range(days):
            day = 2 + day_index
            close_at = f"2026-11-{day:02d}T21:00:00+00:00"
            conn.execute(
                "INSERT INTO rival_stock_markets (venue, market_id,"
                " event_id, series, underlying, family, strike_type,"
                " strike_low, strike_high, open_at, close_at,"
                " settlement_source, tie_rule, fee_rate,"
                " fee_schedule_json, title, rules_primary,"
                " rules_secondary, rules_sha256, discovered_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (venue, f"{venue}-L{day_index}", None, "series", "SPX",
                 family, None, None, None, None, close_at,
                 "venue_published_result", "fifty_fifty", None, None,
                 None, None, None, None,
                 "2026-11-01T00:00:00+00:00"))
            market_key = conn.execute(
                "SELECT market_key FROM rival_stock_markets WHERE "
                "venue=? AND market_id=?",
                (venue, f"{venue}-L{day_index}")).fetchone()["market_key"]
            for i in range(per_day):
                issued += 1
                win = (i / per_day) < win_share
                conn.execute(
                    "INSERT INTO rival_stock_learner_calls"
                    " (baseline_call_id, market_key, venue, underlying,"
                    " family, issued_at, issued_window, direction,"
                    " probability_yes, raw_probability_yes,"
                    " market_yes_at_issue, baseline_probability_yes,"
                    " features_json, features_sha256, outcome_value,"
                    " graded_at, brier_learner, brier_market) VALUES"
                    " (?, ?, ?, 'SPX', ?, ?, '10:00', 'yes', ?, ?,"
                    " 0.5, 0.6, '{}', 'x', ?, ?, 0.1, ?)",
                    (500000 + id_offset + issued, market_key, venue,
                     family, f"2026-11-{day:02d}T15:00:00+00:00",
                     probability, probability,
                     1.0 if win else 0.0,
                     "2026-12-01T00:00:00+00:00", 0.1 + edge))
    return issued


def _learner_scope(store, key="polymarket:dud"):
    return StockGate(store).learner_summary()["scopes"][key]


def test_learner_gate_empty_is_no_scopes(tmp_path):
    assert StockGate(_store(tmp_path)).learner_summary() == {"scopes": {}}


def test_learner_gate_below_floors_is_collecting(tmp_path):
    store = _store(tmp_path)
    _seed_learner_scope(store, days=3, per_day=8)  # 24 settled, 3 days
    scope = _learner_scope(store)
    assert scope["settled"] == 24
    assert scope["trading_days"] == 3
    assert scope["mean_edge_vs_market"] == pytest.approx(0.02)
    # The learner stores no fee data: unknown, like Kalshi baseline.
    assert scope["after_cost_status"] == "unknown"
    assert scope["verdict"] == "collecting"
    assert scope["would_promote"] is False
    assert scope["legs"]["floors"] is False


def test_learner_gate_full_floors_positive_edge_would_promote(tmp_path):
    store = _store(tmp_path)
    issued = _seed_learner_scope(store)  # 21 days x 8 = 168 settled
    assert issued == 168
    scope = _learner_scope(store)
    assert scope["settled"] == 168 and scope["trading_days"] == 21
    assert scope["coverage"] == 1.0
    assert scope["calibration_gap"] == pytest.approx(0.05)
    assert scope["legs"]["after_cost"] == "unknown"
    assert scope["verdict"] == "would_promote"
    assert scope["would_promote"] is True
    from parlay_bot.perpetuals.stock_gate import render_learner_lines
    lines = render_learner_lines(StockGate(store).learner_summary())
    assert len(lines) == 1 and "(learner)" in lines[0]
    assert "no promotion effect" in lines[0]


def test_learner_gate_negative_edge_would_not_promote(tmp_path):
    store = _store(tmp_path)
    _seed_learner_scope(store, edge=-0.02)
    scope = _learner_scope(store)
    assert scope["legs"]["superiority"] is False
    assert scope["verdict"] == "would_not_promote"
    assert scope["would_promote"] is False


def test_learner_gate_pushes_and_ungraded_do_not_settle(tmp_path):
    store = _store(tmp_path)
    _seed_learner_scope(store, days=2, per_day=2)
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_stock_learner_calls SET outcome_value=0.5"
            " WHERE call_id IN (SELECT call_id FROM"
            " rival_stock_learner_calls LIMIT 2)")
        conn.execute(
            "UPDATE rival_stock_learner_calls SET outcome_value=NULL,"
            " brier_learner=NULL, brier_market=NULL WHERE call_id IN"
            " (SELECT call_id FROM rival_stock_learner_calls"
            " ORDER BY call_id DESC LIMIT 1)")
    scope = _learner_scope(store)
    assert scope["issued"] == 4
    assert scope["pushes"] == 2
    assert scope["settled"] == 1
    assert scope["verdict"] == "collecting"


def test_learner_gate_no_direction_wins_on_zero_outcome(tmp_path):
    store = _store(tmp_path)
    _seed_learner_scope(store, days=1, per_day=2, probability=0.9)
    with store.connect() as conn:
        # Both calls said "no" with probability_yes 0.1 and the
        # outcome was 0.0 (down): both are wins, and the called
        # probability is 0.9, not 0.1.
        conn.execute(
            "UPDATE rival_stock_learner_calls SET direction='no',"
            " probability_yes=0.1, outcome_value=0.0")
    scope = _learner_scope(store)
    assert scope["settled"] == 2
    assert scope["win_rate"] == 1.0
    assert scope["mean_probability"] == pytest.approx(0.9)


def test_learner_gate_writes_no_grades(tmp_path):
    store = _store(tmp_path)
    _seed_learner_scope(store, days=2, per_day=2)
    StockGate(store).learner_summary()
    with store.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM rival_stock_grades"
        ).fetchone()["c"]
    assert count == 0


def test_gate_writes_nothing(tmp_path):
    store = _store(tmp_path)
    _seed_scope(store, days=2, per_day=2)
    gate = StockGate(store)
    before = gate._rows()
    gate.summary()
    render_lines(gate.summary())
    assert gate._rows() == before
    with store.connect() as conn:
        tables = {dict(r)["name"]
                  for r in conn.execute(
                      "SELECT name FROM sqlite_master WHERE type='table'"
                  ).fetchall()}
    # No promotion table of any kind was created by evaluating.
    assert not any("promotion" in name for name in tables)
