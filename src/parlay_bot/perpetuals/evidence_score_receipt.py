"""Bounded, read-only incumbent Brier evidence for RivaL Evidence Board.

Reads already-settled, causal, paired forecast/baseline rows. No schema
initialization, backfills, writes, training, predictions, or new network calls.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta

MARKER = "RIVAL_PAIRED_SCORE_RECEIPT="
MODEL = "prospective-logistic-persistent-v3"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS = (5, 15, 60)
SAMPLE_LIMIT_PER_SCOPE = 500
SAMPLING_POLICY = "per-asset-horizon-close-v3"
TARGET_CANDLE_MINUTES = 5


def _causal_clock(row: dict) -> tuple[datetime, datetime] | None:
    """Use the engine's outcome clock, not the target candle's opening.

    forward_audit issues against the close of a five-minute target candle
    for every horizon (including 15/60m offsets). Its production deadline
    is target_open + 5m. A call inside that candle is still prospective,
    with less lead time; never describe it as a full-window-ahead call.
    """
    try:
        issued = datetime.fromisoformat(str(row["issued_at"]))
        opened = datetime.fromisoformat(str(row["target_opened_at"]))
        if issued.utcoffset() is None or opened.utcoffset() is None:
            return None
        issued, opened = issued.astimezone(UTC), opened.astimezone(UTC)
        closes = opened + timedelta(minutes=TARGET_CANDLE_MINUTES)
        if issued >= closes:
            return None
        if row.get("settled_at") is not None:
            settled = datetime.fromisoformat(str(row["settled_at"]))
            if settled.utcoffset() is None or settled < closes:
                return None
        return issued, opened
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def summarize_rows(asset: str, rows: list[dict]) -> list[dict]:
    """Source-paired observations, deduplicated by exact contract and target."""
    if asset not in ASSETS:
        raise ValueError("unsupported asset")
    unique = {}
    for row in rows:
        try:
            clock = _causal_clock(row)
            if clock is None:
                continue
            issued, opened = clock
            horizon = row["horizon_minutes"]
            key = (row["venue"], row["contract"], row["quote"],
                   horizon, opened.isoformat())
            model = float(row["model_brier"])
            baseline = float(row["baseline_brier"])
            if (type(horizon) is not int or horizon not in (5, 15, 60)
                    or not (math.isfinite(model) and math.isfinite(baseline))
                    or not (0 <= model <= 1 and 0 <= baseline <= 1)):
                continue
            if key not in unique or issued < unique[key][0]:
                unique[key] = (issued, model, baseline, opened)
        except (KeyError, TypeError, ValueError):
            continue
    scores = defaultdict(list)
    for key, (issued, model, baseline, opened) in unique.items():
        lead = (opened + timedelta(minutes=TARGET_CANDLE_MINUTES) - issued).total_seconds()
        scores[key[3]].append((model, baseline, lead, issued >= opened))
    results = []
    for horizon in HORIZONS:
        pairs = scores.get(horizon, [])
        if not pairs:
            continue
        n = len(pairs)
        results.append({
            "asset": asset, "horizon": horizon, "paired_outcomes": n,
            "model_brier": round(sum(x[0] for x in pairs) / n, 6),
            "baseline_brier": round(sum(x[1] for x in pairs) / n, 6),
            "sample_bounded": True, "after_cost_qualified": False,
            "model_version": MODEL,
            "sampling_policy": SAMPLING_POLICY,
            "unique_target_windows": len({key[4] for key in unique if key[3] == horizon}),
            "venue_count": len({key[0] for key in unique if key[3] == horizon}),
            "within_target_candle_pairs": sum(int(x[3]) for x in pairs),
            "minimum_lead_seconds": round(min(x[2] for x in pairs), 3),
            "outcome_clock": "target_5m_candle_close",
        })
    return results


def attach_champions(scopes: list[dict], champions: list[dict]) -> list[dict]:
    """Add Step 4.5 champion fields to receipt scopes (additive only).

    ``champions`` are champion-registry records shaped {asset,
    horizon_minutes, venue, contract, quote, family, promoted_at} for
    slots currently holding a promoted champion. A receipt scope is
    (asset, horizon) and spans venues, so the scope carries the full
    per-slot list, plus a single ``champion_family`` /
    ``champion_promoted_at`` only when the championed slots agree on one
    family (promoted_at is then the earliest of theirs) — otherwise both
    are null. No existing scope field is changed; a scope with no
    champion states it with nulls, which the board renders as
    "Champion: none — market only". The v3 section this receipt publishes
    is the frozen historical comparator under the three-layer baseline;
    it is not the bar any challenger must clear.
    """
    by_scope: dict[tuple, list[dict]] = defaultdict(list)
    for record in champions:
        by_scope[(record["asset"], record["horizon_minutes"])].append(record)
    for scope in scopes:
        slots = by_scope.get((scope["asset"], scope["horizon"]), [])
        scope["champion_slots"] = slots
        families = {slot["family"] for slot in slots}
        if len(families) == 1:
            scope["champion_family"] = families.pop()
            scope["champion_promoted_at"] = min(
                slot["promoted_at"] for slot in slots)
        else:
            scope["champion_family"] = None
            scope["champion_promoted_at"] = None
    return scopes


def _champion_records(store, now: datetime) -> list[dict]:
    """Read the champion registry for the receipt; fail soft to none.

    The registry table (and its Step 4.5 columns) may not exist yet on a
    database the reworked bot has not initialized; a receipt must still
    publish, with every scope honestly champion-less.
    """
    try:
        with store.connect() as conn:
            exists = conn.execute(
                "SELECT to_regclass(?) AS tab", ("rival_family_promotion",)
            ).fetchone()["tab"]
            if not exists:
                return []
            rows = conn.execute(
                """SELECT asset,horizon_minutes,venue,contract,quote,
                          selected_family,promoted_at
                   FROM rival_family_promotion
                   WHERE status='promoted_paper'
                     AND selected_family IS NOT NULL"""
            ).fetchall()
        return [{
            "asset": row["asset"], "horizon_minutes": row["horizon_minutes"],
            "venue": row["venue"], "contract": row["contract"],
            "quote": row["quote"], "family": row["selected_family"],
            "promoted_at": row["promoted_at"],
        } for row in rows]
    except Exception:  # noqa: BLE001 - the receipt degrades, never dies
        return []


def _scope_rows(conn, asset: str, horizon: int, now: datetime) -> list[dict]:
    """Bound each asset/horizon separately; busy horizons cannot hide others.

    The asset/horizon/issuance index bounds this read. Venue observations
    remain descriptive source pairs, not independent trades or outcomes.
    """
    if asset not in ASSETS or horizon not in HORIZONS:
        raise ValueError("unsupported scoring scope")
    result = conn.execute(
        """SELECT venue,contract,quote,horizon_minutes,issued_at,
                  target_opened_at,settled_at,model_brier,baseline_brier
           FROM perp_forward_audit
           WHERE asset=? AND horizon_minutes=? AND model_version=?
             AND issued_at>=? AND issued_at<=?
             AND settled_at IS NOT NULL AND settled_at<=?
             AND outcome_up IN (0,1)
             AND model_brier BETWEEN 0 AND 1
             AND baseline_brier BETWEEN 0 AND 1
             AND settled_at > issued_at
           ORDER BY issued_at DESC,venue,contract,quote,target_opened_at
           LIMIT ?""",
        (asset, horizon, MODEL, (now - timedelta(hours=24)).isoformat(),
         now.isoformat(), now.isoformat(), SAMPLE_LIMIT_PER_SCOPE),
    ).fetchall()
    return [dict(row) for row in result if _causal_clock(dict(row)) is not None]


def read_scores() -> dict:
    """Never call any initialize()/create method on the production database."""
    from parlay_bot.config import Settings
    from parlay_bot.storage.hot import PostgresHotStore

    settings = Settings()
    if (settings.rival_storage_backend != "postgres"
            or settings.rival_database_url is None):
        return {"status": "unavailable", "reason": "postgres_unavailable",
                "scopes": []}
    store = PostgresHotStore(settings.rival_database_url.get_secret_value())
    now = datetime.now(UTC)
    scopes = []
    failures = 0
    try:
        for asset in ASSETS:
            for horizon in HORIZONS:
                try:
                    with store.connect() as conn:
                        exists = conn.execute(
                            "SELECT to_regclass(?) AS tab", ("perp_forward_audit",)
                        ).fetchone()["tab"]
                        if not exists:
                            return {"status": "unavailable",
                                    "reason": "table_not_initialized", "scopes": []}
                        rows = _scope_rows(conn, asset, horizon, now)
                    scopes.extend(summarize_rows(asset, rows))
                except Exception:  # noqa: BLE001 - isolate each asset/horizon read
                    failures += 1
        attach_champions(scopes, _champion_records(store, now))
        return {
            "status": "observed" if scopes and not failures else
                      "partial" if scopes else "unavailable" if failures else "no_pairs",
            "source": "postgres_perp_forward_audit",
            "captured_at": now.isoformat(),
            "window_hours": 24, "sample_limit_per_scope": SAMPLE_LIMIT_PER_SCOPE,
            "expected_scopes": len(ASSETS) * len(HORIZONS),
            "failed_scopes": failures, "scopes": scopes,
            "sample_unit": "venue_contract_target",
            "sampling_policy": SAMPLING_POLICY,
            "proper_scoring": "brier_lower_is_better",
            "after_cost_qualified": False,
            "no_statistical_superiority_claim": True,
        }
    finally:
        store.close()


def main() -> int:
    try:
        report = read_scores()
    except Exception:  # noqa: BLE001
        report = {"status": "unavailable", "scopes": []}
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
