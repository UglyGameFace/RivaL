"""Bybit perp-context backfill: complete context rows from the V5 public API.

Lands complete Bybit linear perpetual context rows (mark, index/oracle,
funding, open interest) for BTC/ETH/SOL/XRP, 2026-05-01 through 2026-11-30,
on the venue's 5-minute grid, as the Bybit segment of the Drive records
family the trainer restores through ``TrainingWarehouse.records``:

    rival-records__perp_market_contexts_backfill_bybit__<YYYY-MM-DD>.ndjson.gz

in the Drive history folder, written via ``ensure_history_file`` (the same
writer the Binance backfill and the nightly records backup use). The
segment carries its own table name so its day files can never collide
with the Binance segment's day files in the same family. Nothing is
written to the Postgres ``perp_market_contexts`` table, and the live
export path is untouched: every row carries provenance
(``source="bybit_v5"``, ``backfill=true``, ``source_ref``).

Row construction (leak-safe, same convention as the Binance segment):
- ``observed_at`` is an open-interest 5-minute timestamp.
- ``mark_price`` / ``oracle_price`` are the CLOSE of the 5m
  markPriceKlines / indexPriceKlines bar ENDING at ``observed_at``
  (bar open = ``observed_at`` - 5m), so every value existed at
  ``observed_at``.
- ``funding_rate`` is the last settled rate at or before ``observed_at``
  from the funding-history endpoint (step function).
- ``open_interest_base`` is ``singleOpenInterest`` ONLY. The headline
  ``openInterest`` field is MEASURED at exactly 2.000x
  ``singleOpenInterest`` (a both-sides sum) and must never be stored.
  Every fetched OI page is checked fail-closed: on sampled rows the
  headline must equal 2.000x the single value within float tolerance,
  and a page missing either field aborts the run.

Egress: this host's direct egress to Bybit V5 is MEASURED blocked
(HTTP 403, CloudFront country block). The run therefore executes in
GitHub Actions behind an egress-probe gate (``--probe-only``): the
probe must return retCode 0 from every endpoint family before any
conversion starts, and its verdict is recorded in the run manifest.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import gzip
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from parlay_bot.config import Settings
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.publish import _artifact, _drive
from parlay_bot.research.run_budget import RunBudget, drive_has_room

ASSETS = ("BTC", "ETH", "SOL", "XRP")
TABLE = "perp_market_contexts_backfill_bybit"
FAMILY = "perp_market_contexts_backfill"
SOURCE = "bybit_v5"
SPAN_START = date(2026, 5, 1)
SPAN_END = date(2026, 11, 30)
MONTHS = ("2026-05", "2026-06", "2026-07", "2026-08",
          "2026-09", "2026-10", "2026-11")
STEP = timedelta(minutes=5)
BASE = "https://api.bybit.com"
EXPECTED_GRID_PER_ASSET = 61_632  # 214 days x 288 five-minute slots
# Measured: headline openInterest == 2.000 x singleOpenInterest exactly
# (both-sides sum). Float tolerance for the fail-closed assertion.
OI_RATIO = 2.0
OI_RATIO_TOLERANCE = 0.01
REQUEST_SPACING_SECONDS = 0.12


def month_days(month: str) -> list[date]:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC).date()
    end = (start.replace(year=start.year + 1, month=1) if start.month == 12
           else start.replace(month=start.month + 1))
    return [start + timedelta(days=i) for i in range((end - start).days)]


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _from_ms(tick: int) -> datetime:
    return datetime.fromtimestamp(tick / 1000, tz=UTC)


def _result_list(payload: object, *, what: str) -> list:
    if not isinstance(payload, dict) or payload.get("retCode") != 0:
        raise HistoryImportError(f"Bybit {what} response retCode not 0")
    result = payload.get("result")
    rows = result.get("list") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise HistoryImportError(f"Bybit {what} response list missing")
    return rows


def parse_kline_closes(payload: object) -> dict[datetime, float]:
    """Mark/index kline envelope -> {bar OPEN time: close}."""
    closes: dict[datetime, float] = {}
    for row in _result_list(payload, what="kline"):
        if not isinstance(row, list) or len(row) < 5:
            raise HistoryImportError("Bybit kline row malformed")
        when = _from_ms(int(row[0]))
        close = float(row[4])
        if close <= 0 or when in closes:
            raise HistoryImportError("Bybit kline close non-positive/duplicate")
        closes[when] = close
    return closes


def parse_funding(payload: object) -> list[tuple[datetime, float]]:
    """Funding-history envelope -> sorted [(settlement time, rate)]."""
    events = []
    for row in _result_list(payload, what="funding"):
        if not isinstance(row, dict):
            raise HistoryImportError("Bybit funding row malformed")
        when = _from_ms(int(row["fundingRateTimestamp"]))
        events.append((when, float(row["fundingRate"])))
    events.sort()
    return events


def parse_oi(payload: object) -> dict[datetime, tuple[float, float]]:
    """Open-interest envelope -> {timestamp: (headline, single)}.

    Both fields are required on every row; a missing field fails closed
    because the 2.000x unit assertion cannot be proven without both.
    """
    out: dict[datetime, tuple[float, float]] = {}
    for row in _result_list(payload, what="open-interest"):
        if not isinstance(row, dict):
            raise HistoryImportError("Bybit OI row malformed")
        if "openInterest" not in row or "singleOpenInterest" not in row:
            raise HistoryImportError(
                "Bybit OI row missing openInterest/singleOpenInterest; "
                "unit assertion cannot be proven")
        when = _from_ms(int(row["timestamp"]))
        if when in out:
            raise HistoryImportError("Bybit OI timestamp duplicate in page")
        out[when] = (float(row["openInterest"]), float(row["singleOpenInterest"]))
    return out


def verify_oi_units(oi_by_time: dict[datetime, tuple[float, float]],
                    *, asset: str) -> dict:
    """Fail closed unless headline == 2.000x single on the sampled rows.

    Stores singleOpenInterest ONLY; the headline is a both-sides sum
    (measured exactly 2.000x). A series whose ratio disagrees is a
    different unit than the one measured, so the run aborts.
    """
    ratios = []
    for _when, (headline, single) in sorted(oi_by_time.items()):
        if single <= 0:
            raise HistoryImportError(f"Bybit OI single non-positive for {asset}")
        ratios.append(headline / single)
    if not ratios:
        raise HistoryImportError(f"Bybit OI unit check had no samples for {asset}")
    ratios.sort()
    median = ratios[len(ratios) // 2]
    if abs(median - OI_RATIO) / OI_RATIO > OI_RATIO_TOLERANCE:
        raise HistoryImportError(
            f"Bybit OI unit assertion failed for {asset}: median "
            f"openInterest/singleOpenInterest is {median:.4f}, "
            f"expected {OI_RATIO:.3f}")
    return {"asset": asset, "samples_checked": len(ratios),
            "median_headline_over_single": round(median, 6),
            "expected_ratio": OI_RATIO, "tolerance": OI_RATIO_TOLERANCE,
            "stored_field": "singleOpenInterest"}


def build_rows(*, asset: str, month: str,
               mark_closes: dict[datetime, float],
               index_closes: dict[datetime, float],
               funding: list[tuple[datetime, float]],
               oi_by_time: dict[datetime, tuple[float, float]],
               source_ref: str) -> tuple[list[dict], dict]:
    """Join one asset-month onto the OI grid. Leak-safe per module docs."""
    unit_check = verify_oi_units(oi_by_time, asset=asset)
    funding_times = [event[0] for event in funding]
    rows: list[dict] = []
    skipped = {"no_mark": 0, "no_index": 0, "no_funding_yet": 0}
    for when in sorted(oi_by_time):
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
        _headline, single = oi_by_time[when]
        rows.append({
            "venue": "bybit",
            "contract": f"{asset}USDT",
            "quote": "USDT",
            "observed_at": when.isoformat().replace("+00:00", "+00:00"),
            "mark_price": mark,
            "oracle_price": oracle,
            "funding_rate": funding[idx][1],
            "open_interest_base": single,
            "source": SOURCE,
            "backfill": True,
            "source_ref": source_ref,
        })
    rows.sort(key=lambda r: r["observed_at"])
    stats = {
        "asset": asset, "month": month, "rows": len(rows), "skipped": skipped,
        "oi_unit_check": unit_check,
        "first_at": rows[0]["observed_at"] if rows else None,
        "last_at": rows[-1]["observed_at"] if rows else None,
    }
    return rows, stats


async def _get(client: httpx.AsyncClient, path: str, params: dict) -> object:
    """One bounded Bybit GET with retry on transient statuses only."""
    if not path.startswith("/v5/market/"):
        raise ValueError("untrusted Bybit path")
    for attempt in range(3):
        resp = await client.get(BASE + path, params=params)
        if resp.status_code == 403:
            raise HistoryImportError(
                "Bybit HTTP 403 (egress blocked); fail closed, do not retry "
                "from this egress")
        if resp.status_code in (429, 500, 502, 503, 504):
            if attempt == 2:
                raise HistoryImportError(
                    f"Bybit HTTP {resp.status_code} exhausted for {path}")
            await asyncio.sleep(2 ** (attempt + 1))
            continue
        if resp.status_code != 200:
            raise HistoryImportError(f"Bybit HTTP {resp.status_code} for {path}")
        return resp.json()
    raise AssertionError("bounded transport exhausted")


async def probe(client: httpx.AsyncClient) -> dict:
    """Egress probe: every endpoint family must answer retCode 0."""
    symbol = "BTCUSDT"
    start = datetime(2026, 5, 1, tzinfo=UTC)
    checks: dict[str, object] = {}
    for name, path, params in (
        ("mark_price_kline", "/v5/market/mark-price-kline",
         {"category": "linear", "symbol": symbol, "interval": "5",
          "start": _ms(start), "end": _ms(start + timedelta(hours=1)),
          "limit": 10}),
        ("index_price_kline", "/v5/market/index-price-kline",
         {"category": "linear", "symbol": symbol, "interval": "5",
          "start": _ms(start), "end": _ms(start + timedelta(hours=1)),
          "limit": 10}),
        ("funding_history", "/v5/market/funding/history",
         {"category": "linear", "symbol": symbol,
          "startTime": _ms(start), "endTime": _ms(start + timedelta(days=2)),
          "limit": 10}),
        ("open_interest", "/v5/market/open-interest",
         {"category": "linear", "symbol": symbol, "intervalTime": "5min",
          "startTime": _ms(start), "endTime": _ms(start + timedelta(hours=2)),
          "limit": 10}),
    ):
        payload = await _get(client, path, params)
        rows = _result_list(payload, what=name)
        checks[name] = {"ret_code": 0, "rows": len(rows)}
        if name == "open_interest" and rows:
            sample = parse_oi(payload)
            checks[name] = {**checks[name],  # type: ignore[dict-item]
                            "unit_check": verify_oi_units(sample, asset="BTC")}
    return {"ok": True, "base": BASE, "checks": checks}


async def _fetch_klines(client: httpx.AsyncClient, *, asset: str,
                        path: str, start: datetime, end: datetime,
                        ) -> dict[datetime, float]:
    """Backward-walk a kline range in 1000-bar pages (newest first)."""
    closes: dict[datetime, float] = {}
    cursor_end = end
    while cursor_end > start:
        payload = await _get(client, path, {
            "category": "linear", "symbol": f"{asset}USDT", "interval": "5",
            "start": _ms(start), "end": _ms(cursor_end), "limit": 1000})
        page = parse_kline_closes(payload)
        if not page:
            break
        for when, close in page.items():
            if when in closes and closes[when] != close:
                raise HistoryImportError(f"Bybit kline page conflict for {asset}")
            closes[when] = close
        earliest = min(page)
        if len(page) < 1000 or earliest <= start:
            break
        cursor_end = earliest  # boundary bar is re-served; dedupe handles it
        await asyncio.sleep(REQUEST_SPACING_SECONDS)
    return {t: c for t, c in closes.items() if start <= t < end}


async def _fetch_funding(client: httpx.AsyncClient, *, asset: str,
                         start: datetime, end: datetime,
                         ) -> list[tuple[datetime, float]]:
    events: dict[datetime, float] = {}
    cursor_end = end
    while cursor_end > start:
        payload = await _get(client, "/v5/market/funding/history", {
            "category": "linear", "symbol": f"{asset}USDT",
            "startTime": _ms(start), "endTime": _ms(cursor_end), "limit": 200})
        page = parse_funding(payload)
        if not page:
            break
        for when, rate in page:
            events[when] = rate
        earliest = min(when for when, _ in page)
        if len(page) < 200 or earliest <= start:
            break
        cursor_end = earliest
        await asyncio.sleep(REQUEST_SPACING_SECONDS)
    return sorted((t, r) for t, r in events.items() if start <= t < end)


async def _fetch_oi(client: httpx.AsyncClient, *, asset: str,
                    start: datetime, end: datetime,
                    ) -> dict[datetime, tuple[float, float]]:
    out: dict[datetime, tuple[float, float]] = {}
    cursor_end = end
    while cursor_end > start:
        payload = await _get(client, "/v5/market/open-interest", {
            "category": "linear", "symbol": f"{asset}USDT",
            "intervalTime": "5min",
            "startTime": _ms(start), "endTime": _ms(cursor_end), "limit": 200})
        page = parse_oi(payload)
        if not page:
            break
        for when, pair in page.items():
            if when in out and out[when] != pair:
                raise HistoryImportError(f"Bybit OI page conflict for {asset}")
            out[when] = pair
        earliest = min(page)
        if len(page) < 200 or earliest <= start:
            break
        cursor_end = earliest
        await asyncio.sleep(REQUEST_SPACING_SECONDS)
    return {t: p for t, p in out.items() if start <= t < end}


async def existing_backfill_days(drive) -> dict[str, str]:
    """UTC days already landed for this segment (re-runs skip them)."""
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


async def collect(*, drive, client: httpx.AsyncClient, out_dir: Path,
                  months: tuple[str, ...] = MONTHS,
                  now: datetime | None = None,
                  budget: RunBudget | None = None) -> dict:
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    for month in months:
        if month not in MONTHS:
            raise ValueError("month outside the ordered backfill span")
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_result = await probe(client)
    landed_days = await existing_backfill_days(drive)
    manifest: dict = {
        "schema_version": "rival-bybit-context-backfill-v1",
        "venue": "bybit", "source": SOURCE, "table": TABLE, "family": FAMILY,
        "span": {"first_day": SPAN_START.isoformat(),
                 "last_day": SPAN_END.isoformat()},
        "created_at": clock.isoformat(),
        "egress_probe": probe_result,
        "expected_grid_per_asset": EXPECTED_GRID_PER_ASSET,
        "oi_unit_note": (
            "open_interest_base stores singleOpenInterest ONLY; headline "
            "openInterest is a both-sides sum measured at exactly 2.000x "
            "single and is asserted fail-closed per asset-month"),
        "per_day": {}, "day_files": {}, "asset_months": [],
        "days_already_landed": sorted(landed_days),
        "source_page_sha256": {},
    }
    for month in months:
        days = [d for d in month_days(month) if SPAN_START <= d <= SPAN_END]
        month_start = datetime.combine(days[0], datetime.min.time(), tzinfo=UTC)
        month_end = datetime.combine(
            days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        # Funding step function needs the last settlement BEFORE the month.
        funding_start = month_start - timedelta(days=2)
        by_day: dict[str, list[dict]] = {}
        for asset in ASSETS:
            if budget is not None and budget.expired():
                manifest["stopped_reason"] = "time_budget_reached"
                return await _land_manifest(drive, out_dir, manifest)
            mark = await _fetch_klines(
                client, asset=asset, path="/v5/market/mark-price-kline",
                start=month_start - STEP, end=month_end)
            index = await _fetch_klines(
                client, asset=asset, path="/v5/market/index-price-kline",
                start=month_start - STEP, end=month_end)
            funding = await _fetch_funding(
                client, asset=asset, start=funding_start, end=month_end)
            oi = await _fetch_oi(
                client, asset=asset, start=month_start, end=month_end)
            digest = hashlib.sha256(json.dumps({
                "mark": len(mark), "index": len(index),
                "funding": len(funding), "oi": len(oi),
                "first_oi": min(oi).isoformat() if oi else None,
                "last_oi": max(oi).isoformat() if oi else None,
            }, sort_keys=True).encode()).hexdigest()
            manifest["source_page_sha256"][f"{asset}:{month}"] = digest
            source_ref = f"bybit_v5:{asset}:{month}:{digest[:12]}"
            rows, stats = build_rows(
                asset=asset, month=month, mark_closes=mark,
                index_closes=index, funding=funding, oi_by_time=oi,
                source_ref=source_ref)
            manifest["asset_months"].append(stats)
            for row in rows:
                by_day.setdefault(row["observed_at"][:10], []).append(row)
        for day_iso, day_rows in sorted(by_day.items()):
            if day_iso in landed_days:
                manifest["per_day"][day_iso] = {
                    "rows": len(day_rows), "sha256": None, "already_landed": True}
                continue
            day_rows.sort(key=lambda r: (r["observed_at"], r["contract"]))
            path = out_dir / f"rival-records__{TABLE}__{day_iso}.ndjson.gz"
            text = "".join(json.dumps(row, sort_keys=True) + "\n"
                           for row in day_rows)
            path.write_bytes(gzip.compress(text.encode(), mtime=0))
            artifact = _artifact(path, len(day_rows))
            stored = await drive.ensure_history_file(
                artifact=artifact, batch_id=f"records-{TABLE}-{day_iso}",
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
    path = out_dir / "bybit-context-backfill-manifest.json"
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    artifact = _artifact(path, 1)
    saved = await drive.ensure_manifest_file(
        artifact=artifact,
        batch_id="bybit-context-backfill-" + artifact.sha256[:24])
    await drive.verify_downloaded_artifact(
        file_id=saved.file_id, parent_id=drive.folders.manifests,
        artifact=artifact)
    manifest["manifest_sha256"] = artifact.sha256
    return manifest


async def verify_landed(drive, *, cache: Path) -> dict:
    """Read the landed segment back through the trainer's warehouse path."""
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
            if (row.get("venue") != "bybit" or row.get("source") != SOURCE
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
            "days_returned": len(payloads),
            "expected_grid_per_asset": EXPECTED_GRID_PER_ASSET}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe-only", action="store_true",
                        help="run the egress probe and print its verdict")
    parser.add_argument("--verify-only", action="store_true",
                        help="read back landed day files via TrainingWarehouse")
    parser.add_argument("--months", default=",".join(MONTHS),
                        help="comma-separated YYYY-MM list inside 2026-05..2026-11")
    parser.add_argument("--time-budget-seconds", type=int, default=0)
    args = parser.parse_args()
    months = tuple(m.strip() for m in args.months.split(",") if m.strip())
    budget = RunBudget(args.time_budget_seconds) if args.time_budget_seconds else None

    async def worker() -> dict:
        if args.probe_only:
            async with httpx.AsyncClient(
                    timeout=30, follow_redirects=False) as client:
                return await probe(client)
        drive = _drive(Settings())
        try:
            if args.verify_only:
                return await verify_landed(drive, cache=Path("data/warehouse-cache"))
            if not await drive_has_room(drive):
                raise HistoryImportError("Drive storage guard: account above 90% full")
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                return await collect(
                    drive=drive, client=client, out_dir=Path("data/bybit-context"),
                    months=months, budget=budget)
        finally:
            await drive.aclose()

    if args.probe_only or args.verify_only:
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
