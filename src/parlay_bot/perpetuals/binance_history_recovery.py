"""Bounded, restart-safe Binance USDT perpetual history recovery.

The source is Binance Vision (data.binance.vision), the venue's own public
archive: monthly 5m kline zip files for completed months and daily files
for the current month's tail. One archive file per coin per cycle; never
replaces the live collector. Source history is tagged with its ACTUAL
retrieval time. Backfilled bars are never reclassified as contemporaneous
trading predictions.

Binance was excluded from the candle store by a standing design decision;
the owner reversed that decision on 2026-11-30. Vision is the source of
truth for the backfill: unlike the other venues' archive fills, its kline
files carry a real trade-count column, which is stored as-is. The volume
column is base-asset volume, the same convention the Bitget client stores.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import math
import zipfile
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from parlay_bot.perpetuals.history_inventory import six_complete_months_start, six_months_prior
from parlay_bot.perpetuals.history_recovery import (
    _ensure_gap_repair_columns,
    align_forward_month_cursor,
    contiguous_forward_next,
)
from parlay_bot.perpetuals.hyperliquid import MarketBatch, MarketCandle, MarketDataError
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.markets import ASSETS as _ALLOWED

_LOG = logging.getLogger(__name__)
_STEP = timedelta(minutes=5)
_VISION = "https://data.binance.vision/data/futures/um"
# A skipped window is queued for single-bar repair; the largest window this
# module can skip is one full month of 5m bars.
_MAX_GAP_BARS = 31 * 288
# A daily archive file is published after its day closes; a missing file
# whose window ended longer ago than this is a source-absent window, not a
# not-yet-published tail.
_PUBLISH_GRACE = timedelta(hours=48)


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("aware clock required")
    return value.astimezone(UTC)


def _num(value: Any, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        raise MarketDataError("bad historical numeric value")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise MarketDataError("bad historical numeric value") from exc
    if not math.isfinite(number) or number < 0 or positive and number == 0:
        raise MarketDataError("bad historical numeric value")
    return number


def _month_end(month_start: datetime) -> datetime:
    return (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)


def _parse_archive(content: bytes, symbol: str) -> dict[int, tuple[float, float, float, float, float, int]]:
    """Parse one Vision kline zip into {opened_ms: (o, h, l, c, volume, trades)}.

    Fail closed on any malformed row: the archive is venue-generated, so a
    bad row means a corrupt download, not data to salvage. Timestamps are
    milliseconds in the published files; a microsecond-scale value is
    normalised defensively instead of silently misread.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
        members = [name for name in archive.namelist() if name.endswith(".csv")]
        if len(members) != 1 or not members[0].startswith(f"{symbol}-5m-"):
            raise MarketDataError("unexpected Binance Vision archive layout")
        raw = archive.read(members[0]).decode("utf-8")
    except MarketDataError:
        raise
    except (zipfile.BadZipFile, UnicodeDecodeError, KeyError) as exc:
        raise MarketDataError("unreadable Binance Vision archive") from exc
    bars: dict[int, tuple[float, float, float, float, float, int]] = {}
    for row in csv.reader(io.StringIO(raw)):
        if not row or row[0] == "open_time":
            continue  # Header row (present in current files).
        if len(row) < 9:
            raise MarketDataError("short Binance Vision kline row")
        try:
            stamp = int(row[0])
        except ValueError as exc:
            raise MarketDataError("invalid Binance Vision timestamp") from exc
        if stamp > 10**14:  # Microsecond-scale epoch; normalise to ms.
            stamp //= 1000
        if stamp % 300_000:
            raise MarketDataError("unaligned Binance Vision candle")
        op, high, low, close = (
            _num(row[i], positive=True) for i in (1, 2, 3, 4)
        )
        if low > min(op, close) or high < max(op, close):
            raise MarketDataError("invalid Binance Vision OHLC")
        volume = _num(row[5])
        try:
            trades = int(row[8])
        except ValueError as exc:
            raise MarketDataError("invalid Binance Vision trade count") from exc
        if trades < 0 or stamp in bars:
            raise MarketDataError("invalid or duplicate Binance Vision candle")
        bars[stamp] = (op, high, low, close, volume, trades)
    if not bars:
        raise MarketDataError("empty Binance Vision archive")
    return bars


