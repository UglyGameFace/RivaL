"""Polymarket US daily weather snapshots: the PMUS weather lane.

Slice 4 of the Polymarket US YES-list lane (DESIGN 2026-12-01 section
3). This is a NEW arm: the frozen N2 weather test explicitly EXCLUDES
Polymarket US, so nothing here touches N2's epoch, floors, legs, or
its SQLite store. What is reused is N2's station-collection knowledge
(AWC METAR/SPECI and IEM ASOS/CLI feed patterns, and the Kalshi-side
settlement definition): Polymarket US weather settles on the **NWS
Climatological Report (Daily)** value at a station named in each
market's own description -- the climate-report definition, NOT the
Polymarket.com hourly-METAR definition.

Scope (verified live on the gateway 2026-12-01, public httpx reads):

- daily HIGH for 8 cities: Austin (KAUS), Los Angeles (KLAX),
  Chicago-MDW (KMDW), Miami (KMIA), NYC Central Park (KNYC),
  Philadelphia (KPHL), Seattle (KSEA), San Francisco (KSFO);
- daily LOW for Chicago-MDW (KMDW) and NYC (KNYC) only.
- Series slugs: ``weather-daily-high-{city}`` /
  ``weather-daily-low-{city}``; market slugs
  ``tc-temp-{code}{high|low}-{YYYY-MM-DD}-{bucket}`` with 6 buckets
  per city-date, 2F wide and inclusive at both ends:
  ``lt{N}f`` = (-inf, N-1], ``gte{A}lt{B}f`` = [A, B] (B = A+1),
  ``gte{N}f`` = [N, +inf). Temperatures are whole degrees F.
- The settlement pin is stored per market at discovery, verbatim:
  the full description text plus its sha256, the station parsed from
  it (which must match the city spec's station or the market is
  skipped), and the per-market ``feeCoefficient`` (measured 0.11 on
  daily weather at build time -- read per market, never hardcoded).
- Top of book via ``GET /v1/markets/{slug}/bbo``. Far-date buckets
  routinely have EMPTY books: null bid/ask is stored as NULL, never 0.

Collector pacing (fix 2026-12-02): this lane shipped without the
gateway pacing the Up/Down lane gained in its 429 fix. Measured in
the production container on 2026-12-02: sequential unpaced gateway
reads succeed ~45 times, then the gateway answers HTTP 429
(Retry-After: 10, Cloudflare access-denied body) -- so a ~350-read
weather cycle failed nearly every market after the first few dozen
(8,171 per-market failure rows from 01:00Z to 05:30Z, against ~337
snapshots landed). The capture cycle now paces gateway requests
(0.25 s, the Up/Down/catalog value), treats a 429 as cycle-level
information (back off honouring Retry-After up to a cap, keep the
rows already fetched, skip the rest of the cycle's gateway reads)
instead of per-market noise, and shares one throttle state across
both kinds in a cycle.

Underlying = the forecast itself: NWS gridpoint hourly forecasts
(``api.weather.gov``, free, no key) resolved per station from the
station's coordinates; each capture stores the forecast daily
high/low per local date with its source recorded per row. The
baseline (``pmus_weather_calls.py``) turns these into a distribution
plus a station bias measured from this lane's own graded outcomes.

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
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx

_LOG = logging.getLogger(__name__)

PMUS_BASE = "https://gateway.polymarket.us"
NWS_BASE = "https://api.weather.gov"
NWS_USER_AGENT = "RivaLWeatherLane/1.0 (operator research)"
SETTLEMENT_SOURCE = "nws_climatological_report_daily"

# ---------------------------------------------------------------------------
# City / station scope (verified live 2026-12-01 from market descriptions)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PmusWeatherCitySpec:
    code: str        # slug city code ("nyc")
    city: str        # stored city label ("NYC")
    station: str     # settlement station ICAO ("KNYC")
    tz_name: str     # the city's local timezone (market dates are local)
    lat: float
    lon: float
    kinds: tuple[str, ...]  # ("high",) or ("high", "low")


CITY_SPECS: tuple[PmusWeatherCitySpec, ...] = (
    PmusWeatherCitySpec("aus", "Austin", "KAUS", "America/Chicago",
                        30.18304, -97.67987, ("high",)),
    PmusWeatherCitySpec("lax", "Los Angeles", "KLAX", "America/Los_Angeles",
                        33.94250, -118.40806, ("high",)),
    PmusWeatherCitySpec("mdw", "Chicago", "KMDW", "America/Chicago",
                        41.78417, -87.75528, ("high", "low")),
    PmusWeatherCitySpec("mia", "Miami", "KMIA", "America/New_York",
                        25.79536, -80.29011, ("high",)),
    PmusWeatherCitySpec("nyc", "NYC", "KNYC", "America/New_York",
                        40.78333, -73.96667, ("high", "low")),
    PmusWeatherCitySpec("phl", "Philadelphia", "KPHL", "America/New_York",
                        39.87440, -75.24240, ("high",)),
    PmusWeatherCitySpec("sea", "Seattle", "KSEA", "America/Los_Angeles",
                        47.45025, -122.30882, ("high",)),
    PmusWeatherCitySpec("sfo", "San Francisco", "KSFO", "America/Los_Angeles",
                        37.61889, -122.37500, ("high",)),
)

CITY_BY_CODE: dict[str, PmusWeatherCitySpec] = {s.code: s for s in CITY_SPECS}

# Discovery queries for /v1/search (the series listing is not trusted,
# mirroring pmus_updown). Events are filtered by series slug.
SEARCH_QUERIES: tuple[tuple[str, str], ...] = (
    ("high", "daily high temperature"),
    ("low", "lowest temperature"),
)

# Collector pacing (see module docstring): gateway reads are spread
# 0.25 s apart, the value proven by the Up/Down and catalog lanes on
# this gateway, instead of firing back-to-back, which is what tripped
# the 429s.
WEATHER_REQUEST_DELAY_SECONDS = 0.25
# A 429's Retry-After is honoured up to this cap: the rest of the
# cycle is skipped anyway, and the bot loop's own collection interval
# supplies the remaining cooldown, so a long venue backoff must not
# stall the lane steps that share the loop iteration.
WEATHER_MAX_429_BACKOFF_SECONDS = 5.0
WEATHER_DEFAULT_429_BACKOFF_SECONDS = 1.0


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
    """Per-cycle gateway pacing/throttle state, shared across kinds."""

    throttled: bool = False
    gateway_requests: int = 0


_SLUG_RE = re.compile(
    r"^tc-temp-([a-z]+?)(high|low)-(\d{4}-\d{2}-\d{2})-"
    r"(?:lt(\d+)f|gte(\d+)(?:lt(\d+))?f)$")
_STATION_RE = re.compile(r"\(([A-Z]{4})\)")
_PIN_RE = re.compile(r"Climatological Report \(Daily\)")


def series_slug(spec: PmusWeatherCitySpec, kind: str) -> str:
    name = {"aus": "austin", "lax": "los-angeles", "mdw": "chicago",
            "mia": "miami", "nyc": "nyc", "phl": "philadelphia",
            "sea": "seattle", "sfo": "san-francisco"}[spec.code]
    return f"weather-daily-{kind}-{name}"


def parse_weather_slug(slug: str | None) -> dict | None:
    """{code, kind, local_date, bucket_low_f, bucket_high_f} or None.

    Bucket bounds are inclusive whole degrees F; None = open end.
    ``lt{N}f`` tops out at N-1 (its text reads "less than or equal to
    N-1F"); ``gte{A}lt{B}f`` spans A..B inclusive.
    """
    if not slug:
        return None
    match = _SLUG_RE.match(slug)
    if match is None:
        return None
    code, kind, local_date, lt, gte, gte_lt = match.groups()
    if code not in CITY_BY_CODE or kind not in CITY_BY_CODE[code].kinds:
        return None
    if lt is not None:
        low, high = None, int(lt) - 1
    elif gte_lt is not None:
        low, high = int(gte), int(gte_lt)
    else:
        low, high = int(gte), None
    return {"code": code, "kind": kind, "local_date": local_date,
            "bucket_low_f": low, "bucket_high_f": high}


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
        raise ValueError("pmus weather snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


def discover_markets(payload: dict, kind: str) -> list[dict]:
    """In-scope weather markets from one search payload, deduped by id.

    An event is in scope when its series slug is one of this lane's
    ``weather-daily-{kind}-*`` series; a market is in scope when its
    slug parses to a known city/kind/date/bucket. Search rows carry
    no trusted pins -- only identity fields are returned.
    """
    if not isinstance(payload, dict):
        return []
    found: dict[str, dict] = {}
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        series = _text(event.get("seriesSlug")) or ""
        if not series.startswith(f"weather-daily-{kind}-"):
            continue
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            parsed = parse_weather_slug(_text(market.get("slug")))
            market_id = market.get("id")
            if parsed is None or market_id is None:
                continue
            if series != series_slug(CITY_BY_CODE[parsed["code"]], kind):
                continue
            key = str(market_id)
            if key not in found:
                found[key] = {"market_id": key, "slug": market["slug"],
                              **parsed}
    return list(found.values())


def market_row(discovered: dict, detail: dict) -> dict | None:
    """One dimension row from a market DETAIL payload, or None.

    The pin comes from the detail's own description: it must name the
    NWS Climatological Report (Daily) and the city spec's station.
    A market whose text names a different station is not evidence
    for this lane and is skipped, never relabelled.
    """
    if not isinstance(detail, dict):
        return None
    market = detail.get("market") if isinstance(detail.get("market"), dict) else detail
    if not isinstance(market, dict):
        return None
    slug = _text(market.get("slug")) or discovered.get("slug")
    parsed = parse_weather_slug(slug)
    market_id = market.get("id")
    if parsed is None or market_id is None:
        return None
    spec = CITY_BY_CODE[parsed["code"]]
    description = _text(market.get("description"))
    if description is None or not _PIN_RE.search(description):
        return None
    station_match = _STATION_RE.search(description)
    if station_match is None or station_match.group(1) != spec.station:
        return None
    digest = hashlib.sha256(description.encode()).hexdigest()
    return {
        "slug": slug,
        "market_id": str(market_id),
        "city": spec.city,
        "kind": parsed["kind"],
        "local_date": parsed["local_date"],
        "bucket_low_f": parsed["bucket_low_f"],
        "bucket_high_f": parsed["bucket_high_f"],
        "station": spec.station,
        "settlement_source": SETTLEMENT_SOURCE,
        "fee_coefficient": _num(market.get("feeCoefficient")),
        "contract_terms_url": _text(market.get("contractTermsUrl")),
        "title": _text(market.get("title")) or _text(market.get("question")),
        "end_date": _text(market.get("endDate")),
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


def parse_nws_points(payload: dict) -> str | None:
    """The hourly-forecast URL from an api.weather.gov /points payload."""
    if not isinstance(payload, dict):
        return None
    props = payload.get("properties")
    if not isinstance(props, dict):
        return None
    return _text(props.get("forecastHourly"))


def parse_nws_hourly(payload: dict) -> list[tuple[datetime, float]]:
    """(start, temperature F) per period of an NWS hourly forecast."""
    if not isinstance(payload, dict):
        return []
    props = payload.get("properties")
    periods = props.get("periods") if isinstance(props, dict) else None
    out: list[tuple[datetime, float]] = []
    for period in periods or []:
        if not isinstance(period, dict):
            continue
        temp = _num(period.get("temperature"))
        unit = str(period.get("temperatureUnit") or "F").upper()
        start_raw = _text(period.get("startTime"))
        if temp is None or start_raw is None:
            continue
        try:
            start = datetime.fromisoformat(start_raw)
        except ValueError:
            continue
        if start.utcoffset() is None:
            continue
        if unit == "C":
            temp = temp * 9.0 / 5.0 + 32.0
        out.append((start, temp))
    return out


def daily_forecast_values(periods: list[tuple[datetime, float]],
                          tz_name: str) -> dict[str, dict]:
    """Forecast daily high/low per LOCAL date from hourly periods."""
    tz = ZoneInfo(tz_name)
    by_date: dict[str, list[float]] = {}
    for start, temp in periods:
        local = start.astimezone(tz)
        by_date.setdefault(local.date().isoformat(), []).append(temp)
    return {date: {"high_f": max(temps), "low_f": min(temps)}
            for date, temps in by_date.items() if temps}


# ---------------------------------------------------------------------------
# Storage + collectors
# ---------------------------------------------------------------------------

_MARKET_COLUMNS = (
    "slug", "market_id", "city", "kind", "local_date", "bucket_low_f",
    "bucket_high_f", "station", "settlement_source", "fee_coefficient",
    "contract_terms_url", "title", "end_date", "rules_sha256",
    "discovered_at",
)

_SNAPSHOT_COLUMNS = (
    "market_key", "snapshot_at", "best_bid", "best_ask", "last_price",
    "bid_shares", "ask_shares", "shares_traded", "open_interest", "state",
)

_FORECAST_COLUMNS = (
    "station", "snapshot_at", "target_date", "kind", "value_f", "source",
)


class PmusWeatherRecorder:
    """Idempotent storage + public-API capture for the weather lane.

    ``capture`` is the bot loop's entry point: every cycle
    re-discovers the rolling city-date events, snapshots BBO, and
    records the NWS forecast daily high/low per station. Each
    series/station inside a cycle is failure-isolated.
    """

    def __init__(self, store, *,
                 request_delay_seconds: float =
                 WEATHER_REQUEST_DELAY_SECONDS,
                 max_backoff_seconds: float =
                 WEATHER_MAX_429_BACKOFF_SECONDS,
                 sleep=None):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._request_delay_seconds = max(0.0, float(request_delay_seconds))
        self._max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._hourly_urls: dict[str, str] = {}

    # -- schema ------------------------------------------------------------

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return f"""
CREATE TABLE IF NOT EXISTS rival_pmus_weather_markets (
    market_key {auto_id},
    slug TEXT NOT NULL, market_id TEXT NOT NULL,
    city TEXT NOT NULL, kind TEXT NOT NULL, local_date TEXT NOT NULL,
    bucket_low_f INTEGER, bucket_high_f INTEGER,
    station TEXT NOT NULL, settlement_source TEXT NOT NULL,
    fee_coefficient DOUBLE PRECISION, contract_terms_url TEXT,
    title TEXT, end_date TEXT, rules_sha256 TEXT,
    discovered_at TEXT NOT NULL,
    UNIQUE (slug)
);
CREATE INDEX IF NOT EXISTS idx_pmus_weather_markets_date
    ON rival_pmus_weather_markets (local_date, city);
CREATE TABLE IF NOT EXISTS rival_pmus_weather_market_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    last_price DOUBLE PRECISION, bid_shares DOUBLE PRECISION,
    ask_shares DOUBLE PRECISION, shares_traded DOUBLE PRECISION,
    open_interest DOUBLE PRECISION, state TEXT,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_pmus_weather_snapshots_at
    ON rival_pmus_weather_market_snapshots (snapshot_at);
CREATE TABLE IF NOT EXISTS rival_pmus_weather_forecast_snapshots (
    station TEXT NOT NULL, snapshot_at TEXT NOT NULL,
    target_date TEXT NOT NULL, kind TEXT NOT NULL,
    value_f DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (station, snapshot_at, target_date, kind)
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
                "INSERT INTO rival_pmus_weather_markets ("
                + ", ".join(_MARKET_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _MARKET_COLUMNS)
                + ") ON CONFLICT (slug) DO NOTHING", values)
            found = conn.execute(
                "SELECT market_key FROM rival_pmus_weather_markets "
                "WHERE slug=?", (row["slug"],)).fetchone()
        return int(found["market_key"]) if found is not None else None

    def record_snapshot(self, market_key: int, bbo: dict, *,
                        snapshot_at: datetime) -> bool:
        self.initialize()
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_weather_market_snapshots ("
                + ", ".join(_SNAPSHOT_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _SNAPSHOT_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                (market_key, _iso(snapshot_at), bbo.get("best_bid"),
                 bbo.get("best_ask"), bbo.get("last_price"),
                 bbo.get("bid_shares"), bbo.get("ask_shares"),
                 bbo.get("shares_traded"), bbo.get("open_interest"),
                 bbo.get("state"))).fetchall()
        return bool(landed)

    def record_forecasts(self, rows: list[dict], *,
                         snapshot_at: datetime) -> int:
        """Append forecast rows; returns rows written."""
        self.initialize()
        stamp = _iso(snapshot_at)
        written = 0
        with self._lock, self.store.connect() as conn:
            for item in rows:
                landed = conn.execute(
                    "INSERT INTO rival_pmus_weather_forecast_snapshots ("
                    + ", ".join(_FORECAST_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _FORECAST_COLUMNS)
                    + ") ON CONFLICT DO NOTHING RETURNING station",
                    (item["station"], stamp, item["target_date"],
                     item["kind"], item["value_f"],
                     item.get("source") or "nws_gridpoint")).fetchall()
                written += len(landed)
        return written

    # -- reads (tests / later slices) -----------------------------------------

    def markets(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_weather_markets "
                "ORDER BY market_key")]

    def snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_weather_market_snapshots "
                "ORDER BY snapshot_at, market_key")]

    def forecast_snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_weather_forecast_snapshots "
                "ORDER BY snapshot_at, station, target_date, kind")]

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
            backoff = WEATHER_DEFAULT_429_BACKOFF_SECONDS
        backoff = min(backoff, self._max_backoff_seconds)
        _LOG.warning("pmus weather gateway 429: backing off %.2fs, "
                     "skipping the rest of this cycle's gateway fetches",
                     backoff)
        if backoff > 0:
            await self._sleep(backoff)

    async def _search(self, client: httpx.AsyncClient,
                      kind: str, query: str, *,
                      state: _CycleState | None = None) -> list[dict]:
        if state is not None:
            await self._pace(state)
        response = await client.get(
            PMUS_BASE + "/v1/search", params={"query": query, "limit": 50})
        response.raise_for_status()
        payload = response.json()
        return discover_markets(payload, kind)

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

    async def capture_kind(self, client: httpx.AsyncClient, kind: str,
                           query: str, *, now: datetime,
                           _state: _CycleState | None = None) -> dict:
        state = _state if _state is not None else _CycleState()
        receipt: dict = {"discovered": 0, "rows": 0, "skipped": 0}
        if state.throttled:
            receipt["throttled"] = True
            return receipt
        try:
            discovered = await self._search(client, kind, query,
                                            state=state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_rate_limited(exc):
                await self._note_rate_limited(state, exc)
                receipt["throttled"] = True
                return receipt
            raise
        receipt["discovered"] = len(discovered)
        for index, item in enumerate(discovered):
            if state.throttled:
                receipt["skipped"] += len(discovered) - index
                break
            try:
                detail = await self._detail(client, item["slug"],
                                            state=state)
                row = market_row(item, detail) if detail else None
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
                    receipt["skipped"] += len(discovered) - index - 1
                    break
                _LOG.warning("pmus weather capture failed slug=%s error=%s",
                             item["slug"], type(exc).__name__)
                receipt["skipped"] += 1
        if state.throttled:
            receipt["throttled"] = True
        return receipt

    # -- NWS forecasts -----------------------------------------------------------

    async def _hourly_url(self, client: httpx.AsyncClient,
                          spec: PmusWeatherCitySpec) -> str | None:
        if spec.station in self._hourly_urls:
            return self._hourly_urls[spec.station]
        response = await client.get(
            f"{NWS_BASE}/points/{spec.lat:.4f},{spec.lon:.4f}",
            headers={"User-Agent": NWS_USER_AGENT})
        response.raise_for_status()
        url = parse_nws_points(response.json())
        if url is not None:
            self._hourly_urls[spec.station] = url
        return url

    async def capture_forecasts(self, client: httpx.AsyncClient, *,
                                now: datetime) -> dict:
        """One NWS forecast capture per station (both kinds per date)."""
        receipt: dict = {"stations": 0, "rows": 0}
        for spec in CITY_SPECS:
            try:
                url = await self._hourly_url(client, spec)
                if url is None:
                    continue
                response = await client.get(
                    url, headers={"User-Agent": NWS_USER_AGENT})
                response.raise_for_status()
                daily = daily_forecast_values(
                    parse_nws_hourly(response.json()), spec.tz_name)
                rows = []
                for target_date, values in sorted(daily.items()):
                    rows.append({"station": spec.station,
                                 "target_date": target_date, "kind": "high",
                                 "value_f": values["high_f"],
                                 "source": "nws_gridpoint"})
                    if "low" in spec.kinds:
                        rows.append({"station": spec.station,
                                     "target_date": target_date,
                                     "kind": "low",
                                     "value_f": values["low_f"],
                                     "source": "nws_gridpoint"})
                receipt["rows"] += await asyncio.to_thread(
                    self.record_forecasts, rows, snapshot_at=now)
                receipt["stations"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one station stays local
                _LOG.warning("pmus weather forecast failed station=%s "
                             "error=%s", spec.station, type(exc).__name__)
        return receipt

    # -- the cycle -----------------------------------------------------------------

    async def capture(self, client: httpx.AsyncClient, *,
                      now: datetime) -> dict:
        """One snapshot cycle: re-discover both kinds, then forecasts."""
        receipt: dict = {}
        state = _CycleState()
        for kind, query in SEARCH_QUERIES:
            try:
                receipt[kind] = await self.capture_kind(
                    client, kind, query, now=now, _state=state)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one kind stays local
                receipt[kind] = {"error": "capture_failed"}
        try:
            receipt["forecasts"] = await self.capture_forecasts(
                client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            receipt["forecasts"] = {"error": "capture_failed"}
        return receipt


__all__ = [
    "CITY_BY_CODE",
    "CITY_SPECS",
    "NWS_BASE",
    "PMUS_BASE",
    "SEARCH_QUERIES",
    "SETTLEMENT_SOURCE",
    "WEATHER_DEFAULT_429_BACKOFF_SECONDS",
    "WEATHER_MAX_429_BACKOFF_SECONDS",
    "WEATHER_REQUEST_DELAY_SECONDS",
    "PmusWeatherCitySpec",
    "PmusWeatherRecorder",
    "daily_forecast_values",
    "discover_markets",
    "market_row",
    "parse_bbo",
    "parse_nws_hourly",
    "parse_nws_points",
    "parse_weather_slug",
    "series_slug",
]
