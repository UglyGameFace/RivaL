"""Geo-relay transport: routing, country gate, failover, all-down parking.

Two fake relays stand in for the operator's home devices. Their /fetch
handler answers with the same Binance payload the direct mock in
test_binance_venues.py serves, so a successful collect through the
transport proves the full seam: health gate -> relay fetch -> verbatim
target response -> unchanged client parsing.
"""
from __future__ import annotations

import urllib.parse

import httpx
import pytest

from parlay_bot.perpetuals.binance_venues import BinanceMarketClient
from parlay_bot.perpetuals.collector import _failure_kind
from parlay_bot.perpetuals.geo_relay import (
    RELAY_USER_AGENT,
    GeoRelayPool,
    GeoRelayTransport,
)
from parlay_bot.perpetuals.hyperliquid import MarketDataError

RELAYS = (("https://relay-one.test", "key-one"),
          ("https://relay-two.test", "key-two"))


def binance_payload(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/fapi/v1/exchangeInfo"):
        return httpx.Response(200, json={"symbols": [
            {"symbol": "BTCUSDT", "status": "TRADING",
             "contractType": "PERPETUAL", "baseAsset": "BTC",
             "quoteAsset": "USDT"},
        ]})
    assert request.url.path.endswith("/fapi/v1/klines")
    start = int(request.url.params["startTime"])
    end = int(request.url.params["endTime"])
    rows = []
    t = start
    while t <= end:
        rows.append([t, "100", "110", "95", "102", "1.25",
                     t + 299_999, "127.50", 4242, "0.50", "63.75", "0"])
        t += 300_000
    return httpx.Response(200, json=rows)


def make_pool(
    *, countries: dict[str, str] | None = None,
    down_hosts: frozenset[str] = frozenset(),
    health_seen: list | None = None,
) -> GeoRelayPool:
    countries = countries or {}

    def health(req: httpx.Request) -> httpx.Response:
        if health_seen is not None:
            health_seen.append(req.headers.get("user-agent"))
        if req.url.host in down_hosts:
            raise httpx.ConnectError("tunnel down", request=req)
        country = countries.get(req.url.host, "DE")
        return httpx.Response(200, json={
            "ok": True, "egress": {"country": country, "city": "Frankfurt"},
        })

    return GeoRelayPool(
        RELAYS,
        health_client=httpx.AsyncClient(transport=httpx.MockTransport(health)),
    )


def relay_client(
    pool: GeoRelayPool, fetch,
) -> BinanceMarketClient:
    transport = GeoRelayTransport(pool, inner=httpx.MockTransport(fetch))
    return BinanceMarketClient(
        client=httpx.AsyncClient(transport=transport),
    )


def make_fetch(*, fail_hosts: frozenset[str] = frozenset(), seen: list | None = None):
    def fetch(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/fetch"
        if seen is not None:
            seen.append((req.url.host, req.headers.get("x-relay-key"),
                         req.headers.get("user-agent")))
        if req.url.host in fail_hosts:
            raise httpx.ConnectError("relay unreachable", request=req)
        target = urllib.parse.unquote(req.url.params["url"])
        return binance_payload(httpx.Request("GET", target))

    return fetch


@pytest.mark.asyncio
async def test_collect_flows_through_up_relay_with_its_key() -> None:
    seen: list = []
    pool = make_pool()
    client = relay_client(pool, make_fetch(seen=seen))
    try:
        batch = await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len(batch.candles) == 48
        assert batch.candles[0].venue == "binance"
        assert batch.candles[0].trades == 4242
        assert seen, "no relay fetch happened"
        assert all(host.endswith(".test") for host, _, _ in seen)
        assert {key for _, key, _ in seen} <= {"key-one", "key-two"}
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.asyncio
async def test_relay_requests_carry_browser_user_agent() -> None:
    # The relays sit behind a Cloudflare zone whose bot rules 403
    # default HTTP-client user agents (measured live 2026-11-30 from
    # the production container). Both /health and /fetch must send
    # the browser-like UA or every relay looks down / blocked.
    health_seen: list = []
    fetch_seen: list = []
    pool = make_pool(health_seen=health_seen)
    client = relay_client(pool, make_fetch(seen=fetch_seen))
    try:
        batch = await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len(batch.candles) == 48
        assert health_seen, "no health probe happened"
        assert all(ua == RELAY_USER_AGENT for ua in health_seen)
        assert fetch_seen, "no relay fetch happened"
        assert all(ua == RELAY_USER_AGENT for _, _, ua in fetch_seen)
        assert "Mozilla" in RELAY_USER_AGENT
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.asyncio
async def test_us_egress_relay_is_gated_out_and_never_fetched() -> None:
    seen: list = []
    pool = make_pool(countries={
        "relay-one.test": "US", "relay-two.test": "US",
    })
    client = relay_client(pool, make_fetch(seen=seen))
    try:
        with pytest.raises(MarketDataError) as excinfo:
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        # A gated-out relay must surface as a network error, which the
        # collector retries next cycle — NOT a blocked status, which
        # would park the venue for days.
        assert _failure_kind(excinfo.value) == "network_error"
        assert seen == []
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.asyncio
async def test_failover_to_second_relay_when_first_dies() -> None:
    seen: list = []
    pool = make_pool()
    client = relay_client(
        pool, make_fetch(fail_hosts=frozenset({"relay-one.test"}), seen=seen),
    )
    try:
        batch = await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert len(batch.candles) == 48
        hosts = [host for host, _, _ in seen]
        assert "relay-two.test" in hosts
        assert pool._up["https://relay-one.test"] is False
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.asyncio
async def test_all_relays_down_is_network_error_not_blocked() -> None:
    pool = make_pool(down_hosts=frozenset({"relay-one.test", "relay-two.test"}))
    client = relay_client(pool, make_fetch())
    try:
        with pytest.raises(MarketDataError) as excinfo:
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert _failure_kind(excinfo.value) == "network_error"
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.asyncio
async def test_relay_passing_through_451_still_classifies_blocked() -> None:
    def fetch(req: httpx.Request) -> httpx.Response:
        return httpx.Response(451, json={"code": 0, "msg": "restricted"})

    pool = make_pool()
    client = relay_client(pool, fetch)
    try:
        with pytest.raises(MarketDataError) as excinfo:
            await client.collect(assets=("BTC",), interval_minutes=5, bars=48)
        assert _failure_kind(excinfo.value) == "blocked"
    finally:
        await client.aclose()
        await pool.aclose()


def test_from_env_absent_single_key_and_mismatch() -> None:
    assert GeoRelayPool.from_env({}) is None
    pool = GeoRelayPool.from_env({
        "RIVAL_GEO_RELAY_URLS": "https://a.test, https://b.test",
        "RIVAL_GEO_RELAY_KEYS": "shared",
    })
    assert pool is not None
    assert pool._relays == (("https://a.test", "shared"),
                            ("https://b.test", "shared"))
    assert GeoRelayPool.from_env({
        "RIVAL_GEO_RELAY_URLS": "https://a.test,https://b.test",
        "RIVAL_GEO_RELAY_KEYS": "one,two,three",
    }) is None


@pytest.mark.asyncio
async def test_venue_clients_accept_relay_pool() -> None:
    from parlay_bot.perpetuals.bybit_venues import BybitMarketClient

    pool = make_pool()
    binance = BinanceMarketClient(relay=pool)
    bybit = BybitMarketClient(relay=pool)
    try:
        # The relay transport rides inside the self-healing transport
        # (PR: perp venue wedge recovery) — the relay still serves
        # every request, and a wedged pool is rebuilt as a fresh
        # GeoRelayTransport instead of failing until a restart.
        from parlay_bot.http_heal import SelfHealingTransport
        for venue in (binance, bybit):
            transport = venue._client._transport
            assert isinstance(transport, SelfHealingTransport)
            assert isinstance(transport._inner, GeoRelayTransport)
    finally:
        await binance.aclose()
        await bybit.aclose()
        await pool.aclose()
