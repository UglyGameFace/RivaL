"""Stored per-job memory census records.

PR #797 wrapped four periodic jobs (archive, snapshot_build,
model_lab_review, records_backup) with before/after memory censuses,
but each result existed only as one INFO line on stdout -- a stream
Discloud retains for seconds and that does not survive container
restarts. When the 48-hour step-classification verdict came due on
2026-11-30, the whole window was unrecoverable: no job could be
named, not because the naming criteria failed, but because the
evidence no longer existed in any live source.

This log is the persistence layer: one row per wrapped job run,
written best-effort from ``log_job_census()`` itself. It stores
exactly what the stdout line already carried -- the job, the
after-snapshot time (UTC), RSS before/after/delta in whole MB, and
the top-growth count/byte attribution strings -- untruncated, which
is why these rows do NOT ride the memory receipt's WARNING capture
(the problem log stores only the first 180 chars of a record, the
truncation that already mangled receipt and holder lines). Storage
only: nothing here classifies steps, changes the naming criteria,
or alters any wrapped job's behavior.
"""
from __future__ import annotations

from datetime import UTC, datetime


class MemoryCensusLog:
    """One stored row per census-wrapped job run."""

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        auto_id = self.store.database.auto_increment_primary_key
        with self.store.connect() as conn:
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS rival_memory_census_runs (
                    id {auto_id},
                    job TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    rss_before_mb INTEGER NOT NULL,
                    rss_after_mb INTEGER NOT NULL,
                    rss_delta_mb INTEGER NOT NULL,
                    top_counts TEXT NOT NULL,
                    top_bytes TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_rival_memory_census_runs_job
                   ON rival_memory_census_runs (job, recorded_at)"""
            )
        self._ready = True

    def record_run(self, *, job: str, recorded_at: datetime,
                   rss_before_mb: int, rss_after_mb: int, rss_delta_mb: int,
                   top_counts: str, top_bytes: str) -> int:
        """Store one job run's census; returns the rows written (1).

        ``recorded_at`` is the moment the after snapshot was taken,
        stored as ISO-8601 UTC text -- the store layer's timestamp
        convention on both backends (cf. rival_xmarket_inner_gates and
        rival_frozen_test_exclusion_runs).
        """
        self.initialize()
        if recorded_at.tzinfo is None:
            raise ValueError("census timestamps must be timezone-aware")
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_memory_census_runs
                   (job,recorded_at,rss_before_mb,rss_after_mb,rss_delta_mb,
                    top_counts,top_bytes)
                   VALUES (?,?,?,?,?,?,?)""",
                (job, recorded_at.astimezone(UTC).isoformat(),
                 int(rss_before_mb), int(rss_after_mb), int(rss_delta_mb),
                 top_counts, top_bytes),
            )
            written = int(row.rowcount)
        return written

    def latest(self, job: str) -> dict | None:
        """Newest stored census row for one job, or None."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT job,recorded_at,rss_before_mb,rss_after_mb,
                       rss_delta_mb,top_counts,top_bytes
                   FROM rival_memory_census_runs
                   WHERE job=?
                   ORDER BY recorded_at DESC, id DESC LIMIT 1""",
                (job,),
            ).fetchone()
        return None if row is None else dict(row)
