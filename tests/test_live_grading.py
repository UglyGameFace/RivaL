"""Live grading view (the owner, 2026-11-24): interim, read-only grades.

The blocks must report the frozen evaluators' own counters and leg
formulas applied to accrued data — never a verdict of their own — and
each block must fail independently to read_unavailable.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import live_grading
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    hot = SQLiteHotStore(tmp_path / "grading.sqlite")
    market = PerpetualMarketStore(hot)
    market.initialize()
    ForwardAccuracyMonitor(market).initialize()
    yield hot
    hot.close()


def _settled(store, *, issued, p, baseline, up, horizon=5):
    settled = issued + timedelta(minutes=horizon)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit(
                 venue,contract,quote,asset,horizon_minutes,model_version,
                 reference_opened_at,reference_close,issued_at,target_opened_at,
                 probability_up,baseline_up,training_evaluated,settled_at,
                 outcome_up,realized_close,model_brier,baseline_brier)
               VALUES ('gate','BTC_USDT','USDT','BTC',?,?,?,100.0,?,?,?,?,100,?,?,100.0,?,?)""",
            (horizon, MODEL, issued.isoformat(), issued.isoformat(),
             settled.isoformat(), p, baseline, settled.isoformat(), up,
             (p - up) ** 2, (baseline - up) ** 2))


def test_live_model_block_grades_against_the_issuance_baseline(store):
    # Three days of rows where the model (0.7) beats the baseline (0.5).
    for day in range(3):
        for k in range(4):
            _settled(store, issued=NOW - timedelta(days=day, hours=k),
                     p=0.7, baseline=0.5, up=1)
    block = live_grading._live_model_block(store, NOW)
    week = block["last_7d"]
    assert week["settled"] == 12
    assert week["unique_target_windows"] == 12
    assert block["baseline_kind"] == "smoothed_historical_up_rate"
    assert "not a market price" in block["note"]
    assert week["delta_log_loss"] < 0
    assert week["delta_brier"] == pytest.approx(0.09 - 0.25)
    assert week["delta_log_loss_ci95"]["upper"] < 0
    assert week["accuracy"] == 1.0
    assert week["baseline_accuracy"] == 0.0
    assert set(block["per_horizon_7d"]) == {"5"}


def test_live_model_block_empty_is_zero_not_error(store):
    block = live_grading._live_model_block(store, NOW)
    assert block["last_7d"]["settled"] == 0
    assert block["last_7d"]["unique_target_windows"] == 0
    assert block["last_7d"]["delta_log_loss"] is None


def test_live_model_reports_target_clocks_separately_from_venue_rows(store):
    issued = NOW - timedelta(hours=1)
    _settled(store, issued=issued, p=0.7, baseline=0.5, up=1)
    with store.connect() as conn:
        conn.execute("""INSERT INTO perp_forward_audit
            SELECT 'okx',contract,quote,asset,horizon_minutes,model_version,
                   reference_opened_at,reference_close,issued_at,target_opened_at,
                   probability_up,baseline_up,training_evaluated,settled_at,
                   outcome_up,realized_close,model_brier,baseline_brier
            FROM perp_forward_audit WHERE venue='gate'""")
    block = live_grading._live_model_block(store, NOW)
    assert block["last_7d"]["settled"] == 2
    assert block["last_7d"]["unique_target_windows"] == 1


def test_live_model_streams_rows_and_preserves_day_weighted_intervals(store, monkeypatch):
    from contextlib import contextmanager

    # Two rows on day 1, one on day 2: the point estimate is weighted
    # by rows, while the original interval uses equally weighted days.
    for k in range(2):
        _settled(store, issued=NOW - timedelta(days=1, hours=k),
                 p=0.7, baseline=0.5, up=1)
    _settled(store, issued=NOW - timedelta(days=2),
             p=0.5, baseline=0.5, up=1)
    connect = store.connect

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchall(self):
            raise AssertionError("live grading must not materialize the full window")

        def fetchmany(self, size):
            assert size <= 2000
            # Force multiple chunks even for this small fixture.
            return self.cursor.fetchmany(1)

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params):
            return Cursor(self.conn.execute(sql, params))

    @contextmanager
    def streamed_connection():
        with connect() as conn:
            yield Connection(conn)

    monkeypatch.setattr(store, "connect", streamed_connection)
    grade = live_grading._live_model_block(store, NOW)["last_7d"]
    assert grade["settled"] == 3
    assert grade["delta_brier"] == pytest.approx(-0.106667)
    assert grade["delta_brier_ci95"] == {
        "lower": -0.2368, "upper": 0.0768, "days": 2}


