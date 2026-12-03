"""Hyperliquid perp-context backfill: hourly context rows, May--Jul 2026.

Lands hourly Hyperliquid perpetual context rows (mark, oracle, funding,
open interest) for BTC/ETH/SOL/XRP, 2026-05-01 through 2026-07-31, as a
NEW records family the trainer restores through
``TrainingWarehouse.records``:

    rival-records__perp_market_contexts_backfill_hyperliquid__<YYYY-MM-DD>.ndjson.gz

in the Drive history folder, written via ``ensure_history_file`` (the same
writer the nightly records backup uses, so the ``rival_kind`` /
``rival_sha256`` appProperties the warehouse verifier requires are set).
The table is venue-suffixed on purpose: the Binance backfill's own
readback verifier requires every row of ``perp_market_contexts_backfill``
to be a Binance row, and its May--Jul 2026 day files already exist, so a
second venue cannot share that table's day files. Nothing is written to
the Postgres ``perp_market_contexts`` table, and the live export path is
untouched: every row carries provenance (``source`` / ``backfill=true`` /
``source_ref``) so live as-of / recording-time consumers can exclude the
backfilled span.

Sources (two, joined per row, exactly like the Binance pattern joins its
funding files onto its metrics grid):

- Mark / oracle / open interest: the ironflow
  ``hyperliquid-open-interest`` dataset on Hugging Face (CC BY-NC 4.0),
  one Parquet file per month, hourly, ``coin``-keyed with
  ``market == "<COIN>-PERP"`` and an empty ``dex`` for the main perp.
  Each monthly file is verified against the SHA-256 the Hugging Face
  tree API publishes as the file's LFS oid (fail closed on mismatch).
  Open interest is in BASE units in this dataset (its
  ``open_interest_usd`` sibling column is the quote-denominated one and
  is never substituted for it).
- Funding: the venue's official ``fundingHistory`` info API, fetched in
  the four-day segments ``official_funding_archive`` uses so the
  500-record page cap cannot hide an hour. Funding is applied as a step
  function -- the last settled rate at or before ``observed_at`` --
  the same "last settled" convention as the Binance backfill. No
  funding-interval conversion is performed anywhere.

Coverage honesty: the dataset's newest file is 2026-07 (file list
re-checked against the Hugging Face tree API on 2026-12-02: files run
2023-05 through 2026-07 and nothing later exists). August--October 2026
were withdrawn by the publisher, so the honest gap 2026-08-01 -> present
STAYS OPEN: this module's span ends 2026-07-31 and nothing is
interpolated across the gap.

Null honesty: the dataset carries genuine null mark/oracle hours
(17 hours per asset in 2026-05, 24 per asset in 2026-07, none in
2026-06). Those rows are landed with JSON nulls -- never filled, never
dropped -- and the manifest counts them per asset-month. Open interest
is never null in the span; a null or non-positive OI fails closed.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import gzip
import hashlib
import json
import math
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from parlay_bot.config import Settings
from parlay_bot.research import official_funding_archive as ofa
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.publish import _artifact, _drive
from parlay_bot.research.run_budget import RunBudget, drive_has_room

ASSETS = ("BTC", "ETH", "SOL", "XRP")
TABLE = "perp_market_contexts_backfill_hyperliquid"
SOURCE = "ironflow_hyperliquid_open_interest"
SPAN_START = date(2026, 5, 1)
SPAN_END = date(2026, 7, 31)
MONTHS = ("2026-05", "2026-06", "2026-07")
DATASET_BASE = ("https://huggingface.co/datasets/"
                "ironflow/hyperliquid-open-interest/resolve/main/data")
# SHA-256 of each monthly Parquet, as published by the Hugging Face tree
# API (the file's LFS oid), measured 2026-12-02. A downloaded file that
# does not match its pinned digest fails closed.
EXPECTED_SHA256 = {
    "2026-05": "ace2357114fa5947f1bc34ecef904e00a7bf61b1a3cc0fc42450a688f89d0e60",
    "2026-06": "3be5f12eab4bf3a3e611b16f5bf7f6857f9a9bd1216ba7afc8e60fa6291d5075",
    "2026-07": "da3ffccb4a96159a637320ee7f073db95b92fec4badbaf43947fd2d35b7311f9",
}
MAX_PARQUET = 16_000_000


def month_days(month: str) -> list[date]:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC).date()
    end = (start.replace(year=start.year + 1, month=1) if start.month == 12
           else start.replace(month=start.month + 1))
    return [start + timedelta(days=i) for i in range((end - start).days)]


def month_bounds(month: str) -> tuple[datetime, datetime]:
    days = month_days(month)
    start = datetime.combine(days[0], datetime.min.time()).replace(tzinfo=UTC)
    return start, start + timedelta(days=len(days))


def _price(value: object) -> float | None:
    """A dataset price: null stays null; a present price must be sane."""
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise HistoryImportError("dataset price non-finite/non-positive")
    return number


def parse_dataset_rows(records: list[dict], *, month: str) -> dict[
        str, dict[datetime, tuple[float | None, float | None, float]]]:
    """Dataset records -> {asset: {hour: (mark, oracle, open_interest)}}.

    Only the main perp qualifies: ``coin`` in ASSETS, ``market`` exactly
    ``"<COIN>-PERP"`` and an empty ``dex``. The hourly grid must be
    complete for every asset (measured: 744 / 720 / 744 rows for
    2026-05 / 2026-06 / 2026-07) -- a short or duplicated grid fails
    closed rather than landing a silently partial month.
    """
    start, end = month_bounds(month)
    expected_hours = int((end - start) / timedelta(hours=1))
    out: dict[str, dict[datetime, tuple]] = {asset: {} for asset in ASSETS}
    for record in records:
        coin = record.get("coin")
        if coin not in ASSETS:
            continue
        if record.get("market") != f"{coin}-PERP" or record.get("dex") not in ("", None):
            continue
        when = record.get("timestamp")
        if not isinstance(when, datetime):
            raise HistoryImportError("dataset timestamp is not a datetime")
        when = when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)
        if not start <= when < end or when.minute or when.second or when.microsecond:
            raise HistoryImportError("dataset timestamp off-grid/outside month")
        if when in out[coin]:
            raise HistoryImportError("dataset duplicate hour")
        oi = record.get("open_interest")
        if oi is None or not math.isfinite(float(oi)) or float(oi) <= 0:
            raise HistoryImportError("dataset open interest null/invalid")
        out[coin][when] = (_price(record.get("mark_price")),
                           _price(record.get("oracle_price")), float(oi))
    for asset in ASSETS:
        if len(out[asset]) != expected_hours:
            raise HistoryImportError(
                f"dataset grid incomplete for {asset} {month}: "
                f"{len(out[asset])} of {expected_hours} hours")
    return out


def read_dataset_parquet(raw: bytes, *, month: str) -> dict[
        str, dict[datetime, tuple[float | None, float | None, float]]]:
    """Parse one monthly Parquet file's bytes via duckdb (archive extra)."""
    import duckdb

    with tempfile.NamedTemporaryFile(suffix=".parquet") as handle:
        handle.write(raw)
        handle.flush()
        # Epoch seconds, not a tz-aware timestamp object: duckdb needs an
        # optional tz library to hand those back, and the dataset's
        # timestamps are UTC by schema, so epoch is exact and unambiguous.
        rows = duckdb.sql(
            "SELECT CAST(epoch(timestamp) AS BIGINT) AS ts_epoch,"
            " market, coin, dex, mark_price, oracle_price, open_interest"
            " FROM read_parquet(?)"
            " WHERE coin IN ('BTC', 'ETH', 'SOL', 'XRP')",
            params=[handle.name]).fetchall()
    records = [{"timestamp": datetime.fromtimestamp(r[0], tz=UTC),
                "market": r[1], "coin": r[2], "dex": r[3],
                "mark_price": r[4], "oracle_price": r[5], "open_interest": r[6]}
               for r in rows]
    return parse_dataset_rows(records, month=month)


