"""Stock lane book depth + volume collection (depth slice, 2026-12-09).

The PR #897 data audit measured book depth/volume as the one input
family that existed nowhere in the lane. These tests pin: the fixed-
shape depth summary (bands around the touch, never a raw dump), the
Kalshi NO-bid -> YES-ask inversion, the venues' string-encoded volume
fields, the availability split (a fetched empty book / a reported 0.0
volume is data; a failed fetch is depth_available=0 with NULL bands),
DUD-only capture wiring, and the 35-day retention registration.
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    StockThresholdsRecorder,
    clob_depth_summary,
    depth_summary,
    kalshi_depth_summary,
    kalshi_market_row,
    kalshi_volume_fields,
    poly_volume_fields,
)
from parlay_bot.storage.hot import SQLiteHotStore

RAW = (Path(__file__).resolve().parents[2]
       / "rival-stock-prediction-probe-20261201" / "raw")
requires_raw = pytest.mark.skipif(
    not RAW.is_dir(), reason="probe raw fixtures not present")

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)  # 10:00 ET, a trading day

KALSHI_SPEC = {spec.series_ticker: spec for spec in KALSHI_SERIES}


def _raw(name):
    return json.loads((RAW / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


# -- depth summary math --------------------------------------------------------


def test_depth_summary_bands_around_the_touch():
    summary = depth_summary(
        bids=[(0.50, 10.0), (0.49, 5.0), (0.47, 7.0), (0.44, 3.0)],
        asks=[(0.52, 4.0), (0.55, 6.0), (0.60, 2.0)])
    assert summary["bid_levels"] == 4 and summary["ask_levels"] == 3
    # Bids: within 2c of 0.50 -> 0.50+0.49; within 5c -> +0.47; total all.
    assert summary["bid_size_2c"] == 15.0
    assert summary["bid_size_5c"] == 22.0
    assert summary["bid_size_all"] == 25.0
    # Asks: within 2c of 0.52 -> 0.52 only; within 5c -> +0.55; total all.
    assert summary["ask_size_2c"] == 4.0
    assert summary["ask_size_5c"] == 10.0
    assert summary["ask_size_all"] == 12.0


def test_depth_summary_empty_side_is_a_real_zero():
    summary = depth_summary(bids=[], asks=[(0.52, 4.0)])
    assert summary["bid_levels"] == 0
    assert summary["bid_size_2c"] == 0.0 and summary["bid_size_all"] == 0.0
    assert summary["ask_levels"] == 1


def test_kalshi_depth_summary_inverts_no_bids_to_yes_asks():
    summary = kalshi_depth_summary({"orderbook_fp": {
        "yes_dollars": [["0.80", "50.00"], ["0.87", "13.00"]],
        "no_dollars": [["0.03", "83.02"], ["0.04", "29.76"]]}})
    assert summary["bid_levels"] == 2 and summary["ask_levels"] == 2
    assert summary["bid_size_all"] == 63.0
    # NO bids at 0.03/0.04 are YES asks at 0.97/0.96; best ask 0.96,
    # both levels sit within 2c of it.
    assert summary["ask_size_2c"] == pytest.approx(112.78)
    assert summary["ask_size_all"] == pytest.approx(112.78)
    assert kalshi_depth_summary({}) is None
    assert kalshi_depth_summary({"orderbook_fp": None}) is None
    assert clob_depth_summary(None) is None
    assert clob_depth_summary("nope") is None


@requires_raw
def test_replay_kalshi_orderbook_fixture():
    summary = kalshi_depth_summary(
        _raw("kalshi_orderbook_KXINXDUD-26DEC01H1600-T7344.45.json"))
    assert summary["bid_levels"] == 5 and summary["ask_levels"] == 5
    assert summary["bid_size_all"] == pytest.approx(734.6)
    assert summary["ask_size_all"] == pytest.approx(482.78)
    assert summary["bid_size_2c"] == pytest.approx(658.6)


@requires_raw
def test_replay_clob_book_fixtures():
    spx = clob_depth_summary(_raw("clob_book_spx_up.json"))
    assert spx["bid_levels"] == 30 and spx["ask_levels"] == 5
    assert spx["bid_size_all"] == pytest.approx(252491.15)
    nvda = clob_depth_summary(_raw("clob_book_nvda_up.json"))
    assert nvda["bid_levels"] == 25 and nvda["ask_levels"] == 5
    assert nvda["ask_size_all"] == pytest.approx(2632.02)


# -- volume fields ---------------------------------------------------------------


def test_kalshi_volume_fields_parse_string_encoded_numbers():
    fields = kalshi_volume_fields({
        "volume_fp": "1702.35", "volume_24h_fp": "1692.35",
        "open_interest_fp": "1360.40"})
    assert fields == {"volume_available": 1, "volume": 1702.35,
                      "volume_24h": 1692.35, "open_interest": 1360.40,
                      "liquidity": None}
    # A reported 0.0 is data (market not yet trading), not a gap.
    zero = kalshi_volume_fields({"volume_fp": 0.0})
    assert zero["volume_available"] == 1 and zero["volume"] == 0.0
    # Absent or unparseable is a gap.
    assert kalshi_volume_fields({})["volume_available"] == 0
    assert kalshi_volume_fields({"volume_fp": "n/a"})["volume"] is None
    assert kalshi_volume_fields(None)["volume_available"] == 0


def test_poly_volume_fields_and_no_open_interest():
    fields = poly_volume_fields({
        "volume": "12763.827502", "volume24hr": 12769.627502,
        "liquidity": 21972.6207})
    assert fields["volume_available"] == 1
    assert fields["volume"] == pytest.approx(12763.827502)
    assert fields["volume_24h"] == pytest.approx(12769.627502)
    assert fields["liquidity"] == pytest.approx(21972.6207)
    # Polymarket exposes no open interest: None, never a fabricated 0.
    assert fields["open_interest"] is None
    assert poly_volume_fields({})["volume_available"] == 0


@requires_raw
def test_replay_volume_fixtures():
    market = _raw("kalshi_markets_KXINXDUD.json")["markets"][0]
    fields = kalshi_volume_fields(market)
    assert fields["volume"] == pytest.approx(1702.35)
    assert fields["open_interest"] == pytest.approx(1360.40)
    event = _raw("gamma_event_spx-up-or-down-on-december-1-2026.json")
    event = event[0] if isinstance(event, list) else event
    poly = poly_volume_fields(event["markets"][0])
    assert poly["volume"] == pytest.approx(12763.827502)
    assert poly["liquidity"] == pytest.approx(21972.6207)


# -- storage ---------------------------------------------------------------------


def _kalshi_market(**overrides):
    market = {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "status": "active",
        "title": "Will the S&P 500 be above 7344.45 on Dec 1, 2026?",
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
        "volume_fp": "1702.35", "volume_24h_fp": "1692.35",
        "open_interest_fp": "1360.40",
    }
    market.update(overrides)
    return market


def _record_dud_market(recorder):
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    recorder.record_rows([row], snapshot_at=T0)
    return row


def test_record_book_snapshots_round_trip_and_idempotent(tmp_path):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    _record_dud_market(recorder)
    entry = {"venue": "kalshi",
             "market_id": "KXINXDUD-26DEC01H1600-T7344.45",
             "depth_available": 1, "volume_available": 1,
             **kalshi_depth_summary({"orderbook_fp": {
                 "yes_dollars": [["0.87", "13.00"]],
                 "no_dollars": [["0.03", "83.02"]]}}),
             **kalshi_volume_fields(_kalshi_market())}
    assert recorder.record_book_snapshots([entry], snapshot_at=T0) == 1
    # Same stamp again: idempotent.
    assert recorder.record_book_snapshots([entry], snapshot_at=T0) == 0
    rows = recorder.book_snapshots()
    assert len(rows) == 1
    assert rows[0]["bid_size_all"] == 13.0
    assert rows[0]["ask_size_all"] == pytest.approx(83.02)
    assert rows[0]["volume"] == pytest.approx(1702.35)
    assert rows[0]["open_interest"] == pytest.approx(1360.40)
    assert rows[0]["liquidity"] is None
    # Next stamp lands as a second row keyed to the same market.
    assert recorder.record_book_snapshots(
        [entry], snapshot_at=T0 + timedelta(minutes=15)) == 1
    assert len(recorder.book_snapshots()) == 2


def test_record_book_snapshots_availability_split(tmp_path):
    recorder = StockThresholdsRecorder(_store(tmp_path))
    _record_dud_market(recorder)
    base = {"venue": "kalshi",
            "market_id": "KXINXDUD-26DEC01H1600-T7344.45"}
    # Fetch failed: flags 0, band + volume columns stay NULL.
    gap = {**base, "depth_available": 0, "volume_available": 0}
    assert recorder.record_book_snapshots([gap], snapshot_at=T0) == 1
    # Fetched empty book + reported zero volume: real zeros, not NULLs.
    empty = {**base, "depth_available": 1, "volume_available": 1,
             "volume": 0.0, "volume_24h": 0.0, "open_interest": 0.0,
             **depth_summary([], [])}
    assert recorder.record_book_snapshots(
        [empty], snapshot_at=T0 + timedelta(minutes=15)) == 1
    rows = recorder.book_snapshots()
    assert rows[0]["depth_available"] == 0
    assert rows[0]["bid_size_all"] is None and rows[0]["volume"] is None
    assert rows[1]["depth_available"] == 1
    assert rows[1]["bid_size_all"] == 0.0 and rows[1]["volume"] == 0.0
    # An entry for a market that was never recorded is skipped.
    unknown = {**base, "market_id": "NOPE-1", "depth_available": 0,
               "volume_available": 0}
    assert recorder.record_book_snapshots(
        [unknown], snapshot_at=T0 + timedelta(minutes=30)) == 0


def test_book_snapshots_table_registered_for_35_day_retention():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_stock_book_snapshots", 35) in entries


# -- capture wiring (mock transport) ----------------------------------------------


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


_KALSHI_BOOK = {"orderbook_fp": {
    "yes_dollars": [["0.80", "50.00"], ["0.87", "13.00"]],
    "no_dollars": [["0.03", "83.02"], ["0.04", "29.76"]]}}


async def test_capture_kalshi_writes_book_rows_for_dud_only(tmp_path):
    def handler(request):
        if request.url.path.endswith("/orderbook"):
            return httpx.Response(200, json=_KALSHI_BOOK)
        series = request.url.params.get("series_ticker")
        market = _kalshi_market(
            ticker=f"{series}-26DEC01H1600-T7344.45",
            event_ticker=f"{series}-26DEC01H1600")
        return httpx.Response(200, json={"markets": [market], "cursor": ""})

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        receipt = await recorder.capture_kalshi(client, now=T0)
    assert receipt["KXINXDUD"]["book_rows"] == 1
    assert receipt["KXNASDAQDUD"]["book_rows"] == 1
    # Range series snapshot as before but grow no book rows.
    assert "book_rows" not in receipt["KXINX"]
    rows = recorder.book_snapshots()
    assert len(rows) == 2
    assert all(r["depth_available"] == 1 for r in rows)
    assert all(r["volume"] == pytest.approx(1702.35) for r in rows)
    assert rows[0]["bid_size_all"] == 63.0
    assert rows[0]["ask_size_all"] == pytest.approx(112.78)


async def test_capture_kalshi_book_failure_records_the_gap(tmp_path):
    def handler(request):
        if request.url.path.endswith("/orderbook"):
            return httpx.Response(500, json={})
        series = request.url.params.get("series_ticker")
        market = _kalshi_market(
            ticker=f"{series}-26DEC01H1600-T7344.45",
            event_ticker=f"{series}-26DEC01H1600")
        return httpx.Response(200, json={"markets": [market], "cursor": ""})

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        await recorder.capture_kalshi(client, now=T0)
    rows = recorder.book_snapshots()
    assert len(rows) == 2
    # The row exists, the gap is explicit, and volume (which rides the
    # markets payload) still landed.
    assert all(r["depth_available"] == 0 for r in rows)
    assert all(r["bid_size_all"] is None for r in rows)
    assert all(r["volume_available"] == 1 for r in rows)


def _poly_event_for(slug):
    ticker = slug.split("-up-or-down-")[0].upper()
    if ticker == "SPX":
        source = "https://www.wsj.com/market-data/stocks"
    else:
        source = f"https://pythdata.app/explore/Equity.US.{ticker}%2FUSD"
    market = {
        "conditionId": f"0x{ticker.lower()}",
        "question": f"{ticker} Up or Down on December 1?",
        "description": "Resolves on the close.",
        "endDate": "2026-12-01T21:00:00Z",
        "resolutionSource": source,
        "bestBid": 0.92, "bestAsk": 0.94, "lastTradePrice": 0.93,
        "outcomePrices": "[\"0.925\", \"0.075\"]",
        "clobTokenIds": "[\"111\", \"222\"]",
        "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True},
        "volume": 1000.5, "volume24hr": 900.25, "liquidity": 5000.0,
    }
    return {"slug": slug, "startDate": "2026-11-30T13:00:00Z",
            "endDate": "2026-12-01T21:00:00Z", "markets": [market]}


_CLOB_BOOK = {"bids": [{"price": "0.50", "size": "10"},
                       {"price": "0.49", "size": "5"}],
              "asks": [{"price": "0.52", "size": "4"}],
              "last_trade_price": "0.51"}


async def test_capture_polymarket_writes_book_rows_with_volume(tmp_path):
    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json=_CLOB_BOOK)
        slug = request.url.params.get("slug", "")
        if "up-or-down" not in slug:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[_poly_event_for(slug)])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        receipt = await recorder.capture_polymarket(client, now=T0)
    assert receipt["_total"]["book_rows"] == 9
    rows = recorder.book_snapshots()
    assert len(rows) == 9
    assert all(r["depth_available"] == 1 for r in rows)
    assert all(r["volume"] == pytest.approx(1000.5) for r in rows)
    assert all(r["liquidity"] == pytest.approx(5000.0) for r in rows)
    assert all(r["open_interest"] is None for r in rows)
    assert rows[0]["bid_size_all"] == 15.0
    assert rows[0]["ask_size_all"] == 4.0
    # The top-of-book snapshot still lands from the same fetch.
    assert recorder.snapshots()


async def test_capture_polymarket_book_failure_records_the_gap(tmp_path):
    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(500, json={})
        slug = request.url.params.get("slug", "")
        if "up-or-down" not in slug:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[_poly_event_for(slug)])

    recorder = StockThresholdsRecorder(_store(tmp_path))
    async with _client(handler) as client:
        await recorder.capture_polymarket(client, now=T0)
    rows = recorder.book_snapshots()
    assert len(rows) == 9
    assert all(r["depth_available"] == 0 for r in rows)
    assert all(r["ask_size_all"] is None for r in rows)
    assert all(r["volume_available"] == 1 for r in rows)
