"""Perp-context export: how ``perp_market_contexts`` reaches the trainer.

The bot's Postgres is unreachable from the weekly GitHub Actions job,
so the contract-v2/v3 ``perp_context`` feature group (pc_funding,
pc_funding_chg_24h, pc_funding_xdisp, pc_basis, pc_oi_chg_24h) was
defined-but-unfed: the sweep always built its v3 frames with
``contexts=None``, and the census never carried a perp_context section,
so the daily track's readiness gate (``daily_track_ready``) could never
read true in the weekly path. This module is the bridge, and it
deliberately reuses the export that already exists instead of adding a
second one:

THE EXPORT (bot side, already running): the nightly records backup
(``perpetuals/records_backup.py``, driven by the bot's records loop)
writes each completed UTC day of ``perp_market_contexts`` as one
gzipped NDJSON file ``rival-records__perp_market_contexts__<day>.ndjson.gz``
in the Drive history folder (``ensure_history_file``, batch
``records-perp_market_contexts-<day>``). A saved day is never rewritten,
so the Drive estate is append-only and accumulates the full history
even though the live table folds raw rows into hourly aggregates after
35 days. Cadence is daily (completed days only), which is all a weekly
trainer needs. Size (measured live 2026-12-01): contexts are written
once per 5-minute collection cycle per venue/contract -- ~1.2k
rows/day from hyperliquid alone (2026-10-28 through 2026-11-29) and
~5k rows/day across all four context-writing venues (bitget, deribit,
kucoin, hyperliquid) since 2026-11-30, ~200 B/row as JSON: ~1 MB/day
raw, a few hundred KB gzipped, so a 400-day restore window stays far
below the warehouse byte budgets.

THE RESTORE (trainer side): ``restore_contexts`` reads those day files
back through ``TrainingWarehouse.records`` (integrity-verified against
the Drive listing, the same path recorded candles use) and
``parse_context_payloads`` normalizes them into the raw-row shape
``archive_features_v2._context_frame`` consumes. Point-in-time
discipline lives in the v2/v3 builder's backward asof join; nothing
here imputes or backfills: no context exists before collection began
(2026-10-28 for hyperliquid, 2026-11-30 for bitget/deribit/kucoin)
and none is fabricated for earlier bars (they read NaN).

FUNDING INTERVALS -- NAMED ABSENCE: ``perp_market_contexts`` stores no
funding-interval column and the venue collectors do not record one.
The single interval documented in the codebase is Deribit's: its
collector stores the ticker's ``funding_8h`` field, i.e. the rate per
8h interval (see ``perpetuals/additional_venues.py``). For every other
venue the stored ``funding_rate`` is the venue's published per-interval
rate with the interval unrecorded, so cross-venue funding comparisons
(the v2 group's cross-venue mean/std, and the daily track's funding
features) compare per-interval rates as published, NOT
interval-normalized rates. ``FUNDING_INTERVAL_HOURS`` carries only what
the code itself documents; extending it requires collector evidence,
not convention.
"""

from __future__ import annotations

import gzip
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

TABLE = "perp_market_contexts"
BACKFILL_TABLE = "perp_market_contexts_backfill"
# The Hyperliquid segment landed in its own table (same Drive history
# folder, naming, row shape and provenance): the shared table's day
# files are Binance-only by the Binance importer's verify, and its May--
# Jul filenames were already occupied. See hyperliquid_context_backfill.
HYPERLIQUID_BACKFILL_TABLE = "perp_market_contexts_backfill_hyperliquid"
EXPORT_COLUMNS = (
    "venue", "contract", "quote", "observed_at",
    "mark_price", "oracle_price", "funding_rate", "open_interest_base",
)
# Only Deribit's interval is documented by its collector (funding_8h).
# Every other venue's interval is unrecorded -- see the module docstring.
FUNDING_INTERVAL_HOURS: dict[str, int] = {"deribit": 8}
FUNDING_INTERVAL_NOTE = (
    "funding intervals are not stored in perp_market_contexts; only "
    "deribit's stored rate is documented in its collector as the 8h "
    "rate. Other venues' funding_rate values are per-interval rates as "
    "published, with the interval unrecorded -- cross-venue funding "
    "comparisons are not interval-normalized."
)
# Restore window: bounded by TrainingWarehouse.records' 400-file cap.
# Readiness needs only 28 days; the window keeps over a year of the
# estate visible to the census and the asof join.
RESTORE_DAYS = 400


