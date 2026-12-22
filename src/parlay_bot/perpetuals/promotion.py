"""Closed-loop model promotion: a challenger earns the live signal path.

The multi-venue fused challenger used to be shadow-only by a hardcoded
log line: its results could never become live signals, and nothing in
the signal path read governance. Promotion closes that loop with two
paired proofs, both on the challenger's own settled history:

- Paired forward Brier: the challenger's fused probability against the
  incumbent live probability on the SAME unique target windows, screened
  by the same governance rules as review_model (100 targets, 7 days,
  minimum gain, 80% positive days, positive day-block stress bound).
- Paired after-cost proof: same-venue quote-shadow windows where both
  the challenger and the incumbent priced the same book. A window only
  counts as trading evidence when a model actually took a position
  (directional strength at or above the 56% trade threshold); a window
  where both models stayed in cash proves nothing and never counts
  toward promotion. Promotion needs at least 20 real challenger trades
  and a positive paired after-cost improvement: each traded window's
  gross minus the house conservative per-trade cost, with cash windows
  contributing zero, averaged over all paired windows.

Promotion is per (asset, horizon): twelve independent slots. A slot serves
the challenger only while its latest promotion row says "promoted", for
the current challenger model version, and fresh (evaluated within 48h).
Anything else serves the incumbent live model. A stale or failed
evaluation therefore fails safe to the incumbent, never to a challenger.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.governance import score_paired_forward
from parlay_bot.perpetuals.multi_exchange import (
    ASSETS,
    HORIZONS,
    MultiExchangeResearch,
)
from parlay_bot.perpetuals.multi_exchange import (
    MODEL as MULTI_MODEL,
)
from parlay_bot.perpetuals.profit_proof import COST_SCENARIOS
from parlay_bot.perpetuals.watch_evidence import day_block_watch_evidence

_LOG = logging.getLogger(__name__)

MIN_QUOTE_WINDOWS = 20
MIN_QUOTE_TRADES = 20
# Rows per fetchmany chunk when streaming the evaluation reads (the #727
# pattern): aggregates accumulate incrementally in the query's own row
# order, so the recorded promotion row is byte-identical to the fetchall
# version while the peak materialization drops to one chunk.
SCORECARD_FETCH_CHUNK = 2000
PROMOTION_FRESHNESS = timedelta(hours=48)
# The multi quote shadow's gross already embeds the quoted spread (entry
# at the ask, exit at the bid). The cost subtracted here is the house's
# conservative beyond-spread per-trade cost from the legacy profit proof.
TRADE_COST_BPS = dict(COST_SCENARIOS)["conservative"]


def initialize(store) -> None:
    with store.connect() as conn:
        conn.executescript(
            """CREATE TABLE IF NOT EXISTS perp_model_promotion (
                 asset TEXT NOT NULL,
                 horizon_minutes INTEGER NOT NULL,
                 engine TEXT NOT NULL,
                 model_version TEXT NOT NULL,
                 evaluated_at TEXT NOT NULL,
                 unique_target_windows INTEGER NOT NULL,
                 calendar_days INTEGER NOT NULL,
                 paired_gain DOUBLE PRECISION,
                 challenger_brier DOUBLE PRECISION,
                 incumbent_brier DOUBLE PRECISION,
                 quote_windows INTEGER NOT NULL,
                 challenger_gross_bps DOUBLE PRECISION,
                 incumbent_gross_bps DOUBLE PRECISION,
                 status TEXT NOT NULL,
                 reason TEXT NOT NULL,
                 PRIMARY KEY (asset, horizon_minutes, evaluated_at)
               );
               CREATE INDEX IF NOT EXISTS idx_perp_model_promotion_latest
                 ON perp_model_promotion (asset, horizon_minutes, evaluated_at);
            """
        )
        columns = store.database.column_names(conn, "perp_model_promotion")
        for column, definition in (
            ("challenger_trades", "INTEGER"),
            ("incumbent_trades", "INTEGER"),
            ("challenger_net_bps", "DOUBLE PRECISION"),
            ("incumbent_net_bps", "DOUBLE PRECISION"),
            ("proof_detail", "TEXT"),
        ):
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE perp_model_promotion ADD COLUMN "
                    f"{column} {definition}"
                )


def _fmt_bps(value) -> str:
    return f"{value:.1f}" if value is not None else "none"


def _proof_detail(full: dict) -> dict:
    """Every long-proof sub-leg value, persisted on the promotion
    record so any verdict can be re-examined later. The held reason
    used to carry only the passing numbers and discard the failing
    sub-leg values entirely (the N1 margins lesson, 2026-12-21)."""
    calibration = full["calibration"]
    return {
        "settled_windows": full["settled"],
        "days": full["days"],
        "brier_improvement": full["brier_improvement"],
        "calibration_status": calibration["status"],
        "calibration_unique_windows": calibration.get("unique_windows"),
        "calibration_utc_days": calibration.get("utc_days"),
        "calibration_ece": calibration.get("ece"),
        "calibration_day_block_lower": calibration.get("day_block_lower"),
        "calibration_positive_days": calibration.get("positive_days"),
        "quote_pairs": full["quote_pairs"],
        "quote_coverage": full["quote_coverage"],
        "after_cost": full["after_cost"],
        "daily_stress": full["daily_stress"],
        "model_advantage_qualified": full["model_advantage_qualified"],
        "cost_advantage_qualified": full["cost_advantage_qualified"],
        "shadow_candidate_qualified": full["shadow_candidate_qualified"],
    }


def _long_proof_reason(full: dict) -> str:
    """Name the long proof's deciding sub-leg values in the reason."""
    conservative = full["after_cost"].get("conservative", {})
    severe = full["after_cost"].get("severe", {})
    conservative_daily = full["daily_stress"].get("conservative", {})
    severe_daily = full["daily_stress"].get("severe", {})
    return (
        "long_proof: "
        f"cost_advantage={full['cost_advantage_qualified']}; "
        f"conservative challenger_net="
        f"{_fmt_bps(conservative.get('challenger_mean_net_bps'))} "
        f"lower={_fmt_bps(conservative_daily.get('challenger_lower'))} "
        f"positive_days={conservative_daily.get('positive_days')}"
        f"/{conservative_daily.get('days')}; "
        f"severe challenger_net="
        f"{_fmt_bps(severe.get('challenger_mean_net_bps'))} "
        f"incumbent_net={_fmt_bps(severe.get('incumbent_mean_net_bps'))} "
        f"incremental_lower="
        f"{_fmt_bps(severe_daily.get('incremental_lower'))}; "
    )