def parse_funding_history(raw: bytes, *, asset: str, start: datetime,
                          end: datetime) -> list[tuple[datetime, float]]:
    """One fundingHistory page -> sorted [(hour, rate)].

    The venue stamps each hourly settlement a fraction of a second after
    the hour; the governing hour is the floor. An event that floors to a
    duplicate hour, names another coin, or carries a non-finite rate
    fails closed.
    """
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise HistoryImportError("fundingHistory page is not JSON") from exc
    if not isinstance(payload, list) or len(payload) >= ofa.MAX_RECORDS:
        raise HistoryImportError("fundingHistory page invalid or provider-capped")
    events: dict[datetime, float] = {}
    for row in payload:
        if not isinstance(row, dict) or row.get("coin") != asset:
            raise HistoryImportError("fundingHistory row coin mismatch")
        stamp = row.get("time")
        if type(stamp) is not int or not int(start.timestamp() * 1000) <= stamp < int(
                end.timestamp() * 1000):
            raise HistoryImportError("fundingHistory time outside segment")
        when = datetime.fromtimestamp(stamp / 1000, tz=UTC).replace(
            minute=0, second=0, microsecond=0)
        if when in events:
            raise HistoryImportError("fundingHistory duplicate hour")
        events[when] = ofa._finite_rate(row.get("fundingRate"))
    return sorted(events.items())


