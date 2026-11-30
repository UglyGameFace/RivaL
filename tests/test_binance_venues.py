"""Binance USD-M live client: real trade counts, verified instruments.

The mock answers exactly as fapi.binance.com does (klines as positional
rows, the still-forming bar included). Whether the live API is reachable
from the production host at all is proven by the in-container probe, not
by this test: this VM's egress is region-blocked (HTTP 451).
"""
from __future__ import annotations

import httpx
import pytest

from parlay_bot.perpetuals.binance_venues import BinanceMarketClient
from parlay_bot.perpetuals.hyperliquid import MarketDataError


def handler(request: httpx.Request) -> httpx.Response:
    assert "authorization" not in request.headers
    assert request.url.host == "fapi.binance.com"
    if request.url.path.endswith("/fapi/v1/exchangeInfo"):
        return httpx.Response(200, json={"symbols": [
            {"symbol": "BTCUSDT", "status": "TRADING",
             "contractType": "PERPETUAL", "baseAsset": "BTC",
             "quoteAsset": "USDT"},
        ]})
    assert request.url.path.endswith("/fapi/v1/klines")
    assert request.url.params["symbol"] == "BTCUSDT"
    assert request.url.params["interval"] == "5m"
    start = int(request.url.params["startTime"])
    end = int(request.url.params["endTime"])
    rows = []
    t = start
    while t <= end:
        rows.append([t, "100", "110", "95", "102", "1.25",
                     t + 299_999, "127.50", 4242, "0.50", "63.75", "0"])
        t += 300_000
    # The still-forming bar at the cutoff: returned by a lax mock, must be
    # dropped by the client, never stored as a completed candle.
    rows.append([end + 1, "102", "103", "101", "102.5", "0.10",
                 end + 300_000, "10.25", 7, "0.05", "5.12", "0"])
    return httpx.Response(200, json=rows)


@pytest.mark.asyncio
async def test_binance_collect_stores_reported_trades_and_drops_forming_bar() -> None:
    calls = []

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return handler(req)

    raw = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    client = BinanceMarketClient(client=raw)
    try:
        batch = await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len(batch.candles) == 48
        candle = batch.candles[0]
        assert candle.venue == "binance"
        assert candle.contract == "BTCUSDT"
        assert candle.quote == "USDT"
        assert candle.volume_base == pytest.approx(1.25)
        assert candle.trades == 4242  # The venue's real count, stored as-is.
        stamps = [c.opened_at for c in batch.candles]
        assert stamps == sorted(stamps) and len(set(stamps)) == 48
        # Instrument verification is cached: a second collect within the
        # TTL must not repeat the exchangeInfo request.
        await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len([p for p in calls if "exchangeInfo" in p]) == 1
        assert len([p for p in calls if "klines" in p]) == 2
    finally:
        await client.aclose()
        await raw.aclose()


@pytest.mark.asyncio
async def test_binance_451_surfaces_as_blocked_cause() -> None:
    raw = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(451, json={"code": 0, "msg": "restricted location"}),
    ))
    client = BinanceMarketClient(client=raw)
    try:
        with pytest.raises(MarketDataError) as excinfo:
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        cause = excinfo.value.__cause__
        assert isinstance(cause, httpx.HTTPStatusError)
        assert cause.response.status_code == 451
    finally:
        await client.aclose()
        await raw.aclose()
