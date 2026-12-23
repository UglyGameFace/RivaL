"""Every websocket connect must disable permessage-deflate.

The websockets library negotiates permessage-deflate by default, and
the zlib inflation of each compressed frame runs synchronously on the
event loop inside the library's receive path. The loop watchdog's
stall samples put the loop inside
``websockets/extensions/permessage_deflate.py`` decode in ~10% of
>1s stalls (measured live 2026-12-23). Passing ``compression=None``
stops the negotiation; the frames a venue sends are byte-identical
JSON either way, so no consumer's behaviour changes — the inflate
just never happens. PolyBolt's Chainlink socket is deliberately not
covered here (owner-held area); every other connect site is.
"""
import asyncio

import pytest
import websockets

from parlay_bot.perpetuals import kalshi_brti, stream_quotes
from parlay_bot.perpetuals.polymarket_trigger_ws import TriggerFeed


class _BlockingSocket:
    """An async-iterable socket that never delivers a frame."""

    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        await asyncio.Future()  # blocks until the test cancels the task

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Future()  # blocks until the test cancels the task
        raise StopAsyncIteration


class _Connection:
    def __init__(self, socket):
        self._socket = socket

    async def __aenter__(self):
        return self._socket

    async def __aexit__(self, *_args):
        return False


def _recording_connect(calls):
    def connect(url, **kwargs):
        calls.append((url, kwargs))
        return _Connection(_BlockingSocket())
    return connect


async def _until_called(calls):
    for _ in range(200):
        if calls:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("connect was never called")


@pytest.mark.asyncio
async def test_trigger_feed_connect_disables_compression(monkeypatch):
    calls = []
    monkeypatch.setattr(websockets, "connect", _recording_connect(calls))
    feed = TriggerFeed(["1" * 40, "2" * 40], "BTC-USD")
    task = asyncio.create_task(feed._run_stream(
        "clob", "wss://example.invalid/clob", feed._clob_health,
        {"type": "market"}, feed._on_clob_wire, heartbeat_text="PING"))
    try:
        await _until_called(calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls[0][1]["compression"] is None


@pytest.mark.asyncio
async def test_stream_quote_connect_disables_compression(monkeypatch):
    calls = []
    monkeypatch.setattr(stream_quotes.websockets, "connect",
                        _recording_connect(calls))
    hub = stream_quotes.StreamingBookHub(assets=("BTC",))
    task = asyncio.create_task(hub._run("binance"))
    try:
        await _until_called(calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls[0][1]["compression"] is None


@pytest.mark.asyncio
async def test_liquidity_connect_disables_compression(monkeypatch):
    calls = []
    monkeypatch.setattr(stream_quotes.websockets, "connect",
                        _recording_connect(calls))
    hub = stream_quotes.StreamingBookHub(assets=("BTC",))
    task = asyncio.create_task(hub._run_liquidity(
        "binance-depth", "wss://example.invalid/depth"))
    try:
        await _until_called(calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls[0][1]["compression"] is None


@pytest.mark.asyncio
async def test_kalshi_brti_connect_disables_compression(monkeypatch):
    calls = []
    monkeypatch.setattr(kalshi_brti, "connect", _recording_connect(calls))
    monkeypatch.setattr(kalshi_brti, "_parse_rsa_private_key",
                        lambda pem: (0, 0, None))
    monkeypatch.setattr(kalshi_brti, "kalshi_auth_headers",
                        lambda key_id, pem: {})
    client = kalshi_brti.KalshiBRTI(key_id="k", private_key_pem="pem")
    assert client.configured
    task = asyncio.create_task(client.run())
    try:
        await _until_called(calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls[0][1]["compression"] is None
