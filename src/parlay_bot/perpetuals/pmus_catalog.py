"""Polymarket US full-catalog price recorder (record-only lane).

Owner approval 2026-12-01: record EVERYTHING else the US venue lists
-- politics, Fed/macro/economics, culture, tech, geopolitics, sports
games and season futures, and any other category -- as a price-history
warehouse so a future method has data to be tested on. RECORD ONLY:
no calls, no issuance, no grading, no gate, no Discord output. The
markets the live PMUS lanes already cover (crypto/oil/gas Up/Down,
weather, crypto price targets) are EXCLUDED by slug: their recorders
already write richer rows for them, and duplicating them here would
double the storage for nothing.

Measured live 2026-12-01 (gateway listing sweep, ``closed=false``):
60,894 open markets -- sports 51,943 / culture 3,137 / politics 2,926
/ crypto 1,404 / macro 527 / climate 291 / geopolitics 244 /
technology 230 / finance 183 / science 9. End-date buckets: <=1d 781,
1-7d 2,853, 7-30d 42,892, 30-365d 13,507, >365d 842. At that size an
undifferentiated cadence is not viable (hourly snapshots of
everything would be ~1.46M rows/day), so snapshots are tiered by
time to the market's end date:

- ends within 24h (or already past end, still open): every 1h
- ends within 7d: every 6h
- ends within 30d: every 24h
- ends later: every 48h

Projected accrual at the measured catalog: ~80k snapshot rows/day.
At ~120 bytes/row on disk (Postgres row + primary-key index) that is
~10 MB/day -- inside the 50 MB/day hard cap the owner set for this
lane. Snapshot rows keep 35 days via ``retention.AGED_TABLES``
(registered in the same change that created the table), so the
steady-state snapshot footprint is ~2.8M rows / ~340 MB. The markets
dimension (one row per market, with its venue-published outcome once
it closes) is permanent, like every other PMUS lane's dimension.

Data source: the gateway listing itself. ``GET /v1/markets`` with
``closed=false`` paginates the whole open catalog (page size 500
measured live) and every row carries its two market sides with their
current prices -- so a snapshot needs NO per-market BBO reads and the
sweep costs ~122 paced listing reads per cycle instead of ~61k book
reads. Prices are the venue's listed side prices (last/mid as the
venue publishes them in the listing), recorded as what they are: the
long side's price and the other side's price, either of which may be
null on a one-sided market (stored NULL, never 0).

Settlement: when a recorded market passes its end date, its detail
(``GET /v1/market/slug/{slug}``) is read back -- bounded per cycle --
and ONLY the venue-published resolution is stored: status
MARKET_STATUS_RESOLVED with the winning side's label taken from the
final side prices (a side priced 1 won; exactly 0.5 on the long side
is the venue's 50-50 split), or MARKET_STATUS_CANCELLED. Nothing is
ever inferred from prices before the venue publishes.

Pacing: listing pages are paced like the Up/Down lane's gateway reads
(0.25 s) and a 429 aborts the sweep gracefully -- pages already
written stay written and the next cycle retries. Every step is
failure-isolated in the bot loop.

Calls-only venue, record-only lane: no order is ever placed and no
other lane reads these tables.
"""
from __future__ import annotations

import asyncio
import logging
import math
import threading
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

_LOG = logging.getLogger(__name__)

PMUS_BASE = "https://gateway.polymarket.us"

# Listing sweep shape (measured live 2026-12-01: limit=500 honoured,
# closed=false filters to open markets only).
CATALOG_PAGE_SIZE = 500
CATALOG_REQUEST_DELAY_SECONDS = 0.25
CATALOG_MAX_429_BACKOFF_SECONDS = 5.0
CATALOG_DEFAULT_429_BACKOFF_SECONDS = 1.0
# Hard per-cycle ceilings: a runaway catalog must degrade the cycle,
# not the database. The snapshot ceiling sits above the projected
# steady-state hourly need (~3.4k) with first-sweep headroom; the
# settlement ceiling bounds detail reads per cycle.
CATALOG_MAX_SNAPSHOTS_PER_CYCLE = 70_000
CATALOG_SETTLEMENT_READS_PER_CYCLE = 100
# Projected accrual at the measured catalog (see module docstring):
# ~80k rows/day, ~10 MB/day -- inside the owner's 50 MB/day cap.
CATALOG_PROJECTED_ROWS_PER_DAY = 80_000

