"""Nightly backup of RivaL's own live records into the private Drive warehouse.

Each completed UTC day of each table becomes one gzipped NDJSON file
(`rival-records__<table>__<YYYY-MM-DD>.ndjson.gz`). These records exist
nowhere else: the live order-book/flow recordings, every exchange candle the
bot saw, the Polymarket prices and contract features it learned from, every
graded forecast and every recorded AI review. Idempotent: a day that
was saved is never rewritten. Read-only on the database.

A day whose upload landed but whose local mark did not (the process
died between the two writes) is reconciled from the stored file
instead of re-exported: see ``_reconcile_existing``.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

_LOG = logging.getLogger(__name__)
ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS = (5, 15, 60)
_BY_ASSET_HORIZON = tuple(("asset=? AND horizon_minutes=?", (a, h))
                          for a in ASSETS for h in HORIZONS)
# (table, time column, scopes). Each scope is an extra indexed filter so a
# day's export never scans a whole large table.
TABLES = (
    ("perp_liquidity_5m", "bucket_start", (("", ()),)),
    # idx_perp_market_candles_observed (interval_minutes, first_observed_at)
    ("perp_market_candles", "first_observed_at", (("interval_minutes=?", (5,)),)),
    # This entry is also the weekly trainer's perp-context export: the
    # factory sweep restores these day files to feed the contract
    # perp_context feature group and to measure the daily track's
    # readiness (research/perp_context_export.py). The table name, the
    # observed_at day column and the file naming are a pinned contract
    # (tests/test_records_backup.py); change them only with the trainer.
    ("perp_market_contexts", "observed_at", (("", ()),)),
    # idx_perp_forward_asset_horizon (asset, horizon_minutes, issued_at)
    ("perp_forward_audit", "issued_at", _BY_ASSET_HORIZON),
    # idx_rival_model_shadow_score (asset, horizon_minutes, family, issued_at)
    ("rival_model_shadow_forecasts", "issued_at", _BY_ASSET_HORIZON),
    ("rival_intelligence_calls", "issued_at", (("", ()),)),
    ("rival_polymarket_observations", "learned_at", (("", ()),)),
    ("rival_polymarket_model_forward", "issued_at", (("", ()),)),
    ("rival_poly_oracle_observations", "observed_at", (("", ()),)),
    ("rival_kalshi_updown", "issued_at", (("", ()),)),
)
SETTLE_DELAY = timedelta(hours=3)  # 60-minute targets settle well inside this
MAX_DAYS_PER_RUN = 3  # gentle on the database: about 70 day-files per day
MAX_BACKFILL_DAYS = 120


def file_name(table: str, day: date) -> str:
    return f"rival-records__{table}__{day.isoformat()}.ndjson.gz"


def _count_gzipped_lines(data: bytes) -> int:
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
        return sum(1 for _ in handle)


class RecordsBackup:
    def __init__(self, store, drive, workdir: Path) -> None:
        self.store = store
        self.drive = drive
        self.workdir = workdir
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS rival_records_backup (
                    table_name TEXT NOT NULL, day TEXT NOT NULL,
                    rows INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    drive_file_id TEXT NOT NULL, saved_at TEXT NOT NULL,
                    PRIMARY KEY (table_name, day))"""
            )
        self._ready = True

    def pending(self, now: datetime) -> list[tuple[str, str, date]]:
        """(table, column, day) still to save, oldest first, bounded."""
        self.initialize()
        last_day = (now - SETTLE_DELAY).date() - timedelta(days=1)
        first_day = last_day - timedelta(days=MAX_BACKFILL_DAYS)
        with self.store.connect() as conn:
            done = {(str(r["table_name"]), str(r["day"])) for r in conn.execute(
                "SELECT table_name, day FROM rival_records_backup WHERE day>=?",
                (first_day.isoformat(),)).fetchall()}
        out = []
        for table, column, _ in TABLES:
            todo = []
            day = last_day
            while day >= first_day and len(todo) < MAX_DAYS_PER_RUN:
                if (table, day.isoformat()) not in done:
                    todo.append((table, column, day))
                day -= timedelta(days=1)
            out += todo  # newest first, so recent days are safe soonest
        return out

    def _write(self, table: str, column: str, day: date, path: Path) -> int:
        """Stream one day to a gzip file, ONE SCOPE at a time.

        Never holds a whole day of a large table in memory (the bot's host
        has a 512 MB limit); each scope's day is read in bounded fetch
        chunks and written as it arrives. The day used to be read as 24
        hour-slices per scope — 288 statements and checkouts for a scoped
        table — whose combined weight put this export on the slow-operation
        ledger whenever the database was busy (41 operations at 5 s+ in one
        10-minute window, Nov 21). One streamed range query per scope reads
        the same rows through the same indexed scopes; the exported line
        set is unchanged (verified line-for-line on a production-scale
        seed), only the grouping of lines inside the file differs.
        """
        start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        scopes = next(s for t, _, s in TABLES if t == table)
        count = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        # Deterministic bytes: no stored file name and a zero mtime in
        # the gzip header, so re-exporting an unchanged day reproduces
        # the stored file exactly and the Drive layer's byte-exact
        # history check can accept the retry.
        with open(path, "wb") as raw, gzip.GzipFile(
                filename="", mode="wb", fileobj=raw, mtime=0) as handle:
            for where, params in scopes:
                extra = f"{where} AND " if where else ""
                with self.store.connect() as conn:
                    cursor = conn.execute(
                        f"SELECT * FROM {table} WHERE {extra}{column}>=? AND {column}<?",
                        (*params, start.isoformat(),
                         (start + timedelta(days=1)).isoformat()),
                    )
                    while True:
                        rows = cursor.fetchmany(2000)
                        if not rows:
                            break
                        for row in rows:
                            handle.write(
                                (json.dumps(dict(row), default=str, sort_keys=True)
                                 + "\n").encode("utf-8"))
                        count += len(rows)
        return count

    def _table_exists(self, table: str) -> bool:
        try:
            with self.store.connect() as conn:
                conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _mark(self, table: str, day: date, rows: int, sha256: str, file_id: str) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_records_backup
                   (table_name,day,rows,sha256,drive_file_id,saved_at)
                   VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (table, day.isoformat(), rows, sha256, file_id,
                 datetime.now(UTC).isoformat()))

    async def _reconcile_existing(self, table: str, day: date,
                                  batch_id: str) -> int | None:
        """Adopt a day file that already reached Drive unmarked.

        The upload and the local mark are two writes in two systems;
        a restart between them leaves a complete backup the loop can
        never see (the day stays pending) and can never re-verify: a
        closed day's rows are still updated in place (settlements
        land late) and the export has no stable row order, so a fresh
        export is not byte-identical to the stored one and the
        immutable-history check refuses it forever (the
        rival_polymarket_model_forward 2026-12-15 day wedged this
        way, scan 73). The stored file IS the backup: download-verify
        it and mark the day with the stored bytes' own sha256, file
        id and row count. Returns the stored row count, or None when
        no stored file exists for the batch.
        """
        import asyncio

        existing = await self.drive.find_history_file(batch_id=batch_id)
        if existing is None:
            return None
        data = await self.drive.read_history_file(existing)
        rows = await asyncio.to_thread(_count_gzipped_lines, data)
        await asyncio.to_thread(
            self._mark, table, day, rows,
            hashlib.sha256(data).hexdigest(), existing.file_id)
        _LOG.info(
            "Records backup reconciled %s %s from the stored Drive "
            "file (%d rows)", table, day, rows)
        return rows

    async def save_day(self, table: str, column: str, day: date) -> int:
        import asyncio

        from parlay_bot.research.publish import _artifact

        batch_id = f"records-{table}-{day.isoformat()}"
        reconciled = await self._reconcile_existing(table, day, batch_id)
        if reconciled is not None:
            return reconciled
        path = self.workdir / file_name(table, day)
        try:
            try:
                rows = await asyncio.to_thread(self._write, table, column, day, path)
            except Exception as exc:
                if self._table_exists(table):
                    # A failed read is NOT an empty day: retry on the next run.
                    raise RuntimeError(f"records read failed for {table} {day}") from exc
                rows = 0  # table never created on this host: genuinely nothing
            if not rows:
                await asyncio.to_thread(self._mark, table, day, 0, "", "")
                return 0
            artifact = _artifact(path, rows)
            stored = await self.drive.ensure_history_file(
                artifact=artifact, batch_id=batch_id,
                mime_type="application/gzip",
            )
            await asyncio.to_thread(self._mark, table, day, rows, artifact.sha256,
                                    stored.file_id)
            return rows
        finally:
            path.unlink(missing_ok=True)

    async def run_once(self, now: datetime | None = None) -> dict:
        import asyncio

        stamp = now or datetime.now(UTC)
        saved, rows, failed = 0, 0, 0
        from parlay_bot.perpetuals import host_memory

        for table, column, day in await asyncio.to_thread(self.pending, stamp):
            if host_memory.snapshot().pressure:
                _LOG.info("Records backup paused: host memory pressure")
                break
            try:
                count = await self.save_day(table, column, day)
                rows += count
                saved += count > 0
            except Exception:  # noqa: BLE001 - retried next run
                failed += 1
                _LOG.warning("Records backup failed for %s %s", table, day)
        if saved or failed:
            _LOG.info("Records backup saved %d day-files (%d rows), %d failed",
                      saved, rows, failed)
        return {"saved": saved, "rows": rows, "failed": failed}