def _fv_report(delta_brier):
    score = {
        "observations": 100, "windows": 90,
        "delta_log_loss": -0.01,
        "delta_log_loss_ci95": {"lower": -0.02, "upper": -0.001, "days": 5},
        "delta_brier": delta_brier,
        "delta_brier_ci95": {"lower": -0.004, "upper": -0.0005, "days": 5},
        "chronological_halves": {
            "first_delta_log_loss": -0.012, "second_delta_log_loss": -0.008,
            "first_call_mean_net": 0.01, "second_call_mean_net": 0.02,
            "first_n": 50, "second_n": 50},
        "calls": {"n": 30, "mean_net": 0.015, "win_rate": 0.6,
                  "breakeven_win_rate": 0.55},
        "trigger_rate": 0.3, "near_strike_share": 0.1,
    }
    venue_block = {
        "status": "ACCRUAL", "verdict": None,
        "floors": {
            "recording_days": {"have": 5, "need": 7},
            "evaluated_windows": {"have": 90, "need": 2500},
            "triggered_calls": {"have": 30, "need": 250},
            "extension_used": False},
        "primary": score,
        "per_asset": {"BTC": score},
        "coverage": {"windows_seen": 95, "window_exclusions": {},
                     "observation_exclusions": {}},
    }
    return {"venues": {"polymarket": venue_block}}


def test_fair_value_block_shows_frozen_and_corrected_brier_rulers():
    # -0.0028 beats the corrected ruler (CI entirely < 0) but not the
    # frozen -0.005 bar: the two leg states must differ, honestly.
    block = live_grading._fair_value_block("polymarket", _fv_report(-0.0028))
    assert block["status"] == "ACCRUAL" and block["verdict"] is None
    assert block["legs"]["paired_brier_frozen"]["passing_now"] is False
    assert block["legs"]["paired_brier_corrected"]["passing_now"] is True
    assert block["legs"]["paired_log_loss"]["passing_now"] is True
    assert block["floors"]["triggered_calls"] == {"have": 30, "need": 250}
    assert block["per_asset"]["BTC"]["calls"] == 30


def test_convergence_block_reports_floors_and_interim_legs():
    report = {
        "status": "ACCRUAL", "verdict": None,
        "coverage": {"windows_seen": 500, "trigger_windows": 41,
                     "trigger_distinct_days": 4, "exclusions": {},
                     "fee_verified_rate": 1.0},
        "cuts": {
            "pooled": {"n": 41, "distinct_days": 4,
                       "mean_net_per_contract": -0.01,
                       "win_rate": 0.4, "day_block_interval": None,
                       "chronological_halves": {
                           "first_mean": 0.02, "second_mean": -0.04,
                           "first_n": 20, "second_n": 21}},
            "per_asset": {"BTC": {"n": 41, "mean_net_per_contract": -0.01}},
        },
    }
    block = live_grading._convergence_block(report, NOW)
    assert block["floors"]["trigger_windows"] == {"have": 41, "need": 300}
    assert block["legs"]["mean_net"]["passing_now"] is False
    assert block["legs"]["both_halves_net"]["passing_now"] is False
    assert block["days_to_deadline"] > 0
    assert "fee" in block["note"]


def test_read_live_grading_degrades_per_block_on_an_empty_store(store):
    section = live_grading.read_live_grading(store, NOW)
    assert section["schema"] == "rival-live-grading-v1"
    ids = [t["id"] for t in section["tests"]]
    assert "convergence" in ids and "n3" in ids
    n3 = next(t for t in section["tests"] if t["id"] == "n3")
    assert n3["status"] == "external_recorder"
    assert n3["live_counters"] is None
    assert section["live_model"]["last_7d"]["settled"] == 0


def test_candidates_block_names_blockers(store):
    from parlay_bot.perpetuals import replay_generation as gen

    at = "2026-11-20T17:00:00+00:00"
    gen.record_results(store, [
        {"candidate_id": "llm-mask-btc-trend", "screen": "G-D",
         "factory": "lab", "display": "AI-suggested mask · BTC",
         "status": "NOT_MEASURABLE", "verdict": None, "graded_rows": 0,
         "calls": 0, "days": 0, "evaluated_at": at,
         "detail": {"cause": "exchange_features_not_recorded"}},
        {"candidate_id": "gen-book-all", "screen": "G-A",
         "factory": "lab", "display": "Book model · all book signals",
         "status": "EVALUATED", "verdict": "KILL", "graded_rows": 2100,
         "calls": 2000, "days": 14, "evaluated_at": at, "detail": {}},
    ])
    block = live_grading.read_live_grading(store, NOW)["candidates"]
    assert block["status"] == "recorded"
    assert block["snapshot_at"] == at
    # evaluated counts every EVALUATED row, including the killed one:
    # the headline must agree with the list printed under it.
    assert block["counts"] == {"total": 2, "passed": 0, "killed": 1,
                               "not_measurable": 1, "data_blocked": 0,
                               "evaluated": 1}
    by_id = {c["id"]: c for c in block["candidates"]}
    assert "G-D grader" in by_id["llm-mask-btc-trend"]["blocker"]
    # The killed candidate is decided: it leaves the active table for
    # the stopped/archive record, grading detail intact (audit B2).
    assert "gen-book-all" not in by_id
    stopped = {c["id"]: c for c in block["stopped_candidates"]}
    assert stopped["gen-book-all"]["blocker"] is None
    assert stopped["gen-book-all"]["verdict"] == "KILL"


