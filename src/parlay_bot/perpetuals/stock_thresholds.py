"""Stock prediction-market snapshots: the stock lane's shadow collection.

Slice 1 of the stock prediction-markets lane (FINAL-DESIGN 2026-12-01):
collectors + storage + retention only. No issuance, no grading, no gate,
no Discord output -- the lane accrues silently, exactly like the N1
recorders it mirrors (``kalshi_thresholds.py`` / ``threshold_markets.py``).

Venues, all public unauthenticated reads (proven from this VM and from
inside the production container, 2026-12-01):

- Kalshi (``api.elections.kalshi.com``): the daily Up/Down pair
  (KXINXDUD / KXNASDAQDUD) and the full daily range ladders (KXINX /
  KXNASDAQ100) are snapshotted; the hourly above/below pair (KXINXU /
  KXNASDAQ100U) is catalog-only in this phase -- enumerated with cursor
  pagination and counted, never snapshotted (200+ open markets per
  series would more than triple the snapshot universe for strikes that
  mostly duplicate the daily close).
- Polymarket (Gamma): the nine Daily Up/Down series (SPX, SPY and the
  seven single names) plus the Closes Above strike ladders, each
  discovered by THREE independent paths -- the date-name slug builder,
  the venue's own series listing (by series id, matched on the event's
  endDate), and a scan of the venue-wide daily-close listing matched
  by underlying identity + settlement-source text -- reconciled every
  cycle. Multi-path discovery exists because of 2026-12-11: Polymarket
  never published the SPX/SPY daily events that day (or for
  2026-12-14), and the old slug-only discovery recorded the absence as
  a normal zero, silently. The third path exists because of
  2026-12-15: the venue moved the SPY closes-above ladder to a new
  series/slug ("USA500 ETF", series 13301) with the same Pyth
  Equity.US.SPY settlement -- identity matching finds a relocated
  market with no code change. A market found by any path is collected;
  the paths disagreeing, or a series that published inside the
  lookback window having no event today, is an ALERT log line, never
  a quiet receipt.
- Yahoo Finance chart API: underlying levels for SPY, QQQ, ^GSPC, ^NDX,
  ^VIX, ES=F, NQ=F and the seven single names. Yahoo is an unofficial
  endpoint: it sits behind a replaceable-source wrapper and a non-200
  is logged as an alert, never silently swallowed.

Storage corrects the recorder-table wound directly: terms, rules,
settlement pin, tie rule and fee schedule persist ONCE per market in
``rival_stock_markets`` (surrogate integer ``market_key``); snapshots
carry only the key and top-of-book numbers. Both snapshot tables are in
``retention.AGED_TABLES`` at 35 days from this first change.

Depth slice (2026-12-09): the 11 Daily Up/Down markets additionally
write one fixed-shape book-depth + volume row per stamp to
``rival_stock_book_snapshots`` (same 35-day retention, registered in
the same change). The PR #897 data audit measured depth/volume as the
lane's one missing input family; this slice only makes the data exist
-- no learner feature reads it yet. Depth is a compact summary (level
counts and resting size within 2c / 5c of the touch, plus totals),
never a raw book dump. Availability is explicit per row: a book that
could not be fetched stores depth_available=0 with NULL bands, while a
fetched-but-empty side stores real zeros; the same split applies to
volume (a venue-reported 0.0 is data, a missing field is not).

Settlement pins are stored per market at discovery, never recomputed:
Kalshi grades (in a later slice) only on Kalshi's published result;
Polymarket SPX Up/Down pins to the WSJ close, SPY and every single name
to the Pyth Equity.US close; Up/Down ties are 50-50, Closes Above ties
resolve No. Calls-only: no order is ever placed from this module.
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
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

_LOG = logging.getLogger(__name__)

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
YAHOO_FALLBACK_BASE = "https://query2.finance.yahoo.com/v8/finance/chart"
NASDAQ_BASE = "https://api.nasdaq.com/api"
ET = ZoneInfo("America/New_York")

# Nasdaq's API sits behind a bot filter that tarpits requests whose
# headers do not look like a real browser: the connection is accepted
# and never answered (measured 2026-12-18 from inside the production
# container: the bare shape -- User-Agent "Mozilla/5.0", Accept
# application/json -- timed out on every attempt, while this full
# browser set returned 200 in ~0.1s on every attempt; the load-bearing
# pair is the full Chrome UA string plus the Sec-Fetch-* trio). Every
# Nasdaq request the lane makes sends this set.
NASDAQ_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": "https://api.nasdaq.com/market-activity/earnings",
    "Origin": "https://api.nasdaq.com",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}


def parse_earnings_calendar(payload) -> set[str] | None:
    """Reporting symbols from a Nasdaq earnings-calendar payload.

    The endpoint's rows live at ``data.rows`` (measured 2026-12-18;
    the ``data.earningsCalendar`` key the lane read from its first
    day does not exist in the payload, so every successful fetch
    parsed as an empty calendar). The legacy key is still accepted
    as a defensive alternate. On days with no calendar at all
    (weekends, holidays) the venue answers 200 with the full
    envelope (``asOf``/``headers``) and ``rows: null`` -- that is a
    calendar actually read, and it says nobody reports: an empty
    set. Returns None only when the payload carries no recognizable
    calendar (no ``rows`` key, no envelope): an unreadable shape is
    a failed fetch, never an invented empty calendar.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    if "rows" in data:
        rows = data["rows"]
        if rows is None:
            return set()
        if isinstance(rows, list):
            symbols = {str(r.get("symbol") or "").upper() for r in rows
                       if isinstance(r, dict)}
            symbols.discard("")
            return symbols
        return None
    rows = data.get("earningsCalendar")
    if not isinstance(rows, list):
        return None
    symbols = {str(r.get("symbol") or "").upper() for r in rows
               if isinstance(r, dict)}
    symbols.discard("")
    return symbols

# ---------------------------------------------------------------------------
# Trading-day calendar: static NYSE table (official hours & calendars page,
# transcribed 2026-12-01; see RESEARCH-data-sources.md lane B2). The static
# table is authoritative for gating; live sources only cross-check it.
# ---------------------------------------------------------------------------

