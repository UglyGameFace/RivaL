"""Third-path (venue-wide listing) Polymarket discovery, 2026-12-14 fix.

Measured live 2026-12-14 (probe folder fix-20261214/): the SPX/SPY
Daily Up/Down events were never published for a second straight
trading day (2026-12-11 and 2026-12-14; the old series 10383 / 11303
still top out at 2026-12-10, tag and search empty). The SPY
closes-above ladder, however, RELOCATED: retired after 2026-12-10
under series 11525, it resumed for 2026-12-15 as
``usa500-etf-closes-above-on-december-15-2026`` under new series
13301 -- same markets, same Pyth Equity.US.SPY settlement source.

The fix: the ladder's new series id joins the series table (the old
id stays -- either finding today's event collects it), the relocated
slug joins the slug probes, and a THIRD discovery path scans the
venue-wide daily-close listing, matching candidates by underlying
identity + settlement-source text. A future relocation is then found
with no code change; the row parser's settlement pin still rejects a
same-named market settled from a different source.
"""
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals.stock_thresholds import (
    StockThresholdsRecorder,
    listing_event_for_family,
)
from parlay_bot.storage.hot import SQLiteHotStore

PROBE = (Path(__file__).resolve().parents[2]
         / "rival-stock-prediction-probe-20261201")
FIX = PROBE / "fix-20261214"
FIX11 = PROBE / "fix-20261211"
requires_fix = pytest.mark.skipif(
    not FIX.is_dir(), reason="2026-12-14 fix fixtures not present")
requires_fix11 = pytest.mark.skipif(
    not FIX11.is_dir(), reason="2026-12-11 fix fixtures not present")

LOGGER = "parlay_bot.perpetuals.stock_thresholds"
DEC15 = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)  # Mon 10:00 ET
DEC11 = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)  # Fri 10:00 ET

_BOOK = {"bids": [{"price": "0.50", "size": "10"}],
         "asks": [{"price": "0.52", "size": "4"}],
         "last_trade_price": "0.51"}


def _fix(name):
    return json.loads((FIX / name).read_text())


