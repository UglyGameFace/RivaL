"""Stock prediction-market shadow collection (lane slice 1, 2026-12-01).

The collectors mirror the N1 recorders: terms are the venue's own,
settlement pins and fees persist once per market in the dimension
table, snapshots carry only top-of-book numbers, and nothing is ever
guessed. Replay tests parse the probe's saved raw fixtures (60 files
under the probe folder's raw/) and pin the measured facts: series
classification, the date-name slug builder for 2026-12-01, the
WSJ-vs-Pyth settlement split, the two tie rules, the 0.05 taker fee,
Kalshi cursor pagination, and the trading-day gate.
"""
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from parlay_bot.config import Settings
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_CATALOG_SERIES,
    KALSHI_SERIES,
    POLY_DUD_SERIES,
    StockThresholdsRecorder,
    clob_top_of_book,
    is_snapshot_stamp,
    is_trading_day,
    kalshi_market_row,
    parse_yahoo_chart,
    poly_closes_above_slugs,
    poly_dud_slug,
    poly_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

RAW = (Path(__file__).resolve().parents[2]
       / "rival-stock-prediction-probe-20261201" / "raw")
requires_raw = pytest.mark.skipif(
    not RAW.is_dir(), reason="probe raw fixtures not present")

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)  # 10:00 ET, a trading day
DAY = date(2026, 12, 1)

KALSHI_SPEC = {spec.series_ticker: spec for spec in KALSHI_SERIES}
CATALOG_SPEC = {spec.series_ticker: spec for spec in KALSHI_CATALOG_SERIES}
POLY_SPEC = {spec.underlying: spec for spec in POLY_DUD_SERIES}


