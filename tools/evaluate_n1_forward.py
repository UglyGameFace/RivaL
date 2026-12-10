"""Read-only N1 forward evaluator.

Runs the options-implied forward test (design 2026-11-19, forward
amendment 2026-11-19) against the recorded sample: hourly Deribit
options-surface snapshots + Polymarket threshold-market snapshots,
labelled by the venue's own published settlements. The pass streams
one snapshot hour at a time (per-snapshot Kou calibration, warm
started per currency) and accumulates only the grading sample, so
memory stays bounded in the Worker. SELECT-only against the
database: it writes nothing there.

Below the registered floors (>= 150 qualifying calls, >= 60
contracts, >= 30 distinct UTC days, >= 50 calls per chronological
half) the report is ACCRUAL with counts only; the verdict is
computed once, when the floors are first met.

Incremental mode (``--checkpoint PATH``): each processed snapshot
hour is checkpointed to a JSONL file — the label-free observation
records in emission order, the builder state after the hour, and a
content fingerprint of the hour's rows. A later run resumes where
the last stopped: checkpointed hours are verified against the
database by fingerprint (a rewritten hour discards itself and
everything after it, since the calibration warm start folds over
history) and only unprocessed hours are priced. The report is then finalized from the checkpoint
file alone, with settlement labels read fresh at finalize time, so
an incremental finalize at time T reports exactly what a full pass
run at time T reports. ``--finalize-only`` skips processing and
finalizes from the existing checkpoint file. The Worker-side
checkpoint lives beside the staged tool
(``/tmp/rival_eval/n1_checkpoints.jsonl``).

Usage (on the host, from the deployed source tree):
    python tools/evaluate_n1_forward.py [--output report.json]
    python tools/evaluate_n1_forward.py --checkpoint PATH
        [--finalize-only] [--output report.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parlay_bot.config import Settings
from parlay_bot.perpetuals.n1_forward_evaluation import (
    ObservationBuilder,
    SampleAccumulator,
    _as_utc,
    builder_checkpoint,
    fold_builder_state,
    grade_sample,
    observation_from_record,
    observation_record,
    snapshot_digest,
    surviving_prefix,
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


def _outcomes(conn):
    return {
        r["market_key"]: bool(r["resolved_yes"])
        for r in _rows(
            conn,
            "SELECT market_key, resolved_yes FROM "
            "rival_threshold_outcomes WHERE venue = 'polymarket' "
            "AND resolved_yes IS NOT NULL")
    }


def _stamp_key(stamp) -> str:
    return _as_utc(stamp).isoformat()


def _load_checkpoints(path: Path) -> list[dict]:
    """Read checkpoint records from a JSONL file.

    A trailing line that fails to parse is a partial write from an
    interrupted run: it is dropped (its snapshot is simply
    reprocessed on the next run).
    """
    if not path.exists():
        return []
    records: list[dict] = []
    with path.open("rb") as handle:
        for raw in handle:
            try:
                record = json.loads(raw)
            except ValueError:
                break
            if not isinstance(record, dict) or "snapshot_at" not in record:
                break
            records.append(record)
    return records


def _finalize(records: list[dict], outcomes: dict, *, now: datetime,
              recording_start: str | None) -> dict:
    """The report from checkpoint records alone, one hour at a time."""
    acc = SampleAccumulator()
    for record in records:
        for obs_record in record["observations"]:
            acc.add(observation_from_record(
                obs_record, outcomes.get(obs_record["condition_id"])))
    builder = ObservationBuilder(outcomes)
    builder.load_state(fold_builder_state(records))
    report = grade_sample(
        acc.sample(), now=now,
        exclusions=dict(builder.exclusions),
        calibration=builder.stats())
    if recording_start is not None:
        report["recording_start"] = recording_start
    return report


def _emit(report: dict, args) -> int:
    if args.output is not None:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True))
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


def _run_incremental(conn, settings, args) -> int:
    ph = "%s" if settings.rival_storage_backend == "postgres" else "?"
    path = Path(args.checkpoint)
    records = _load_checkpoints(path)
    if args.finalize_only:
        outcomes = _outcomes(conn)
        report = _finalize(
            records, outcomes, now=datetime.now(UTC),
            recording_start=records[0]["snapshot_at"] if records else None)
        return _emit(report, args)
    outcomes = _outcomes(conn)
    stamps = [r["snapshot_at"] for r in _rows(
        conn,
        "SELECT DISTINCT snapshot_at FROM "
        "rival_threshold_market_snapshots ORDER BY snapshot_at")]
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
    # Verify the checkpointed prefix against the live rows: a
    # rewritten hour (any field the evaluator reads, changed in
    # place) invalidates itself and everything after it. Loading the
    # rows is cheap next to pricing them; only unprocessed or
    # invalidated hours are ever priced.
    expected = []
    for stamp in stamps[:len(records)]:
        markets = _rows(conn, market_sql, (stamp,))
        surface = _rows(conn, surface_sql, (stamp,))
        expected.append((_stamp_key(stamp),
                         snapshot_digest(markets, surface)))
    keep = surviving_prefix(records, expected)
    records = records[:keep]
    # Rewrite the file to exactly the surviving whole records, then
    # append new ones as their snapshots complete.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    os.replace(tmp, path)
    builder = ObservationBuilder(outcomes)
    builder.load_state(fold_builder_state(records))
    total_obs = sum(len(r["observations"]) for r in records)
    with path.open("a") as handle:
        for i, stamp in enumerate(stamps):
            if i < len(records):
                continue
            markets = _rows(conn, market_sql, (stamp,))
            surface = _rows(conn, surface_sql, (stamp,))
            rmse_before = len(builder.calib_rmse)
            observations = builder.add_snapshot(surface, markets)
            record = {
                "snapshot_at": _stamp_key(stamp),
                "n_market": len(markets),
                "n_surface": len(surface),
                "digest": snapshot_digest(markets, surface),
                "observations": [observation_record(o)
                                 for o in observations],
                "builder": builder_checkpoint(builder, rmse_before),
            }
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            records.append(record)
            total_obs += len(observations)
            done = i + 1
            if done % 25 == 0 or done == len(stamps):
                print(f"PROGRESS snapshots={done}/{len(stamps)} "
                      f"observations={total_obs}", flush=True)
    # Labels may have moved since processing; re-read for finalize.
    outcomes = _outcomes(conn)
    report = _finalize(
        records, outcomes, now=datetime.now(UTC),
        recording_start=str(stamps[0]) if stamps else None)
    return _emit(report, args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only N1 forward evaluation (registered criteria)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Also write the JSON report to this path")
    parser.add_argument("--checkpoint", type=Path, default=None,
                        help="Incremental mode: checkpoint each snapshot "
                             "hour to this JSONL file and resume from it")
    parser.add_argument("--finalize-only", action="store_true",
                        help="With --checkpoint: finalize the report "
                             "from the checkpoint file without pricing "
                             "new snapshots")
    args = parser.parse_args(argv)
    if args.finalize_only and args.checkpoint is None:
        parser.error("--finalize-only requires --checkpoint")
    settings = Settings()
    conn = _connect(settings)
    if conn is None:
        print(json.dumps({
            "status": "UNVERIFIED", "reason": "host database not configured",
        }))
        return 2
    with conn:
        if args.checkpoint is not None:
            return _run_incremental(conn, settings, args)
        outcomes = _outcomes(conn)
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
    return _emit(report, args)


if __name__ == "__main__":
    raise SystemExit(main())
