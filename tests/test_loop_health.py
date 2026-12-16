"""Loop health record (2026-12-15): the desk-trigger / learner /
composed chain writes a durable heartbeat + last-action + last-error
+ current step per component, so a stall like the 2026-12-15
~3h55m zero-row chain stop is diagnosable from the record alone.

The write path is failure-isolated and off the decision path:
note() is memory-only and never raises; record_snapshot() runs in a
worker thread, swallows DB failures, and surfaces them on the
writer's own row at the next successful snapshot.
"""
from parlay_bot.perpetuals.loop_health import (
    TABLE,
    WRITER_LOOP,
    LoopHealthRecorder,
)
from parlay_bot.storage.hot import SQLiteHotStore


def _recorder(tmp_path):
    store = SQLiteHotStore(tmp_path / "health.sqlite")
    recorder = LoopHealthRecorder(store)
    recorder.initialize()
    return store, recorder


def test_initialize_is_idempotent(tmp_path):
    store, recorder = _recorder(tmp_path)
    recorder.initialize()
    recorder.initialize()
    with store.connect() as conn:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLE in names


def test_snapshot_writes_one_row_per_component(tmp_path):
    _, recorder = _recorder(tmp_path)
    recorder.note("trigger_loop", "watch_scopes",
                  action="watching 12 scopes")
    recorder.note("trigger_scope:BTC:5m", "watch_window",
                  action="slug=btc-updown-5m-1 window=1")
    recorder.note("measure_trigger_fire", "record_read",
                  action="slug=btc-updown-5m-1 state=ok attempts=3")
    assert recorder.record_snapshot() == 4  # 3 components + writer

    latest = {row["loop_name"]: row for row in recorder.latest()}
    assert latest["trigger_loop"]["step"] == "watch_scopes"
    assert latest["trigger_loop"]["error"] is None
    assert latest["trigger_scope:BTC:5m"]["step"] == "watch_window"
    assert "slug=btc-updown-5m-1" in latest[
        "trigger_scope:BTC:5m"]["action"]
    assert latest["measure_trigger_fire"]["iteration"] == 1
    assert latest[WRITER_LOOP]["step"] == "record_snapshot"


def test_heartbeats_accrue_and_iterations_advance(tmp_path):
    _, recorder = _recorder(tmp_path)
    recorder.note("composed_sweep", "compose_pending", action="counts={}")
    recorder.record_snapshot()
    recorder.note("composed_sweep", "compose_pending",
                  action="counts={'composed': 2}")
    recorder.record_snapshot()
    rows = recorder.recent(limit=10)
    sweep_rows = [r for r in rows if r["loop_name"] == "composed_sweep"]
    assert len(sweep_rows) == 2
    assert sweep_rows[0]["iteration"] == 2
    assert sweep_rows[0]["recorded_at"] >= sweep_rows[1]["recorded_at"]


def test_last_error_is_sticky_across_later_notes(tmp_path):
    _, recorder = _recorder(tmp_path)
    recorder.note("read_sweep", "record_missing_reads",
                  error="RuntimeError: boom")
    recorder.note("read_sweep", "record_missing_reads",
                  action="counts={'recorded': 1}")
    recorder.record_snapshot()
    latest = {row["loop_name"]: row for row in recorder.latest()}
    assert latest["read_sweep"]["error"] == "RuntimeError: boom"
    assert latest["read_sweep"]["action"] == "counts={'recorded': 1}"


def test_note_truncates_and_never_raises(tmp_path):
    _, recorder = _recorder(tmp_path)
    recorder.note("x" * 500, "s" * 500, action="a" * 5000,
                  error="e" * 5000)
    recorder.record_snapshot()
    row = next(r for r in recorder.latest()
               if r["loop_name"].startswith("x"))
    assert len(row["loop_name"]) <= 120
    assert len(row["action"]) <= 500
    assert len(row["error"]) <= 500


class _BrokenStore:
    """A store whose every connection fails, like a dead DB."""

    class _Db:
        backend = "sqlite"
        auto_increment_primary_key = "INTEGER PRIMARY KEY AUTOINCREMENT"

    database = _Db()

    def connect(self):
        raise RuntimeError("db is down")


def test_snapshot_failure_is_swallowed_and_reported_next_time(tmp_path):
    _store, recorder = _recorder(tmp_path)
    recorder.note("trigger_loop", "watch_scopes", action="watching")
    good_store = recorder.store
    recorder.store = _BrokenStore()
    recorder._initialized = True  # skip re-create against broken store
    assert recorder.record_snapshot() == 0  # no raise, nothing written
    recorder.store = good_store
    assert recorder.record_snapshot() >= 2
    latest = {row["loop_name"]: row for row in recorder.latest()}
    assert "db is down" in latest[WRITER_LOOP]["error"]