def _raw(name):
    return json.loads((RAW / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


# -- series maps / slug builder -------------------------------------------


def test_series_maps_cover_the_design_universe():
    assert {s.series_ticker for s in KALSHI_SERIES} == {
        "KXINXDUD", "KXNASDAQDUD", "KXINX", "KXNASDAQ100"}
    assert {s.series_ticker for s in KALSHI_CATALOG_SERIES} == {
        "KXINXU", "KXNASDAQ100U"}
    assert {s.family for s in KALSHI_CATALOG_SERIES} == {"hourly_catalog"}
    assert [(s.underlying, s.series_id) for s in POLY_DUD_SERIES] == [
        ("SPX", 10383), ("SPY", 11303), ("NVDA", 10374), ("TSLA", 10375),
        ("META", 10376), ("GOOGL", 10377), ("AMZN", 10378),
        ("MSFT", 10379), ("AAPL", 10380)]


def test_slug_builder_for_2026_12_01():
    assert poly_dud_slug("SPX", DAY) == "spx-up-or-down-on-december-1-2026"
    assert poly_dud_slug("NVDA", DAY) == "nvda-up-or-down-on-december-1-2026"
    assert poly_dud_slug("GOOGL", DAY) == "googl-up-or-down-on-december-1-2026"
    assert poly_closes_above_slugs("SPY", DAY) == (
        "spy-closes-above-on-december-1-2026",
        "spy-close-above-on-december-1-2026",
        # The venue's relocated ladder slug (series 13301, measured
        # live 2026-12-14; the alias shape is date-generic).
        "usa500-etf-closes-above-on-december-1-2026")
    assert poly_closes_above_slugs("NVDA", DAY)[1] == \
        "nvda-close-above-on-december-1-2026"


def test_current_stamp_floors_to_the_grid():
    from zoneinfo import ZoneInfo

    from parlay_bot.perpetuals.stock_thresholds import current_stamp

    et = ZoneInfo("America/New_York")

    def at(hour, minute, second=0, day=DAY):
        return datetime(day.year, day.month, day.day, hour, minute, second,
                        tzinfo=et)

    assert current_stamp(at(9, 29)) is None
    assert current_stamp(at(9, 30)) == at(9, 30)
    assert current_stamp(at(10, 7, 41)) == at(10, 0)
    assert current_stamp(at(12, 30, 3)) == at(12, 30)
    assert current_stamp(at(15, 0)) == at(15, 0)
    assert current_stamp(at(15, 7, 59)) == at(15, 5)
    assert current_stamp(at(16, 0)) == at(16, 0)
    assert current_stamp(at(16, 20)) == at(16, 0)  # close stamp, once
    assert current_stamp(at(10, 0, day=date(2026, 12, 25))) is None
    assert current_stamp(at(13, 20, day=date(2026, 12, 24))) == \
        at(13, 0, day=date(2026, 12, 24))


def test_config_flags_default_on_for_silent_collection():
    settings = Settings()
    assert settings.rival_stock_lane_enabled is True
    assert settings.rival_stock_collection_seconds == 60


# -- trading-day gate / cadence --------------------------------------------


def test_trading_day_gate():
    assert is_trading_day(date(2026, 12, 1)) is True       # Monday
    assert is_trading_day(date(2026, 12, 25)) is False     # Christmas
    assert is_trading_day(date(2026, 12, 5)) is False      # Saturday
    assert is_trading_day(date(2026, 12, 6)) is False      # Sunday
    assert is_trading_day(date(2026, 7, 3)) is False       # Independence obs.
    assert is_trading_day(date(2027, 12, 24)) is False     # Christmas obs.
    assert is_trading_day(date(2027, 11, 26)) is True      # early close day


def test_snapshot_grid_hybrid_cadence():
    def et(hour, minute, day=DAY):
        from zoneinfo import ZoneInfo
        return datetime(day.year, day.month, day.day, hour, minute,
                        tzinfo=ZoneInfo("America/New_York"))

    assert is_snapshot_stamp(et(9, 30)) is True
    assert is_snapshot_stamp(et(10, 15)) is True
    assert is_snapshot_stamp(et(10, 7)) is False
    assert is_snapshot_stamp(et(15, 0)) is True
    assert is_snapshot_stamp(et(15, 5)) is True
    assert is_snapshot_stamp(et(15, 7)) is False
    assert is_snapshot_stamp(et(16, 0)) is True
    assert is_snapshot_stamp(et(16, 5)) is False
    assert is_snapshot_stamp(et(9, 0)) is False
    # Early close 2026-12-24: grid ends at 13:00.
    assert is_snapshot_stamp(et(13, 0, date(2026, 12, 24))) is True
    assert is_snapshot_stamp(et(13, 5, date(2026, 12, 24))) is False
    # No stamps on a holiday or a Saturday.
    assert is_snapshot_stamp(et(10, 0, date(2026, 12, 25))) is False
    assert is_snapshot_stamp(et(10, 0, date(2026, 12, 5))) is False


# -- Kalshi parsing ----------------------------------------------------------


def _kalshi_market(**overrides):
    market = {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "status": "active",
        "title": "Will the S&P 500 be above 7344.45 on Dec 1, 2026 at 4pm EST?",
        "strike_type": "greater",
        "floor_strike": 7344.45,
        "cap_strike": None,
        "yes_bid_dollars": "0.8000",
        "yes_ask_dollars": "0.9000",
        "no_bid_dollars": "0.0300",
        "no_ask_dollars": "0.1000",
        "last_price_dollars": "0.9300",
        "open_time": "2026-12-01T01:00:00Z",
        "close_time": "2026-12-01T21:00:00Z",
        "rules_primary": "If the end-of-day price is above, resolves Yes.",
        "rules_secondary": "The target is the prior week's close.",
    }
    market.update(overrides)
    return market


def test_kalshi_dud_row_pins_and_terms():
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    assert row["family"] == "dud"
    assert row["strike_low"] == 7344.45 and row["strike_high"] is None
    assert row["settlement_source"] == "venue_published_result"
    assert row["tie_rule"] == "venue_result"
    assert row["fee_rate"] is None  # never invented for Kalshi
    assert row["yes_bid"] == 0.80 and row["last_price"] == 0.93
    assert row["close_at"] == "2026-12-01T21:00:00Z"


def test_kalshi_range_and_hourly_strike_types():
    bracket = kalshi_market_row(KALSHI_SPEC["KXINX"], _kalshi_market(
        ticker="KXINX-26DEC01H1600-B7612", strike_type="between",
        floor_strike=7600, cap_strike=7624.9999))
    assert bracket["strike_type"] == "between"
    assert (bracket["strike_low"], bracket["strike_high"]) == (7600.0, 7624.9999)
    hourly = kalshi_market_row(CATALOG_SPEC["KXINXU"], _kalshi_market(
        ticker="KXINXU-26DEC01H1600-T7519.9999",
        strike_type="greater_or_equal", floor_strike=7520))
    assert hourly["strike_low"] == 7520.0
    assert kalshi_market_row(KALSHI_SPEC["KXINX"], _kalshi_market(
        strike_type="between", cap_strike=None)) is None


# -- Polymarket parsing --------------------------------------------------------


def _poly_event(market):
    return {"slug": "nvda-up-or-down-on-december-1-2026",
            "startDate": "2026-11-30T13:00:00Z",
            "endDate": "2026-12-01T21:00:00Z", "markets": [market]}


def _poly_market(**overrides):
    market = {
        "conditionId": "0xabc",
        "question": "NVIDIA (NVDA) Up or Down on December 1?",
        "description": "Resolves on the Pyth Close.",
        "endDate": "2026-12-01T21:00:00Z",
        "resolutionSource": "https://pythdata.app/explore/Equity.US.NVDA%2FUSD",
        "bestBid": 0.92, "bestAsk": 0.94, "lastTradePrice": 0.93,
        "outcomePrices": "[\"0.925\", \"0.075\"]",
        "clobTokenIds": "[\"111\", \"222\"]",
        "feesEnabled": True, "feeType": "finance_prices_fees",
        "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True,
                        "rebateRate": 0.25},
    }
    market.update(overrides)
    return market


def test_poly_dud_row_pyth_pin_fee_and_tie():
    market = _poly_market()
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                          _poly_event(market), market)
    assert row["settlement_source"] == "pyth_equity_us_close"
    assert row["tie_rule"] == "fifty_fifty"
    assert row["fee_rate"] == 0.05
    assert json.loads(row["fee_schedule_json"])["takerOnly"] is True
    assert row["yes_bid"] == 0.92 and row["last_price"] == 0.925


