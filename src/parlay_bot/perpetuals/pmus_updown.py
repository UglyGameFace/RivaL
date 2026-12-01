"""Polymarket US Up/Down snapshots: the PMUS lane's shadow collection.

Slice 1 of the Polymarket US YES-list lane (DESIGN 2026-12-01):
collectors + storage + retention only. No issuance, no grading, no
gate, no Discord output -- the lane accrues silently, mirroring the
stock lane's ``stock_thresholds.py`` pattern (one recorder module,
idempotent DDL, terms stored once per market, snapshots carrying only
the key and top-of-book numbers, both snapshot tables registered in
``retention.AGED_TABLES`` at 35 days in this same change).

Venue: Polymarket US gateway (``https://gateway.polymarket.us``),
public unauthenticated httpx reads only (measured live 2026-12-01):

- Discovery via ``GET /v1/search?query=...`` per series query (the
  ``/v1/series`` listing is measured incomplete). Search-embedded
  markets are NOT trusted for pins: every discovered slug is read back
  through ``GET /v1/market/slug/{slug}``, whose payload carries the
  full ``assetPriceTerms`` (index symbol, horizon, window start/end,
  price to beat) and the full settlement description.
- Top of book via ``GET /v1/markets/{slug}/bbo``. An empty book has
  null best bid/ask -- stored as NULL, never 0.

Scope (measured live; 4h is EXCLUDED -- series existed for BTC/XRP
only with zero events and slug reads 404):

- crypto BTC/ETH/SOL/XRP x {5m, 15m, 1h, 1d}
- WTI crude (slug prefix ``cpwtif-``) x {15m, 1d}
- natural gas (slug prefix ``cpngf-``) x {15m, 1d}

Settlement pins are stored per market at discovery, never recomputed:
crypto settles on the CF Benchmarks real-time index named by
``indexSymbol`` (official start/end = average of 60 RTI prices in the
final minute, rounded per index; Up iff end >= start); oil/gas settle
on Chainlink futures mid-price streams (front month). Grading in a
later slice reads ONLY the venue's published result.

Underlying proxies (recorded honestly, never presented as the pin):
crypto = Coinbase public spot (``coinbase_spot`` /
``spot_proxy_not_brti`` -- real-time BRTI is licensed, not free);
WTI/NG = Yahoo front-month futures CL=F / NG=F (``yahoo_futures``),
mirroring the stock lane's Yahoo wrapper.

Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from parlay_bot.perpetuals.stock_thresholds import parse_yahoo_chart

_LOG = logging.getLogger(__name__)

PMUS_BASE = "https://gateway.polymarket.us"
COINBASE_BASE = "https://api.exchange.coinbase.com"
YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
YAHOO_FALLBACK_BASE = "https://query2.finance.yahoo.com/v8/finance/chart"

# ---------------------------------------------------------------------------
# Series scope (measured live 2026-12-01; DESIGN section 1-2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PmusSeriesSpec:
    query: str  # the /v1/search discovery query
    asset: str  # stored asset label ("BTC" | "WTI" | "NATGAS" | ...)
    family: str  # crypto_updown | oil_updown | gas_updown
    horizons: tuple[str, ...]
    category: str  # expected event category


SERIES_SPECS: tuple[PmusSeriesSpec, ...] = (
    PmusSeriesSpec("BTC Up or Down", "BTC", "crypto_updown",
                   ("5m", "15m", "1h", "1d"), "crypto"),
    PmusSeriesSpec("ETH Up or Down", "ETH", "crypto_updown",
                   ("5m", "15m", "1h", "1d"), "crypto"),
    PmusSeriesSpec("SOL Up or Down", "SOL", "crypto_updown",
                   ("5m", "15m", "1h", "1d"), "crypto"),
    PmusSeriesSpec("XRP Up or Down", "XRP", "crypto_updown",
                   ("5m", "15m", "1h", "1d"), "crypto"),
    PmusSeriesSpec("WTI Up or Down", "WTI", "oil_updown",
                   ("15m", "1d"), "finance"),
    PmusSeriesSpec("Natural Gas Up or Down", "NATGAS", "gas_updown",
                   ("15m", "1d"), "finance"),
)

# Rounding of the official settlement value, per index symbol (verbatim
# in each market's description; mapped here so the pin is explicit).
ROUNDING_DP: dict[str, int] = {
    "BRTI": 2, "ETHUSD_RTI": 2, "SOLUSD_RTI": 4, "XRPUSD_RTI": 5,
}
# Commodity pins carry no indexSymbol; rounding is in the description
# (WTI 2dp, natural gas 4dp) and priceDecimals agrees.
ASSET_ROUNDING_DP: dict[str, int] = {"WTI": 2, "NATGAS": 4}

# Underlying proxy sources per stored asset label.
COINBASE_PRODUCTS: dict[str, str] = {
    "BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD", "XRP": "XRP-USD",
}
YAHOO_FUTURES: dict[str, str] = {"WTI": "CL=F", "NATGAS": "NG=F"}
UNDERLYING_ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "WTI", "NATGAS")


def settlement_pin(family: str, index_symbol: str | None) -> str:
    """The per-market settlement pin stored once at discovery."""
    if family == "crypto_updown":
        return f"cf_benchmarks_rti:{index_symbol or 'unknown'}"
    if family == "oil_updown":
        return "chainlink_futures_mid:NY-USOIL/USD"
    return "chainlink_futures_mid:NatGas/USD"


def reference_kind(asset: str) -> str:
    """How the stored underlying proxy relates to the settlement pin."""
    return "spot_proxy_not_brti" if asset in COINBASE_PRODUCTS else "yahoo_futures"


def underlying_source(asset: str) -> str:
    return "coinbase_spot" if asset in COINBASE_PRODUCTS else "yahoo_chart"


# ---------------------------------------------------------------------------
# Payload parsing (pure functions; the replay tests drive these directly)
# ---------------------------------------------------------------------------


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        level = float(value)
    elif isinstance(value, str):
        try:
            level = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return level if math.isfinite(level) else None


def _price(value) -> float | None:
    """A 0..1 contract price from a ``{value, currency}`` object or scalar."""
    if isinstance(value, dict):
        value = value.get("value")
    level = _num(value)
    if level is None or not 0.0 <= level <= 1.0:
        return None
    return level


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("pmus snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


def horizon_of(series_slug: str | None) -> str | None:
    """The horizon suffix of a series slug (``btc-updown-15m`` -> ``15m``)."""
    if not series_slug:
        return None
    tail = series_slug.rsplit("-", 1)[-1]
    return tail if tail in ("5m", "15m", "1h", "4h", "1d") else None


def discover_markets(payload: dict, spec: PmusSeriesSpec) -> list[dict]:
    """In-scope markets from one search payload, deduped by market id.

    An event is in scope when its series slug's horizon suffix is one
    of the spec's horizons (4h never is) and its category matches the
    spec's. Search rows carry no trusted pins -- this returns only the
    identity fields (id / slug) the detail read needs.
    """
    if not isinstance(payload, dict):
        return []
    found: dict[str, dict] = {}
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        horizon = horizon_of(_text(event.get("seriesSlug")))
        if horizon is None or horizon not in spec.horizons:
            continue
        category = _text(event.get("category")) or ""
        if category and category != spec.category:
            continue
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            market_id = market.get("id")
            slug = _text(market.get("slug"))
            if market_id is None or slug is None:
                continue
            key = str(market_id)
            if key in found:
                continue
            found[key] = {
                "market_id": key, "slug": slug, "horizon": horizon,
                "series_slug": _text(event.get("seriesSlug")),
                "event_slug": _text(event.get("slug")),
            }
    return list(found.values())


def market_row(spec: PmusSeriesSpec, discovered: dict, detail: dict) -> dict | None:
    """One dimension row from a market DETAIL payload, or None.

    The pin comes from the detail's own ``assetPriceTerms``: without a
    price to beat and a window the market is not evidence. Crypto rows
    must name an RTI index; oil/gas rows must name their asset symbol.
    """
    if not isinstance(detail, dict):
        return None
    market = detail.get("market") if isinstance(detail.get("market"), dict) else detail
    terms = market.get("assetPriceTerms")
    if not isinstance(terms, dict):
        return None
    slug = _text(market.get("slug")) or discovered.get("slug")
    market_id = market.get("id")
    if slug is None or market_id is None:
        return None
    beat = terms.get("priceToBeat")
    price_to_beat = _num(beat.get("value")) if isinstance(beat, dict) else None
    window_start = _text(terms.get("windowStart"))
    window_end = _text(terms.get("windowEnd"))
    if price_to_beat is None or window_start is None or window_end is None:
        return None
    asset_info = terms.get("asset") if isinstance(terms.get("asset"), dict) else {}
    symbol = str(asset_info.get("symbol") or "").upper()
    index_symbol = _text(terms.get("indexSymbol"))
    if spec.family == "crypto_updown":
        if index_symbol not in ROUNDING_DP:
            return None
        rounding = ROUNDING_DP[index_symbol]
    else:
        expected = "WTI" if spec.family == "oil_updown" else "NATGAS"
        if symbol != expected:
            return None
        rounding = _num(terms.get("priceDecimals"))
        rounding = int(rounding) if rounding is not None else ASSET_ROUNDING_DP[expected]
    horizon = _text(terms.get("horizon")) or discovered.get("horizon")
    if horizon not in spec.horizons:
        return None
    description = _text(market.get("description"))
    digest = (hashlib.sha256(description.encode()).hexdigest()
              if description else None)
    return {
        "slug": slug,
        "market_id": str(market_id),
        "family": spec.family,
        "asset": spec.asset,
        "horizon": horizon,
        "window_start": window_start,
        "window_end": window_end,
        "index_symbol": index_symbol,
        "price_to_beat": price_to_beat,
        "rounding_dp": rounding,
        "settlement_source": settlement_pin(spec.family, index_symbol),
        "fee_coefficient": _num(market.get("feeCoefficient")),
        "contract_terms_url": _text(market.get("contractTermsUrl")),
        "title": _text(market.get("title")) or _text(market.get("question")),
        "rules_sha256": digest,
        "description": description,
    }


def parse_bbo(payload: dict) -> dict | None:
    """Top of book from a BBO payload; null sides stay None (NULL)."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("marketData")
    if not isinstance(data, dict):
        return None
    return {
        "best_bid": _price(data.get("bestBid")),
        "best_ask": _price(data.get("bestAsk")),
        "last_price": _price(data.get("lastTradePx")),
        "bid_shares": _num(data.get("bidShares")),
        "ask_shares": _num(data.get("askShares")),
        "shares_traded": _num(data.get("sharesTraded")),
        "open_interest": _num(data.get("openInterest")),
        "state": _text(data.get("state")),
    }