def _utc(value: str) -> datetime:
    instant = datetime.fromisoformat(str(value))
    if instant.utcoffset() is None:
        raise ValueError("promotion clock requires timezone")
    return instant.astimezone(UTC)


def evaluate_promotion(
    store,
    *,
    asset: str,
    horizon: int,
    now: datetime | None = None,
) -> dict:
    """Evaluate one slot. Returns the promotion row that was recorded."""
    if asset not in ASSETS or horizon not in HORIZONS:
        raise ValueError("unknown promotion market")
    stamp = now or datetime.now(UTC)
    if stamp.utcoffset() is None:
        raise ValueError("promotion clock requires timezone")
    stamp = stamp.astimezone(UTC)
    initialize(store)

    def _traded(probability: float) -> bool:
        # Mirrors the shadow ledger's trade rule: a directional strength
        # below 56% takes no position and records zero gross.
        return probability <= 0.44 or probability >= 0.56

    def _net(gross: float, traded: bool) -> float:
        return gross - TRADE_COST_BPS if traded else 0.0

    # Both reads stream in SCORECARD_FETCH_CHUNK chunks (the #727
    # pattern). `recent` keeps the query's ORDER BY order for the paired
    # audit, and every quote aggregate accumulates in row order, so the
    # recorded promotion row is byte-identical to the fetchall version.
    recent = []
    quote_windows = 0
    challenger_trades = incumbent_trades = 0
    challenger_gross_sum = incumbent_gross_sum = 0.0
    challenger_net_sum = incumbent_net_sum = 0.0
    with store.connect() as conn:
        cursor = conn.execute(
            """SELECT target_opened_at,challenger_brier,incumbent_brier
               FROM perp_multi_forward
               WHERE asset=? AND horizon_minutes=? AND model_version=?
                 AND settled_at IS NOT NULL AND outcome_up IN (0,1)
                 AND issued_at>=? AND issued_at<=?
               ORDER BY target_opened_at""",
            (
                asset,
                horizon,
                MULTI_MODEL,
                (stamp - timedelta(days=14)).isoformat(),
                stamp.isoformat(),
            ),
        )
        while True:
            chunk = cursor.fetchmany(SCORECARD_FETCH_CHUNK)
            if not chunk:
                break
            for row in chunk:
                if _utc(row["target_opened_at"]) >= stamp - timedelta(days=7):
                    recent.append((
                        str(row["target_opened_at"]),
                        float(row["challenger_brier"]),
                        float(row["incumbent_brier"]),
                    ))
        cursor = conn.execute(
            """SELECT q.challenger_gross_bps,q.incumbent_gross_bps,
                      e.probability_up,e.reference_probability_up
               FROM perp_multi_quote_shadow AS q
               JOIN perp_multi_forward AS e
                 ON e.asset=q.asset AND e.horizon_minutes=q.horizon_minutes
                AND e.target_opened_at=q.target_opened_at
               WHERE e.asset=? AND e.horizon_minutes=?
                 AND e.model_version=? AND q.state='EXIT_QUOTED'
                 AND e.settled_at IS NOT NULL AND e.outcome_up IN (0,1)
                 AND e.settled_at<=?
                 AND e.issued_at>=? AND e.issued_at<=?""",
            (
                asset,
                horizon,
                MULTI_MODEL, stamp.isoformat(),
                (stamp - timedelta(days=7)).isoformat(),
                stamp.isoformat(),
            ),
        )
        while True:
            chunk = cursor.fetchmany(SCORECARD_FETCH_CHUNK)
            if not chunk:
                break
            for row in chunk:
                quote_windows += 1
                challenger = _traded(float(row["probability_up"]))
                incumbent = _traded(float(row["reference_probability_up"]))
                challenger_trades += challenger
                incumbent_trades += incumbent
                challenger_gross_sum += float(row["challenger_gross_bps"])
                incumbent_gross_sum += float(row["incumbent_gross_bps"])
                challenger_net_sum += _net(
                    float(row["challenger_gross_bps"]), challenger)
                incumbent_net_sum += _net(
                    float(row["incumbent_gross_bps"]), incumbent)
        previous = conn.execute(
            """SELECT status FROM perp_model_promotion
               WHERE asset=? AND horizon_minutes=?
               ORDER BY evaluated_at DESC LIMIT 1""",
            (asset, horizon),
        ).fetchone()
    try:
        audit = score_paired_forward(recent)
    except (ValueError, TypeError, OverflowError) as exc:
        audit = None
        audit_reason = f"corrupt forward scores: {type(exc).__name__}"
    challenger_gross = (
        challenger_gross_sum / quote_windows if quote_windows else None
    )
    incumbent_gross = (
        incumbent_gross_sum / quote_windows if quote_windows else None
    )
    challenger_net = (
        challenger_net_sum / quote_windows if quote_windows else None
    )
    incumbent_net = (
        incumbent_net_sum / quote_windows if quote_windows else None
    )
    net_gain = (
        challenger_net - incumbent_net
        if challenger_net is not None and incumbent_net is not None
        else None
    )
    quote_ok = (
        quote_windows >= MIN_QUOTE_WINDOWS
        and challenger_trades >= MIN_QUOTE_TRADES
        and net_gain is not None
        and net_gain > 0
    )
    was_promoted = previous is not None and str(previous["status"]) == "promoted"
    # Seven-day predictive improvement and 20 paper trades alone are NOT
    # enough to replace the incumbent. Require the stricter independent
    # unique-window 21-day, calibration, quote-coverage and severe-cost
    # shadow proof on this exact asset/horizon.
    full = MultiExchangeResearch(store).report(
        asset=asset, horizon_minutes=horizon, now=stamp,
    )
    proof_detail = json.dumps(_proof_detail(full), sort_keys=True)
    long_proof_ok = full["shadow_candidate_qualified"]
    if (
        audit is not None and audit.status == "qualified_shadow"
        and quote_ok and long_proof_ok
    ):
        status, engine = "promoted", "multi"
        reason = (
            f"{audit.reason}; quote_windows={quote_windows} "
            f"challenger_trades={challenger_trades} "
            f"challenger_net={challenger_net:.1f}bps "
            f"incumbent_net={incumbent_net:.1f}bps"
        )
    elif audit is not None and audit.status == "qualified_shadow":
        status, engine = "held", "live"
        reason = (
            f"Short Brier screen passed, but full forward/quote proof is incomplete: "
            f"quote_windows={quote_windows}, trades={challenger_trades}; "
            f"21-day calibration={full['calibration']['status']}; "
            f"unique_windows={full['calibration']['unique_windows']}; "
            f"quote_coverage={full['quote_coverage']:.1%}; "
            f"{_long_proof_reason(full)}"
            "no model replacement authorized"
        )
    elif was_promoted:
        status, engine = "demoted", "live"
        reason = audit.reason if audit is not None else audit_reason
    else:
        status, engine = "held", "live"
        reason = audit.reason if audit is not None else audit_reason
    row = {
        "asset": asset,
        "horizon_minutes": horizon,
        "engine": engine,
        "model_version": MULTI_MODEL,
        "evaluated_at": stamp.isoformat(),
        "unique_target_windows": audit.targets if audit is not None else 0,
        "calendar_days": audit.days if audit is not None else 0,
        "paired_gain": audit.paired_gain if audit is not None else None,
        "challenger_brier": audit.model_brier if audit is not None else None,
        "incumbent_brier": audit.baseline_brier if audit is not None else None,
        "quote_windows": quote_windows,
        "challenger_gross_bps": challenger_gross,
        "incumbent_gross_bps": incumbent_gross,
        "challenger_trades": challenger_trades,
        "incumbent_trades": incumbent_trades,
        "challenger_net_bps": challenger_net,
        "incumbent_net_bps": incumbent_net,
        "proof_detail": proof_detail,
        "status": status,
        "reason": reason,
    }
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_model_promotion
               (asset,horizon_minutes,engine,model_version,evaluated_at,
                unique_target_windows,calendar_days,paired_gain,
                challenger_brier,incumbent_brier,quote_windows,
                challenger_gross_bps,incumbent_gross_bps,
                challenger_trades,incumbent_trades,
                challenger_net_bps,incumbent_net_bps,proof_detail,
                status,reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT DO NOTHING""",
            tuple(
                row[key]
                for key in (
                    "asset",
                    "horizon_minutes",
                    "engine",
                    "model_version",
                    "evaluated_at",
                    "unique_target_windows",
                    "calendar_days",
                    "paired_gain",
                    "challenger_brier",
                    "incumbent_brier",
                    "quote_windows",
                    "challenger_gross_bps",
                    "incumbent_gross_bps",
                    "challenger_trades",
                    "incumbent_trades",
                    "challenger_net_bps",
                    "incumbent_net_bps",
                    "proof_detail",
                    "status",
                    "reason",
                )
            ),
        )
    if status != (previous["status"] if previous else None):
        _LOG.info(
            "RivaL promotion asset=%s horizon=%d status=%s engine=%s "
            "targets=%d days=%d paired_gain=%s quote_windows=%d "
            "challenger_trades=%d net_gain=%s",
            asset,
            horizon,
            status,
            engine,
            row["unique_target_windows"],
            row["calendar_days"],
            f"{row['paired_gain']:.5f}" if row["paired_gain"] is not None else "none",
            quote_windows,
            challenger_trades,
            f"{net_gain:.1f}" if net_gain is not None else "none",
        )
    return row


def promoted_engine(
    store,
    *,
    asset: str,
    horizon: int,
    now: datetime | None = None,
) -> str:
    """Which engine serves this slot: 'multi' only on a fresh promotion."""
    stamp = now or datetime.now(UTC)
    if stamp.utcoffset() is None:
        raise ValueError("promotion clock requires timezone")
    stamp = stamp.astimezone(UTC)
    initialize(store)
    with store.connect() as conn:
        row = conn.execute(
            """SELECT engine,model_version,evaluated_at,status
               FROM perp_model_promotion
               WHERE asset=? AND horizon_minutes=?
               ORDER BY evaluated_at DESC LIMIT 1""",
            (asset, horizon),
        ).fetchone()
    if row is None:
        return "live"
    if (
        str(row["status"]) != "promoted"
        or str(row["engine"]) != "multi"
        or str(row["model_version"]) != MULTI_MODEL
        or stamp - _utc(row["evaluated_at"]) > PROMOTION_FRESHNESS
    ):
        return "live"
    return "multi"


def multi_summary(
    store,
    *,
    asset: str,
    horizon: int,
    now: datetime | None = None,
) -> dict:
    """Tap-time proof for the fused challenger, same shape as venue proof."""
    if asset not in ASSETS or horizon not in HORIZONS:
        raise ValueError("unknown multi market")
    stamp = now or datetime.now(UTC)
    if stamp.utcoffset() is None:
        raise ValueError("promotion clock requires timezone")
    stamp = stamp.astimezone(UTC)
    initialize(store)
    with store.connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS issued,
                      SUM(CASE WHEN settled_at IS NOT NULL THEN 1 ELSE 0 END) AS settled,
                      SUM(CASE WHEN settled_at IS NOT NULL
                                AND probability_up<>0.5 THEN 1 ELSE 0 END) AS decided,
                      SUM(CASE WHEN settled_at IS NOT NULL
                                AND ((probability_up>0.5 AND outcome_up=1)
                                OR (probability_up<0.5 AND outcome_up=0))
                               THEN 1 ELSE 0 END) AS correct,
                      SUM(CASE WHEN settled_at IS NOT NULL
                               THEN challenger_brier ELSE 0 END) AS challenger_sum,
                      SUM(CASE WHEN settled_at IS NOT NULL
                               THEN incumbent_brier ELSE 0 END) AS incumbent_sum
               FROM perp_multi_forward
               WHERE asset=? AND horizon_minutes=? AND model_version=?
                 AND issued_at>=? AND issued_at<=?""",
            (
                asset,
                horizon,
                MULTI_MODEL,
                (stamp - timedelta(days=7)).isoformat(),
                stamp.isoformat(),
            ),
        ).fetchone()
        daily = conn.execute(
            """SELECT substr(issued_at,1,10) AS issue_day,
                      COUNT(*) AS n,
                      SUM(challenger_brier) AS model_sum,
                      SUM(incumbent_brier) AS baseline_sum,
                      SUM(CASE WHEN challenger_brier IS NULL
                                OR incumbent_brier IS NULL
                                OR outcome_up IS NULL
                                OR outcome_up NOT IN (0,1)
                                OR challenger_brier NOT BETWEEN 0 AND 1
                                OR incumbent_brier NOT BETWEEN 0 AND 1
                               THEN 1 ELSE 0 END) AS invalid_rows
               FROM perp_multi_forward
               WHERE asset=? AND horizon_minutes=? AND model_version=?
                 AND issued_at>=? AND issued_at<=?
                 AND settled_at IS NOT NULL
               GROUP BY substr(issued_at,1,10)""",
            (asset, horizon, MULTI_MODEL,
             (stamp - timedelta(days=7)).isoformat(), stamp.isoformat()),
        ).fetchall()
    n = int(row["settled"] or 0)
    decided = int(row["decided"] or 0)
    challenger = (float(row["challenger_sum"]) / n
                  if n and row["challenger_sum"] is not None else None)
    incumbent = (float(row["incumbent_sum"]) / n
                 if n and row["incumbent_sum"] is not None else None)
    if challenger is not None and not math.isfinite(challenger):
        challenger = None
    if incumbent is not None and not math.isfinite(incumbent):
        incumbent = None
    return {
        "issued": int(row["issued"]),
        "settled": n,
        "hit_rate": int(row["correct"] or 0) / decided if decided else None,
        "brier": challenger,
        "baseline_brier": incumbent,
        "challenger_brier": challenger,
        "incumbent_brier": incumbent,
        "model_beats_baseline": (
            challenger < incumbent if n >= 50 and challenger is not None
            and incumbent is not None else None
        ),
        **day_block_watch_evidence(daily),
    }
