"""Polymarket US crypto price-target (one-touch) collection, Slice 5.

New US registration adopting the N1 options-implied method's shape
(ALIGNMENT 2026-12-01 section 3): N1's verdict arm
(goal_6615d645f2d4) is Polymarket.com only, so nothing here pools
with N1, imports its floors, or reads its tables. BTC/ETH form the
main arm (scope ``targets_btceth``); SOL/XRP form a separate sub-arm
(scope ``targets_solxrp``) because their Deribit chains are thin
USDC-settled linear chains (measured in the N1 SOL/XRP feasibility
note, 2026-11-20). This module is collection + storage only: no
issuance, no grading, no gate.

STEP 0 settlement pin, verified VERBATIM from live US market detail
on 2026-12-01 (not carried over from the probe or from N1's
Polymarket.com Binance-candle pin): these markets are one-touch on
the CF Benchmarks real-time index named per coin (BRTI / ETHUSD_RTI
/ SOLUSD_RTI / XRPUSD_RTI), settled on a TRIMMED MEAN over any
sixty-second period -- the index prices published during the sixty
seconds are collected, the highest 20% and lowest 20% are removed,
and the remaining values are averaged (rounded per the market's own
description). If that trimmed mean reaches the strike at any point
in the window the market settles Yes and may settle early. This is a
DIFFERENT pin from the Up/Down lane's 60-price simple average in the
final minute. The full description text is stored verbatim per
market (``rules_text`` + ``rules_sha256``) at first discovery, and
the per-market ``feeCoefficient`` is stored with it -- measured live
2026-12-01 at 0.11 on every sampled target market (the probe's
search-level 0.095 figure does NOT hold on market detail for this
family; the stored per-market value is authoritative either way).

Venue reads mirror ``pmus_updown.py``: public unauthenticated httpx
against ``https://gateway.polymarket.us`` -- discovery via
``/v1/search`` per asset, pins only from ``/v1/market/slug/{slug}``
detail (a market lands only when its detail ``assetPriceTerms``
says ``ASSET_PRICE_MARKET_TYPE_ONE_TOUCH`` with a strike and a
window), top of book via ``/v1/markets/{slug}/bbo`` with empty-book
nulls stored as NULL, never 0.

Deribit surface snapshots reuse the N1 recorder's pattern
(``options_surface.py``: one ``public/get_book_summary_by_currency``
call per currency, raw venue fields persisted) into this lane's OWN
table, hourly cadence being sufficient for the baseline's
calibration. Measured live 2026-12-01: BTC/ETH options answer under
currencies BTC/ETH with names like ``BTC-20NOV26-64000-P`` (the
in-repo parser is reused); SOL/XRP options answer ONLY under
currency USDC with names like ``SOL_USDC-26MAR27-112-P`` (decimal
strikes use a ``d`` separator, e.g. ``0d295``) -- a local extended
parser handles those and rows are filtered to the asset's prefix.
Free public API, no keys.

Both snapshot tables are registered in ``retention.AGED_TABLES`` at
35 days in this same change (the N1 recorder tables' no-retention
growth is the counter-example). Markets/calls/grades are permanent.

Collector pacing (fix 2026-12-02): this lane shipped without the
gateway pacing the Up/Down lane gained in its 429 fix -- the bot
loop paced BETWEEN series only, while the ~200 reads inside one
series fired back-to-back. Measured in the production container on
2026-12-02: sequential unpaced gateway reads succeed ~45 times,
then the gateway answers HTTP 429 (Retry-After: 10, Cloudflare
access-denied body), so each hourly series burst failed nearly
every market after the first few dozen (1,773 per-market failure
rows from 02:00Z to 05:09Z, against 88 snapshots landed). Series
capture now paces gateway requests (0.25 s, the Up/Down/catalog
value), treats a 429 as series-level information (back off
honouring Retry-After up to a cap, keep the rows already fetched,
skip the rest of the series) instead of per-market noise, and
``capture`` shares one throttle state across its series.

Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, time

import httpx

from parlay_bot.perpetuals.options_surface import (
    DERIBIT_BASE,
    parse_instrument_name,
)
from parlay_bot.perpetuals.pmus_updown import parse_bbo

_LOG = logging.getLogger(__name__)

PMUS_BASE = "https://gateway.polymarket.us"

ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP")
MAIN_ASSETS: tuple[str, ...] = ("BTC", "ETH")
SUB_ASSETS: tuple[str, ...] = ("SOL", "XRP")

# Slug prefixes per asset, measured from live search/detail payloads.
SLUG_PREFIXES: dict[str, str] = {
    "BTC": "cpc-btc-", "ETH": "cpceth-eth-",
    "SOL": "cpcsol-sol-", "XRP": "cpcxrp-xrp-",
}
# Fallback rounding of the official settlement value per index, used
# only when the market's own description states no rounding (the
# annual series' short-form text states none). The description wins
# whenever it speaks: measured live, the SOL target text rounds to
# 2dp even though the SOL Up/Down pin rounds to 4dp.
ROUNDING_DP: dict[str, int] = {
    "BRTI": 2, "ETHUSD_RTI": 2, "SOLUSD_RTI": 4, "XRPUSD_RTI": 5,
}
_ROUNDING_RE = re.compile(r"rounded to the nearest (\d+) decimal places")

ONE_TOUCH_MARKET_TYPE = "ASSET_PRICE_MARKET_TYPE_ONE_TOUCH"

# Collector pacing (see module docstring): gateway reads are spread
# 0.25 s apart, the value proven by the Up/Down and catalog lanes on
# this gateway, instead of firing back-to-back, which is what tripped
# the 429s.
TARGET_REQUEST_DELAY_SECONDS = 0.25
# A 429's Retry-After is honoured up to this cap: the rest of the
# series is skipped anyway, and the bot loop's own collection
# interval supplies the remaining cooldown, so a long venue backoff
# must not stall the lane steps that share the loop iteration.
TARGET_MAX_429_BACKOFF_SECONDS = 5.0
TARGET_DEFAULT_429_BACKOFF_SECONDS = 1.0


def _is_rate_limited(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) == 429


def _retry_after_seconds(exc: BaseException) -> float | None:
    """The 429's Retry-After delay in seconds, when it is numeric."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    raw = None
    for key in ("Retry-After", "retry-after"):
        try:
            raw = headers.get(key)
        except Exception:  # noqa: BLE001 - exotic header mapping
            raw = None
        if raw is not None:
            break
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return None  # HTTP-date form: fall back to the default backoff
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


