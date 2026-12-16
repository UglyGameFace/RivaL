from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime

import pytest

from parlay_bot.perpetuals import host_memory
from parlay_bot.perpetuals.records_backup import TABLES, RecordsBackup, file_name
from parlay_bot.storage.hot import SQLiteHotStore


@dataclass
class Stored:
    file_id: str


class FakeDrive:
    def __init__(self):
        self.saved = {}

    async def ensure_history_file(self, *, artifact, batch_id, mime_type):
        with gzip.open(artifact.path, "rt") as handle:
            self.saved[batch_id] = [json.loads(line) for line in handle]
        return Stored(file_id=f"id-{len(self.saved)}")

    async def find_history_file(self, *, batch_id):
        return None

    async def read_history_file(self, obj, *, max_bytes=64 * 1024 * 1024):
        raise AssertionError("no stored file to read")


class StoredDrive(FakeDrive):
    """A Drive already holding one day file, uploaded by an attempt
    that died before marking the day (scan 73: the upload and the
    mark are two writes in two systems)."""

    def __init__(self, rows):
        super().__init__()
        import hashlib
        import io

        payload = "".join(json.dumps(r) + "\n" for r in rows).encode()
        buffer = io.BytesIO()
        with gzip.GzipFile(filename="", mode="wb", fileobj=buffer,
                           mtime=0) as handle:
            handle.write(payload)
        self.data = buffer.getvalue()
        self.md5 = hashlib.md5(self.data).hexdigest()
        self.uploads = 0

    async def find_history_file(self, *, batch_id):
        from parlay_bot.archive.models import DriveObject

        return DriveObject(
            file_id="id-stored", name="stored.ndjson.gz",
            size_bytes=len(self.data), md5=self.md5,
            parents=("history",))

    async def read_history_file(self, obj, *, max_bytes=64 * 1024 * 1024):
        assert obj.file_id == "id-stored"
        return self.data

    async def ensure_history_file(self, *, artifact, batch_id, mime_type):
        self.uploads += 1
        return await super().ensure_history_file(
            artifact=artifact, batch_id=batch_id, mime_type=mime_type)


@pytest.fixture(autouse=True)
def _no_memory_pressure(monkeypatch):
    # run_once pauses under host memory pressure. Pin a calm host so these
    # tests do not depend on the test runner's RSS/cgroup usage (in CI the
    # earlier LightGBM-trained fixtures can push the runner past 83% of the
    # 512 MB fallback limit).
    calm = host_memory.HostMemory(rss_bytes=0, limit_bytes=512 * host_memory.MIB,
                                  oom_kills=0)
    monkeypatch.setattr(host_memory, "snapshot", lambda: calm)


@pytest.mark.asyncio
async def test_memory_pressure_pauses_the_backup(tmp_path, monkeypatch):
    store = SQLiteHotStore(tmp_path / "busy.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_intelligence_calls (asset TEXT, issued_at TEXT)")
            conn.execute("INSERT INTO rival_intelligence_calls VALUES "
                         "('BTC', '2026-11-02T10:00:00+00:00')")
        tight = host_memory.HostMemory(rss_bytes=500 * host_memory.MIB,
                                       limit_bytes=512 * host_memory.MIB, oom_kills=0)
        monkeypatch.setattr(host_memory, "snapshot", lambda: tight)
        drive = FakeDrive()
        backup = RecordsBackup(store, drive, tmp_path / "work")
        now = datetime(2026, 11, 3, 12, tzinfo=UTC)
        assert await backup.run_once(now) == {"saved": 0, "rows": 0, "failed": 0}
        assert drive.saved == {}
    finally:
        store.close()


