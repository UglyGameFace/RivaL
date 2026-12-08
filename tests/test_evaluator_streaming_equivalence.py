"""Streamed vs materializing evaluator equivalence.

The two daily evaluator tools (tools/evaluate_pm_lag_convergence.py,
tools/evaluate_late_window.py) run the streamed folds in
``board_feed`` so they fit in the memory-capped Worker container. The
frozen reports must be bit-for-bit the ones the original materializing
paths produce: these tests run both paths over one synthetic store --
seeded to exercise triggers, calls, and every exclusion reason the
fixture can reach -- and require identical report dicts.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import (
    board_feed,
    convergence_evaluation,
    fair_value_evaluation,
    late_window_evaluation,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 1, tzinfo=UTC)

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


def _snap(venue, asset, contract, opened, offset, *, best_bid=None,
          best_ask=None, avg_bid=None, avg_ask=None, fee_rate=None,
          ref=None, sha="sha"):
    at = opened + timedelta(seconds=offset)
    close = opened + timedelta(seconds=900)
    return (venue, asset, contract, opened.isoformat(), close.isoformat(),
            at.isoformat(), at.isoformat(), best_bid, best_ask, avg_bid,
            avg_ask, fee_rate, ref, sha)


def _ticks(asset, start, minutes, fn):
    return [("polymarket", asset,
             (start + timedelta(minutes=i)).isoformat(), fn(i))
            for i in range(minutes)]


@pytest.fixture
def store(tmp_path):
    store = SQLiteHotStore(tmp_path / "evaluator-equivalence.sqlite")
    rows = []

    # --- Late-window windows (Polymarket contracts pm-l*) ---
    l1 = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)   # call, settles UP
    l2 = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)   # call, settles DOWN
    l3 = datetime(2026, 11, 28, 0, 15, tzinfo=UTC)  # no outcome row
    l4 = datetime(2026, 11, 29, 0, 15, tzinfo=UTC)  # no SOL ticks
    l5 = datetime(2026, 11, 28, 0, 30, tzinfo=UTC)  # no strike anywhere
    l6 = datetime(2026, 11, 27, 22, 0, tzinfo=UTC)  # pre-epoch decision
    for off in (300, 600, 840):
        rows.append(_snap("polymarket", "BTC", "pm-l1", l1, off,
                          avg_bid=0.90, avg_ask=0.92, fee_rate=0.07))
        rows.append(_snap("polymarket", "ETH", "pm-l2", l2, off,
                          avg_bid=0.40, avg_ask=0.42, fee_rate=0.07))
        rows.append(_snap("polymarket", "BTC", "pm-l3", l3, off,
                          avg_bid=0.50, avg_ask=0.52, fee_rate=0.07,
                          ref=100.0))
    rows.append(_snap("polymarket", "SOL", "pm-l4", l4, 840,
                      avg_bid=0.50, avg_ask=0.52, fee_rate=0.07))
    rows.append(_snap("polymarket", "XRP", "pm-l5", l5, 840,
                      avg_bid=0.50, avg_ask=0.52, fee_rate=0.07))
    rows.append(_snap("polymarket", "BTC", "pm-l6", l6, 300,
                      avg_bid=0.50, avg_ask=0.52, fee_rate=0.07))

    # --- Convergence windows (contracts conv-c*) ---
    c1 = datetime(2026, 11, 28, 2, 0, tzinfo=UTC)   # trigger trade
    rows.append(_snap("polymarket", "BTC", "conv-c1-pm", c1, 300,
                      avg_ask=0.40, fee_rate=0.07, ref=100.0))
    rows.append(_snap("polymarket", "BTC", "conv-c1-pm", c1, 600,
                      avg_bid=0.55, fee_rate=0.07, ref=100.0))
    rows.append(_snap("kalshi", "BTC", "conv-c1-k", c1, 240,
                      best_bid=0.49, best_ask=0.51, sha="k1a"))
    rows.append(_snap("kalshi", "BTC", "conv-c1-k", c1, 300,
                      best_bid=0.49, best_ask=0.51, sha="k1b"))
    rows.append(_snap("kalshi", "BTC", "conv-c1-k", c1, 600,
                      best_bid=0.49, best_ask=0.51, sha="k1b"))
    c2 = datetime(2026, 11, 28, 2, 15, tzinfo=UTC)  # non-trigger
    rows.append(_snap("polymarket", "ETH", "conv-c2-pm", c2, 300,
                      avg_ask=0.48, fee_rate=0.07, ref=50.0))
    rows.append(_snap("polymarket", "ETH", "conv-c2-pm", c2, 600,
                      avg_bid=0.50, fee_rate=0.07, ref=50.0))
    rows.append(_snap("kalshi", "ETH", "conv-c2-k", c2, 300,
                      best_bid=0.49, best_ask=0.51, sha="k2"))
    c3 = datetime(2026, 11, 29, 2, 0, tzinfo=UTC)   # strike divergence
    rows.append(_snap("polymarket", "SOL", "conv-c3-pm", c3, 300,
                      avg_ask=0.40, fee_rate=0.07, ref=10.0))
    rows.append(_snap("kalshi", "SOL", "conv-c3-k", c3, 300,
                      best_bid=0.49, best_ask=0.51, sha="k3"))
    c4 = datetime(2026, 11, 29, 2, 15, tzinfo=UTC)  # fee unverified
    rows.append(_snap("polymarket", "XRP", "conv-c4-pm", c4, 300,
                      avg_ask=0.40, fee_rate=None, ref=5.0))
    rows.append(_snap("polymarket", "XRP", "conv-c4-pm", c4, 600,
                      avg_bid=0.50, fee_rate=None, ref=5.0))
    rows.append(_snap("kalshi", "XRP", "conv-c4-k", c4, 300,
                      best_bid=0.49, best_ask=0.51, sha="k4"))
    c5 = datetime(2026, 11, 29, 2, 30, tzinfo=UTC)  # missing PM exit
    rows.append(_snap("polymarket", "BTC", "conv-c5-pm", c5, 300,
                      avg_ask=0.40, fee_rate=0.07, ref=100.0))
    rows.append(_snap("kalshi", "BTC", "conv-c5-k", c5, 300,
                      best_bid=0.49, best_ask=0.51, sha="k5"))
    rows.append(_snap("kalshi", "BTC", "conv-c5-k", c5, 600,
                      best_bid=0.49, best_ask=0.51, sha="k5"))
    c6 = datetime(2026, 11, 29, 2, 45, tzinfo=UTC)  # stale Kalshi book
    rows.append(_snap("polymarket", "ETH", "conv-c6-pm", c6, 300,
                      avg_ask=0.40, fee_rate=0.07, ref=50.0))
    rows.append(_snap("polymarket", "ETH", "conv-c6-pm", c6, 600,
                      avg_bid=0.55, fee_rate=0.07, ref=50.0))
    rows.append(_snap("kalshi", "ETH", "conv-c6-k", c6, 340,
                      best_bid=0.49, best_ask=0.51, sha="zz"))
    rows.append(_snap("kalshi", "ETH", "conv-c6-k", c6, 600,
                      best_bid=0.49, best_ask=0.51, sha="zz"))
    c7 = datetime(2026, 11, 28, 2, 30, tzinfo=UTC)  # unfillable exit leg
    rows.append(_snap("polymarket", "SOL", "conv-c7-pm", c7, 300,
                      avg_ask=0.40, fee_rate=0.07, ref=10.0))
    rows.append(_snap("polymarket", "SOL", "conv-c7-pm", c7, 600,
                      avg_bid=None, fee_rate=0.07, ref=10.0))
    rows.append(_snap("kalshi", "SOL", "conv-c7-k", c7, 300,
                      best_bid=0.49, best_ask=0.51, sha="k7"))

    tick_start = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    ticks = _ticks("BTC", tick_start, 1800, lambda i: 100.0 + 0.01 * i)
    ticks += _ticks("ETH", tick_start, 1800,
                    lambda i: 50.0 + 0.05 * ((i % 20) - 10) / 10.0)

    with store.connect() as conn:
        conn.execute(_SNAPSHOTS_DDL)
        conn.execute(_TICKS_DDL)
        conn.execute(_KALSHI_DDL)
        conn.execute(_ORACLE_DDL)
        conn.execute(_REF_LEVELS_DDL)
        conn.execute(_OUTCOMES_DDL)
        for row in rows:
            conn.execute(
                "INSERT INTO rival_convergence_book_snapshots VALUES"
                " (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        for row in ticks:
            conn.execute(
                "INSERT INTO rival_settlement_index_ticks VALUES"
                " (?,?,?,?)", row)
        for ticker, ref in (("conv-c1-k", 100.05), ("conv-c2-k", 50.02),
                            ("conv-c3-k", 10.5), ("conv-c4-k", 5.01),
                            ("conv-c5-k", 100.05), ("conv-c6-k", 50.02),
                            ("conv-c7-k", 10.02)):
            conn.execute(
                "INSERT INTO rival_kalshi_updown VALUES (?,?,?)",
                (ticker, ref, None))
        conn.execute(
            "INSERT INTO rival_poly_oracle_observations VALUES (?,?)",
            ("pm-l1", json.dumps({"price_to_beat": 100.0})))
        for slug, level in (("pm-l2", 50.0), ("pm-l4", 10.0),
                            ("pm-l6", 100.0)):
            conn.execute(
                "INSERT INTO rival_convergence_reference_levels"
                " VALUES (?,?,?)", ("polymarket", slug, level))
        for slug, direction in (("pm-l1", "UP"), ("pm-l2", "DOWN"),
                                ("pm-l4", "UP"), ("pm-l5", "UP"),
                                ("pm-l6", "UP"), ("conv-c1-pm", "UP")):
            conn.execute(
                "INSERT INTO rival_polymarket_ai_outcomes VALUES (?,?)",
                (slug, direction))
    yield store
    store.close()


def test_convergence_stream_matches_materializing_evaluator(store):
    expected = convergence_evaluation.evaluate_windows(
        convergence_evaluation.load_windows(store), now=NOW)
    actual = board_feed.evaluate_convergence_stream(store, NOW)
    assert actual == expected
    # The fixture really exercised the frozen paths.
    coverage = expected["coverage"]
    assert coverage["trigger_windows"] == 1
    assert coverage["non_trigger_windows"] >= 1
    assert coverage["secondary_fee_only_line_triggers"] >= 1
    exclusions = coverage["exclusions"]
    assert exclusions["strike_divergence"] == 1
    assert exclusions["fee_unverified"] == 1
    assert exclusions["missing_snapshot"] >= 1
    assert exclusions["stale_kalshi_reference"] == 1
    assert exclusions["unfillable_leg"] == 1


def test_late_window_stream_matches_materializing_evaluator(store):
    expected = late_window_evaluation.evaluate_late_window(
        fair_value_evaluation.load_windows(store), now=NOW)
    actual = board_feed.evaluate_late_window_stream(store, NOW)
    assert actual == expected
    assert expected["calls"] == 2
    assert expected["distinct_days"] == 2
    exclusions = expected["exclusions"]
    assert exclusions["pre_epoch"] == 1
    # pm-l3 plus the six convergence-fixture Polymarket contracts
    # (conv-c2..c7) that carry no outcome row.
    assert exclusions["settlement_unavailable"] == 7
    assert exclusions["strike_unavailable"] == 1
    assert exclusions["index_gap"] == 1
