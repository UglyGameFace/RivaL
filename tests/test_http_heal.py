"""Self-healing transport: a wedged pool is rebuilt, not retried.

Repro for the wedge class behind PR #1071 and the 2026-12-20 audit:
a long-lived httpx client's connection pool degrades to 100%
request timeouts and every holder retries the dead pool forever.
The reader got its rebuild in #1071; every other long-lived client
gets the same behaviour at the transport layer — after 3
consecutive timeouts the inner transport is discarded and the next
request is served by a fresh one, with a WARNING logged.
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from parlay_bot.http_heal import SelfHealingTransport, healing_transport


def run(coroutine):
    return asyncio.run(coroutine)


def _factory(outcomes, built):
    """Builds MockTransports; the Nth built transport replays the
    Nth outcome list (the last one repeats)."""

    def factory():
        index = min(len(built), len(outcomes) - 1)
        built.append(index)
        script = list(outcomes[index])

        def handler(request):
            outcome = script.pop(0) if script else httpx.Response(200)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return httpx.MockTransport(handler)

    return factory


def _timeout():
    return httpx.ReadTimeout("wedged pool")


async def _get(client):
    return await client.get("https://example.invalid/x")


def test_wedged_transport_rebuilt_after_three_timeouts(caplog):
    async def main():
        built: list = []
        transport = SelfHealingTransport(
            _factory([[_timeout(), _timeout(), _timeout()],
                      [httpx.Response(200)]], built),
            owner="test-owner")
        client = httpx.AsyncClient(
            transport=transport, trust_env=False)
        for _ in range(3):
            try:
                await _get(client)
            except httpx.TimeoutException:
                pass
            else:  # pragma: no cover - the script only times out
                raise AssertionError("expected a timeout")
        response = await _get(client)
        await client.aclose()
        return response

    with caplog.at_level(logging.WARNING, logger="parlay_bot.http_heal"):
        response = run(main())
    assert response.status_code == 200
    assert any("test-owner HTTP client rebuilt after 3 consecutive "
               "request timeouts" in record.message
               for record in caplog.records)


def test_success_resets_the_timeout_streak():
    async def main():
        built: list = []
        transport = SelfHealingTransport(
            _factory([[_timeout(), _timeout(), httpx.Response(200),
                       _timeout(), _timeout(), httpx.Response(200)]],
                     built),
            owner="test-owner")
        client = httpx.AsyncClient(
            transport=transport, trust_env=False)
        codes = []
        for _ in range(6):
            try:
                codes.append((await _get(client)).status_code)
            except httpx.TimeoutException:
                codes.append("timeout")
        await client.aclose()
        return codes, built

    codes, built = run(main())
    # Never three timeouts in a row: still the first transport.
    assert codes == ["timeout", "timeout", 200, "timeout", "timeout", 200]
    assert built == [0]


def test_non_timeout_failures_neither_count_nor_reset():
    async def main():
        built: list = []
        transport = SelfHealingTransport(
            _factory([[_timeout(), _timeout(),
                       httpx.ConnectError("refused"),
                       _timeout()],
                      [httpx.Response(200)]], built),
            owner="test-owner")
        client = httpx.AsyncClient(
            transport=transport, trust_env=False)
        seen = []
        for _ in range(4):
            try:
                seen.append((await _get(client)).status_code)
            except httpx.TimeoutException:
                seen.append("timeout")
            except httpx.ConnectError:
                seen.append("connect")
        response = await _get(client)
        await client.aclose()
        return seen, response

    seen, response = run(main())
    # The ConnectError in the middle neither reset the streak (the
    # third timeout still marked the transport stale) nor counted
    # toward it (no rebuild before it): the fifth request is the
    # first on the fresh transport.
    assert seen == ["timeout", "timeout", "connect", "timeout"]
    assert response.status_code == 200


def test_healing_transport_wraps_a_plain_transport():
    transport = healing_transport("plain-owner")
    assert isinstance(transport, SelfHealingTransport)
    run(transport.aclose())
