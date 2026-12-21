"""Perp venue clients: every default-built client rides a
self-healing transport.

Repro for class 6 of the 2026-12-20 client-wedge audit: the eleven
perp venue clients already logged their failures but had no
recovery — a wedged connection pool (the failure PR #1071 fixed for
the Polymarket reader) would fail that venue's reads until a
restart. Each venue's own-built client now rides
parlay_bot.http_heal's transport, which rebuilds the pool after 3
consecutive timeouts; the geo-relay variants rebuild a fresh relay
transport the same way. Injected clients (tests, embedders) are
untouched. The transport's behaviour is proven in
tests/test_http_heal.py; this test guards the wiring.
"""
from __future__ import annotations

import asyncio

import httpx

from parlay_bot.http_heal import SelfHealingTransport
from parlay_bot.perpetuals.additional_venues import DeribitMarketClient
from parlay_bot.perpetuals.binance_venues import BinanceMarketClient
from parlay_bot.perpetuals.bybit_venues import BybitMarketClient
from parlay_bot.perpetuals.dydx import DydxMarketClient
from parlay_bot.perpetuals.final_venues import (
    LighterMarketClient,
    PhemexMarketClient,
)
from parlay_bot.perpetuals.geo_relay import GeoRelayPool
from parlay_bot.perpetuals.hyperliquid import HyperliquidMarketClient
from parlay_bot.perpetuals.next_venues import (
    KucoinMarketClient,
    OkxMarketClient,
)
from parlay_bot.perpetuals.other_venues import (
    BitgetMarketClient,
    GateMarketClient,
)

VENUE_CLIENTS = (
    BitgetMarketClient, GateMarketClient, OkxMarketClient,
    KucoinMarketClient, LighterMarketClient, PhemexMarketClient,
    DeribitMarketClient, HyperliquidMarketClient, DydxMarketClient,
    BinanceMarketClient, BybitMarketClient,
)


def _close(client) -> None:
    asyncio.run(client.aclose())


def test_every_venue_client_heals():
    for cls in VENUE_CLIENTS:
        client = cls()
        try:
            transport = client._client._transport
            assert isinstance(transport, SelfHealingTransport), cls
        finally:
            _close(client)


def test_relay_variants_heal_with_a_fresh_relay_transport():
    pool = GeoRelayPool((("https://relay.invalid", "key"),))
    for cls in (BinanceMarketClient, BybitMarketClient):
        client = cls(relay=pool)
        try:
            transport = client._client._transport
            assert isinstance(transport, SelfHealingTransport), cls
            # The rebuild factory must produce relay transports, not
            # plain ones: the rebuilt inner is a GeoRelayTransport.
            from parlay_bot.perpetuals.geo_relay import GeoRelayTransport
            assert isinstance(transport._inner, GeoRelayTransport), cls
        finally:
            _close(client)


def test_injected_client_is_untouched():
    injected = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        trust_env=False)
    client = BitgetMarketClient(injected)
    assert client._client is injected
    asyncio.run(injected.aclose())
