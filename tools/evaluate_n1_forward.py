"""Read-only N1 forward evaluator.

Runs the options-implied forward test (design 2026-11-19, forward
amendment 2026-11-19) against the recorded sample: hourly Deribit
options-surface snapshots + Polymarket threshold-market snapshots,
labelled by the venue's own published settlements. The pass streams
one snapshot hour at a time (per-snapshot Kou calibration, warm
started per currency) and accumulates only the grading sample, so
memory stays bounded in the Worker. SELECT-only: it writes nothing.

Below the registered floors (>= 150 qualifying calls, >= 60
contracts, >= 30 distinct UTC days, >= 50 calls per chronological
half) the report is ACCRUAL with counts only; the verdict is
computed once, when the floors are first met.

Usage (on the host, from the deployed source tree):
    python tools/evaluate_n1_forward.py [--output report.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parlay_bot.config import Settings
from parlay_bot.perpetuals.n1_forward_evaluation import (
    ObservationBuilder,
    SampleAccumulator,
    grade_sample,
)

MARKER = "RIVAL_N1_FORWARD_EVALUATION="


def _connect(settings):
    if settings.rival_storage_backend == "postgres":
        if settings.rival_database_url is None:
            return None
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(
            settings.rival_database_url.get_secret_value(),
            row_factory=dict_row)
    import sqlite3

    conn = sqlite3.connect(f"file:{settings.rival_db_path}?mode=ro",
                           uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only N1 forward evaluation (registered criteria)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Also write the JSON report to this path")
    args = parser.parse_args(argv)
    settings = Settings()
    conn = _connect(settings)
    if conn is None:
        print(json.dumps({
            "status": "UNVERIFIED", "reason": "host database not configured",
        }))
        return 2
    with conn:
        outcomes = {
            r["market_key"]: bool(r["resolved_yes"])
            for r in _rows(
                conn,
                "SELECT market_key, resolved_yes FROM "
                "rival_threshold_outcomes WHERE venue = 'polymarket' "
                "AND resolved_yes IS NOT NULL")
        }
        stamps = [r["snapshot_at"] for r in _rows(
            conn,
            "SELECT DISTINCT snapshot_at FROM "
            "rival_threshold_market_snapshots ORDER BY snapshot_at")]
        builder = ObservationBuilder(outcomes)
        acc = SampleAccumulator()
        ph = "%s" if settings.rival_storage_backend == "postgres" else "?"
        market_sql = (
            "SELECT snapshot_at, asset, contract_type, condition_id, "
            "strike_low, strike_high, end_date, yes_price, fee_rate "
            "FROM rival_threshold_market_snapshots "
            f"WHERE snapshot_at = {ph}")
        surface_sql = (
            "SELECT snapshot_at, currency, expiry_at, strike, "
            "option_type, mark_price, mark_iv, underlying_price "
            "FROM rival_options_surface_snapshots "
            f"WHERE snapshot_at = {ph}")
        for i, stamp in enumerate(stamps):
            markets = _rows(conn, market_sql, (stamp,))
            surface = _rows(conn, surface_sql, (stamp,))
            for obs in builder.add_snapshot(surface, markets):
                acc.add(obs)
            if (i + 1) % 25 == 0 or i + 1 == len(stamps):
                print(f"PROGRESS snapshots={i + 1}/{len(stamps)} "
                      f"observations={acc.total} "
                      f"conditioned={len(acc.conditioned)} "
                      f"calls={len(acc.calls)}", flush=True)
    report = grade_sample(
        acc.sample(), now=datetime.now(UTC),
        exclusions=dict(builder.exclusions),
        calibration=builder.stats())
    if stamps:
        report["recording_start"] = str(stamps[0])
    if args.output is not None:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True))
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