@dataclass
class _CycleState:
    """Per-cycle gateway pacing/throttle state, shared across series."""

    throttled: bool = False
    gateway_requests: int = 0


def scope_for_asset(asset: str) -> str:
    """The gate scope a coin's targets belong to (separate sub-arm)."""
    return "targets_btceth" if asset in MAIN_ASSETS else "targets_solxrp"


def settlement_pin(index_symbol: str | None) -> str:
    """The per-market settlement pin stored once at discovery."""
    return f"cf_benchmarks_one_touch_trimmed_mean_60s:{index_symbol or 'unknown'}"


@dataclass(frozen=True)
class PmusTargetSeriesSpec:
    query: str  # the /v1/search discovery query
    asset: str


SERIES_SPECS: tuple[PmusTargetSeriesSpec, ...] = (
    PmusTargetSeriesSpec("Bitcoin hit", "BTC"),
    PmusTargetSeriesSpec("Ethereum hit", "ETH"),
    PmusTargetSeriesSpec("Solana hit", "SOL"),
    PmusTargetSeriesSpec("XRP hit", "XRP"),
    # The annual BTC targets (100k/150k/200k) surface under the
    # price-target query, not the hit queries (measured live).
    PmusTargetSeriesSpec("Bitcoin price target", "BTC"),
)