async def fetch_funding(client: httpx.AsyncClient, *, asset: str,
                        month: str) -> tuple[list[tuple[datetime, float]], list[dict]]:
    """The month's fundingHistory events via four-day segments."""
    start, end = month_bounds(month)
    events: list[tuple[datetime, float]] = []
    pages = []
    for left, right in ofa.segments(start, end):
        raw, _url = await ofa.fetch_page(
            client, venue="hyperliquid", asset=asset, start=left, end=right)
        ofa.validate_page(raw, venue="hyperliquid", asset=asset,
                          start=left, end=right)
        page = parse_funding_history(raw, asset=asset, start=left, end=right)
        pages.append({"start": left.isoformat(), "end_exclusive": right.isoformat(),
                      "rows": len(page), "sha256": hashlib.sha256(raw).hexdigest()})
        events.extend(page)
        await asyncio.sleep(0.35)
    events.sort()
    if len(events) != len({when for when, _ in events}):
        raise HistoryImportError("fundingHistory duplicate hour across segments")
    return events, pages


def build_rows(*, asset: str, month: str,
               dataset: dict[datetime, tuple[float | None, float | None, float]],
               funding: list[tuple[datetime, float]],
               source_ref: str) -> tuple[list[dict], dict]:
    """Join one asset-month: dataset hours + last-settled funding rate."""
    funding_times = [event[0] for event in funding]
    rows: list[dict] = []
    skipped = {"no_funding_yet": 0}
    null_mark = null_oracle = 0
    for when in sorted(dataset):
        mark, oracle, oi = dataset[when]
        if mark is None:
            null_mark += 1
        if oracle is None:
            null_oracle += 1
        idx = bisect.bisect_right(funding_times, when) - 1
        if idx < 0:
            skipped["no_funding_yet"] += 1
            continue
        rows.append({
            "venue": "hyperliquid",
            "contract": asset,
            "quote": "USDC",
            "observed_at": when.isoformat().replace("+00:00", "+00:00"),
            "mark_price": mark,
            "oracle_price": oracle,
            "funding_rate": funding[idx][1],
            "open_interest_base": oi,
            "source": SOURCE,
            "backfill": True,
            "source_ref": source_ref,
        })
    rows.sort(key=lambda r: r["observed_at"])
    stats = {
        "asset": asset, "month": month, "rows": len(rows), "skipped": skipped,
        "dataset_rows": len(dataset), "funding_rows": len(funding),
        "null_mark_price": null_mark, "null_oracle_price": null_oracle,
        "first_at": rows[0]["observed_at"] if rows else None,
        "last_at": rows[-1]["observed_at"] if rows else None,
    }
    return rows, stats


async def existing_backfill_days(drive) -> dict[str, str]:
    """UTC days whose records file is already landed in the history folder.

    Day files are append-only (a saved day is never rewritten), so
    re-runs skip landed days and convert only the missing ones.
    """
    await drive._verify_folder_boundary()
    folder = drive.folders.history
    prefix = f"rival-records__{TABLE}__"
    q = (f"'{drive._escape_query(folder)}' in parents and trashed = false "
         f"and name contains '{drive._escape_query(prefix)}'")
    days: dict[str, str] = {}
    page = None
    for _ in range(12):
        params = {"q": q, "spaces": "drive", "pageSize": 1000,
                  "fields": "nextPageToken,files(id,name,parents,trashed)"}
        if page:
            params["pageToken"] = page
        response = await drive._client.get(
            f"{drive.DRIVE_URL}/files", params=params,
            headers=await drive._headers())
        if response.status_code != 200:
            raise HistoryImportError("backfill day inventory unavailable")
        doc = response.json()
        for f in doc.get("files") or ():
            name = str(f.get("name") or "")
            if name.startswith(prefix) and name.endswith(".ndjson.gz"):
                days[name[len(prefix):-len(".ndjson.gz")]] = str(f.get("id") or "")
        page = doc.get("nextPageToken")
        if page is None:
            return days
    raise HistoryImportError("backfill day inventory exceeded bounded pages")


