"""Factory trial ledger (FACTORY-SPEC.md §3.6).

Every fit the weekly sweep performs -- pass, fail, blocked, or
exception -- appends one row here, so a winner's denominator is always
visible next to it: a 1-in-200 winner reads as one. Rows are JSONL in
the run's output folder (published with the other reports to the Drive
reports folder by the existing ``_save`` path) and are imported into
the ``factory_trials`` table by the bot-side import helper below.

A trial row is keyed by (method_id, family, asset, horizon, run_id,
outcome, gate_failures). Rows also carry ``feature_digest`` when the
fit's contract is known: a migrated run is a new variant, not a
continuation, so a v1 trial and a v3 trial for the same family must
never read as the same experiment. Rows written before the field
existed simply lack it. Recording never raises into the training loop:
a ledger write failure is reported in the row stream's place by the
caller, never allowed to fail a fit.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

TRIALS_FILENAME = "factory-trials.jsonl"
OUTCOMES = ("passed", "rejected", "blocked", "error")


def trial_row(*, method_id: str, family: str, asset: str, horizon: int,
              run_id: str, outcome: str, gate_failures=(),
              feature_digest: str | None = None,
              recorded_at: datetime | None = None) -> dict:
    if outcome not in OUTCOMES:
        raise ValueError(f"invalid trial outcome: {outcome!r}")
    row = {
        "method_id": str(method_id),
        "family": str(family),
        "asset": str(asset),
        "horizon_minutes": int(horizon),
        "run_id": str(run_id),
        "outcome": outcome,
        "gate_failures": [str(g) for g in gate_failures],
        "recorded_at": (recorded_at or datetime.now(UTC)).isoformat(),
    }
    if feature_digest is not None:
        row["feature_digest"] = str(feature_digest)
    return row


def record_trial(path: Path, **fields) -> dict:
    """Append one trial row to the JSONL ledger at ``path``."""
    row = trial_row(**fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def read_trials(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def trials_summary(rows: list[dict]) -> dict:
    """Trials-to-date per method, with outcome counts (the denominator)."""
    per_method: dict[str, dict] = {}
    for row in rows:
        bucket = per_method.setdefault(
            str(row.get("method_id")), {"trials": 0, "passed": 0, "rejected": 0,
                                        "blocked": 0, "error": 0, "families": set()})
        bucket["trials"] += 1
        outcome = str(row.get("outcome"))
        if outcome in OUTCOMES:
            bucket[outcome] += 1
        bucket["families"].add(str(row.get("family")))
    return {
        method: {**counts, "families": sorted(counts.pop("families"))}
        for method, counts in sorted(per_method.items())
    }


def newest_trial_at(rows: list[dict]) -> str | None:
    stamps = [str(r.get("recorded_at")) for r in rows if r.get("recorded_at")]
    return max(stamps) if stamps else None


# --- bot-side import ---------------------------------------------------

def ensure_table(store) -> None:
    with store.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS factory_trials (
                method_id TEXT NOT NULL, family TEXT NOT NULL,
                asset TEXT NOT NULL, horizon_minutes INTEGER NOT NULL,
                run_id TEXT NOT NULL, outcome TEXT NOT NULL,
                gate_failures TEXT NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY (method_id, family, asset, horizon_minutes,
                             run_id, recorded_at)
            )"""
        )


def import_trials(store, rows: list[dict]) -> int:
    """Insert ledger rows into ``factory_trials``; returns new row count."""
    ensure_table(store)
    inserted = 0
    with store.connect() as conn:
        for row in rows:
            cur = conn.execute(
                """INSERT INTO factory_trials
                   (method_id, family, asset, horizon_minutes, run_id,
                    outcome, gate_failures, recorded_at)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (str(row["method_id"]), str(row["family"]), str(row["asset"]),
                 int(row["horizon_minutes"]), str(row["run_id"]),
                 str(row["outcome"]),
                 json.dumps([str(g) for g in row.get("gate_failures", ())]),
                 str(row["recorded_at"])),
            )
            inserted += cur.rowcount
    return inserted