class BinanceHistoryRecovery:
    def __init__(
        self, market: PerpetualMarketStore, *,
        client: httpx.AsyncClient | None = None,
        assets: tuple[str, ...] = _ALLOWED,
    ) -> None:
        if (
            not assets or len(set(assets)) != len(assets)
            or any(x not in _ALLOWED for x in assets)
        ):
            raise ValueError("invalid Binance history recovery configuration")
        self.market = market
        self.store = market.store
        self.assets = assets
        self._client = client or httpx.AsyncClient(
            timeout=30, follow_redirects=False,
        )
        self._owned = client is None
        self._lock = asyncio.Lock()

    def initialize(self) -> None:
        self.market.initialize()
        with self.store.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS perp_history_gap_repair (
                    venue TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    attempted_at TEXT,
                    retry_after TEXT NOT NULL,
                    status TEXT,
                    queued_at TEXT,
                    PRIMARY KEY (venue,asset,opened_at)
                );
                CREATE INDEX IF NOT EXISTS idx_perp_history_gap_due
                    ON perp_history_gap_repair (venue,asset,retry_after,opened_at);
                CREATE TABLE IF NOT EXISTS perp_history_recovery (
                    venue TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    started_from TEXT NOT NULL,
                    next_opened_at TEXT NOT NULL,
                    attempted_at TEXT,
                    inserted_bars INTEGER NOT NULL DEFAULT 0,
                    empty_windows INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    retry_after TEXT,
                    PRIMARY KEY(venue,asset)
                );
                """
            )
            _ensure_gap_repair_columns(conn, self.store.database.backend)

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()

    async def _fetch_archive(self, url: str) -> dict[int, tuple[float, float, float, float, float, int]] | None:
        """Download, checksum-verify and parse one Vision zip; None if absent."""
        try:
            response = await self._client.get(url, follow_redirects=False)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            content = response.content
        except httpx.HTTPError as exc:
            raise MarketDataError("Binance Vision archive read unavailable") from exc
        await self._verify_checksum(url, content)
        symbol = url.rsplit("/", 1)[-1].split("-5m-")[0]
        return _parse_archive(content, symbol)

    async def _verify_checksum(self, url: str, content: bytes) -> None:
        """Verify the published SHA-256 when the .CHECKSUM file is served.

        A served checksum that disagrees fails closed. An absent checksum
        file does not block the fill: the zip's own CRC and the strict row
        validation in _parse_archive still apply.
        """
        try:
            response = await self._client.get(
                f"{url}.CHECKSUM", follow_redirects=False,
            )
            if response.status_code == 404:
                return
            response.raise_for_status()
            fields = response.text.split()
        except httpx.HTTPError as exc:
            _LOG.warning(
                "RivaL Binance Vision checksum unreadable url=%s error=%s",
                url, type(exc).__name__,
            )
            return
        if not fields or hashlib.sha256(content).hexdigest() != fields[0].lower():
            raise MarketDataError("Binance Vision checksum mismatch")

    async def _archive_bars(
        self, symbol: str, cursor: datetime, *, monthly: bool,
    ) -> dict[int, tuple[float, float, float, float, float, int]] | None:
        if monthly:
            period = cursor.strftime("%Y-%m")
            url = f"{_VISION}/monthly/klines/{symbol}/5m/{symbol}-5m-{period}.zip"
        else:
            period = cursor.strftime("%Y-%m-%d")
            url = f"{_VISION}/daily/klines/{symbol}/5m/{symbol}-5m-{period}.zip"
        return await self._fetch_archive(url)

    def _position(self, asset: str, now: datetime) -> dict:
        self.initialize()
        with self.store.connect() as conn:
            existing = conn.execute(
                """SELECT * FROM perp_history_recovery
                   WHERE venue='binance' AND asset=?""",
                (asset,),
            ).fetchone()
            if existing is not None:
                row = align_forward_month_cursor(
                    conn, venue="binance", asset=asset, now=now,
                    row=dict(existing),
                )
                if (
                    row.get("status") == "caught_up"
                    and not row.get("inserted_bars")
                    and (row.get("empty_windows") or 0) > 0
                ):
                    # Vacuous backfill: the old advance-on-empty logic
                    # marched this cursor to caught_up through empty
                    # windows without ever inserting a bar, so the audit
                    # can never fill. Reset to the original seed; empty
                    # pages no longer advance, so a reset row cannot
                    # re-march to a vacuous caught_up, and legitimately
                    # caught-up rows (empty_windows == 0) are untouched.
                    conn.execute(
                        """UPDATE perp_history_recovery SET
                           next_opened_at=started_from, status='progress',
                           retry_after=NULL, empty_windows=0
                           WHERE venue='binance' AND asset=?""",
                        (asset,),
                    )
                    _LOG.warning(
                        "RivaL Binance vacuous backfill reset asset=%s seed=%s",
                        asset, row.get("started_from"),
                    )
                    row = dict(conn.execute(
                        """SELECT * FROM perp_history_recovery
                           WHERE venue='binance' AND asset=?""",
                        (asset,),
                    ).fetchone())
                return row
            initial = six_complete_months_start(now).isoformat()
            conn.execute(
                """INSERT INTO perp_history_recovery
                   (venue,asset,started_from,next_opened_at)
                   VALUES ('binance',?,?,?)
                   ON CONFLICT(venue,asset) DO NOTHING""",
                (asset, initial, initial),
            )
            row = conn.execute(
                """SELECT * FROM perp_history_recovery
                   WHERE venue='binance' AND asset=?""",
                (asset,),
            ).fetchone()
        return dict(row)

    def _advance(
        self, asset: str, *, now: datetime, next_open: datetime | None,
        inserted: int = 0, empty: bool = False,
        status: str = "progress", retry_after: datetime | None = None,
    ) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """UPDATE perp_history_recovery SET
                   next_opened_at=CASE
                     WHEN ? > next_opened_at THEN ?
                     ELSE next_opened_at END,
                   attempted_at=?,inserted_bars=inserted_bars+?,
                   empty_windows=empty_windows+?,status=?,retry_after=?
                   WHERE venue='binance' AND asset=?""",
                (next_open.isoformat() if next_open else None,
                 next_open.isoformat() if next_open else None,
                 now.isoformat(), inserted, int(empty), status,
                 retry_after.isoformat() if retry_after else None, asset),
            )

    def _record_skipped_gap(
        self, asset: str, *, start: datetime, first: datetime, now: datetime,
    ) -> None:
        """Persist each genuinely skipped leading candle without rewinding history."""
        count = int((first - start) / _STEP)
        if not 0 < count <= _MAX_GAP_BARS:
            raise ValueError("invalid bounded historical gap")
        with self.store.connect() as conn:
            for slot in range(count):
                opened = start + slot * _STEP
                conn.execute(
                    """INSERT INTO perp_history_gap_repair
                       (venue,asset,opened_at,retry_after,queued_at)
                       VALUES ('binance',?,?,?,?)
                       ON CONFLICT(venue,asset,opened_at) DO NOTHING""",
                    (asset, opened.isoformat(),
                     (now + timedelta(hours=6)).isoformat(),
                     now.isoformat()),
                )

    def _pending_gaps(self, asset: str, *, now: datetime) -> int:
        """Only gaps within the active six-calendar-month evidence window."""
        floor = six_months_prior(now).isoformat()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS n FROM perp_history_gap_repair
                   WHERE venue='binance' AND asset=? AND opened_at>=?""",
                (asset, floor),
            ).fetchone()
        return int(row["n"])

    def _claim_due_gap(
        self, asset: str, *, now: datetime, end: datetime,
    ) -> datetime | None:
        """Atomically rate-limit exactly one missing five-minute bar per cycle."""
        floor = six_months_prior(now).isoformat()
        with self.store.connect() as conn:
            row = conn.execute(
                """UPDATE perp_history_gap_repair SET
                     attempted_at=?, retry_after=?
                   WHERE venue='binance' AND asset=?
                     AND opened_at=(
                       SELECT opened_at FROM perp_history_gap_repair
                       WHERE venue='binance' AND asset=? AND opened_at>=?
                         AND opened_at<? AND retry_after<=?
                       ORDER BY opened_at LIMIT 1
                     ) AND retry_after<=?
                   RETURNING opened_at""",
                (now.isoformat(), (now + timedelta(hours=6)).isoformat(),
                 asset, asset, floor, end.isoformat(), now.isoformat(),
                 now.isoformat()),
            ).fetchone()
        return _utc(datetime.fromisoformat(str(row["opened_at"]))) if row else None

    def _complete_gap(self, asset: str, opened: datetime) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """DELETE FROM perp_history_gap_repair
                   WHERE venue='binance' AND asset=? AND opened_at=?""",
                (asset, opened.isoformat()),
            )

    async def fetch_asset(
        self, asset: str, *, now: datetime | None = None,
    ) -> int:
        if asset not in self.assets:
            raise ValueError("invalid Binance recovery asset")
        clock = _utc(now or datetime.now(UTC))
        position = await asyncio.to_thread(self._position, asset, clock)
        if position["retry_after"] and _utc(datetime.fromisoformat(
            str(position["retry_after"])
        )) > clock:
            return 0
        cursor = _utc(datetime.fromisoformat(str(position["next_opened_at"])))
        end = clock.replace(minute=clock.minute // 5 * 5,
                            second=0, microsecond=0) - timedelta(hours=4)
        repairing = False
        if cursor >= end:
            gap = await asyncio.to_thread(
                self._claim_due_gap, asset, now=clock, end=end,
            )
            if gap is None:
                pending = await asyncio.to_thread(
                    self._pending_gaps, asset, now=clock,
                )
                await asyncio.to_thread(
                    self._advance, asset, now=clock, next_open=None,
                    status="gaps_pending" if pending else "caught_up",
                )
                return 0
            cursor = gap
            repairing = True
        symbol = f"{asset}USDT"
        month_start = cursor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if repairing:
            until = cursor + _STEP
            monthly_first = False
        elif cursor == month_start and _month_end(month_start) <= end:
            until = _month_end(month_start)
            monthly_first = True
        else:
            day_end = cursor.replace(
                hour=0, minute=0, second=0, microsecond=0,
            ) + timedelta(days=1)
            until = min(day_end, end)
            monthly_first = False
        try:
            bars = await self._archive_bars(symbol, cursor, monthly=monthly_first)
            if bars is None:
                bars = await self._archive_bars(symbol, cursor, monthly=not monthly_first)
            if bars is None:
                if repairing:
                    # A failed gap retry stays in its durable queue. Its
                    # own six-hour deadline was advanced during the claim.
                    await asyncio.to_thread(
                        self._advance, asset, now=clock,
                        next_open=None, status="gaps_pending",
                    )
                    return 0
                if until <= clock - _PUBLISH_GRACE:
                    # The archive had two days to publish this window and
                    # did not: a source-absent window. Queue every bar for
                    # single-bar repair and move on, honestly short.
                    await asyncio.to_thread(
                        self._record_skipped_gap, asset,
                        start=cursor, first=until, now=clock,
                    )
                    await asyncio.to_thread(
                        self._advance, asset, now=clock, next_open=until,
                        status="progress",
                    )
                    _LOG.warning(
                        "RivaL Binance Vision window absent asset=%s "
                        "from=%s to=%s; queued for repair",
                        asset, cursor.isoformat(), until.isoformat(),
                    )
                    return 0
                # The tail file is simply not published yet.
                await asyncio.to_thread(
                    self._advance, asset, now=clock, next_open=None,
                    empty=True, status="upstream_empty",
                    retry_after=clock + timedelta(hours=6),
                )
                _LOG.warning(
                    "RivaL Binance historical recovery unpublished window "
                    "asset=%s from=%s", asset, cursor.isoformat(),
                )
                return 0
            candles = []
            observed = datetime.now(UTC)
            for stamp in sorted(bars):
                opened = datetime.fromtimestamp(stamp / 1000, UTC)
                if not cursor <= opened < until:
                    continue
                op, high, low, close, volume, trades = bars[stamp]
                candles.append(MarketCandle(
                    "binance", symbol, "USDT", 5, opened,
                    opened + _STEP - timedelta(milliseconds=1),
                    observed, op, high, low, close, volume, trades,
                ))
            if not candles:
                if repairing:
                    await asyncio.to_thread(
                        self._advance, asset, now=clock,
                        next_open=None, status="gaps_pending",
                    )
                    return 0
                await asyncio.to_thread(
                    self._advance, asset, now=clock, next_open=None,
                    empty=True, status="upstream_empty",
                    retry_after=clock + timedelta(hours=6),
                )
                _LOG.warning(
                    "RivaL Binance historical recovery empty window asset=%s",
                    asset,
                )
                return 0
            batch = MarketBatch((), tuple(candles), 5, observed)
            result = await asyncio.to_thread(self.market.ingest, batch)
            added = result.inserted_candles
            if repairing:
                if any(candle.opened_at == cursor for candle in candles):
                    await asyncio.to_thread(self._complete_gap, asset, cursor)
                next_open = cursor + _STEP
                await asyncio.to_thread(
                    self._advance, asset, now=clock, next_open=None,
                    inserted=added, status="gap_repair",
                )
            else:
                received = [candle.opened_at for candle in candles]
                next_open = contiguous_forward_next(cursor, until, received)
                if cursor not in received and next_open > cursor:
                    await asyncio.to_thread(
                        self._record_skipped_gap, asset,
                        start=cursor, first=next_open, now=clock,
                    )
                await asyncio.to_thread(
                    self._advance, asset, now=clock, next_open=next_open,
                    inserted=added, status="progress",
                )
            _LOG.info(
                "RivaL Binance historical recovery asset=%s received=%d "
                "inserted=%d through=%s",
                asset, len(candles), added, next_open.date(),
            )
            return added
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            http_error = (
                exc.__cause__
                if isinstance(exc, MarketDataError)
                and isinstance(exc.__cause__, httpx.HTTPStatusError)
                else None
            )
            status_code = http_error.response.status_code if http_error else None
            if status_code in (401, 403, 451):
                reason, pause = "blocked", timedelta(hours=6)
            else:
                reason, pause = "retry", timedelta(minutes=20)
            await asyncio.to_thread(
                self._advance, asset, now=clock, next_open=None,
                status=reason, retry_after=clock + pause,
            )
            _LOG.warning(
                "RivaL Binance historical recovery failed asset=%s reason=%s "
                "error=%s http_status=%s",
                asset, reason, type(exc).__name__, status_code,
            )
            return 0

    async def run_once(self, *, now: datetime | None = None) -> int:
        async with self._lock:
            clock = _utc(now or datetime.now(UTC))
            total = 0
            for asset in self.assets:
                total += await self.fetch_asset(asset, now=clock)
            return total

    def progress(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT venue,asset,started_from,next_opened_at,attempted_at,
                          inserted_bars,empty_windows,status,retry_after
                   FROM perp_history_recovery ORDER BY asset""",
            ).fetchall()
        output = [dict(x) for x in rows]
        for item in output:
            item["pending_gap_bars"] = self._pending_gaps(
                str(item["asset"]), now=datetime.now(UTC),
            )
        return output