async def _fetch_dataset(client: httpx.AsyncClient, month: str) -> bytes:
    """One monthly Parquet, SHA-256 verified against its pinned digest."""
    url = f"{DATASET_BASE}/{month}.parquet"
    if not url.startswith(DATASET_BASE + "/") or "?" in url or "#" in url:
        raise ValueError("untrusted dataset source URL")
    buf = bytearray()
    async with client.stream("GET", url, follow_redirects=True) as resp:
        if resp.status_code != 200:
            raise HistoryImportError(f"dataset archive HTTP {resp.status_code}")
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_PARQUET:
                raise HistoryImportError("dataset file exceeds size cap")
    raw = bytes(buf)
    if hashlib.sha256(raw).hexdigest() != EXPECTED_SHA256[month]:
        raise HistoryImportError(f"dataset SHA-256 mismatch for {month}")
    return raw


async def collect(*, drive, client: httpx.AsyncClient, out_dir: Path,
                  months: tuple[str, ...] = MONTHS,
                  now: datetime | None = None,
                  budget: RunBudget | None = None) -> dict:
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    for month in months:
        if month not in MONTHS:
            raise ValueError("month outside the ordered backfill span")
    out_dir.mkdir(parents=True, exist_ok=True)
    landed_days = await existing_backfill_days(drive)
    manifest: dict = {
        "schema_version": "rival-hyperliquid-context-backfill-v1",
        "venue": "hyperliquid", "source": SOURCE, "table": TABLE,
        "span": {"first_day": SPAN_START.isoformat(), "last_day": SPAN_END.isoformat()},
        "created_at": clock.isoformat(),
        "coverage_note": (
            "the ironflow dataset's newest file is 2026-07 (Hugging Face "
            "tree API re-checked 2026-12-02); 2026-08 onward was withdrawn "
            "by the publisher, so the gap 2026-08-01 -> present stays "
            "open and is never interpolated"),
        "source_original_sha256": {},
        "per_day": {}, "day_files": {}, "asset_months": [],
        "funding_pages": {},
        "days_already_landed": sorted(landed_days),
    }
    for month in months:
        if budget is not None and budget.expired():
            manifest["stopped_reason"] = "time_budget_reached"
            return await _land_manifest(drive, out_dir, manifest)
        raw = await _fetch_dataset(client, month)
        manifest["source_original_sha256"][f"data/{month}.parquet"] = \
            EXPECTED_SHA256[month]
        dataset = await asyncio.to_thread(read_dataset_parquet, raw, month=month)
        by_day: dict[str, list[dict]] = {}
        for asset in ASSETS:
            if budget is not None and budget.expired():
                manifest["stopped_reason"] = "time_budget_reached"
                return await _land_manifest(drive, out_dir, manifest)
            funding, pages = await fetch_funding(client, asset=asset, month=month)
            manifest["funding_pages"][f"{asset}:{month}"] = pages
            source_ref = (f"ironflow:{asset}:{month}:"
                          f"sha{EXPECTED_SHA256[month][:8]}+fundingHistory")
            rows, stats = build_rows(
                asset=asset, month=month, dataset=dataset[asset],
                funding=funding, source_ref=source_ref)
            manifest["asset_months"].append(stats)
            for row in rows:
                by_day.setdefault(row["observed_at"][:10], []).append(row)
        # Land the month's day files only once ALL assets are in, so
        # each day file holds every asset's rows for that UTC day.
        for day_iso, day_rows in sorted(by_day.items()):
            if day_iso in landed_days:
                manifest["per_day"][day_iso] = {
                    "rows": len(day_rows), "sha256": None, "already_landed": True}
                continue
            day_rows.sort(key=lambda r: (r["observed_at"], r["contract"]))
            path = out_dir / f"rival-records__{TABLE}__{day_iso}.ndjson.gz"
            # Deterministic gzip (mtime=0): a re-run must reproduce the
            # stored day file byte-for-byte, or ensure_history_file's
            # batch check rejects it as a checksum mismatch.
            text = "".join(json.dumps(row, sort_keys=True) + "\n"
                           for row in day_rows)
            path.write_bytes(gzip.compress(text.encode(), mtime=0))
            artifact = _artifact(path, len(day_rows))
            stored = await drive.ensure_history_file(
                artifact=artifact,
                batch_id=f"records-{TABLE}-{day_iso}",
                mime_type="application/gzip")
            await drive.verify_downloaded_artifact(
                file_id=stored.file_id, parent_id=drive.folders.history,
                artifact=artifact)
            manifest["per_day"][day_iso] = {
                "rows": len(day_rows), "sha256": artifact.sha256}
            manifest["day_files"][path.name] = artifact.sha256
    manifest["stopped_reason"] = "span_complete"
    return await _land_manifest(drive, out_dir, manifest)


