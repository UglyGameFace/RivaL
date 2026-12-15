"""Dual-path Polymarket discovery for the stock lane (2026-12-11 fix).

Root cause, measured live 2026-12-11: Polymarket never published the
SPX/SPY Daily Up/Down events for 2026-12-11 (nor the SPY closes-above
ladder): the slug lookup returns [], the venue's own series listings
(10383 / 11303 / 11525) top out at 2026-12-10, the venue-wide
daily-close tag listing for the day has no SPX/SPY event, and the
events' normal creation slot (~13:00Z the prior trading day, the
cadence every single-name event met) passed with nothing created.
The lane's defect was architectural: slug-only discovery recorded the
absence as a normal zero and stayed silent for a whole trading day.

The fix: every family is discovered by the slug path AND by the
venue's series listing (series id + endDate match), reconciled per
cycle. These tests pin the reconciliation from the day's real API
responses (probe folder fix-20261211/) and replay the 2026-12-01
fixtures through the new path.
"""
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals.stock_thresholds import (
    CLOSES_ABOVE_UNDERLYINGS,
    POLY_CLOSES_ABOVE_SERIES,
    POLY_DUD_SERIES,
    StockThresholdsRecorder,
    gamma_event_end_day,
    latest_series_day_before,
    series_event_for_day,
)
from parlay_bot.storage.hot import SQLiteHotStore

PROBE = (Path(__file__).resolve().parents[2]
         / "rival-stock-prediction-probe-20261201")
RAW = PROBE / "raw"
FIX = PROBE / "fix-20261211"
requires_fix = pytest.mark.skipif(
    not FIX.is_dir(), reason="2026-12-11 fix fixtures not present")
requires_raw = pytest.mark.skipif(
    not RAW.is_dir(), reason="probe raw fixtures not present")

LOGGER = "parlay_bot.perpetuals.stock_thresholds"
DEC10 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)  # Thu 10:00 ET
DEC11 = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)  # Fri 10:00 ET

_BOOK = {"bids": [{"price": "0.50", "size": "10"}],
         "asks": [{"price": "0.52", "size": "4"}],
         "last_trade_price": "0.51"}


def _fix(name):
    return json.loads((FIX / name).read_text())


