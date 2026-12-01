"""Stock lane retention: the 35-day rule shipped with the tables.

The recorder-table wound was four snapshot tables with no retention at
all; the stock lane's two snapshot tables entered AGED_TABLES in the
same change that created them. This pins the boundary: a 34-day-old
snapshot survives a cleanup pass, a 36-day-old one does not, and the
permanent dimension table is never touched.
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.stock_thresholds import StockThresholdsRecorder
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2027, 1, 15, 17, 0, 0, tzinfo=UTC)


def test_aged_tables_carry_both_stock_snapshot_tables():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_stock_market_snapshots", 35) in entries
    assert ("rival_stock_underlying_snapshots", 35) in entries


def test_retention_boundary_34_kept_36_deleted(tmp_path):
    store = SQLiteHotStore(tmp_path / "stock.sqlite")
    recorder = StockThresholdsRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_markets (venue, market_id, series, "
            "underlying, family, close_at, settlement_source, tie_rule, "
            "discovered_at) VALUES ('kalshi', 'T1', 'KXINX', 'SPX', "
            "'range', '2026-12-01T21:00:00Z', 'venue_published_result', "
            "'venue_result', '2026-12-01T15:00:00Z')")
        key = conn.execute(
            "SELECT market_key FROM rival_stock_markets").fetchone()[0]
        for age_days in (34, 36):
            stamp = (NOW - timedelta(days=age_days)).isoformat()
            conn.execute(
                "INSERT INTO rival_stock_market_snapshots "
                "(market_key, snapshot_at, yes_bid) VALUES (?, ?, 0.5)",
                (key, stamp))
            conn.execute(
                "INSERT INTO rival_stock_underlying_snapshots "
                "(underlying, snapshot_at, level, source) VALUES "
                "('SPY', ?, 700.0, 'yahoo_chart')", (stamp,))
    done = retention.run(store, now=NOW)
    assert done["older_than_35d:rival_stock_market_snapshots"] == 1
    assert done["older_than_35d:rival_stock_underlying_snapshots"] == 1
    assert len(recorder.snapshots()) == 1
    assert len(recorder.underlying_snapshots()) == 1
    # The dimension row is permanent: the interpretive key survives.
    assert len(recorder.markets()) == 1