def parse_context_payloads(payloads: list[bytes]) -> list[dict]:
    """Normalize records-backup day payloads into raw context rows.

    Each payload is one ``rival-records__perp_market_contexts__<day>``
    gzipped NDJSON file (one JSON object per stored row, written by
    ``records_backup`` from ``SELECT *``). Rows are validated against
    the table's shape, deduplicated on the table primary key
    (venue, contract, quote, observed_at) -- a day file is never
    rewritten, so a duplicate key with different values is corruption
    and raises -- and returned oldest first in the exact shape
    ``archive_features_v2._context_frame`` consumes.
    """
    rows: dict[tuple, dict] = {}
    for payload in payloads:
        text = gzip.decompress(payload).decode("utf-8")
        for line in text.splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            if not isinstance(raw, dict):
                raise TypeError("perp context export row is not an object")
            row = _normalize_row(raw)
            key = (row["venue"], row["contract"], row["quote"], row["observed_at"])
            if key in rows and rows[key] != row:
                raise ValueError("conflicting perp context export rows for one key")
            rows[key] = row
    return [rows[key] for key in sorted(rows, key=lambda k: (k[3], k[0], k[1]))]


def parse_backfill_payloads(payloads: list[bytes], *,
                            allow_null_prices: bool = False) -> list[dict]:
    """Normalize backfill day payloads into raw context rows.

    Same shape and duplicate discipline as ``parse_context_payloads``,
    plus provenance: every row must carry ``source``, ``backfill=true``
    and ``source_ref`` (as landed by ``binance_context_backfill``), and
    those labels are preserved on the returned rows so consumers can
    exclude backfilled rows end-to-end (as-of / census logic). A row
    missing or mislabeling provenance fails closed.

    ``allow_null_prices`` is scoped to the Hyperliquid segment: its
    source legitimately records null mark/oracle on hours where OI
    exists (landed as nulls, never interpolated), so those two fields
    may be null there and normalize to None (the frame builder reads
    them as NaN). Funding and open interest stay mandatory and finite
    in every segment, and the default keeps every other segment
    fail-closed on null prices.
    """
    rows: dict[tuple, dict] = {}
    for payload in payloads:
        text = gzip.decompress(payload).decode("utf-8")
        for line in text.splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            if not isinstance(raw, dict):
                raise TypeError("perp context backfill row is not an object")
            row = _normalize_row(raw, backfill=True,
                                 allow_null_prices=allow_null_prices)
            key = (row["venue"], row["contract"], row["quote"], row["observed_at"])
            if key in rows and rows[key] != row:
                raise ValueError("conflicting perp context backfill rows for one key")
            rows[key] = row
    return [rows[key] for key in sorted(rows, key=lambda k: (k[3], k[0], k[1]))]


def merge_context_rows(live_rows: list[dict],
                       backfill_rows: list[dict]) -> list[dict]:
    """Merge live and backfilled context rows; LIVE rows win per key.

    Key is the table primary key (venue, contract, quote, observed_at).
    A backfilled row never overwrites or displaces a live-recorded row
    for the same key. Backfilled rows must keep their provenance labels
    (``backfill=true`` plus source/source_ref); an unlabeled row passed
    as backfill, or a backfill-labeled row passed as live, fails closed.
    Returns rows oldest first, in the shape ``_context_frame`` consumes.
    """
    merged: dict[tuple, dict] = {}
    for row in backfill_rows:
        if row.get("backfill") is not True or not row.get("source") \
                or not row.get("source_ref"):
            raise ValueError("backfill row passed to merge lacks provenance labels")
        key = (row["venue"], row["contract"], row["quote"], row["observed_at"])
        if key in merged and merged[key] != row:
            raise ValueError("conflicting backfill rows for one key in merge")
        merged[key] = row
    for row in live_rows:
        if row.get("backfill") is True:
            raise ValueError("backfill-labeled row passed as live in merge")
        key = (row["venue"], row["contract"], row["quote"], row["observed_at"])
        if key in merged and merged[key].get("backfill") is not True \
                and merged[key] != row:
            raise ValueError("conflicting live rows for one key in merge")
        merged[key] = row  # live wins over any backfilled row for this key
    return [merged[key] for key in sorted(merged, key=lambda k: (k[3], k[0], k[1]))]


