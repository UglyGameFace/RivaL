"""Self-healing HTTP transports — the PR #1071 pattern at the
transport layer.

PR #1071 taught PolymarketReader to rebuild its shared httpx client
after 3 consecutive request timeouts: a wedged connection pool is
discarded whole instead of being retried forever, and the rebuild is
logged at WARNING. The 2026-12-20 audit found the same wedge shape —
one long-lived client, timeouts forever, no rebuild — in the trigger
Coinbase client, the Virginia watcher, SpotReference, seven recorder
loops in the bot, and the eleven perp venue clients.

Those clients are held by loops and collectors that cannot swap the
client object itself, but every request they make passes through one
httpx transport, so the pattern lives here instead: after
``REBUILD_AFTER_TIMEOUTS`` consecutive timeout failures the transport
marks itself stale and, at the next request, discards its inner
transport and builds a fresh one from the factory, logging the same
WARNING the reader logs. Every holder of the client — including a
holder that captured the client object itself — is healed
transparently.

Timeout classification matches the reader exactly: ``TimeoutError``
and ``httpx.TimeoutException`` count toward the streak, any
successful response resets it, and other failures leave it
untouched. Request shapes, timeout values and retry behaviour are
unchanged; the only delta is that a wedged pool is replaced instead
of retried forever.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx

_LOG = logging.getLogger(__name__)

# Consecutive request timeouts after which the inner transport is
# discarded — the same threshold PR #1071 proved on the reader.
REBUILD_AFTER_TIMEOUTS = 3


async def _aclose_quietly(transport: httpx.AsyncBaseTransport) -> None:
    """Best-effort close of a discarded transport; never raises."""
    try:
        await transport.aclose()
    except Exception:  # noqa: BLE001 - the transport is already discarded
        _LOG.debug("discarded HTTP transport close failed", exc_info=True)


class SelfHealingTransport(httpx.AsyncBaseTransport):
    """An async transport that replaces its inner transport after
    repeated consecutive request timeouts.

    ``factory`` builds the inner transport — called once at
    construction and again for every rebuild, so the replacement is
    the same kind of transport (plain ``httpx.AsyncHTTPTransport``
    for direct clients, the geo-relay transport for relayed ones).
    """

    def __init__(
        self,
        factory: Callable[[], httpx.AsyncBaseTransport],
        *,
        owner: str,
    ) -> None:
        self._factory = factory
        self._owner = owner
        self._inner = factory()
        self._timeout_streak = 0
        self._stale = False

    async def handle_async_request(
        self, request: httpx.Request,
    ) -> httpx.Response:
        if self._stale:
            self._rebuild()
        try:
            response = await self._inner.handle_async_request(request)
        except (TimeoutError, httpx.TimeoutException):
            self._timeout_streak += 1
            if self._timeout_streak >= REBUILD_AFTER_TIMEOUTS:
                self._stale = True
            raise
        self._timeout_streak = 0
        return response

    def _rebuild(self) -> None:
        stale, self._inner = self._inner, self._factory()
        self._stale = False
        self._timeout_streak = 0
        _LOG.warning(
            "%s HTTP client rebuilt after %d consecutive request "
            "timeouts", self._owner, REBUILD_AFTER_TIMEOUTS)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(_aclose_quietly(stale))

    async def aclose(self) -> None:
        await self._inner.aclose()


def healing_transport(owner: str) -> SelfHealingTransport:
    """A SelfHealingTransport over a plain ``httpx.AsyncHTTPTransport``
    — the transport ``httpx.AsyncClient`` builds for itself when no
    transport is passed, so client behaviour (TLS, env proxies,
    connection limits) is unchanged."""
    return SelfHealingTransport(
        lambda: httpx.AsyncHTTPTransport(), owner=owner)