def parse_coinbase_ticker(payload: dict) -> float | None:
    """The last trade price from a Coinbase Exchange ticker payload."""
    if not isinstance(payload, dict):
        return None
    return _num(payload.get("price"))


# ---------------------------------------------------------------------------
# Storage + collectors
# ---------------------------------------------------------------------------

_MARKET_COLUMNS = (
    "slug", "market_id", "family", "asset", "horizon", "window_start",
    "window_end", "index_symbol", "price_to_beat", "rounding_dp",
    "settlement_source", "fee_coefficient", "contract_terms_url",
    "title", "rules_sha256", "discovered_at",
)

_SNAPSHOT_COLUMNS = (
    "market_key", "snapshot_at", "best_bid", "best_ask", "last_price",
    "bid_shares", "ask_shares", "shares_traded", "open_interest", "state",
)


class PmusUpDownRecorder:
    """Idempotent storage + public-API capture for the PMUS lane.

    One recorder owns all three PMUS tables. ``capture`` is the bot
    loop's entry point: slugs roll continuously, so every cycle
    re-discovers, and each series/source inside a cycle is
    failure-isolated.
    """

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False

    # -- schema ------------------------------------------------------------

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return f"""
CREATE TABLE IF NOT EXISTS rival_pmus_markets (
    market_key {auto_id},
    slug TEXT NOT NULL, market_id TEXT NOT NULL,
    family TEXT NOT NULL, asset TEXT NOT NULL, horizon TEXT NOT NULL,
    window_start TEXT NOT NULL, window_end TEXT NOT NULL,
    index_symbol TEXT, price_to_beat DOUBLE PRECISION NOT NULL,
    rounding_dp INTEGER, settlement_source TEXT NOT NULL,
    fee_coefficient DOUBLE PRECISION, contract_terms_url TEXT,
    title TEXT, rules_sha256 TEXT, discovered_at TEXT NOT NULL,
    UNIQUE (slug)
);
CREATE INDEX IF NOT EXISTS idx_pmus_markets_window
    ON rival_pmus_markets (window_end, asset);
CREATE TABLE IF NOT EXISTS rival_pmus_market_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    last_price DOUBLE PRECISION, bid_shares DOUBLE PRECISION,
    ask_shares DOUBLE PRECISION, shares_traded DOUBLE PRECISION,
    open_interest DOUBLE PRECISION, state TEXT,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_pmus_snapshots_at
    ON rival_pmus_market_snapshots (snapshot_at);
CREATE TABLE IF NOT EXISTS rival_pmus_underlying_snapshots (
    asset TEXT NOT NULL, snapshot_at TEXT NOT NULL,
    level DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (asset, snapshot_at)
);
"""

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(self._schema())
            self._ready = True

    # -- writes --------------------------------------------------------------

    def record_market(self, row: dict, *, snapshot_at: datetime) -> int | None:
        """Write the dimension row on first discovery; return its key."""
        self.initialize()
        stamp = _iso(snapshot_at)
        with self._lock, self.store.connect() as conn:
            values = tuple(
                stamp if column == "discovered_at" else row.get(column)
                for column in _MARKET_COLUMNS)
            conn.execute(
                "INSERT INTO rival_pmus_markets ("
                + ", ".join(_MARKET_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _MARKET_COLUMNS)
                + ") ON CONFLICT (slug) DO NOTHING", values)
            found = conn.execute(
                "SELECT market_key FROM rival_pmus_markets WHERE slug=?",
                (row["slug"],)).fetchone()
        return int(found["market_key"]) if found is not None else None

    def record_snapshot(self, market_key: int, bbo: dict, *,
                        snapshot_at: datetime) -> bool:
        self.initialize()
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_market_snapshots ("
                + ", ".join(_SNAPSHOT_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _SNAPSHOT_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                (market_key, _iso(snapshot_at), bbo.get("best_bid"),
                 bbo.get("best_ask"), bbo.get("last_price"),
                 bbo.get("bid_shares"), bbo.get("ask_shares"),
                 bbo.get("shares_traded"), bbo.get("open_interest"),
                 bbo.get("state"))).fetchall()
        return bool(landed)

    def record_underlyings(self, levels: list[dict], *,
                           snapshot_at: datetime) -> int:
        """Append underlying proxy levels; returns rows written."""
        self.initialize()
        stamp = _iso(snapshot_at)
        written = 0
        with self._lock, self.store.connect() as conn:
            for item in levels:
                if not isinstance(item, dict) or item.get("level") is None:
                    continue
                landed = conn.execute(
                    "INSERT INTO rival_pmus_underlying_snapshots "
                    "(asset, snapshot_at, level, source) VALUES "
                    "(?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING asset",
                    (item["asset"], stamp, item["level"],
                     item.get("source") or underlying_source(item["asset"]))
                    ).fetchall()
                written += len(landed)
        return written

    # -- reads (tests / later slices) -----------------------------------------

    def markets(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_markets ORDER BY market_key")]

    def snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_market_snapshots "
                "ORDER BY snapshot_at, market_key")]

    def underlying_snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_underlying_snapshots "
                "ORDER BY snapshot_at, asset")]

    # -- venue reads -------------------------------------------------------------

    async def _search(self, client: httpx.AsyncClient,
                      spec: PmusSeriesSpec) -> list[dict]:
        response = await client.get(
            PMUS_BASE + "/v1/search",
            params={"query": spec.query, "limit": 50})
        response.raise_for_status()
        payload = response.json()
        return discover_markets(payload, spec)

    async def _detail(self, client: httpx.AsyncClient, slug: str) -> dict | None:
        response = await client.get(PMUS_BASE + f"/v1/market/slug/{slug}")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None

    async def _bbo(self, client: httpx.AsyncClient, slug: str) -> dict | None:
        response = await client.get(PMUS_BASE + f"/v1/markets/{slug}/bbo")
        response.raise_for_status()
        return parse_bbo(response.json())

    async def capture_series(self, client: httpx.AsyncClient,
                             spec: PmusSeriesSpec, *,
                             now: datetime) -> dict:
        discovered = await self._search(client, spec)
        receipt: dict = {"discovered": len(discovered), "rows": 0,
                         "skipped": 0}
        for item in discovered:
            try:
                detail = await self._detail(client, item["slug"])
                row = market_row(spec, item, detail) if detail else None
                if row is None:
                    receipt["skipped"] += 1
                    continue
                key = await asyncio.to_thread(
                    self.record_market, row, snapshot_at=now)
                if key is None:
                    receipt["skipped"] += 1
                    continue
                bbo = await self._bbo(client, item["slug"])
                if bbo is None:
                    receipt["skipped"] += 1
                    continue
                if await asyncio.to_thread(
                        self.record_snapshot, key, bbo, snapshot_at=now):
                    receipt["rows"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one market stays local
                _LOG.warning("pmus capture failed slug=%s error=%s",
                             item["slug"], type(exc).__name__)
                receipt["skipped"] += 1
        return receipt

    # -- underlying proxies -------------------------------------------------------

    async def fetch_coinbase_level(self, client: httpx.AsyncClient,
                                   asset: str) -> dict | None:
        product = COINBASE_PRODUCTS[asset]
        try:
            response = await client.get(
                f"{COINBASE_BASE}/products/{product}/ticker")
        except Exception as exc:  # noqa: BLE001 - proxy stays local
            _LOG.warning("pmus coinbase fetch failed asset=%s error=%s",
                         asset, type(exc).__name__)
            return None
        if response.status_code != 200:
            _LOG.warning("ALERT pmus coinbase non-200 asset=%s status=%s",
                         asset, response.status_code)
            return None
        level = parse_coinbase_ticker(response.json())
        if level is None:
            return None
        return {"asset": asset, "level": level, "source": "coinbase_spot"}

    async def fetch_yahoo_level(self, client: httpx.AsyncClient,
                                asset: str) -> dict | None:
        """One futures symbol through the stock lane's Yahoo wrapper."""
        symbol = YAHOO_FUTURES[asset]
        for base in (YAHOO_BASE, YAHOO_FALLBACK_BASE):
            try:
                response = await client.get(
                    f"{base}/{quote(symbol, safe='')}",
                    params={"interval": "5m", "range": "1d"},
                    headers={"User-Agent": "Mozilla/5.0"})
            except Exception as exc:  # noqa: BLE001 - try the mirror host
                _LOG.warning("pmus yahoo fetch failed asset=%s error=%s",
                             asset, type(exc).__name__)
                continue
            if response.status_code != 200:
                _LOG.warning("ALERT pmus yahoo non-200 asset=%s status=%s",
                             asset, response.status_code)
                continue
            parsed = parse_yahoo_chart(response.json(), symbol)
            if parsed is not None and parsed["level"] is not None:
                return {"asset": asset, "level": parsed["level"],
                        "source": "yahoo_chart"}
        _LOG.warning("ALERT pmus yahoo underlying unavailable asset=%s", asset)
        return None

    async def capture_underlyings(self, client: httpx.AsyncClient, *,
                                  now: datetime) -> dict:
        levels = []
        for asset in UNDERLYING_ASSETS:
            try:
                parsed = await (self.fetch_coinbase_level(client, asset)
                                if asset in COINBASE_PRODUCTS
                                else self.fetch_yahoo_level(client, asset))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one asset stays local
                parsed = None
            if parsed is not None:
                levels.append(parsed)
        written = await asyncio.to_thread(
            self.record_underlyings, levels, snapshot_at=now)
        return {"assets": len(levels), "rows": written}

    # -- the cycle -----------------------------------------------------------------

    async def capture(self, client: httpx.AsyncClient, *,
                      now: datetime) -> dict:
        """One snapshot cycle: re-discover every series, then proxies."""
        receipt: dict = {}
        for spec in SERIES_SPECS:
            try:
                receipt[spec.asset] = await self.capture_series(
                    client, spec, now=now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one series stays local
                receipt[spec.asset] = {"error": "capture_failed"}
        try:
            receipt["underlyings"] = await self.capture_underlyings(
                client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            receipt["underlyings"] = {"error": "capture_failed"}
        return receipt


__all__ = [
    "COINBASE_PRODUCTS",
    "PMUS_BASE",
    "ROUNDING_DP",
    "SERIES_SPECS",
    "UNDERLYING_ASSETS",
    "PmusSeriesSpec",
    "PmusUpDownRecorder",
    "discover_markets",
    "horizon_of",
    "market_row",
    "parse_bbo",
    "parse_coinbase_ticker",
    "reference_kind",
    "settlement_pin",
    "underlying_source",
]
