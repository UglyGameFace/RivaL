"""PMUS weather retention: the 35-day rule shipped with the tables.

Both weather snapshot tables (market BBO + NWS forecast) entered
AGED_TABLES in the same change that created them; a 34-day-old row
survives a cleanup pass, a 36-day-old one does not, and the permanent
markets dimension is never touched.
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2027, 1, 15, 17, 0, 0, tzinfo=UTC)


def test_aged_tables_carry_both_weather_snapshot_tables():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_pmus_weather_market_snapshots", 35) in entries
    assert ("rival_pmus_weather_forecast_snapshots", 35) in entries


def test_retention_boundary_34_kept_36_deleted(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus_weather.sqlite")
    recorder = PmusWeatherRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_weather_markets (slug, market_id, "
            "city, kind, local_date, bucket_low_f, bucket_high_f, "
            "station, settlement_source, discovered_at) VALUES "
            "('tc-temp-nychigh-2026-12-03-lt57f', '1', 'NYC', 'high', "
            "'2026-12-03', NULL, 56, 'KNYC', "
            "'nws_climatological_report_daily', "
            "'2026-12-01T23:15:00Z')")
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_weather_markets"
        ).fetchone()[0]
        for age_days in (34, 36):
            stamp = (NOW - timedelta(days=age_days)).isoformat()
            conn.execute(
                "INSERT INTO rival_pmus_weather_market_snapshots "
                "(market_key, snapshot_at, best_bid) VALUES (?, ?, 0.5)",
                (key, stamp))
            conn.execute(
                "INSERT INTO rival_pmus_weather_forecast_snapshots "
                "(station, snapshot_at, target_date, kind, value_f, "
                "source) VALUES ('KNYC', ?, '2026-12-20', 'high', 50.0, "
                "'nws_gridpoint')", (stamp,))
    done = retention.run(store, now=NOW)
    assert done["older_than_35d:rival_pmus_weather_market_snapshots"] == 1
    assert done["older_than_35d:rival_pmus_weather_forecast_snapshots"] == 1
    assert len(recorder.snapshots()) == 1
    assert len(recorder.forecast_snapshots()) == 1
    assert len(recorder.markets()) == 1
