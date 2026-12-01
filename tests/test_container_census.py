"""Whole-container census: the kernel kills on the cgroup sum, so the
sum — not just the bot process — is what gets recorded every minute.

Labels are classes, never raw command lines, so an ad-hoc console
command cannot write its own text into the stored record.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from parlay_bot.discord_app.container_census import (
    ContainerCensus,
    classify_process,
    read_container_snapshot,
)
from parlay_bot.storage.hot import SQLiteHotStore


def _proc_entry(root, pid, cmdline, rss_kb, hwm_kb):
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(
        cmdline.replace(" ", "\0").encode() + b"\0")
    (entry / "status").write_text(
        f"Name:\tx\nVmRSS:\t{rss_kb} kB\nVmHWM:\t{hwm_kb} kB\n")


@pytest.fixture
def fake_container(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.current").write_text(str(1500 * 1024 * 1024))
    (cgroup / "memory.events").write_text(
        "low 0\nhigh 3\nmax 0\noom 0\noom_kill 2\n")
    _proc_entry(proc, 1, "python main.py", 500_000, 590_000)
    _proc_entry(
        proc, 42,
        "python -c import sys; from parlay_bot.perpetuals"
        ".learning_health_receipt import main",
        1_050_000, 1_090_000)
    _proc_entry(proc, 77, "bash -c echo hi", 2_000, 2_000)
    return proc, cgroup


def test_classify_process_labels_are_classes_not_text():
    assert classify_process(1, "python main.py") == "bot"
    assert classify_process(
        9, "python -c x learning_health_receipt y") == "receipt"
    assert classify_process(
        9, "python -c x evidence_score_receipt y") == "score_receipt"
    assert classify_process(9, "python3 worker.py") == "python"
    assert classify_process(9, "/usr/bin/python3.11 job.py") == "python"
    assert classify_process(9, "bash -c ls") == "other"


def test_snapshot_reads_cgroup_and_processes(fake_container):
    proc, cgroup = fake_container
    snap = read_container_snapshot(str(proc), str(cgroup))
    assert snap["cgroup_mb"] == 1500
    assert snap["oom_kill"] == 2
    # Sorted by RSS, largest first: the receipt outweighs the bot.
    assert [(p["pid"], p["label"]) for p in snap["processes"]] == [
        (42, "receipt"), (1, "bot"), (77, "other")]
    bot = next(p for p in snap["processes"] if p["label"] == "bot")
    assert bot["rss_mb"] == 500_000 // 1024
    assert bot["hwm_mb"] == 590_000 // 1024


def test_snapshot_fails_soft_without_cgroup(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    snap = read_container_snapshot(str(proc), str(tmp_path / "missing"))
    assert snap["cgroup_mb"] is None
    assert snap["oom_kill"] is None
    assert snap["processes"] == []


def test_census_round_trip(tmp_path, fake_container):
    proc, cgroup = fake_container
    store = SQLiteHotStore(tmp_path / "census.sqlite")
    census = ContainerCensus(
        store, proc_root=str(proc), cgroup_root=str(cgroup))
    now = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    assert census.sample(now=now) == 1
    latest = census.log.latest()
    assert latest["recorded_at"] == now.isoformat()
    assert latest["cgroup_mb"] == 1500
    assert latest["oom_kill"] == 2
    assert latest["bot_rss_mb"] == 500_000 // 1024
    assert latest["processes"][0]["label"] == "receipt"
    store.close()
