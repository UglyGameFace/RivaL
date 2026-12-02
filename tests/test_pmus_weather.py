"""Polymarket US weather collection (lane slice 4, 2026-12-01).

Replay tests against live-captured gateway + NWS fixtures (copied
into tests/fixtures/pmus_weather on 2026-12-01): slug/bucket parsing,
series discovery, detail parsing with the NWS Climatological Report
(Daily) station pin read from the market's own description, BBO
parsing with an empty book stored as NULL, and NWS hourly-forecast
aggregation to local-date high/low. This lane is a NEW arm -- the
frozen N2 test excludes Polymarket US -- so no N2 table, floor, or
store is touched anywhere here.
"""
import json
from datetime import UTC, datetime
from pathlib import Path

from parlay_bot.perpetuals.pmus_weather import (
    CITY_SPECS,
    PmusWeatherRecorder,
    daily_forecast_values,
    discover_markets,
    market_row,
    parse_bbo,
    parse_nws_hourly,
    parse_nws_points,
    parse_weather_slug,
    series_slug,
)
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus_weather"
T0 = datetime(2026, 12, 1, 23, 21, 0, tzinfo=UTC)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "pmus_weather.sqlite")


# -- scope / slug parsing ------------------------------------------------------


def test_city_scope_matches_live_verification():
    assert [(s.code, s.station, s.kinds) for s in CITY_SPECS] == [
        ("aus", "KAUS", ("high",)),
        ("lax", "KLAX", ("high",)),
        ("mdw", "KMDW", ("high", "low")),
        ("mia", "KMIA", ("high",)),
        ("nyc", "KNYC", ("high", "low")),
        ("phl", "KPHL", ("high",)),
        ("sea", "KSEA", ("high",)),
        ("sfo", "KSFO", ("high",)),
    ]


def test_parse_weather_slug_buckets():
    assert parse_weather_slug("tc-temp-nychigh-2026-12-02-lt46f") == {
        "code": "nyc", "kind": "high", "local_date": "2026-12-02",
        "bucket_low_f": None, "bucket_high_f": 45}
    assert parse_weather_slug(
        "tc-temp-nychigh-2026-12-02-gte46lt47f") == {
        "code": "nyc", "kind": "high", "local_date": "2026-12-02",
        "bucket_low_f": 46, "bucket_high_f": 47}
    assert parse_weather_slug("tc-temp-nychigh-2026-12-02-gte54f") == {
        "code": "nyc", "kind": "high", "local_date": "2026-12-02",
        "bucket_low_f": 54, "bucket_high_f": None}
    low = parse_weather_slug("tc-temp-mdwlow-2026-12-03-lt39f")
    assert low["kind"] == "low" and low["bucket_high_f"] == 38


def test_parse_weather_slug_rejects_out_of_scope():
    # monthly San Jose market: not a daily city bucket
    assert parse_weather_slug("tc-temp-sjc-dec-lt40") is None
    # daily low exists only for mdw + nyc
    assert parse_weather_slug("tc-temp-mialow-2026-12-02-lt70f") is None
    assert parse_weather_slug("cpc-btc-updown-15m-2026-12-01-2315z") is None
    assert parse_weather_slug(None) is None


def test_series_slug_names():
    by_code = {s.code: s for s in CITY_SPECS}
    assert series_slug(by_code["nyc"], "high") == "weather-daily-high-nyc"
    assert series_slug(by_code["mdw"], "low") == "weather-daily-low-chicago"
    assert (series_slug(by_code["sfo"], "high")
            == "weather-daily-high-san-francisco")


# -- discovery / detail pins -----------------------------------------------------


def test_discover_high_markets_from_live_search():
    found = discover_markets(_fixture("search_daily_high.json"), "high")
    assert found
    assert all(item["kind"] == "high" for item in found)
    slugs = {item["slug"] for item in found}
    assert any(s.startswith("tc-temp-nychigh-") for s in slugs)
    # dedupe by market id
    assert len({item["market_id"] for item in found}) == len(found)


def test_discover_low_markets_only_mdw_and_nyc():
    found = discover_markets(_fixture("search_daily_low.json"), "low")
    assert found
    assert {item["code"] for item in found} <= {"mdw", "nyc"}


def test_market_row_reads_station_pin_from_detail():
    detail = _fixture("detail_nychigh_lt57f.json")
    discovered = {"market_id": "x", "slug": "tc-temp-nychigh-2026-12-03-lt57f",
                  "code": "nyc", "kind": "high", "local_date": "2026-12-03",
                  "bucket_low_f": None, "bucket_high_f": 56}
    row = market_row(discovered, detail)
    assert row is not None
    assert row["station"] == "KNYC"
    assert row["settlement_source"] == "nws_climatological_report_daily"
    assert row["fee_coefficient"] == 0.11
    assert row["bucket_high_f"] == 56
    assert row["rules_sha256"]
    assert "Climatological Report (Daily)" in row["description"]


def test_market_row_rejects_wrong_station_text():
    detail = _fixture("detail_nychigh_lt57f.json")
    market = detail.get("market", detail)
    market = dict(market)
    market["description"] = market["description"].replace("(KNYC)", "(KLGA)")
    row = market_row({"slug": "tc-temp-nychigh-2026-12-03-lt57f"}, market)
    assert row is None


# -- BBO -------------------------------------------------------------------------


def test_parse_bbo_empty_side_stays_null():
    bbo = parse_bbo(_fixture("bbo_nychigh_lt57f.json"))
    assert bbo is not None
    assert bbo["best_bid"] == 0.22
    assert bbo["best_ask"] is None  # empty side: NULL, never 0
    assert bbo["state"] == "MARKET_STATE_OPEN"


# -- NWS forecasts -----------------------------------------------------------------


def test_nws_points_and_hourly_aggregation():
    points = _fixture("nws_points_knyc.json")
    assert parse_nws_points(points).endswith("/forecast/hourly")
    periods = parse_nws_hourly(_fixture("nws_forecast_hourly_knyc.json"))
    assert periods
    daily = daily_forecast_values(periods, "America/New_York")
    for values in daily.values():
        assert values["high_f"] >= values["low_f"]


# -- storage ------------------------------------------------------------------------


def test_recorder_round_trip_and_first_discovery_only(tmp_path):
    store = _store(tmp_path)
    recorder = PmusWeatherRecorder(store)
    detail = _fixture("detail_nychigh_lt57f.json")
    discovered = discover_markets(_fixture("search_daily_high.json"), "high")
    target = next(i for i in discovered
                  if i["slug"] == "tc-temp-nychigh-2026-12-03-lt57f") \
        if any(i["slug"] == "tc-temp-nychigh-2026-12-03-lt57f"
               for i in discovered) else None
    row = market_row(target or {"slug": detail["slug"]}, detail)
    key = recorder.record_market(row, snapshot_at=T0)
    assert key is not None
    # second discovery of the same slug keeps the first row
    assert recorder.record_market(row, snapshot_at=T0) == key
    assert len(recorder.markets()) == 1
    bbo = parse_bbo(_fixture("bbo_nychigh_lt57f.json"))
    assert recorder.record_snapshot(key, bbo, snapshot_at=T0)
    snap = recorder.snapshots()[0]
    assert snap["best_ask"] is None
    written = recorder.record_forecasts(
        [{"station": "KNYC", "target_date": "2026-12-03", "kind": "high",
          "value_f": 55.0, "source": "nws_gridpoint"}], snapshot_at=T0)
    assert written == 1
    assert recorder.forecast_snapshots()[0]["value_f"] == 55.0