def _fix11(name):
    return json.loads((FIX11 / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# -- the listing matcher, on the day's real responses -------------------------


@requires_fix
def test_matcher_finds_the_relocated_spy_ladder_and_the_present_names():
    listing = _fix("daily_close_dec15.json")
    ladder = listing_event_for_family(
        listing, underlying="SPY", family="closes_above",
        day=date(2026, 12, 15))
    assert ladder is not None
    assert ladder["slug"] == "usa500-etf-closes-above-on-december-15-2026"
    for underlying in ("NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN",
                       "META"):
        event = listing_event_for_family(
            listing, underlying=underlying, family="dud",
            day=date(2026, 12, 15))
        assert event is not None, underlying
    # The two vanished markets are absent from the venue's own listing.
    assert listing_event_for_family(
        listing, underlying="SPX", family="dud",
        day=date(2026, 12, 15)) is None
    assert listing_event_for_family(
        listing, underlying="SPY", family="dud",
        day=date(2026, 12, 15)) is None


@requires_fix
def test_matcher_never_confuses_spacex_or_the_open_print_product():
    listing = _fix("daily_close_dec15.json")
    spcx = [e for e in listing if e["slug"].startswith("spcx-")]
    assert spcx  # the trap is present in the day's real listing
    assert listing_event_for_family(
        spcx, underlying="SPX", family="dud",
        day=date(2026, 12, 15)) is None
    opens = _fix("series_13312_events.json")
    assert opens[0]["slug"].startswith("usa500-etf-opens-up-or-down")
    assert listing_event_for_family(
        opens, underlying="SPY", family="dud",
        day=date(2026, 12, 15)) is None


@requires_fix
def test_matcher_reads_the_dec10_listing_like_the_other_paths():
    listing = _fix("daily_close_dec10.json")
    spx = listing_event_for_family(
        listing, underlying="SPX", family="dud", day=date(2026, 12, 10))
    assert spx is not None
    assert spx["slug"] == "spx-up-or-down-on-december-10-2026"
    spy = listing_event_for_family(
        listing, underlying="SPY", family="dud", day=date(2026, 12, 10))
    assert spy is not None
    assert spy["slug"] == "spy-up-or-down-on-december-10-2026"
    ladder = listing_event_for_family(
        listing, underlying="SPY", family="closes_above",
        day=date(2026, 12, 10))
    assert ladder is not None
    assert ladder["slug"] == "spy-closes-above-on-december-10-2026"


@requires_fix11
def test_matcher_agrees_with_the_dec11_absence():
    listing = _fix11("gamma_events_tag_dailyclose_dec11.json")
    assert listing_event_for_family(
        listing, underlying="SPX", family="dud",
        day=date(2026, 12, 11)) is None
    assert listing_event_for_family(
        listing, underlying="SPY", family="closes_above",
        day=date(2026, 12, 11)) is None
    assert listing_event_for_family(
        listing, underlying="NVDA", family="dud",
        day=date(2026, 12, 11)) is not None


def test_listing_only_miss_against_two_agreeing_paths_is_quiet(caplog):
    """The non-SPY ladders are weekly multi-strike events, never
    tagged daily-close (measured on the real 2026-12-10 listing), so
    slug+series finding the event while the listing cannot see it is
    the expected shape -- no WARNING, or the alert drowns in noise."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        StockThresholdsRecorder._discovery_alert(
            family="closes_above", underlying="NVDA",
            day=date(2026, 12, 10), via_slug=True, via_series=True,
            via_listing=False, series_events=[], degraded=False)
    assert not caplog.records


def test_listing_only_rescue_is_a_disagreement_warning(caplog):
    """The listing path alone finding an event both named paths
    missed is the relocation signal and must stay loud."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        StockThresholdsRecorder._discovery_alert(
            family="closes_above", underlying="SPY",
            day=date(2026, 12, 15), via_slug=False, via_series=False,
            via_listing=True, series_events=[], degraded=False)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("path disagreement" in m and "via_listing=True" in m
               for m in warnings)
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


# -- capture-level: the 2026-12-15 shape --------------------------------------


def _dec15_handler(request):
    if request.url.path.endswith("/book"):
        return httpx.Response(200, json=_BOOK)
    params = request.url.params
    if "tag_slug" in params:
        return httpx.Response(200, json=_fix("daily_close_dec15.json"))
    if "series_id" in params:
        fixture = {
            "10383": "series_10383_window.json",
            "11303": "series_11303_window.json",
            "11525": "series_11525_window.json",
            "13301": "series_13301_events.json",
        }.get(params["series_id"])
        return httpx.Response(200, json=_fix(fixture) if fixture else [])
    slug = params.get("slug", "")
    if slug == "usa500-etf-closes-above-on-december-15-2026":
        return httpx.Response(
            200, json=_fix("event_usa500etf_closesabove_dec15.json"))
    return httpx.Response(200, json=[])


@requires_fix
async def test_dec15_relocated_ladder_collects_and_the_vanished_pair_alerts(
        tmp_path, caplog):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(_dec15_handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC15)
    # The relocated ladder is collected under its own underlying, all
    # eleven strikes, still pinned to the Pyth SPY feed.
    ladder = [m for m in recorder.markets()
              if m["family"] == "closes_above"]
    assert len(ladder) == 11
    assert {m["underlying"] for m in ladder} == {"SPY"}
    assert {m["settlement_source"] for m in ladder} == \
        {"pyth_equity_us_close"}
    assert receipt["usa500-etf-closes-above-on-december-15-2026"] == {
        "events": 1, "rows": 11}
    # The seven present names collect (here via the listing path).
    duds = {m["underlying"] for m in recorder.markets()
            if m["family"] == "dud"}
    assert duds == {"NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN",
                    "META"}
    # SpaceX was not adopted as SPX.
    assert "SPX" not in {m["underlying"] for m in recorder.markets()}
    # The still-vanished pair alarms; the relocated ladder does not.
    errors = [r.getMessage() for r in caplog.records
              if r.levelno == logging.ERROR]
    assert any("discovery missing" in m and "underlying=SPX" in m
               and "family=dud" in m for m in errors)
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "family=dud" in m for m in errors)
    assert not any("family=closes_above" in m for m in errors)


@requires_fix
async def test_listing_path_still_enforces_the_settlement_pin(
        tmp_path, caplog):
    """A same-shaped ladder settled from a DIFFERENT feed is rejected
    by the row parser, never silently adopted under SPY's name."""
    event = _fix("event_usa500etf_closesabove_dec15.json")
    for market in event[0]["markets"]:
        market["resolutionSource"] = \
            "https://pythdata.app/explore/Equity.US.AAPL%2FUSD"

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if "tag_slug" in params:
            return httpx.Response(200, json=event)
        if params.get("series_id") == "13301":
            return httpx.Response(200, json=event)
        if params.get("slug", "").startswith("usa500-etf-closes-above"):
            return httpx.Response(200, json=event)
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        await recorder.capture_polymarket(client, now=DEC15)
    assert [m for m in recorder.markets()
            if m["underlying"] == "SPY"] == []