def test_poly_spx_requires_wsj_and_names_reject_wrong_source():
    spx = _poly_market(
        resolutionSource="https://www.wsj.com/market-data/stocks")
    row = poly_market_row("SPX", "dud", "spx-daily-up-or-down",
                          _poly_event(spx), spx)
    assert row["settlement_source"] == "wsj_close"
    # SPX pinned to Pyth would be a mis-pin: refused, never re-pinned.
    assert poly_market_row("SPX", "dud", "spx-daily-up-or-down",
                           _poly_event(_poly_market()),
                           _poly_market()) is None
    # A name whose source names a different ticker is refused.
    wrong = _poly_market(
        resolutionSource="https://pythdata.app/explore/Equity.US.AAPL%2FUSD")
    assert poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                           _poly_event(wrong), wrong) is None


def test_poly_closes_above_strike_and_no_tie():
    market = _poly_market(
        question="S&P 500 (SPY) closes above $755 on December 1?",
        groupItemTitle="$755",
        resolutionSource="https://pythdata.app/explore/Equity.US.SPY%2FUSD")
    row = poly_market_row("SPY", "closes_above", "spy-daily-close-uo",
                          _poly_event(market), market)
    assert row["strike_low"] == 755.0
    assert row["tie_rule"] == "no"
    assert row["settlement_source"] == "pyth_equity_us_close"


def test_clob_top_of_book_handles_unsorted_levels():
    top = clob_top_of_book({
        "bids": [{"price": "0.01", "size": "10"}, {"price": "0.50", "size": "5"}],
        "asks": [{"price": "0.99", "size": "7"}, {"price": "0.98", "size": "3"}],
        "last_trade_price": "0.93"})
    assert top["yes_bid"] == 0.50 and top["yes_bid_size"] == 5.0
    assert top["yes_ask"] == 0.98 and top["yes_ask_size"] == 3.0
    assert top["last_price"] == 0.93


