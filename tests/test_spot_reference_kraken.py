"""Kraken joins the SpotReference blend (owner order 2026-12-26).

Measured basis (wide-blend run, re-scored at 2,639 paired windows):
Kraken is the one reachable venue whose prices sit on the settlement
level (+0.26 bp median signed at first read) and whose addition
improved the blend on every pooled measure — median error
0.57 -> 0.43 bp, p99 3.33 -> 2.05 bp, zero >5 bp misses. These tests
pin the venue wiring: Ticker book parsing stamped by the server
HTTP Date under the shared 15 s freshness gate, OHLC candle parsing
into the shared clean_candles gate, error payloads abstaining, and
combine() treating kraken as a full quorum member.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from itertools import pairwise

import httpx

from parlay_bot.perpetuals import spot_reference
from parlay_bot.perpetuals.spot_reference import SpotReference, combine


def run(coroutine):
    return asyncio.run(coroutine)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                             trust_env=False)


def _date_header(when: datetime) -> dict:
    return {"Date": format_datetime(when)}


def _ticker_payload(bid="100.0", ask="100.2"):
    return {"error": [], "result": {"XXBTZUSD": {
        "a": [ask, "1", "1.500"], "b": [bid, "2", "2.500"],
        "c": ["100.1", "0.100"], "v": ["10", "20"], "p": ["100.0", "100.0"],
        "t": [5, 9], "l": ["99.0", "99.0"], "h": ["101.0", "101.0"],
        "o": ["100.0", "100.0"]}}}


def test_kraken_book_parses_ticker_as_http_snapshot():
    def handler(request):
        assert request.url.host == "api.kraken.com"
        assert request.url.params["pair"] == "XBTUSD"
        return httpx.Response(200, json=_ticker_payload(),
                              headers=_date_header(datetime.now(UTC)))

    async def main():
        reference = SpotReference(client=_client(handler))
        source = await reference._source("kraken", "BTC", candles=[(0, 1.0, 1.0)])
        assert source is not None
        assert source["price"] == 100.1
        assert source["clock"] == "http-snapshot"
        assert source["microprice"] is not None

    run(main())


def test_kraken_book_error_payload_abstains():
    def handler(request):
        return httpx.Response(200, json={"error": ["EQuery:Invalid asset pair"]},
                              headers=_date_header(datetime.now(UTC)))

    async def main():
        reference = SpotReference(client=_client(handler))
        assert await reference._source("kraken", "BTC", candles=[(0, 1.0, 1.0)]) is None

    run(main())


def test_kraken_book_cached_one_second_still_fresh():
    """Kraken's edge cache serves Age 1 on a response generated a
    second ago (measured live 2026-12-26); the Date-based 15 s gate
    is the freshness bound, so an Age header alone never abstains."""
    def handler(request):
        headers = _date_header(datetime.now(UTC))
        headers["Age"] = "1"
        return httpx.Response(200, json=_ticker_payload(), headers=headers)

    async def main():
        reference = SpotReference(client=_client(handler))
        source = await reference._source("kraken", "BTC", candles=[(0, 1.0, 1.0)])
        assert source is not None
        assert source["price"] == 100.1

    run(main())


def test_kraken_book_stale_snapshot_abstains():
    def handler(request):
        stale = datetime.now(UTC) - timedelta(seconds=60)
        return httpx.Response(200, json=_ticker_payload(), headers=_date_header(stale))

    async def main():
        reference = SpotReference(client=_client(handler))
        assert await reference._source("kraken", "BTC", candles=[(0, 1.0, 1.0)]) is None

    run(main())


def _ohlc_payload(count=130):
    last_closed = int(datetime.now(UTC).timestamp()) // 60 * 60 - 60
    first = last_closed - (count - 1) * 60
    rows = [[first + i * 60, "100.0", "101.0", "99.0", "100.5",
             "100.2", "1.0", 3] for i in range(count)]
    return {"error": [], "result": {"XXBTZUSD": rows, "last": last_closed}}


def test_kraken_candles_parse_into_clean_bars():
    def handler(request):
        assert request.url.params["pair"] == "XBTUSD"
        assert request.url.params["interval"] == "1"
        return httpx.Response(200, json=_ohlc_payload())

    async def main():
        reference = SpotReference(client=_client(handler))
        bars = await reference._bars("kraken", "BTC")
        assert bars is not None
        assert len(bars) == 130
        assert bars[0][1] == 100.0 and bars[0][2] == 100.5
        assert all(b[0] - a[0] == 60 for a, b in pairwise(bars))

    run(main())


def test_kraken_candles_error_payload_abstains():
    def handler(request):
        return httpx.Response(200, json={"error": ["EGeneral:Invalid arguments"]})

    async def main():
        reference = SpotReference(client=_client(handler))
        assert await reference._bars("kraken", "BTC") is None

    run(main())


def _source(price, base_t, *, clock="book"):
    candles = [(base_t + i * 60, price, price) for i in range(130)]
    return {"price": price, "microprice": price, "at": datetime.now(UTC),
            "candles": candles, "clock": clock}


def test_combine_counts_kraken_toward_quorum_and_median():
    base_t = int(datetime.now(UTC).timestamp()) // 60 * 60 - 130 * 60
    opens = datetime.fromtimestamp(base_t, UTC)
    sources = {
        "coinbase": _source(100.0, base_t),
        "bitstamp": _source(100.2, base_t),
        "kraken": _source(100.4, base_t, clock="http-snapshot"),
        "gemini": None,
        "bitfinex": None,
    }
    now = datetime.now(UTC)
    combined = combine(sources, opens=opens, now=now)
    assert combined is not None
    assert combined["price"] == 100.2
    assert set(combined["sources"]) == {"coinbase", "bitstamp", "kraken"}
    assert "kraken" in spot_reference.VENUES