def _normalize_row(raw: dict, *, backfill: bool = False,
                   allow_null_prices: bool = False) -> dict:
    def _price(value):
        # Null prices are tolerated only where the caller scoped them
        # (the Hyperliquid segment); everywhere else float(None) raises
        # TypeError and is converted below, exactly as before.
        if value is None and allow_null_prices:
            return None
        return float(value)

    try:
        row = {
            "venue": str(raw["venue"]),
            "contract": str(raw["contract"]),
            "quote": str(raw["quote"]),
            "observed_at": str(raw["observed_at"]),
            "mark_price": _price(raw["mark_price"]),
            "oracle_price": _price(raw["oracle_price"]),
            "funding_rate": float(raw["funding_rate"]),
            "open_interest_base": float(raw["open_interest_base"]),
        }
        if backfill:
            if raw.get("backfill") is not True:
                raise ValueError("backfill row is not labeled backfill=true")
            source = str(raw["source"])
            source_ref = str(raw["source_ref"])
            if not source or not source_ref:
                raise ValueError("backfill row has empty provenance")
            row["source"] = source
            row["backfill"] = True
            row["source_ref"] = source_ref
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and "backfill" in str(exc):
            raise
        raise ValueError("perp context export row lacks the table shape") from exc
    if not row["venue"] or not row["contract"] or not row["quote"]:
        raise ValueError("perp context export row has an empty identity field")
    if "T" not in row["observed_at"]:
        raise ValueError("perp context export row has a malformed observed_at")
    if not all(math.isfinite(row[k]) for k in
               ("mark_price", "oracle_price", "funding_rate",
                "open_interest_base") if row[k] is not None):
        raise ValueError("perp context export row has a non-finite value")
    if (row["mark_price"] is not None and row["mark_price"] <= 0) or \
            (row["oracle_price"] is not None and row["oracle_price"] <= 0):
        raise ValueError("perp context export row has a non-positive price")
    return row


def asset_of_contract(contract: str) -> str | None:
    """Asset for a context contract, or None when it is not one of ours.

    Same prefix convention as ``funding_daily._asset_of``, plus the one
    naming exception the prefix rule misses: KuCoin names its BTC
    perpetual XBTUSDTM, so XBT-prefixed contracts are BTC.
    """
    name = str(contract).upper()
    if name.startswith("XBT"):
        return "BTC"
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        if name.startswith(asset):
            return asset
    return None


def contexts_for_asset(rows: list[dict], asset: str) -> list[dict]:
    """The rows one asset's frame build consumes (all venues, oldest first)."""
    return [row for row in rows if asset_of_contract(row["contract"]) == asset]


def context_history_from_rows(rows: list[dict]) -> dict:
    """``market_store.context_history``-shaped depth summary, from export rows.

    Distinct UTC days are counted from ``observed_at`` exactly as the
    store-side summary counts them (``substr(observed_at,1,10)``), so
    the census verdict computed from the export matches the verdict the
    bot-side history would give on the same rows.
    """
    venues: dict[str, dict] = {}
    for row in rows:
        entry = venues.setdefault(str(row["venue"]), {
            "days_set": set(), "first_at": str(row["observed_at"]),
            "last_at": str(row["observed_at"]), "rows": 0,
        })
        entry["days_set"].add(str(row["observed_at"])[:10])
        entry["first_at"] = min(entry["first_at"], str(row["observed_at"]))
        entry["last_at"] = max(entry["last_at"], str(row["observed_at"]))
        entry["rows"] += 1
    summary = {
        venue: {"days": len(e["days_set"]), "first_at": e["first_at"],
                "last_at": e["last_at"], "rows": e["rows"]}
        for venue, e in sorted(venues.items())
    }
    return {
        "venues": summary,
        "venues_with_28_days": sum(1 for v in summary.values() if v["days"] >= 28),
        "max_days": max((v["days"] for v in summary.values()), default=0),
    }


def census_section(rows: list[dict], *, coverage: dict | None = None) -> dict:
    """The census ``perp_context`` section, measured from the export.

    The verdict math is ``funding_daily.context_readiness`` via
    ``drive_source_census.perp_context_history_section`` -- the same
    function the sweep's skip log names -- fed with the history the
    restored export rows measure. Until the estate matures the section
    reads ``daily_track_ready: False`` with the real per-venue day
    counts visible; nothing here is hard-coded.
    """
    from parlay_bot.research.drive_source_census import (
        perp_context_history_section,
    )

    # Readiness is a LIVE-track verdict: backfilled days must never make
    # a live track look ready/complete, so the history feeding the
    # verdict counts live-recorded rows only. Backfilled rows are
    # reported separately, never folded into the day counts.
    live_rows = [r for r in rows if r.get("backfill") is not True]
    backfill_rows = [r for r in rows if r.get("backfill") is True]
    section = perp_context_history_section(context_history_from_rows(live_rows))
    section["source"] = "records_backup_export"
    section["funding_interval_hours"] = dict(FUNDING_INTERVAL_HOURS)
    section["funding_interval_note"] = FUNDING_INTERVAL_NOTE
    section["backfill_rows"] = len(backfill_rows)
    section["backfill_days"] = len({str(r["observed_at"])[:10]
                                     for r in backfill_rows})
    section["backfill_excluded_from_readiness"] = True
    if coverage is not None:
        section["export_coverage"] = coverage
    return section


