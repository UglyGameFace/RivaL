"""The learning-cycle receipt's move from the bot container to the Worker.

Before this change the receipt module imported ``_performance_cycles``
from ``parlay_bot.discord_app.home``, so it could not even be imported
in the RivaL Worker app (which ships without discord.py) and the
acceptance workflow had to exec it into the bot container. These tests
pin the three properties the move rests on:

* the heartbeat readers live in a Discord-free module and
  ``discord_app.home`` re-exports the very same functions;
* the whole receipt path (receipt module, feed, console reader)
  imports and runs in a simulated worker environment with every
  bot-only package refused;
* the feed stores a payload the console reader prints back as the
  exact marker lines the acceptance tool parses.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from parlay_bot.discord_app import home as home_module
from parlay_bot.perpetuals import (
    cycle_heartbeats,
    learning_health_receipt,
    learning_receipt_feed,
    learning_receipt_read,
    xmarket_shadow_diagnostic,
)
from parlay_bot.storage.hot import SQLiteHotStore
from parlay_bot.storage.materialized_reads import (
    KIND_LEARNING_CYCLE_RECEIPT,
    MaterializedReads,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def test_home_reexports_the_moved_heartbeat_readers():
    assert home_module._performance_cycles is cycle_heartbeats._performance_cycles
    assert home_module._latest_forward_cycle is cycle_heartbeats._latest_forward_cycle
    assert home_module._latest_learning_cycle is cycle_heartbeats._latest_learning_cycle
    assert learning_health_receipt._performance_cycles is (
        cycle_heartbeats._performance_cycles)


def _seed_heartbeats(store, *, now: datetime) -> None:
    with store.connect() as conn:
        conn.execute(
            "CREATE TABLE perp_forward_cycle_diagnostics "
            "(checked_at TEXT, issued_forecasts INTEGER, target_expired INTEGER)")
        conn.execute(
            "CREATE TABLE perp_learning_cycle_health "
            "(completed_at TEXT, math_ok INTEGER, model_review_ok INTEGER, "
            "math_issued INTEGER, math_settled INTEGER)")
        conn.execute(
            "INSERT INTO perp_forward_cycle_diagnostics VALUES (?, ?, ?)",
            ((now - timedelta(minutes=2)).isoformat(), 7, 1))
        conn.execute(
            "INSERT INTO perp_learning_cycle_health VALUES (?, ?, ?, ?, ?)",
            ((now - timedelta(minutes=1)).isoformat(), 1, 1, 7, 5))


def test_heartbeat_readers_read_the_persisted_cycles(tmp_path):
    store = SQLiteHotStore(tmp_path / "heartbeats.sqlite")
    try:
        _seed_heartbeats(store, now=NOW)
        cycles = cycle_heartbeats._performance_cycles(
            SimpleNamespace(store=store))
    finally:
        store.close()
    assert cycles["forecast"]["status"] == "recorded"
    assert cycles["forecast"]["issued"] == 7
    assert cycles["forecast"]["expired"] == 1
    assert cycles["learning"]["status"] == "recorded"
    assert cycles["learning"]["math_ok"] is True
    assert cycles["learning"]["model_review_ok"] is True
    assert cycles["learning"]["issued"] == 7
    assert cycles["learning"]["settled"] == 5


def test_receipt_core_verifies_fresh_healthy_heartbeats(tmp_path):
    store = SQLiteHotStore(tmp_path / "core.sqlite")
    try:
        _seed_heartbeats(store, now=NOW)
        core = cycle_heartbeats.read_receipt_core(store, NOW)
    finally:
        store.close()
    assert core["outcome"] == "verified"
    assert core["forecast"]["status"] == "fresh"
    assert core["learning"]["status"] == "fresh"
    assert core["learning"]["math_ok"] is True
    assert core["learning"]["model_review_ok"] is True
    assert core["does_not_prove_prediction_edge"] is True


def test_receipt_core_rejects_stale_or_failed_heartbeats(tmp_path):
    store = SQLiteHotStore(tmp_path / "core.sqlite")
    try:
        _seed_heartbeats(store, now=NOW)
        stale = cycle_heartbeats.read_receipt_core(
            store, NOW + timedelta(minutes=30))
        assert stale["outcome"] == "unverified"
        assert stale["learning"]["status"] == "stale_or_clock_invalid"
        with store.connect() as conn:
            conn.execute(
                "UPDATE perp_learning_cycle_health SET math_ok = 0")
        failed = cycle_heartbeats.read_receipt_core(store, NOW)
    finally:
        store.close()
    assert failed["outcome"] == "unverified"
    assert failed["learning"]["math_ok"] is False


def test_status_helper_is_shared_with_the_full_receipt():
    assert learning_health_receipt._status is cycle_heartbeats.cycle_status


def _receipt(store, now) -> dict:
    return {
        "outcome": "verified",
        "forecast": {"status": "fresh", "age_seconds": 60, "issued": 7,
                     "expired": 1},
        "learning": {"status": "fresh", "age_seconds": 30, "issued": 7,
                     "settled": 5, "math_ok": True,
                     "model_review_ok": True},
        "does_not_prove_prediction_edge": True,
    }


def _probe(store, now) -> dict:
    return {
        "status": "recorded",
        "read_only": True,
        "does_not_prove_prospective_predictions": True,
    }


def test_feed_cycle_stores_the_payload(tmp_path):
    store = SQLiteHotStore(tmp_path / "feed.sqlite")
    feed = learning_receipt_feed.LearningReceiptFeed(
        store, receipt_fn=_receipt, probe_fn=_probe)
    try:
        summary = feed.run_cycle(NOW)
        stored = MaterializedReads(store).read_fresh(
            KIND_LEARNING_CYCLE_RECEIPT, "", 0, now=NOW)
    finally:
        store.close()
    assert summary == {
        "cycle": 1, "outcome": "verified", "forecast": "fresh",
        "learning": "fresh", "probe": "recorded"}
    assert stored["receipt"] == _receipt(store, NOW)
    assert stored["xmarket_probe"]["status"] == "recorded"


def test_feed_cycle_degrades_a_failing_probe(tmp_path):
    def broken_probe(store, now):
        raise RuntimeError("probe store unavailable")

    store = SQLiteHotStore(tmp_path / "feed.sqlite")
    feed = learning_receipt_feed.LearningReceiptFeed(
        store, receipt_fn=_receipt, probe_fn=broken_probe)
    try:
        summary = feed.run_cycle(NOW)
        stored = MaterializedReads(store).read_fresh(
            KIND_LEARNING_CYCLE_RECEIPT, "", 0, now=NOW)
    finally:
        store.close()
    assert summary["outcome"] == "verified"
    assert summary["probe"] == "read_unavailable"
    probe = stored["xmarket_probe"]
    assert probe["status"] == "read_unavailable"
    assert probe["read_only"] is True
    assert probe["does_not_prove_prospective_predictions"] is True


def test_reader_markers_match_the_acceptance_contract(tmp_path, capsys):
    store = SQLiteHotStore(tmp_path / "feed.sqlite")
    feed = learning_receipt_feed.LearningReceiptFeed(
        store, receipt_fn=_receipt, probe_fn=_probe)
    try:
        assert learning_receipt_read.main(store) == 1
        feed.run_cycle(NOW)
        lines = learning_receipt_read.render_markers(store)
        assert learning_receipt_read.main(store) == 0
    finally:
        store.close()
    printed = capsys.readouterr().out.splitlines()
    assert printed == lines
    assert lines[0].startswith(learning_receipt_read.STORED_AT_MARKER)
    stored_at = datetime.fromisoformat(
        lines[0].split("=", 1)[1])
    assert stored_at == NOW
    assert learning_receipt_read.RECEIPT_MARKER == learning_health_receipt.MARKER
    assert learning_receipt_read.PROBE_MARKER == xmarket_shadow_diagnostic.MARKER
    receipt = json.loads(lines[1].split("=", 1)[1])
    assert receipt["outcome"] == "verified"
    assert receipt["forecast"]["status"] == "fresh"
    probe = json.loads(lines[2].split("=", 1)[1])
    assert probe["status"] == "recorded"


_SCENARIO = r"""
import sys