@requires_fix
async def test_a_dead_listing_path_degrades_without_a_missing_alarm(
        tmp_path, caplog):
    """The listing path down is a WARNING, never a false 'missing'
    ERROR, and the surviving paths still collect the relocated
    ladder."""

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if "tag_slug" in params:
            return httpx.Response(503, json={})
        if params.get("series_id") == "13301":
            return httpx.Response(
                200, json=_fix("series_13301_events.json"))
        if params.get("slug", "").startswith("usa500-etf-closes-above"):
            return httpx.Response(
                200, json=_fix("event_usa500etf_closesabove_dec15.json"))
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(handler) as client:
            await recorder.capture_polymarket(client, now=DEC15)
    ladder = [m for m in recorder.markets()
              if m["family"] == "closes_above"]
    assert len(ladder) == 11
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("listing path failed" in m for m in warnings)


# -- the 2026-12-17 shape: the USA500 identity gap ---------------------------
#
# Measured live 2026-12-17 (probe folder fix-20261217/): the venue's
# replacement index series are 13313 "USA 500 Daily Up or Down"
# (tagged ``spx``, daily-close tagged, publishing since 2026-12-15)
# and 13314 "USA500 ETF Daily Up or Down" (SPY, publishing since
# 2026-12-15). The ETF kept SPY's exact Pyth settlement pin; the
# index series did NOT keep SPX's -- it settles on a Chainlink US500
# stream whose own rules say it is not the official closing level.
# The listing identity therefore names the USA500 index as SPX, but
# the WSJ source requirement still refuses the Chainlink market:
# identity readiness is not adoption of a different settlement basis.

FIX17 = PROBE / "fix-20261217"
requires_fix17 = pytest.mark.skipif(
    not FIX17.is_dir(), reason="2026-12-17 fix fixtures not present")
DEC17 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # Wed 10:00 ET


def _fix17(name):
    return json.loads((FIX17 / name).read_text())


@requires_fix17
def test_matcher_on_the_real_dec17_listing():
    listing = _fix17("listing-2026-12-17.json")
    # SPY's successor is right there and matches SPY on its own pin.
    spy = listing_event_for_family(
        listing, underlying="SPY", family="dud", day=date(2026, 12, 17))
    assert spy is not None
    assert spy["slug"] == "usa500-etf-up-or-down-on-december-17-2026"
    ladder = listing_event_for_family(
        listing, underlying="SPY", family="closes_above",
        day=date(2026, 12, 17))
    assert ladder is not None
    assert ladder["slug"] == "usa500-etf-closes-above-on-december-17-2026"
    # The USA 500 index event is in the same listing, identity and
    # all -- but it settles on Chainlink, not the WSJ, so SPX stays
    # unmatched: the pin, not the name, is what refuses it.
    assert listing_event_for_family(
        listing, underlying="SPX", family="dud",
        day=date(2026, 12, 17)) is None
    # WSJ source alone never identifies SPX: the listing's other
    # WSJ-settled indices (RUT/NYA/NIK/UKX/DAX/HSI), with everything
    # else removed, still yield no SPX match.
    wsj_only = [e for e in listing
                if any("wsj.com" in (m.get("resolutionSource") or "")
                       for m in e.get("markets") or [])]
    assert wsj_only  # the trap set is present in the real listing
    assert listing_event_for_family(
        wsj_only, underlying="SPX", family="dud",
        day=date(2026, 12, 17)) is None


@requires_fix17
def test_usa500_index_identity_adopts_only_the_wsj_settled_shape():
    """The identity half of the gap is closed: a USA 500 index event
    settling on the WSJ close IS the SPX market. The Chainlink shape
    the venue actually published is not, and the ETF shape is not
    even with a WSJ source pasted in -- it is SPY's product."""
    event = _fix17("slug-usa500-up-or-down-on-december-17-2026.json")[0]
    day = date(2026, 12, 17)
    # As published (Chainlink US500): identity matches, pin refuses.
    assert listing_event_for_family(
        [event], underlying="SPX", family="dud", day=day) is None
    # The same event on the WSJ close (the real 2026-12-10 SPX
    # source): the matcher now returns it as SPX.
    wsj = json.loads(json.dumps(event))
    for market in wsj["markets"]:
        market["resolutionSource"] = "https://www.wsj.com/market-data/stocks"
    matched = listing_event_for_family(
        [wsj], underlying="SPX", family="dud", day=day)
    assert matched is not None
    assert matched["slug"] == "usa500-up-or-down-on-december-17-2026"
    # The ETF event is SPY's even in the listing scan, and pasting a
    # WSJ source into it does not make it the index.
    etf = _fix17("slug-usa500-etf-up-or-down-on-december-17-2026.json")[0]
    assert listing_event_for_family(
        [etf], underlying="SPY", family="dud", day=day) is not None
    etf_wsj = json.loads(json.dumps(etf))
    for market in etf_wsj["markets"]:
        market["resolutionSource"] = \
            "https://www.wsj.com/market-data/stocks"
    assert listing_event_for_family(
        [etf_wsj], underlying="SPX", family="dud", day=day) is None


