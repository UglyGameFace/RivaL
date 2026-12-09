"""Synthetic proofs for the refined-core test's registered state machine.

The subset filter must admit exactly the pre-specified core
(near strike, entry cost < 0.85, model edge >= 0.10 -- boundaries
included/excluded exactly as registered), the parent's three legs
must decide PASS/KILL over the filtered calls only, and the two
Correction 1 early-close clauses must close a stalled accrual
ACCRUAL_FAILED at the registered checkpoint / after a zero-rate
30-day span -- while a healthy accrual below the floors stays
ACCRUAL and an interim read at full floors determines the verdict.
The streamed fold in board_feed must produce the identical report
to the materializing path over the same store.
"""
import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import board_feed, fair_value_evaluation
from parlay_bot.perpetuals.late_window_core_evaluation import (
    ACCRUAL_CHECKPOINT,
    ACCRUAL_DEADLINE,
    REGISTRATION_EPOCH,
    call_edge,
    collect_observations,
    evaluate_late_window_core,
    grade_late_window_core,
    is_core_call,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2027, 1, 5, tzinfo=UTC)


def _obs(*, side="up", fair=0.90, cost=0.70, near=True, net=0.10,
         opened=None, day=None):
    """One called parent observation; core-eligible by default."""
    opened = opened or (REGISTRATION_EPOCH + timedelta(days=1))
    return {
        "window_open": opened,
        "day": day or opened.date().isoformat(),
        "call_side": side,
        "call_net": net,
        "call_cost": cost,
        "fair": fair,
        "near_strike": near,
    }


def _calls(day_counts, net, **kwargs) -> list[dict]:
    """Core-eligible calls over consecutive days from the epoch.

    ``day_counts[i]`` calls land on day i (starting epoch + 1 day);
    ``net`` is a constant per-call net or a callable(day_idx, i).
    """
    out = []
    start = REGISTRATION_EPOCH + timedelta(days=1)
    for d, count in enumerate(day_counts):
        day0 = start + timedelta(days=d)
        for i in range(count):
            value = net(d, i) if callable(net) else net
            out.append(_obs(net=value,
                            opened=day0 + timedelta(minutes=15 * i),
                            **kwargs))
    return out


# ---------------------------------------------------------------------------
# Subset membership: the three constants at their boundaries.
# ---------------------------------------------------------------------------

def test_subset_admits_the_registered_core():
    obs = _obs()
    assert call_edge(obs) == pytest.approx(0.20)
    assert is_core_call(obs)


def test_subset_cost_boundary_is_strict():
    # Cost exactly 0.85 is excluded even with edge and near-strike met.
    at = _obs(fair=0.99, cost=0.85)
    assert call_edge(at) == pytest.approx(0.14)
    assert not is_core_call(at)
    # Just below the cap is admitted.
    below = _obs(fair=0.99, cost=0.8499)
    assert is_core_call(below)


def test_subset_edge_boundary_is_inclusive():
    # Edge at the 0.10 line is admitted (registered as >= 0.10); the
    # comparison is the parent's own float arithmetic (0.80 - 0.70
    # lands on the >= side of the line in binary floating point).
    at = _obs(fair=0.80, cost=0.70)
    assert call_edge(at) == pytest.approx(0.10)
    assert call_edge(at) >= 0.10
    assert is_core_call(at)
    # Just below is excluded.
    below = _obs(fair=0.799, cost=0.70)
    assert call_edge(below) == pytest.approx(0.099)
    assert not is_core_call(below)


def test_subset_edge_is_the_called_legs_edge():
    # Down call: edge is (1 - fair) - cost, not fair - cost.
    down = _obs(side="down", fair=0.10, cost=0.75)
    assert call_edge(down) == pytest.approx(0.15)
    assert is_core_call(down)
    down_weak = _obs(side="down", fair=0.16, cost=0.75)
    assert call_edge(down_weak) == pytest.approx(0.09)
    assert not is_core_call(down_weak)


def test_subset_requires_near_strike_and_a_call():
    assert not is_core_call(_obs(near=False))
    non_call = _obs()
    non_call["call_side"] = None
    non_call["call_cost"] = None
    assert call_edge(non_call) is None
    assert not is_core_call(non_call)


# ---------------------------------------------------------------------------
# Subset arithmetic: only core calls move the graded numbers.
# ---------------------------------------------------------------------------

