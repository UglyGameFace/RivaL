"""Binance perp-context backfill: complete context rows from Vision archives.

Lands complete Binance USD-M perpetual context rows (mark, index/oracle,
funding, open interest) for BTC/ETH/SOL/XRP, 2026-05-01 through 2026-11-30,
on the metrics files' 5-minute grid, as a NEW records family the trainer
restores through ``TrainingWarehouse.records``:

    rival-records__perp_market_contexts_backfill__<YYYY-MM-DD>.ndjson.gz

in the Drive history folder, written via ``ensure_history_file`` (the same
writer the nightly records backup uses, so the ``rival_kind`` /
``rival_sha256`` appProperties the warehouse verifier requires are set).
Nothing is written to the Postgres ``perp_market_contexts`` table, and the
live export path is untouched: every row carries provenance
(``source="binance_vision"``, ``backfill=true``, ``source_ref``) so live
as-of / recording-time consumers can exclude the backfilled span.

Row construction (leak-safe):
- ``observed_at`` is a metrics 5-minute timestamp.
- ``mark_price`` / ``oracle_price`` are the CLOSE of the 5m
  markPriceKlines / indexPriceKlines bar ENDING at ``observed_at``
  (bar open = ``observed_at`` - 5m), so every value existed at
  ``observed_at``.
- ``funding_rate`` is the last settled rate at or before ``observed_at``
  from the fundingRate files (step function -- the same "last settled"
  convention the v1 trainer's Binance context feed uses). The governing
  settlements' ``funding_interval_hours`` values are recorded per
  asset-month in the run manifest; mixed intervals are reported, never
  silently merged.
- ``open_interest_base`` is the metrics ``sum_open_interest`` at
  ``observed_at``. Units are VERIFIED per file, never assumed:
  ``sum_open_interest_value / price`` must agree with
  ``sum_open_interest`` on sampled rows (the probe measured BTCUSDT
  2026-05-01 at ~95,315 BTC, i.e. base units). A file that disagrees
  fails closed.

Sources are Binance Vision (``data.binance.vision``), the venue's own
public archive. Monthly zips serve mark/index/funding for the whole span
(November 2026 monthly zips were re-measured present on 2026-12-02);
metrics exist only as daily zips. Every zip is verified against the
provider-published ``.CHECKSUM`` SHA-256 before use (fail closed on
mismatch). Metrics originals (zip + checksum + manifest) are preserved
in Drive in the ``binance_oi_metrics`` pattern before conversion; the
mark/index/funding monthly originals are the ones
``binance_auxiliary_backfill`` already archives (this run inventories
that estate and records which originals were already present).
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import csv
import gzip
import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from parlay_bot.config import Settings
from parlay_bot.research import binance_auxiliary_backfill as aux
from parlay_bot.research import binance_oi_metrics as metrics_mod
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.publish import _artifact, _drive
from parlay_bot.research.run_budget import RunBudget, drive_has_room

ASSETS = aux.ASSETS
TABLE = "perp_market_contexts_backfill"
SOURCE = "binance_vision"
SPAN_START = date(2026, 5, 1)
SPAN_END = date(2026, 11, 30)
MONTHS = ("2026-05", "2026-06", "2026-07", "2026-08",
          "2026-09", "2026-10", "2026-11")
STEP = timedelta(minutes=5)
OI_UNIT_TOLERANCE = 0.05  # MEDIAN value/price vs sum_open_interest agreement
# Per-row agreement is noisy: Binance snapshots sum_open_interest_value at
# a slightly different instant than the 5m bar close, so single rows can
# disagree by several percent in fast moves (measured XRPUSDT 2026-08-22:
# median 0.34%, p99 2.8%, max 7.6%). A wrong UNIT disagrees systematically
# -- by ~the price (quote-denominated) or exactly 2x (both-sides sum) --
# so the median over the whole file is the fail-closed statistic.


def month_days(month: str) -> list[date]:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC).date()
    end = (start.replace(year=start.year + 1, month=1) if start.month == 12
           else start.replace(month=start.month + 1))
    return [start + timedelta(days=i) for i in range((end - start).days)]


def _zip_csv(raw: bytes, *, expected_name: str) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            files = archive.infolist()
            if len(files) != 1 or files[0].filename != expected_name:
                raise HistoryImportError("Binance context ZIP CSV identity invalid")
            return archive.read(files[0])
    except (zipfile.BadZipFile, OSError) as exc:
        raise HistoryImportError("Binance context ZIP invalid") from exc


def parse_kline_closes(csv_bytes: bytes) -> dict[datetime, float]:
    """5m kline CSV -> {bar OPEN time: close}. Header rows are skipped."""
    closes: dict[datetime, float] = {}
    reader = csv.reader(io.TextIOWrapper(io.BytesIO(csv_bytes), encoding="utf-8-sig"))
    for fields in reader:
        if not fields or not fields[0].isascii() or not fields[0].isdigit():
            continue  # header row
        if len(fields) < 5:
            raise HistoryImportError("Binance kline row malformed")
        tick = int(fields[0])
        when = datetime.fromtimestamp(tick / 1000, tz=UTC)
        try:
            close = float(fields[4])
        except ValueError as exc:
            raise HistoryImportError("Binance kline close invalid") from exc
        if close <= 0 or when in closes:
            raise HistoryImportError("Binance kline close non-positive/duplicate")
        closes[when] = close
    if not closes:
        raise HistoryImportError("Binance kline file empty")
    return closes


def parse_funding(csv_bytes: bytes) -> list[tuple[datetime, float, float]]:
    """Funding CSV -> sorted [(calc_time, interval_hours, rate)]."""
    reader = csv.reader(io.TextIOWrapper(io.BytesIO(csv_bytes), encoding="utf-8-sig"))
    header = next(reader, [])
    if [f.strip() for f in header] != [
            "calc_time", "funding_interval_hours", "last_funding_rate"]:
        raise HistoryImportError("Binance funding CSV header incompatible")
    events = []
    for fields in reader:
        if not fields:
            continue
        if len(fields) != 3 or not fields[0].isdigit():
            raise HistoryImportError("Binance funding event malformed")
        when = datetime.fromtimestamp(int(fields[0]) / 1000, tz=UTC)
        interval, rate = float(fields[1]), float(fields[2])
        if not 0 < interval <= 24:
            raise HistoryImportError("Binance funding interval invalid")
        events.append((when, interval, rate))
    if not events:
        raise HistoryImportError("Binance funding file empty")
    events.sort()
    return events


def parse_metrics(csv_bytes: bytes, *, asset: str, day: date) -> dict[datetime, tuple[float, float]]:
    """Metrics CSV -> {timestamp: (sum_open_interest, sum_open_interest_value)}."""
    text = csv_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or not {
            "create_time", "symbol", "sum_open_interest",
            "sum_open_interest_value"} <= set(reader.fieldnames):
        raise HistoryImportError("Binance metrics columns changed")
    out: dict[datetime, tuple[float, float]] = {}
    for record in reader:
        when = datetime.strptime(
            record["create_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        if when.date() != day or record["symbol"] != asset + "USDT" or when in out:
            raise HistoryImportError("Binance metrics row off-day/symbol/duplicate")
        out[when] = (float(record["sum_open_interest"]),
                     float(record["sum_open_interest_value"]))
    if not out:
        raise HistoryImportError("Binance metrics day empty")
    return out


def verify_oi_units(metrics: dict[datetime, tuple[float, float]],
                    mark_closes: dict[datetime, float], *, asset: str,
                    day: date) -> dict:
    """Fail closed unless sum_open_interest is in BASE units for this file.

    Cross-check on sampled rows: sum_open_interest_value / mark price must
    reproduce sum_open_interest within tolerance. A quote-denominated or
    doubled series disagrees by orders of magnitude / a factor of two.
    """
    errors = []
    for when in sorted(metrics):
        oi, value = metrics[when]
        price = mark_closes.get(when - STEP)
        if price is None or oi <= 0:
            continue
        errors.append(abs(value / price - oi) / oi)
    if not errors:
        raise HistoryImportError(f"OI unit check had no samples for {asset} {day}")
    errors.sort()
    median = errors[len(errors) // 2]
    if median > OI_UNIT_TOLERANCE:
        raise HistoryImportError(
            f"OI unit check failed for {asset} {day}: median value/price "
            f"disagreement with sum_open_interest is {median:.3f}")
    return {"asset": asset, "day": day.isoformat(), "samples_checked": len(errors),
            "median_relative_error": round(median, 6),
            "p99_relative_error": round(errors[int(len(errors) * 0.99)], 6),
            "unit": "base", "tolerance": OI_UNIT_TOLERANCE}


def build_rows(*, asset: str, month: str,
               mark_closes: dict[datetime, float],
               index_closes: dict[datetime, float],
               funding: list[tuple[datetime, float, float]],
               metrics_by_day: dict[date, dict[datetime, tuple[float, float]]],
               source_ref: str) -> tuple[list[dict], dict]:
    """Join one asset-month onto the metrics grid. Leak-safe per module docs."""
    funding_times = [event[0] for event in funding]
    intervals: set[float] = set()
    rows: list[dict] = []
    skipped = {"no_mark": 0, "no_index": 0, "no_funding_yet": 0}
    unit_checks = []
    for day in sorted(metrics_by_day):
        metrics = metrics_by_day[day]
        unit_checks.append(verify_oi_units(metrics, mark_closes, asset=asset, day=day))
        for when in sorted(metrics):
            mark = mark_closes.get(when - STEP)
            if mark is None:
                skipped["no_mark"] += 1
                continue
            oracle = index_closes.get(when - STEP)
            if oracle is None:
                skipped["no_index"] += 1
                continue
            idx = bisect.bisect_right(funding_times, when) - 1
            if idx < 0:
                skipped["no_funding_yet"] += 1
                continue
            _, interval, rate = funding[idx]
            intervals.add(interval)
            oi, _value = metrics[when]
            rows.append({
                "venue": "binance",
                "contract": f"{asset}USDT",
                "quote": "USDT",
                "observed_at": when.isoformat().replace("+00:00", "+00:00"),
                "mark_price": mark,
                "oracle_price": oracle,
                "funding_rate": rate,
                "open_interest_base": oi,
                "source": SOURCE,
                "backfill": True,
                "source_ref": source_ref,
            })
    rows.sort(key=lambda r: r["observed_at"])
    stats = {
        "asset": asset, "month": month, "rows": len(rows), "skipped": skipped,
        "funding_interval_hours": sorted(intervals),
        "oi_unit_checks": unit_checks,
        "first_at": rows[0]["observed_at"] if rows else None,
        "last_at": rows[-1]["observed_at"] if rows else None,
    }
    return rows, stats


DAILY_BASE = "https://data.binance.vision/data/futures/um/daily"
# Days whose landed file is known-incomplete and may be replaced (via the
# Drive client's recoverable trash) when a complete rebuild is in hand:
# the June 2026 MONTHLY mark/index zips omit 2026-06-29 entirely (measured
# 8,352 of 8,640 bars, all four assets), so that day landed with only its
# 00:00 row per asset. The DAILY zips for 2026-06-29 are complete.
CORRECTABLE_DAYS = {"2026-06-29"}


async def _fetch_daily(client: httpx.AsyncClient, asset: str, family: str,
                       day: date) -> tuple[bytes, str]:
    """One checksum-verified DAILY kline zip. Returns (zip bytes, sha256)."""
    dataset = aux.FAMILIES[family][0]
    name = f"{asset}USDT-5m-{day.isoformat()}.zip"
    url = f"{DAILY_BASE}/{dataset}/{asset}USDT/5m/{name}"

    async def _get(target: str, cap: int) -> bytes:
        # aux.fetch_original's URL guard is pinned to the MONTHLY base;
        # this is the same bounded streaming fetch with the daily guard.
        if not target.startswith(DAILY_BASE + "/") or "?" in target or "#" in target:
            raise ValueError("untrusted Binance daily source URL")
        for attempt in range(3):
            async with client.stream("GET", target, follow_redirects=False) as resp:
                if resp.status_code == 404:
                    raise HistoryImportError("Binance daily archive HTTP 404")
                if resp.status_code in (429, 500, 502, 503, 504):
                    if attempt == 2:
                        raise HistoryImportError(
                            f"Binance daily archive HTTP {resp.status_code} exhausted")
                elif resp.status_code != 200:
                    raise HistoryImportError(
                        f"Binance daily archive HTTP {resp.status_code}")
                else:
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > cap:
                            raise HistoryImportError("daily source exceeds size cap")
                    return bytes(buf)
            await asyncio.sleep(2 ** (attempt + 1))
        raise AssertionError("bounded daily transport exhausted")

    raw = await _get(url, aux.MAX_ZIP)
    signed = await _get(url + ".CHECKSUM", 512)
    digest = aux.checksum(raw, signed, file_name=name)
    return raw, digest


async def fill_daily_gaps(client: httpx.AsyncClient, *, asset: str,
                          family: str, month: str,
                          closes: dict[datetime, float]) -> list[dict]:
    """Fill days the MONTHLY zip leaves short from the daily zips.

    Returns a list of {"day", "sha256", "bars_added"} receipts. A daily
    bar that conflicts with a monthly bar fails closed.
    """
    filled = []
    for day in month_days(month):
        day_start = datetime.combine(day, datetime.min.time()).replace(tzinfo=UTC)
        have = sum(1 for t in closes
                   if day_start <= t < day_start + timedelta(days=1))
        if have >= 288:
            continue
        raw, digest = await _fetch_daily(client, asset, family, day)
        daily = parse_kline_closes(_zip_csv(
            raw, expected_name=f"{asset}USDT-5m-{day.isoformat()}.csv"))
        added = 0
        for when, close in daily.items():
            if when in closes and closes[when] != close:
                raise HistoryImportError(
                    f"daily/monthly {family} conflict for {asset} at {when}")
            if when not in closes:
                closes[when] = close
                added += 1
        filled.append({"day": day.isoformat(), "sha256": digest,
                       "bars_added": added})
    return filled


async def existing_backfill_days(drive) -> dict[str, str]:
    """UTC days whose records file is already landed in the history folder.

    Day files are append-only (a saved day is never rewritten -- the
    stored gzip bytes carry their original run's header, so regenerating
    a landed day can never match its batch checksum). Re-runs skip
    landed days and convert only the missing ones.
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