@requires_fix17
def test_usa500_opens_shape_is_never_the_daily_close():
    """A USA 500 *opens* product (the index sibling of the series
    13312 trap) is the open print, not the daily close -- the opens
    exclusion fires before identity, even with a WSJ source."""
    event = _fix17("slug-usa500-up-or-down-on-december-17-2026.json")[0]
    opens = json.loads(json.dumps(event))
    opens["slug"] = "usa500-opens-up-or-down-on-december-17-2026"
    opens["title"] = "USA 500 Opens Up or Down on December 17?"
    for market in opens["markets"]:
        market["resolutionSource"] = \
            "https://www.wsj.com/market-data/stocks"
    assert listing_event_for_family(
        [opens], underlying="SPX", family="dud",
        day=date(2026, 12, 17)) is None


@requires_fix17
async def test_dec17_spy_dud_collects_via_the_listing_path_only(
        tmp_path, caplog):
    """Production's 2026-12-15/16/17 shape, replayed: the slug and
    series paths know nothing of series 13314, so a SPY row can only
    arrive via the listing scan -- and the Chainlink USA 500 event
    in the same listing collects nothing under SPX's name."""

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if "tag_slug" in params:
            return httpx.Response(
                200, json=_fix17("listing-2026-12-17.json"))
        return httpx.Response(200, json=[])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC17)
    spy = receipt["spy-up-or-down-on-december-17-2026"]
    assert spy["rows"] == 1
    assert spy["via_listing"] is True
    assert spy["via_slug"] is False
    assert spy["via_series"] is False
    rows = [m for m in recorder.markets()
            if m["underlying"] == "SPY" and m["family"] == "dud"]
    assert len(rows) == 1
    assert rows[0]["event_id"] == \
        "usa500-etf-up-or-down-on-december-17-2026"
    assert rows[0]["settlement_source"] == "pyth_equity_us_close"
    # SPX collected nothing: the only index candidate in the listing
    # settles on Chainlink, and no path may adopt it as the WSJ
    # market.
    assert [m for m in recorder.markets()
            if m["underlying"] == "SPX"] == []
    assert receipt["spx-up-or-down-on-december-17-2026"]["rows"] == 0
    # The listing-only SPY rescue stays loud; nothing errors.
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("path disagreement" in m and "underlying=SPY" in m
               and "via_listing=True" in m for m in warnings)
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


# -- capture-level: the 2026-12-11 shape through all three paths --------------


@requires_fix11
async def test_dec11_three_paths_agree_on_the_absence(tmp_path, caplog):
    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_BOOK)
        params = request.url.params
        if "tag_slug" in params:
            return httpx.Response(
                200, json=_fix11("gamma_events_tag_dailyclose_dec11.json"))
        if "series_id" in params:
            fixture = {
                "10383": "gamma_events_series_10383_window_dec1-11.json",
                "11303": "gamma_events_series_11303_window_dec1-11.json",
                "10374": "gamma_events_series_10374_window_dec1-11.json",
                "11525": "gamma_events_series_11525_window_dec1-11.json",
            }.get(params["series_id"])
            return httpx.Response(
                200, json=_fix11(fixture) if fixture else [])
        slug = params.get("slug", "")
        fixture = {
            "spx-up-or-down-on-december-11-2026":
                "gamma_events_slug_spx-up-or-down-on-december-11-2026.json",
            "spy-up-or-down-on-december-11-2026":
                "gamma_events_slug_spy-up-or-down-on-december-11-2026.json",
            "nvda-up-or-down-on-december-11-2026":
                "gamma_events_slug_nvda-up-or-down-on-december-11-2026.json",
            "spy-closes-above-on-december-11-2026":
                "gamma_events_slug_spy-closes-above-on-december-11-2026"
                ".json",
        }.get(slug)
        return httpx.Response(
            200, json=_fix11(fixture) if fixture else [])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _client(handler) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC11)
    errors = [r.getMessage() for r in caplog.records
              if r.levelno == logging.ERROR]
    assert any("discovery missing" in m and "underlying=SPX" in m
               and "family=dud" in m for m in errors)
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "family=dud" in m for m in errors)
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "family=closes_above" in m for m in errors)
    assert receipt["spx-up-or-down-on-december-11-2026"] == {
        "events": 0, "rows": 0, "via_slug": False, "via_series": False,
        "via_listing": False}
    nvda = receipt["nvda-up-or-down-on-december-11-2026"]
    assert nvda["rows"] == 1
    assert nvda["via_listing"] is True
