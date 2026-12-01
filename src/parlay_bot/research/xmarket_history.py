"""Verified XMarket inputs through the existing supplement/Drive pipeline.

No credentials are introduced. Existing native collectors publish daily
first-observed samples; the weekly archive runner restores these and uses
the existing exact-contract ingest to measure historical fidelity. A bounded
backfill advances a saved cursor, so an interrupted run is resumable.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from parlay_bot.perpetuals.xmarket_inputs import (
    BUNDLE_PREFIX,
    BUNDLE_SCHEMA,
    canonical,
    parse_points,
)
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.publish import _artifact, prepare, publish
from parlay_bot.research.supplemental_history import (
    KALSHI,
    _json_get,
    ingest_kalshi_contract,
    ingest_polymarket_token,
    kalshi_public_json,
)
from parlay_bot.research.xmarket_features import (
    PRICE_SEMANTICS,
    sampled_bars,
    timestamp,
    validate_sample,
)

GAMMA = "https://gamma-api.polymarket.com"
MIN_COMPARISON_POINTS = 30
PRICE_TOLERANCE = 0.02
MAX_MISMATCH_RATE = 0.05
BASE_OVERLAP_CONTRACTS = 32
MAX_OVERLAP_CONTRACTS = 96
RESERVED_HISTORY_WINDOWS = 24
CHRONOLOGICAL_SCHEMA = "rival-native-chronological-recovery-v1"


def chronological_windows(checkpoint, *, now):
    """Resume the original source targets for the production chronological splits.

    These are acquisition cursors, never a completeness/eligibility claim.
    Freeze the initial calendar instead of resetting to the same newest
    training/validation contracts on each day. Legacy checkpoints retain
    their existing continuous archive cursor and acquire these targets once.
    """
    from parlay_bot.research.archive_training import HOLDOUT_DAYS

    today = timestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    raw = (checkpoint or {}).get("chronological_recovery")
    if checkpoint is not None and "chronological_recovery" in checkpoint:
        if (not isinstance(raw, dict) or set(raw) != {
                "schema", "as_of_day", "train_before", "validation_before"
            } or raw.get("schema") != CHRONOLOGICAL_SCHEMA):
            raise ValueError("invalid XMarket chronological recovery journal")
        try:
            anchor_date = date.fromisoformat(raw["as_of_day"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid XMarket chronological recovery day") from exc
        if anchor_date.isoformat() != raw["as_of_day"] or anchor_date > today.date():
            raise ValueError("invalid XMarket chronological recovery day")
        anchor = datetime.combine(anchor_date, datetime.min.time(), UTC)
    else:
        anchor = today
        raw = None
    train_end = anchor - timedelta(days=2 * HOLDOUT_DAYS)
    test_start = anchor - timedelta(days=HOLDOUT_DAYS)
    bounds = {
        "train": (anchor - timedelta(days=90), train_end),
        "validation": (train_end, test_start),
    }
    windows = {}
    for name, (floor, upper) in bounds.items():
        before = timestamp(raw[name + "_before"]) if raw else upper
        if (before.second or before.microsecond or int(before.timestamp()) % 900
                or not floor <= before <= upper):
            raise ValueError("invalid XMarket chronological source cursor")
        windows[name] = {"before": before, "floor": max(floor, today - timedelta(days=90))}
    return {"schema": CHRONOLOGICAL_SCHEMA, "as_of_day": anchor.date().isoformat()}, windows


def _complete_history_windows(bundles, *, asset):
    """Re-use verified archived feature grids; do not carry sparse bars forward."""
    history = [row for bundle in bundles for row in bundle["samples"]
               if row.get("origin") == "backfill"]
    fidelity = max((r["fidelity_minutes"] for r in history
                    if r["source"] == "polymarket"), default=1)
    bars = sampled_bars(history, asset=asset, pm_fidelity=fidelity)
    complete = set()
    for source, points in bars.items():
        for at, row in points.items():
            closes = timestamp(row["closes_at"])
            required = (closes,) if source == "polymarket" and fidelity == 15 else (
                closes - timedelta(minutes=10), closes - timedelta(minutes=5), closes,
            )
            if at == closes and all(
                t in points and points[t]["contract_id"] == row["contract_id"]
                and timestamp(points[t]["closes_at"]) == closes for t in required
            ):
                complete.add((source, closes))
    return complete


class NativeContractAbsent(ValueError):
    """The provider has no contract uniquely identified by the requested UTC window."""


class NativeContractAmbiguous(ValueError):
    """More than one provider contract claims the same native UTC window."""


def source_failure(source: str, stage: str, exc: Exception, *, window_close=None) -> dict:
    """Keep actionable, non-secret failure evidence in offline training reports.

    Generic HistoryImportError wrappers otherwise conceal whether a native
    provider returned a 404, throttled requests, timed out, or rejected data.
    Never record exception text, request URLs, headers, or response bodies.
    """
    reason = exc
    seen = set()
    while getattr(reason, "__cause__", None) is not None and id(reason) not in seen:
        seen.add(id(reason))
        reason = reason.__cause__
    status = reason.response.status_code if isinstance(reason, httpx.HTTPStatusError) else None
    if status is not None:
        category = f"http_{status}"
        retryable = status in (408, 425, 429) or 500 <= status < 600
    elif isinstance(reason, httpx.TimeoutException):
        category, retryable = "timeout", True
    elif isinstance(reason, httpx.TransportError):
        category, retryable = "transport", True
    elif isinstance(exc, NativeContractAbsent):
        category, retryable = "native_contract_absent", False
    elif isinstance(exc, NativeContractAmbiguous):
        category, retryable = "native_contract_ambiguous", False
    elif isinstance(exc, HistoryImportError):
        category, retryable = "history_integrity", False
    elif isinstance(exc, (ValueError, KeyError)):
        category, retryable = "contract_identity_or_schema", False
    else:
        category, retryable = "unclassified", False
    record = {"source": source, "stage": stage, "error": type(exc).__name__,
              "failure_code": category, "retryable": retryable}
    if window_close is not None:
        record["window_close"] = timestamp(window_close).isoformat()
    return record


def validate_bundle(doc: dict) -> dict:
    if doc.get("schema") != BUNDLE_SCHEMA or doc.get("asset") not in ("BTC", "ETH", "SOL", "XRP"):
        raise ValueError("invalid XMarket input bundle")
    samples = doc.get("samples")
    if not isinstance(samples, list) or len(samples) > 30_000:
        raise ValueError("unbounded XMarket bundle")
    for row in samples:
        validate_sample(row)
        if row["asset"] != doc["asset"]:
            raise ValueError("cross-asset XMarket input bundle")
    return doc


def compare_history(live, history) -> dict:
    """Compare exact native contracts on the bars actually used by the model.

    Both twins use the same final-minute sampling rule. No raw-minute count
    can inflate the number of independent bar comparisons, and a 15-minute
    fallback is checked only on its explicitly pinned native grid.
    """
    checks = {}
    assets = {r["asset"] for r in [*live, *history]}
    if len(assets) > 1:
        raise ValueError("XMarket fidelity cannot pool different assets")
    asset = next(iter(assets), "BTC")
    for source in PRICE_SEMANTICS:
        fidelity = max((r["fidelity_minutes"] for r in history if r["source"] == source), default=1)
        prospective, retrospective, revised = {}, {}, set()
        for dest, points in ((prospective, live), (retrospective, history)):
            for row in points:
                if row["source"] != source:
                    continue
                key = row["contract_id"], row["at"]
                if key in dest and dest[key]["price"] != row["price"]:
                    revised.add(key)
                dest[key] = row
        observed = sampled_bars(list(prospective.values()), asset=asset, pm_fidelity=fidelity)[source]
        historical = sampled_bars(list(retrospective.values()), asset=asset, pm_fidelity=fidelity)[source]
        paired_keys = set(observed) & set(historical)
        paired = len(paired_keys)
        mismatches = sum(
            observed[key]["contract_id"] != historical[key]["contract_id"]
            or (historical[key]["contract_id"], historical[key]["at"]) in revised
            or abs(float(historical[key]["price"]) - float(observed[key]["price"])) > PRICE_TOLERANCE
            for key in paired_keys)
        missing = len(set(observed) - set(historical))
        rate = mismatches / paired if paired else None
        coverage = paired / len(observed) if observed else 0
        if not prospective:
            blocked_reason = "no_prospective_export"
        elif not observed:
            blocked_reason = "no_eligible_live_feature_bars"
        elif not retrospective:
            blocked_reason = "no_independent_history"
        elif not historical:
            blocked_reason = "no_eligible_historical_feature_bars"
        elif not paired:
            blocked_reason = "no_exact_feature_bar_overlap"
        elif paired < MIN_COMPARISON_POINTS:
            blocked_reason = "insufficient_exact_pairs"
        elif rate > MAX_MISMATCH_RATE:
            blocked_reason = "price_mismatch"
        elif coverage < 0.8:
            blocked_reason = "insufficient_overlap_coverage"
        else:
            blocked_reason = None
        checks[source] = {"status": "verified" if blocked_reason is None else "unverified",
            "blocked_reason": blocked_reason,
            "raw_live_points": len(prospective), "raw_history_points": len(retrospective),
            "live_feature_bars": len(observed), "history_feature_bars": len(historical),
            "paired_points": paired, "comparison_unit": "native-contract-at-feature-bar",
            "mismatches": mismatches, "missing_points": missing,
            "mismatch_rate": rate, "overlap_coverage": coverage,
            "price_tolerance": PRICE_TOLERANCE, "minimum_pairs": MIN_COMPARISON_POINTS,
            "effective_fidelity_minutes": fidelity, "native_grid_only": fidelity == 15}
    return checks


def combine(bundles, *, history=(), errors=()) -> dict:
    bundles = [validate_bundle(b) for b in bundles]
    if len({b["asset"] for b in bundles}) > 1:
        raise ValueError("XMarket inputs must be scoped to one asset")
    live = [r for b in bundles for r in b["samples"] if r.get("origin") == "live"]
    history = [*history, *(r for b in bundles for r in b["samples"] if r.get("origin") == "backfill")]
    # Historical files may overlap daily live exports. Keep the earliest
    # prospective observation, but reject a changed price/identity.
    points = {}
    conflicts = set()
    for row in [*history, *live]:
        validate_sample(row)
        key = row["source"], row["contract_id"], row["at"]
        previous = points.get(key)
        if previous is not None and any(row.get(k) != previous.get(k) for k in
                                        ("asset", "price", "opens_at", "closes_at", "price_semantics")):
            # Fidelity comparison reports genuine revisions; conflicted bars
            # are excluded instead of silently preferring either version.
            conflicts.add(key)
        elif previous is None or timestamp(row["observed_at"]) < timestamp(previous["observed_at"]):
            points[key] = row
    latest = max(bundles, key=lambda b: b.get("created_at", ""), default={})
    return {"samples": [r for key, r in points.items() if key not in conflicts],
            "live_venues": latest.get("live_venues", []),
            "verification": compare_history(live, history), "errors": list(errors),
            "receipts": [{"file_id": b.get("_drive_file_id"), "sha256": b["_bundle_sha256"]}
                         for b in bundles if b.get("_bundle_sha256")]}



async def read_verified_inputs_only(drive, *, asset: str) -> dict:
    """Restore verified original Drive source bundles without backfill or writes.

    Unlike weekly_inputs_once, this never calls provider APIs, publishes a
    checkpoint, or changes Drive cursors. It fails closed on incomplete
    pagination, malformed source documents and original-provider mismatches.
    """
    if asset not in ("BTC", "ETH", "SOL", "XRP"):
        raise ValueError("invalid XMarket asset")
    bundles = []
    cursor = None
    for _ in range(32):
        items, cursor = await drive.read_verified_research_reports(
            limit=20, page_token=cursor, return_next_page=True,
            name_prefix=BUNDLE_PREFIX + asset + "-",
        )
        for file_id, payload in items:
            doc = validate_bundle(json.loads(payload))
            if doc["asset"] != asset:
                raise ValueError("cross-asset Drive readback")
            bundles.append({**doc, "_drive_file_id": file_id,
                            "_bundle_sha256": hashlib.sha256(payload).hexdigest()})
        if cursor is None:
            break
    else:
        raise ValueError("XMarket original source archive exceeds bounded listing")
    if not bundles:
        return {"samples": [], "live_venues": [], "verification": {},
                "errors": ["no_verified_drive_bundles"], "receipts": []}
    return combine(bundles)


def load_local_inputs(path: Path, *, asset: str | None = None) -> dict:
    """Only canonical, typed input bundles; arbitrary price CSVs are not provenance."""
    pattern = f"xmarket-inputs-{asset}-*.json" if asset else "xmarket-inputs-*.json"
    paths = sorted(path.glob(pattern)) if path.is_dir() else [path]
    docs = [json.loads(p.read_text()) for p in paths]
    if len(docs) == 1 and docs[0].get("schema") == "rival-xmarket-training-inputs-v1":
        for row in docs[0].get("samples", []):
            validate_sample(row)
        return docs[0]
    return combine(docs)


def _identity_pm(raw: dict, *, asset: str, opens: datetime) -> dict:
    from parlay_bot.discord_app.polymarket_watch import _chainlink_twap, _decode_array, market_slug

    slug = market_slug(asset, 15, opens)
    if raw.get("slug") != slug or len(raw.get("markets", [])) != 1:
        raise ValueError("unverified Gamma contract")
    m = raw["markets"][0]
    start = timestamp(raw.get("eventStartTime") or m.get("eventStartTime"))
    end = timestamp(raw.get("endDate") or m.get("endDate"))
    tokens = _decode_array(m.get("clobTokenIds"))
    condition = m.get("conditionId")
    if (start != opens or end != opens + timedelta(minutes=15)
            or _decode_array(m.get("outcomes")) != ["Up", "Down"]
            or len(tokens) != 2 or tokens[0] == tokens[1]
            or not all(isinstance(t, str) and re.fullmatch(r"[0-9]{20,90}", t) for t in tokens)
            or not isinstance(condition, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition)
            or not _chainlink_twap(m.get("resolutionSource"), m.get("description"), asset)):
        raise ValueError("Gamma event binding mismatch")
    return {"asset": asset, "contract_id": condition, "token_id": tokens[0], "slug": slug,
            "opens_at": start.isoformat(), "closes_at": end.isoformat()}


def collect_contract(client, *, source, identity, root, now, fidelity=1):
    """Reuse supplemental manifest/hash/publish format, including identity binding."""
    start, end = (int(timestamp(identity[k]).timestamp()) for k in ("opens_at", "closes_at"))
    if source == "polymarket":
        item = ingest_polymarket_token(client, condition_id=identity["contract_id"],
            token_id=identity["token_id"], start_ts=start, end_ts=end,
            fidelity=fidelity, out_dir=root, contract_binding=identity, timeout_seconds=8)
        payload = {"history": [{"t": int(timestamp(r["at"]).timestamp()), "p": r["price"]}
                   for r in (json.loads(l) for l in item.data_path.read_bytes().splitlines())]}
    else:
        item = ingest_kalshi_contract(client, ticker=identity["contract_id"], start_ts=start,
            end_ts=end, period_minutes=1, out_dir=root, series_ticker="KX" + identity["asset"] + "15M",
            contract_binding=identity, timeout_seconds=8, prefer_live=True,
            rate_limit_retries=2, pace_seconds=0.35)
        payload = {"candlesticks": [{"end_period_ts": int(timestamp(r["at"]).timestamp()),
                    "yes_ask": r["yes_ask"], "yes_bid": r["yes_bid"]}
                   for r in (json.loads(l) for l in item.data_path.read_bytes().splitlines())]}
    if source == "polymarket" and fidelity < 15 and len(payload["history"]) < 3:
        return collect_contract(client, source=source, identity=identity, root=root, now=now, fidelity=15)
    publication = prepare(item.manifest_path)
    metadata = json.loads(item.manifest_path.read_text())
    if metadata.get("xmarket_contract") != identity:
        raise ValueError("missing supplemental contract binding")
    points = parse_points(source, payload, identity=identity, observed_at=now,
                          origin="backfill", fidelity=fidelity)
    for row in points:
        row["provider_sha256"] = metadata["source_sha256"]
        row["normalized_sha256"] = metadata["data_sha256"]
        validate_sample(row)
    return points, publication


def _archived_kalshi_windows(client, *, series: str, max_pages: int = 24) -> dict:
    """Index source-bound historical contracts using the *supported* cursor API.

    Unlike live /markets, Kalshi's /historical/markets has no close-time
    filters. Enumerate the series once per asset/pass, with a strict page
    ceiling and cursor-cycle rejection, then match exact native windows.
    Never treat an incomplete page traversal as a complete archive census.
    """
    if series not in ("KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M"):
        raise ValueError("unknown historical Kalshi series")
    indexed, cursor, visited = {}, "", set()
    for _ in range(max_pages):
        params = {"series_ticker": series, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        response = kalshi_public_json(client, KALSHI + "/historical/markets", params,
            timeout=8, rate_limit_retries=2, pace_seconds=0.35)
        if not isinstance(response, dict) or not isinstance(response.get("markets"), list):
            raise HistoryImportError("malformed Kalshi historical market page")
        markets = response["markets"]
        if len(markets) > 1000:
            raise ValueError("unbounded Kalshi historical market page")
        for row in markets:
            if not isinstance(row, dict):
                raise HistoryImportError("invalid Kalshi historical market")
            ticker = row.get("ticker")
            if not isinstance(ticker, str) or not ticker.startswith(series + "-"):
                raise ValueError("historical Kalshi series identity mismatch")
            opens, closes = timestamp(row["open_time"]), timestamp(row["close_time"])
            if closes - opens != timedelta(minutes=15):
                raise ValueError("historical Kalshi native window mismatch")
            indexed.setdefault((opens, closes), []).append(row)
        next_cursor = response.get("cursor", "")
        if not isinstance(next_cursor, str) or len(next_cursor) > 1024:
            raise ValueError("invalid Kalshi historical cursor")
        if not next_cursor:
            return indexed
        if next_cursor in visited:
            raise ValueError("Kalshi historical cursor repeated")
        visited.add(next_cursor)
        cursor = next_cursor
    raise ValueError("Kalshi historical market listing exceeded bounded pages")


def _exact_kalshi_contracts(markets, *, series, opened, closes):
    """Select only exact source contracts; ignore nearby returned windows.

    The live /markets timestamp query can return nonmatching contracts.
    Those are not evidence the requested historical contract is absent.
    """
    candidates = []
    for row in markets:
        if not isinstance(row, dict):
            raise HistoryImportError("malformed Kalshi market entry")
        ticker = row.get("ticker")
        if (isinstance(ticker, str) and ticker.startswith(series + "-")
                and timestamp(row["open_time"]) == opened
                and timestamp(row["close_time"]) == closes):
            candidates.append(row)
    return candidates


def missing_overlap_identities(bundles, *, asset, source, now, limit=BASE_OVERLAP_CONTRACTS):
    """Select native contracts with missing exact-feature-bar history twins.

    Re-fetching the same 32 newest contracts forever strands older observed
    contracts. Use the already verified history and exact model sampling grid
    to choose missing/mismatched pairs, rotating a bounded batch when needed.
    No absent bar is imputed, promoted, or counted as verified.
    """
    if source not in PRICE_SEMANTICS or asset not in ("BTC", "ETH", "SOL", "XRP"):
        raise ValueError("invalid native source or asset")
    if not 0 <= limit <= MAX_OVERLAP_CONTRACTS:
        raise ValueError("invalid bounded XMarket overlap source budget")
    if limit == 0:
        return []
    live, history = [], []
    for bundle in bundles:
        if bundle.get("asset") != asset:
            raise ValueError("cross-asset XMarket native overlap")
        for row in bundle.get("samples", []):
            if row.get("source") == source:
                if row.get("origin") == "live":
                    live.append(row)
                elif row.get("origin") == "backfill":
                    history.append(row)
    fidelity = max((r["fidelity_minutes"] for r in history), default=1)
    observed = sampled_bars(live, asset=asset, pm_fidelity=fidelity)[source]
    restored = sampled_bars(history, asset=asset, pm_fidelity=fidelity)[source]
    outstanding = {}
    for at, row in observed.items():
        twin = restored.get(at)
        if (twin is not None and twin["contract_id"] == row["contract_id"]
                and abs(float(twin["price"]) - float(row["price"])) <= PRICE_TOLERANCE):
            continue
        identity = {k: row[k] for k in (
            "asset", "contract_id", "opens_at", "closes_at", "token_id", "slug"
        ) if k in row}
        outstanding[row["contract_id"]] = identity
    candidates = sorted(
        outstanding.values(), key=lambda row: row["opens_at"], reverse=True
    )
    if len(candidates) <= limit:
        return candidates
    six_hour_slot = int(timestamp(now).timestamp()) // (6 * 3600)
    start = (six_hour_slot * limit) % len(candidates)
    return (candidates[start:] + candidates[:start])[:limit]


def backfill(client, *, asset, bundles, root, before, max_windows=96, days=90,
             pending=None, retry_gaps=12, budget_report=None, chronological=None):
    """Advance over unavailable windows, and retain exact missing-source gaps.

    A single 404/absent native contract must not strand an entire older archive.
    Incomplete windows remain in a persisted pending ledger, never imputed or
    considered verified. A transient rate limit/network failure stops the
    current traversal to avoid overwhelming a provider. Prior gaps get a
    rotating, bounded recheck on later archive passes.
    """
    if type(max_windows) is not int or not 0 <= max_windows <= 8640:
        raise ValueError("max-windows must be 0..8640")
    now = datetime.now(UTC)
    history, publications, errors = [], [], []
    gaps = pending if pending is not None else {source: set() for source in PRICE_SEMANTICS}
    if set(gaps) != set(PRICE_SEMANTICS):
        raise ValueError("invalid XMarket gap sources")
    historical_kalshi = None
    archived_kalshi_failure = None
    # Reallocate the EXISTING per-source contract budget instead of adding
    # requests. A bulk daily export can leave >32 contracts unpaired; that
    # backlog previously survived a whole recovery pass with spare capacity
    # spent exclusively on older windows. Reserve older-history progress.
    per_source_budget = max_windows + BASE_OVERLAP_CONTRACTS
    overlap_limit = min(
        MAX_OVERLAP_CONTRACTS,
        per_source_budget - min(max_windows, RESERVED_HISTORY_WINDOWS),
    )
    overlap_items = {
        source: missing_overlap_identities(
            bundles, asset=asset, source=source, now=now, limit=overlap_limit
        ) for source in PRICE_SEMANTICS
    }
    history_limit = min(
        max_windows, per_source_budget - max(map(len, overlap_items.values()), default=0)
    )
    active_windows = {
        name: value for name, value in (chronological or {}).items()
        if value["before"] > value["floor"]
    }
    prioritize = False
    deferred = []
    if active_windows and max_windows >= RESERVED_HISTORY_WINDOWS:
        live = [row for bundle in bundles for row in bundle["samples"]
                if row.get("origin") == "live"]
        old = [row for bundle in bundles for row in bundle["samples"]
               if row.get("origin") == "backfill"]
        checks = compare_history(live, old)
        prioritize = all(checks[s]["status"] == "verified" for s in PRICE_SEMANTICS)
        if prioritize:
            # Do not chase optional extra pairs while both actual fidelity
            # gates pass and the required historical folds are still empty.
            # Reuse their unused capacity, without raising the total ceiling.
            deferred = [s for s, rows in overlap_items.items() if rows]
            overlap_items = {s: [] for s in PRICE_SEMANTICS}
            history_limit = per_source_budget
    sequential_limit = history_limit
    split_limits = {"train": 0, "validation": 0}
    if prioritize:
        # Both fidelity gates already passed from immutable stored sources:
        # old overlap checks are redundant; spend the freed requests on real
        # chronological folds while retaining the usual old-history slice.
        sequential_limit = min(max_windows, RESERVED_HISTORY_WINDOWS)
    elif active_windows and max_windows >= 2 * RESERVED_HISTORY_WINDOWS:
        # Before fidelity passes, do NOT steal any of the independent
        # overlap checks: they remain essential original-source comparisons.
        # The old allocation gave all remaining requests to sequential
        # backfill (96 overlap + 32 sequential on a 96-window pass), making
        # both chronological cursors permanently 0 even when the *newly*
        # verified overlap later passed. Reuse the existing, bounded history
        # allocation for the required folds without increasing API calls or
        # treating unverified comparisons as model-training eligibility.
        sequential_limit = min(
            RESERVED_HISTORY_WINDOWS,
            max(1, history_limit // 2),
        )
    if active_windows:
        remaining = history_limit - sequential_limit
        if len(active_windows) == 2:
            split_limits["train"] = (2 * remaining + 2) // 3
            split_limits["validation"] = remaining - split_limits["train"]
        elif remaining:
            split_limits[next(iter(active_windows))] = remaining
    attempts = {stage: {source: 0 for source in PRICE_SEMANTICS}
                for stage in ("overlap", "gap_repair", "backfill")}
    if chronological is not None:
        attempts.update({"priority_" + name: {s: 0 for s in PRICE_SEMANTICS}
                         for name in split_limits})
    paused_sources = set()
    archived_windows = _complete_history_windows(bundles, asset=asset)
    collected_windows = set(archived_windows)
    reused = {source: 0 for source in PRICE_SEMANTICS}
    if budget_report is not None:
        budget_report.update({
            "contract_attempt_limit": len(PRICE_SEMANTICS) * per_source_budget + retry_gaps,
            "overlap_contract_limit": overlap_limit,
            "overlap_contracts_selected": {s: len(items) for s, items in overlap_items.items()},
            "allocated_new_window_budget": history_limit,
            "sequential_window_budget": sequential_limit,
            "chronological_window_budgets": split_limits,
            "deferred_verified_comparison_sources": deferred,
            "contract_attempts_by_stage": attempts,
        })
    # Independently establish overlap with actual prospective observations.
    # Missing-first selection advances beyond already restored native bars.
    for source in PRICE_SEMANTICS:
        for identity in overlap_items[source]:
            try:
                attempts["overlap"][source] += 1
                rows, publication = collect_contract(
                    client, source=source, identity=identity, root=root, now=now
                )
                history.extend(rows)
                publications.append(publication)
                closes = timestamp(identity["closes_at"])
                collected_windows.add((source, closes))
                gaps[source].discard(closes.isoformat())
            except (httpx.HTTPError, ValueError, HistoryImportError) as exc:
                failure = source_failure(
                    source, "overlap", exc, window_close=identity["closes_at"]
                )
                errors.append(failure)
                # Missing exact contracts must not block all remaining
                # prospective overlap repairs. A transport/rate-limit failure
                # pauses this source for the REST of the pass, including
                # older-history/gap requests, rather than immediately retrying
                # the same provider in the next phase.
                if failure["retryable"]:
                    paused_sources.add(source)
                    break

    last_closed = datetime.fromtimestamp(int(now.timestamp()) // 900 * 900, UTC)
    cursor = min(timestamp(before), last_closed)
    floor = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days)

    def one_source(source, closes, *, stage):
        nonlocal historical_kalshi, archived_kalshi_failure
        if (source, closes) in collected_windows:
            gaps[source].discard(closes.isoformat())
            if (source, closes) in archived_windows:
                reused[source] += 1
            return False
        if source in paused_sources:
            gaps[source].add(closes.isoformat())
            return True
        opened = closes - timedelta(minutes=15)
        try:
            attempts[stage][source] += 1
            if source == "polymarket":
                from parlay_bot.discord_app.polymarket_watch import market_slug

                event = _json_get(
                    client, f"{GAMMA}/events/slug/{market_slug(asset, 15, opened)}",
                    {}, timeout=8,
                )
                identity = _identity_pm(event, asset=asset, opens=opened)
            else:
                series = "KX" + asset + "15M"
                params = {
                    "series_ticker": series,
                    "min_close_ts": int(closes.timestamp()) - 1,
                    "max_close_ts": int(closes.timestamp()) + 1,
                    "limit": 10,
                }
                live = kalshi_public_json(
                    client, KALSHI + "/markets", params,
                    timeout=8, rate_limit_retries=2, pace_seconds=0.35,
                )
                if not isinstance(live, dict) or not isinstance(live.get("markets"), list):
                    raise HistoryImportError("malformed Kalshi current market page")
                candidates = _exact_kalshi_contracts(
                    live["markets"], series=series, opened=opened, closes=closes
                )
                if not candidates:
                    # The current tier can return other contracts in the queried
                    # close range. Check the archival tier whenever the EXACT
                    # requested contract was absent, not only on an empty page.
                    if archived_kalshi_failure is not None:
                        raise archived_kalshi_failure
                    if historical_kalshi is None:
                        try:
                            historical_kalshi = _archived_kalshi_windows(
                                client, series=series
                            )
                        except (httpx.HTTPError, ValueError, HistoryImportError) as exc:
                            # Avoid walking up to 24 pages again for each gap.
                            archived_kalshi_failure = exc
                            raise
                    candidates = _exact_kalshi_contracts(
                        historical_kalshi.get((opened, closes), []),
                        series=series, opened=opened, closes=closes
                    )
                if not candidates:
                    raise NativeContractAbsent("exact native Kalshi contract unavailable")
                if len(candidates) != 1:
                    raise NativeContractAmbiguous("native Kalshi contract not uniquely bound")
                identity = {
                    "asset": asset, "contract_id": candidates[0]["ticker"],
                    "opens_at": opened.isoformat(), "closes_at": closes.isoformat(),
                }
            rows, publication = collect_contract(
                client, source=source, identity=identity, root=root, now=now
            )
            history.extend(rows)
            publications.append(publication)
            collected_windows.add((source, closes))
            gaps[source].discard(closes.isoformat())
            return False
        except (httpx.HTTPError, ValueError, KeyError, HistoryImportError) as exc:
            failure = source_failure(source, stage, exc, window_close=closes)
            errors.append(failure)
            gaps[source].add(closes.isoformat())
            if failure["retryable"]:
                paused_sources.add(source)
            return bool(failure["retryable"])

    # A rolling, deterministic offset stops a permanently unavailable first
    # gap from monopolizing all future rechecks. All retained gap identities
    # remain visible even if they are not selected by this bounded pass.
    candidates = sorted(
        (timestamp(close), source)
        for source in PRICE_SEMANTICS for close in gaps[source]
        if timestamp(close) <= last_closed
    )
    if candidates and retry_gaps:
        # Step by a full retry batch each six-hour source cycle instead of
        # advancing only one position per day. Otherwise an old gap ledger
        # would repeatedly examine essentially the same dozen contracts.
        six_hour_slot = int(now.timestamp()) // (6 * 3600)
        rotation = (six_hour_slot * retry_gaps) % len(candidates)
        selected = (candidates[rotation:] + candidates[:rotation])[:retry_gaps]
        for close, source in selected:
            if one_source(source, close, stage="gap_repair"):
                # Stop a whole batch immediately on provider throttling.
                break

    def walk(position, *, limit, lower, stage):
        for _ in range(limit):
            opened = position - timedelta(minutes=15)
            if opened < lower:
                break
            transient = False
            for source in PRICE_SEMANTICS:
                transient |= one_source(source, position, stage=stage)
            if transient:
                # Each cursor stays before its own uncompleted window.
                break
            # Retain explicit per-source gaps; never invent missing prices.
            position = opened
        return position

    chronological_progress = {}
    for name, limit in split_limits.items():
        if chronological is None:
            break
        window = chronological[name]
        previous = window["before"]
        window["before"] = walk(previous, limit=limit, lower=max(floor, window["floor"]),
                                stage="priority_" + name)
        chronological_progress[name] = {
            "previous_cursor": previous.isoformat(), "next_cursor": window["before"].isoformat(),
            "floor": window["floor"].isoformat(), "window_budget": limit,
            "windows_advanced": int((previous - window["before"]).total_seconds() // 900),
        }
    cursor = walk(cursor, limit=sequential_limit, lower=floor, stage="backfill")
    if budget_report is not None:
        budget_report["contract_attempts"] = sum(
            count for stage in attempts.values() for count in stage.values()
        )
        budget_report["paused_sources"] = sorted(paused_sources)
        budget_report["reused_archived_windows"] = reused
        budget_report["chronological_recovery"] = chronological_progress
    return history, publications, cursor, errors


async def weekly_inputs(drive, *, asset: str, through, cache: Path, max_windows=96) -> dict:
    bundles, errors = [], []
    if drive is not None:
        cursor = None
        for _ in range(32):
            items, cursor = await drive.read_verified_research_reports(limit=20, page_token=cursor,
                return_next_page=True, name_prefix=BUNDLE_PREFIX + asset + "-")
            for file_id, payload in items:
                bundles.append({**validate_bundle(json.loads(payload)), "_drive_file_id": file_id,
                                "_bundle_sha256": hashlib.sha256(payload).hexdigest()})
            if cursor is None:
                break
        else:
            raise ValueError("XMarket input listing exceeds bounded archive window")
    cache.mkdir(parents=True, exist_ok=True)
    # A local file is not a verified Drive readback. When publishing, never
    # let a staged checkpoint/chunk from a prior failed upload advance the
    # authoritative source cursor or enter the training input set.
    if drive is None:
        for path in cache.glob(f"{BUNDLE_PREFIX}{asset}-*.json"):
            payload = path.read_bytes()
            bundles.append({**validate_bundle(json.loads(payload)),
                            "_bundle_sha256": hashlib.sha256(payload).hexdigest()})
    # Only a committed checkpoint can advance the cursor or retire gaps.
    # Source chunks may be published before a process interruption, but they
    # must never masquerade as an acknowledged progress checkpoint.
    checkpoints = [b for b in bundles if b.get("backfill_checkpoint") is True]
    latest_checkpoint = max(
        checkpoints, key=lambda b: b.get("created_at", ""), default=None
    )
    raw_pending = latest_checkpoint.get("backfill_pending", {}) if latest_checkpoint else {}
    if not isinstance(raw_pending, dict) or set(raw_pending) - set(PRICE_SEMANTICS):
        raise ValueError("invalid XMarket backfill pending-source journal")
    pending = {}
    for source in PRICE_SEMANTICS:
        values = raw_pending.get(source, [])
        if not isinstance(values, list) or len(values) > 9000 or len(set(values)) != len(values):
            raise ValueError("invalid XMarket bounded source-gap journal")
        for close in values:
            t = timestamp(close)
            if t.second or t.microsecond or int(t.timestamp()) % 900:
                raise ValueError("invalid XMarket native gap clock")
        pending[source] = set(values)

    before = (
        timestamp(latest_checkpoint["backfill_before"])
        if latest_checkpoint else
        min(
            [timestamp(b["backfill_before"]) for b in bundles if b.get("backfill_before")]
            or [timestamp(through).replace(second=0, microsecond=0) + timedelta(minutes=5)]
        )
    )
    before = datetime.fromtimestamp(int(before.timestamp()) // 900 * 900, UTC)
    chronological_state, windows = chronological_windows(latest_checkpoint, now=datetime.now(UTC))
    budget = {}
    def collect():
        with httpx.Client(timeout=8, follow_redirects=False) as client:
            return backfill(
                client, asset=asset, bundles=bundles, root=cache / "supplements",
                before=before, max_windows=max_windows, pending=pending,
                budget_report=budget,
                chronological=windows,
            )
    history, publications, next_before, failures = await asyncio.to_thread(collect)
    errors.extend(failures)
    newest = max(bundles, key=lambda b: b.get("created_at", ""), default={})
    bundle = {
        "schema": BUNDLE_SCHEMA, "asset": asset, "samples": history,
        "live_venues": newest.get("live_venues", []), "verification": {},
        "backfill_before": next_before.isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
    }
    # Keep original provider publication before any archive checkpoint is
    # acknowledged, even when there were no source rows in this pass.
    if drive is not None:
        for publication in publications:
            await publish(drive, publication)
    for offset in range(0, len(history), 2000):
        doc = {**bundle, "samples": history[offset:offset + 2000]}
        digest = hashlib.sha256(canonical(doc)).hexdigest()
        path = cache / f"{BUNDLE_PREFIX}{asset}-backfill-{digest[:16]}.json"
        path.write_bytes(canonical(doc))
        if drive is not None:
            await drive.ensure_research_output(
                artifact=_artifact(path, len(doc["samples"])),
                batch_id="xmarket-inputs-" + digest[:24], kind="report",
            )
    # Persist a bounded missing-native-window ledger as a separate, small
    # verified report. Re-run gaps on subsequent passes, independently of new
    # backfills. Never record missing source bars as accepted model inputs.
    journal = {
        **bundle, "samples": [], "backfill_checkpoint": True,
        "chronological_recovery": {
            **chronological_state,
            **{name + "_before": window["before"].isoformat() for name, window in windows.items()},
        },
        "backfill_pending": {
            source: sorted(pending[source]) for source in PRICE_SEMANTICS
        },
        "backfill_pending_counts": {
            source: len(pending[source]) for source in PRICE_SEMANTICS
        },
    }
    checkpoint_bytes = canonical(journal)
    if len(checkpoint_bytes) > 2_000_000:
        raise ValueError("XMarket pending source-gap journal exceeds bounded report budget")
    digest = hashlib.sha256(checkpoint_bytes).hexdigest()
    path = cache / f"{BUNDLE_PREFIX}{asset}-progress-{digest[:16]}.json"
    path.write_bytes(checkpoint_bytes)
    if drive is not None:
        await drive.ensure_research_output(
            artifact=_artifact(path, 1),
            batch_id="xmarket-inputs-" + digest[:24], kind="report",
        )
    combined = combine([*bundles, bundle], errors=errors)
    combined["backfill_progress"] = {
        **budget,
        "previous_cursor": before.isoformat(),
        "next_cursor": next_before.isoformat(),
        "windows_advanced": max(
            0, int((before - next_before).total_seconds() // 900)
        ),
        "new_window_budget": max_windows,
        "gap_retry_budget": 12,
        "pending_by_source": {
            source: len(pending[source]) for source in PRICE_SEMANTICS
        },
        "recovered_native_points": len(history),
        "all_history_verified": False,
    }
    return combined




async def weekly_inputs_once(drive, *, asset: str, through, cache: Path,
                             max_windows=96) -> dict:
    """One verified native-source acquisition per asset/archive-job input clock.

    The archive command trains 5m/15m/60m in separate Python processes.
    Without a local snapshot each process re-fetches the same independent
    native histories, multiplying public Kalshi requests and possibly
    comparing models against different upstream source observations.

    This is a *within-job* cache only, never an alternative to verified
    Drive restore, prospective source receipts or fitted-model gates.
    Reusing a corrupted/stale cache fails closed rather than changing
    frozen source inputs partway through the asset's horizon grid.
    """
    if asset not in ("BTC", "ETH", "SOL", "XRP"):
        raise ValueError("unsupported XMarket training asset")
    through_clock = timestamp(through).isoformat()
    key = hashlib.sha256(through_clock.encode()).hexdigest()[:16]
    snapshot = cache.parent / "xmarket-training-snapshots" / f"{asset}-{key}.json"
    if snapshot.is_file():
        doc = load_local_inputs(snapshot, asset=asset)
        if (doc.get("asset") != asset or doc.get("trained_through") != through_clock
                or not isinstance(doc.get("verification"), dict)
                or not isinstance(doc.get("errors"), list)
                or not isinstance(doc.get("receipts"), list)):
            raise ValueError("XMarket per-asset training snapshot identity mismatch")
        saved_sha = doc.get("source_snapshot_sha256")
        body = {k: v for k, v in doc.items() if k != "source_snapshot_sha256"}
        if not isinstance(saved_sha, str) or hashlib.sha256(canonical(body)).hexdigest() != saved_sha:
            raise ValueError("XMarket per-asset training snapshot hash mismatch")
        return doc

    data = await weekly_inputs(drive, asset=asset, through=through,
                               cache=cache, max_windows=max_windows)
    body = {"schema": "rival-xmarket-training-inputs-v1", "asset": asset,
            "trained_through": through_clock, **data}
    digest = hashlib.sha256(canonical(body)).hexdigest()
    doc = {**body, "source_snapshot_sha256": digest}
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    temporary = snapshot.with_suffix(".json.pending")
    temporary.write_bytes(canonical(doc))
    temporary.replace(snapshot)
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(description="Restore/verify/backfill XMarket native history")
    parser.add_argument("--asset", required=True, choices=("BTC", "ETH", "SOL", "XRP"))
    parser.add_argument("--through", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--max-windows", type=int, default=96)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    if not 0 <= args.max_windows <= 8640:
        parser.error("max-windows must be 0..8640")
    async def run():
        from parlay_bot.config import Settings
        from parlay_bot.research.publish import _drive
        drive = _drive(Settings()) if args.publish else None
        try:
            with TemporaryDirectory() as work:
                inputs = await weekly_inputs(drive, asset=args.asset, through=args.through,
                                              cache=Path(work), max_windows=args.max_windows)
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_bytes(canonical({"schema": "rival-xmarket-training-inputs-v1", "asset": args.asset, **inputs}))
                print(json.dumps({"samples": len(inputs["samples"]), "verification": inputs["verification"],
                                  "errors": inputs["errors"]}))
        finally:
            if drive is not None:
                await drive.aclose()
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def export_market_probabilities(inputs: dict, *, asset: str | None = None) -> dict:
    """Contract-v2 export of the xmarket input store (FACTORY-SPEC step 3).

    Promotes the xmarket family's private input path to a general
    feature-contract input: per source, the (at, observed_at, price)
    implied Up/Yes probability points, oldest first. A point is only
    knowable at decision time t when at <= t AND observed_at <= t; the
    contract-v2 builder enforces both, this export only shapes the data.
    """
    out: dict[str, list[dict]] = {"polymarket": [], "kalshi": []}
    for row in inputs.get("samples", ()):
        source = row.get("source")
        if source not in out:
            continue
        if asset is not None and row.get("asset") != asset:
            continue
        out[source].append({
            "at": row["at"], "observed_at": row["observed_at"],
            "price": float(row["price"]),
        })
    for points in out.values():
        points.sort(key=lambda p: (p["at"], p["observed_at"]))
    return out