# Snapshot tiers by seconds-to-end (see module docstring).
TIER_NEAR_SECONDS = 24 * 3600
TIER_WEEK_SECONDS = 7 * 24 * 3600
TIER_MONTH_SECONDS = 30 * 24 * 3600
INTERVAL_NEAR_SECONDS = 3600
INTERVAL_WEEK_SECONDS = 6 * 3600
INTERVAL_MONTH_SECONDS = 24 * 3600
INTERVAL_FAR_SECONDS = 48 * 3600

# Tables owned by the live PMUS lanes: slugs found there are already
# recorded (richer) and are excluded from this warehouse.
COVERED_SLUG_TABLES = (
    "rival_pmus_markets",
    "rival_pmus_weather_markets",
    "rival_pmus_target_markets",
)


def snapshot_interval_seconds(end: datetime | None, *,
                              now: datetime) -> int:
    """The snapshot cadence for one market, tiered by time to end.

    A market whose end has passed but which the venue still lists as
    open stays on the near tier: its price is still moving toward the
    published resolution and the outcome read is imminent.
    """
    if end is None:
        return INTERVAL_MONTH_SECONDS
    remaining = (end - now).total_seconds()
    if remaining <= TIER_NEAR_SECONDS:
        return INTERVAL_NEAR_SECONDS
    if remaining <= TIER_WEEK_SECONDS:
        return INTERVAL_WEEK_SECONDS
    if remaining <= TIER_MONTH_SECONDS:
        return INTERVAL_MONTH_SECONDS
    return INTERVAL_FAR_SECONDS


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
    level = _num(value)
    if level is None or not 0.0 <= level <= 1.0:
        return None
    return level


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("pmus catalog snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _is_rate_limited(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) == 429


def _retry_after_seconds(exc: BaseException) -> float | None:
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
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


# ---------------------------------------------------------------------------
# Payload parsing (pure functions; the replay tests drive these directly)
# ---------------------------------------------------------------------------


def _sides(market: dict) -> tuple[dict | None, dict | None]:
    """(long side, other side) from a market's marketSides list."""
    sides = market.get("marketSides")
    if not isinstance(sides, list):
        return None, None
    long_side = None
    other_side = None
    for side in sides:
        if not isinstance(side, dict):
            continue
        if side.get("long") is True and long_side is None:
            long_side = side
        elif side.get("long") is not True and other_side is None:
            other_side = side
    return long_side, other_side


def parse_listing_market(market) -> dict | None:
    """One catalog row from a listing payload market, or None.

    Identity + dimension fields + the two side prices the listing
    itself carries. A market with no id or no slug is not evidence.
    """
    if not isinstance(market, dict):
        return None
    market_id = market.get("id")
    slug = _text(market.get("slug"))
    if market_id is None or slug is None:
        return None
    long_side, other_side = _sides(market)
    return {
        "market_id": str(market_id),
        "slug": slug,
        "category": _text(market.get("category")) or "unknown",
        "question": _text(market.get("question")),
        "market_type": _text(market.get("marketType")),
        "start_date": _text(market.get("startDate")),
        "end_date": _text(market.get("endDate")),
        "fee_coefficient": _num(market.get("feeCoefficient")),
        "status": _text(market.get("status")),
        "long_label": _text(long_side.get("description"))
        if long_side else None,
        "short_label": _text(other_side.get("description"))
        if other_side else None,
        "long_price": _price(long_side.get("price")) if long_side else None,
        "short_price": _price(other_side.get("price"))
        if other_side else None,
    }


def parse_catalog_resolution(detail) -> dict | None:
    """Venue-published resolution from a detail payload, or None.

    Returns {"outcome_label", "outcome_value"} where the value is
    the long side's final price (1.0 / 0.0 / 0.5). Final means the
    status is MARKET_STATUS_RESOLVED and a side is priced at an
    endpoint; the winning side's own label is the outcome (a team
    name on sports markets, Yes/No elsewhere). MARKET_STATUS_
    CANCELLED is recorded as cancelled with the 50-50 value. A
    resolved status without endpoint prices is NOT guessed.
    """
    if not isinstance(detail, dict):
        return None
    market = detail.get("market") \
        if isinstance(detail.get("market"), dict) else detail
    if not isinstance(market, dict):
        return None
    status = str(market.get("status") or "")
    if status == "MARKET_STATUS_CANCELLED":
        return {"outcome_label": "cancelled", "outcome_value": 0.5}
    if status != "MARKET_STATUS_RESOLVED":
        return None
    long_side, other_side = _sides(market)
    if long_side is None:
        return None
    long_price = _price(long_side.get("price"))
    if long_price is None:
        return None
    if long_price >= 0.999:
        return {"outcome_label": _text(long_side.get("description")),
                "outcome_value": 1.0}
    if long_price <= 0.001:
        label = _text(other_side.get("description")) if other_side else None
        return {"outcome_label": label, "outcome_value": 0.0}
    if abs(long_price - 0.5) <= 0.001:
        return {"outcome_label": "50-50", "outcome_value": 0.5}
    return None


# ---------------------------------------------------------------------------
# Storage + capture
# ---------------------------------------------------------------------------

_MARKET_COLUMNS = (
    "slug", "market_id", "category", "question", "market_type",
    "start_date", "end_date", "fee_coefficient", "status",
    "long_label", "short_label", "discovered_at",
)


class PmusCatalogRecorder:
    """Idempotent storage + listing-sweep capture for the warehouse.

    One recorder owns both catalog tables. ``capture`` is the bot
    loop's entry point: one full listing sweep (snapshots written
    only for markets whose tier interval has elapsed), then the
    bounded settlement read-back for markets past their end date.
    """

    def __init__(self, store, *,
                 request_delay_seconds: float =
                 CATALOG_REQUEST_DELAY_SECONDS,
                 max_backoff_seconds: float =
                 CATALOG_MAX_429_BACKOFF_SECONDS,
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
CREATE TABLE IF NOT EXISTS rival_pmus_catalog_markets (
    market_key {auto_id},
    slug TEXT NOT NULL, market_id TEXT NOT NULL,
    category TEXT NOT NULL, question TEXT, market_type TEXT,
    start_date TEXT, end_date TEXT, fee_coefficient DOUBLE PRECISION,
    status TEXT, long_label TEXT, short_label TEXT,
    discovered_at TEXT NOT NULL, last_snapshot_at TEXT,
    outcome_label TEXT, outcome_value DOUBLE PRECISION,
    resolved_at TEXT,
    UNIQUE (slug)
);
CREATE INDEX IF NOT EXISTS idx_pmus_catalog_markets_end
    ON rival_pmus_catalog_markets (end_date);
CREATE INDEX IF NOT EXISTS idx_pmus_catalog_markets_category
    ON rival_pmus_catalog_markets (category);
CREATE TABLE IF NOT EXISTS rival_pmus_catalog_snapshots (
    market_key INTEGER NOT NULL, snapshot_at TEXT NOT NULL,
    long_price DOUBLE PRECISION, short_price DOUBLE PRECISION,
    PRIMARY KEY (market_key, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_pmus_catalog_snapshots_at
    ON rival_pmus_catalog_snapshots (snapshot_at);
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

    # -- covered-lane exclusion ---------------------------------------------

    def covered_slugs(self) -> set[str]:
        """Slugs the live PMUS lanes already record (excluded here).

        A lane table that does not exist yet (fresh store) simply
        contributes no slugs.
        """
        self.initialize()
        covered: set[str] = set()
        with self._lock, self.store.connect() as conn:
            for table in COVERED_SLUG_TABLES:
                try:
                    rows = conn.execute(
                        f"SELECT slug FROM {table}").fetchall()
                except Exception:  # noqa: BLE001 - table not created yet
                    _LOG.debug("pmus catalog covered-slug table %s "
                               "not present yet", table)
                    continue
                covered.update(
                    str(row["slug"]) for row in rows if row["slug"])
        return covered

    # -- writes ---------------------------------------------------------------

    def record_page(self, rows: list[dict], *, now: datetime,
                    covered: set[str]) -> dict:
        """Upsert one listing page; snapshot only due markets.

        Returns {"seen", "new", "snapshots", "covered"} counts for
        the page. The per-cycle snapshot ceiling is enforced by the
        caller through ``snapshots_so_far`` on the receipt it folds.
        """
        self.initialize()
        stamp = _iso(now)
        receipt = {"seen": 0, "new": 0, "snapshots": 0, "covered": 0}
        with self._lock, self.store.connect() as conn:
            for row in rows:
                receipt["seen"] += 1
                if row["slug"] in covered:
                    receipt["covered"] += 1
                    continue
                values = tuple(
                    stamp if column == "discovered_at" else row.get(column)
                    for column in _MARKET_COLUMNS)
                inserted = conn.execute(
                    "INSERT INTO rival_pmus_catalog_markets ("
                    + ", ".join(_MARKET_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _MARKET_COLUMNS)
                    + ") ON CONFLICT (slug) DO NOTHING "
                    "RETURNING market_key", values).fetchall()
                if inserted:
                    receipt["new"] += 1
                found = conn.execute(
                    "SELECT market_key, last_snapshot_at, outcome_value "
                    "FROM rival_pmus_catalog_markets WHERE slug=?",
                    (row["slug"],)).fetchone()
                if found is None:
                    continue
                key = int(found["market_key"])
                last_raw = found["last_snapshot_at"]
                interval = snapshot_interval_seconds(
                    _parse_time(row.get("end_date")), now=now)
                last = _parse_time(last_raw)
                if last is not None \
                        and (now - last).total_seconds() < interval:
                    continue
                if found["outcome_value"] is not None:
                    continue  # resolved: the price history is final
                landed = conn.execute(
                    "INSERT INTO rival_pmus_catalog_snapshots "
                    "(market_key, snapshot_at, long_price, short_price) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING "
                    "RETURNING market_key",
                    (key, stamp, row.get("long_price"),
                     row.get("short_price"))).fetchall()
                if landed:
                    receipt["snapshots"] += 1
                    conn.execute(
                        "UPDATE rival_pmus_catalog_markets SET "
                        "last_snapshot_at=?, status=?, end_date=? "
                        "WHERE market_key=?",
                        (stamp, row.get("status"), row.get("end_date"),
                         key))
        return receipt

    def due_settlements(self, *, now: datetime,
                        limit: int =
                        CATALOG_SETTLEMENT_READS_PER_CYCLE) -> list[dict]:
        """Recorded markets past end date with no outcome stored yet."""
        self.initialize()
        with self._lock, self.store.connect() as conn:
            rows = conn.execute(
                "SELECT market_key, slug, end_date FROM "
                "rival_pmus_catalog_markets WHERE outcome_value IS NULL "
                "AND end_date IS NOT NULL ORDER BY end_date ASC "
                "LIMIT 2000").fetchall()
        due: list[dict] = []
        for row in rows:
            end = _parse_time(row["end_date"])
            if end is not None and end <= now:
                due.append({"market_key": int(row["market_key"]),
                            "slug": row["slug"]})
            if len(due) >= limit:
                break
        return due

    def record_resolution(self, market_key: int, resolution: dict, *,
                          now: datetime) -> bool:
        self.initialize()
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "UPDATE rival_pmus_catalog_markets SET outcome_label=?, "
                "outcome_value=?, resolved_at=?, "
                "status='MARKET_STATUS_RESOLVED' WHERE market_key=? "
                "AND outcome_value IS NULL RETURNING market_key",
                (resolution.get("outcome_label"),
                 resolution.get("outcome_value"), _iso(now), market_key)
                ).fetchall()
        return bool(landed)

    # -- reads (tests / verification) ------------------------------------------

    def markets(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_catalog_markets "
                "ORDER BY market_key")]

    def snapshots(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM rival_pmus_catalog_snapshots "
                "ORDER BY snapshot_at, market_key")]

    def category_counts(self) -> dict[str, int]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM "
                "rival_pmus_catalog_markets GROUP BY category").fetchall()
        return {str(row["category"]): int(row["n"]) for row in rows}

    # -- venue reads --------------------------------------------------------------

    async def _pace(self, requests_done: int) -> None:
        if requests_done > 0 and self._request_delay_seconds > 0:
            await self._sleep(self._request_delay_seconds)

    async def _note_rate_limited(self, exc: BaseException) -> None:
        backoff = _retry_after_seconds(exc)
        if backoff is None:
            backoff = CATALOG_DEFAULT_429_BACKOFF_SECONDS
        backoff = min(backoff, self._max_backoff_seconds)
        _LOG.warning("pmus catalog gateway 429: backing off %.2fs, "
                     "ending this sweep; written pages stay written",
                     backoff)
        if backoff > 0:
            await self._sleep(backoff)

    async def _listing_page(self, client: httpx.AsyncClient, *,
                            offset: int) -> list[dict]:
        response = await client.get(
            PMUS_BASE + "/v1/markets",
            params={"limit": CATALOG_PAGE_SIZE, "offset": offset,
                    "closed": "false"})
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return []
        rows = []
        for market in payload.get("markets") or []:
            row = parse_listing_market(market)
            if row is not None:
                rows.append(row)
        return rows

    async def _detail(self, client: httpx.AsyncClient,
                      slug: str) -> dict | None:
        response = await client.get(
            PMUS_BASE + f"/v1/market/slug/{quote(slug, safe='')}")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None

    async def sweep(self, client: httpx.AsyncClient, *,
                    now: datetime) -> dict:
        """One full open-catalog sweep with tiered snapshot writes."""
        covered = await asyncio.to_thread(self.covered_slugs)
        receipt: dict = {"seen": 0, "new": 0, "snapshots": 0,
                         "covered": 0, "pages": 0}
        offset = 0
        requests = 0
        while True:
            await self._pace(requests)
            requests += 1
            try:
                rows = await self._listing_page(client, offset=offset)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - sweep degrades
                if _is_rate_limited(exc):
                    await self._note_rate_limited(exc)
                    receipt["throttled"] = True
                else:
                    _LOG.warning("pmus catalog listing failed "
                                 "offset=%s error=%s",
                                 offset, type(exc).__name__)
                    receipt["error"] = "listing_failed"
                break
            if not rows:
                break
            receipt["pages"] += 1
            remaining = CATALOG_MAX_SNAPSHOTS_PER_CYCLE \
                - receipt["snapshots"]
            if remaining <= 0:
                receipt["capped"] = True
                break
            part = await asyncio.to_thread(
                self.record_page, rows, now=now, covered=covered)
            for key in ("seen", "new", "snapshots", "covered"):
                receipt[key] += part[key]
            offset += len(rows)
            if len(rows) < CATALOG_PAGE_SIZE:
                break
        return receipt

    async def settle_cycle(self, client: httpx.AsyncClient, *,
                           now: datetime) -> dict:
        """Bounded venue-published outcome read-back for due markets."""
        due = await asyncio.to_thread(self.due_settlements, now=now)
        receipt = {"due": len(due), "resolved": 0}
        requests = 0
        for item in due:
            await self._pace(requests)
            requests += 1
            try:
                detail = await self._detail(client, item["slug"])
                resolution = parse_catalog_resolution(detail) \
                    if detail else None
                if resolution is None:
                    continue
                if await asyncio.to_thread(
                        self.record_resolution, item["market_key"],
                        resolution, now=now):
                    receipt["resolved"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one market local
                if _is_rate_limited(exc):
                    await self._note_rate_limited(exc)
                    receipt["throttled"] = True
                    break
                _LOG.warning("pmus catalog settlement read failed "
                             "slug=%s error=%s",
                             item["slug"], type(exc).__name__)
        return receipt

    async def capture(self, client: httpx.AsyncClient, *,
                      now: datetime) -> dict:
        """One warehouse cycle: the sweep, then settlement read-back."""
        receipt = await self.sweep(client, now=now)
        try:
            receipt["settlements"] = await self.settle_cycle(
                client, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - settlements stay local
            receipt["settlements"] = {"error": "settle_failed"}
        return receipt


__all__ = [
    "CATALOG_MAX_SNAPSHOTS_PER_CYCLE",
    "CATALOG_PAGE_SIZE",
    "CATALOG_PROJECTED_ROWS_PER_DAY",
    "CATALOG_SETTLEMENT_READS_PER_CYCLE",
    "COVERED_SLUG_TABLES",
    "PMUS_BASE",
    "PmusCatalogRecorder",
    "parse_catalog_resolution",
    "parse_listing_market",
    "snapshot_interval_seconds",
]