@pytest.mark.asyncio
async def test_each_completed_day_is_saved_once(tmp_path):
    store = SQLiteHotStore(tmp_path / "records.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_intelligence_calls (asset TEXT, issued_at TEXT)")
            for when in ("2026-11-01T10:00:00+00:00", "2026-11-01T23:59:00+00:00",
                         "2026-11-02T00:01:00+00:00", "2026-11-03T09:00:00+00:00"):
                conn.execute("INSERT INTO rival_intelligence_calls VALUES ('BTC', ?)", (when,))
        drive = FakeDrive()
        backup = RecordsBackup(store, drive, tmp_path / "work")
        now = datetime(2026, 11, 3, 12, tzinfo=UTC)
        result = await backup.run_once(now)
        # Nov 1 and Nov 2 are complete; Nov 3 is still in progress.
        assert result == {"saved": 2, "rows": 3, "failed": 0}
        assert len(drive.saved["records-rival_intelligence_calls-2026-11-01"]) == 2
        assert len(drive.saved["records-rival_intelligence_calls-2026-11-02"]) == 1
        assert set(drive.saved) == {"records-rival_intelligence_calls-2026-11-01",
                                    "records-rival_intelligence_calls-2026-11-02"}
        await backup.run_once(now)  # older, empty days: markers only, no files
        assert len(drive.saved) == 2
        assert not list((tmp_path / "work").glob("*"))  # temp files removed
        assert file_name("perp_liquidity_5m", date(2026, 11, 1)) == \
            "rival-records__perp_liquidity_5m__2026-11-01.ndjson.gz"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_perp_contexts_day_file_is_the_trainer_export(tmp_path):
    """Pin the perp-context export contract the weekly trainer restores.

    research/perp_context_export.py restores the perp_market_contexts
    day files by table name, day column and file naming, and consumes
    exactly the stored columns. Any drift here silently unfeeds the
    contract perp_context feature group, so it fails loudly instead.
    """
    assert ("perp_market_contexts", "observed_at", (("", ()),)) in TABLES
    assert file_name("perp_market_contexts", date(2026, 11, 30)) == \
        "rival-records__perp_market_contexts__2026-11-30.ndjson.gz"
    store = SQLiteHotStore(tmp_path / "contexts.sqlite")
    try:
        with store.connect() as conn:
            conn.execute(
                "CREATE TABLE perp_market_contexts (venue TEXT, contract TEXT, "
                "quote TEXT, observed_at TEXT, mark_price REAL, "
                "oracle_price REAL, funding_rate REAL, open_interest_base REAL)")
            conn.execute(
                "INSERT INTO perp_market_contexts VALUES (?,?,?,?,?,?,?,?)",
                ("bitget", "BTCUSDT", "USDT", "2026-11-30T00:05:00+00:00",
                 100.0, 99.5, 0.0001, 12.5))
        drive = FakeDrive()
        backup = RecordsBackup(store, drive, tmp_path / "work")
        backup.initialize()
        rows = await backup.save_day("perp_market_contexts", "observed_at",
                                     date(2026, 11, 30))
        assert rows == 1
        saved = drive.saved["records-perp_market_contexts-2026-11-30"]
        assert saved == [{
            "venue": "bitget", "contract": "BTCUSDT", "quote": "USDT",
            "observed_at": "2026-11-30T00:05:00+00:00", "mark_price": 100.0,
            "oracle_price": 99.5, "funding_rate": 0.0001,
            "open_interest_base": 12.5,
        }]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_a_failed_read_is_retried_not_marked_empty(tmp_path, monkeypatch):
    store = SQLiteHotStore(tmp_path / "flaky.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_intelligence_calls (asset TEXT, issued_at TEXT)")
            conn.execute("INSERT INTO rival_intelligence_calls VALUES "
                         "('BTC', '2026-11-02T10:00:00+00:00')")
        backup = RecordsBackup(store, FakeDrive(), tmp_path / "work")
        real = backup._write

        def flaky(table, *args):
            if table == "rival_intelligence_calls":
                raise TimeoutError("database busy")
            return real(table, *args)

        monkeypatch.setattr(backup, "_write", flaky)
        now = datetime(2026, 11, 3, 12, tzinfo=UTC)
        assert (await backup.run_once(now))["failed"] >= 1
        with store.connect() as conn:
            marked = conn.execute("SELECT COUNT(*) FROM rival_records_backup "
                                  "WHERE table_name='rival_intelligence_calls'").fetchone()[0]
        assert marked == 0  # retried next run, not recorded as an empty day
        monkeypatch.setattr(backup, "_write", real)
        drive = backup.drive
        await backup.run_once(now)
        assert "records-rival_intelligence_calls-2026-11-02" in drive.saved
    finally:
        store.close()


