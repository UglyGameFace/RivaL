"""Read-only Polymarket market watch. Zero orders, wallets, or market prediction claims.

Polymarket global Gamma/CLOB is NOT the separate Polymarket US exchange API.
Only confirmed returned event identity, outcomes, timing, and token books count.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import httpx

from parlay_bot.discord_app.embed_text import fit_embed_field_value
from parlay_bot.http_heal import note_http_timeout, timeout_host

_LOG = logging.getLogger(__name__)
ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS = (5, 15, 60)
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
MAX_BOOK_AGE = timedelta(seconds=25)
# Display freshness for the board (panel) path, measured live
# 2026-12-24: in a fast 5-minute market a quote only 5 s old was
# already 20 cents off the live book, and the owner's panel showed a
# 27 s-old quote as "now" prices. A board quote older than the
# refresh age is re-read once bypassing every cache; a quote that is
# still older than the drop age after that re-read (or whose re-read
# failed) is not displayed at all -- no number beats a wrong number.
_DISPLAY_REFRESH_AGE = timedelta(seconds=5)
_DISPLAY_DROP_AGE = timedelta(seconds=10)
MIN_SECONDS_LEFT = 90
REFERENCE_SHARES = 10.0
READ_TIMEOUT = 8.0
# Consecutive request-timeout reads after which the reader rebuilds
# its shared HTTP client (see PolymarketReader._http). Measured
# 2026-12-20: the live reader's one lazily-created client degraded
# to 100% request_timeout failures on every asset/horizon and was
# kept forever, darkening every Polymarket consumer until a process
# restart -- the same silent outage shape on Dec 13/14/15/17/18.
# A fresh client in the same container answered in ~0.1s throughout.
CLIENT_REBUILD_AFTER_TIMEOUTS = 3


class MarketUnavailable(ValueError):
    """Fixed diagnostic code; never log remote payloads as error messages."""


def unavailable_text(reason: str | None) -> str:
    return {
        "book_stale": "The exchange order book is too old.",
        "book_future": "The exchange order-book clock is ahead.",
        "no_liquidity": "No verified sell-side liquidity is available.",
        "event_not_found": "This contract is not listed yet.",
        "orders_unavailable": "This contract is not accepting verified orders.",
        "window_not_open": "The contract window is not open.",
        "too_late": "Less than 90 seconds remain for a new alert.",
        "request_timeout": "The market-data request timed out.",
        "http_429": "The provider is limiting market-data requests.",
        "http_403": "The provider denied this market-data request.",
    }.get(reason, "The provider response did not pass market verification.")


@dataclass(frozen=True)
class PolymarketNotice:
    asset: str
    horizon: int
    issued: datetime
    expires: datetime
    slug: str
    up_ask: float
    down_ask: float
    quote_at: datetime
    up_average_ask: float | None = None  # depth for ten shares, before fees
    down_average_ask: float | None = None
    received_at: datetime | None = None  # local receipt, NOT the CLOB timestamp
    condition_id: str | None = None
    up_token_id: str | None = None
    down_token_id: str | None = None
    resolution_source: str | None = None
    price_to_beat: float | None = None
    research: object | None = None
    research_note: str | None = None
    rules: str | None = None
    # Set exclusively by an authenticated, source-matched oracle adapter.
    # The public Gamma/CLOB reader has no such reference and leaves this None.
    oracle_reference: object | None = None
    up_bid: float | None = None
    down_bid: float | None = None
    fee_rate: float | None = None
    # Ten-share depth-weighted costs, including per-level rounded taker fees.
    up_cost: float | None = None
    down_cost: float | None = None
    # Immutable Gamma fee metadata + source-book identity. A transport
    # checksum is NOT an exchange signature or executed order.
    fee_evidence: dict | None = None

    @property
    def venue(self) -> str:
        return "polymarket"

    @property
    def key(self) -> str:
        return hashlib.sha256(
            ("polymarket|" + self.slug).encode("utf-8"),
        ).hexdigest()

    @property
    def url(self) -> str:
        # Slug is always constructed by us, never interpolated from remote text.
        return f"https://polymarket.com/event/{self.slug}"



def _chainlink_twap(settlement, details, asset: str) -> bool:
    """The exact market names this coin's Chainlink TWAP-60s stream, and its
    rules independently say Chainlink + TWAP + 60 seconds."""
    return (
        isinstance(settlement, str)
        and settlement.startswith("https://data.chain.link/streams/")
        and f"{asset.lower()}-usd" in settlement.lower()
        and "twap-60s" in settlement.lower()
        and isinstance(details, str)
        and "chainlink" in details.lower()
        and ("twap" in details.lower() or "time-weighted average" in details.lower())
        and re.search(r"60[ -]?(?:second|sec|s)", details.lower()) is not None
    )

def market_slug(asset: str, horizon: int, opened: datetime) -> str:
    if asset not in ASSETS or horizon not in HORIZONS or opened.utcoffset() is None:
        raise ValueError("Unsupported Polymarket watch")
    period = horizon * 60
    bucket = int(opened.astimezone(UTC).timestamp()) // period * period
    if horizon == 60:
        # Polymarket retired the dated "bitcoin-up-or-down-...-et" hourly
        # names; the live hourly series uses the same epoch-bucket shape as
        # 5m/15m with a 1h label (verified against Gamma 2026-11-20 for all
        # four assets, current and next hour; the old names 404).
        return f"{asset.lower()}-updown-1h-{bucket}"
    return f"{asset.lower()}-updown-{horizon}m-{bucket}"


def _date(s: object) -> datetime:
    date = datetime.fromisoformat(str(s))
    if date.utcoffset() is None:
        raise ValueError("unverified timezone")
    return date.astimezone(UTC)


def _decode_array(value: object) -> list[str]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError("invalid outcome metadata")
    return value


def _book_time(book: dict, *, now: datetime) -> datetime:
    if not isinstance(book, dict) or not book.get("timestamp"):
        raise MarketUnavailable("book_timestamp_missing")
    try:
        value = float(book["timestamp"])
        if not math.isfinite(value):
            raise ValueError
        quoted = datetime.fromtimestamp(value / 1000, tz=UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        raise MarketUnavailable("book_timestamp_invalid") from None
    if quoted > now + timedelta(seconds=5):
        raise MarketUnavailable("book_future")
    if now - quoted > MAX_BOOK_AGE:
        raise MarketUnavailable("book_stale")
    return quoted


def _ask_levels(book: dict, *, now: datetime) -> list[tuple[float, float]]:
    _book_time(book, now=now)
    asks = book.get("asks")
    if not isinstance(asks, list):
        raise MarketUnavailable("no_asks")
    levels = []
    for level in asks:
        try:
            price = float(level["price"])
            size = float(level["size"])
            if math.isfinite(price) and math.isfinite(size) and 0 < price < 1 and size > 0:
                levels.append((price, size))
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    if not levels:
        raise MarketUnavailable("no_liquidity")
    return sorted(levels)


def _best_ask(book: dict, *, now: datetime) -> float:
    """Top-of-book only; not a guaranteed fill price."""
    return _ask_levels(book, now=now)[0][0]


def _best_bid(book: dict) -> float | None:
    try:
        values = [float(x["price"]) for x in book.get("bids", [])
                  if float(x["size"]) > 0 and 0 < float(x["price"]) < 1]
        return max(values, default=None)
    except (KeyError, ValueError, TypeError):
        return None


def _fee_rate(market: dict) -> float | None:
    """Missing/unsupported market fees cannot become zero-cost evidence."""
    if market.get("feesEnabled") is False:
        return 0.0
    schedule = market.get("feeSchedule")
    if market.get("feesEnabled") is not True or not isinstance(schedule, dict):
        return None
    try:
        rate = float(schedule["rate"])
        if float(schedule["exponent"]) == 1 and math.isfinite(rate) and 0 < rate <= 1:
            return rate
    except (KeyError, ValueError, TypeError):
        pass
    return None


def _average_cost(book: dict, *, now: datetime, rate: float | None) -> float | None:
    if rate is None:
        return None
    from parlay_bot.perpetuals.polymarket_learning import polymarket_fee
    left, spent = REFERENCE_SHARES, 0.0
    for price, amount in _ask_levels(book, now=now):
        taken = min(left, amount)
        spent += taken * price + round(taken * polymarket_fee(price, rate), 5)
        left -= taken
        if left <= 1e-9:
            return spent / REFERENCE_SHARES
    return None


def _filled_ask_trace(book: dict, *, now: datetime) -> list[list[float]] | None:
    """Bounded 10-share ask fills, frozen at issue for independent cost replay.

    Keep only prices and shares consumed. A full-book transport hash remains
    available separately, but is not an exchange signature.
    """
    remaining = REFERENCE_SHARES
    fills: list[list[float]] = []
    for price, size in _ask_levels(book, now=now):
        if len(fills) >= 256:
            return None  # enormous/fragmented books cannot earn a proof
        taken = min(size, remaining)
        fills.append([price, taken])
        remaining -= taken
        if remaining <= 1e-9:
            return fills
    return None


def _average_ask(
    book: dict, *, now: datetime, shares: float = REFERENCE_SHARES,
) -> float | None:
    """Walk order-book depth, returning None when the requested size cannot fill.

    Excludes trading fees, latency and actual execution uncertainty.
    """
    if not math.isfinite(shares) or shares <= 0:
        raise ValueError("reference shares must be finite and positive")
    remaining = shares
    spent = 0.0
    for price, amount in _ask_levels(book, now=now):
        taken = min(amount, remaining)
        spent += taken * price
        remaining -= taken
        if remaining <= 1e-9:
            return spent / shares
    return None


@dataclass(frozen=True)
class PolymarketListedWindow:
    """Verified Gamma identity, NOT a claim that trading has begun."""

    asset: str
    horizon: int
    slug: str
    opens: datetime
    closes: datetime
    accepting_orders: bool
    price_to_beat: float | None

    @property
    def url(self) -> str:
        # Constructed from our verified deterministic event slug only.
        return f"https://polymarket.com/event/{self.slug}"


@dataclass(frozen=True)
class PolymarketWindowBoard:
    checked_at: datetime
    current: PolymarketListedWindow | None
    next_window: PolymarketListedWindow | None
    current_quote: PolymarketNotice | None
    quote_unavailable_reason: str | None = None


async def _aclose_quietly(client: httpx.AsyncClient) -> None:
    """Best-effort close of a discarded client; never raises."""
    try:
        await client.aclose()
    except Exception:  # noqa: BLE001 - the client is already discarded
        _LOG.debug("discarded Polymarket client close failed",
                   exc_info=True)


class PolymarketReader:
    """One bounded, source-matched Gamma/book snapshot for all consumers."""

    def __init__(self) -> None:
        self._cache: dict[
            tuple[str, int], tuple[datetime, str, PolymarketNotice | None]
        ] = {}
        self._quote_pending: dict[str, asyncio.Task] = {}
        self._event_cache: dict[str, tuple[datetime, dict | None]] = {}
        self._event_pending: dict[str, asyncio.Task] = {}
        # Published price-to-beat by slug (immutable once Gamma's
        # origin serves it) and the last origin check that found
        # none, so an unpublished strike is re-polled at most every
        # few seconds instead of on every board cycle.
        self._ptb_cache: dict[str, float] = {}
        self._ptb_miss_at: dict[str, datetime] = {}
        # Shared across overlapping research/notice scans, not per caller.
        self._bulk_limit = asyncio.Semaphore(4)
        self._reasons: dict[tuple[str, int], tuple[str, str]] = {}
        self._client: httpx.AsyncClient | None = None
        self._timeout_streak = 0
        self._client_stale = False

    def _http(self) -> httpx.AsyncClient:
        if self._client is not None and self._client_stale:
            # The shared client has timed out on every recent read:
            # discard it whole (its connection pool is the suspect
            # state) and let the next request build a fresh one --
            # exactly what a process restart used to do by hand.
            stale, self._client = self._client, None
            self._client_stale = False
            self._timeout_streak = 0
            _LOG.warning(
                "Polymarket reader HTTP client rebuilt after %d "
                "consecutive request timeouts",
                CLIENT_REBUILD_AFTER_TIMEOUTS)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(_aclose_quietly(stale))
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(3.5), follow_redirects=False,
                limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
            )
        return self._client

    async def aclose(self) -> None:
        pending = list(self._quote_pending.values()) + list(self._event_pending.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._quote_pending.clear()
        self._event_pending.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _event(self, slug: str, *, now: datetime, refresh: bool,
                     cache_bust: bool = False) -> dict:
        # cache_bust reads Gamma's origin state directly. The events
        # endpoint is served through a CDN cache (Cache-Control:
        # public, max-age=300 — measured live 2026-12-24: a plain
        # read at window-open +134 s was a 131 s-old cache hit still
        # lacking the price-to-beat the origin already served). A
        # junk query parameter, which the API ignores, misses that
        # cache. Only the composite shadow's strike refresh asks for
        # this: it neither serves nor fills the shared event cache
        # and never joins a shared in-flight plain read, so every
        # other reader's behaviour is byte-for-byte unchanged.
        cached = self._event_cache.get(slug)
        if not refresh and not cache_bust and cached is not None \
                and cached[0] > now:
            event = cached[1]
        else:
            pending = None if cache_bust else self._event_pending.get(slug)
            if pending is None:
                async def fetch() -> dict | None:
                    url = f"{GAMMA}/events/slug/{slug}"
                    if cache_bust:
                        url = f"{url}?cb={int(now.timestamp() * 1000)}"
                    response = await self._http().get(url)
                    if response.status_code == 404:
                        result = None
                    else:
                        response.raise_for_status()
                        result = response.json()
                        if not isinstance(result, dict):
                            raise MarketUnavailable("event_shape")
                    if not cache_bust:
                        # Cache only bounded raw metadata, then validate
                        # it for the caller's current window. Pre-open
                        # flags never stay frozen when a previously-next
                        # contract becomes current.
                        self._event_cache[slug] = (
                            now + timedelta(seconds=5), result,
                        )
                        while len(self._event_cache) > 48:
                            self._event_cache.pop(next(iter(self._event_cache)))
                    return result

                pending = asyncio.create_task(fetch())
                if not cache_bust:
                    self._event_pending[slug] = pending

                def completed(task: asyncio.Task) -> None:
                    if self._event_pending.get(slug) is task:
                        self._event_pending.pop(slug, None)
                    if not task.cancelled():
                        task.exception()  # consume a failure after a caller timed out

                pending.add_done_callback(completed)
            # One timing-out board must not cancel the alert's shared request.
            event = await asyncio.shield(pending)
        if event is None:
            raise MarketUnavailable("event_not_found")
        return event

    @staticmethod
    def _event_price_to_beat(event: dict) -> float | None:
        """Gamma's published price-to-beat for an event, or None.

        The value lives at event level (``eventMetadata.priceToBeat``),
        never on the market object. Gamma's ORIGIN publishes it while
        the window is live -- measured live 2026-12-24: a cache-busted
        read served the current BTC 5m window's priceToBeat 92 s after
        open. The plain read is CDN-cached for up to 300 s (a whole 5m
        window) and its payload omits ``eventMetadata`` long after the
        origin has it, which is why live paths reading plainly saw
        "not published yet" for entire windows. (The 2026-11-19 note
        that used to stand here -- publication only after close --
        described the CDN-lagged payload, not the origin.) Origin
        reads: see live_price_to_beat; the post-close resolver is
        published_price_to_beat.
        """
        if not isinstance(event, dict):
            return None
        metadata = event.get("eventMetadata")
        if not isinstance(metadata, dict):
            return None
        try:
            candidate = float(metadata.get("priceToBeat"))
        except (TypeError, ValueError, OverflowError):
            return None
        return candidate if math.isfinite(candidate) and candidate > 0 else None

    @staticmethod
    def _window(event: dict, *, asset: str, horizon: int,
                start: datetime, now: datetime) -> PolymarketListedWindow:
        slug = market_slug(asset, horizon, start)
        if event.get("slug") != slug:
            raise MarketUnavailable("event_identity")
        if event.get("closed") is not False or event.get("archived") is True:
            raise MarketUnavailable("event_closed")
        markets = event.get("markets")
        if not isinstance(markets, list) or len(markets) != 1 or not isinstance(markets[0], dict):
            raise MarketUnavailable("market_count")
        market = markets[0]
        opens = _date(event.get("eventStartTime") or market.get("eventStartTime"))
        closes = _date(event.get("endDate") or market.get("endDate"))
        if opens != start or closes != start + timedelta(minutes=horizon):
            raise MarketUnavailable("window_mismatch")
        if market.get("closed") is not False:
            raise MarketUnavailable("market_closed")
        if _decode_array(market.get("outcomes")) != ["Up", "Down"]:
            raise MarketUnavailable("outcome_mapping")
        settlement = market.get("resolutionSource")
        details = market.get("description")
        # Every 5m/15m Up/Down market seen in production (Oct 30 - Nov 6,
        # all four coins) settles on Chainlink's <coin>-USD TWAP-60s stream,
        # stated both in resolutionSource and in the rules text. Admit only
        # that, so a market that changes oracle stops alerting and training
        # instead of silently mixing into the same learning scope.
        chainlink_twap = _chainlink_twap(settlement, details, asset)
        if horizon == 60:
            binance_spot = settlement == f"https://www.binance.com/en/trade/{asset}_USDT"
            # Do not assume hourly means Binance: current Polymarket
            # Up/Down resolution documentation also describes Chainlink
            # TWAP. Admit it only when the published exact market specifies
            # a compatible source and independently corroborating rules.
            if not (binance_spot or chainlink_twap):
                raise MarketUnavailable("hourly_settlement_source")
        elif not chainlink_twap:
            raise MarketUnavailable("settlement_source")
        active = (
            event.get("active") is True and market.get("active") is True
            and market.get("acceptingOrders") is True
            and market.get("enableOrderBook") is True
            and start <= now < closes
        )
        target = None
        if start <= now < closes:
            target = PolymarketReader._event_price_to_beat(event)
        return PolymarketListedWindow(
            asset=asset, horizon=horizon, slug=slug, opens=opens, closes=closes,
            accepting_orders=active, price_to_beat=target,
        )

    @staticmethod
    def _reason(exc: Exception) -> str:
        if isinstance(exc, MarketUnavailable):
            return str(exc)
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "request_timeout"
        if isinstance(exc, httpx.HTTPStatusError):
            return f"http_{exc.response.status_code}"
        return "invalid_metadata" if isinstance(exc, (ValueError, TypeError, KeyError)) else "http_error"

    async def listed(
        self, asset: str, horizon: int, opened: datetime, *,
        now: datetime | None = None, refresh: bool = False,
    ) -> PolymarketListedWindow | None:
        instant = (now or datetime.now(UTC)).astimezone(UTC)
        start = opened.astimezone(UTC)
        slug = market_slug(asset, horizon, start)
        if start.timestamp() % (horizon * 60) != 0:
            raise ValueError("Unaligned window")
        try:
            event = await asyncio.wait_for(
                self._event(slug, now=instant, refresh=refresh), timeout=READ_TIMEOUT,
            )
            return self._window(event, asset=asset, horizon=horizon, start=start,
                                now=now or datetime.now(UTC))
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
            _LOG.info(
                "Polymarket verified listing unavailable asset=%s horizon=%s reason=%s",
                asset, horizon, self._reason(exc),
            )
            return None

    async def published_price_to_beat(self, slug: str, *,
                                      cache_bust: bool = False
                                      ) -> float | None:
        """The price-to-beat Gamma has published for a closed window.

        The convergence collector resolves a just-closed contract's
        reference through this dedicated fetch. The
        event identity is verified against the requested slug and the
        value is Polymarket's own published figure for that exact
        market -- never a spot price or a computed proxy. Anything
        missing or malformed stays unknown (None), fail-closed.

        ``cache_bust`` reads Gamma's origin state (see _event): the
        composite shadow's strike refresh polls with it, because a
        CDN-cached copy can keep answering "not yet" for minutes
        after the origin has published the value. The returned value
        is the same published figure either way -- only its
        freshness differs.
        """
        try:
            url = f"{GAMMA}/events/slug/{slug}"
            if cache_bust:
                url = f"{url}?cb={int(time.time() * 1000)}"
            response = await self._http().get(url)
            response.raise_for_status()
            event = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            _LOG.info(
                "Polymarket published price-to-beat unavailable slug=%s reason=%s",
                slug, self._reason(exc),
            )
            return None
        if not isinstance(event, dict) or event.get("slug") != slug:
            return None
        return self._event_price_to_beat(event)

    async def live_price_to_beat(self, slug: str, *,
                                 now: datetime | None = None) -> float | None:
        """The current window's price-to-beat, read from Gamma's origin.

        The plain event read behind listed()/market() is CDN-cached
        for up to 300 s and omits ``eventMetadata`` long after the
        origin publishes it (see _event_price_to_beat), so a live
        window's strike stayed invisible to the panel for whole
        windows at a time. This reads the origin directly
        (cache_bust), verifies the payload is the requested event,
        and returns Polymarket's own published figure -- never a
        spot price or a computed proxy. The value never changes once
        published, so a hit is cached for the process; a miss is
        re-checked at most every few seconds so a strike published
        moments after the window opens is picked up on a later board
        cycle. Anything missing or malformed stays unknown (None),
        fail-closed.
        """
        instant = (now or datetime.now(UTC)).astimezone(UTC)
        cached = self._ptb_cache.get(slug)
        if cached is not None:
            return cached
        missed = self._ptb_miss_at.get(slug)
        if missed is not None and instant - missed < timedelta(seconds=4):
            return None
        try:
            event = await asyncio.wait_for(
                self._event(slug, now=instant, refresh=False,
                            cache_bust=True),
                timeout=READ_TIMEOUT,
            )
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError,
                KeyError):
            self._note_ptb_miss(slug, instant)
            return None
        if not isinstance(event, dict) or event.get("slug") != slug:
            self._note_ptb_miss(slug, instant)
            return None
        ptb = self._event_price_to_beat(event)
        if ptb is None:
            self._note_ptb_miss(slug, instant)
            return None
        self._ptb_cache[slug] = ptb
        while len(self._ptb_cache) > 512:
            self._ptb_cache.pop(next(iter(self._ptb_cache)))
        self._ptb_miss_at.pop(slug, None)
        return ptb

    def _note_ptb_miss(self, slug: str, instant: datetime) -> None:
        self._ptb_miss_at[slug] = instant
        while len(self._ptb_miss_at) > 512:
            self._ptb_miss_at.pop(next(iter(self._ptb_miss_at)))

    async def window_board(
        self, asset: str, horizon: int, *, now: datetime | None = None,
        refresh: bool = False,
    ) -> PolymarketWindowBoard:
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        if asset not in ASSETS or horizon not in HORIZONS:
            raise ValueError("Choose BTC, ETH, SOL or XRP and 5m/15m/1h")
        period = horizon * 60
        start = datetime.fromtimestamp(int(stamp.timestamp()) // period * period, tz=UTC)
        current, upcoming, quote = await asyncio.gather(
            self.listed(asset, horizon, start, now=now, refresh=refresh),
            self.listed(asset, horizon, start + timedelta(seconds=period),
                        now=now, refresh=refresh),
            self.market(asset, horizon, now=now, refresh=refresh, display_only=True),
        )
        reason = self._reasons.get((asset, horizon))
        reason_code = reason[1] if reason and reason[0] == market_slug(asset, horizon, stamp) else None
        # Check against the completed read, not the request's starting time.
        if current is None or quote is None or quote.slug != current.slug:
            quote = None
        elif not self._usable(quote, now=now or datetime.now(UTC), display_only=True):
            quote, reason_code = None, "book_stale"
        else:
            quote = await self._display_fresh_quote(
                asset, horizon, quote, current, now=now)
            if quote is None:
                reason_code = "book_stale"
        if current is not None and current.price_to_beat is None \
                and current.opens <= stamp < current.closes:
            # The plain event read above is CDN-cached and omits the
            # strike for whole windows (see _event_price_to_beat);
            # resolve it from Gamma's origin, once per window.
            ptb = await self.live_price_to_beat(current.slug, now=now)
            if ptb is not None:
                current = replace(current, price_to_beat=ptb)
        return PolymarketWindowBoard(
            checked_at=stamp, current=current, next_window=upcoming,
            current_quote=quote, quote_unavailable_reason=reason_code,
        )

    async def _display_fresh_quote(
        self, asset: str, horizon: int, quote: PolymarketNotice,
        current: PolymarketListedWindow, *, now: datetime | None,
    ) -> PolymarketNotice | None:
        """The quote the board may display, or None when unverifiable.

        The reader's 5-second result cache can hand the board a
        quote fetched seconds ago; in a fast market that alone put
        displayed prices 20 cents off the live book (measured
        2026-12-24). A quote older than _DISPLAY_REFRESH_AGE is
        re-read once with every cache bypassed. The re-read either
        returns a younger book, or returns the same book -- the
        venue itself confirming nothing newer exists, which makes
        the quote current at any age up to the reader's own bound.
        If the re-read fails and the held quote is older than
        _DISPLAY_DROP_AGE, the board shows no prices rather than
        unverified ones.
        """
        checked = now or datetime.now(UTC)
        if checked - quote.quote_at <= _DISPLAY_REFRESH_AGE:
            return quote
        fresh = await self.market(
            asset, horizon, now=now, refresh=True, display_only=True)
        if fresh is not None and fresh.slug == current.slug \
                and fresh.quote_at >= quote.quote_at \
                and self._usable(fresh, now=datetime.now(UTC),
                                 display_only=True):
            return fresh
        if checked - quote.quote_at > _DISPLAY_DROP_AGE:
            return None
        return quote

    @staticmethod
    def _usable(notice: PolymarketNotice, *, now: datetime, display_only: bool) -> bool:
        return (
            -timedelta(seconds=5) <= now - notice.quote_at <= MAX_BOOK_AGE
            and notice.issued <= now < notice.expires
            and (display_only or notice.expires - now >= timedelta(seconds=MIN_SECONDS_LEFT))
        )

    async def market(
        self, asset: str, horizon: int, *, now: datetime | None = None,
        opened: datetime | None = None, refresh: bool = False,
        display_only: bool = False, cache_bust: bool = False,
    ) -> PolymarketNotice | None:
        # cache_bust threads the origin-fresh event read (see _event)
        # through the lookup: the notice is built and validated
        # exactly as a plain read builds it, but its Gamma event
        # payload comes from the origin rather than a possibly stale
        # CDN copy. A cache-busting read neither serves nor fills
        # this reader's result cache and never joins a shared
        # in-flight plain read. Only the composite shadow's strike
        # refresh asks for it.
        instant = (now or datetime.now(UTC)).astimezone(UTC)
        slug = market_slug(asset, horizon, opened or instant)
        key = (asset, horizon)
        cached = self._cache.get(key)
        candidate = None
        if (
            not refresh and not cache_bust and opened is None
            and cached is not None
            and cached[0] > instant and cached[1] == slug
        ):
            candidate = cached[2]
        else:
            pending = None if cache_bust else self._quote_pending.get(slug)
            if pending is None:
                async def read() -> PolymarketNotice | None:
                    started = time.monotonic()
                    try:
                        lookup = (
                            self._lookup(slug=slug, asset=asset,
                                         horizon=horizon, now=instant,
                                         opened=opened, cache_bust=True,
                                         refresh=refresh or opened is not None)
                            if cache_bust else
                            self._lookup(slug=slug, asset=asset,
                                         horizon=horizon, now=instant,
                                         opened=opened,
                                         refresh=refresh or opened is not None)
                        )
                        notice = await asyncio.wait_for(
                            lookup, timeout=READ_TIMEOUT)
                        self._reasons.pop(key, None)
                        self._timeout_streak = 0
                    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as exc:
                        reason = self._reason(exc)
                        self._reasons[key] = (slug, reason)
                        if reason == "request_timeout":
                            note_http_timeout(
                                "PolymarketReader", timeout_host(exc), exc)
                            self._timeout_streak += 1
                            if (self._timeout_streak
                                    >= CLIENT_REBUILD_AFTER_TIMEOUTS):
                                self._client_stale = True
                        _LOG.info(
                            "Polymarket read-only market unavailable asset=%s horizon=%s "
                            "reason=%s request_ms=%d",
                            asset, horizon, reason, int((time.monotonic() - started) * 1000),
                        )
                        notice = None
                    completed = now or datetime.now(UTC)
                    if opened is None and not cache_bust:
                        self._cache[key] = (completed + timedelta(seconds=5), slug, notice)
                    return notice

                pending = asyncio.create_task(read())
                if not cache_bust:
                    self._quote_pending[slug] = pending

                def finished(task: asyncio.Task) -> None:
                    if self._quote_pending.get(slug) is task:
                        self._quote_pending.pop(slug, None)
                    if not task.cancelled():
                        task.exception()

                pending.add_done_callback(finished)
            # Menu/interaction cancellation only abandons its own wait.
            # The shared source request finishes and warms the next render.
            candidate = await asyncio.shield(pending)
        checked = now or datetime.now(UTC)
        if candidate is not None and self._usable(candidate, now=checked, display_only=display_only):
            return candidate
        if candidate is not None:
            reason = "too_late" if candidate.expires - checked < timedelta(seconds=90) else "book_stale"
            self._reasons[key] = (slug, reason)
        return None

    @staticmethod
    def _receipt_clock() -> datetime:
        """Real local receipt time, injectable in historical contract tests only."""
        return datetime.now(UTC)

    async def _lookup(
        self, *, slug: str, asset: str, horizon: int, now: datetime,
        opened: datetime | None = None,
        refresh: bool = False, cache_bust: bool = False,
    ) -> PolymarketNotice:
        # The plain path calls _event with its historic argument
        # shape exactly; the cache_bust kwarg is passed only when
        # it is actually requested.
        if cache_bust:
            event = await self._event(slug, now=now, refresh=refresh,
                                      cache_bust=True)
        else:
            event = await self._event(slug, now=now, refresh=refresh)
        period = horizon * 60
        start = datetime.fromtimestamp(int((opened or now).timestamp()) // period * period, UTC)
        window = self._window(event, asset=asset, horizon=horizon, start=start, now=now)
        if not start <= now < window.closes:
            raise MarketUnavailable("window_not_open")
        if not window.accepting_orders:
            raise MarketUnavailable("orders_unavailable")
        market = event["markets"][0]
        tokens = _decode_array(market.get("clobTokenIds"))
        if len(tokens) != 2 or tokens[0] == tokens[1] or not all(
            x.isascii() and x.isdecimal() and len(x) > 30 for x in tokens
        ):
            raise MarketUnavailable("token_mapping")
        condition = market.get("conditionId")
        if not isinstance(condition, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition):
            raise MarketUnavailable("condition_id")
        async def book(token_id: str) -> dict:
            res = await self._http().get(f"{CLOB}/book", params={"token_id": token_id})
            res.raise_for_status()
            result = res.json()
            if (
                not isinstance(result, dict) or result.get("asset_id") != token_id
                or result.get("market") != condition
            ):
                raise MarketUnavailable("book_identity")
            return result

        tasks = [asyncio.create_task(book(token)) for token in tokens]
        try:
            up_book, down_book = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        received = self._receipt_clock()
        # Use the OLDER source book clock. A local HTTP receipt must not reset
        # source age to zero and permit 25 more seconds of stale delivery.
        quoted = min(_book_time(up_book, now=received), _book_time(down_book, now=received))
        if window.closes <= received:
            raise MarketUnavailable("window_not_open")
        # Preserve exact Gamma fee metadata and both token-specific books
        # at the same read. Gamma's schedule is official public metadata;
        # the hash proves RivaL did not later rewrite this snapshot. It is
        # not a CLOB fee attestation or proof of an actual filled order.
        fee_parts = {
            "slug": slug, "condition_id": condition,
            "up_token_id": tokens[0], "down_token_id": tokens[1],
            "quote_at": quoted.isoformat(), "received_at": received.isoformat(),
            "market_version": market.get("version"),
            "fees_enabled": market.get("feesEnabled"),
            "fee_schedule": market.get("feeSchedule"),
            "fee_rate": _fee_rate(market),
            "up_book_sha256": hashlib.sha256(json.dumps(
                up_book, sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest(),
            "down_book_sha256": hashlib.sha256(json.dumps(
                down_book, sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest(),
            "shares": REFERENCE_SHARES,
            # Frozen depth actually used for the 10-share fee calculation.
            # A bare source-book hash alone cannot replay quoted costs.
            "up_ask_fills": _filled_ask_trace(up_book, now=received),
            "down_ask_fills": _filled_ask_trace(down_book, now=received),
            "up_best_bid": _best_bid(up_book),
            "down_best_bid": _best_bid(down_book),
        }
        fee_evidence = {
            **fee_parts,
            "receipt_sha256": hashlib.sha256(json.dumps(
                fee_parts, sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest(),
            "cost_status": (
                "fee_schedule_unverified" if _fee_rate(market) is None
                else "book_trace_unverified" if (
                    fee_parts["up_ask_fills"] is None or fee_parts["down_ask_fills"] is None
                    or fee_parts["up_best_bid"] is None or fee_parts["down_best_bid"] is None
                ) else "gamma_fee_and_depth_paper_only"),
            "actual_fills_proven": False,
        }
        return PolymarketNotice(
            asset=asset, horizon=horizon, issued=start, expires=window.closes,
            slug=slug, up_ask=_best_ask(up_book, now=received),
            down_ask=_best_ask(down_book, now=received), quote_at=quoted,
            up_average_ask=_average_ask(up_book, now=received),
            down_average_ask=_average_ask(down_book, now=received), received_at=received,
            condition_id=condition, up_token_id=tokens[0], down_token_id=tokens[1],
            resolution_source=market.get("resolutionSource") or event.get("resolutionSource"),
            price_to_beat=window.price_to_beat,
            up_bid=_best_bid(up_book), down_bid=_best_bid(down_book),
            fee_rate=_fee_rate(market), fee_evidence=fee_evidence,
            up_cost=_average_cost(up_book, now=received, rate=_fee_rate(market)),
            down_cost=_average_cost(down_book, now=received, rate=_fee_rate(market)),
            rules=(fit_embed_field_value(market["description"], budget=2000)
                   if isinstance(market.get("description"), str) else None),
        )

    async def active(self, *, now: datetime | None = None) -> list[PolymarketNotice]:
        """Scan every exact market without a 36-request public REST burst.

        The board, contract research and passive scan share this reader.
        All asset/timeframe lookups previously started simultaneously; each
        can request one Gamma event and two CLOB books. Constrain only this
        bulk scan, never on-demand UI reads, without relaxing verification.
        Each admitted lookup retains its normal end-to-end deadline.
        """
        async def inspect(asset: str, horizon: int) -> PolymarketNotice | None:
            async with self._bulk_limit:
                return await self.market(asset, horizon, now=now)

        outcomes = await asyncio.gather(
            *(inspect(asset, horizon) for asset in ASSETS for horizon in HORIZONS),
            return_exceptions=True,
        )
        return [x for x in outcomes if isinstance(x, PolymarketNotice)]
