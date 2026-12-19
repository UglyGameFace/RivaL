"""Stock prediction-markets baseline issuance (stock lane, Slice 2).

Baseline/control issuance for the daily Up/Down (DUD) family only,
mirroring ``KalshiUpDown.issue`` structurally and the Dec-1 baseline
rework discipline: the market's own price at issuance is frozen on the
call row (``market_yes_at_issue``) and the feature vector that produced
the fair value is frozen with it (``features_json``), so grading never
needs the raw snapshots back and nothing is ever backfilled.

The baseline model ``stock-baseline-v1`` is a deterministic
digital-option fair value, no LLM anywhere:

    P(yes) = N(d),  d = (ln(S / K) - 0.5 * sigma_t^2) / sigma_t
    sigma_t = sigma_daily * sqrt(hours_to_close / 6.5)

with zero drift, ``sigma_daily`` the realized volatility of daily log
returns from Yahoo daily closes, ``S`` the latest stored underlying
level at/before issuance, and ``K`` the strike:

- Kalshi DUD: ``K`` is the market's stored ``strike_low`` (the venue's
  own strike -- the prior close, taken from the payload, never
  computed locally).
- Polymarket DUD: no strike is stored. ``K`` is the session reference:
  the underlying level at the FIRST stored snapshot stamp of the
  issuance day. That is the level the day's Up/Down question is
  anchored to as far as stored data can know it; it is recorded on the
  row (``strike_used`` / ``features_json.reference_kind``) so the
  approximation is explicit, never hidden. If no first-stamp level
  exists, the market is skipped -- never fabricated.

Like the v3 baseline comparator, the baseline issues on EVERY DUD
market at each window (10:00 and 13:00 ET, trading days only): the
direction is yes when fair value >= 0.5, and the edge against the
market is computed at grading time, not used as an issuance filter.

Earnings blackout: no single-name issuance on that name's earnings
date (Nasdaq public earnings calendar). The calendar is a persisted
input, not a live dice roll: every successful fetch is written to
``rival_stock_earnings_calendar`` (day -> symbol set, fetched_at,
source), the day-roll step prefetches today and the next trading
day, and issuance reads the persisted copy whenever the live fetch
fails -- a day-long Nasdaq outage or a container restart can no
longer burn a trading day (2026-12-17/18: the endpoint tarpitted
the lane's bare header shape, the in-memory-only cache never
populated, and 21 single-name calls were lost across the two days).
The fetch sends a full browser header set and parses ``data.rows``:
Nasdaq's bot filter hangs on non-browser headers, and the payload
carries no ``earningsCalendar`` key (both measured 2026-12-18; the
old parser read the missing key, so every successful fetch since
day one parsed as an empty calendar). Fail closed for single names
only when no persisted calendar exists for the date at all; indices
always issue.

Issuance guard (2026-12-19): issuance refuses any market at or
after its close, any market whose venue result is already recorded,
and any market priced at the extremes (<=0.001 / >=0.999). The lane
loop's per-window bookkeeping is in-memory, so a restart replays
every window whose time has passed; the 2026-12-18 earnings-fix
deploy restarted the bot at 23:37Z, 2h37m after the close, and the
replay issued 14 single-name calls on closed, settled markets
(probability 1.0, frozen prices 0.001/0.999, all graded as wins).
The guard lives in ``issue()`` itself -- the one funnel every entry
point (normal window, catch-up, restart resume) passes through --
so a replay can never issue for a window whose market has closed.
The learner's shadow issuance carries the same close refusal.

Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import math
import threading
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import quote

import httpx

from parlay_bot.perpetuals.stock_thresholds import (
    ET,
    NASDAQ_BASE,
    NASDAQ_BROWSER_HEADERS,
    YAHOO_BASE,
    YAHOO_FALLBACK_BASE,
    is_trading_day,
    parse_earnings_calendar,
)

_LOG = logging.getLogger(__name__)

MODEL = "stock-baseline-v1"
ISSUE_WINDOWS: tuple[time, ...] = (time(10, 0), time(13, 0))
# Issuance guard (2026-12-19): a snapshot price at either extreme is
# a settled market's price, not a live market's -- the post-close
# batch of 2026-12-18 carried market prices of exactly 0.001/0.999.
EXTREME_PRICE_LOW = 0.001
EXTREME_PRICE_HIGH = 0.999
SINGLE_NAMES: frozenset[str] = frozenset(
    {"NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN", "META"})
# Market underlying -> Yahoo symbol for levels / daily closes. The
# stored underlying-snapshot labels already use the Yahoo symbols for
# the indices, so the same map serves both reads.
YAHOO_SYMBOL: dict[str, str] = {"SPX": "^GSPC", "NDX": "^NDX"}
SESSION_HOURS = 6.5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_stock_calls (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    model TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    issued_window TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_yes DOUBLE PRECISION NOT NULL,
    probability DOUBLE PRECISION NOT NULL,
    market_yes_at_issue DOUBLE PRECISION NOT NULL,
    price_kind TEXT NOT NULL,
    strike_used DOUBLE PRECISION,
    underlying_level DOUBLE PRECISION,
    features_json TEXT,
    features_sha256 TEXT,
    UNIQUE (market_key, model, issued_window)
);
CREATE INDEX IF NOT EXISTS idx_stock_calls_market
    ON rival_stock_calls (market_key);
CREATE TABLE IF NOT EXISTS rival_stock_earnings_calendar (
    day TEXT PRIMARY KEY,
    symbols TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    source TEXT NOT NULL
);
"""