BLOCKED = frozenset({
    "discord", "websockets", "sentry_sdk", "duckdb", "numpy", "pandas",
    "sklearn", "lightgbm", "xgboost", "catboost",
})


class _WorkerEnvBlocker:
    # Refuse bot-only packages as if they were never installed.

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(
                f"No module named {fullname!r} "
                "(blocked: rival-worker environment simulation)")
        return None


sys.meta_path.insert(0, _WorkerEnvBlocker())
for _name in [m for m in sys.modules if m.split(".")[0] in BLOCKED]:
    del sys.modules[_name]

import tempfile
from datetime import UTC, datetime
from pathlib import Path

# The whole receipt path, named explicitly so a new bot-only import on
# any of it fails here even before the cycle runs.
import parlay_bot.perpetuals.cycle_heartbeats  # noqa: F401
import parlay_bot.perpetuals.learning_health_receipt  # noqa: F401
import parlay_bot.perpetuals.learning_receipt_feed  # noqa: F401
import parlay_bot.perpetuals.learning_receipt_read  # noqa: F401
import parlay_bot.perpetuals.xmarket_shadow_diagnostic  # noqa: F401
from parlay_bot.perpetuals import learning_receipt_feed, learning_receipt_read
from parlay_bot.storage.hot import SQLiteHotStore
from parlay_bot.storage.materialized_reads import (
    KIND_LEARNING_CYCLE_RECEIPT,
    MaterializedReads,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
with tempfile.TemporaryDirectory() as tmp:
    store = SQLiteHotStore(Path(tmp) / "worker.sqlite")
    try:
        feed = learning_receipt_feed.LearningReceiptFeed(
            store,
            receipt_fn=lambda store, now: {"outcome": "verified"},
            probe_fn=lambda store, now: {"status": "recorded"})
        feed.run_cycle(NOW)
        stored = MaterializedReads(store).read_fresh(
            KIND_LEARNING_CYCLE_RECEIPT, "", 0, now=NOW)
        assert stored["receipt"]["outcome"] == "verified"
        lines = learning_receipt_read.render_markers(store)
        assert lines is not None and len(lines) == 3
    finally:
        store.close()
print("WORKER_ENV_OK")
"""


def test_receipt_path_runs_without_bot_dependencies():
    env = dict(os.environ)
    pythonpath = [str(ROOT), str(ROOT / "src")]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    result = subprocess.run(
        [sys.executable, "-c", _SCENARIO],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=600,
        check=False)
    assert result.returncode == 0 and "WORKER_ENV_OK" in result.stdout, (
        "receipt path failed in the simulated worker environment:\n"
        + result.stdout[-2000:] + "\n" + result.stderr[-4000:])