async def _fetch_monthly(client: httpx.AsyncClient, asset: str, family: str,
                         month: str) -> tuple[bytes, str]:
    """One checksum-verified monthly original. Returns (zip bytes, sha256)."""
    url = aux.source_url(asset, family, month)
    raw = await aux.fetch_original(client, url, cap=aux.MAX_ZIP)
    signed = await aux.fetch_original(client, url + ".CHECKSUM", cap=512)
    digest = aux.checksum(raw, signed, file_name=url.rsplit("/", 1)[-1])
    return raw, digest


async def collect(*, drive, client: httpx.AsyncClient, out_dir: Path,
                  months: tuple[str, ...] = MONTHS,
                  now: datetime | None = None,
                  budget: RunBudget | None = None) -> dict:
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    for month in months:
        if month not in MONTHS:
            raise ValueError("month outside the ordered backfill span")
    out_dir.mkdir(parents=True, exist_ok=True)
    # Inventory the monthly originals the auxiliary collector already
    # archived; conversion downloads are checksum-verified against the
    # provider either way, so bytes are identical to the archived ones.
    already = await aux.existing(drive)
    landed_days = await existing_backfill_days(drive)
    manifest: dict = {
        "schema_version": "rival-binance-context-backfill-v1",
        "venue": "binance", "source": SOURCE, "table": TABLE,
        "span": {"first_day": SPAN_START.isoformat(), "last_day": SPAN_END.isoformat()},
        "created_at": clock.isoformat(),
        "oi_unit_note": (
            "sum_open_interest verified as BASE units per metrics file: "
            "the MEDIAN of sum_open_interest_value / mark close vs "
            f"sum_open_interest over every row agrees within "
            f"{OI_UNIT_TOLERANCE:.0%} (per-row snapshot noise reaches "
            "several percent in fast moves; a wrong unit disagrees "
            "systematically by ~price or exactly 2x -- see per-day "
            "oi_unit_checks in the asset-month stats)"),
        "funding_interval_hours": {},
        "source_original_sha256": {},
        "monthly_originals_already_in_drive": [],
        "per_day": {}, "day_files": {}, "asset_months": [],
        "metrics_originals_preserved": 0,
        "days_already_landed": sorted(landed_days),
    }
    for asset in ASSETS:
        for family in ("mark", "index", "funding"):
            for month in months:
                if (asset, family, month) in already:
                    manifest["monthly_originals_already_in_drive"].append(
                        f"{asset}:{family}:{month}")
    sync_client = httpx.Client(timeout=45, follow_redirects=False)
    try:
        for month in months:
            by_day: dict[str, list[dict]] = {}
            for asset in ASSETS:
                if budget is not None and budget.expired():
                    manifest["stopped_reason"] = "time_budget_reached"
                    return await _land_manifest(drive, out_dir, manifest)
                mark_raw, mark_sha = await _fetch_monthly(client, asset, "mark", month)
                index_raw, index_sha = await _fetch_monthly(client, asset, "index", month)
                fund_raw, fund_sha = await _fetch_monthly(client, asset, "funding", month)
                stem = f"{asset}USDT-{month}"
                manifest["source_original_sha256"].update({
                    f"markPriceKlines/{stem}": mark_sha,
                    f"indexPriceKlines/{stem}": index_sha,
                    f"fundingRate/{stem}": fund_sha,
                })
                mark_closes = parse_kline_closes(_zip_csv(
                    mark_raw, expected_name=f"{asset}USDT-5m-{month}.csv"))
                index_closes = parse_kline_closes(_zip_csv(
                    index_raw, expected_name=f"{asset}USDT-5m-{month}.csv"))
                for family, closes in (("mark", mark_closes),
                                       ("index", index_closes)):
                    filled = await fill_daily_gaps(
                        client, asset=asset, family=family, month=month,
                        closes=closes)
                    for receipt in filled:
                        manifest["source_original_sha256"][
                            f"{family}Daily/{asset}USDT-{receipt['day']}"] = \
                            receipt["sha256"]
                        manifest.setdefault("daily_gap_fills", []).append(
                            {"asset": asset, "family": family, **receipt})
                funding = parse_funding(_zip_csv(
                    fund_raw, expected_name=f"{asset}USDT-fundingRate-{month}.csv"))
                metrics_by_day: dict[date, dict] = {}
                for day in month_days(month):
                    if not SPAN_START <= day <= SPAN_END:
                        continue
                    raw, checksum_raw, meta = await asyncio.to_thread(
                        metrics_mod.download, sync_client,
                        asset=asset, day=day, now=clock)
                    manifest["source_original_sha256"][
                        f"metrics/{asset}USDT-{day.isoformat()}"] = meta["zip_sha256"]
                    # Preserve the original in Drive (binance-metrics
                    # pattern) before converting from it. Days already
                    # landed were preserved by the run that landed them.
                    if day.isoformat() not in landed_days:
                        await metrics_mod.publish_day(
                            drive, root=out_dir / "metrics-originals",
                            asset=asset, day=day, raw=raw,
                            checksum=checksum_raw, meta=meta)
                        manifest["metrics_originals_preserved"] += 1
                    csv_name = f"{asset}USDT-metrics-{day.isoformat()}.csv"
                    metrics_by_day[day] = parse_metrics(
                        _zip_csv(raw, expected_name=csv_name), asset=asset, day=day)
                source_ref = f"vision:{asset}:{month}:mark{mark_sha[:8]}+metrics"
                rows, stats = build_rows(
                    asset=asset, month=month, mark_closes=mark_closes,
                    index_closes=index_closes, funding=funding,
                    metrics_by_day=metrics_by_day, source_ref=source_ref)
                manifest["asset_months"].append(stats)
                key = f"{asset}:{month}"
                manifest["funding_interval_hours"][key] = stats["funding_interval_hours"]
                for row in rows:
                    by_day.setdefault(row["observed_at"][:10], []).append(row)
            # Land the month's day files only once ALL assets are in, so
            # each day file holds every asset's rows for that UTC day.
            for day_iso, day_rows in sorted(by_day.items()):
                if day_iso in landed_days and not (
                        day_iso in CORRECTABLE_DAYS and len(day_rows) >= 1000):
                    manifest["per_day"][day_iso] = {
                        "rows": len(day_rows), "sha256": None,
                        "already_landed": True}
                    continue
                if day_iso in landed_days:
                    # Known-incomplete landed day + a complete rebuild in
                    # hand: trash the old object (recoverable, 30 days)
                    # via the Drive client's own correction path, then
                    # land the complete file under the same batch.
                    old = await drive._find_batch_object(
                        parent_id=drive.folders.history,
                        batch_id=f"records-{TABLE}-{day_iso}", kind="history")
                    if old is None:
                        raise HistoryImportError(
                            f"correctable day {day_iso} not found by batch")
                    await drive._trash_file(old)
                    manifest.setdefault("corrected_days", []).append({
                        "day": day_iso, "trashed_file_id": old.file_id,
                        "rows_before": "incomplete (see prior manifest)",
                        "rows_after": len(day_rows),
                        "reason": "monthly mark/index zips omit this day; "
                                  "daily zips are complete"})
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
    finally:
        await asyncio.to_thread(sync_client.close)
    manifest["stopped_reason"] = "span_complete"
    return await _land_manifest(drive, out_dir, manifest)