def _raw(name):
    return json.loads((RAW / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# -- spec tables ------------------------------------------------------------


def test_closes_above_series_table_matches_the_ladder_universe():
    assert {s.underlying for s in POLY_CLOSES_ABOVE_SERIES} == \
        set(CLOSES_ABOVE_UNDERLYINGS)
    # Measured live 2026-12-11 from each underlying's 2026-12-10 event;
    # SPY gained a second id on 2026-12-14 when the venue resumed the
    # ladder under series 13301 ("USA500 ETF", same Pyth SPY source).
    ids: dict[str, set[int]] = {}
    for spec in POLY_CLOSES_ABOVE_SERIES:
        ids.setdefault(spec.underlying, set()).add(spec.series_id)
    assert ids == {
        "SPY": {11525, 13301}, "NVDA": {10953}, "AAPL": {10946},
        "MSFT": {10947}, "TSLA": {10952}, "GOOGL": {10949},
        "AMZN": {10948}, "META": {12666}}


# -- pure helpers -------------------------------------------------------------


@requires_fix
def test_missing_alert_keeps_firing_while_the_venue_stays_dark(caplog):
    """A continuing outage must not go quiet after the first miss:
    evaluated for Mon 2026-12-14 against the SPX listing whose last
    event is Thu 2026-12-10, the alert fires again (the series is a
    going concern inside the lookback window, just dark)."""
    spx = _fix("gamma_events_series_10383_window_dec1-11.json")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        StockThresholdsRecorder._discovery_alert(
            family="dud", underlying="SPX", day=date(2026, 12, 14),
            via_slug=False, via_series=False, series_events=spx,
            degraded=False)
    errors = [r.getMessage() for r in caplog.records
              if r.levelno == logging.ERROR]
    assert any("discovery missing" in m and "underlying=SPX" in m
               and "2026-12-10" in m for m in errors)


def test_missing_alert_quiet_when_the_series_is_not_a_going_concern(caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        StockThresholdsRecorder._discovery_alert(
            family="dud", underlying="SPX", day=date(2026, 12, 11),
            via_slug=False, via_series=False, series_events=[],
            degraded=False)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@requires_fix
def test_series_helpers_read_the_captured_listings():
    spx = _fix("gamma_events_series_10383_window_dec1-11.json")
    nvda = _fix("gamma_events_series_10374_window_dec1-11.json")
    assert gamma_event_end_day(spx[-1]) == date(2026, 12, 10)
    assert series_event_for_day(spx, date(2026, 12, 11)) is None
    assert series_event_for_day(spx, date(2026, 12, 10))["slug"] == \
        "spx-up-or-down-on-december-10-2026"
    assert latest_series_day_before(spx, date(2026, 12, 11)) == \
        date(2026, 12, 10)
    assert series_event_for_day(nvda, date(2026, 12, 11))["slug"] == \
        "nvda-up-or-down-on-december-11-2026"
    assert gamma_event_end_day({"endDate": "not-a-date"}) is None
    assert gamma_event_end_day({}) is None


# -- the 2026-12-11 failure shape, replayed through capture -------------------


def _dec11_handler(request):
    if request.url.path.endswith("/book"):
        return httpx.Response(200, json=_BOOK)
    params = request.url.params
    if "series_id" in params:
        fixture = {
            "10383": "gamma_events_series_10383_window_dec1-11.json",
            "11303": "gamma_events_series_11303_window_dec1-11.json",
            "10374": "gamma_events_series_10374_window_dec1-11.json",
            "11525": "gamma_events_series_11525_window_dec1-11.json",
        }.get(params["series_id"])
        return httpx.Response(200, json=_fix(fixture) if fixture else [])
    slug = params.get("slug", "")
    fixture = {
        "spx-up-or-down-on-december-11-2026":
            "gamma_events_slug_spx-up-or-down-on-december-11-2026.json",
        "spy-up-or-down-on-december-11-2026":
            "gamma_events_slug_spy-up-or-down-on-december-11-2026.json",
        "nvda-up-or-down-on-december-11-2026":
            "gamma_events_slug_nvda-up-or-down-on-december-11-2026.json",
        "spy-closes-above-on-december-11-2026":
            "gamma_events_slug_spy-closes-above-on-december-11-2026.json",
    }.get(slug)
    return httpx.Response(200, json=_fix(fixture) if fixture else [])


@requires_fix
async def test_dec11_missing_spx_spy_is_loud_and_nvda_still_collects(
        tmp_path, caplog):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(_dec11_handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC11)
    # The vanished markets are named in ERROR lines the same day.
    errors = [r.getMessage() for r in caplog.records
              if r.levelno == logging.ERROR]
    assert any("discovery missing" in m and "underlying=SPX" in m
               and "family=dud" in m for m in errors)
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "family=dud" in m for m in errors)
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "family=closes_above" in m for m in errors)
    # No other underlying is accused: their series listings are empty
    # in this replay, so there is no publication inside the window.
    assert not any("underlying=NVDA" in m for m in errors)
    # Receipts tell the same story without a sound from NVDA.
    assert receipt["spx-up-or-down-on-december-11-2026"] == {
        "events": 0, "rows": 0, "via_slug": False, "via_series": False,
        "via_listing": False}
    assert receipt["nvda-up-or-down-on-december-11-2026"]["rows"] == 1
    assert receipt["nvda-up-or-down-on-december-11-2026"]["via_slug"] is True
    assert receipt["nvda-up-or-down-on-december-11-2026"]["via_series"] is True
    # And the surviving market really landed, pinned to Pyth.
    markets = recorder.markets()
    assert [m["underlying"] for m in markets] == ["NVDA"]
    assert markets[0]["settlement_source"] == "pyth_equity_us_close"
    assert markets[0]["close_at"] == "2026-12-11T21:00:00Z"


@requires_fix
async def test_series_path_alone_collects_when_the_slug_breaks(
        tmp_path, caplog):
    """Rename resilience: slug returns [] but the series listing has
    today's event -- the market is collected and the disagreement is
    logged, on the real 2026-12-10 SPX payload."""
    spx_window = _fix("gamma_events_series_10383_window_dec1-11.json")

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if params.get("series_id") == "10383":
            return httpx.Response(200, json=spx_window)
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC10)
    assert receipt["spx-up-or-down-on-december-10-2026"]["via_slug"] is False
    assert receipt["spx-up-or-down-on-december-10-2026"]["via_series"] is True
    assert receipt["spx-up-or-down-on-december-10-2026"]["rows"] == 1
    markets = recorder.markets()
    assert len(markets) == 1
    assert markets[0]["underlying"] == "SPX"
    assert markets[0]["settlement_source"] == "wsj_close"
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("path disagreement" in m and "underlying=SPX" in m
               for m in warnings)