def test_read_live_grading_loads_fair_value_windows_once(store, monkeypatch):
    """The receipt reads live grading inside a 110s console budget:
    the fair-value loader must run once for the whole section."""
    from parlay_bot.perpetuals import fair_value_evaluation

    calls = []

    def counting_load(store_):
        calls.append(1)
        return []

    monkeypatch.setattr(
        fair_value_evaluation, "load_windows", counting_load)
    section = live_grading.read_live_grading(store, NOW)
    assert len(calls) == 1
    degraded = {(t.get("kind"), t.get("status")) for t in section["tests"]}
    assert ("fair_value", "read_unavailable") not in degraded


# ---------------------------------------------------------------------------
# Container memory (2026-12-01): the receipt process shares the bot's
# container cap and this section is its peak (~1,060 MB RSS measured
# against the bot's ~490 MB). The convergence and fair-value window
# sets must never coexist: convergence is loaded, judged and released
# before the fair-value load begins. The published section — block
# order, completed routing, per-block degradation — is unchanged.
# ---------------------------------------------------------------------------


def test_read_live_grading_releases_convergence_before_fair_value_load(
        store, monkeypatch):
    from parlay_bot.perpetuals import (
        convergence_evaluation,
        fair_value_evaluation,
    )

    events = []

    def conv_load(store_):
        events.append("conv_load")
        return []

    def fv_load(store_):
        events.append("fv_load")
        return []

    monkeypatch.setattr(convergence_evaluation, "load_windows", conv_load)
    monkeypatch.setattr(fair_value_evaluation, "load_windows", fv_load)
    monkeypatch.setattr(
        live_grading, "_release_memory", lambda: events.append("release"))
    section = live_grading.read_live_grading(store, NOW)
    assert events[0] == "conv_load"
    assert events.index("release") < events.index("fv_load")
    assert events.count("release") >= 2
    kinds = [t.get("kind") for t in section["tests"]]
    assert kinds.index("convergence") > max(
        i for i, kind in enumerate(kinds) if kind == "fair_value")
    assert kinds[-1] == "n3"


def test_read_live_grading_completed_routing_order(store, monkeypatch):
    """Verdict-finished blocks keep their original completed order —
    fair-value completions in venue order — even though convergence
    is computed before them."""
    from parlay_bot.perpetuals import (
        convergence_evaluation,
        fair_value_evaluation,
    )

    monkeypatch.setattr(convergence_evaluation, "load_windows", lambda s: [])
    monkeypatch.setattr(fair_value_evaluation, "load_windows", lambda s: [])
    monkeypatch.setattr(
        fair_value_evaluation, "evaluate_fair_value", lambda w, now: {})
    monkeypatch.setattr(
        live_grading, "_fair_value_block",
        lambda venue, fv: {"id": f"fv-{venue}", "kind": "fair_value",
                           "status": "EVALUATED", "verdict": "KILL"})
    section = live_grading.read_live_grading(store, NOW)
    expected = [f"fv-{venue}" for venue in fair_value_evaluation.VENUES]
    assert [b["id"] for b in section["completed_tests"]] == expected
    assert [t.get("kind") for t in section["tests"]] == ["convergence", "n3"]


def test_read_live_grading_convergence_failure_keeps_its_slot(
        store, monkeypatch):
    """A failed convergence load degrades in place; the fair-value
    blocks still grade from their own load."""
    from parlay_bot.perpetuals import (
        convergence_evaluation,
        fair_value_evaluation,
    )

    def boom(store_):
        raise RuntimeError("convergence load failed")

    monkeypatch.setattr(convergence_evaluation, "load_windows", boom)
    monkeypatch.setattr(fair_value_evaluation, "load_windows", lambda s: [])
    section = live_grading.read_live_grading(store, NOW)
    kinds = [t.get("kind") for t in section["tests"]]
    conv = section["tests"][kinds.index("convergence")]
    assert conv["status"] == "read_unavailable"
    degraded = {(t.get("kind"), t.get("status")) for t in section["tests"]}
    assert ("fair_value", "read_unavailable") not in degraded