async def _land_manifest(drive, out_dir: Path, manifest: dict) -> dict:
    path = out_dir / "hyperliquid-context-backfill-manifest.json"
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    artifact = _artifact(path, 1)
    saved = await drive.ensure_manifest_file(
        artifact=artifact,
        batch_id="hyperliquid-context-backfill-" + artifact.sha256[:24])
    await drive.verify_downloaded_artifact(
        file_id=saved.file_id, parent_id=drive.folders.manifests, artifact=artifact)
    manifest["manifest_sha256"] = artifact.sha256
    return manifest


async def verify_landed(drive, *, cache: Path) -> dict:
    """Read the landed family back through the trainer's warehouse path.

    Uses ``TrainingWarehouse.records(..., require_sha256=True)`` exactly
    as the sibling merge wiring will, then counts rows per contract and
    month and the null mark/oracle hours landed as nulls. Raises on any
    integrity or shape failure.
    """
    from parlay_bot.research.training_warehouse import TrainingWarehouse

    warehouse = TrainingWarehouse(drive, Path(cache))
    payloads = await warehouse.records(
        TABLE, max_files=400, first_day=SPAN_START, last_day=SPAN_END,
        require_sha256=True)
    per_contract: dict[str, int] = {}
    per_month: dict[str, int] = {}
    nulls = {"mark_price": 0, "oracle_price": 0}
    total = 0
    first_at = last_at = None
    sample: dict | None = None
    for payload in payloads:
        text = gzip.decompress(payload).decode("utf-8")
        for line in text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if (row.get("venue") != "hyperliquid" or row.get("source") != SOURCE
                    or row.get("backfill") is not True
                    or "T" not in str(row.get("observed_at", ""))
                    or not math.isfinite(float(row["funding_rate"]))
                    or not math.isfinite(float(row["open_interest_base"]))
                    or float(row["open_interest_base"]) <= 0):
                raise HistoryImportError("landed backfill row failed shape check")
            for field in nulls:
                if row[field] is None:
                    nulls[field] += 1
                elif not math.isfinite(float(row[field])) or float(row[field]) <= 0:
                    raise HistoryImportError("landed backfill price failed shape check")
            per_contract[row["contract"]] = per_contract.get(row["contract"], 0) + 1
            month = str(row["observed_at"])[:7]
            per_month[month] = per_month.get(month, 0) + 1
            total += 1
            stamp = row["observed_at"]
            first_at = stamp if first_at is None or stamp < first_at else first_at
            last_at = stamp if last_at is None or stamp > last_at else last_at
            if sample is None and row["contract"] == "BTC":
                sample = row
    return {"total_rows": total, "rows_per_contract": per_contract,
            "rows_per_month": per_month, "null_counts": nulls,
            "first_at": first_at, "last_at": last_at, "sample_row": sample,
            "days_returned": len(payloads)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-only", action="store_true",
                        help="read back landed day files via TrainingWarehouse")
    parser.add_argument("--months", default=",".join(MONTHS),
                        help="comma-separated YYYY-MM list inside 2026-05..2026-07")
    parser.add_argument("--time-budget-seconds", type=int, default=0)
    args = parser.parse_args()
    months = tuple(m.strip() for m in args.months.split(",") if m.strip())
    budget = RunBudget(args.time_budget_seconds) if args.time_budget_seconds else None

    async def worker() -> dict:
        drive = _drive(Settings())
        try:
            if args.verify_only:
                return await verify_landed(drive, cache=Path("data/warehouse-cache"))
            if not await drive_has_room(drive):
                raise HistoryImportError("Drive storage guard: account above 90% full")
            async with httpx.AsyncClient(timeout=50, follow_redirects=True) as client:
                return await collect(
                    drive=drive, client=client, out_dir=Path("data/hyperliquid-context"),
                    months=months, budget=budget)
        finally:
            await drive.aclose()

    if args.verify_only:
        print(json.dumps(asyncio.run(worker()), sort_keys=True))
        return 0
    result = asyncio.run(worker())
    per_asset: dict[str, int] = {}
    for stats in result["asset_months"]:
        per_asset[stats["asset"]] = per_asset.get(stats["asset"], 0) + stats["rows"]
    print(json.dumps({
        "rows_per_asset": per_asset,
        "total_rows": sum(per_asset.values()),
        "days_landed": len(result["per_day"]),
        "stopped_reason": result["stopped_reason"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
