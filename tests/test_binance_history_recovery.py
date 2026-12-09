"""Binance Vision history recovery: checksum-verified archives, durable cursors.

The mock serves generated monthly/daily kline zips exactly as Binance
Vision publishes them (header row, millisecond open_time, real trade
counts) plus their .CHECKSUM files. Whether the live archive honors this
shape is proven by the first live cycle's received/inserted log line and
the in-container fill, not by this test.
"""
from __future__ import annotations

import calendar
import hashlib
import io
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from parlay_bot.perpetuals.binance_history_recovery import BinanceHistoryRecovery
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
HEADER = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
)


def make_zip(symbol: str, period: str, start: datetime, bars: int, *,
             corrupt_row: int | None = None) -> bytes:
    lines = [HEADER]
    start_ms = int(start.timestamp() * 1000)
    for i in range(bars):
        t = start_ms + i * 300_000
        low = "95"
        if corrupt_row is not None and i == corrupt_row:
            low = "103"  # low above close: invalid OHLC, must fail closed.
        lines.append(
            f"{t},100,110,{low},102,1.25,{t + 299_999},127.50,11377,"
            "0.50,63.75,0"
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        # Pin the entry timestamp: writestr() stamps the current time, so
        # two generations of the "same" zip differ across a 2-second
        # boundary and the served checksum then mismatches the served zip.
        info = zipfile.ZipInfo(
            f"{symbol}-5m-{period}.csv", date_time=(2026, 1, 1, 0, 0, 0))
        archive.writestr(info, "\n".join(lines))
    return buffer.getvalue()


def zip_bytes(request: httpx.Request, *, absent: set[str] = frozenset(),
              bad_checksum: bool = False, corrupt_row: int | None = None) -> bytes | None:
    """Rebuild the exact bytes a Vision URL serves, or None for a 404."""
    parts = request.url.path.split("/")
    filename = parts[-1].removesuffix(".CHECKSUM")
    symbol, period = filename.removesuffix(".zip").split("-5m-", 1)
    if period in absent:
        return None
    if "monthly" in parts:
        year, month = (int(x) for x in period.split("-"))
        start = datetime(year, month, 1, tzinfo=UTC)
        bars = calendar.monthrange(year, month)[1] * 288
    else:
        start = datetime.fromisoformat(period).replace(tzinfo=UTC)
        bars = 288
    return make_zip(symbol, period, start, bars, corrupt_row=corrupt_row)


def handler(*, absent: set[str] = frozenset(), bad_checksum: bool = False,
            corrupt_row: int | None = None):
    def reply(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        assert request.url.host == "data.binance.vision"
        payload = zip_bytes(
            request, absent=absent, bad_checksum=bad_checksum,
            corrupt_row=corrupt_row,
        )
        if payload is None:
            return httpx.Response(404)
        if request.url.path.endswith(".CHECKSUM"):
            digest = hashlib.sha256(payload).hexdigest()
            if bad_checksum:
                digest = "0" * 64
            name = request.url.path.rsplit("/", 1)[-1].removesuffix(".CHECKSUM")
            return httpx.Response(200, text=f"{digest}  {name}")
        return httpx.Response(200, content=payload)
    return reply


def make_worker(tmp_path, name: str, reply) -> tuple[BinanceHistoryRecovery, PerpetualMarketStore, SQLiteHotStore, httpx.AsyncClient]:
    store = SQLiteHotStore(tmp_path / name)
    market = PerpetualMarketStore(store)
    raw = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    worker = BinanceHistoryRecovery(market, assets=("BTC",), client=raw)
    return worker, market, store, raw


@pytest.mark.asyncio
async def test_binance_history_recovers_monthly_restart_safe(tmp_path) -> None:
    worker, market, store, raw = make_worker(
        tmp_path, "rival.sqlite", handler(),
    )
    try:
        assert await worker.run_once(now=NOW) == 8_928  # May 2026 monthly.
        first = worker.progress()[0]
        assert first["venue"] == "binance"
        assert first["status"] == "progress"
        assert first["inserted_bars"] == 8_928
        assert first["next_opened_at"].startswith("2026-06-01")
        assert await worker.run_once(now=NOW + timedelta(minutes=5)) == 8_640  # June.
        restarted = BinanceHistoryRecovery(
            market, assets=("BTC",), client=raw,
        )
        assert await restarted.run_once(now=NOW + timedelta(minutes=10)) == 8_928  # July.
        assert restarted.progress()[0]["inserted_bars"] == 26_496
        with store.connect() as conn:
            total = conn.execute(
                """SELECT COUNT(*) AS n FROM perp_market_candles
                   WHERE venue='binance' AND contract='BTCUSDT'""",
            ).fetchone()["n"]
        assert total == 26_496
        saved = market.recent_candles(
            venue="binance", contract="BTCUSDT",
            quote="USDT", interval_minutes=5, count=10,
        )
        assert saved[0]["volume_base"] == pytest.approx(1.25)
        # Vision carries a real trade-count column; it is stored as reported.
        assert saved[0]["trades"] == 11_377
        assert datetime.fromisoformat(saved[0]["first_observed_at"]) > (
            datetime(2026, 5, 1, tzinfo=UTC)
        )
        assert market.recent_candles(
            venue="binance", contract="BTCUSDT",
            quote="USDT", interval_minutes=5, as_of=datetime(2026, 5, 1, tzinfo=UTC),
        ) == []
    finally:
        await raw.aclose()
        store.close()


@pytest.mark.asyncio
async def test_binance_daily_tail_waits_for_unpublished_file(tmp_path) -> None:
    worker, _market, store, raw = make_worker(
        tmp_path, "tail.sqlite", handler(absent={"2026-11-30", "2026-11"}),
    )
    try:
        assert await worker.run_once(now=NOW) == 8_928  # Creates the row at the floor.
        with store.connect() as conn:
            conn.execute(
                """UPDATE perp_history_recovery SET next_opened_at=?
                   WHERE venue='binance' AND asset='BTC'""",
                (datetime(2026, 11, 28, tzinfo=UTC).isoformat(),),
            )
        assert await worker.run_once(now=NOW) == 288  # Daily 2026-11-28.
        assert await worker.run_once(now=NOW) == 288  # Daily 2026-11-29.
        # The 2026-11-30 daily file is not published yet and the November
        # monthly does not exist: wait without advancing or inventing bars.
        assert await worker.run_once(now=NOW) == 0
        row = worker.progress()[0]
        assert row["status"] == "upstream_empty"
        assert row["next_opened_at"].startswith("2026-11-30")
        assert row["inserted_bars"] == 8_928 + 576
    finally:
        await raw.aclose()
        store.close()


@pytest.mark.asyncio
async def test_binance_checksum_mismatch_fails_closed(tmp_path) -> None:
    worker, _market, store, raw = make_worker(
        tmp_path, "checksum.sqlite", handler(bad_checksum=True),
    )
    try:
        assert await worker.run_once(now=NOW) == 0
        row = worker.progress()[0]
        assert row["status"] == "retry"
        assert row["next_opened_at"] == row["started_from"]
        assert row["inserted_bars"] == 0
    finally:
        await raw.aclose()
        store.close()


@pytest.mark.asyncio
async def test_binance_invalid_row_fails_closed(tmp_path) -> None:
    worker, _market, store, raw = make_worker(
        tmp_path, "invalid.sqlite", handler(corrupt_row=10),
    )
    try:
        assert await worker.run_once(now=NOW) == 0
        row = worker.progress()[0]
        assert row["next_opened_at"] == row["started_from"]
        assert row["inserted_bars"] == 0
    finally:
        await raw.aclose()
        store.close()
