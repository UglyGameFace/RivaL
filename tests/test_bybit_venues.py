"""Bybit V5 linear perpetual live client: verified instruments, no fake trades.

The mock answers exactly as api.bybit.com does (kline rows newest-first,
the still-forming bar included). Whether the live API is reachable from
the production host at all is proven by the in-container probe, not by
this test: this host's egress is country-blocked (HTTP 403).
"""
from __future__ import annotations

import httpx
import pytest

from parlay_bot.perpetuals.bybit_venues import BybitMarketClient
from parlay_bot.perpetuals.hyperliquid import MarketDataError


def handler(request: httpx.Request) -> httpx.Response:
    assert "authorization" not in request.headers
    assert request.url.host == "api.bybit.com"
    if request.url.path.endswith("/v5/market/instruments-info"):
        return httpx.Response(200, json={
            "retCode": 0, "retMsg": "OK",
            "result": {"category": "linear", "list": [
                {"symbol": "BTCUSDT", "status": "Trading",
                 "contractType": "LinearPerpetual", "baseCoin": "BTC",
                 "quoteCoin": "USDT", "settleCoin": "USDT"},
            ]},
        })
    assert request.url.path.endswith("/v5/market/kline")
    assert request.url.params["category"] == "linear"
    assert request.url.params["symbol"] == "BTCUSDT"
    assert request.url.params["interval"] == "5"
    start = int(request.url.params["start"])
    end = int(request.url.params["end"])
    rows = []
    t = start
    while t <= end:
        rows.append([str(t), "100", "110", "95", "102", "1.25", "127.50"])
        t += 300_000
    rows.reverse()  # Bybit returns newest first.
    return httpx.Response(200, json={
        "retCode": 0, "retMsg": "OK",
        "result": {"symbol": "BTCUSDT", "category": "linear", "list": rows},
    })


@pytest.mark.asyncio
async def test_bybit_collect_sorts_rows_and_never_invents_trades() -> None:
    calls = []

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return handler(req)

    raw = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    client = BybitMarketClient(client=raw)
    try:
        batch = await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len(batch.candles) == 48
        candle = batch.candles[0]
        assert candle.venue == "bybit"
        assert candle.contract == "BTCUSDT"
        assert candle.quote == "USDT"
        assert candle.volume_base == pytest.approx(1.25)
        assert candle.trades == -1  # Klines report no count; -1 = unknown.
        stamps = [c.opened_at for c in batch.candles]
        assert stamps == sorted(stamps) and len(set(stamps)) == 48
        await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len([p for p in calls if "instruments-info" in p]) == 1
        assert len([p for p in calls if "kline" in p]) == 2
    finally:
        await client.aclose()
        await raw.aclose()


@pytest.mark.asyncio
async def test_bybit_403_surfaces_as_blocked_cause() -> None:
    raw = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(403, text="blocked from your country"),
    ))
    client = BybitMarketClient(client=raw)
    try:
        with pytest.raises(MarketDataError) as excinfo:
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        cause = excinfo.value.__cause__
        assert isinstance(cause, httpx.HTTPStatusError)
        assert cause.response.status_code == 403
    finally:
        await client.aclose()
        await raw.aclose()


@pytest.mark.asyncio
async def test_bybit_retcode_error_fails_closed() -> None:
    def reply(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "retCode": 10001, "retMsg": "bad request", "result": {},
        })

    raw = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    client = BybitMarketClient(client=raw)
    try:
        with pytest.raises(MarketDataError):
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
    finally:
        await client.aclose()
        await raw.aclose()
