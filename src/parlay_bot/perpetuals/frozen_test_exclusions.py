"""Stored exclusion record for the frozen tests' evaluation runs.

The fair-value, late-window, and PM-lag convergence evaluators compute
their exclusion distributions (reason -> count) on every run, but until
now those numbers existed only in the run's transient output: a test
whose intake degraded between evaluations was invisible in stored data
until the next run printed it -- the exact blind spot that let a
recorder starve a frozen test before (tracking & grading audit
2026-11-30, sections 6 and 8.6).

This log is the persistence layer for those counters: one row per
evaluator run, written by the ``tools/`` CLI layer after the run's
report is computed. It is never called from inside the frozen grading
functions, and it stores only what the run's own report already
carried -- windows seen, windows/observations evaluated, and the
exclusion counts by reason, verbatim. Storage only: nothing here
grades, gates, or alters any test's criteria, intake, or verdict.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime


class FrozenTestExclusionLog:
    """Per-run exclusion counters for the frozen-test evaluators."""

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS rival_frozen_test_exclusion_runs (
                    test_id TEXT NOT NULL, scope TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    windows_seen INTEGER, evaluated INTEGER,
                    exclusions_json TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS
                   idx_rival_frozen_test_exclusion_runs_test
                   ON rival_frozen_test_exclusion_runs
                   (test_id, scope, recorded_at)"""
            )
        self._ready = True

    def record_run(self, *, test_id: str, scope: str,
                   windows_seen: int | None, evaluated: int | None,
                   exclusions: dict) -> int:
        """Store one run's counters; returns the rows written (1).

        ``exclusions`` is stored verbatim as JSON -- the exact payload
        the run's report carried (reason -> count, including any
        sub-breakdowns the report nests, e.g. the convergence
        checkpoint_missing counts).
        """
        self.initialize()
        recorded_at = datetime.now(UTC).isoformat()
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_frozen_test_exclusion_runs
                   (test_id,scope,recorded_at,windows_seen,evaluated,
                    exclusions_json)
                   VALUES (?,?,?,?,?,?)""",
                (test_id, scope, recorded_at,
                 None if windows_seen is None else int(windows_seen),
                 None if evaluated is None else int(evaluated),
                 json.dumps(exclusions, sort_keys=True)),
            )
            written = int(row.rowcount)
        return written

    def latest(self, test_id: str, scope: str) -> dict | None:
        """Newest stored run record for one test/scope, or None."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT test_id,scope,recorded_at,windows_seen,evaluated,
                       exclusions_json
                   FROM rival_frozen_test_exclusion_runs
                   WHERE test_id=? AND scope=?
                   ORDER BY recorded_at DESC LIMIT 1""",
                (test_id, scope),
            ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["exclusions"] = json.loads(out.pop("exclusions_json"))
        return out


def record_fair_value_exclusions(store, report: dict) -> int:
    """Persist one fair-value run: one row per venue, from its report.

    Counts come from each venue block's ``coverage`` section exactly
    as the evaluator printed them (windows seen, evaluated windows,
    window-level and observation-level exclusion dicts).
    """
    log = FrozenTestExclusionLog(store)
    written = 0
    for venue, block in (report.get("venues") or {}).items():
        coverage = (block or {}).get("coverage") or {}
        written += log.record_run(
            test_id="fair_value", scope=str(venue),
            windows_seen=coverage.get("windows_seen"),
            evaluated=coverage.get("evaluated_windows"),
            exclusions={
                "window_exclusions": coverage.get("window_exclusions") or {},
                "observation_exclusions":
                    coverage.get("observation_exclusions") or {},
            })
    return written


def record_late_window_exclusions(store, report: dict) -> int:
    """Persist one late-window run, from its report.

    The frozen report carries no explicit windows-seen count, so it is
    derived here -- not inside the grading code -- from the report's
    own numbers: every Polymarket window the collector examined either
    produced the single t=840s observation or was counted under
    exactly one exclusion reason (a window-level reason skips it; the
    parent's observation builder counts exactly one checkpoint reason
    per failed attempt). Non-Polymarket windows are skipped uncounted
    by design, so the derived figure is the Polymarket population the
    report's numbers describe:
    windows_seen == evaluated_windows + sum(exclusions).
    """
    exclusions = report.get("exclusions") or {}
    evaluated = int(report.get("evaluated_windows") or 0)
    windows_seen = evaluated + sum(
        int(count) for count in exclusions.values())
    return FrozenTestExclusionLog(store).record_run(
        test_id="late_window", scope="polymarket",
        windows_seen=windows_seen, evaluated=evaluated,
        exclusions={"exclusions": exclusions})


def record_convergence_exclusions(store, report: dict) -> int:
    """Persist one PM-lag convergence run, from its report's coverage.

    ``evaluated`` is the report's windows_with_entry_and_exit_checkpoints
    count (windows fully observed at both checkpoints); the
    checkpoint_missing breakdown rides inside the stored payload
    alongside the exclusion reasons, exactly as printed.
    """
    coverage = report.get("coverage") or {}
    return FrozenTestExclusionLog(store).record_run(
        test_id="pm_lag_convergence", scope="polymarket_kalshi",
        windows_seen=coverage.get("windows_seen"),
        evaluated=coverage.get("windows_with_entry_and_exit_checkpoints"),
        exclusions={
            "exclusions": coverage.get("exclusions") or {},
            "checkpoint_missing": coverage.get("checkpoint_missing") or {},
        })