async def restore_contexts(drive, *, cache: Path,
                           days: int = RESTORE_DAYS) -> tuple[list[dict], dict]:
    """Restore the perp-context export from Drive, integrity-verified.

    Returns (rows, coverage): every context row in the most recent
    ``days`` UTC days of day files, oldest first, plus the warehouse's
    coverage record (days found/returned) extended with the restored
    day range. Raises on any integrity failure -- the caller decides
    whether a failed restore degrades the run to contexts=None.
    """
    from parlay_bot.research.training_warehouse import TrainingWarehouse

    if not 28 <= days <= 400:
        raise ValueError("perp context restore window must be 28..400 days")
    warehouse = TrainingWarehouse(drive, Path(cache))
    last_day = datetime.now(UTC).date()
    first_day = last_day - timedelta(days=days - 1)
    payloads = await warehouse.records(
        TABLE, max_files=400, first_day=first_day, last_day=last_day,
        require_sha256=True)
    rows = parse_context_payloads(payloads)
    coverage = dict(warehouse.stats.get(f"records_{TABLE}_coverage") or {})
    receipts = warehouse.record_provenance.get(TABLE) or []
    coverage["days_restored"] = len(receipts)
    coverage["rows"] = len(rows)
    coverage["first_day"] = receipts[0]["day"] if receipts else None
    coverage["last_day"] = receipts[-1]["day"] if receipts else None
    return rows, coverage


async def _restore_backfill_table(drive, *, cache: Path, days: int,
                                  table: str,
                                  allow_null_prices: bool = False
                                  ) -> tuple[list[dict], dict]:
    """Restore one landed backfill segment table, integrity-verified.

    Shared by every segment restore: day files come back through the
    same warehouse path as the live export, every returned row keeps
    its provenance labels (source / backfill=true / source_ref), and
    any integrity or provenance failure raises. Callers merge the
    result with live rows via ``merge_context_rows`` (live wins) and
    must not feed it to the live daily-track readiness verdict (see
    ``census_section``).
    """
    from parlay_bot.research.training_warehouse import TrainingWarehouse

    if not 28 <= days <= 400:
        raise ValueError("perp context restore window must be 28..400 days")
    warehouse = TrainingWarehouse(drive, Path(cache))
    last_day = datetime.now(UTC).date()
    first_day = last_day - timedelta(days=days - 1)
    payloads = await warehouse.records(
        table, max_files=400, first_day=first_day, last_day=last_day,
        require_sha256=True)
    rows = parse_backfill_payloads(payloads,
                                   allow_null_prices=allow_null_prices)
    coverage = dict(warehouse.stats.get(f"records_{table}_coverage") or {})
    receipts = warehouse.record_provenance.get(table) or []
    coverage["table"] = table
    coverage["days_restored"] = len(receipts)
    coverage["rows"] = len(rows)
    coverage["first_day"] = receipts[0]["day"] if receipts else None
    coverage["last_day"] = receipts[-1]["day"] if receipts else None
    coverage["backfill"] = True
    return rows, coverage


async def restore_context_backfill(drive, *, cache: Path,
                                   days: int = RESTORE_DAYS) -> tuple[list[dict], dict]:
    """Restore the landed Binance-segment backfill family.

    Reads ``perp_market_contexts_backfill`` day files; see
    ``_restore_backfill_table`` for the shared discipline.
    """
    return await _restore_backfill_table(
        drive, cache=cache, days=days, table=BACKFILL_TABLE)


async def restore_context_backfill_hyperliquid(
        drive, *, cache: Path,
        days: int = RESTORE_DAYS) -> tuple[list[dict], dict]:
    """Restore the landed Hyperliquid-segment backfill table.

    Reads ``perp_market_contexts_backfill_hyperliquid`` day files
    under the same discipline as the Binance segment (integrity-
    verified warehouse path, fail-closed provenance, live wins at
    merge, excluded from the readiness verdict). The one scoped
    difference: the segment's source legitimately records null
    mark/oracle on hours where OI exists, so null prices are
    tolerated here and only here (see ``parse_backfill_payloads``).
    """
    return await _restore_backfill_table(
        drive, cache=cache, days=days, table=HYPERLIQUID_BACKFILL_TABLE,
        allow_null_prices=True)