NYSE_HOLIDAYS: frozenset[date] = frozenset({
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027 (Juneteenth, Independence Day and Christmas observed on the
    # adjacent weekday, per the NYSE table)
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
})

# 1:00 p.m. ET closes. 2027-12-24 is a full holiday (Christmas observed),
# not an early close.
NYSE_EARLY_CLOSES: frozenset[date] = frozenset({
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})


def is_trading_day(day: date) -> bool:
    """True when the NYSE regular session runs on ``day``."""
    return day.weekday() < 5 and day not in NYSE_HOLIDAYS


def session_close(day: date) -> time:
    """The regular-session close for ``day`` (13:00 ET on early closes)."""
    return time(13, 0) if day in NYSE_EARLY_CLOSES else time(16, 0)


def is_snapshot_stamp(moment: datetime) -> bool:
    """Hybrid cadence: 15 min 09:30-15:00 ET, then 5 min to the close.

    Stamps are the session grid itself: :00/:15/:30/:45 up to 15:00,
    every 5 minutes after, and the close stamp (16:00, or 13:00 on an
    early-close day). Non-trading days have no stamps at all.
    """
    local = moment.astimezone(ET)
    if not is_trading_day(local.date()):
        return False
    if local.second or local.microsecond:
        return False
    close = datetime.combine(local.date(), session_close(local.date()), ET)
    open_ = datetime.combine(local.date(), time(9, 30), ET)
    if local < open_ or local > close:
        return False
    if local <= datetime.combine(local.date(), time(15, 0), ET):
        return local.minute % 15 == 0
    return local.minute % 5 == 0


def current_stamp(moment: datetime) -> datetime | None:
    """The latest grid stamp at or before ``moment`` (ET), or None.

    The collector loop keys on this, not on landing exactly on a grid
    second: a wake seconds after a stamp still captures that stamp
    (once), and the stored snapshot_at is the stamp itself.
    """
    local = moment.astimezone(ET)
    if not is_trading_day(local.date()):
        return None
    open_ = datetime.combine(local.date(), time(9, 30), ET)
    close = datetime.combine(local.date(), session_close(local.date()), ET)
    if local < open_:
        return None
    if local >= close:
        return close
    minutes = local.hour * 60 + local.minute
    open_minutes = 9 * 60 + 30
    late_start = 15 * 60
    if minutes <= late_start:
        floored = open_minutes + ((minutes - open_minutes) // 15) * 15
    else:
        floored = late_start + ((minutes - late_start) // 5) * 5
    return datetime.combine(
        local.date(), time(floored // 60, floored % 60), ET)


def next_snapshot_delay(moment: datetime) -> float:
    """Seconds until the next grid stamp (scans at minute granularity)."""
    probe = moment.astimezone(ET).replace(second=0, microsecond=0)
    for step in range(1, 60 * 26):
        candidate = probe + timedelta(minutes=step)
        if is_snapshot_stamp(candidate):
            return max(1.0, (candidate - moment).total_seconds())
    return 3600.0


# ---------------------------------------------------------------------------
# Series maps (measured live 2026-12-01; REPORT.md sections 3.2-3.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KalshiStockSpec:
    underlying: str  # "SPX" | "NDX"
    family: str  # "dud" | "range" | "hourly_catalog"
    series_ticker: str


KALSHI_SERIES: tuple[KalshiStockSpec, ...] = (
    KalshiStockSpec("SPX", "dud", "KXINXDUD"),
    KalshiStockSpec("NDX", "dud", "KXNASDAQDUD"),
    KalshiStockSpec("SPX", "range", "KXINX"),
    KalshiStockSpec("NDX", "range", "KXNASDAQ100"),
)

KALSHI_CATALOG_SERIES: tuple[KalshiStockSpec, ...] = (
    KalshiStockSpec("SPX", "hourly_catalog", "KXINXU"),
    KalshiStockSpec("NDX", "hourly_catalog", "KXNASDAQ100U"),
)


@dataclass(frozen=True)
class PolyStockSpec:
    underlying: str
    series_id: int
    series_slug: str


POLY_DUD_SERIES: tuple[PolyStockSpec, ...] = (
    PolyStockSpec("SPX", 10383, "spx-daily-up-or-down"),
    PolyStockSpec("SPY", 11303, "spy-daily-up-or-down"),
    PolyStockSpec("NVDA", 10374, "nvda-daily-up-down"),
    PolyStockSpec("TSLA", 10375, "tsla-daily-up-down"),
    PolyStockSpec("META", 10376, "meta-daily-up-down"),
    PolyStockSpec("GOOGL", 10377, "googl-daily-up-down"),
    PolyStockSpec("AMZN", 10378, "amzn-daily-up-down"),
    PolyStockSpec("MSFT", 10379, "msft-daily-up-down"),
    PolyStockSpec("AAPL", 10380, "aapl-daily-up-down"),
)


@dataclass(frozen=True)
class VenuePausedSeries:
    """A series the VENUE stopped publishing, on measured evidence.

    ``last_published`` is the last day the venue actually published
    the series; ``stand_down_from`` is the first day the missing
    alert stands down (the pause was confirmed by observation over
    the days in between, during which the alert fired normally).
    The stand-down is data-driven, never a permanent mute: it holds
    only while the series' latest publication is still
    ``last_published``. The moment the venue publishes a newer day,
    the entry stops matching and normal alerting resumes on its own
    (a resumed series that goes dark again alarms like any other).
    """

    family: str
    underlying: str
    last_published: date
    stand_down_from: date


# Venue-paused series (measured live through 2026-12-16, probe
# FIX-REPORT-2-SPX-SPY): Polymarket stopped publishing the SPX/SPY
# Daily Up/Down pair after 2026-12-10 -- series 10383 / 11303 top
# out at 2026-12-10, no replacement exists, and the pair was still
# dark on 2026-12-15/16 while the other seven names published. The
# missing alert fired correctly on 2026-12-11/14/15; from 2026-12-16
# the continued absence is a known-paused state, not a new fault.
# The SPY closes-above ladder is NOT here: it resumed 2026-12-15
# under series 13301 and collects normally.
VENUE_PAUSED_SERIES: tuple[VenuePausedSeries, ...] = (
    VenuePausedSeries("dud", "SPX", date(2026, 12, 10),
                      date(2026, 12, 16)),
    VenuePausedSeries("dud", "SPY", date(2026, 12, 10),
                      date(2026, 12, 16)),
)


def venue_paused_entry(family: str, underlying: str, *,
                       prior: date | None, day: date,
                       ) -> VenuePausedSeries | None:
    """The paused-series entry standing this alert down, if any.

    Matches only when the series has published nothing newer than
    the entry's evidence date (``prior`` is the latest publication
    before ``day``) and the stand-down date has been reached.
    """
    if prior is None:
        return None
    for entry in VENUE_PAUSED_SERIES:
        if (entry.family == family and entry.underlying == underlying
                and prior <= entry.last_published
                and day >= entry.stand_down_from):
            return entry
    return None

# Closes Above ladders are discovered per underlying: the event slug is
# not uniform across names (SPY uses "closes-above", NVDA/AAPL use
# "close-above"), so both shapes are probed and whatever exists is kept.
CLOSES_ABOVE_UNDERLYINGS: tuple[str, ...] = (
    "SPY", "NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN", "META",
)


@dataclass(frozen=True)
class PolyClosesAboveSpec:
    underlying: str
    series_id: int
    series_slug: str


# The ladders' own Gamma series (measured live 2026-12-11 from each
# underlying's 2026-12-10 event): the second, slug-independent
# discovery path for the ladders, mirroring POLY_DUD_SERIES for DUD.
POLY_CLOSES_ABOVE_SERIES: tuple[PolyClosesAboveSpec, ...] = (
    PolyClosesAboveSpec("SPY", 11525, "spy-daily-close-uo"),
    # Relocation measured live 2026-12-14: the venue retired the SPY
    # ladder's old series after 2026-12-10 and resumed it 2026-12-15
    # under a new series/slug ("USA500 ETF closes above"), same Pyth
    # Equity.US.SPY settlement source. Both ids stay in the table:
    # either one finding today's event collects it, and the missing
    # alert's expectation is the union of their publications.
    PolyClosesAboveSpec("SPY", 13301, "usa500-etf-daily-closes-above"),
    PolyClosesAboveSpec("NVDA", 10953, "nvda-multi-strikes-weekly"),
    PolyClosesAboveSpec("AAPL", 10946, "aapl-multi-strikes-weekly"),
    PolyClosesAboveSpec("MSFT", 10947, "msft-multi-strikes-weekly"),
    PolyClosesAboveSpec("TSLA", 10952, "tsla-multi-strikes-weekly"),
    PolyClosesAboveSpec("GOOGL", 10949, "googl-multi-strikes-weekly"),
    PolyClosesAboveSpec("AMZN", 10948, "amzn-multi-strikes-weekly"),
    PolyClosesAboveSpec("META", 12666, "meta-multi-strikes-daily"),
)

# Yahoo symbols stored in rival_stock_underlying_snapshots. The stored
# `underlying` label matches rival_stock_markets.underlying where one
# exists; index/futures/vol labels are the Yahoo symbols themselves.
YAHOO_UNDERLYINGS: tuple[tuple[str, str], ...] = (
    ("SPY", "SPY"), ("QQQ", "QQQ"), ("^GSPC", "^GSPC"), ("^NDX", "^NDX"),
    ("^VIX", "^VIX"), ("ES=F", "ES=F"), ("NQ=F", "NQ=F"),
    ("NVDA", "NVDA"), ("AAPL", "AAPL"), ("MSFT", "MSFT"), ("TSLA", "TSLA"),
    ("GOOGL", "GOOGL"), ("AMZN", "AMZN"), ("META", "META"),
)

_MONTHS = (
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
)


def poly_dud_slug(underlying: str, day: date) -> str:
    """The Gamma date-name slug for a Daily Up/Down event."""
    return (f"{underlying.lower()}-up-or-down-on-{_MONTHS[day.month - 1]}"
            f"-{day.day}-{day.year}")


# Extra Closes Above slug prefixes for an underlying whose ladder the
# venue renamed (measured live 2026-12-14: SPY's ladder resumed as
# "usa500-etf-closes-above-on-..." under series 13301).
CLOSES_ABOVE_SLUG_ALIASES: dict[str, tuple[str, ...]] = {
    "SPY": ("usa500-etf-closes-above",),
}


def poly_closes_above_slugs(underlying: str, day: date) -> tuple[str, ...]:
    """Candidate Closes Above event slugs for ``day`` (all live shapes)."""
    when = f"{_MONTHS[day.month - 1]}-{day.day}-{day.year}"
    ticker = underlying.lower()
    prefixes = [f"{ticker}-closes-above", f"{ticker}-close-above"]
    prefixes.extend(CLOSES_ABOVE_SLUG_ALIASES.get(underlying, ()))
    return tuple(f"{prefix}-on-{when}" for prefix in prefixes)


def gamma_event_end_day(event) -> date | None:
    """The ET calendar day a Gamma event ends on, or None if unparseable."""
    if not isinstance(event, dict):
        return None
    raw = _text(event.get("endDate"))
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(ET).date()


def series_event_for_day(events: list, day: date) -> dict | None:
    """The event in a series listing that ends on ``day`` (ET), if any."""
    for event in events:
        if gamma_event_end_day(event) == day:
            return event
    return None


def latest_series_day_before(events: list, day: date) -> date | None:
    """The most recent end day in a series listing strictly before ``day``."""
    days = [end for event in events
            if (end := gamma_event_end_day(event)) is not None and end < day]
    return max(days) if days else None


def _spx_listing_identity(slug: str, title: str) -> bool:
    """Whether a daily-listing event names the S&P 500 index itself.

    Three namings are the index: the original ``spx-up-or-down``
    slug, an "S&P 500" title, and the venue's post-2026-12-14 index
    brand "USA 500" / ``usa500-up-or-down`` (measured live
    2026-12-17: the SPY ladder and the SPY Daily Up/Down both came
    back under the sibling "USA500 ETF" brand, series 13301/13314).
    The ETF shape is the SPY product, never the index, so an "etf"
    title or a ``usa500-etf`` slug is excluded here, on identity --
    not left to the settlement check alone. Identity never adopts
    anything by itself: the caller still requires the WSJ source, so
    the venue's actual USA 500 series (13313, measured 2026-12-17)
    does NOT match -- it settles on a Chainlink US500 stream whose
    own rules disclaim the official closing level, a different
    settlement basis from the WSJ close this family is pinned to.
    The identity is ready for a WSJ-settled USA 500 relaunch; it does
    not adopt a differently-settled one.
    """
    if slug.startswith("spx-up-or-down") or "s&p 500" in title:
        return True
    if "etf" in title or slug.startswith("usa500-etf"):
        return False
    return (slug.startswith("usa500-up-or-down")
            or "usa 500" in title or "usa500" in title)


def listing_event_for_family(events: list, *, underlying: str,
                             family: str, day: date) -> dict | None:
    """Today's event for one family inside the venue-wide daily listing.

    The third discovery path: identity + settlement source, never the
    slug or series id. A candidate must end on ``day`` and its markets
    must name the underlying's own settlement feed -- the Pyth
    Equity.US.<underlying> URL for SPY and the single names (which is
    identity and pin in one string), or, for SPX Up/Down, a WSJ source
    together with an S&P 500 index identity in the event's own title
    or slug (see ``_spx_listing_identity``; the bare WSJ URL is
    shared with DJIA/RUT/NYA, so the source alone cannot identify
    SPX, and a slug merely *containing* "spx" is not enough either --
    SpaceX trades as SPCX). The "opens up or down" open-print
    product is a different shape and is never matched as the daily
    close. Whatever this returns still flows through
    ``poly_market_row``, whose pin check rejects a same-named market
    settled from a different source.
    """
    for event in events:
        if not isinstance(event, dict):
            continue
        if gamma_event_end_day(event) != day:
            continue
        slug = (_text(event.get("slug")) or "").lower()
        title = (_text(event.get("title")) or "").lower()
        sources = [(_text(market.get("resolutionSource")) or "")
                   for market in event.get("markets") or []
                   if isinstance(market, dict)]
        if family == "dud":
            if "opens up or down" in title or "opens-up-or-down" in slug:
                continue
            if "up or down" not in title and "up-or-down" not in slug:
                continue
            if underlying == "SPX":
                if not _spx_listing_identity(slug, title):
                    continue
                if not any("wsj.com" in source for source in sources):
                    continue
            elif not any(f"Equity.US.{underlying}" in source
                         and "pyth" in source.lower()
                         for source in sources):
                continue
            return event
        if family == "closes_above":
            if not ("closes above" in title or "closes-above" in slug
                    or "close-above" in slug):
                continue
            if not any(f"Equity.US.{underlying}" in source
                       and "pyth" in source.lower()
                       for source in sources):
                continue
            return event
    return None


def settlement_pin(venue: str, underlying: str, family: str) -> str:
    """The per-market settlement pin stored once at discovery."""
    if venue == "kalshi":
        return "venue_published_result"
    if family == "dud" and underlying == "SPX":
        return "wsj_close"
    return "pyth_equity_us_close"


def tie_rule_for(venue: str, family: str) -> str:
    if venue == "kalshi":
        return "venue_result"
    return "fifty_fifty" if family == "dud" else "no"


# ---------------------------------------------------------------------------
# Payload parsing (pure functions; the replay tests drive these directly)
# ---------------------------------------------------------------------------


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    level = float(value)
    return level if math.isfinite(level) else None


def _dollars(value) -> float | None:
    if isinstance(value, str):
        try:
            level = float(value.strip())
        except ValueError:
            return None
    else:
        level = _num(value)
    if level is None or not 0.0 <= level <= 1.0:
        return None
    return level


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("stock snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


def _json_list(value) -> list:
    """Gamma states some list fields as JSON strings; accept both shapes."""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _fee(market: dict) -> tuple[float | None, str | None]:
    schedule = market.get("feeSchedule")
    if isinstance(schedule, dict):
        return _num(schedule.get("rate")), json.dumps(schedule, sort_keys=True)
    return None, None


def kalshi_terms(market: dict) -> tuple[str, float | None, float | None] | None:
    """(strike_type, strike_low, strike_high) from the venue's strike_type.

    ``between`` carries both bounds; ``greater``/``greater_or_equal``
    carry the floor; ``less``/``less_or_equal`` carry the cap. A market
    missing the bound its type requires is not evidence.
    """
    strike_type = market.get("strike_type")
    floor = _num(market.get("floor_strike"))
    cap = _num(market.get("cap_strike"))
    if strike_type == "between":
        if floor is None or cap is None:
            return None
        return ("between", floor, cap)
    if strike_type in ("greater", "greater_or_equal"):
        if floor is None:
            return None
        return (strike_type, floor, None)
    if strike_type in ("less", "less_or_equal"):
        if cap is None:
            return None
        return (strike_type, None, cap)
    return None


def kalshi_market_row(spec: KalshiStockSpec, market: dict) -> dict | None:
    """One dimension row from a Kalshi market, or None when not evidence."""
    if not isinstance(market, dict):
        return None
    ticker = market.get("ticker")
    if not isinstance(ticker, str) or not ticker:
        return None
    terms = kalshi_terms(market)
    if terms is None:
        return None
    strike_type, strike_low, strike_high = terms
    close_at = _text(market.get("close_time"))
    if close_at is None:
        return None
    return {
        "venue": "kalshi",
        "market_id": ticker,
        "event_id": _text(market.get("event_ticker")),
        "series": spec.series_ticker,
        "underlying": spec.underlying,
        "family": spec.family,
        "strike_type": strike_type,
        "strike_low": strike_low,
        "strike_high": strike_high,
        "open_at": _text(market.get("open_time")),
        "close_at": close_at,
        "settlement_source": settlement_pin("kalshi", spec.underlying, spec.family),
        "tie_rule": tie_rule_for("kalshi", spec.family),
        "fee_rate": None,  # Kalshi's stock fee schedule is not stated per
        # market; never invent one (the later gate leg reports unknown).
        "fee_schedule_json": None,
        "title": _text(market.get("title")),
        "rules_primary": _text(market.get("rules_primary")),
        "rules_secondary": _text(market.get("rules_secondary")),
        "yes_bid": _dollars(market.get("yes_bid_dollars")),
        "yes_ask": _dollars(market.get("yes_ask_dollars")),
        "no_bid": _dollars(market.get("no_bid_dollars")),
        "no_ask": _dollars(market.get("no_ask_dollars")),
        "yes_bid_size": _num(market.get("yes_bid_size_fp")),
        "yes_ask_size": _num(market.get("yes_ask_size_fp")),
        "last_price": _dollars(market.get("last_price_dollars")),
    }


_MONEY = re.compile(r"\$([0-9][0-9,]*\.?[0-9]*)")


def poly_market_row(spec_underlying: str, family: str, series: str,
                    event: dict, market: dict) -> dict | None:
    """One dimension row from a Gamma market, or None when not evidence.

    The settlement pin is read from the market's OWN resolutionSource:
    SPX Up/Down must name the WSJ, everything else must name its Pyth
    Equity.US feed. A market whose stated source does not match its pin
    is skipped and counted, never re-pinned by assumption.
    """
    if not isinstance(market, dict) or not isinstance(event, dict):
        return None
    condition_id = market.get("conditionId")
    if not isinstance(condition_id, str) or not condition_id:
        return None
    close_at = _text(market.get("endDate")) or _text(event.get("endDate"))
    if close_at is None:
        return None
    source_url = _text(market.get("resolutionSource")) or ""
    pin = settlement_pin("polymarket", spec_underlying, family)
    if pin == "wsj_close":
        if "wsj.com" not in source_url:
            return None
    elif "pyth" not in source_url.lower() or (
            f"Equity.US.{spec_underlying}" not in source_url
            and spec_underlying != "SPX"):
        return None
    strike_low = None
    if family == "closes_above":
        label = _text(market.get("groupItemTitle")) or ""
        match = _MONEY.search(label) or _MONEY.search(
            _text(market.get("question")) or "")
        if match is None:
            return None
        try:
            strike_low = float(match.group(1).replace(",", ""))
        except ValueError:
            return None
    fee_rate, fee_schedule_json = _fee(market)
    prices = _json_list(market.get("outcomePrices"))
    last_price = None
    if prices:
        try:
            level = float(prices[0])
            last_price = level if 0.0 <= level <= 1.0 else None
        except (TypeError, ValueError):
            last_price = None
    if last_price is None:
        last_price = _dollars(market.get("lastTradePrice"))
    return {
        "venue": "polymarket",
        "market_id": condition_id,
        "event_id": _text(event.get("slug")),
        "series": series,
        "underlying": spec_underlying,
        "family": family,
        "strike_type": "greater" if family == "closes_above" else None,
        "strike_low": strike_low,
        "strike_high": None,
        "open_at": _text(event.get("startDate")),
        "close_at": close_at,
        "settlement_source": pin,
        "tie_rule": tie_rule_for("polymarket", family),
        "fee_rate": fee_rate,
        "fee_schedule_json": fee_schedule_json,
        "title": _text(market.get("question")),
        "rules_primary": _text(market.get("description")),
        "rules_secondary": None,
        "yes_bid": _dollars(market.get("bestBid")),
        "yes_ask": _dollars(market.get("bestAsk")),
        "no_bid": None,
        "no_ask": None,
        "yes_bid_size": None,
        "yes_ask_size": None,
        "last_price": last_price,
    }


def clob_top_of_book(book: dict) -> dict | None:
    """Top of book from a CLOB book payload (levels arrive unsorted)."""
    if not isinstance(book, dict):
        return None

    def _top(levels, best):
        parsed = []
        for level in levels if isinstance(levels, list) else []:
            if not isinstance(level, dict):
                continue
            try:
                price = float(level.get("price"))
                size = float(level.get("size"))
            except (TypeError, ValueError):
                continue
            if 0.0 <= price <= 1.0 and math.isfinite(size):
                parsed.append((price, size))
        if not parsed:
            return None, None
        return best(parsed, key=lambda item: item[0])

    bid, bid_size = _top(book.get("bids"), max)
    ask, ask_size = _top(book.get("asks"), min)
    last = None
    try:
        level = float(book.get("last_trade_price"))
        last = level if 0.0 <= level <= 1.0 else None
    except (TypeError, ValueError):
        last = None
    return {"yes_bid": bid, "yes_bid_size": bid_size, "yes_ask": ask,
            "yes_ask_size": ask_size, "last_price": last}


# ---------------------------------------------------------------------------
# Book depth + volume (DUD depth slice, 2026-12-09; measured live + fixtures)
# ---------------------------------------------------------------------------


def _levels_from_pairs(levels) -> list[tuple[float, float]]:
    """Parse [[price, size], ...] pairs (Kalshi orderbook shape)."""
    parsed = []
    for level in levels if isinstance(levels, list) else []:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            price = float(level[0])
            size = float(level[1])
        except (TypeError, ValueError):
            continue
        if 0.0 <= price <= 1.0 and math.isfinite(size) and size >= 0:
            parsed.append((price, size))
    return parsed


def _levels_from_dicts(levels) -> list[tuple[float, float]]:
    """Parse [{'price': .., 'size': ..}, ...] levels (CLOB book shape)."""
    parsed = []
    for level in levels if isinstance(levels, list) else []:
        if not isinstance(level, dict):
            continue
        try:
            price = float(level.get("price"))
            size = float(level.get("size"))
        except (TypeError, ValueError):
            continue
        if 0.0 <= price <= 1.0 and math.isfinite(size) and size >= 0:
            parsed.append((price, size))
    return parsed


def depth_summary(bids: list, asks: list) -> dict:
    """Fixed-shape depth summary for one contract's book, YES scale.

    Bands are resting size within 0.02 / 0.05 of that side's best price,
    plus the side total and level count -- a compact fixed shape, never
    the raw book. An empty side is a real zero (0 levels, 0.0 size); a
    book that could not be fetched at all never reaches this function --
    the stored row carries depth_available=0 with NULL bands instead.
    """
    def _side(levels, *, bid_side: bool):
        if not levels:
            return 0, 0.0, 0.0, 0.0
        best = (max(price for price, _ in levels) if bid_side
                else min(price for price, _ in levels))
        near2 = near5 = total = 0.0
        for price, size in levels:
            total += size
            distance = (best - price) if bid_side else (price - best)
            if distance <= 0.02 + 1e-9:
                near2 += size
            if distance <= 0.05 + 1e-9:
                near5 += size
        return len(levels), near2, near5, total

    bid_levels, bid2, bid5, bid_all = _side(bids, bid_side=True)
    ask_levels, ask2, ask5, ask_all = _side(asks, bid_side=False)
    return {
        "bid_levels": bid_levels, "ask_levels": ask_levels,
        "bid_size_2c": bid2, "bid_size_5c": bid5, "bid_size_all": bid_all,
        "ask_size_2c": ask2, "ask_size_5c": ask5, "ask_size_all": ask_all,
    }


def clob_depth_summary(book: dict) -> dict | None:
    """Depth summary from a CLOB book payload (full levels, unsorted)."""
    if not isinstance(book, dict):
        return None
    return depth_summary(_levels_from_dicts(book.get("bids")),
                         _levels_from_dicts(book.get("asks")))


def kalshi_depth_summary(book: dict) -> dict | None:
    """Depth summary from a Kalshi orderbook payload, on the YES scale.

    ``orderbook_fp`` carries resting bids per contract: ``yes_dollars``
    are YES bids at their own price; ``no_dollars`` are NO bids, and a
    NO bid at p is a YES ask at 1 - p carrying the same size.
    """
    if not isinstance(book, dict):
        return None
    inner = book.get("orderbook_fp")
    if not isinstance(inner, dict):
        return None
    bids = _levels_from_pairs(inner.get("yes_dollars"))
    asks = [(1.0 - price, size)
            for price, size in _levels_from_pairs(inner.get("no_dollars"))]
    return depth_summary(bids, asks)


def _num_any(value) -> float | None:
    """Numeric parse accepting the venues' string-encoded numbers.

    Kalshi's ``*_fp`` fields and some Gamma volume fields arrive as
    JSON strings ("1702.35"); the strict ``_num`` used for prices
    rejects strings -- which is why Kalshi's top-of-book sizes were
    never populated in the snapshot table. Only the depth/volume
    fields use this looser parse.
    """
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    return _num(value)


def kalshi_volume_fields(market: dict) -> dict:
    """Traded volume + open interest from a Kalshi market payload.

    The fields ride the markets-list payload the collector already
    fetches (``volume_fp`` / ``volume_24h_fp`` / ``open_interest_fp``,
    in contracts). A field the venue did not send stays None; a field
    sent as 0.0 is a real zero (a market that has not traded yet), and
    ``volume_available`` records which of those two cases this is.
    Kalshi sends no book-liquidity figure on this payload: the column
    stays None.
    """
    if not isinstance(market, dict):
        return {"volume_available": 0, "volume": None, "volume_24h": None,
                "open_interest": None, "liquidity": None}
    volume = _num_any(market.get("volume_fp"))
    return {
        "volume_available": 1 if volume is not None else 0,
        "volume": volume,
        "volume_24h": _num_any(market.get("volume_24h_fp")),
        "open_interest": _num_any(market.get("open_interest_fp")),
        "liquidity": None,
    }


def poly_volume_fields(market: dict) -> dict:
    """Traded volume + book liquidity from a Gamma market payload.

    Gamma states ``volume`` / ``volume24hr`` as lifetime / 24h USDC
    notional and ``liquidity`` as the book's USDC depth figure.
    Polymarket exposes no open interest for these markets: the column
    stays None, never a fabricated zero.
    """
    if not isinstance(market, dict):
        return {"volume_available": 0, "volume": None, "volume_24h": None,
                "open_interest": None, "liquidity": None}
    volume = _num_any(market.get("volume"))
    return {
        "volume_available": 1 if volume is not None else 0,
        "volume": volume,
        "volume_24h": _num_any(market.get("volume24hr")),
        "open_interest": None,
        "liquidity": _num_any(market.get("liquidity")),
    }


def parse_yahoo_chart(payload: dict, symbol: str) -> dict | None:
    """The latest bar close + session metadata from a Yahoo chart payload."""
    if not isinstance(payload, dict):
        return None
    chart = payload.get("chart")
    if not isinstance(chart, dict) or chart.get("error"):
        return None
    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None
    result = results[0]
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    level = _num(meta.get("regularMarketPrice"))
    stamps = result.get("timestamp")
    closes: list = []
    indicators = result.get("indicators")
    if isinstance(indicators, dict):
        quotes = indicators.get("quote")
        if isinstance(quotes, list) and quotes and isinstance(quotes[0], dict):
            closes = quotes[0].get("close") or []
    bar_at = None
    if isinstance(stamps, list) and isinstance(closes, list):
        for stamp, close in zip(stamps, closes, strict=False):
            value = _num(close)
            if value is not None and isinstance(stamp, (int, float)):
                level = value
                bar_at = datetime.fromtimestamp(float(stamp), UTC)
    period = meta.get("currentTradingPeriod")
    regular = period.get("regular") if isinstance(period, dict) else None
    return {
        "symbol": symbol,
        "level": level,
        "bar_at": bar_at,
        "regular_start": (regular.get("start") if isinstance(regular, dict)
                          else None),
        "regular_end": (regular.get("end") if isinstance(regular, dict)
                        else None),
    }


# ---------------------------------------------------------------------------
# Storage + collectors
# ---------------------------------------------------------------------------

_MARKET_COLUMNS = (
    "venue", "market_id", "event_id", "series", "underlying", "family",
    "strike_type", "strike_low", "strike_high", "open_at", "close_at",
    "settlement_source", "tie_rule", "fee_rate", "fee_schedule_json",
    "title", "rules_primary", "rules_secondary", "rules_sha256",
    "discovered_at",
)

_SNAPSHOT_COLUMNS = (
    "market_key", "snapshot_at", "yes_bid", "yes_ask", "no_bid", "no_ask",
    "yes_bid_size", "yes_ask_size", "last_price",
)

_BOOK_COLUMNS = (
    "market_key", "snapshot_at", "depth_available",
    "bid_levels", "ask_levels", "bid_size_2c", "bid_size_5c",
    "bid_size_all", "ask_size_2c", "ask_size_5c", "ask_size_all",
    "volume_available", "volume", "volume_24h", "open_interest",
    "liquidity",
)


class StockThresholdsRecorder:
    """Idempotent storage + public-API capture for the stock lane.

    One recorder owns all three stock tables. ``capture`` is the bot
    loop's entry point: it does nothing on a non-trading day, and each
    venue/source inside a cycle is failure-isolated.
    """

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        # Last Kalshi hourly catalog enumeration (counts only, no rows).
        self.catalog_counts: dict[str, int] = {}

    # -- schema ------------------------------------------------------------

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return f"""
CREATE TABLE IF NOT EXISTS rival_stock_markets (
    market_key {auto_id},
    venue TEXT NOT NULL, market_id TEXT NOT NULL,
    event_id TEXT, series TEXT NOT NULL,
    underlying TEXT NOT NULL, family TEXT NOT NULL,
    strike_type TEXT, strike_low DOUBLE PRECISION,
    strike_high DOUBLE PRECISION,
    open_at TEXT, close_at TEXT NOT NULL,
    settlement_source TEXT NOT NULL, tie_rule TEXT NOT NULL,
    fee_rate DOUBLE PRECISION, fee_schedule_json TEXT,
    title TEXT, rules_primary TEXT, rules_secondary TEXT,
    rules_sha256 TEXT, discovered_at TEXT NOT NULL,
    UNIQUE (venue, market_id)
);
CREATE INDEX IF NOT EXISTS idx_stock_markets_close
    ON rival_stock_markets (close_at, underlying);
CREATE TABLE IF NOT EXISTS rival_stock_market_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    yes_bid DOUBLE PRECISION, yes_ask DOUBLE PRECISION,
    no_bid DOUBLE PRECISION, no_ask DOUBLE PRECISION,
    yes_bid_size DOUBLE PRECISION, yes_ask_size DOUBLE PRECISION,
    last_price DOUBLE PRECISION,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_stock_snapshots_at
    ON rival_stock_market_snapshots (snapshot_at);
CREATE TABLE IF NOT EXISTS rival_stock_underlying_snapshots (
    underlying TEXT NOT NULL, snapshot_at TEXT NOT NULL,
    level DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (underlying, snapshot_at)
);
CREATE TABLE IF NOT EXISTS rival_stock_book_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    depth_available INTEGER NOT NULL,
    bid_levels INTEGER, ask_levels INTEGER,
    bid_size_2c DOUBLE PRECISION, bid_size_5c DOUBLE PRECISION,
    bid_size_all DOUBLE PRECISION,
    ask_size_2c DOUBLE PRECISION, ask_size_5c DOUBLE PRECISION,
    ask_size_all DOUBLE PRECISION,
    volume_available INTEGER NOT NULL,
    volume DOUBLE PRECISION, volume_24h DOUBLE PRECISION,
    open_interest DOUBLE PRECISION, liquidity DOUBLE PRECISION,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_stock_book_snapshots_at
    ON rival_stock_book_snapshots (snapshot_at);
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

    # -- writes ------------------------------------------------------------

    def record_rows(self, rows: list[dict], *, snapshot_at: datetime) -> tuple[int, int]:
        """Upsert dimension rows once, then append one snapshot per row.

        Returns (snapshots written, rows skipped). A market's terms are
        written on first discovery only (``ON CONFLICT DO NOTHING``):
        the pin/fee captured first is the record.
        """
        self.initialize()
        stamp = _iso(snapshot_at)
        pending = []
        skipped = 0
        for row in rows:
            if not isinstance(row, dict) or not row.get("market_id"):
                skipped += 1
                continue
            rules_text = "\n".join(
                part for part in (row.get("rules_primary"),
                                  row.get("rules_secondary")) if part)
            digest = (hashlib.sha256(rules_text.encode()).hexdigest()
                      if rules_text else None)
            pending.append((row, digest))
        written = 0
        with self._lock, self.store.connect() as conn:
            for row, digest in pending:
                values = tuple(
                    digest if column == "rules_sha256"
                    else stamp if column == "discovered_at"
                    else row.get(column)
                    for column in _MARKET_COLUMNS)
                conn.execute(
                    "INSERT INTO rival_stock_markets ("
                    + ", ".join(_MARKET_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _MARKET_COLUMNS)
                    + ") ON CONFLICT (venue, market_id) DO NOTHING",
                    values)
                found = conn.execute(
                    "SELECT market_key FROM rival_stock_markets "
                    "WHERE venue=? AND market_id=?",
                    (row["venue"], row["market_id"])).fetchone()
                if found is None:
                    skipped += 1
                    continue
                landed = conn.execute(
                    "INSERT INTO rival_stock_market_snapshots ("
                    + ", ".join(_SNAPSHOT_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _SNAPSHOT_COLUMNS)
                    + ") ON CONFLICT DO NOTHING RETURNING market_key",
                    (found["market_key"], stamp, row.get("yes_bid"),
                     row.get("yes_ask"), row.get("no_bid"), row.get("no_ask"),
                     row.get("yes_bid_size"), row.get("yes_ask_size"),
                     row.get("last_price"))).fetchall()
                written += len(landed)
        return written, skipped

    def record_underlyings(self, levels: list[dict], *,
                           snapshot_at: datetime) -> int:
        """Append Yahoo underlying levels; returns rows written."""
        self.initialize()
        stamp = _iso(snapshot_at)
        written = 0
        with self._lock, self.store.connect() as conn:
            for item in levels:
                if not isinstance(item, dict) or item.get("level") is None:
                    continue
                landed = conn.execute(
                    "INSERT INTO rival_stock_underlying_snapshots "
                    "(underlying, snapshot_at, level, source) VALUES "
                    "(?, ?, ?, ?) ON CONFLICT DO NOTHING "
                    "RETURNING underlying",
                    (item["underlying"], stamp, item["level"],
                     item.get("source") or "yahoo_chart")).fetchall()
                written += len(landed)
        return written

    def record_book_snapshots(self, entries: list[dict], *,
                              snapshot_at: datetime) -> int:
        """Append one depth/volume row per entry; returns rows written.

        Entries carry (venue, market_id) and are resolved to the
        dimension key here, exactly like record_rows; an entry whose
        market was never recorded is skipped. Availability flags are
        stored verbatim: depth_available=0 keeps the band columns NULL
        (book not fetched), while a fetched-but-empty side stores real
        zeros; volume_available does the same for the volume columns.
        Units follow the venue (Kalshi contracts, Polymarket USDC) --
        the venue is on the dimension row the key joins to.
        """
        self.initialize()
        stamp = _iso(snapshot_at)
        written = 0
        with self._lock, self.store.connect() as conn:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                found = conn.execute(
                    "SELECT market_key FROM rival_stock_markets "
                    "WHERE venue=? AND market_id=?",
                    (entry.get("venue"), entry.get("market_id"))).fetchone()
                if found is None:
                    continue
                values = tuple(
                    found["market_key"] if column == "market_key"
                    else stamp if column == "snapshot_at"
                    else entry.get(column)
                    for column in _BOOK_COLUMNS)
                landed = conn.execute(
                    "INSERT INTO rival_stock_book_snapshots ("
                    + ", ".join(_BOOK_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _BOOK_COLUMNS)
                    + ") ON CONFLICT DO NOTHING RETURNING market_key",
                    values).fetchall()
                written += len(landed)
        return written

    # -- reads (tests / later slices) ---------------------------------------

    def markets(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_stock_markets ORDER BY market_key")]

    def snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_stock_market_snapshots "
                "ORDER BY snapshot_at, market_key")]

    def underlying_snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_stock_underlying_snapshots "
                "ORDER BY snapshot_at, underlying")]

    def book_snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_stock_book_snapshots "
                "ORDER BY snapshot_at, market_key")]

    # -- Kalshi --------------------------------------------------------------

    async def _fetch_kalshi_series(self, client: httpx.AsyncClient,
                                   spec: KalshiStockSpec, *,
                                   max_pages: int = 20) -> list[dict]:
        """Open markets for one series, cursor-paged to a bounded depth."""
        markets: list[dict] = []
        cursor: str | None = None
        for _page in range(max_pages):
            params = {"series_ticker": spec.series_ticker, "status": "open",
                      "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            response = await client.get(KALSHI_BASE + "/markets", params=params)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("Kalshi markets payload is not an object")
            page = payload.get("markets")
            if not isinstance(page, list):
                raise TypeError("Kalshi markets payload has no markets list")
            markets.extend(m for m in page if isinstance(m, dict))
            cursor = payload.get("cursor")
            if not cursor or not page:
                break
        return markets

    async def _kalshi_book_entry(self, client: httpx.AsyncClient,
                                 market: dict) -> dict:
        """Depth + volume entry for one Kalshi DUD market.

        Volume rides the markets-list payload already fetched; depth
        needs the per-market orderbook (2 DUD markets, so 2 extra reads
        per stamp). A failed book fetch degrades to depth_available=0
        on the stored row -- the gap is recorded, never zero-filled.
        """
        entry = {"venue": "kalshi", "market_id": market.get("ticker"),
                 "depth_available": 0, **kalshi_volume_fields(market)}
        try:
            response = await client.get(
                KALSHI_BASE + f"/markets/{market.get('ticker')}/orderbook")
            response.raise_for_status()
            summary = kalshi_depth_summary(response.json())
        except Exception:  # noqa: BLE001 - the gap is recorded on the row
            summary = None
        if summary is not None:
            entry.update(summary)
            entry["depth_available"] = 1
        return entry

    async def capture_kalshi(self, client: httpx.AsyncClient, *,
                             now: datetime) -> dict:
        receipt: dict = {}
        for spec in KALSHI_SERIES:
            try:
                markets = await self._fetch_kalshi_series(client, spec)
                rows = []
                book_entries = []
                for market in markets:
                    row = kalshi_market_row(spec, market)
                    if row is None:
                        continue
                    rows.append(row)
                    if spec.family == "dud":
                        book_entries.append(
                            await self._kalshi_book_entry(client, market))
                written, skipped = await asyncio.to_thread(
                    self.record_rows, rows, snapshot_at=now)
                series_receipt = {
                    "markets": len(markets), "rows": written,
                    "skipped": len(markets) - len(rows) + skipped}
                if book_entries:
                    series_receipt["book_rows"] = await asyncio.to_thread(
                        self.record_book_snapshots, book_entries,
                        snapshot_at=now)
                receipt[spec.series_ticker] = series_receipt
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one series stays local
                receipt[spec.series_ticker] = {"error": type(exc).__name__}
        for spec in KALSHI_CATALOG_SERIES:
            try:
                markets = await self._fetch_kalshi_series(client, spec)
                self.catalog_counts[spec.series_ticker] = len(markets)
                receipt[spec.series_ticker] = {
                    "catalog_only": True, "markets": len(markets)}
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                receipt[spec.series_ticker] = {"error": type(exc).__name__}
        return receipt

    # -- Polymarket ------------------------------------------------------------

    async def _fetch_gamma_event(self, client: httpx.AsyncClient,
                                 slug: str) -> dict | None:
        response = await client.get(GAMMA_BASE + "/events",
                                    params={"slug": slug})
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, list):
            return payload[0] if payload and isinstance(payload[0], dict) else None
        return payload if isinstance(payload, dict) else None

    async def _fetch_gamma_series_events(self, client: httpx.AsyncClient,
                                         series_id: int, *,
                                         day: date,
                                         lookback_days: int = 10) -> list:
        """One Gamma series' events ending in [day - lookback, day].

        The slug-independent discovery path: the venue's own series
        listing, keyed by the numeric series id the venue assigned.
        The window reaches back over the previous trading days so the
        same response also proves whether the series published on the
        previous trading day (the expectation baseline for the missing
        alert). Raises on a non-200 like every other venue fetch.
        """
        start = day - timedelta(days=lookback_days)
        response = await client.get(GAMMA_BASE + "/events", params={
            "series_id": series_id,
            "end_date_min": f"{start.isoformat()}T00:00:00Z",
            "end_date_max": f"{day.isoformat()}T23:59:59Z",
            "limit": 50,
        })
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            return []
        return [event for event in payload if isinstance(event, dict)]

    async def _fetch_gamma_daily_listing(self, client: httpx.AsyncClient,
                                         *, day: date) -> list:
        """The venue-wide daily-close listing for ``day``.

        The third discovery path's raw material: every event the venue
        tagged daily-close ending today, scanned by
        ``listing_event_for_family`` for identity + settlement-source
        matches. One read per cycle covers all 17 families. Raises on
        a non-200 like every other venue fetch.
        """
        response = await client.get(GAMMA_BASE + "/events", params={
            "tag_slug": "daily-close",
            "end_date_min": f"{day.isoformat()}T00:00:00Z",
            "end_date_max": f"{day.isoformat()}T23:59:59Z",
            "limit": 100,
        })
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            return []
        return [event for event in payload if isinstance(event, dict)]

    @staticmethod
    def _discovery_alert(*, family: str, underlying: str, day: date,
                         via_slug: bool, via_series: bool,
                         via_listing: bool = False,
                         series_events: list, degraded: bool) -> None:
        """Reconcile the three discovery paths, loudly.

        All paths found the event: silent. A disagreement that puts
        collection at risk is a WARNING: the slug and series paths
        disagreeing (one is stale or the venue renamed something --
        the survivor still collects), or the listing path alone
        finding an event both named paths missed (a relocation the
        identity scan rescued). The listing path differing ALONE is
        silent: its coverage is the venue's daily-close tag, which
        structurally excludes some families (the non-SPY strike
        ladders are weekly multi-strike events, never tagged
        daily-close -- measured on the 2026-12-10 listing), so a
        listing-only miss against two agreeing paths is expected
        shape, not a signal. None found it while a path was degraded:
        the path-down WARNING already logged covers it; absence is
        unproven. None found it with every path healthy, and the
        series published at least once inside the lookback window: an
        ERROR -- a daily market vanished, the 2026-12-11 shape. The
        window condition (not "published yesterday") is deliberate: a
        venue outage that continues past one day must keep alarming
        every morning, not go quiet after the first miss. None found
        it and the series has not published at all in the window: not
        a going concern; quiet. One exception to the ERROR: a series
        registered in ``VENUE_PAUSED_SERIES`` whose latest
        publication is still the entry's evidence date, on or after
        the entry's stand-down date, is a known venue pause -- an
        INFO line, no ERROR. A publication newer than the evidence
        date voids the entry, so a resumed series alarms normally.
        """
        if via_slug and via_series and via_listing:
            return
        if via_slug != via_series or (
                via_listing and not via_slug and not via_series):
            _LOG.warning(
                "ALERT stock polymarket discovery path disagreement "
                "family=%s underlying=%s day=%s via_slug=%s "
                "via_series=%s via_listing=%s; collecting from the "
                "surviving path",
                family, underlying, day, via_slug, via_series,
                via_listing)
            return
        if via_slug or via_series:
            return
        if degraded:
            return
        prior = latest_series_day_before(series_events, day)
        if prior is not None:
            paused = venue_paused_entry(
                family, underlying, prior=prior, day=day)
            if paused is not None:
                _LOG.info(
                    "stock polymarket discovery known-paused "
                    "family=%s underlying=%s day=%s: venue paused "
                    "this series after %s (stand-down from %s); not "
                    "an alert -- normal alerting resumes if the "
                    "series publishes a newer day",
                    family, underlying, day, paused.last_published,
                    paused.stand_down_from)
                return
            _LOG.error(
                "ALERT stock polymarket discovery missing family=%s "
                "underlying=%s day=%s: series last published on %s "
                "but no discovery path (slug, series listing, daily "
                "listing) has an event for today",
                family, underlying, day, prior)

    async def _clob_book(self, client: httpx.AsyncClient,
                         token_id: str) -> dict | None:
        response = await client.get(CLOB_BASE + "/book",
                                    params={"token_id": token_id})
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None

    async def _clob_top(self, client: httpx.AsyncClient,
                        token_id: str) -> dict | None:
        book = await self._clob_book(client, token_id)
        return clob_top_of_book(book) if book is not None else None

    async def _collect_dud_event(self, client: httpx.AsyncClient,
                                 spec: PolyStockSpec, event: dict):
        """(rows, book entries, count) for one DUD event's markets."""
        rows: list[dict] = []
        book_entries: list[dict] = []
        found = 0
        for market in event.get("markets") or []:
            row = poly_market_row(spec.underlying, "dud",
                                  spec.series_slug, event, market)
            if row is None:
                continue
            tokens = _json_list(market.get("clobTokenIds"))
            book = None
            if tokens:
                try:
                    book = await self._clob_book(client, str(tokens[0]))
                except Exception:  # noqa: BLE001 - book is a bonus
                    book = None
            if book is not None:
                top = clob_top_of_book(book)
                if top is not None:
                    row.update(top)
            # One fetch, two products: the same book payload the
            # top came from also yields the depth summary, and
            # the Gamma market carries the volume fields. A
            # failed book fetch still records the row with
            # depth_available=0 -- the gap is explicit.
            entry = {"venue": "polymarket",
                     "market_id": row["market_id"],
                     "depth_available": 0,
                     **poly_volume_fields(market)}
            summary = (clob_depth_summary(book)
                       if book is not None else None)
            if summary is not None:
                entry.update(summary)
                entry["depth_available"] = 1
            book_entries.append(entry)
            rows.append(row)
            found += 1
        return rows, book_entries, found

    @staticmethod
    def _ladder_rows(underlying: str, event: dict) -> list[dict]:
        """Dimension rows for one Closes Above event's markets."""
        series = ""
        series_list = event.get("series")
        if isinstance(series_list, list) and series_list:
            series = _text(series_list[0].get("slug")) or ""
        rows = []
        for market in event.get("markets") or []:
            row = poly_market_row(underlying, "closes_above", series,
                                  event, market)
            if row is not None:
                rows.append(row)
        return rows

    async def capture_polymarket(self, client: httpx.AsyncClient, *,
                                 now: datetime) -> dict:
        """Today's (ET) Up/Down + Closes Above events, three paths.

        Every family is discovered three ways: by its constructed
        date-name slug, by the venue's own series listing (series id +
        endDate match), and by scanning the venue-wide daily-close
        listing for an identity + settlement-source match. The paths
        are reconciled per underlying in ``_discovery_alert``; the
        union of what they find is collected, deduplicated by event
        slug and then by market id.
        """
        receipt: dict = {}
        day = now.astimezone(ET).date()
        rows: list[dict] = []
        book_entries: list[dict] = []
        seen_events: set[str] = set()
        listing_events: list = []
        listing_degraded = False
        try:
            listing_events = await self._fetch_gamma_daily_listing(
                client, day=day)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - other paths survive
            listing_degraded = True
            _LOG.warning(
                "ALERT stock polymarket discovery listing path failed "
                "day=%s error=%s", day, type(exc).__name__)

        def _fresh(event: dict) -> bool:
            slug = _text(event.get("slug")) or ""
            if slug and slug in seen_events:
                return False
            if slug:
                seen_events.add(slug)
            return True

        for spec in POLY_DUD_SERIES:
            slug = poly_dud_slug(spec.underlying, day)
            slug_event = None
            series_events: list = []
            degraded = listing_degraded
            try:
                slug_event = await self._fetch_gamma_event(client, slug)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - other path survives
                degraded = True
                _LOG.warning(
                    "ALERT stock polymarket discovery slug path failed "
                    "family=dud underlying=%s day=%s error=%s",
                    spec.underlying, day, type(exc).__name__)
            try:
                series_events = await self._fetch_gamma_series_events(
                    client, spec.series_id, day=day)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - other path survives
                degraded = True
                _LOG.warning(
                    "ALERT stock polymarket discovery series path failed "
                    "family=dud underlying=%s day=%s error=%s",
                    spec.underlying, day, type(exc).__name__)
            series_event = series_event_for_day(series_events, day)
            listing_event = listing_event_for_family(
                listing_events, underlying=spec.underlying,
                family="dud", day=day)
            self._discovery_alert(
                family="dud", underlying=spec.underlying, day=day,
                via_slug=slug_event is not None,
                via_series=series_event is not None,
                via_listing=listing_event is not None,
                series_events=series_events, degraded=degraded)
            found = 0
            events_found = 0
            for event in (slug_event, series_event, listing_event):
                if event is None or not _fresh(event):
                    continue
                events_found += 1
                try:
                    new_rows, new_books, new_found = (
                        await self._collect_dud_event(client, spec, event))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - stays local
                    receipt[slug] = {"error": type(exc).__name__}
                    new_rows, new_books, new_found = [], [], 0
                rows.extend(new_rows)
                book_entries.extend(new_books)
                found += new_found
            if "error" not in receipt.get(slug, {}):
                receipt[slug] = {
                    "events": events_found, "rows": found,
                    "via_slug": slug_event is not None,
                    "via_series": series_event is not None,
                    "via_listing": listing_event is not None}
        for underlying in CLOSES_ABOVE_UNDERLYINGS:
            specs = [spec for spec in POLY_CLOSES_ABOVE_SERIES
                     if spec.underlying == underlying]
            slug_events: list[dict] = []
            degraded = listing_degraded
            for slug in poly_closes_above_slugs(underlying, day):
                try:
                    event = await self._fetch_gamma_event(client, slug)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    degraded = True
                    _LOG.warning(
                        "ALERT stock polymarket discovery slug path "
                        "failed family=closes_above underlying=%s "
                        "day=%s error=%s",
                        underlying, day, type(exc).__name__)
                    receipt[slug] = {"error": type(exc).__name__}
                    continue
                if event is not None:
                    slug_events.append(event)
            series_events: list = []
            series_event = None
            for spec in specs:
                try:
                    events = await self._fetch_gamma_series_events(
                        client, spec.series_id, day=day)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - paths survive
                    degraded = True
                    _LOG.warning(
                        "ALERT stock polymarket discovery series path "
                        "failed family=closes_above underlying=%s "
                        "day=%s error=%s",
                        underlying, day, type(exc).__name__)
                    continue
                series_events.extend(events)
                if series_event is None:
                    series_event = series_event_for_day(events, day)
            listing_event = listing_event_for_family(
                listing_events, underlying=underlying,
                family="closes_above", day=day)
            self._discovery_alert(
                family="closes_above", underlying=underlying, day=day,
                via_slug=bool(slug_events),
                via_series=series_event is not None,
                via_listing=listing_event is not None,
                series_events=series_events, degraded=degraded)
            candidates = list(slug_events)
            if series_event is not None:
                candidates.append(series_event)
            if listing_event is not None:
                candidates.append(listing_event)
            for event in candidates:
                if not _fresh(event):
                    continue
                found_rows = self._ladder_rows(underlying, event)
                rows.extend(found_rows)
                event_slug = _text(event.get("slug")) or ""
                if event_slug:
                    receipt[event_slug] = {
                        "events": 1, "rows": len(found_rows)}
        # The union of two paths can name the same market twice (a
        # replacement event, or both paths returning one event under
        # shapes the slug dedup missed): one row per market, one book
        # entry per market.
        unique_rows: list[dict] = []
        seen_markets: set[str] = set()
        for row in rows:
            if row["market_id"] in seen_markets:
                continue
            seen_markets.add(row["market_id"])
            unique_rows.append(row)
        rows = unique_rows
        unique_books: list[dict] = []
        seen_book_markets: set[str] = set()
        for entry in book_entries:
            if entry["market_id"] in seen_book_markets:
                continue
            seen_book_markets.add(entry["market_id"])
            unique_books.append(entry)
        book_entries = unique_books
        if rows:
            written, skipped = await asyncio.to_thread(
                self.record_rows, rows, snapshot_at=now)
        else:
            written, skipped = 0, 0
        book_rows = 0
        if book_entries:
            book_rows = await asyncio.to_thread(
                self.record_book_snapshots, book_entries, snapshot_at=now)
        receipt["_total"] = {"rows": written, "skipped": skipped,
                             "book_rows": book_rows}
        return receipt

    # -- Yahoo underlyings -----------------------------------------------------

    async def fetch_yahoo_level(self, client: httpx.AsyncClient,
                                symbol: str) -> dict | None:
        """One symbol through the replaceable Yahoo source wrapper.

        A non-200 is an ALERT log (the endpoint is unofficial and has
        gated before); the symbol is skipped, never fabricated.
        """
        from urllib.parse import quote

        for base in (YAHOO_BASE, YAHOO_FALLBACK_BASE):
            try:
                response = await client.get(
                    f"{base}/{quote(symbol, safe='')}",
                    params={"interval": "5m", "range": "1d"},
                    headers={"User-Agent": "Mozilla/5.0"})
            except Exception as exc:  # noqa: BLE001 - try the mirror host
                _LOG.warning(
                    "ALERT stock underlying fetch failed symbol=%s "
                    "error=%s", symbol, type(exc).__name__)
                continue
            if response.status_code != 200:
                _LOG.warning(
                    "ALERT stock underlying source non-200 symbol=%s "
                    "host=%s status=%s", symbol, base.rsplit("/", 4)[-4]
                    if "/" in base else base, response.status_code)
                continue
            parsed = parse_yahoo_chart(response.json(), symbol)
            if parsed is not None and parsed["level"] is not None:
                parsed["underlying"] = symbol
                parsed["source"] = "yahoo_chart"
                return parsed
        _LOG.warning("ALERT stock underlying unavailable symbol=%s", symbol)
        return None

    async def capture_underlyings(self, client: httpx.AsyncClient, *,
                                  now: datetime) -> dict:
        levels = []
        for _label, symbol in YAHOO_UNDERLYINGS:
            try:
                parsed = await self.fetch_yahoo_level(client, symbol)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one symbol stays local
                parsed = None
            if parsed is not None:
                levels.append(parsed)
        written = await asyncio.to_thread(
            self.record_underlyings, levels, snapshot_at=now)
        return {"symbols": len(levels), "rows": written}

    # -- runtime cross-checks ----------------------------------------------------

    async def cross_check_trading_day(self, client: httpx.AsyncClient,
                                      day: date) -> bool | None:
        """Sanity-check the static table against live session signals.

        Returns True/False when a live source states today's session,
        None when unreachable (the static table then governs alone). A
        disagreement is logged loudly; the static table still governs.
        """
        static = is_trading_day(day)
        live: bool | None = None
        try:
            parsed = await self.fetch_yahoo_level(client, "SPY")
            if parsed is not None and parsed.get("regular_start"):
                start = datetime.fromtimestamp(
                    float(parsed["regular_start"]), UTC).astimezone(ET)
                live = start.date() == day
        except Exception:  # noqa: BLE001 - cross-check is advisory only
            live = None
        if live is None:
            try:
                response = await client.get(
                    NASDAQ_BASE + "/quote/SPY/info",
                    params={"assetclass": "etf"},
                    headers={"User-Agent": "Mozilla/5.0",
                             "Accept": "application/json"})
                if response.status_code == 200:
                    data = response.json().get("data") or {}
                    status = str(data.get("marketStatus") or "")
                    if status:
                        live = status.lower() not in ("closed", "holiday")
            except Exception:  # noqa: BLE001
                live = None
        if live is not None and live != static:
            _LOG.warning(
                "ALERT stock trading-day cross-check disagrees day=%s "
                "static=%s live=%s; static table governs", day, static, live)
        return live

    # -- the cycle -----------------------------------------------------------------

    async def capture(self, client: httpx.AsyncClient, *,
                      now: datetime) -> dict:
        """One snapshot cycle; empty receipt on a non-trading day."""
        day = now.astimezone(ET).date()
        if not is_trading_day(day):
            return {"trading_day": False}
        receipt: dict = {"trading_day": True}
        try:
            receipt["kalshi"] = await self.capture_kalshi(client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - venue outage stays local
            receipt["kalshi"] = {"error": "capture_failed"}
        try:
            receipt["polymarket"] = await self.capture_polymarket(
                client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            receipt["polymarket"] = {"error": "capture_failed"}
        try:
            receipt["underlyings"] = await self.capture_underlyings(
                client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            receipt["underlyings"] = {"error": "capture_failed"}
        total = sum(
            result.get("rows", 0)
            for section in (receipt["kalshi"], receipt["polymarket"])
            if isinstance(section, dict)
            for result in section.values() if isinstance(result, dict))
        if total > 3000:  # design tripwire: >3x the ~191-market estimate
            _LOG.warning(
                "ALERT stock snapshot volume tripwire rows=%d "
                "(>3x the design estimate)", total)
        return receipt
