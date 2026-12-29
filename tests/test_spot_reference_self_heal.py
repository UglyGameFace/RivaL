"""SpotReference: a wedged shared client is rebuilt, and failures
are no longer silent.

Repro for class 4 of the 2026-12-20 client-wedge audit:
SpotReference lazily creates one httpx client and keeps it forever;
every failure — including a pool wedged at 100% timeouts — returned
None with no logging at all, indistinguishable from a venue simply
abstaining. The fix mirrors PR #1071's reader self-heal (rebuild
after 3 consecutive timeouts, WARNING on rebuild) and surfaces every
swallowed source failure at WARNING, except the by-design post-block
cooldown.
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from parlay_bot.perpetuals import spot_reference
from parlay_bot.perpetuals.spot_reference import SpotReference


def run(coroutine):
    return asyncio.run(coroutine)


def _patch_client_factory(monkeypatch, handlers):
    """Each new client takes the next handler; the last repeats."""
    real_client = httpx.AsyncClient
    queue = list(handlers)

    def factory(*args, **kwargs):
        handler = queue.pop(0) if len(queue) > 1 else queue[0]
        kwargs.pop("transport", None)
        return real_client(
            transport=httpx.MockTransport(handler),
            timeout=kwargs.get("timeout"),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=False)

    monkeypatch.setattr(spot_reference.httpx, "AsyncClient", factory)


def _timeout_handler(request):
    raise httpx.ReadTimeout("wedged pool", request=request)


def _book_handler(request):
    return httpx.Response(200, json={
        "time": "2026-12-20T00:00:00.000Z",
        "bids": [["100.0", "1.0"]], "asks": [["100.1", "1.0"]]})


def test_client_rebuilt_after_repeated_timeouts(monkeypatch, caplog):
    async def main():
        _patch_client_factory(
            monkeypatch, [_timeout_handler, _book_handler])
        reference = SpotReference()
        first = reference._http()
        for _ in range(3):
            try:
                await reference._get(
                    "coinbase", "BTC", "https://example.invalid/book")
            except httpx.TimeoutException:
                pass
            else:  # pragma: no cover - the script only times out
                raise AssertionError("expected a timeout")
        response = await reference._get(
            "coinbase", "BTC", "https://example.invalid/book")
        assert response.status_code == 200
        assert reference._http() is not first
        await reference.aclose()

    with caplog.at_level(
            logging.WARNING,
            logger="parlay_bot.perpetuals.spot_reference"):
        run(main())
    assert any("SpotReference HTTP client rebuilt after 3" in r.message
               for r in caplog.records)


def test_injected_client_is_never_rebuilt(monkeypatch):
    async def main():
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(_timeout_handler),
            trust_env=False)
        reference = SpotReference(client)
        for _ in range(4):
            try:
                await reference._get(
                    "coinbase", "BTC", "https://example.invalid/book")
            except httpx.TimeoutException:
                pass
        # An injected client belongs to its owner: untouched.
        assert reference._http() is client
        await client.aclose()

    run(main())


def test_failures_logged_but_cooldown_silent(monkeypatch, caplog):
    async def main():
        _patch_client_factory(monkeypatch, [_timeout_handler])
        reference = SpotReference()
        result = await reference._bars("coinbase", "BTC")
        assert result is None
        # By-design cooldown: blocked source, no WARNING.
        reference._blocked[("coinbase", "BTC")] = time.monotonic() + 60
        result = await reference._bars("coinbase", "BTC")
        assert result is None
        await reference.aclose()

    with caplog.at_level(
            logging.WARNING,
            logger="parlay_bot.perpetuals.spot_reference"):
        run(main())
        warnings = [r for r in caplog.records
                    if "SpotReference candles failed" in r.message]
    assert len(warnings) == 1
    assert "venue=coinbase" in warnings[0].message
    assert "error=ReadTimeout" in warnings[0].message


def test_get_counts_a_single_timeout_with_its_host(monkeypatch, caplog):
    """Step 0 of the loop-stall fix: one timeout completes no streak
    and rebuilds nothing, so the failure counter alone used to miss
    it; the timeout counter records it with the URL's host."""
    async def main():
        _patch_client_factory(monkeypatch, [_timeout_handler])
        reference = SpotReference()
        try:
            await reference._get(
                "bitstamp", "BTC",
                "https://www.bitstamp.net/api/v2/order_book/btcusd/")
        except httpx.TimeoutException:
            pass
        else:  # pragma: no cover - the script only times out
            raise AssertionError("expected a timeout")
        await reference.aclose()

    with caplog.at_level(logging.WARNING, logger="parlay_bot.http_heal"):
        run(main())
    records = [r for r in caplog.records
               if r.getMessage().startswith("HTTP timeout owner=")]
    assert len(records) == 1
    assert records[0].problem_group == (
        "SpotReference www.bitstamp.net ReadTimeout")
    assert records[0].getMessage() == (
        "HTTP timeout owner=SpotReference host=www.bitstamp.net "
        "kind=ReadTimeout")


def test_owned_client_pool_covers_the_prepare_gather(monkeypatch):
    """The bot gathers snapshots() + native_snapshots() +
    prepare_native() concurrently on the one shared instance
    (roughly 60 requests in flight at peak, plus single-asset
    decision-path calls); the owned client's pool must not queue
    them behind each other — production PoolTimeout bursts across
    all five spot hosts at once were measured on the old 32 pool
    (2026-12-29), and on the 12 pool before it (2026-12-21)."""
    captured = {}
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        captured.update(kwargs)
        return real_client(
            transport=httpx.MockTransport(_book_handler),
            timeout=kwargs.get("timeout"),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=False)

    monkeypatch.setattr(spot_reference.httpx, "AsyncClient", factory)
    reference = SpotReference()
    reference._http()
    run(reference.aclose())
    assert captured["limits"].max_connections == 96
    assert captured["limits"].max_keepalive_connections == 48
