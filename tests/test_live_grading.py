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
    the fair-value and late-window blocks judge the same window set,
    so the fair-value loader must run once, not once per block."""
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
    assert ("late_window", "read_unavailable") not in degraded


def test_read_live_grading_late_block_retries_a_failed_shared_load(
        store, monkeypatch):
    """Independent degradation is preserved: when the shared load
    fails, the fair-value block degrades and the late-window block
    still attempts its own load rather than inheriting the failure."""
    from parlay_bot.perpetuals import fair_value_evaluation

    calls = []

    def flaky_load(store_):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient load failure")
        return []

    monkeypatch.setattr(fair_value_evaluation, "load_windows", flaky_load)
    section = live_grading.read_live_grading(store, NOW)
    assert len(calls) == 2
    degraded = {(t.get("kind"), t.get("status")) for t in section["tests"]}
    assert ("fair_value", "read_unavailable") in degraded
    assert ("late_window", "read_unavailable") not in degraded


# ---------------------------------------------------------------------------
# Calls feed (2026-12-01): the late-window block carries its newest calls
# with the target line each window settles against. Graded rows are the
# frozen evaluator's own observations; the frozen math is untouched.
# ---------------------------------------------------------------------------

LATE_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _pm_series(anchor):
    import math as _math

    start = anchor - timedelta(hours=2)
    ticks, price, sign = [], 100.0, 1
    at = start
    end = anchor + timedelta(hours=26)
    step = _math.sqrt(5) * 0.001
    while at <= end:
        ticks.append((at, price))
        price *= _math.exp(sign * step)
        sign = -sign
        at += timedelta(seconds=5)
    return ticks


def _pm_window(ticks, *, open_at, label=1):
    import math as _math
    from statistics import NormalDist

    from parlay_bot.perpetuals.fair_value_evaluation import (
        projected_settlement_average,
        trailing_sigma,
    )

    at = open_at + timedelta(seconds=300)
    mu, level = projected_settlement_average(ticks, window_open=open_at, at=at)
    sigma = trailing_sigma(ticks, at=at)
    strike = mu - NormalDist().inv_cdf(0.85) * level * sigma * _math.sqrt(560.0)
    snaps = [{
        "source_at": (open_at + timedelta(seconds=off)).isoformat(),
        "avg_bid": 0.58, "avg_ask": 0.62,
        "fee_rate": 0.0, "book_sha256": "x" * 64,
    } for off in (300, 600, 840)]
    return {
        "venue": "polymarket", "asset": "BTC",
        "contract_id": f"btc-updown-15m-{int(open_at.timestamp())}",
        "window_open": open_at,
        "window_close": open_at + timedelta(minutes=15),
        "strike": strike, "settlement": label, "snapshots": snaps,
        "index_ticks": ticks, "recording_days": 7,
        "recording_first_full_start": datetime(2026, 11, 21, tzinfo=UTC),
        "recording_last_tick": open_at + timedelta(days=2),
    }


def test_late_window_block_recent_calls_graded_row(store):
    open_at = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    window = _pm_window(_pm_series(open_at), open_at=open_at, label=1)
    block = live_grading._late_window_block(
        store, LATE_NOW, windows=[window])
    # Grading parity: the block's floors count the same call the feed
    # prints, and the frozen evaluator agrees on the same windows.
    from parlay_bot.perpetuals import late_window_evaluation

    report = late_window_evaluation.evaluate_late_window(
        [window], now=LATE_NOW)
    assert block["floors"]["graded_calls"]["have"] == \
        report["floors"]["calls"]["have"] == 1
    assert block["status"] == report["status"]
    rows = block["recent_calls"]
    assert len(rows) == 1
    row = rows[0]
    assert row["call_id"] == window["contract_id"]
    assert row["status"] == "graded"
    assert row["direction"] == "up" and row["outcome"] == "up"
    assert row["won"] is True
    assert row["entry_price"] == pytest.approx(0.62)
    assert row["target_line"] == pytest.approx(window["strike"])
    assert row["net_per_call"] == pytest.approx(0.38)
    assert row["call_at"] == (open_at + timedelta(seconds=840)).isoformat()


def test_late_window_block_recent_calls_open_row(store):
    open_at = datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    window = _pm_window(_pm_series(open_at), open_at=open_at, label=None)
    now = open_at + timedelta(minutes=20)
    block = live_grading._late_window_block(store, now, windows=[window])
    rows = block["recent_calls"]
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "open"
    assert row["direction"] == "up"
    assert row["outcome"] is None and row["won"] is None
    assert row["net_per_call"] is None
    assert row["entry_price"] == pytest.approx(0.62)
    assert row["target_line"] == pytest.approx(window["strike"])
    # The frozen test itself counts no call for an unsettled window.
    assert block["floors"]["graded_calls"]["have"] == 0


def test_late_window_recent_calls_cap_order_and_down_entry():
    base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    observations, windows = [], []
    for i in range(30):
        opened = base + timedelta(minutes=15 * i)
        observations.append({
            "window_key": f"w{i}", "asset": "BTC", "window_open": opened,
            "call_side": "down" if i % 2 else "up", "label": 0,
            "call_net": -0.4, "_avg_ask": 0.60, "_avg_bid": 0.58})
        windows.append({
            "venue": "polymarket", "contract_id": f"w{i}", "asset": "BTC",
            "window_open": opened,
            "window_close": opened + timedelta(minutes=15),
            "strike": 100.0 + i, "settlement": 0,
            "snapshots": [], "index_ticks": []})
    rows = live_grading._late_window_recent_calls(
        windows, observations, LATE_NOW)
    assert len(rows) == live_grading.RECENT_CALLS_MAX == 25
    assert rows[0]["call_id"] == "w29"  # newest first
    down = next(r for r in rows if r["direction"] == "down")
    assert down["entry_price"] == pytest.approx(1 - 0.58)
    assert down["won"] is True  # down call, DOWN outcome
    assert down["target_line"] == pytest.approx(100.0 + int(down["call_id"][1:]))


def test_late_window_recent_calls_failure_never_sinks_the_block(
        store, monkeypatch):
    def raiser(*args, **kwargs):
        raise RuntimeError("feed extraction broke")

    monkeypatch.setattr(
        live_grading, "_late_window_recent_calls", raiser)
    block = live_grading._late_window_block(store, LATE_NOW, windows=[])
    assert block["id"] == "late_window"
    assert block["floors"]["graded_calls"] == {"have": 0, "need": 150}
    assert "recent_calls" not in block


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
    assert kinds.index("late_window") > kinds.index("convergence")
    assert kinds[-1] == "n3"


def test_read_live_grading_completed_routing_order(store, monkeypatch):
    """Verdict-finished blocks keep their original completed order —
    fair-value completions in venue order, then the late-window
    completion — even though convergence is computed before both."""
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
    monkeypatch.setattr(
        live_grading, "_late_window_block",
        lambda store_, now, windows=None: {
            "id": "late_window", "kind": "late_window",
            "status": "EVALUATED", "verdict": "KILL"})
    section = live_grading.read_live_grading(store, NOW)
    expected = [f"fv-{venue}" for venue in fair_value_evaluation.VENUES]
    expected.append("late_window")
    assert [b["id"] for b in section["completed_tests"]] == expected
    assert [t.get("kind") for t in section["tests"]] == ["convergence", "n3"]


def test_read_live_grading_convergence_failure_keeps_its_slot(
        store, monkeypatch):
    """A failed convergence load degrades in place; the fair-value
    and late-window blocks still grade from the shared load."""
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
    assert ("late_window", "read_unavailable") not in degraded
