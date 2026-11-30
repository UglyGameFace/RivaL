"""Frozen-test exclusion counters must be stored, not just printed.

Tracking & grading audit 2026-11-30 (sections 6 and 8.6): the
fair-value, late-window, and convergence evaluators computed their
exclusion distributions on every run and stored none of them, so a
test whose intake degraded between runs was invisible in stored data.
These tests pin the persistence layer: one row per run, counters
verbatim from the run's own report, written from the tools/ CLI layer
-- the frozen grading functions are never touched.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.frozen_test_exclusions import (
    FrozenTestExclusionLog,
    record_convergence_exclusions,
    record_fair_value_exclusions,
    record_late_window_exclusions,
)
from parlay_bot.perpetuals.late_window_evaluation import evaluate_late_window
from parlay_bot.storage.hot import SQLiteHotStore


def test_log_round_trip_keeps_counters_verbatim(tmp_path):
    store = SQLiteHotStore(tmp_path / "exclusions.sqlite")
    try:
        log = FrozenTestExclusionLog(store)
        assert log.latest("fair_value", "polymarket") is None
        written = log.record_run(
            test_id="fair_value", scope="polymarket",
            windows_seen=120, evaluated=90,
            exclusions={"window_exclusions": {"strike_unavailable": 3},
                        "observation_exclusions": {"index_gap": 1}})
        assert written == 1
        row = log.latest("fair_value", "polymarket")
        assert row["test_id"] == "fair_value"
        assert row["scope"] == "polymarket"
        assert row["windows_seen"] == 120
        assert row["evaluated"] == 90
        assert row["exclusions"] == {
            "window_exclusions": {"strike_unavailable": 3},
            "observation_exclusions": {"index_gap": 1},
        }
        # A second run appends; latest returns the newer row.
        log.record_run(
            test_id="fair_value", scope="polymarket",
            windows_seen=121, evaluated=91, exclusions={})
        assert log.latest("fair_value", "polymarket")["windows_seen"] == 121
        with store.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM rival_frozen_test_exclusion_runs"
            ).fetchone()["n"]
        assert count == 2
    finally:
        store.close()


def test_fair_value_records_one_row_per_venue_from_report(tmp_path):
    store = SQLiteHotStore(tmp_path / "fv.sqlite")
    report = {"venues": {
        "polymarket": {"coverage": {
            "windows_seen": 2000, "evaluated_windows": 1700,
            "window_exclusions": {"outside_recording": 10,
                                  "strike_unavailable": 5,
                                  "settlement_unavailable": 2,
                                  "index_missing": 1},
            "observation_exclusions": {"index_gap": 40,
                                       "missing_snapshot": 30,
                                       "unfillable_leg": 0,
                                       "fee_unverified": 0}}},
        "kalshi": {"coverage": {
            "windows_seen": 1900, "evaluated_windows": 1500,
            "window_exclusions": {"outside_recording": 0,
                                  "strike_unavailable": 0,
                                  "settlement_unavailable": 0,
                                  "index_missing": 0},
            "observation_exclusions": {"index_gap": 0,
                                       "missing_snapshot": 0,
                                       "unfillable_leg": 0,
                                       "fee_unverified": 0}}},
    }}
    try:
        assert record_fair_value_exclusions(store, report) == 2
        log = FrozenTestExclusionLog(store)
        pm = log.latest("fair_value", "polymarket")
        assert pm["windows_seen"] == 2000
        assert pm["evaluated"] == 1700
        assert pm["exclusions"]["window_exclusions"][
            "strike_unavailable"] == 5
        assert pm["exclusions"]["observation_exclusions"][
            "missing_snapshot"] == 30
        kalshi = log.latest("fair_value", "kalshi")
        assert kalshi["windows_seen"] == 1900
        assert kalshi["evaluated"] == 1500
    finally:
        store.close()


def test_late_window_windows_seen_derived_from_report_numbers(tmp_path):
    """windows_seen = evaluated + every exclusion, counted by hand.

    Three Polymarket windows, each excluded for a different
    window-level reason, none evaluated: the stored row must show
    windows_seen 3, evaluated 0, and the three reasons at 1 each.
    A Kalshi window in the same load is skipped uncounted by design
    and must not inflate the derived Polymarket population.
    """
    epoch = datetime(2026, 11, 27, 22, 45, tzinfo=UTC)
    base = {"asset": "BTC", "contract_id": "x", "snapshots": [],
            "index_ticks": [], "strike": 100.0, "settlement": 1}
    windows = [
        # Decision time before the registration epoch.
        {**base, "venue": "polymarket",
         "window_open": epoch - timedelta(hours=2),
         "window_close": epoch - timedelta(hours=2) + timedelta(minutes=15)},
        # Post-epoch, no settlement recorded.
        {**base, "venue": "polymarket", "settlement": None,
         "window_open": epoch + timedelta(hours=1),
         "window_close": epoch + timedelta(hours=1) + timedelta(minutes=15)},
        # Post-epoch, settled, but no strike.
        {**base, "venue": "polymarket", "strike": None,
         "window_open": epoch + timedelta(hours=2),
         "window_close": epoch + timedelta(hours=2) + timedelta(minutes=15)},
        # Different venue: never part of this test's population.
        {**base, "venue": "kalshi",
         "window_open": epoch + timedelta(hours=3),
         "window_close": epoch + timedelta(hours=3) + timedelta(minutes=15)},
    ]
    report = evaluate_late_window(windows, now=epoch + timedelta(days=1))
    assert report["evaluated_windows"] == 0
    assert report["exclusions"] == {
        "pre_epoch": 1, "settlement_unavailable": 1,
        "strike_unavailable": 1}
    store = SQLiteHotStore(tmp_path / "lw.sqlite")
    try:
        assert record_late_window_exclusions(store, report) == 1
        row = FrozenTestExclusionLog(store).latest(
            "late_window", "polymarket")
        assert row["windows_seen"] == 3
        assert row["evaluated"] == 0
        assert row["exclusions"] == {"exclusions": {
            "pre_epoch": 1, "settlement_unavailable": 1,
            "strike_unavailable": 1}}
    finally:
        store.close()


def test_convergence_records_coverage_and_checkpoint_breakdown(tmp_path):
    store = SQLiteHotStore(tmp_path / "conv.sqlite")
    report = {"coverage": {
        "windows_seen": 1400,
        "windows_with_entry_and_exit_checkpoints": 1300,
        "exclusions": {"strike_unavailable": 428, "strike_divergence": 0,
                       "missing_snapshot": 11,
                       "stale_kalshi_reference": 0, "unfillable_leg": 0,
                       "fee_unverified": 0},
        "checkpoint_missing": {"pm_entry": 4, "kalshi_entry": 7,
                               "pm_exit": 2},
    }}
    try:
        assert record_convergence_exclusions(store, report) == 1
        row = FrozenTestExclusionLog(store).latest(
            "pm_lag_convergence", "polymarket_kalshi")
        assert row["windows_seen"] == 1400
        assert row["evaluated"] == 1300
        assert row["exclusions"]["exclusions"]["strike_unavailable"] == 428
        assert row["exclusions"]["checkpoint_missing"] == {
            "pm_entry": 4, "kalshi_entry": 7, "pm_exit": 2}
    finally:
        store.close()


def test_tools_record_without_changing_their_marker_output(tmp_path,
                                                           monkeypatch,
                                                           capsys):
    """Each evaluator CLI stores its run and prints the same marker.

    The store is an empty SQLite file, so every evaluator reports its
    empty-sample state; the point is the wiring: the marker line is
    byte-identical in shape to a pre-change run and one exclusion row
    per scope lands in the table.
    """
    from parlay_bot.config import Settings

    db_path = tmp_path / "tools.sqlite"
    monkeypatch.setenv("RIVAL_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("RIVAL_DB_PATH", str(db_path))
    settings = Settings()
    assert settings.rival_storage_backend == "sqlite"

    # The loaders read the convergence snapshot tables unguarded (the
    # bot's recorders own that schema); create them empty, exactly as
    # the recorder's own initialize does. Every other source table is
    # existence-guarded by the loaders.
    from parlay_bot.perpetuals import convergence_quotes

    seed_store = SQLiteHotStore(db_path)
    try:
        with seed_store.connect() as conn:
            conn.executescript(convergence_quotes._SCHEMA)
    finally:
        seed_store.close()

    import tools.evaluate_fair_value as fv_tool
    import tools.evaluate_late_window as lw_tool
    import tools.evaluate_pm_lag_convergence as conv_tool

    assert fv_tool.main([]) == 0
    assert lw_tool.main([]) == 0
    assert conv_tool.main([]) == 0
    out = capsys.readouterr().out
    assert "RIVAL_FAIR_VALUE_EVALUATION=" in out
    assert "RIVAL_LATE_WINDOW_EVALUATION=" in out
    assert "RIVAL_CONVERGENCE_EVALUATION=" in out

    store = SQLiteHotStore(db_path)
    try:
        log = FrozenTestExclusionLog(store)
        assert log.latest("fair_value", "polymarket") is not None
        assert log.latest("fair_value", "kalshi") is not None
        assert log.latest("late_window", "polymarket") is not None
        assert log.latest("pm_lag_convergence",
                          "polymarket_kalshi") is not None
    finally:
        store.close()