def test_write_exports_exactly_the_days_rows_across_scopes(tmp_path):
    """A scoped table's day file holds exactly that day's rows from every
    scope: the day boundary is inclusive at 00:00 and exclusive at the
    next midnight, other days and out-of-scope assets are left out, and
    the returned count matches the lines written."""
    store = SQLiteHotStore(tmp_path / "scoped.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE perp_forward_audit (asset TEXT, "
                         "horizon_minutes INTEGER, issued_at TEXT, note TEXT)")
            for row in [("BTC", 5, "2026-11-02T00:00:00+00:00", "first-instant"),
                        ("BTC", 5, "2026-11-02T23:59:59+00:00", "last-instant"),
                        ("ETH", 60, "2026-11-02T12:00:00+00:00", "other-scope"),
                        ("BTC", 5, "2026-11-03T00:00:00+00:00", "next-day"),
                        ("BTC", 5, "2026-11-01T23:59:59+00:00", "previous-day"),
                        ("DOGE", 5, "2026-11-02T12:00:00+00:00", "no-such-scope")]:
                conn.execute("INSERT INTO perp_forward_audit VALUES (?,?,?,?)", row)
        backup = RecordsBackup(store, FakeDrive(), tmp_path / "work")
        path = tmp_path / "out.gz"
        count = backup._write("perp_forward_audit", "issued_at",
                              date(2026, 11, 2), path)
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle]
        assert count == 3
        assert sorted(row["note"] for row in lines) == [
            "first-instant", "last-instant", "other-scope"]
    finally:
        store.close()



@pytest.mark.asyncio
async def test_save_day_reconciles_a_stored_file_instead_of_reuploading(tmp_path):
    # The stored file holds the day as it was at upload time; the live
    # table has since gained a late-settling row, so a fresh export can
    # never byte-match the stored one. Reconciliation adopts the stored
    # bytes: no upload, and the mark carries THEIR sha256/file id/rows.
    import hashlib

    store = SQLiteHotStore(tmp_path / "records.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_polymarket_model_forward "
                         "(asset TEXT, issued_at TEXT)")
            for when in ("2026-11-02T10:00:00+00:00",
                         "2026-11-02T11:00:00+00:00",
                         "2026-11-02T12:00:00+00:00"):
                conn.execute("INSERT INTO rival_polymarket_model_forward "
                             "VALUES ('BTC', ?)", (when,))
        stored_rows = [{"asset": "BTC", "issued_at": "2026-11-02T10:00:00+00:00"},
                       {"asset": "BTC", "issued_at": "2026-11-02T11:00:00+00:00"}]
        drive = StoredDrive(stored_rows)
        backup = RecordsBackup(store, drive, tmp_path / "work")
        backup.initialize()
        rows = await backup.save_day(
            "rival_polymarket_model_forward", "issued_at", date(2026, 11, 2))
        assert rows == 2
        assert drive.uploads == 0
        with store.connect() as conn:
            mark = conn.execute(
                "SELECT * FROM rival_records_backup").fetchone()
        assert mark["rows"] == 2
        assert mark["sha256"] == hashlib.sha256(drive.data).hexdigest()
        assert mark["drive_file_id"] == "id-stored"
    finally:
        store.close()


def test_write_is_byte_deterministic(tmp_path):
    # An unchanged day must re-export to identical bytes (zero-mtime,
    # nameless gzip header) so the Drive layer's byte-exact history
    # check can accept a retry of the same export.
    store = SQLiteHotStore(tmp_path / "records.sqlite")
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_intelligence_calls "
                         "(asset TEXT, issued_at TEXT)")
            for when in ("2026-11-01T10:00:00+00:00",
                         "2026-11-01T11:00:00+00:00"):
                conn.execute("INSERT INTO rival_intelligence_calls "
                             "VALUES ('BTC', ?)", (when,))
        backup = RecordsBackup(store, FakeDrive(), tmp_path / "work")
        first, second = tmp_path / "a.gz", tmp_path / "b.gz"
        assert backup._write("rival_intelligence_calls", "issued_at",
                             date(2026, 11, 1), first) == 2
        assert backup._write("rival_intelligence_calls", "issued_at",
                             date(2026, 11, 1), second) == 2
        assert first.read_bytes() == second.read_bytes()
        with gzip.open(first, "rt", encoding="utf-8") as handle:
            assert len([json.loads(line) for line in handle]) == 2
    finally:
        store.close()