async def _land_manifest(drive, out_dir: Path, manifest: dict) -> dict:
    path = out_dir / "binance-context-backfill-manifest.json"
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    artifact = _artifact(path, 1)
    saved = await drive.ensure_manifest_file(
        artifact=artifact,
        batch_id="binance-context-backfill-" + artifact.sha256[:24])
    await drive.verify_downloaded_artifact(
        file_id=saved.file_id, parent_id=drive.folders.manifests, artifact=artifact)
    manifest["manifest_sha256"] = artifact.sha256
    return manifest


async def verify_landed(drive, *, cache: Path) -> dict:
    """Read the landed family back through the trainer's warehouse path.

    Uses ``TrainingWarehouse.records(..., require_sha256=True)`` exactly
    as the sibling merge wiring will, then counts rows per contract and
    reports the span. Raises on any integrity or shape failure.
    """
    import math

    from parlay_bot.research.training_warehouse import TrainingWarehouse

    warehouse = TrainingWarehouse(drive, Path(cache))
    payloads = await warehouse.records(
        TABLE, max_files=400, first_day=SPAN_START, last_day=SPAN_END,
        require_sha256=True)
    per_contract: dict[str, int] = {}
    total = 0
    first_at = last_at = None
    sample: dict | None = None
    for payload in payloads:
        text = gzip.decompress(payload).decode("utf-8")
        for line in text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if (row.get("venue") != "binance" or row.get("source") != SOURCE
                    or row.get("backfill") is not True
                    or "T" not in str(row.get("observed_at", ""))
                    or not all(math.isfinite(float(row[k])) for k in (
                        "mark_price", "oracle_price", "funding_rate",
                        "open_interest_base"))):
                raise HistoryImportError("landed backfill row failed shape check")
            per_contract[row["contract"]] = per_contract.get(row["contract"], 0) + 1
            total += 1
            stamp = row["observed_at"]
            first_at = stamp if first_at is None or stamp < first_at else first_at
            last_at = stamp if last_at is None or stamp > last_at else last_at
            if sample is None and row["contract"] == "BTCUSDT":
                sample = row
    return {"total_rows": total, "rows_per_contract": per_contract,
            "first_at": first_at, "last_at": last_at, "sample_row": sample,
            "days_returned": len(payloads)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-only", action="store_true",
                        help="read back landed day files via TrainingWarehouse")
    parser.add_argument("--months", default=",".join(MONTHS),
                        help="comma-separated YYYY-MM list inside 2026-05..2026-11")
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
            async with httpx.AsyncClient(timeout=50, follow_redirects=False) as client:
                return await collect(
                    drive=drive, client=client, out_dir=Path("data/binance-context"),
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
        "metrics_originals_preserved": result["metrics_originals_preserved"],
        "stopped_reason": result["stopped_reason"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