def test_yahoo_chart_parse_takes_last_close():
    payload = {"chart": {"error": None, "result": [{
        "meta": {"regularMarketPrice": 100.0,
                 "currentTradingPeriod": {"regular": {
                     "start": 1796113800, "end": 1796137200}}},
        "timestamp": [1796113800, 1796114100],
        "indicators": {"quote": [{"close": [99.0, 101.5]}]}}]}}
    parsed = parse_yahoo_chart(payload, "SPY")
    assert parsed["level"] == 101.5
    assert parsed["regular_start"] == 1796113800
    assert parse_yahoo_chart({"chart": {"error": {"code": "x"}}}, "SPY") is None


# -- storage -------------------------------------------------------------------


def test_record_rows_dimension_once_snapshots_each_time(tmp_path):
    store = _store(tmp_path)
    recorder = StockThresholdsRecorder(store)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    written, skipped = recorder.record_rows([row], snapshot_at=T0)
    assert (written, skipped) == (1, 0)
    written, _ = recorder.record_rows(
        [row], snapshot_at=T0 + timedelta(minutes=15))
    assert written == 1
    markets = recorder.markets()
    assert len(markets) == 1
    assert markets[0]["market_key"] >= 1
    assert markets[0]["rules_sha256"]
    snapshots = recorder.snapshots()
    assert len(snapshots) == 2
    assert snapshots[0]["market_key"] == markets[0]["market_key"]
    assert snapshots[0]["yes_ask"] == 0.90
    # Same stamp again: idempotent, no duplicate snapshot.
    written, _ = recorder.record_rows([row], snapshot_at=T0)
    assert written == 0


def test_record_underlyings(tmp_path):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    written = recorder.record_underlyings(
        [{"underlying": "SPY", "level": 750.25, "source": "yahoo_chart"},
         {"underlying": "NVDA", "level": None, "source": "yahoo_chart"}],
        snapshot_at=T0)
    assert written == 1
    rows = recorder.underlying_snapshots()
    assert rows[0]["underlying"] == "SPY" and rows[0]["level"] == 750.25


# -- pagination (mock transport) -------------------------------------------------


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_kalshi_cursor_pagination_walks_pages(tmp_path):
    pages = []

    def handler(request):
        cursor = request.url.params.get("cursor")
        pages.append(cursor)
        if cursor is None:
            return httpx.Response(200, json={
                "markets": [_kalshi_market(ticker=f"T{i}") for i in range(2)],
                "cursor": "next-page"})
        return httpx.Response(200, json={
            "markets": [_kalshi_market(ticker="T9")], "cursor": ""})

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        markets = await recorder._fetch_kalshi_series(
            client, KALSHI_SPEC["KXINXDUD"])
    assert [m["ticker"] for m in markets] == ["T0", "T1", "T9"]
    assert pages == [None, "next-page"]


async def test_catalog_capture_counts_without_snapshot_rows(tmp_path):
    def handler(request):
        return httpx.Response(200, json={
            "markets": [_kalshi_market(
                ticker=f"KXINXU-26DEC01H1600-T{7000 + i}",
                strike_type="greater_or_equal", floor_strike=7000 + i)
                for i in range(3)], "cursor": ""})

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        receipt = await recorder.capture_kalshi(client, now=T0)
    assert receipt["KXINXU"] == {"catalog_only": True, "markets": 3}
    assert recorder.catalog_counts["KXNASDAQ100U"] == 3
    # The mock answers every series with the same payload, so the full
    # series do snapshot -- but no market row may carry the catalog
    # family: hourly markets are enumerated and counted, never stored.
    assert recorder.markets()
    assert all(m["family"] != "hourly_catalog" for m in recorder.markets())


async def test_capture_skips_non_trading_day(tmp_path):
    called = False

    def handler(request):  # pragma: no cover - must never run
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    recorder = StockThresholdsRecorder(_store(tmp_path))
    saturday = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    async with _client(handler) as client:
        receipt = await recorder.capture(client, now=saturday)
    assert receipt == {"trading_day": False}
    assert called is False


# -- replay against the probe's saved raw fixtures --------------------------------