def is_target_candidate(asset: str, slug: str | None) -> bool:
    """Slug-shape pre-filter; the detail read is the real gate.

    Candidates carry ``-hit-`` / ``-hitprice-`` or the annual/monthly
    ``<n>k-<date>`` strike shape. Terminal ``-above-`` markets share
    the search results and are excluded here AND by the detail's
    ONE_TOUCH check, so a candidate that is not one-touch never
    lands either way.
    """
    if not slug or not slug.startswith(SLUG_PREFIXES[asset]):
        return False
    if "-hit-" in slug or "-hitprice-" in slug:
        return True
    return re.search(r"-\d+(?:\.\d+)?k-\d", slug) is not None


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


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("pmus target snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


def discover_markets(payload: dict, spec: PmusTargetSeriesSpec) -> list[dict]:
    """Candidate markets from one search payload, deduped by market id.

    Search rows carry no trusted pins -- this returns only the
    identity fields (id / slug / series) the detail read needs.
    """
    if not isinstance(payload, dict):
        return []
    found: dict[str, dict] = {}
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        category = _text(event.get("category")) or ""
        if category and category != "crypto":
            continue
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            market_id = market.get("id")
            slug = _text(market.get("slug"))
            if market_id is None or not is_target_candidate(spec.asset, slug):
                continue
            key = str(market_id)
            if key in found:
                continue
            found[key] = {
                "market_id": key, "slug": slug,
                "series_slug": _text(event.get("seriesSlug")),
                "event_slug": _text(event.get("slug")),
            }
    return list(found.values())


def rounding_from_description(description: str | None,
                              index_symbol: str | None) -> int | None:
    """Rounding stated in the market's own text, else the index map."""
    if description:
        match = _ROUNDING_RE.search(description)
        if match:
            return int(match.group(1))
    return ROUNDING_DP.get(index_symbol or "")


def target_market_row(spec: PmusTargetSeriesSpec, discovered: dict,
                      detail: dict) -> dict | None:
    """One dimension row from a market DETAIL payload, or None.

    The pin comes from the detail's own ``assetPriceTerms``: the
    market type must be ONE_TOUCH and it must carry a strike, a
    direction and a window. The full description is the rules text,
    stored verbatim with its sha256.
    """
    if not isinstance(detail, dict):
        return None
    market = detail.get("market") if isinstance(detail.get("market"), dict) else detail
    terms = market.get("assetPriceTerms")
    if not isinstance(terms, dict):
        return None
    if terms.get("marketType") != ONE_TOUCH_MARKET_TYPE:
        return None
    slug = _text(market.get("slug")) or discovered.get("slug")
    market_id = market.get("id")
    if slug is None or market_id is None:
        return None
    strike_obj = terms.get("strike")
    strike = _num(strike_obj.get("value")) if isinstance(strike_obj, dict) else None
    window_start = _text(terms.get("windowStart"))
    window_end = _text(terms.get("windowEnd"))
    direction_raw = str(terms.get("direction") or "")
    direction = ("up" if direction_raw.endswith("_UP")
                 else "down" if direction_raw.endswith("_DOWN") else None)
    index_symbol = _text(terms.get("indexSymbol"))
    if (strike is None or strike <= 0 or window_start is None
            or window_end is None or direction is None
            or index_symbol not in ROUNDING_DP):
        return None
    description = _text(market.get("description"))
    digest = (hashlib.sha256(description.encode()).hexdigest()
              if description else None)
    return {
        "slug": slug,
        "market_id": str(market_id),
        "family": "crypto_targets",
        "scope": scope_for_asset(spec.asset),
        "asset": spec.asset,
        "series_slug": discovered.get("series_slug"),
        "horizon": _text(terms.get("horizon")),
        "direction": direction,
        "strike": strike,
        "window_start": window_start,
        "window_end": window_end,
        "index_symbol": index_symbol,
        "rounding_dp": rounding_from_description(description, index_symbol),
        "settlement_source": settlement_pin(index_symbol),
        "rules_text": description,
        "rules_sha256": digest,
        "fee_coefficient": _num(market.get("feeCoefficient")),
        "contract_terms_url": _text(market.get("contractTermsUrl")),
        "title": _text(market.get("title")) or _text(market.get("question")),
    }


# ---------------------------------------------------------------------------
# Deribit surface parsing (pattern reused from options_surface.py)
# ---------------------------------------------------------------------------

_USDC_INSTRUMENT = re.compile(
    r"^([A-Z]{2,10})_USDC-(\d{1,2})([A-Z]{3})(\d{2})-"
    r"([0-9]+(?:[d.][0-9]+)?)-([CP])$"
)
_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_EXPIRY_TIME = time(8, 0)  # Deribit options expire 08:00 UTC


def deribit_currency(asset: str) -> str:
    """The book-summary currency an asset's options answer under."""
    return asset if asset in MAIN_ASSETS else "USDC"


def parse_target_instrument(name) -> dict | None:
    """Terms from a Deribit option name, inverse or USDC-linear.

    BTC/ETH names go through the in-repo N1 parser unchanged; the
    USDC-linear names (``SOL_USDC-26MAR27-112-P``, decimal strikes
    written ``0d295``) are parsed here. Anything else yields None.
    """
    terms = parse_instrument_name(name)
    if terms is not None:
        return {"asset": terms.currency, "expiry_at": terms.expiry_at,
                "strike": terms.strike, "option_type": terms.option_type}
    if not isinstance(name, str):
        return None
    match = _USDC_INSTRUMENT.match(name.strip())
    if match is None:
        return None
    asset, day, month_name, year, strike, flag = match.groups()
    month = _MONTHS.get(month_name)
    if month is None:
        return None
    try:
        expiry = datetime(2000 + int(year), month, int(day),
                          _EXPIRY_TIME.hour, _EXPIRY_TIME.minute,
                          tzinfo=UTC)
        level = float(strike.replace("d", "."))
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(level) or level <= 0:
        return None
    return {"asset": asset, "expiry_at": expiry, "strike": level,
            "option_type": "call" if flag == "C" else "put"}


def _num_strict(value) -> float | None:
    """A finite numeric field, or None (bools/strings are not numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    level = float(value)
    return level if math.isfinite(level) else None


def surface_rows(payload, *, asset: str, index_price=None) -> tuple[list[dict], int]:
    """Row dicts for ONE asset from a book-summary envelope.

    Mirrors ``options_surface.surface_rows``: an entry lands only if
    its instrument name parses (for this asset) and its mark price
    and mark IV are finite numbers; bid/ask/underlying persist when
    stated and stay NULL when not. Returns (rows, skipped).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
        raise TypeError("Deribit book summary envelope lacks a result list")
    index = _num_strict(index_price)
    rows: list[dict] = []
    skipped = 0
    for entry in payload["result"]:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        terms = parse_target_instrument(entry.get("instrument_name"))
        mark_price = _num_strict(entry.get("mark_price"))
        mark_iv = _num_strict(entry.get("mark_iv"))
        if (terms is None or terms["asset"] != asset
                or mark_price is None or mark_iv is None):
            skipped += 1
            continue
        rows.append({
            "asset": asset,
            "currency": deribit_currency(asset),
            "instrument_name": entry["instrument_name"],
            "expiry_at": terms["expiry_at"],
            "strike": terms["strike"],
            "option_type": terms["option_type"],
            "mark_price": mark_price,
            "mark_iv": mark_iv,
            "bid_price": _num_strict(entry.get("bid_price")),
            "ask_price": _num_strict(entry.get("ask_price")),
            "underlying_price": _num_strict(entry.get("underlying_price")),
            "index_price": index,
        })
    return rows, skipped


# ---------------------------------------------------------------------------
# Storage + collectors
# ---------------------------------------------------------------------------

_MARKET_COLUMNS = (
    "slug", "market_id", "family", "scope", "asset", "series_slug",
    "horizon", "direction", "strike", "window_start", "window_end",
    "index_symbol", "rounding_dp", "settlement_source", "rules_text",
    "rules_sha256", "fee_coefficient", "contract_terms_url", "title",
    "discovered_at",
)

_SNAPSHOT_COLUMNS = (
    "market_key", "snapshot_at", "best_bid", "best_ask", "last_price",
    "bid_shares", "ask_shares", "shares_traded", "open_interest", "state",
)

_SURFACE_COLUMNS = (
    "snapshot_at", "asset", "currency", "instrument_name", "expiry_at",
    "strike", "option_type", "mark_price", "mark_iv", "bid_price",
    "ask_price", "underlying_price", "index_price",
)


class PmusTargetsRecorder:
    """Idempotent storage + public-API capture for PMUS targets.

    ``capture`` re-discovers every series (slugs roll), reads each
    candidate's detail for its pin, snapshots its BBO, and refreshes
    the Deribit surface per asset. Each series/market/asset inside a
    cycle is failure-isolated. Surface capture is a separate entry
    point (``capture_surface``) so the wiring may run it on an hourly
    cadence while BBO capture runs faster.
    """

    def __init__(self, store, *,
                 request_delay_seconds: float =
                 TARGET_REQUEST_DELAY_SECONDS,
                 max_backoff_seconds: float =
                 TARGET_MAX_429_BACKOFF_SECONDS,
                 sleep=None):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._request_delay_seconds = max(0.0, float(request_delay_seconds))
        self._max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self._sleep = sleep if sleep is not None else asyncio.sleep

    # -- schema ------------------------------------------------------------

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return f"""
CREATE TABLE IF NOT EXISTS rival_pmus_target_markets (
    market_key {auto_id},
    slug TEXT NOT NULL, market_id TEXT NOT NULL,
    family TEXT NOT NULL, scope TEXT NOT NULL, asset TEXT NOT NULL,
    series_slug TEXT, horizon TEXT, direction TEXT NOT NULL,
    strike DOUBLE PRECISION NOT NULL,
    window_start TEXT NOT NULL, window_end TEXT NOT NULL,
    index_symbol TEXT, rounding_dp INTEGER,
    settlement_source TEXT NOT NULL, rules_text TEXT,
    rules_sha256 TEXT, fee_coefficient DOUBLE PRECISION,
    contract_terms_url TEXT, title TEXT, discovered_at TEXT NOT NULL,
    UNIQUE (slug)
);
CREATE INDEX IF NOT EXISTS idx_pmus_target_markets_window
    ON rival_pmus_target_markets (window_end, asset);
CREATE TABLE IF NOT EXISTS rival_pmus_target_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    last_price DOUBLE PRECISION, bid_shares DOUBLE PRECISION,
    ask_shares DOUBLE PRECISION, shares_traded DOUBLE PRECISION,
    open_interest DOUBLE PRECISION, state TEXT,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_pmus_target_snapshots_at
    ON rival_pmus_target_snapshots (snapshot_at);
CREATE TABLE IF NOT EXISTS rival_pmus_target_surface_snapshots (
    snapshot_at TEXT NOT NULL, asset TEXT NOT NULL,
    currency TEXT NOT NULL, instrument_name TEXT NOT NULL,
    expiry_at TEXT NOT NULL, strike DOUBLE PRECISION NOT NULL,
    option_type TEXT NOT NULL,
    mark_price DOUBLE PRECISION NOT NULL, mark_iv DOUBLE PRECISION NOT NULL,
    bid_price DOUBLE PRECISION, ask_price DOUBLE PRECISION,
    underlying_price DOUBLE PRECISION, index_price DOUBLE PRECISION,
    PRIMARY KEY (snapshot_at, instrument_name)
);
CREATE INDEX IF NOT EXISTS idx_pmus_target_surface_asset
    ON rival_pmus_target_surface_snapshots (asset, snapshot_at);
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
                "INSERT INTO rival_pmus_target_markets ("
                + ", ".join(_MARKET_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _MARKET_COLUMNS)
                + ") ON CONFLICT (slug) DO NOTHING", values)
            found = conn.execute(
                "SELECT market_key FROM rival_pmus_target_markets "
                "WHERE slug=?", (row["slug"],)).fetchone()
        return int(found["market_key"]) if found is not None else None

    def record_snapshot(self, market_key: int, bbo: dict, *,
                        snapshot_at: datetime) -> bool:
        self.initialize()
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_target_snapshots ("
                + ", ".join(_SNAPSHOT_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _SNAPSHOT_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                (market_key, _iso(snapshot_at), bbo.get("best_bid"),
                 bbo.get("best_ask"), bbo.get("last_price"),
                 bbo.get("bid_shares"), bbo.get("ask_shares"),
                 bbo.get("shares_traded"), bbo.get("open_interest"),
                 bbo.get("state"))).fetchall()
        return bool(landed)

    def record_surface(self, rows: list[dict], *,
                       snapshot_at: datetime) -> int:
        """Persist one surface snapshot's rows; returns rows written."""
        self.initialize()
        stamp = _iso(snapshot_at)
        pending = [
            (stamp, row["asset"], row["currency"], row["instrument_name"],
             _iso(row["expiry_at"]), row["strike"], row["option_type"],
             row["mark_price"], row["mark_iv"], row.get("bid_price"),
             row.get("ask_price"), row.get("underlying_price"),
             row.get("index_price"))
            for row in rows
        ]
        written = 0
        with self._lock, self.store.connect() as conn:
            for offset in range(0, len(pending), 100):
                chunk = pending[offset:offset + 100]
                placeholders = ", ".join(
                    "(" + ",".join("?" for _ in _SURFACE_COLUMNS) + ")"
                    for _ in chunk)
                params = tuple(item for values in chunk for item in values)
                landed = conn.execute(
                    "INSERT INTO rival_pmus_target_surface_snapshots ("
                    + ", ".join(_SURFACE_COLUMNS) + ") VALUES "
                    + placeholders
                    + " ON CONFLICT DO NOTHING RETURNING instrument_name",
                    params).fetchall()
                written += len(landed)
        return written

    # -- reads (tests / later slices) -----------------------------------------

    def markets(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_target_markets "
                "ORDER BY market_key")]

    def snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_target_snapshots "
                "ORDER BY snapshot_at, market_key")]

    def surface_snapshots(self, *, asset: str | None = None) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            if asset is None:
                rows = conn.execute(
                    "SELECT * FROM rival_pmus_target_surface_snapshots "
                    "ORDER BY snapshot_at, instrument_name")
            else:
                rows = conn.execute(
                    "SELECT * FROM rival_pmus_target_surface_snapshots "
                    "WHERE asset=? ORDER BY snapshot_at, instrument_name",
                    (asset,))
            return [dict(row) for row in rows]

    # -- venue reads -------------------------------------------------------------

    async def _pace(self, state: _CycleState) -> None:
        """Spread gateway requests out; the first call of a cycle is free."""
        if state.gateway_requests > 0 and self._request_delay_seconds > 0:
            await self._sleep(self._request_delay_seconds)
        state.gateway_requests += 1

    async def _note_rate_limited(self, state: _CycleState,
                                 exc: BaseException) -> None:
        """Mark the cycle throttled and back off (Retry-After, capped)."""
        state.throttled = True
        backoff = _retry_after_seconds(exc)
        if backoff is None:
            backoff = TARGET_DEFAULT_429_BACKOFF_SECONDS
        backoff = min(backoff, self._max_backoff_seconds)
        _LOG.warning("pmus target gateway 429: backing off %.2fs, "
                     "skipping the rest of this series' gateway fetches",
                     backoff)
        if backoff > 0:
            await self._sleep(backoff)

    async def _search(self, client: httpx.AsyncClient,
                      spec: PmusTargetSeriesSpec, *,
                      state: _CycleState | None = None) -> list[dict]:
        if state is not None:
            await self._pace(state)
        response = await client.get(
            PMUS_BASE + "/v1/search",
            params={"query": spec.query, "limit": 50})
        response.raise_for_status()
        payload = response.json()
        return discover_markets(payload, spec)

    async def _detail(self, client: httpx.AsyncClient, slug: str, *,
                      state: _CycleState | None = None) -> dict | None:
        if state is not None:
            await self._pace(state)
        response = await client.get(PMUS_BASE + f"/v1/market/slug/{slug}")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None

    async def _bbo(self, client: httpx.AsyncClient, slug: str, *,
                   state: _CycleState | None = None) -> dict | None:
        if state is not None:
            await self._pace(state)
        response = await client.get(PMUS_BASE + f"/v1/markets/{slug}/bbo")
        response.raise_for_status()
        return parse_bbo(response.json())

    async def capture_series(self, client: httpx.AsyncClient,
                             spec: PmusTargetSeriesSpec, *,
                             now: datetime,
                             _state: _CycleState | None = None) -> dict:
        state = _state if _state is not None else _CycleState()
        receipt: dict = {"discovered": 0, "rows": 0, "skipped": 0}
        if state.throttled:
            receipt["throttled"] = True
            return receipt
        try:
            discovered = await self._search(client, spec, state=state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_rate_limited(exc):
                await self._note_rate_limited(state, exc)
                receipt["throttled"] = True
                return receipt
            raise
        items: list[dict] = []
        seen_slugs: set[str] = set()
        for item in discovered:
            if item["slug"] in seen_slugs:
                continue
            seen_slugs.add(item["slug"])
            items.append(item)
        receipt["discovered"] = len(items)
        for index, item in enumerate(items):
            if state.throttled:
                receipt["skipped"] += len(items) - index
                break
            try:
                detail = await self._detail(client, item["slug"],
                                            state=state)
                row = (target_market_row(spec, item, detail)
                       if detail else None)
                if row is None:
                    receipt["skipped"] += 1
                    continue
                key = await asyncio.to_thread(
                    self.record_market, row, snapshot_at=now)
                if key is None:
                    receipt["skipped"] += 1
                    continue
                bbo = await self._bbo(client, item["slug"], state=state)
                if bbo is None:
                    receipt["skipped"] += 1
                    continue
                if await asyncio.to_thread(
                        self.record_snapshot, key, bbo, snapshot_at=now):
                    receipt["rows"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one market stays local
                if _is_rate_limited(exc):
                    await self._note_rate_limited(state, exc)
                    receipt["skipped"] += 1
                    receipt["skipped"] += len(items) - index - 1
                    break
                _LOG.warning("pmus target capture failed slug=%s error=%s",
                             item["slug"], type(exc).__name__)
                receipt["skipped"] += 1
        if state.throttled:
            receipt["throttled"] = True
        return receipt

    # -- Deribit surface -------------------------------------------------------

    async def _deribit_fetch(self, client: httpx.AsyncClient, path: str,
                             params: dict) -> object:
        response = await client.get(DERIBIT_BASE + path, params=params)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            raise ValueError(f"Deribit returned an error for {path}")
        return payload

    async def capture_surface_asset(self, client: httpx.AsyncClient,
                                    asset: str, *, now: datetime,
                                    payload=None) -> dict:
        """Fetch + store one asset's surface; never raises for venue faults.

        ``payload`` lets the USDC book summary be fetched once and
        shared between SOL and XRP.
        """
        try:
            if payload is None:
                payload = await self._deribit_fetch(
                    client, "get_book_summary_by_currency",
                    {"currency": deribit_currency(asset), "kind": "option"})
            index_price = None
            try:
                index_payload = await self._deribit_fetch(
                    client, "get_index_price",
                    {"index_name": f"{asset.lower()}_usd"})
                if isinstance(index_payload, dict):
                    result = index_payload.get("result")
                    if isinstance(result, dict):
                        index_price = result.get("index_price")
            except Exception:  # noqa: BLE001 - the index print is best-effort
                index_price = None
            rows, skipped = surface_rows(
                payload, asset=asset, index_price=index_price)
            written = await asyncio.to_thread(
                self.record_surface, rows, snapshot_at=now)
            return {"asset": asset, "rows": written, "skipped": skipped}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one asset's outage is local
            return {"asset": asset, "error": type(exc).__name__}

    async def capture_surface(self, client: httpx.AsyncClient, *,
                              now: datetime) -> dict:
        """One surface cycle over all four assets, failure-isolated."""
        receipt: dict = {}
        usdc_payload = None
        try:
            usdc_payload = await self._deribit_fetch(
                client, "get_book_summary_by_currency",
                {"currency": "USDC", "kind": "option"})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - SOL/XRP degrade together only
            usdc_payload = None
        for asset in ASSETS:
            shared = usdc_payload if asset in SUB_ASSETS else None
            receipt[asset] = await self.capture_surface_asset(
                client, asset, now=now, payload=shared)
        return receipt

    # -- the cycle -----------------------------------------------------------------

    async def capture(self, client: httpx.AsyncClient, *,
                      now: datetime) -> dict:
        """One cycle: re-discover every series, then the Deribit surface."""
        receipt: dict = {}
        state = _CycleState()
        for spec in SERIES_SPECS:
            try:
                part = await self.capture_series(client, spec, now=now,
                                                 _state=state)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one series stays local
                part = {"error": "capture_failed"}
            prior = receipt.get(spec.asset)
            if prior and "discovered" in prior and "discovered" in part:
                part = {key: prior.get(key, 0) + part.get(key, 0)
                        for key in ("discovered", "rows", "skipped")}
            receipt[spec.asset] = part
        try:
            receipt["surface"] = await self.capture_surface(client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            receipt["surface"] = {"error": "capture_failed"}
        return receipt


__all__ = [
    "ASSETS",
    "MAIN_ASSETS",
    "PMUS_BASE",
    "ROUNDING_DP",
    "SERIES_SPECS",
    "SUB_ASSETS",
    "TARGET_DEFAULT_429_BACKOFF_SECONDS",
    "TARGET_MAX_429_BACKOFF_SECONDS",
    "TARGET_REQUEST_DELAY_SECONDS",
    "PmusTargetSeriesSpec",
    "PmusTargetsRecorder",
    "deribit_currency",
    "discover_markets",
    "is_target_candidate",
    "parse_target_instrument",
    "rounding_from_description",
    "scope_for_asset",
    "settlement_pin",
    "surface_rows",
    "target_market_row",
]
