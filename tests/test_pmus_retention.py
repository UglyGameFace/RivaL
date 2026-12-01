"""PMUS lane retention: the 35-day rule shipped with the tables.

Mirrors the stock lane's retention test: both PMUS snapshot tables
entered AGED_TABLES in the same change that created them; a 34-day-old
snapshot survives a cleanup pass, a 36-day-old one does not, and the
permanent markets dimension is never touched.
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2027, 1, 15, 17, 0, 0, tzinfo=UTC)


def test_aged_tables_carry_both_pmus_snapshot_tables():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_pmus_market_snapshots", 35) in entries
    assert ("rival_pmus_underlying_snapshots", 35) in entries


def test_retention_boundary_34_kept_36_deleted(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    recorder = PmusUpDownRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_markets (slug, market_id, family, "
            "asset, horizon, window_start, window_end, price_to_beat, "
            "settlement_source, discovered_at) VALUES "
            "('cpc-btc-updown-15m-x', '1', 'crypto_updown', 'BTC', "
            "'15m', '2026-12-01T23:15:00Z', '2026-12-01T23:30:00Z', "
            "100.0, 'cf_benchmarks_rti:BRTI', '2026-12-01T23:15:00Z')")
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_markets").fetchone()[0]
        for age_days in (34, 36):
            stamp = (NOW - timedelta(days=age_days)).isoformat()
            conn.execute(
                "INSERT INTO rival_pmus_market_snapshots "
                "(market_key, snapshot_at, best_bid) VALUES (?, ?, 0.5)",
                (key, stamp))
            conn.execute(
                "INSERT INTO rival_pmus_underlying_snapshots "
                "(asset, snapshot_at, level, source) VALUES "
                "('BTC', ?, 100.0, 'coinbase_spot')", (stamp,))
    done = retention.run(store, now=NOW)
    assert done["older_than_35d:rival_pmus_market_snapshots"] == 1
    assert done["older_than_35d:rival_pmus_underlying_snapshots"] == 1
    assert len(recorder.snapshots()) == 1
    assert len(recorder.underlying_snapshots()) == 1
    assert len(recorder.markets()) == 1