# Provenance label written on persisted earnings-calendar rows.
EARNINGS_SOURCE = "nasdaq"

_CALL_COLUMNS = (
    "market_key", "model", "issued_at", "issued_window", "direction",
    "probability_yes", "probability", "market_yes_at_issue", "price_kind",
    "strike_used", "underlying_level", "features_json", "features_sha256",
)


# ---------------------------------------------------------------------------
# Fair value (pure)
# ---------------------------------------------------------------------------


def normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def digital_fair_value(*, level: float, strike: float, sigma_daily: float,
                       hours_to_close: float) -> float:
    """P(close above strike) for a zero-drift lognormal underlying."""
    if level <= 0 or strike <= 0:
        raise ValueError("level and strike must be positive")
    sigma_t = sigma_daily * math.sqrt(max(hours_to_close, 0.0) / SESSION_HOURS)
    if sigma_t <= 0:
        return 1.0 if level > strike else 0.0 if level < strike else 0.5
    d = (math.log(level / strike) - 0.5 * sigma_t * sigma_t) / sigma_t
    return min(1.0, max(0.0, normal_cdf(d)))


def realized_vol_from_closes(closes: list[float]) -> float | None:
    """Sample stdev of daily log returns; None with <3 usable closes."""
    usable = [c for c in closes if isinstance(c, (int, float)) and c > 0]
    if len(usable) < 3:
        return None
    returns = [math.log(b / a) for a, b in itertools.pairwise(usable)]
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance)


def prior_close_from_bars(bars: list[tuple[date, float]],
                          day: date) -> float | None:
    """The close of the last bar dated strictly before ``day``."""
    prior: float | None = None
    for bar_day, close in bars:
        if bar_day < day and close > 0:
            prior = close
    return prior


def yahoo_symbol(underlying: str) -> str:
    return YAHOO_SYMBOL.get(underlying, underlying)


def window_label(day: date, window: time) -> str:
    """The idempotence key for one issuance window on one day."""
    return f"{day.isoformat()}T{window.strftime('%H:%M')}"


def current_window(moment: datetime) -> time | None:
    """The latest issuance window at or before ``moment`` (ET), if any."""
    local = moment.astimezone(ET)
    passed = [w for w in ISSUE_WINDOWS if local.time() >= w]
    return passed[-1] if passed else None


def _parse_time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return at.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


