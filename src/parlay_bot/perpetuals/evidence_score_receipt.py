"""Bounded, read-only incumbent Brier evidence for RivaL Evidence Board.

Reads already-settled, causal, paired forecast/baseline rows. No schema
initialization, backfills, writes, training, predictions, or new network calls.
"""
from __future__ import annotations

import json
import math
import sys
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
            # Optional market reference (Step 4.5 addition): a row may
            # carry the market's own Brier on the same target. It is
            # never required and never fabricated — a scope publishes a
            # market gain only when every paired row carries one.
            market = row.get("market_brier")
            if market is not None:
                market = float(market)
                if not (math.isfinite(market) and 0 <= market <= 1):
                    market = None
            if key not in unique or issued < unique[key][0]:
                unique[key] = (issued, model, baseline, opened, market)
        except (KeyError, TypeError, ValueError):
            continue
    scores = defaultdict(list)
    for key, (issued, model, baseline, opened, market) in unique.items():
        lead = (opened + timedelta(minutes=TARGET_CANDLE_MINUTES) - issued).total_seconds()
        scores[key[3]].append((model, baseline, lead, issued >= opened, market))
    results = []
    for horizon in HORIZONS:
        pairs = scores.get(horizon, [])
        if not pairs:
            continue
        n = len(pairs)
        market_gain = None
        if all(x[4] is not None for x in pairs):
            market_gain = round(
                sum(x[4] for x in pairs) / n - sum(x[0] for x in pairs) / n, 6)
        results.append({
            "asset": asset, "horizon": horizon, "paired_outcomes": n,
            "model_brier": round(sum(x[0] for x in pairs) / n, 6),
            "baseline_brier": round(sum(x[1] for x in pairs) / n, 6),
            # Three-layer baseline architecture (2026-12-01): the market
            # gain is the headline where a real reference exists, else
            # null — displays must say "no market reference", never
            # substitute another pairing. Champion fields are filled by
            # read_scores() from the champion registry when it exists;
            # until then they publish as explicit nulls.
            "market_gain": market_gain,
            "champion_family": None,
            "champion_promoted_at": None,
            "champion_market_gain": None,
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


def _attach_champions(store, scopes: list[dict],
                        slots_by_scope: dict) -> None:
    """Fill champion fields from the Step 4.5 champion registry.

    The registry reader (``FamilyPromotion.champion``) lands with the
    baseline rework; until it exists — or whenever a slot has no
    promoted champion — the fields stay explicit nulls and displays
    render "Champion: none — market only". A scope aggregates several
    venue slots, so a champion is published only when every slot in
    the scope agrees on one family. Any failure leaves nulls: a board
    field must never guess a champion.
    """
    try:
        from parlay_bot.perpetuals.family_governance import FamilyPromotion

        champion = getattr(FamilyPromotion, "champion", None)
        if not callable(champion):
            return
        promotion = FamilyPromotion(store)
        for scope in scopes:
            found: dict[str, object] = {}
            slots = slots_by_scope.get(
                (scope["asset"], scope["horizon"]), ())
            try:
                for venue, contract, quote in slots:
                    result = promotion.champion(
                        asset=scope["asset"], venue=venue,
                        contract=contract, quote=quote,
                        horizon=scope["horizon"])
                    # champion() is a record read: it also returns a
                    # demoted champion's last reign. Only a sitting
                    # champion (status promoted_paper) may publish.
                    if (isinstance(result, dict) and result.get("family")
                            and result.get("status", "promoted_paper")
                            == "promoted_paper"):
                        found[str(result["family"])] = result.get("promoted_at")
            except Exception:  # noqa: BLE001 - one scope must not sink the read
                found = {}
            if len(found) == 1:
                family, promoted_at = next(iter(found.items()))
                scope["champion_family"] = family
                scope["champion_promoted_at"] = (
                    promoted_at if isinstance(promoted_at, str) else None)
    except Exception:  # noqa: BLE001 - registry absent: nulls stand
        return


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
    slots_by_scope: dict = {}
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
                    slots_by_scope[(asset, horizon)] = {
                        (row["venue"], row["contract"], row["quote"])
                        for row in rows}
                    scopes.extend(summarize_rows(asset, rows))
                except Exception:  # noqa: BLE001 - isolate each asset/horizon read
                    failures += 1
        _attach_champions(store, scopes, slots_by_scope)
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


def _stream_scopes(report: dict) -> None:
    """Live stream relay (LIVE-RELAY-SPEC.md): this reader computes the
    per-scope grading/promotion state, so it is the scopes emit owner.
    One-shot flush before exit; env-gated and dark by default; a stream
    failure never touches the report this process exists to print.

    The stream cache keys a scope by its ``id`` (the collector's
    BoardLiveDO uses the same rule), and the printed report's scope
    shape carries no id — so each emitted payload is a copy with the
    stable ``asset|horizon`` id attached. The printed report is never
    mutated.
    """
    try:
        from parlay_bot.perpetuals import live_stream

        streamer = live_stream.build_from_env(spool=False)
        if streamer is None:
            return
        live_stream.configure(streamer)
        for scope in report.get("scopes") or []:
            if not isinstance(scope, dict):
                continue
            asset, horizon = scope.get("asset"), scope.get("horizon")
            if not asset or horizon is None:
                continue
            live_stream.emit(
                "scopes", scope={**scope, "id": f"{asset}|{horizon}"})
        streamer.flush_once()
    except Exception:  # noqa: BLE001 - the printed report is the
        # product; a stream failure is noted on stderr only, never in it
        print("live stream scopes emit failed", file=sys.stderr)
    finally:
        try:
            from parlay_bot.perpetuals import live_stream

            live_stream.configure(None)
        except Exception:  # noqa: BLE001
            print("live stream cleanup failed", file=sys.stderr)


def main() -> int:
    try:
        report = read_scores()
    except Exception:  # noqa: BLE001
        report = {"status": "unavailable", "scopes": []}
    _stream_scopes(report)
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