@requires_fix
async def test_series_path_still_enforces_the_settlement_pin(
        tmp_path, caplog):
    """If the venue ever moves a market to a different settlement
    source, the series path must NOT silently adopt it: the pin check
    in the row parser rejects it exactly like the slug path does."""
    spx_window = _fix("gamma_events_series_10383_window_dec1-11.json")
    for event in spx_window:
        if event["slug"] == "spx-up-or-down-on-december-10-2026":
            for market in event["markets"]:
                market["resolutionSource"] = \
                    "https://pythdata.app/explore/Equity.US.SPX%2FUSD"

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        if request.url.params.get("series_id") == "10383":
            return httpx.Response(200, json=spx_window)
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        receipt = await recorder.capture_polymarket(client, now=DEC10)
    assert receipt["spx-up-or-down-on-december-10-2026"]["rows"] == 0
    assert recorder.markets() == []


@requires_fix
async def test_a_dead_series_path_degrades_without_a_missing_alarm(
        tmp_path, caplog):
    """One path down is a WARNING, never a false 'missing' ERROR, and
    the surviving slug path still collects."""

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if "series_id" in params:
            return httpx.Response(503, json={})
        slug = params.get("slug", "")
        if slug == "nvda-up-or-down-on-december-11-2026":
            return httpx.Response(
                200, json=_fix(
                    "gamma_events_slug_nvda-up-or-down-on-december-11-2026"
                    ".json"))
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC11)
    assert receipt["nvda-up-or-down-on-december-11-2026"]["rows"] == 1
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("series path failed" in m for m in warnings)


# -- 2026-12-01 replay: the new path finds everything the old one did ---------


@requires_raw
async def test_dec01_replay_series_path_finds_the_spx_event(tmp_path):
    """The Dec-1 SPX event, discovered through the series listing
    alone (slug path disabled), parses to the same WSJ-pinned row the
    slug path produced on day one."""
    event = _raw("gamma_event_spx-up-or-down-on-december-1-2026.json")[0]

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        if request.url.params.get("series_id") == "10383":
            return httpx.Response(200, json=[event])
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    t0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    async with _client(handler) as client:
        receipt = await recorder.capture_polymarket(client, now=t0)
    assert receipt["spx-up-or-down-on-december-1-2026"]["via_series"] is True
    assert receipt["spx-up-or-down-on-december-1-2026"]["rows"] == 1
    markets = recorder.markets()
    assert len(markets) == 1
    assert markets[0]["settlement_source"] == "wsj_close"
    assert markets[0]["series"] == "spx-daily-up-or-down"


@requires_raw
def test_dec01_series_fixtures_carry_the_spec_series_ids():
    """The Dec-1 probe's saved series payloads still name the same
    series ids the spec tables pin -- the second path's identifiers
    are the venue's own, unchanged since day one."""
    for spec in POLY_DUD_SERIES:
        payload = _raw(f"gamma_series_{spec.series_slug}.json")
        assert int(payload[0]["id"]) == spec.series_id
