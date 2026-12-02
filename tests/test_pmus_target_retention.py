"""PMUS target retention: both slice-5 snapshot tables at 35 days,
registered in the same change that created them (the N1 recorder
tables' unbounded growth is the counter-example). A 34-day-old
snapshot survives a cleanup pass; a 36-day-old one does not; the
permanent markets dimension is never touched.
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.pmus_targets import PmusTargetsRecorder
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2027, 2, 15, 17, 0, 0, tzinfo=UTC)


def test_aged_tables_carry_both_target_snapshot_tables():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_pmus_target_snapshots", 35) in entries
    assert ("rival_pmus_target_surface_snapshots", 35) in entries


def test_retention_boundary_34_kept_36_deleted(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    recorder = PmusTargetsRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_target_markets (slug, market_id, "
            "family, scope, asset, direction, strike, window_start, "
            "window_end, settlement_source, discovered_at) VALUES "
            "('cpc-btc-hit-l-m-x', '1', 'crypto_targets', "
            "'targets_btceth', 'BTC', 'down', 50000.0, "
            "'2026-12-01T05:00:00Z', '2027-01-01T05:00:00Z', "
            "'cf_benchmarks_one_touch_trimmed_mean_60s:BRTI', "
            "'2026-12-01T05:00:00Z')")
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_target_markets").fetchone()[0]
        for age_days in (34, 36):
            stamp = (NOW - timedelta(days=age_days)).isoformat()
            conn.execute(
                "INSERT INTO rival_pmus_target_snapshots "
                "(market_key, snapshot_at, best_bid) VALUES (?, ?, 0.5)",
                (key, stamp))
            conn.execute(
                "INSERT INTO rival_pmus_target_surface_snapshots "
                "(snapshot_at, asset, currency, instrument_name, "
                "expiry_at, strike, option_type, mark_price, mark_iv) "
                "VALUES (?, 'BTC', 'BTC', ?, '2027-03-26T08:00:00Z', "
                "50000.0, 'put', 0.01, 50.0)",
                (stamp, f"BTC-26MAR27-50000-P-{age_days}"))
    done = retention.run(store, now=NOW)
    assert done["older_than_35d:rival_pmus_target_snapshots"] == 1
    assert done["older_than_35d:rival_pmus_target_surface_snapshots"] == 1
    assert len(recorder.snapshots()) == 1
    assert len(recorder.surface_snapshots()) == 1
    assert len(recorder.markets()) == 1
