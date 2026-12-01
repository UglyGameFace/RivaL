"""Stored whole-container memory census records.

Every earlier memory instrument watched only the bot process: the
per-job census (``rival_memory_census_runs``) brackets wrapped jobs
with the bot's own RSS, and the 30-minute receipt censuses the bot's
GC objects. The container, though, is shared: the evidence-board
receipt runs as a second Python process under the same cgroup cap,
and on 2026-12-01 it peaked at ~1,060 MB RSS while the bot sat near
~490 MB — the container total peaked at ~1,480 MB of the 1,794 MB
cap with the bot process alone looking innocent. Deaths the bot-side
readings could not explain (the 2026-12-01T15:11Z kill with the bot
measured at ~826 MB; the ~565 MB cgroup-vs-process gap at the
2026-12-01T03:21Z kill) are this shape: the kernel kills on the SUM,
and the sum was recorded nowhere persistent.

This log is the persistence layer for the sum: one row per minute
from a loop in the bot, storing the cgroup total, the cgroup's own
oom_kill counter, the bot's RSS, and a bounded per-process breakdown
(pid, a short class label, RSS, peak RSS). Labels are classes, never
raw command lines: an operator's ad-hoc console command must not be
able to write its own text — which could carry anything — into the
database. Storage only: nothing here classifies, alerts, or changes
any job's behavior; it exists so the next death leaves the
whole-container picture behind.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime

MAX_PROCESSES = 10


def classify_process(pid: int, cmdline: str) -> str:
    """A short class label for one container process; never its text."""
    if pid == 1:
        return "bot"
    if "learning_health_receipt" in cmdline:
        return "receipt"
    if "evidence_score_receipt" in cmdline:
        return "score_receipt"
    first = cmdline.split(" ", 1)[0].rsplit("/", 1)[-1]
    if first.startswith("python"):
        return "python"
    return "other"


def _read_int(path: str) -> int | None:
    try:
        return int(open(path).read().strip())
    except (OSError, ValueError):
        return None


def _process_row(proc_root: str, pid: int) -> dict | None:
    base = os.path.join(proc_root, str(pid))
    try:
        with open(os.path.join(base, "cmdline"), "rb") as handle:
            cmdline = handle.read().replace(b"\0", b" ").decode(
                "utf-8", "replace").strip()
    except OSError:
        return None
    rss_kb = hwm_kb = None
    try:
        with open(os.path.join(base, "status")) as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("VmHWM:"):
                    hwm_kb = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    if not rss_kb:
        return None
    return {"pid": pid, "label": classify_process(pid, cmdline),
            "rss_mb": rss_kb // 1024,
            "hwm_mb": (hwm_kb or rss_kb) // 1024}


def read_container_snapshot(proc_root: str = "/proc",
                            cgroup_root: str = "/sys/fs/cgroup") -> dict:
    """One whole-container memory picture; every read fails soft.

    Returns the cgroup total and oom_kill counter (None when the
    cgroup files are unreadable, e.g. off-container in tests) and the
    top processes by RSS with class labels.
    """
    cgroup_bytes = _read_int(os.path.join(cgroup_root, "memory.current"))
    oom_kill = None
    try:
        with open(os.path.join(cgroup_root, "memory.events")) as handle:
            for line in handle:
                parts = line.split()
                if len(parts) == 2 and parts[0] == "oom_kill":
                    oom_kill = int(parts[1])
    except (OSError, ValueError):
        pass
    processes = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        row = _process_row(proc_root, int(entry))
        if row is not None:
            processes.append(row)
    processes.sort(key=lambda row: -row["rss_mb"])
    return {
        "cgroup_mb": (None if cgroup_bytes is None
                      else cgroup_bytes // (1024 * 1024)),
        "oom_kill": oom_kill,
        "processes": processes[:MAX_PROCESSES],
    }


class ContainerCensusLog:
    """One stored row per minute: the container the kernel sees."""

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        auto_id = self.store.database.auto_increment_primary_key
        with self.store.connect() as conn:
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS rival_container_census (
                    id {auto_id},
                    recorded_at TEXT NOT NULL,
                    cgroup_mb INTEGER,
                    oom_kill INTEGER,
                    bot_rss_mb INTEGER,
                    processes TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_rival_container_census_at
                   ON rival_container_census (recorded_at)"""
            )
        self._ready = True

    def record(self, *, recorded_at: datetime, snapshot: dict) -> int:
        """Store one minute's picture; returns the rows written (1)."""
        self.initialize()
        if recorded_at.tzinfo is None:
            raise ValueError("census timestamps must be timezone-aware")
        bot_rss_mb = None
        for row in snapshot["processes"]:
            if row["label"] == "bot":
                bot_rss_mb = row["rss_mb"]
                break
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_container_census
                   (recorded_at,cgroup_mb,oom_kill,bot_rss_mb,processes)
                   VALUES (?,?,?,?,?)""",
                (recorded_at.astimezone(UTC).isoformat(),
                 snapshot["cgroup_mb"], snapshot["oom_kill"], bot_rss_mb,
                 json.dumps(snapshot["processes"])),
            )
            written = int(row.rowcount)
        return written

    def latest(self) -> dict | None:
        """Newest stored container picture, or None."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT recorded_at,cgroup_mb,oom_kill,bot_rss_mb,processes
                   FROM rival_container_census
                   ORDER BY recorded_at DESC, id DESC LIMIT 1""",
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["processes"] = json.loads(result["processes"])
        return result


class ContainerCensus:
    """The sampler the bot's minute loop drives: read, then store."""

    def __init__(self, store, *, proc_root: str = "/proc",
                 cgroup_root: str = "/sys/fs/cgroup") -> None:
        self.log = ContainerCensusLog(store)
        self.proc_root = proc_root
        self.cgroup_root = cgroup_root

    def sample(self, *, now: datetime | None = None) -> int:
        snapshot = read_container_snapshot(self.proc_root, self.cgroup_root)
        return self.log.record(
            recorded_at=now or datetime.now(UTC), snapshot=snapshot)