@requires_raw
def test_replay_kalshi_fixtures_classify_and_pin():
    dud = _raw("kalshi_markets_KXINXDUD.json")["markets"]
    assert len(dud) == 1
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], dud[0])
    assert row["market_id"] == "KXINXDUD-26DEC01H1600-T7344.45"
    assert row["strike_low"] == 7344.45
    assert row["close_at"] == "2026-12-01T21:00:00Z"

    ranges = _raw("kalshi_markets_KXINX.json")["markets"]
    assert len(ranges) == 60
    rows = [kalshi_market_row(KALSHI_SPEC["KXINX"], m) for m in ranges]
    assert all(r is not None for r in rows)
    assert any(r["strike_type"] == "between" for r in rows)

    hourly = _raw("kalshi_markets_KXINXU.json")
    assert len(hourly["markets"]) == 200 and hourly["cursor"]  # paged
    first = kalshi_market_row(CATALOG_SPEC["KXINXU"], hourly["markets"][0])
    assert first["strike_type"] == "greater_or_equal"
    assert first["strike_low"] == 7520.0

    book = _raw("kalshi_orderbook_KXINXDUD-26DEC01H1600-T7344.45.json")
    assert book["orderbook_fp"]["yes_dollars"]  # public book shape proven


@requires_raw
def test_replay_gamma_dud_events_pins_fees_ties(tmp_path):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    rows = []
    for underlying, spec in POLY_SPEC.items():
        payload = _raw(
            f"gamma_event_{poly_dud_slug(underlying, DAY)}.json")
        assert len(payload) == 1
        event = payload[0]
        assert event["slug"] == poly_dud_slug(underlying, DAY)
        assert event["endDate"] == "2026-12-01T21:00:00Z"
        for market in event["markets"]:
            row = poly_market_row(underlying, "dud", spec.series_slug,
                                  event, market)
            assert row is not None, underlying
            rows.append(row)
    by_underlying = {r["underlying"]: r for r in rows}
    assert by_underlying["SPX"]["settlement_source"] == "wsj_close"
    assert by_underlying["SPX"]["market_id"] == (
        "0xfada09ed9dbf30a4c1d9803d3ba0e1c6f72e2939c6336fd25e0ed5e6e880c5da")
    for underlying in ("SPY", "NVDA", "AAPL", "MSFT", "TSLA", "GOOGL",
                       "AMZN", "META"):
        assert by_underlying[underlying]["settlement_source"] == \
            "pyth_equity_us_close"
    assert all(r["fee_rate"] == 0.05 for r in rows)
    assert all(r["tie_rule"] == "fifty_fifty" for r in rows)
    written, skipped = recorder.record_rows(rows, snapshot_at=T0)
    assert written == 9 and skipped == 0
    assert len(recorder.markets()) == 9


@requires_raw
def test_replay_gamma_closes_above_ladders():
    spy = _raw("gamma_event_spy-closes-above-on-december-1-2026.json")[0]
    rows = [poly_market_row("SPY", "closes_above", "spy-daily-close-uo",
                            spy, m) for m in spy["markets"]]
    assert len(rows) == 11 and all(r is not None for r in rows)
    assert sorted(r["strike_low"] for r in rows) == [
        705.0, 710.0, 715.0, 720.0, 725.0, 730.0, 735.0, 740.0, 745.0,
        750.0, 755.0]
    assert all(r["tie_rule"] == "no" for r in rows)

    nvda = _raw("gamma_event_nvda-close-above-on-december-1-2026.json")[0]
    rows = [poly_market_row("NVDA", "closes_above",
                            "nvda-multi-strikes-weekly", nvda, m)
            for m in nvda["markets"]]
    assert len(rows) == 5
    assert sorted(r["strike_low"] for r in rows) == [
        140.0, 145.0, 150.0, 155.0, 160.0]


@requires_raw
def test_replay_gamma_series_ids_match_the_spec_table():
    for spec in POLY_SPEC.values():
        payload = _raw(f"gamma_series_{spec.series_slug}.json")
        assert int(payload[0]["id"]) == spec.series_id
        assert payload[0]["slug"] == spec.series_slug


@requires_raw
def test_replay_clob_books_top_of_book():
    for name in ("clob_book_spx_up.json", "clob_book_nvda_up.json"):
        book = _raw(name)
        top = clob_top_of_book(book)
        bids = [float(b["price"]) for b in book["bids"]]
        asks = [float(a["price"]) for a in book["asks"]]
        assert top["yes_bid"] == max(bids)
        assert top["yes_ask"] == min(asks)
