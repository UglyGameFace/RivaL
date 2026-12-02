"""PMUS weather baseline issuance (lane slice 4, 2026-12-01).

Pins the bucket-probability math (normal mass over inclusive
whole-degree buckets with continuity correction, open ends), the
fixed morning-ET day-before issuance window, issuance idempotence
(one call per market), frozen market price + features, and the
honest skips: no forecast or no market price means no call.
"""
import asyncio
import json
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder
from parlay_bot.perpetuals.pmus_weather_calls import (
    MODEL,
    PmusWeatherCalls,
    bucket_probability,
    issue_eligible,
    issue_window,
)
from parlay_bot.storage.hot import SQLiteHotStore

# 2026-12-03 is the market local date; its window is 2026-12-02
# 07:00-11:00 ET = 12:00-16:00 UTC (EST).
IN_WINDOW = datetime(2026, 12, 2, 14, 0, 0, tzinfo=UTC)
LOCAL_DATE = "2026-12-03"


def test_bucket_probability_math():
    # centered on the bucket: most of the mass lands inside
    p = bucket_probability(mean_f=46.5, sigma_f=2.0,
                           bucket_low_f=46, bucket_high_f=47)
    assert 0.35 < p < 0.45
    # open-ended top bucket far above the mean is tiny
    p_top = bucket_probability(mean_f=46.5, sigma_f=2.0,
                               bucket_low_f=60, bucket_high_f=None)
    assert p_top < 0.001
    # open-ended bottom bucket far below the mean is tiny
    p_bot = bucket_probability(mean_f=46.5, sigma_f=2.0,
                               bucket_low_f=None, bucket_high_f=30)
    assert p_bot < 0.001
    # the six buckets of a ladder partition the mass
    ladder = [(None, 45), (46, 47), (48, 49), (50, 51), (52, 53), (54, None)]
    total = sum(bucket_probability(mean_f=50.0, sigma_f=3.0,
                                   bucket_low_f=lo, bucket_high_f=hi)
                for lo, hi in ladder)
    assert abs(total - 1.0) < 1e-9


def test_issue_window_is_morning_et_day_before():
    start, end = issue_window(LOCAL_DATE)
    assert start == datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 2, 16, 0, tzinfo=UTC)
    market = {"local_date": LOCAL_DATE}
    assert issue_eligible(market, IN_WINDOW)
    assert not issue_eligible(market, IN_WINDOW - timedelta(hours=3))
    assert not issue_eligible(market, IN_WINDOW + timedelta(hours=3))


def _seed(tmp_path, *, with_forecast=True, with_price=True):
    store = SQLiteHotStore(tmp_path / "pmus_weather.sqlite")
    recorder = PmusWeatherRecorder(store)
    recorder.initialize()
    calls = PmusWeatherCalls(store)
    calls.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_weather_markets (slug, market_id, "
            "city, kind, local_date, bucket_low_f, bucket_high_f, "
            "station, settlement_source, fee_coefficient, end_date, "
            "discovered_at) VALUES ('tc-temp-nychigh-2026-12-03-gte57lt58f', "
            "'1', 'NYC', 'high', ?, 57, 58, 'KNYC', "
            "'nws_climatological_report_daily', 0.11, "
            "'2026-12-04T10:00:00Z', ?)", (LOCAL_DATE, IN_WINDOW.isoformat()))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_weather_markets"
        ).fetchone()[0]
        if with_price:
            conn.execute(
                "INSERT INTO rival_pmus_weather_market_snapshots "
                "(market_key, snapshot_at, best_bid, best_ask, last_price) "
                "VALUES (?, ?, 0.40, 0.44, NULL)",
                (key, IN_WINDOW.isoformat()))
        if with_forecast:
            conn.execute(
                "INSERT INTO rival_pmus_weather_forecast_snapshots "
                "(station, snapshot_at, target_date, kind, value_f, source) "
                "VALUES ('KNYC', ?, ?, 'high', 57.5, 'nws_gridpoint')",
                (IN_WINDOW.isoformat(), LOCAL_DATE))
    return store, calls


def test_issue_freezes_price_and_features(tmp_path):
    _store, calls = _seed(tmp_path)
    receipt = asyncio.run(calls.issue(now=IN_WINDOW))
    assert receipt["issued"] == 1
    rows = calls.calls()
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL
    assert abs(row["market_price_at_issue"] - 0.42) < 1e-9  # mid 0.40/0.44
    assert row["price_kind"] == "mid"
    assert row["forecast_value_f"] == 57.5
    features = json.loads(row["features_json"])
    assert features["bias_f"] == 0.0
    assert features["bias_source"] == "none_below_min_samples"
    assert features["sigma_source"] == "default_below_min_revisions"
    assert row["features_sha256"]


def test_issue_is_idempotent(tmp_path):
    _store, calls = _seed(tmp_path)
    assert asyncio.run(calls.issue(now=IN_WINDOW))["issued"] == 1
    receipt = asyncio.run(calls.issue(now=IN_WINDOW))
    assert receipt["issued"] == 0
    assert len(calls.calls()) == 1


def test_issue_skips_without_forecast_or_price(tmp_path):
    _store, calls = _seed(tmp_path, with_forecast=False)
    receipt = asyncio.run(calls.issue(now=IN_WINDOW))
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["no_forecast"]
    # separate store for the no-price case
    store_np = SQLiteHotStore(tmp_path / "np.sqlite")
    recorder = PmusWeatherRecorder(store_np)
    recorder.initialize()
    calls_np = PmusWeatherCalls(store_np)
    calls_np.initialize()
    with store_np.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_weather_markets (slug, market_id, "
            "city, kind, local_date, bucket_low_f, bucket_high_f, "
            "station, settlement_source, fee_coefficient, end_date, "
            "discovered_at) VALUES ('tc-temp-nychigh-2026-12-03-lt57f', "
            "'2', 'NYC', 'high', ?, NULL, 56, 'KNYC', "
            "'nws_climatological_report_daily', 0.11, "
            "'2026-12-04T10:00:00Z', ?)", (LOCAL_DATE, IN_WINDOW.isoformat()))
        key = conn.execute(
            "SELECT market_key FROM rival_pmus_weather_markets"
        ).fetchone()[0]
        # empty book snapshot: bid/ask/last all NULL
        conn.execute(
            "INSERT INTO rival_pmus_weather_market_snapshots "
            "(market_key, snapshot_at) VALUES (?, ?)",
            (key, IN_WINDOW.isoformat()))
        conn.execute(
            "INSERT INTO rival_pmus_weather_forecast_snapshots "
            "(station, snapshot_at, target_date, kind, value_f, source) "
            "VALUES ('KNYC', ?, ?, 'high', 55.0, 'nws_gridpoint')",
            (IN_WINDOW.isoformat(), LOCAL_DATE))
    receipt = asyncio.run(calls_np.issue(now=IN_WINDOW))
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["no_market_price"]


def test_issue_outside_window_does_nothing(tmp_path):
    _store, calls = _seed(tmp_path)
    receipt = asyncio.run(
        calls.issue(now=IN_WINDOW + timedelta(days=1)))
    assert receipt["issued"] == 0
    assert calls.calls() == []