def test_non_core_calls_do_not_move_the_grade():
    core = _calls([8] * 21, 0.09)
    non_core = _calls([8] * 21, -0.50, cost=0.95)  # cost kills membership
    mixed = core + non_core
    graded_core = grade_late_window_core(core, now=NOW)
    graded_mixed = grade_late_window_core(mixed, now=NOW)
    assert graded_mixed["parent_calls"] == 336
    assert graded_mixed["calls"] == graded_core["calls"] == 168
    assert graded_mixed["standing"]["mean_net"] == pytest.approx(
        graded_core["standing"]["mean_net"])
    assert graded_mixed["verdict"] == graded_core["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# The parent's three legs over the filtered calls.
# ---------------------------------------------------------------------------

def test_winning_core_stream_passes():
    obs = _calls([8] * 21,
                 lambda d, i: -0.95 if i == 0 and d % 4 == 0 else 0.09)
    report = grade_late_window_core(obs, now=NOW)
    assert report["status"] == "EVALUATED" and report["verdict"] == "PASS"
    assert all(report["legs"].values())
    assert report["standing"]["preliminary"] is False


def test_losing_core_stream_is_killed():
    obs = _calls([8] * 21, -0.05)
    report = grade_late_window_core(obs, now=NOW)
    assert report["verdict"] == "KILL"
    assert report["legs"]["mean_net_ci_above_zero"] is False


def test_frequent_near_total_losses_kill_despite_positive_mean():
    obs = _calls([10] * 25,
                 lambda d, i: -0.95 if i in (0, 5) else 0.45)
    report = grade_late_window_core(obs, now=NOW)
    assert report["standing"]["mean_net"] > 0
    assert report["standing"]["adverse_share"] > 0.15
    assert report["verdict"] == "KILL"
    assert report["legs"]["adverse_share_within_cap"] is False


def test_determined_verdict_early_close_on_interim_full_read():
    # Full floors long before the deadline: the read determines the
    # verdict and the test closes on it (Correction 1b).
    obs = _calls([8] * 21, 0.09)
    report = grade_late_window_core(obs, now=datetime(2027, 1, 2,
                                                       tzinfo=UTC))
    assert report["status"] == "EVALUATED" and report["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# Accrual discipline and the deadline.
# ---------------------------------------------------------------------------

def test_below_floors_is_accrual_never_a_verdict():
    obs = _calls([8] * 5, 0.09)  # 40 calls, 5 days: far below the floors
    report = grade_late_window_core(
        obs, now=datetime(2026, 12, 20, tzinfo=UTC))
    assert report["status"] == "ACCRUAL" and report["verdict"] is None
    assert report["standing"]["preliminary"] is True
    assert report["standing"]["mean_net"] == pytest.approx(0.09)


def test_accrual_deadline_fails_closed():
    obs = _calls([8] * 5, 0.09)
    report = grade_late_window_core(
        obs, now=ACCRUAL_DEADLINE + timedelta(days=1))
    assert report["status"] == "ACCRUAL_FAILED" and report["verdict"] is None
    assert report["early_close"]["clause"] == "deadline"


# ---------------------------------------------------------------------------
# Correction 1a: the accrual checkpoint (25% of span, 25% of any floor).
# ---------------------------------------------------------------------------

def test_checkpoint_does_not_fire_before_the_checkpoint():
    obs = _calls([5] * 2, 0.09)  # 10 calls: below 25% of every floor
    report = grade_late_window_core(
        obs, now=ACCRUAL_CHECKPOINT - timedelta(minutes=1))
    assert report["status"] == "ACCRUAL"


def test_checkpoint_fires_on_shortfall():
    obs = _calls([5] * 2, 0.09)
    report = grade_late_window_core(obs, now=ACCRUAL_CHECKPOINT)
    assert report["status"] == "ACCRUAL_FAILED"
    assert report["early_close"]["clause"] == "accrual_checkpoint"


def test_checkpoint_call_floor_boundary_is_exact():
    # 37 calls is below 25% of the 150-call floor (37.5): fires even
    # with the day and half floors above their 25% marks.
    short = _calls([7, 7, 6, 6, 6, 5], 0.09)
    assert len(short) == 37
    report = grade_late_window_core(short, now=ACCRUAL_CHECKPOINT)
    assert report["status"] == "ACCRUAL_FAILED"
    assert report["early_close"]["clause"] == "accrual_checkpoint"
    # 38 calls clears the 25% call mark; days (6 >= 5.25) and halves
    # (19 >= 12.5) clear theirs: the accrual survives the checkpoint.
    enough = _calls([7, 7, 6, 6, 6, 6], 0.09)
    assert len(enough) == 38
    report = grade_late_window_core(enough, now=ACCRUAL_CHECKPOINT)
    assert report["status"] == "ACCRUAL"


def test_checkpoint_day_floor_shortfall_alone_fires():
    # 100 calls in 5 days: calls and halves clear 25%, days (5 < 5.25)
    # do not -- "below 25% of ANY floor" closes the test.
    obs = _calls([20] * 5, 0.09)
    report = grade_late_window_core(obs, now=ACCRUAL_CHECKPOINT)
    assert report["status"] == "ACCRUAL_FAILED"
    assert report["early_close"]["clause"] == "accrual_checkpoint"


# ---------------------------------------------------------------------------
# Correction 1a: the zero-rate 30-day span.
# ---------------------------------------------------------------------------

def _early_burst():
    # 40 core calls over the first 10 days after the epoch: clears
    # every 25% checkpoint mark (40 >= 37.5, 10 days >= 5.25,
    # halves 20/20 >= 12.5) but stays far below the full floors.
    return _calls([4] * 10, 0.09)


def test_zero_rate_span_fires_after_thirty_quiet_days():
    obs = _early_burst()
    report = grade_late_window_core(
        obs, now=REGISTRATION_EPOCH + timedelta(days=45))
    assert report["status"] == "ACCRUAL_FAILED"
    assert report["early_close"]["clause"] == "zero_rate_30d"


def test_zero_rate_span_needs_thirty_days_elapsed():
    obs = _early_burst()
    report = grade_late_window_core(
        obs, now=REGISTRATION_EPOCH + timedelta(days=20))
    assert report["status"] == "ACCRUAL"


def test_zero_rate_span_does_not_fire_while_calls_continue():
    obs = _early_burst()
    obs.append(_obs(net=0.09,
                    opened=REGISTRATION_EPOCH + timedelta(days=41)))
    report = grade_late_window_core(
        obs, now=REGISTRATION_EPOCH + timedelta(days=45))
    assert report["status"] == "ACCRUAL"


# ---------------------------------------------------------------------------
# Collection: venue / epoch / settlement / strike filters.
# ---------------------------------------------------------------------------

def test_collect_filters_venue_epoch_and_missing_strike():
    base = REGISTRATION_EPOCH
    windows = [
        # Post-parent-epoch but decided before the core epoch:
        # excluded before any grading, counted as pre_epoch.
        {"venue": "polymarket", "window_open": base - timedelta(days=2),
         "settlement": 1, "strike": 100.0},
        # Another venue entirely: skipped, not counted.
        {"venue": "kalshi", "window_open": base + timedelta(days=1),
         "settlement": 1, "strike": 100.0},
        # Post-epoch but unsettled: counted exclusion.
        {"venue": "polymarket", "window_open": base + timedelta(days=1),
         "settlement": None, "strike": 100.0},
        # Post-epoch, settled, but no strike: counted exclusion.
        {"venue": "polymarket", "window_open": base + timedelta(days=1),
         "settlement": 1, "strike": None},
    ]
    observations, exclusions = collect_observations(windows)
    assert observations == []
    assert exclusions["pre_epoch"] == 1
    assert exclusions["settlement_unavailable"] == 1
    assert exclusions["strike_unavailable"] == 1


# ---------------------------------------------------------------------------
# Streamed fold vs materializing path: identical reports over one store.
# ---------------------------------------------------------------------------

_SNAPSHOTS_DDL = """
CREATE TABLE rival_convergence_book_snapshots (
    venue TEXT NOT NULL, asset TEXT NOT NULL, contract_id TEXT NOT NULL,
    window_open TEXT NOT NULL, window_close TEXT NOT NULL,
    source_at TEXT NOT NULL, received_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    avg_bid DOUBLE PRECISION, avg_ask DOUBLE PRECISION,
    fee_rate DOUBLE PRECISION, reference_level DOUBLE PRECISION,
    book_sha256 TEXT)
"""
_TICKS_DDL = """
CREATE TABLE rival_settlement_index_ticks (
    venue TEXT NOT NULL, asset TEXT NOT NULL,
    source_at TEXT NOT NULL, value DOUBLE PRECISION)
"""
_KALSHI_DDL = """
CREATE TABLE rival_kalshi_updown (
    ticker TEXT NOT NULL, open_reference DOUBLE PRECISION,
    result_yes INTEGER)
"""
_ORACLE_DDL = """
CREATE TABLE rival_poly_oracle_observations (
    slug TEXT NOT NULL, evidence_json TEXT)
"""
_REF_LEVELS_DDL = """
CREATE TABLE rival_convergence_reference_levels (
    venue TEXT NOT NULL, contract_id TEXT NOT NULL,
    reference_level DOUBLE PRECISION)
"""
_OUTCOMES_DDL = """
CREATE TABLE rival_polymarket_ai_outcomes (
    slug TEXT NOT NULL, direction TEXT)
"""


def _snap(venue, asset, contract, opened, offset, *, avg_bid=None,
          avg_ask=None, fee_rate=None, ref=None, sha="sha"):
    at = opened + timedelta(seconds=offset)
    close = opened + timedelta(seconds=900)
    return (venue, asset, contract, opened.isoformat(), close.isoformat(),
            at.isoformat(), at.isoformat(), None, None, avg_bid,
            avg_ask, fee_rate, ref, sha)


def _ticks(asset, start, minutes, fn):
    return [("polymarket", asset,
             (start + timedelta(minutes=i)).isoformat(), fn(i))
            for i in range(minutes)]


@pytest.fixture
def core_store(tmp_path):
    store = SQLiteHotStore(tmp_path / "core-equivalence.sqlite")
    rows = []
    # Post-core-epoch windows, shaped like the parent fixture's calls.
    c1 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)   # BTC, settles UP
    c2 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)   # ETH, settles DOWN
    c3 = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)    # pre-core-epoch
    c4 = datetime(2026, 12, 10, 0, 15, tzinfo=UTC)  # no outcome row
    for off in (300, 600, 840):
        rows.append(_snap("polymarket", "BTC", "pm-c1", c1, off,
                          avg_bid=0.90, avg_ask=0.92, fee_rate=0.07))
        rows.append(_snap("polymarket", "ETH", "pm-c2", c2, off,
                          avg_bid=0.40, avg_ask=0.42, fee_rate=0.07))
        rows.append(_snap("polymarket", "BTC", "pm-c4", c4, off,
                          avg_bid=0.50, avg_ask=0.52, fee_rate=0.07,
                          ref=100.0))
    rows.append(_snap("polymarket", "BTC", "pm-c3", c3, 840,
                      avg_bid=0.50, avg_ask=0.52, fee_rate=0.07))

    tick_start = datetime(2026, 12, 9, 21, 0, tzinfo=UTC)
    ticks = _ticks("BTC", tick_start, 1800, lambda i: 100.0 + 0.01 * i)
    ticks += _ticks("ETH", tick_start, 1800,
                    lambda i: 50.0 + 0.05 * ((i % 20) - 10) / 10.0)

    with store.connect() as conn:
        for ddl in (_SNAPSHOTS_DDL, _TICKS_DDL, _KALSHI_DDL, _ORACLE_DDL,
                    _REF_LEVELS_DDL, _OUTCOMES_DDL):
            conn.execute(ddl)
        for row in rows:
            conn.execute(
                "INSERT INTO rival_convergence_book_snapshots VALUES"
                " (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        for row in ticks:
            conn.execute(
                "INSERT INTO rival_settlement_index_ticks VALUES"
                " (?,?,?,?)", row)
        conn.execute(
            "INSERT INTO rival_poly_oracle_observations VALUES (?,?)",
            ("pm-c1", json.dumps({"price_to_beat": 100.0})))
        for slug, level in (("pm-c2", 50.0), ("pm-c3", 100.0)):
            conn.execute(
                "INSERT INTO rival_convergence_reference_levels"
                " VALUES (?,?,?)", ("polymarket", slug, level))
        for slug, direction in (("pm-c1", "UP"), ("pm-c2", "DOWN"),
                                ("pm-c3", "UP")):
            conn.execute(
                "INSERT INTO rival_polymarket_ai_outcomes VALUES (?,?)",
                (slug, direction))
    yield store
    store.close()


def test_core_stream_matches_materializing_evaluator(core_store):
    now = datetime(2026, 12, 12, tzinfo=UTC)
    expected = evaluate_late_window_core(
        fair_value_evaluation.load_windows(core_store), now=now)
    actual = board_feed.evaluate_late_window_core_stream(core_store, now)
    assert actual == expected
    # The fixture really exercised the collection discipline.
    assert expected["status"] == "ACCRUAL"
    assert expected["parent_calls"] >= 1
    assert expected["exclusions"]["pre_epoch"] == 1
    assert expected["exclusions"]["settlement_unavailable"] == 1
