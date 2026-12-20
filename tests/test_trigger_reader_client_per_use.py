"""Trigger scope loops must use the reader's CURRENT HTTP client.

Repro for the residual hole in PR #1071 (measured live 2026-12-20):
the reader rebuilds — and closes — its shared client after repeated
timeouts, but the trigger scope loops captured ``reader._http()``
once at startup. When the self-heal fired live at 19:17:37Z the
captured client was closed under the loops: every fetch_book /
fetch_recheck then raised "client has been closed" and was swallowed
by design — recheck_mid null and the other-side ask unknown on
89.1% of in-bot trigger calls from 19:17:37Z onward (vs 2.0% before),
with the skeptic's drift recheck unable to reject.

This test drives the real ``_trigger_scope_loop`` with a stub reader
whose client is swapped mid-window (the #1071 rebuild): the second
fetch_book/fetch_recheck must be served by the NEW client. On the
captured-client code the loop takes the dead client as a parameter
and the post-rebuild fetches raise RuntimeError.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

from parlay_bot.discord_app import bot as bot_module
from parlay_bot.perpetuals import polymarket_trigger as trigger


def run(coroutine):
    return asyncio.run(coroutine)


def _mock_client(tag, served):
    def handler(request):
        served.append((tag, request.url.path))
        if request.url.path == "/book":
            return httpx.Response(200, json={
                "asset_id": request.url.params["token_id"],
                "market": "cond-1", "bids": [], "asks": []})
        return httpx.Response(200, json={"mid": "0.5"})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False)


class _ReaderStub:
    """Stands in for PolymarketReader: _http() returns the current
    client; rebuild() closes it and installs a fresh one, exactly
    what PR #1071's self-heal does."""

    def __init__(self, served):
        self._served = served
        self._count = 0
        self._client = _mock_client("client-0", served)

    def _http(self):
        return self._client

    async def rebuild(self):
        old, self._count = self._client, self._count + 1
        self._client = _mock_client(f"client-{self._count}", self._served)
        await old.aclose()


def test_scope_loop_fetches_use_current_reader_client(monkeypatch):
    async def main():
        served: list = []
        reader = _ReaderStub(served)
        bot = bot_module.RivalDiscordClient.__new__(
            bot_module.RivalDiscordClient)
        bot.auto_hunt = SimpleNamespace(polymarket=reader)
        bot._note_loop_health = lambda *a, **k: None
        closed = iter([False, True])
        bot.is_closed = lambda: next(closed)

        notice = SimpleNamespace(
            condition_id="cond-1", slug="btc-updown-5m-1",
            up_token_id="tok-up", down_token_id="tok-down",
            resolution_source="src")

        async def fake_notice(window_start, asset, horizon):
            return notice

        bot._trigger_window_notice = fake_notice

        seen = {}

        async def fake_watch_window(challenger, **kwargs):
            fetch_book = kwargs["fetch_book"]
            fetch_recheck = kwargs["fetch_recheck"]
            book, mid = await fetch_book("tok-up")
            assert book["asset_id"] == "tok-up" and mid == 0.5
            seen["recheck_before"] = await fetch_recheck("tok-up")
            await reader.rebuild()
            book, mid = await fetch_book("tok-up")
            assert book["asset_id"] == "tok-up" and mid == 0.5
            seen["recheck_after"] = await fetch_recheck("tok-up")
            return {"outcome": "no_trigger"}

        monkeypatch.setattr(trigger, "watch_window", fake_watch_window)
        coinbase = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=[])),
            trust_env=False)
        await bot._trigger_scope_loop(
            object(), object(), set(), None, coinbase,
            asset="BTC", window_seconds=300)
        await coinbase.aclose()
        return served, seen

    served, seen = run(main())
    assert seen == {"recheck_before": 0.5, "recheck_after": 0.5}
    tags = [tag for tag, _ in served]
    # Both fetches before the rebuild hit client-0; both after hit
    # client-1. A captured client would have raised on the closed
    # client-0 instead of ever reaching client-1.
    assert tags == ["client-0", "client-0", "client-0",
                    "client-1", "client-1", "client-1"]