class StockCalls:
    """Baseline DUD issuance into ``rival_stock_calls``."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._vol_cache: dict[tuple[str, date], float] = {}
        self._prior_cache: dict[tuple[str, date], float] = {}
        self._earnings_cache: dict[date, set[str]] = {}

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(self._schema())
            self._ready = True

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return _SCHEMA.replace(
            "call_id INTEGER PRIMARY KEY", f"call_id {auto_id}")

    # -- stored-data reads ---------------------------------------------------

    def _dud_markets_closing(self, day: date) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_markets WHERE family='dud' "
                "ORDER BY market_key")]
        return [r for r in rows
                if (close := _parse_time(r["close_at"])) is not None
                and close.astimezone(ET).date() == day]

    def _market_settled(self, market_key: int) -> bool:
        """True when a venue result is already recorded for the market.

        Grades exist only after the venue publishes a result, so any
        grade row for the market means it has settled -- a settled
        market is never issuable, whatever the clock says. The grades
        table belongs to the outcomes step; when it does not exist
        yet the market simply has no recorded result.
        """
        try:
            with self.store.connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM rival_stock_grades WHERE market_key=? "
                    "LIMIT 1", (market_key,)).fetchone()
        except Exception:  # noqa: BLE001 - no grades table, no result
            return False
        return row is not None

    def _market_price_at(self, market_key: int, moment: datetime):
        """(price, kind) from the latest snapshot at/before ``moment``.

        Mid when both sides of the book are present, else the last
        traded price; (None, None) when neither exists -- the market
        is then skipped, never priced by invention.
        """
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT yes_bid, yes_ask, last_price FROM "
                "rival_stock_market_snapshots WHERE market_key=? AND "
                "snapshot_at<=? ORDER BY snapshot_at DESC LIMIT 1",
                (market_key, _iso(moment))).fetchone()
        if row is None:
            return None, None
        item = dict(row)
        if item["yes_bid"] is not None and item["yes_ask"] is not None:
            return (float(item["yes_bid"]) + float(item["yes_ask"])) / 2.0, "mid"
        if item["last_price"] is not None:
            return float(item["last_price"]), "last"
        return None, None

    def _underlying_level_at(self, symbol: str, moment: datetime,
                             *, first_of_day: date | None = None):
        """Latest stored level at/before ``moment`` (or the day's first)."""
        with self.store.connect() as conn:
            if first_of_day is not None:
                rows = conn.execute(
                    "SELECT level, snapshot_at FROM "
                    "rival_stock_underlying_snapshots WHERE underlying=? "
                    "ORDER BY snapshot_at ASC", (symbol,)).fetchall()
                for raw in rows:
                    item = dict(raw)
                    stamp = _parse_time(item["snapshot_at"])
                    if stamp is not None \
                            and stamp.astimezone(ET).date() == first_of_day:
                        return float(item["level"])
                return None
            row = conn.execute(
                "SELECT level FROM rival_stock_underlying_snapshots WHERE "
                "underlying=? AND snapshot_at<=? ORDER BY snapshot_at DESC "
                "LIMIT 1", (symbol, _iso(moment))).fetchone()
        return float(dict(row)["level"]) if row is not None else None

    # -- external reads --------------------------------------------------------

    async def fetch_prior_close(self, client: httpx.AsyncClient,
                                symbol: str, *, day: date) -> float | None:
        """The last daily close strictly before ``day`` (Yahoo 1d bars).

        A Daily Up/Down contract asks whether today's close beats the
        PRIOR session's close -- that prior close, not today's open, is
        the strike the market prices against. Cached per symbol+day.
        """
        key = (symbol, day)
        if key in self._prior_cache:
            return self._prior_cache[key]
        bars: list[tuple[date, float]] = []
        for base in (YAHOO_BASE, YAHOO_FALLBACK_BASE):
            try:
                response = await client.get(
                    f"{base}/{quote(symbol, safe='')}",
                    params={"interval": "1d", "range": "1mo"},
                    headers={"User-Agent": "Mozilla/5.0"})
            except Exception as exc:  # noqa: BLE001 - try the mirror host
                _LOG.warning("stock prior-close fetch failed symbol=%s "
                             "error=%s", symbol, type(exc).__name__)
                continue
            if response.status_code != 200:
                continue
            payload = response.json()
            chart = payload.get("chart") if isinstance(payload, dict) else None
            results = chart.get("result") if isinstance(chart, dict) else None
            if isinstance(results, list) and results:
                indicators = results[0].get("indicators") or {}
                quotes = indicators.get("quote") or [{}]
                raw = quotes[0].get("close") if quotes else None
                stamps = results[0].get("timestamp") or []
                for stamp, close in zip(stamps, raw or [], strict=False):
                    if isinstance(close, (int, float)) \
                            and isinstance(stamp, (int, float)):
                        bar_day = datetime.fromtimestamp(
                            float(stamp), UTC).astimezone(ET).date()
                        bars.append((bar_day, float(close)))
            if bars:
                break
        prior = prior_close_from_bars(bars, day)
        if prior is not None:
            self._prior_cache[key] = prior
        return prior

    async def fetch_realized_vol(self, client: httpx.AsyncClient,
                                 symbol: str, *, day: date) -> float | None:
        """Realized daily vol from Yahoo 1mo daily closes (cached per day)."""
        key = (symbol, day)
        if key in self._vol_cache:
            return self._vol_cache[key]
        closes: list[float] = []
        for base in (YAHOO_BASE, YAHOO_FALLBACK_BASE):
            try:
                response = await client.get(
                    f"{base}/{quote(symbol, safe='')}",
                    params={"interval": "1d", "range": "1mo"},
                    headers={"User-Agent": "Mozilla/5.0"})
            except Exception as exc:  # noqa: BLE001 - try the mirror host
                _LOG.warning("stock daily-close fetch failed symbol=%s "
                             "error=%s", symbol, type(exc).__name__)
                continue
            if response.status_code != 200:
                continue
            payload = response.json()
            chart = payload.get("chart") if isinstance(payload, dict) else None
            results = chart.get("result") if isinstance(chart, dict) else None
            if isinstance(results, list) and results:
                indicators = results[0].get("indicators") or {}
                quotes = indicators.get("quote") or [{}]
                raw = quotes[0].get("close") if quotes else None
                closes = [float(c) for c in raw or []
                          if isinstance(c, (int, float))]
            if closes:
                break
        vol = realized_vol_from_closes(closes)
        if vol is not None:
            self._vol_cache[key] = vol
        return vol

    # -- earnings calendar: live fetch + persisted copy --------------------
    #
    # The calendar is read three ways, in order: the in-memory day
    # cache, a live fetch (whose success is persisted to
    # rival_stock_earnings_calendar), and the persisted copy. The
    # persisted copy is what makes the input durable: it survives
    # container restarts and day-long endpoint outages, and it is
    # only ever written by a successful fetch, so a failure can
    # never overwrite good data with nothing. Fail closed (None)
    # only when no copy exists for the date at all.

    async def _fetch_earnings_live(self, client: httpx.AsyncClient,
                                   day: date) -> set[str] | None:
        """One day's calendar straight from Nasdaq; None on failure.

        Sends the full browser header set (Nasdaq's bot filter
        tarpits anything less -- measured 2026-12-18) and parses
        ``data.rows`` via the shared parser; a payload with no
        recognizable calendar counts as a failure, never as an
        empty calendar. Retried with backoff; failures are never
        cached or persisted.
        """
        for attempt, backoff in enumerate((0.0, 2.0, 5.0)):
            if backoff:
                await asyncio.sleep(backoff)
            try:
                response = await client.get(
                    NASDAQ_BASE + "/calendar/earnings",
                    params={"date": day.isoformat()},
                    headers=dict(NASDAQ_BROWSER_HEADERS),
                    timeout=20.0)
                response.raise_for_status()
                symbols = parse_earnings_calendar(response.json())
            except Exception as exc:  # noqa: BLE001 - caller decides
                _LOG.warning(
                    "stock earnings calendar fetch failed day=%s "
                    "attempt=%s error=%s", day, attempt + 1,
                    type(exc).__name__)
                continue
            if symbols is None:
                _LOG.warning(
                    "stock earnings calendar payload unreadable "
                    "day=%s attempt=%s", day, attempt + 1)
                continue
            return symbols
        return None

    def _persist_earnings_calendar(self, day: date, symbols: set[str],
                                   source: str) -> None:
        """Store a successfully fetched calendar (worker thread)."""
        self.initialize()
        with self._lock, self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_stock_earnings_calendar "
                "(day, symbols, fetched_at, source) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET symbols=excluded.symbols, "
                "fetched_at=excluded.fetched_at, source=excluded.source",
                (day.isoformat(), json.dumps(sorted(symbols)),
                 _iso(datetime.now(UTC)), source))

    def _read_persisted_earnings_calendar(
            self, day: date) -> tuple[set[str], str, str] | None:
        """(symbols, fetched_at, source) persisted for ``day``.

        Runs on a worker thread. None when no copy exists (or the
        stored row is unreadable -- a corrupt copy is no copy).
        """
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT symbols, fetched_at, source FROM "
                "rival_stock_earnings_calendar WHERE day=?",
                (day.isoformat(),)).fetchone()
        if row is None:
            return None
        item = dict(row)
        try:
            symbols = {str(s).upper()
                       for s in json.loads(item["symbols"])}
        except (TypeError, ValueError):
            return None
        return symbols, str(item["fetched_at"]), str(item["source"])

    async def fetch_earnings_symbols(self, client: httpx.AsyncClient,
                                     day: date) -> set[str] | None:
        """Tickers reporting earnings on ``day``; None when unknown.

        Order: in-memory day cache, live fetch (persisted on
        success), persisted copy. The 13:00 window must never
        re-roll dice the 10:00 window already won, and a restart
        or a day-long outage must never re-roll them either
        (2026-12-17/18). None -- the fail-closed signal -- means
        no calendar for the date exists anywhere.
        """
        cached = self._earnings_cache.get(day)
        if cached is not None:
            return set(cached)
        symbols = await self._fetch_earnings_live(client, day)
        if symbols is not None:
            self._earnings_cache[day] = set(symbols)
            await asyncio.to_thread(
                self._persist_earnings_calendar, day, symbols,
                EARNINGS_SOURCE)
            return symbols
        persisted = await asyncio.to_thread(
            self._read_persisted_earnings_calendar, day)
        if persisted is not None:
            symbols, fetched_at, source = persisted
            self._earnings_cache[day] = set(symbols)
            _LOG.info(
                "stock earnings calendar: live fetch failed day=%s, "
                "using persisted copy fetched_at=%s source=%s",
                day, fetched_at, source)
            return set(symbols)
        return None

    async def prefetch_earnings(self, client: httpx.AsyncClient,
                                *, day: date) -> dict:
        """Persist the calendars for ``day`` and the next trading day.

        Called once per ET day roll from the lane loop, hours
        before the first issuance window, so the day's calendar is
        already in the database before any window needs it -- and
        tomorrow's is fetched while today is healthy (on Friday
        this persists Monday's). Best effort throughout: a target
        already cached or persisted is left untouched, a failed
        fetch is reported in the receipt, never raised.
        """
        receipt: dict[str, str] = {}
        targets = [day]
        nxt = day + timedelta(days=1)
        while not is_trading_day(nxt):
            nxt += timedelta(days=1)
        if nxt != day:
            targets.append(nxt)
        for target in targets:
            label = target.isoformat()
            if target in self._earnings_cache:
                receipt[label] = "cached"
                continue
            persisted = await asyncio.to_thread(
                self._read_persisted_earnings_calendar, target)
            if persisted is not None:
                receipt[label] = "persisted"
                continue
            symbols = await self._fetch_earnings_live(client, target)
            if symbols is None:
                receipt[label] = "failed"
                continue
            self._earnings_cache[target] = set(symbols)
            await asyncio.to_thread(
                self._persist_earnings_calendar, target, symbols,
                EARNINGS_SOURCE)
            receipt[label] = "fetched"
        return receipt

    # -- issuance --------------------------------------------------------------

    def _record(self, values: tuple) -> bool:
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_stock_calls ("
                + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _CALL_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                values).fetchall()
        return bool(landed)

    async def issue(self, client: httpx.AsyncClient | None = None, *,
                    now: datetime, window: time | None = None,
                    earnings: set[str] | None = None,
                    vols: dict[str, float] | None = None) -> dict:
        """Issue baseline calls for every DUD market closing today (ET).

        ``earnings``/``vols`` may be injected (tests, alternate
        sources); when omitted they are fetched through ``client``.
        """
        self.initialize()
        local = now.astimezone(ET)
        day = local.date()
        receipt: dict = {"issued": 0, "skipped": {}}
        if not is_trading_day(day):
            receipt["trading_day"] = False
            return receipt
        receipt["trading_day"] = True
        window = window or current_window(now)
        if window is None:
            receipt["window"] = None
            return receipt
        label = window_label(day, window)
        receipt["window"] = label

        if earnings is None and client is not None:
            earnings = await self.fetch_earnings_symbols(client, day)
        markets = await asyncio.to_thread(self._dud_markets_closing, day)
        for market in markets:
            underlying = market["underlying"]
            venue = market["venue"]

            def skip(reason: str, _mid=market["market_id"]) -> None:
                receipt["skipped"][_mid] = reason

            # Issuance guard (2026-12-19): a market at or after its
            # close is never issuable, and neither is a market whose
            # venue result is already recorded. The lane loop's
            # window bookkeeping is in-memory, so a restart replays
            # every window whose time has passed; on 2026-12-18 the
            # earnings-fix deploy restarted the bot at 23:37Z and the
            # replay issued 14 calls on markets that had closed at
            # 21:00Z and already settled (frozen prices 0.001/0.999,
            # fair value degenerated to 1.0 at zero hours-to-close).
            # This guard sits in issue() itself so EVERY entry point
            # -- normal window, catch-up, restart resume -- passes
            # through it; there is no path around it.
            close_at = _parse_time(market["close_at"])
            if close_at is None:
                _LOG.error(
                    "stock issuance refused: market close unreadable "
                    "market=%s venue=%s", market["market_id"], venue)
                skip("market_close_unknown")
                continue
            if now >= close_at:
                _LOG.error(
                    "stock issuance refused: market already closed "
                    "market=%s venue=%s close_at=%s now=%s window=%s",
                    market["market_id"], venue, market["close_at"],
                    _iso(now), label)
                skip("market_closed")
                continue
            if await asyncio.to_thread(
                    self._market_settled, market["market_key"]):
                _LOG.error(
                    "stock issuance refused: market already settled "
                    "market=%s venue=%s close_at=%s now=%s window=%s",
                    market["market_id"], venue, market["close_at"],
                    _iso(now), label)
                skip("market_settled")
                continue
            if underlying in SINGLE_NAMES:
                if earnings is None:
                    skip("earnings_calendar_unavailable_fail_closed")
                    continue
                if underlying in earnings:
                    skip("earnings_blackout")
                    continue
            price, kind = await asyncio.to_thread(
                self._market_price_at, market["market_key"], now)
            if price is None:
                skip("no_market_price")
                continue
            if price <= EXTREME_PRICE_LOW or price >= EXTREME_PRICE_HIGH:
                # A live market never sits at the extremes; a settled
                # one always does. Refuse the degenerate signature
                # even if a close-time check was somehow bypassed.
                _LOG.error(
                    "stock issuance refused: extreme market price "
                    "market=%s venue=%s price=%s now=%s window=%s",
                    market["market_id"], venue, price, _iso(now), label)
                skip("market_price_extreme")
                continue
            symbol = yahoo_symbol(underlying)
            level = await asyncio.to_thread(
                self._underlying_level_at, symbol, now)
            if level is None:
                skip("no_underlying_level")
                continue
            if venue == "kalshi":
                strike = market["strike_low"]
                reference_kind = "venue_strike"
            else:
                # A Daily Up/Down contract settles against the PRIOR
                # session's close; use it whenever the daily bars are
                # reachable. The session's first snapshot stamp is the
                # documented fallback, never the preference.
                strike = None
                if client is not None:
                    strike = await self.fetch_prior_close(
                        client, symbol, day=day)
                if strike is not None:
                    reference_kind = "yahoo_prior_close"
                else:
                    strike = await asyncio.to_thread(
                        self._underlying_level_at, symbol, now,
                        first_of_day=day)
                    reference_kind = "session_first_stamp"
            if strike is None:
                skip("no_strike_or_reference")
                continue
            sigma = (vols or {}).get(underlying)
            if sigma is None and client is not None:
                sigma = await self.fetch_realized_vol(client, symbol, day=day)
            if sigma is None:
                skip("no_realized_vol")
                continue
            hours = max(0.0, (close_at - now).total_seconds() / 3600.0)
            prob_yes = digital_fair_value(
                level=level, strike=float(strike), sigma_daily=float(sigma),
                hours_to_close=hours)
            features = {
                "underlying": underlying, "yahoo_symbol": symbol,
                "level": level, "strike_used": float(strike),
                "reference_kind": reference_kind,
                "sigma_daily": float(sigma), "hours_to_close": hours,
                "market_price_kind": kind, "window": label,
            }
            features_json = json.dumps(features, sort_keys=True)
            landed = await asyncio.to_thread(self._record, (
                market["market_key"], MODEL, _iso(now), label,
                "yes" if prob_yes >= 0.5 else "no", prob_yes,
                prob_yes if prob_yes >= 0.5 else 1.0 - prob_yes,
                price, kind, float(strike), level, features_json,
                hashlib.sha256(features_json.encode()).hexdigest()))
            if landed:
                receipt["issued"] += 1
            else:
                skip("already_issued")
        return receipt

    # -- reads -------------------------------------------------------------------

    def calls(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_calls ORDER BY call_id")]


__all__ = [
    "ISSUE_WINDOWS",
    "MODEL",
    "SINGLE_NAMES",
    "StockCalls",
    "current_window",
    "digital_fair_value",
    "normal_cdf",
    "prior_close_from_bars",
    "realized_vol_from_closes",
    "window_label",
    "yahoo_symbol",
]
