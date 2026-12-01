"""Daily cross-sectional track for M2a/M6 (FACTORY-SPEC.md §3.4, step 7).

The daily track ranks the four assets against each other once per UTC
day by perp-context features (funding, basis) and labels each asset by
the sign of its 24h forward return versus the cross-sectional median.

Discipline:
- Data-readiness gate: the track activates only when
  ``perp_market_contexts`` holds >= 28 distinct days for >= 3 venues.
  Until then the sweep logs ``daily_track: insufficient_context_history``
  and skips -- no synthetic history, no backfill dressed as live data.
- Point-in-time: a day's features come only from contexts observed at
  or before that day's decision stamp (00:00 UTC).
- Purge: rows whose 24h label window crosses a split boundary belong
  to neither side; ``split_rows`` drops the boundary day explicitly.
- Grading reuses Path B's FamilyPromotion math verbatim on the daily
  slot (150 windows / 21 days / 50 trades / 0.80 coverage); this module
  only builds labels and the ranking evaluation -- it adapts no gate.
"""

from __future__ import annotations

from datetime import datetime, timedelta

ASSETS = ("BTC", "ETH", "SOL", "XRP")
MIN_CONTEXT_DAYS = 28
MIN_CONTEXT_VENUES = 3


def context_readiness(history: dict) -> dict:
    """Readiness verdict from market_store.context_history output."""
    venues_ready = int(history.get("venues_with_28_days", 0))
    ready = venues_ready >= MIN_CONTEXT_VENUES
    return {
        "ready": ready,
        "venues_with_28_days": venues_ready,
        "max_days": int(history.get("max_days", 0)),
        "reason": None if ready else "daily_track: insufficient_context_history",
    }


def _asset_of(contract: str) -> str | None:
    for asset in ASSETS:
        if str(contract).upper().startswith(asset):
            return asset
    return None


def _day(value) -> str:
    return str(value)[:10]


def _as_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def build_daily_rows(contexts: list[dict], closes: dict[str, dict[str, float]]) -> list[dict]:
    """One row per (day, asset) with point-in-time features and label.

    contexts: raw perp_market_contexts rows (any venue) -- the day's
    features are the cross-venue mean funding/basis from the latest
    observation at or before the day's 00:00 UTC stamp.
    closes: {asset: {"YYYY-MM-DD": close}} daily closes; the label is
    the sign of the next day's return vs the cross-sectional median.
    Days without a next-day close for every ranked asset are unlabeled
    and excluded.
    """
    # Point-in-time: the features for day D come from the latest
    # observation at or before D's 00:00 UTC decision stamp -- never
    # from an observation later that day.
    parsed = []
    for row in contexts:
        asset = _asset_of(row["contract"])
        if asset is None:
            continue
        parsed.append((asset, _as_dt(row["observed_at"]), row))
    parsed.sort(key=lambda item: item[1])
    days = sorted({close_day for series in closes.values() for close_day in series})
    by_asset_day: dict[tuple[str, str], dict] = {}
    latest: dict[tuple[str, str], dict] = {}  # (asset, venue) -> features
    cursor = 0
    for day in days:
        stamp = _as_dt(f"{day}T00:00:00+00:00")
        while cursor < len(parsed) and parsed[cursor][1] <= stamp:
            asset, _, row = parsed[cursor]
            latest[(asset, str(row["venue"]))] = {
                "funding": float(row["funding_rate"]),
                "basis": (float(row["mark_price"]) - float(row["oracle_price"]))
                         / float(row["oracle_price"]),
                "observed_at": str(row["observed_at"]),
            }
            cursor += 1
        for asset in ASSETS:
            venue_rows = [f for (a, _), f in latest.items() if a == asset]
            if not venue_rows:
                continue
            by_asset_day[(asset, day)] = {
                "funding": sum(f["funding"] for f in venue_rows) / len(venue_rows),
                "basis": sum(f["basis"] for f in venue_rows) / len(venue_rows),
                "observed_at": max(f["observed_at"] for f in venue_rows),
            }
    rows: list[dict] = []
    for day in days:
        nxt = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
        returns: dict[str, float] = {}
        for asset in ASSETS:
            series = closes.get(asset, {})
            if day in series and nxt in series and series[day] > 0:
                returns[asset] = series[nxt] / series[day] - 1.0
        if len(returns) < 3:
            continue
        ordered = sorted(returns.values())
        median = ordered[len(ordered) // 2] if len(ordered) % 2 else (
            ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
        for asset, fwd in returns.items():
            features = by_asset_day.get((asset, day))
            if features is None:
                continue
            rows.append({
                "day": day, "asset": asset,
                "funding": features["funding"], "basis": features["basis"],
                "context_observed_at": features["observed_at"],
                "forward_return": fwd,
                "label_up": 1 if fwd > median else 0,
            })
    return rows


def split_rows(rows: list[dict], *, train_end: str, test_start: str) -> dict:
    """Chronological split with the boundary day purged from both sides.

    A row dated ``train_end`` has a label window ending on
    ``test_start`` when the two are consecutive days; it is dropped so
    no label crosses the boundary.
    """
    train = [r for r in rows if r["day"] < train_end]
    test = [r for r in rows if r["day"] >= test_start]
    purged = [r for r in rows if train_end <= r["day"] < test_start]
    return {"train": train, "test": test, "purged": purged}


def evaluate_ranking(rows: list[dict], *, feature: str = "basis",
                     extreme_quantile: float = 0.9) -> dict:
    """Tercile ranking evaluation + funding-extremes flag summary.

    The ranking variant (M2a) goes long the top tercile by ``feature``
    and short the bottom tercile, one decision per day; the spread is
    the mean forward-return difference. The M6 summary reports the
    forward returns on days an asset's funding sat above the
    ``extreme_quantile`` of the observed funding distribution (the
    contrarian flag), episode-collapsed by day.
    """
    by_day: dict[str, list[dict]] = {}
    for row in rows:
        by_day.setdefault(row["day"], []).append(row)
    spreads = []
    for day, group in sorted(by_day.items()):
        if len(group) < 3:
            continue
        ranked = sorted(group, key=lambda r: r[feature])
        third = max(1, len(ranked) // 3)
        bottom = ranked[:third]
        top = ranked[-third:]
        spreads.append(
            sum(r["forward_return"] for r in top) / len(top)
            - sum(r["forward_return"] for r in bottom) / len(bottom))
    fundings = sorted(r["funding"] for r in rows)
    threshold = fundings[int(extreme_quantile * (len(fundings) - 1))] if fundings else None
    extreme = [r for r in rows if threshold is not None and r["funding"] >= threshold]
    return {
        "days": len(spreads),
        "mean_spread": (sum(spreads) / len(spreads)) if spreads else None,
        "positive_days": sum(1 for s in spreads if s > 0),
        "funding_extreme_threshold": threshold,
        "funding_extreme_rows": len(extreme),
        "funding_extreme_mean_forward_return": (
            sum(r["forward_return"] for r in extreme) / len(extreme)) if extreme else None,
    }
