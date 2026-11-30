"""Geo-relay transport for the region-blocked public venues (Binance, Bybit).

Binance Futures answers HTTP 451 and Bybit HTTP 403 to this host's US
egress (measured 2026-11-30, in-container). The operator runs small
fetch relays on home devices behind an allowed-country VPN egress; each
relay exposes ``GET /health`` (no key; reports the egress country the
exchange will see) and ``GET /fetch?url=...`` with an ``X-Relay-Key``
header, passing the target's status and body through verbatim.

This module is transport only. When no relay is configured the venue
clients keep their exact previous direct behaviour. When relays are
configured, requests route only over relays whose last health check
passed AND whose reported egress country is in the allowed set; a relay
that fails is benched and re-probed by the health refresh, never by the
data path. If every relay is down the request fails as a network error,
so the collector retries on its normal cycle instead of parking the
venue the way a direct 451 does.

Configuration (environment):
- ``RIVAL_GEO_RELAY_URLS``: comma-separated relay base URLs, in order.
- ``RIVAL_GEO_RELAY_KEYS``: comma-separated per-relay keys aligned with
  the URLs; a single key is reused for every URL.
- ``RIVAL_GEO_RELAY_COUNTRIES``: optional comma-separated allowed egress
  countries (default ``DE,NL``).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import urllib.parse
from collections.abc import Mapping

import httpx

_LOG = logging.getLogger(__name__)

# The relays sit behind the operator's Cloudflare zone, whose bot rules
# answer 403 to default HTTP-client User-Agents (measured live
# 2026-11-30 from the production container: Python-urllib UA -> 403,
# browser-like UA -> 200, on both /health and /fetch). Every request to
# a relay base URL — health and fetch alike — must carry this header.
RELAY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

HEALTH_TTL_SECONDS = 45.0
_HEALTH_TIMEOUT = httpx.Timeout(connect=2.0, read=2.0, write=2.0, pool=2.0)
_FETCH_TIMEOUT = httpx.Timeout(connect=2.0, read=6.0, write=6.0, pool=2.0)
DEFAULT_ALLOWED_COUNTRIES = ("DE", "NL")

# Hosts the relay is allowed to fetch; mirrored by the relay's own
# allowlist. Requests for any other host pass through untouched.
RELAY_HOSTS = frozenset({
    "fapi.binance.com", "api.binance.com", "api.bybit.com",
    "www.deribit.com",
})


class GeoRelayPool:
    """Health state + round-robin routing over the configured relays."""

    def __init__(
        self,
        relays: tuple[tuple[str, str], ...],
        *,
        allowed_countries: tuple[str, ...] = DEFAULT_ALLOWED_COUNTRIES,
        health_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not relays or any(not base or not key for base, key in relays):
            raise ValueError("geo relay pool needs at least one (base, key) pair")
        self._relays = tuple((base.rstrip("/"), key) for base, key in relays)
        self._allowed = frozenset(c.upper() for c in allowed_countries)
        self._up: dict[str, bool] = {}
        self._checked_at = 0.0
        self._cursor = 0
        self._lock = asyncio.Lock()
        self._owned = health_client is None
        # trust_env=False: the relays are the egress path; an ambient
        # HTTP(S)_PROXY in the host environment must not reroute or
        # break health checks.
        self._health = health_client or httpx.AsyncClient(
            timeout=_HEALTH_TIMEOUT, follow_redirects=False, trust_env=False,
        )

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None,
    ) -> GeoRelayPool | None:
        """Build from the environment; None means unconfigured (direct)."""
        env = os.environ if environ is None else environ
        urls = [u.strip() for u in env.get("RIVAL_GEO_RELAY_URLS", "").split(",")]
        urls = [u for u in urls if u]
        if not urls:
            return None
        keys = [k.strip() for k in env.get("RIVAL_GEO_RELAY_KEYS", "").split(",")]
        keys = [k for k in keys if k]
        if len(keys) == 1 and len(urls) > 1:
            keys = keys * len(urls)
        if len(keys) != len(urls):
            _LOG.warning(
                "geo relay config ignored: %d URLs but %d keys",
                len(urls), len(keys),
            )
            return None
        countries = tuple(
            c.strip().upper()
            for c in env.get("RIVAL_GEO_RELAY_COUNTRIES", "").split(",")
            if c.strip()
        ) or DEFAULT_ALLOWED_COUNTRIES
        return cls(tuple(zip(urls, keys)), allowed_countries=countries)

    async def aclose(self) -> None:
        if self._owned:
            await self._health.aclose()

    def mark_down(self, base: str) -> None:
        if base in self._up:
            self._up[base] = False

    async def _probe(self, base: str) -> bool:
        try:
            result = await self._health.get(
                f"{base}/health", headers={"User-Agent": RELAY_USER_AGENT},
            )
            result.raise_for_status()
            payload = result.json()
        except (httpx.HTTPError, ValueError):
            return False
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return False
        egress = payload.get("egress")
        if not isinstance(egress, dict):
            return False
        country = egress.get("country")
        return isinstance(country, str) and country.upper() in self._allowed

    async def refresh_if_stale(self) -> None:
        """Re-probe every relay when the cached state is older than the TTL.

        Runs at most once per TTL across concurrent callers and is
        bounded by the short health timeout, so a dead relay can add at
        most ~2s once per TTL to the first request after expiry — never
        a per-cycle stall, and healthy-state requests skip it entirely.
        """
        if time.monotonic() - self._checked_at < HEALTH_TTL_SECONDS:
            return
        async with self._lock:
            if time.monotonic() - self._checked_at < HEALTH_TTL_SECONDS:
                return
            results = await asyncio.gather(
                *(self._probe(base) for base, _ in self._relays),
            )
            self._up = {
                base: ok for (base, _), ok in zip(self._relays, results)
            }
            self._checked_at = time.monotonic()

    def up_relays(self) -> tuple[tuple[str, str], ...]:
        """UP relays in round-robin order starting at the cursor."""
        up = [pair for pair in self._relays if self._up.get(pair[0])]
        if not up:
            return ()
        start = self._cursor % len(up)
        self._cursor += 1
        return tuple(up[start:] + up[:start])


class GeoRelayTransport(httpx.AsyncBaseTransport):
    """httpx transport that sends allowlisted hosts through the pool.

    The relay returns the target's status and body verbatim, so venue
    clients see exactly the response the exchange sent — including a
    451 if a relay's egress is itself blocked, which the collector
    already classifies as blocked. Transport-level failures (tunnel
    down, timeout) bench that relay and retry once on the next UP one;
    with no UP relay the error surfaces as a plain network error.
    """

    def __init__(
        self, pool: GeoRelayPool,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._pool = pool
        self._inner = inner or httpx.AsyncHTTPTransport(trust_env=False)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def handle_async_request(
        self, request: httpx.Request,
    ) -> httpx.Response:
        if request.url.host not in RELAY_HOSTS:
            return await self._inner.handle_async_request(request)
        await self._pool.refresh_if_stale()
        candidates = self._pool.up_relays()
        if not candidates:
            raise httpx.ConnectError(
                "no geo relay is currently up", request=request,
            )
        last_error: Exception | None = None
        for base, key in candidates[:2]:  # First choice + one retry.
            relay_url = (
                f"{base}/fetch?url="
                + urllib.parse.quote(str(request.url), safe="")
            )
            relay_request = httpx.Request(
                "GET", relay_url,
                headers={
                    "X-Relay-Key": key,
                    "User-Agent": RELAY_USER_AGENT,
                },
                extensions={"timeout": _FETCH_TIMEOUT.as_dict()},
            )
            try:
                response = await self._inner.handle_async_request(relay_request)
            except httpx.HTTPError as exc:
                last_error = exc
                self._pool.mark_down(base)
                continue
            await response.aread()
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=response.content,
                request=request,
            )
        assert last_error is not None
        raise last_error
