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


# -- collector pacing / 429 (fix 2026-12-02) ---------------------------------
#
# Measured cause (production diagnosis 2026-12-02): this lane shipped
# without the Up/Down lane's gateway pacing, so a ~350-read cycle
# fired back-to-back; the gateway answers ~45 rapid reads, then HTTP
# 429 (Retry-After: 10) for the rest -- 8,171 per-market failure rows
# in 4.5 h against ~337 snapshots. The fake gateway below 429s BBO
# calls after a budget, like the venue did in production.

import httpx as _httpx

_HIGH_SLUGS = ("tc-temp-nychigh-2026-12-02-lt46f",
               "tc-temp-nychigh-2026-12-02-gte46lt47f",
               "tc-temp-nychigh-2026-12-02-gte48f")
_LOW_SLUGS = ("tc-temp-nyclow-2026-12-02-lt30f",)


def _wx_search_payload(kind, slugs):
    series = f"weather-daily-{kind}-nyc"
    return {"events": [{
        "seriesSlug": series,
        "markets": [{"id": f"wx-{slug}", "slug": slug} for slug in slugs],
    }]}


def _wx_detail_payload(slug):
    kind = "highest" if "high" in slug else "lowest"
    return {"market": {
        "id": f"wx-{slug}", "slug": slug,
        "description": (
            f"Will the {kind} temperature in New York City on "
            "December 2 fall in this range? Settlement is based on "
            "the NWS Climatological Report (Daily) for Central Park "
            "(KNYC)."),
        "feeCoefficient": 0.11,
        "title": f"NYC {kind} temperature, December 2",
    }}


def _wx_bbo_payload():
    return {"marketData": {
        "bestBid": {"value": "0.40", "currency": "USD"},
        "bestAsk": {"value": "0.45", "currency": "USD"},
        "lastTradePx": {"value": "0.42", "currency": "USD"},
        "state": "MARKET_STATE_OPEN"}}


class _WxFakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _wx_status_error(status, url, retry_after=None):
    request = _httpx.Request("GET", url)
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = _httpx.Response(status, headers=headers, request=request)
    return _httpx.HTTPStatusError(
        f"{status} error", request=request, response=response)


class _WxFakeGateway:
    """NYC high+low weather markets; BBO 429s once the budget is spent."""

    def __init__(self, *, bbo_budget=99, retry_after="0", fail_detail=None):
        self.bbo_budget = bbo_budget
        self.retry_after = retry_after
        self.fail_detail = fail_detail
        self.bbo_attempts = 0
        self.search_queries = []

    async def get(self, url, params=None, headers=None):
        params = params or {}
        if "api.weather.gov" in url:
            if "/points/" in url:
                return _WxFakeResponse({"properties": {
                    "forecastHourly": "https://api.weather.gov/fake-hourly"}})
            return _WxFakeResponse({"properties": {"periods": []}})
        if url.endswith("/v1/search"):
            query = params["query"]
            self.search_queries.append(query)
            if "high" in query:
                return _WxFakeResponse(
                    _wx_search_payload("high", _HIGH_SLUGS))
            return _WxFakeResponse(_wx_search_payload("low", _LOW_SLUGS))
        if "/v1/market/slug/" in url:
            slug = url.rsplit("/", 1)[-1]
            if slug == self.fail_detail:
                raise _wx_status_error(500, url)
            return _WxFakeResponse(_wx_detail_payload(slug))
        if url.endswith("/bbo"):
            self.bbo_attempts += 1
            if self.bbo_attempts > self.bbo_budget:
                raise _wx_status_error(429, url,
                                       retry_after=self.retry_after)
            return _WxFakeResponse(_wx_bbo_payload())
        raise AssertionError(f"unexpected url {url}")


def _wx_paced_recorder(tmp_path, sleeps):
    async def fake_sleep(seconds):
        sleeps.append(seconds)

    return PmusWeatherRecorder(
        _store(tmp_path), request_delay_seconds=0.01, sleep=fake_sleep)


async def test_weather_capture_paces_and_lands_every_market(tmp_path):
    sleeps = []
    recorder = _wx_paced_recorder(tmp_path, sleeps)
    gateway = _WxFakeGateway()
    receipt = await recorder.capture(gateway, now=T0)
    assert receipt["high"]["rows"] == len(_HIGH_SLUGS)
    assert receipt["low"]["rows"] == len(_LOW_SLUGS)
    assert len(recorder.snapshots()) == len(_HIGH_SLUGS) + len(_LOW_SLUGS)
    # Pacing delays were applied between gateway requests.
    assert 0.01 in sleeps


async def test_weather_429_throttles_cycle_and_keeps_fetched_rows(tmp_path):
    sleeps = []
    recorder = _wx_paced_recorder(tmp_path, sleeps)
    gateway = _WxFakeGateway(bbo_budget=1, retry_after="2")
    receipt = await recorder.capture(gateway, now=T0)  # must not raise
    assert receipt["high"]["rows"] == 1
    assert receipt["high"].get("throttled") is True
    assert receipt["high"]["skipped"] == len(_HIGH_SLUGS) - 1
    # The throttle state is shared across kinds: the low cycle never
    # touches the gateway once the high cycle is throttled.
    assert receipt["low"].get("throttled") is True
    assert receipt["low"]["discovered"] == 0
    assert gateway.search_queries == ["daily high temperature"]
    assert len(recorder.snapshots()) == 1
    # Retry-After was honoured (2s, under the 5s cap) via the sleeper.
    assert 2.0 in sleeps


async def test_weather_non_429_failure_stays_per_market(tmp_path):
    sleeps = []
    recorder = _wx_paced_recorder(tmp_path, sleeps)
    gateway = _WxFakeGateway(fail_detail=_HIGH_SLUGS[1])
    receipt = await recorder.capture(gateway, now=T0)
    assert receipt["high"].get("throttled") is not True
    assert receipt["high"]["rows"] == len(_HIGH_SLUGS) - 1
    assert receipt["high"]["skipped"] == 1
    assert receipt["low"]["rows"] == len(_LOW_SLUGS)
