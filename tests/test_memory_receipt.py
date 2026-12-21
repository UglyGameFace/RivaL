"""The memory receipt names the object types that grew, without values."""
import logging

from parlay_bot.discord_app import memory_receipt
from parlay_bot.discord_app.memory_receipt import MemoryReceipt


class _Snap:
    def __init__(self, rss):
        self.rss_bytes = rss
        self.detail = "cgroup_mb=1"


def test_deep_size_yields_the_gil_without_changing_totals(monkeypatch):
    """Step 1 of the loop-stall fix: the holders walk runs in a
    worker thread and now relinquishes the GIL on its
    deadline-check cadence, so a multi-million-pop run no longer
    starves the event loop thread sharing the interpreter. The byte
    total it computes is unchanged."""
    import time as real_time
    from types import SimpleNamespace

    from parlay_bot.discord_app.memory_receipt import _deep_size

    graph = [{"k": i, "v": [i, i + 1]} for i in range(3000)]
    baseline = _deep_size(graph, set(), [10_000_000])
    assert baseline > 0

    yields = []
    fake_time = SimpleNamespace(
        monotonic=real_time.monotonic,
        sleep=lambda seconds: yields.append(seconds))
    monkeypatch.setattr(memory_receipt, "time", fake_time)
    total = _deep_size(graph, set(), [10_000_000])
    assert total == baseline
    assert yields and all(seconds == 0 for seconds in yields)


def test_growth_is_reported_with_the_types_that_grew(monkeypatch, caplog):
    readings = iter([100 * 2**20, 120 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot", lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()

    class LeakyThing:
        pass

    hoard = [LeakyThing() for _ in range(5000)]
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        line = receipt.sample()
    assert "grew_mb=20" in line and "LeakyThing+" in line
    assert any("memory receipt" in r.getMessage() for r in caplog.records)
    del hoard


def _receipt_with_readings(monkeypatch, readings_mb):
    readings = iter([r * 2**20 for r in readings_mb])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot",
                        lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    return MemoryReceipt()


def _receipt_records(caplog):
    return [r for r in caplog.records
            if r.getMessage().startswith("RivaL memory receipt")]


def test_subthreshold_receipt_is_stored_once_an_hour(monkeypatch, caplog):
    """Slow steady growth (< GREW_MB per sample) is invisible today:
    the receipt logs at INFO and RecentProblems (WARNING+) never stores
    it. The first sub-threshold sample at/after the hourly boundary
    must be promoted to WARNING so one receipt per hour is stored."""
    receipt = _receipt_with_readings(monkeypatch, [100, 103])
    receipt.sample()  # baseline, no grew yet
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # grew_mb=3, sub-threshold, hourly slot due
    records = _receipt_records(caplog)
    assert len(records) == 1 and records[0].levelname == "WARNING"


def test_consecutive_subthreshold_samples_within_the_hour_are_not_all_stored(
        monkeypatch, caplog):
    """The hourly promotion is a cadence, not a level change: the next
    sub-threshold sample inside the same hour stays INFO."""
    receipt = _receipt_with_readings(monkeypatch, [100, 103, 106])
    receipt.sample()
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # promoted (hourly slot)
        receipt.sample()  # grew_mb=3 again, inside the hour
    records = _receipt_records(caplog)
    assert [r.levelname for r in records] == ["WARNING", "INFO"]


def test_big_step_is_stored_immediately_regardless_of_the_hourly_timer(
        monkeypatch, caplog):
    """A >= GREW_MB step keeps logging WARNING at once, even when the
    hourly slot was just consumed by the previous sample."""
    receipt = _receipt_with_readings(monkeypatch, [100, 103, 120])
    receipt.sample()
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # hourly promotion consumes the slot
        receipt.sample()  # grew_mb=17: a real step, stored immediately
    records = _receipt_records(caplog)
    assert [r.levelname for r in records] == ["WARNING", "WARNING"]


def test_hourly_receipt_reaches_recent_problems_storage(monkeypatch):
    """End to end through the WARNING+ handler: a sub-threshold hourly
    receipt lands in RecentProblems' pending store; an in-hour one does
    not."""
    from parlay_bot.discord_app.error_log import RecentProblems

    handler = RecentProblems()
    logger = logging.getLogger("parlay_bot.discord_app.memory_receipt")
    logger.addHandler(handler)

    def receipt_pending() -> int:
        # Only the receipt template counts here: a stored receipt may
        # legitimately carry companion stored lines (bytes, holders,
        # containers) on their own templates, and this test's subject
        # is the RECEIPT's storage cadence, not theirs.
        return sum(v[0] for k, v in handler._pending.items()
                   if k[3].startswith("RivaL memory receipt"))

    try:
        receipt = _receipt_with_readings(monkeypatch, [100, 103, 106])
        receipt.sample()
        receipt.sample()  # hourly: stored
        assert receipt_pending() == 1
        receipt.sample()  # in-hour sub-threshold: not stored
        assert receipt_pending() == 1
    finally:
        logger.removeHandler(handler)


def test_malloc_trim_is_safe_to_call():
    assert memory_receipt._malloc_trim() in (True, False)


def test_limit_allocator_arenas_sets_the_glibc_cap(monkeypatch):
    """The arena cap is the retention fix for the 2026-11-26 kill: freed
    blocks stranded in per-thread arenas (642 MB anonymous vs 150 MB main
    heap, holders flat) that malloc_trim cannot drain."""
    import ctypes

    calls = []

    class FakeLibc:
        def mallopt(self, param, value):
            calls.append((param, value))
            return 1

    monkeypatch.setattr(ctypes, "CDLL", lambda name: FakeLibc())
    assert memory_receipt.limit_allocator_arenas() is True
    assert calls == [(memory_receipt.M_ARENA_MAX, memory_receipt.ARENA_CAP)]


def test_limit_allocator_arenas_is_a_safe_noop_without_glibc(monkeypatch):
    import ctypes

    def no_libc(name):
        raise OSError("no libc here")

    monkeypatch.setattr(ctypes, "CDLL", no_libc)
    assert memory_receipt.limit_allocator_arenas() is False


def test_byte_census_names_payload_growth_counts_cannot_see(monkeypatch, caplog):
    """The 2026-11-27 +95 MB step's count leaders were ~880 small tick
    objects -- the retained bytes sat in payloads, where one object
    counts once no matter how many megabytes it carries. The receipt
    must report per-type BYTE growth alongside the counts.

    The bytes ride their OWN log line ("RivaL memory bytes %s"), never
    the receipt line: the problem log truncates stored text at 180
    chars, the receipt's top_growth segment eats that whole budget,
    and in every stored receipt since the census deployed the bytes
    segment fell off the end (found 2026-11-28 on +131/+163 MB steps
    whose stored text ends inside top_growth)."""
    readings = iter([100 * 2**20, 120 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot", lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()
    # A GC-tracked payload carrier: bytes/str themselves are not
    # GC-tracked, so the census sees payloads through their containers
    # and array buffers -- a 4M-slot list carries ~32 MB of slots.
    payload = [None] * (4 * 2**20)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        line = receipt.sample()
    assert "top_bytes" not in line
    byte_lines = [r.getMessage() for r in caplog.records
                  if r.getMessage().startswith("RivaL memory bytes")]
    assert len(byte_lines) == 1 and "list+" in byte_lines[0]
    # The dedicated line fits the 180-char stored-text budget whole.
    assert len(byte_lines[0]) <= 180
    del payload


def test_receipt_line_marks_the_arena_cap_state(monkeypatch):
    """Every stored receipt proves whether the running instance booted
    with the arena cap applied."""
    readings = iter([100 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot", lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    monkeypatch.setattr(memory_receipt, "limit_allocator_arenas", lambda: True)
    line = MemoryReceipt().sample()
    assert "arenas=capped" in line


def test_growth_attribution_survives_the_stored_text_budget(monkeypatch):
    """The problem log stores only the first 180 chars of a record.

    The receipt used to put the host detail before grew_mb/top_growth,
    so every stored receipt was truncated mid-word and the growth
    attribution never reached durable storage (found on the receipts
    from the 2026-11-26 RAM kill). Growth fields must come first.
    """
    class VerboseSnap:
        def __init__(self, rss):
            self.rss_bytes = rss
            self.detail = " ".join(f"detail{i}" for i in range(40))

    readings = iter([100 * 2**20, 130 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot",
                        lambda: VerboseSnap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()

    class LeakyThing:
        pass

    hoard = [LeakyThing() for _ in range(5000)]
    line = receipt.sample()
    assert line.index("top_growth=[") < 180
    assert "LeakyThing+" in line[:180]
    del hoard


def test_stepped_walk_top_holder_lands_on_the_stored_holders_line(monkeypatch, caplog):
    """A growth step's holders walk must name its top holder on the
    dedicated holders line at warning level: the per-rank lines log at
    INFO below pressure and are never stored, and the receipt line's own
    top_growth segment eats the whole 180-char storage budget (proven
    live 2026-11-26: the stored receipt ended at "hold"), so the holders
    list needs its own stored line to reach durable storage."""
    readings = iter([100 * 2**20, 120 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot", lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.big_cache = {i: list(range(50)) for i in range(4000)}
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        line = receipt.sample()
    assert "holders=[" not in line
    combined = [r for r in caplog.records
                if r.getMessage().startswith("RivaL memory holders ")]
    assert combined, [r.getMessage() for r in caplog.records]
    assert "Holder.big_cache=" in combined[0].getMessage()
    assert combined[0].levelname == "WARNING"  # grew 20 MB: stored, not INFO
    assert len(combined[0].getMessage()) <= 180
    del holder


def test_memory_holders_names_the_attribute_that_holds_the_bytes():
    from parlay_bot.discord_app.memory_receipt import memory_holders
    from parlay_bot.storage import hot

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.big_cache = {i: list(range(50)) for i in range(2000)}
    holders, partial = memory_holders(top=20)
    assert not partial
    names = dict(holders)
    assert any(name == "Holder.big_cache" for name in names), names
    assert names["Holder.big_cache"] > 512 * 1024
    del holder, hot


def test_memory_holders_does_not_loop_on_test_doubles():
    from unittest.mock import MagicMock

    from parlay_bot.discord_app.memory_receipt import memory_holders

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.double = MagicMock()
    holder.cache = {i: list(range(50)) for i in range(2000)}
    holders, partial = memory_holders(top=20)  # must finish, not walk the mock forever
    assert not partial
    names = dict(holders)
    assert "Holder.cache" in names
    del holder


def test_growth_step_triggers_holders_below_high_rss(monkeypatch, caplog):
    """The Nov 5 kill's +89 MB step fell between the 2-hour high-RSS slots.

    A receipt that itself sees >=8 MB growth must run the holders walk on
    that receipt, even while RSS is still below the 350 MB high line.
    """
    readings = iter([100 * 2**20, 120 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot", lambda: _Snap(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.big_cache = {i: list(range(50)) for i in range(2000)}
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        line = receipt.sample()
    assert "grew_mb=20" in line
    # The per-rank holder lines specifically (the combined holders line is
    # asserted separately in the stepped-walk test above).
    holders = [r for r in caplog.records
               if "RivaL memory holder #" in r.getMessage()
               and "Holder.big_cache" in r.getMessage()]
    assert holders, [r.getMessage() for r in caplog.records]
    # Attribution is information while memory is fine: it must not land on
    # the status card as a red warning. The growth line itself still does.
    assert {r.levelname for r in holders} == {"INFO"}
    assert any(r.levelname == "WARNING" and "grew_mb=20" in r.getMessage()
               for r in caplog.records)
    del holder


def test_holders_are_a_warning_only_when_memory_is_tight(monkeypatch, caplog):
    class Tight(_Snap):
        pressure = True

    readings = iter([100 * 2**20, 120 * 2**20])
    monkeypatch.setattr(memory_receipt.host_memory, "snapshot",
                        lambda: Tight(next(readings)))
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: False)
    receipt = MemoryReceipt()
    receipt.sample()

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.big_cache = {i: list(range(50)) for i in range(2000)}
    with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()
    holders = [r for r in caplog.records if "Holder.big_cache" in r.getMessage()]
    assert holders and {r.levelname for r in holders} == {"WARNING"}
    del holder


def test_memory_holders_names_bytes_and_text_attributes():
    """A holder keeping megabytes of payload bytes or JSON text is a holder.

    The walk used to skip str/bytes attributes outright, so a raw payload
    or cached document was invisible to attribution.
    """
    from parlay_bot.discord_app.memory_receipt import memory_holders

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.payload = b"x" * (2 * 1024 * 1024)
    holder.document = "y" * (2 * 1024 * 1024)
    holders, partial = memory_holders(top=20)
    assert not partial
    names = dict(holders)
    assert names["Holder.payload"] >= 2 * 1024 * 1024
    assert names["Holder.document"] >= 2 * 1024 * 1024
    del holder


def test_memory_holders_reports_a_partial_walk():
    """A budget-exhausted walk says so; a partial list is not "nothing big"."""
    from parlay_bot.discord_app.memory_receipt import memory_holders

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.cache = {i: list(range(50)) for i in range(2000)}
    _, partial = memory_holders(top=20, node_budget=10)
    assert partial
    del holder


def test_memory_holders_stops_at_its_deadline_and_says_partial():
    """The walk is wall-clock bounded, not just node bounded (2026-12-01:
    a sample that entered the walk never returned and the stored receipt
    stream stopped silently for ~9 hours). A zero-length budget of time
    ends the walk at once, reported partial -- never a hang."""
    import time as _time

    from parlay_bot.discord_app.memory_receipt import memory_holders

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.cache = {i: list(range(50)) for i in range(2000)}
    started = _time.monotonic()
    _, partial = memory_holders(top=20, timeout_s=0)
    assert _time.monotonic() - started < 5
    assert partial
    del holder


def test_memory_holders_within_its_deadline_is_not_partial():
    """A generous deadline must not misfire on an ordinary walk."""
    from parlay_bot.discord_app.memory_receipt import memory_holders

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    holder.cache = {i: list(range(50)) for i in range(2000)}
    holders, partial = memory_holders(top=20, timeout_s=60)
    assert not partial
    assert "Holder.cache" in dict(holders)
    del holder


def test_census_delta_math_on_a_synthetic_pair():
    """The job-census helper is pure delta math on a before/after pair:
    signed RSS delta, positive count growth only, byte deltas only at
    payload scale (>= 1 MB), in the receipt's own formats."""
    from collections import Counter

    mib = memory_receipt.MIB
    before = (100 * mib, Counter({"dict": 10, "list": 5}),
              Counter({"dict": 3 * mib, "bytes": 2 * mib}))
    after = (137 * mib, Counter({"dict": 25, "list": 5, "tuple": 3}),
             Counter({"dict": 3 * mib + mib // 2, "bytes": 5 * mib}))
    delta = memory_receipt.census_delta(before, after)
    assert delta["rss_delta_mb"] == 37
    assert delta["top_counts"] == "dict+15, tuple+3"
    # dict grew by only 0.5 MB (below the payload floor); bytes +3.0 MB.
    assert delta["top_bytes"] == "bytes+3.0"


def test_census_delta_handles_shrinkage_and_no_growth():
    from collections import Counter

    mib = memory_receipt.MIB
    before = (200 * mib, Counter({"dict": 10}), Counter({"dict": 4 * mib}))
    after = (180 * mib, Counter({"dict": 4}), Counter({"dict": 4 * mib}))
    delta = memory_receipt.census_delta(before, after)
    assert delta["rss_delta_mb"] == -20
    assert delta["top_counts"] == ""
    assert delta["top_bytes"] == ""


def test_log_job_census_emits_the_plan_line(monkeypatch, caplog):
    """One INFO line per job run, in the setup plan's exact format."""
    from collections import Counter

    mib = memory_receipt.MIB
    before = (100 * mib, Counter({"dict": 1}), Counter({"dict": mib}))
    after = (112 * mib, Counter({"dict": 9}), Counter({"dict": 3 * mib}))
    monkeypatch.setattr(memory_receipt, "census_snapshot", lambda: after)
    with caplog.at_level(logging.INFO,
                         logger="parlay_bot.discord_app.memory_receipt"):
        line = memory_receipt.log_job_census("archive", before)
    assert line == ("memory census job=archive rss_delta_mb=12 "
                    "top_counts=[dict+8] top_bytes=[dict+2.0]")
    assert any(line in r.getMessage() for r in caplog.records)


def test_census_snapshot_tolerates_a_snapshot_without_rss(monkeypatch):
    """Callers stub host_memory.snapshot() with partial namespaces (the
    records-loop tests stub one carrying only .pressure); the census
    must read RSS defensively instead of killing the bracketed job."""
    import types

    monkeypatch.setattr(memory_receipt.host_memory, "snapshot",
                        lambda: types.SimpleNamespace(pressure=False))
    rss, counts, sizes = memory_receipt.census_snapshot()
    assert rss == 0 and counts and sizes is not None


def test_census_start_and_log_job_census_never_raise(monkeypatch):
    """Additive logging only: a broken census yields no bracket and no
    line, never an exception into the job loop."""
    def boom():
        raise RuntimeError("no census here")

    monkeypatch.setattr(memory_receipt, "census_snapshot", boom)
    assert memory_receipt.census_start() is None
    assert memory_receipt.log_job_census("archive", None) == ""
    assert memory_receipt.log_job_census("archive", (0, {}, {})) == ""


class _FakeCensusConn:
    """Connection double recording every execute for field assertions."""

    def __init__(self, calls):
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self._calls.append((sql, tuple(params)))
        import types

        return types.SimpleNamespace(rowcount=1)


class _FakeCensusStore:
    """Store double with just the surface MemoryCensusLog touches."""

    def __init__(self):
        import types

        self.database = types.SimpleNamespace(
            auto_increment_primary_key="INTEGER PRIMARY KEY AUTOINCREMENT")
        self.calls = []

    def connect(self):
        return _FakeCensusConn(self.calls)


def _synthetic_pair():
    from collections import Counter

    mib = memory_receipt.MIB
    before = (100 * mib, Counter({"dict": 1}), Counter({"dict": mib}))
    after = (112 * mib, Counter({"dict": 9}), Counter({"dict": 3 * mib}))
    return before, after


def test_log_job_census_persists_the_row_with_correct_fields(monkeypatch):
    """With a store, the census reading lands in rival_memory_census_runs
    with the same numbers the stdout line carries -- the durable copy
    whose absence made the 2026-11-30 classification window
    unrecoverable."""
    from datetime import UTC, datetime

    before, after = _synthetic_pair()
    monkeypatch.setattr(memory_receipt, "census_snapshot", lambda: after)
    store = _FakeCensusStore()
    line = memory_receipt.log_job_census("archive", before, store)
    assert "rss_delta_mb=12" in line
    inserts = [(sql, params) for sql, params in store.calls
               if sql.lstrip().upper().startswith("INSERT")]
    assert len(inserts) == 1
    _, params = inserts[0]
    job, recorded_at, rss_before, rss_after, rss_delta, top_counts, top_bytes = params
    assert job == "archive"
    stamp = datetime.fromisoformat(recorded_at)
    assert stamp.tzinfo is not None
    assert abs((datetime.now(UTC) - stamp).total_seconds()) < 60
    assert (rss_before, rss_after, rss_delta) == (100, 112, 12)
    assert top_counts == "dict+8"
    assert top_bytes == "dict+2.0"


def test_memory_census_log_round_trip_on_a_real_store(tmp_path):
    """The stored row reads back verbatim through latest(), and a
    second run for the same job appends rather than overwriting."""
    from parlay_bot.discord_app.memory_census_log import MemoryCensusLog
    from parlay_bot.storage.hot import SQLiteHotStore

    store = SQLiteHotStore(tmp_path / "census.sqlite")
    try:
        log = MemoryCensusLog(store)
        assert log.latest("archive") is None
        from datetime import UTC, datetime

        written = log.record_run(
            job="archive", recorded_at=datetime.now(UTC),
            rss_before_mb=100, rss_after_mb=112, rss_delta_mb=12,
            top_counts="dict+8", top_bytes="dict+2.0")
        assert written == 1
        row = log.latest("archive")
        assert row["job"] == "archive"
        assert row["rss_before_mb"] == 100
        assert row["rss_after_mb"] == 112
        assert row["rss_delta_mb"] == 12
        assert row["top_counts"] == "dict+8"
        assert row["top_bytes"] == "dict+2.0"
        log.record_run(
            job="archive", recorded_at=datetime.now(UTC),
            rss_before_mb=112, rss_after_mb=112, rss_delta_mb=0,
            top_counts="", top_bytes="")
        with store.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM rival_memory_census_runs"
            ).fetchone()["n"]
        assert count == 2
    finally:
        store.close()


def test_log_job_census_survives_a_failing_store(monkeypatch, caplog):
    """Persistence is best-effort: a store that raises on connect must
    not break the job -- the line is still emitted and returned, with
    a warning naming the failure."""
    before, after = _synthetic_pair()
    monkeypatch.setattr(memory_receipt, "census_snapshot", lambda: after)

    class _DeadStore:
        def connect(self):
            raise RuntimeError("database is gone")

    with caplog.at_level(logging.WARNING,
                         logger="parlay_bot.discord_app.memory_receipt"):
        line = memory_receipt.log_job_census("archive", before, _DeadStore())
    assert line == ("memory census job=archive rss_delta_mb=12 "
                    "top_counts=[dict+8] top_bytes=[dict+2.0]")
    assert any("persist for job=archive failed" in r.getMessage()
               for r in caplog.records)


def test_log_job_census_releases_before_the_after_snapshot(monkeypatch, caplog):
    """Job-end release (2026-12-01 census verdict): the wrapped job's
    freed memory goes back to the OS BEFORE the after snapshot, so the
    stored census row is the post-release reading; the release gets its
    own line and the census line's format is unchanged."""
    mib = memory_receipt.MIB
    before, after = _synthetic_pair()
    calls = []

    def _release():
        calls.append("release")
        return 7, True

    def _snapshot():
        calls.append("snapshot")
        return after

    monkeypatch.setattr(memory_receipt.host_memory, "snapshot",
                        lambda: _Snap(150 * mib))
    monkeypatch.setattr(memory_receipt, "release_job_memory", _release)
    monkeypatch.setattr(memory_receipt, "census_snapshot", _snapshot)
    with caplog.at_level(logging.INFO,
                         logger="parlay_bot.discord_app.memory_receipt"):
        line = memory_receipt.log_job_census("archive", before)
    assert calls == ["release", "snapshot"]
    assert line == ("memory census job=archive rss_delta_mb=12 "
                    "top_counts=[dict+8] top_bytes=[dict+2.0]")
    assert any("memory release job=archive released_mb=38 collected=7 "
               "trimmed=True" in r.getMessage() for r in caplog.records)


def test_release_job_memory_never_raises(monkeypatch):
    """A failing gc must not turn the release into a job failure: the
    trim still runs and the pair comes back as (0, trimmed)."""
    def boom():
        raise RuntimeError("gc is broken")

    monkeypatch.setattr(memory_receipt.gc, "collect", boom)
    monkeypatch.setattr(memory_receipt, "_malloc_trim", lambda: True)
    assert memory_receipt.release_job_memory() == (0, True)


def test_wrapped_job_transient_is_returned_at_job_end():
    """Regression for the 2026-12-01 census verdict: records_backup's
    +363 MB step (and archive's fifteen +22..+55 MB steps) carried no
    tracked-object growth -- freed transients the allocator kept mapped,
    with the 03:21Z kill landing minutes after the biggest step closed
    at its held level. A wrapped job that allocates and drops a large
    transient must end near its starting RSS once log_job_census has
    run its job-end release; without the release the freed ~192 MB
    stays resident in the arenas and this delta stays large."""
    import sys

    import pytest

    if sys.platform != "linux":
        pytest.skip("glibc malloc_trim is Linux-only")
    try:
        import ctypes

        ctypes.CDLL("libc.so.6")
    except (OSError, AttributeError):
        pytest.skip("glibc unavailable")
    memory_receipt.release_job_memory()  # settle this process first
    before = memory_receipt.census_start()
    assert before is not None
    # ~192 MB of small non-GC-tracked payloads (32 KB each: arena-served,
    # never mmap-sized) -- the production steps' exact shape -- allocated
    # in waves interleaved with persistent pins and capped by a live
    # block, the way a long-lived process's heap actually fragments.
    # (A single contiguous transient self-trims on free and would not
    # discriminate; the pinned shape holds +167 MB resident without the
    # release and +2 MB with it, measured on this platform.)
    keep = []
    chunks = []
    for _wave in range(8):
        for _ in range(768):
            chunks.append(bytes(32768))
        keep.append(bytearray(65536))
    cap = bytearray(2 * memory_receipt.MIB)
    assert sum(len(c) for c in chunks) >= 192 * memory_receipt.MIB
    del chunks
    line = memory_receipt.log_job_census("records_backup", before)
    delta = int(line.split("rss_delta_mb=")[1].split()[0])
    assert delta <= 64
    assert keep and cap  # the pins stay live for the whole bracket


class _Hoard:
    def __init__(self, n):
        self.seen = {i for i in range(n)}
        self.small = {1, 2, 3}


def test_container_census_names_instance_module_and_class_containers():
    """The holders walk sizes only RivaL instance attributes; the
    container census must also name module globals and class
    attributes, by entry count, and skip sub-threshold containers."""
    import sys
    import types as _types

    hoard = _Hoard(memory_receipt.CONTAINER_MIN_LEN + 500)
    fake_module = _types.ModuleType("fake_hoard_module")
    fake_module.big_table = {i: i for i in range(memory_receipt.CONTAINER_MIN_LEN + 900)}
    sys.modules["fake_hoard_module"] = fake_module

    class WithClassHoard:
        registry = [0] * (memory_receipt.CONTAINER_MIN_LEN + 700)

    try:
        census = dict(memory_receipt.container_census(top=50))
    finally:
        del sys.modules["fake_hoard_module"]
    assert census["_Hoard.seen"] == memory_receipt.CONTAINER_MIN_LEN + 500
    assert census["mod:fake_hoard_module.big_table"] == memory_receipt.CONTAINER_MIN_LEN + 900
    assert census["cls:WithClassHoard.registry"] == memory_receipt.CONTAINER_MIN_LEN + 700
    assert "_Hoard.small" not in census
    del hoard


def test_stored_receipt_emits_the_containers_line(monkeypatch, caplog):
    """On a stored receipt, the largest containers land on their own
    WARNING line (the problem log's 180-char budget truncates any
    line they would share)."""
    receipt = _receipt_with_readings(monkeypatch, [100, 130])
    # Far above CONTAINER_MIN_LEN: the test process itself holds
    # containers with thousands of entries (the test runner's own
    # session state), and the line carries only the top few -- the
    # hoard must outrank them deterministically, in any runner.
    hoard = _Hoard(200_000)
    receipt.sample()  # baseline
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # grew_mb=30 -> stored at once
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("RivaL memory containers")]
    assert lines and "_Hoard.seen=" in lines[0]
    del hoard


_BIG_GLOBAL_SET = set(range(300_000))


class _SetHoard:
    def __init__(self, n):
        self.big = set(range(n))


def test_largest_sets_names_an_instance_attribute_set():
    from parlay_bot.discord_app.memory_receipt import largest_sets

    hoard = _SetHoard(300_000)
    try:
        found = {label: (size, n) for label, size, n in largest_sets(top=50)}
    finally:
        del hoard
    assert "_SetHoard.big" in " ".join(found), found
    label = next(k for k in found if "_SetHoard.big" in k)
    assert label.startswith("set:")
    assert found[label][1] == 300_000
    assert found[label][0] >= 4 * 1024 * 1024  # 2^18 slots * 16 B table


def test_largest_sets_names_a_module_global_set():
    from parlay_bot.discord_app.memory_receipt import largest_sets

    found = {label: (size, n) for label, size, n in largest_sets(top=50)}
    label = next((k for k in found if "_BIG_GLOBAL_SET" in k), None)
    assert label is not None, found
    assert label.startswith("set:mod:")
    assert found[label][1] == 300_000


def test_largest_sets_names_a_frame_local_set():
    """A set held only in a suspended task's local: the production
    shape (a running frame's fast locals are invisible to
    get_referrers, but a suspended coroutine's frame is a live GC
    object whose f_locals the scan materializes)."""
    from parlay_bot.discord_app.memory_receipt import largest_sets

    def probe():
        local_hoard = set(range(300_000))
        yield local_hoard  # suspend with the set in the frame locals

    gen = probe()
    next(gen)
    found_list = largest_sets(top=50)
    labels = [label for label, _size, _n in found_list]
    assert any(label.startswith("set:frame:") and "probe" in label
               for label in labels), labels
    del gen


def test_largest_sets_reports_the_int_range_of_the_largest_set():
    """The magnitude bucket (int~1e14) could not separate the key
    spaces that share a digit count; the label now carries the set's
    min..max so a timestamp pack reads as a timestamp pack."""
    from parlay_bot.discord_app.memory_receipt import largest_sets

    base = 179_750_000_000_000
    hoard = _SetHoard(0)
    hoard.big = set(range(base, base + 400_000))
    try:
        found = largest_sets(top=50)
    finally:
        del hoard
    label, _size, n = found[0]
    assert n == 400_000
    assert f"[{base}..{base + 399_999}]" in label, label


class _CellListHoard:
    def __init__(self, cells):
        self.cells = cells


def _orphan_cells(n):
    """A set reachable only through a closure cell held in a list:
    the function that captured it is gone, so the cell->function map
    cannot name it -- the 2026-12-17 production shape."""
    target = set(range(n))

    def inner():
        return len(target)

    return list(inner.__closure__)


def test_largest_sets_names_a_cell_held_in_a_list():
    from parlay_bot.discord_app.memory_receipt import largest_sets

    hoard = _CellListHoard(_orphan_cells(300_000))
    try:
        found_list = largest_sets(top=50)
    finally:
        del hoard
    labels = [label for label, _size, _n in found_list]
    assert any("_CellListHoard.cells" in label and "[cell]" in label
               for label in labels), labels


def test_stored_receipt_emits_per_rank_largest_sets_lines(monkeypatch, caplog):
    """Each rank gets its own stored line: the combined line truncates
    at 180 chars in the problem log, which hid every rank after the
    first through 2026-12-17."""
    receipt = _receipt_with_readings(monkeypatch, [100, 130])
    hoard = _SetHoard(300_000)
    receipt.sample()  # baseline
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # grew_mb=30 -> stored at once
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("RivaL memory largest_sets #")]
    assert lines and lines[0].startswith("RivaL memory largest_sets #1:"), lines
    assert any("_SetHoard.big" in line for line in lines), lines
    del hoard


class _SlotsCellHoard:
    """The 2026-12-17/18 production holder shape, one hop further:
    the list of closure cells lives in a __slots__ attribute, so the
    holder has no __dict__ for the owner map and is not a container
    to recurse into -- v8 dead-ended here (Workstream B, section 4).
    """

    __slots__ = ("cells",)

    def __init__(self, cells):
        self.cells = cells


def test_largest_sets_names_a_slots_holder_of_a_cell_list():
    from parlay_bot.discord_app.memory_receipt import largest_sets

    hoard = _SlotsCellHoard(_orphan_cells(300_000))
    try:
        found_list = largest_sets(top=50)
    finally:
        del hoard
    labels = [label for label, _size, _n in found_list]
    assert any("_SlotsCellHoard.cells" in label for label in labels), labels


class _DirectSlotsHoard:
    __slots__ = ("big",)

    def __init__(self, n):
        self.big = set(range(n))


def test_largest_sets_names_a_direct_slots_attribute_set():
    from parlay_bot.discord_app.memory_receipt import largest_sets

    hoard = _DirectSlotsHoard(300_000)
    try:
        found = {label: (size, n) for label, size, n in largest_sets(top=50)}
    finally:
        del hoard
    label = next((k for k in found if "_DirectSlotsHoard.big" in k), None)
    assert label is not None, found
    assert found[label][1] == 300_000


def test_stored_receipt_largest_sets_rank_templates_are_distinct(
        monkeypatch, caplog):
    """v9: the rank is baked into the stored line's format string, so
    each rank is its own problem-log rollup template. As a %-argument
    (v8) every rank shared one template and the rollup merged their
    counts into a single stored text per hour."""
    receipt = _receipt_with_readings(monkeypatch, [100, 130])
    hoard = _SetHoard(300_000)
    receipt.sample()  # baseline
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # grew_mb=30 -> stored at once
    rank_records = [r for r in caplog.records
                    if r.getMessage().startswith("RivaL memory largest_sets #")]
    assert rank_records, [r.getMessage() for r in caplog.records]
    for record in rank_records:
        # The rank digit is literal text inside msg itself, not an arg.
        assert record.msg.startswith("RivaL memory largest_sets #"), record.msg
        rank_text = record.msg.split("#", 1)[1].split(":", 1)[0]
        assert rank_text.isdigit(), record.msg
    templates = [r.msg for r in rank_records]
    assert len(templates) == len(set(templates)), templates
    del hoard


def test_stored_receipt_emits_the_largest_sets_line(monkeypatch, caplog):
    """On a stored receipt, the largest sets land on their own WARNING
    line, so a "set+NN MB" byte classification gains a named owner in
    durable storage."""
    receipt = _receipt_with_readings(monkeypatch, [100, 130])
    # 500k, larger than the big sets earlier tests in this process
    # leak through stale frames (measured: a 400k leaked set plus
    # two 300k ones outranked a 300k hoard and pushed it out of the
    # top 3 entirely) -- the assertion is about the hoard being
    # NAMED in the stored lines, not about winning a leak race.
    hoard = _SetHoard(500_000)
    receipt.sample()  # baseline
    with caplog.at_level(logging.WARNING, logger="parlay_bot.discord_app.memory_receipt"):
        receipt.sample()  # grew_mb=30 -> stored at once
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("RivaL memory largest_sets")]
    assert lines and any("_SetHoard.big" in line for line in lines), lines
    del hoard


def test_largest_sets_names_a_closure_captured_set():
    """The 2026-12-17T14:09Z live catch: a multi-million-entry set
    whose only referrer was a closure cell. The cell->function map
    must name the function that captured it."""
    from parlay_bot.discord_app.memory_receipt import largest_sets

    def outer():
        captured = set(range(300_000))

        def inner():
            return len(captured)

        return inner

    keep = outer()
    found_list = largest_sets(top=50)
    labels = [label for label, _size, _n in found_list]
    assert any(label.startswith("set:closure:") and "inner" in label
               for label in labels), labels
    del keep


def test_largest_sets_names_a_suspended_generator_cellvar_set():
    """A set held as a cell variable of a suspended generator: the
    frame is reached through the generator object and f_locals
    unwraps the cell."""
    from parlay_bot.discord_app.memory_receipt import largest_sets

    def probe():
        local_hoard = set(range(300_000))

        def inner():
            return len(local_hoard)

        yield inner

    gen = probe()
    next(gen)
    found_list = largest_sets(top=50)
    labels = [label for label, _size, _n in found_list]
    assert any(label.startswith("set:frame:") and "probe" in label
               for label in labels), labels
    del gen


def test_largest_sets_names_a_set_on_another_threads_live_stack():
    """A set held as a cellvar of a function EXECUTING on a worker
    thread: its frame is on no GC list and under no task -- only the
    live-stack scan (sys._current_frames) can name it. This is the
    shape the 2026-12-17T16:19Z catch (set:cell(closure), unnamed)
    reduced to."""
    import threading

    from parlay_bot.discord_app.memory_receipt import largest_sets

    ready = threading.Event()
    release = threading.Event()

    def worker():
        hoard = set(range(300_000))

        def inner():
            return len(hoard)

        ready.set()
        release.wait(30)
        return inner

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        assert ready.wait(10)
        found_list = largest_sets(top=50)
    finally:
        release.set()
        thread.join(10)
    labels = [label for label, _size, _n in found_list]
    assert any(label.startswith("set:frame:") and "worker" in label
               for label in labels), labels


def test_largest_sets_resolves_a_cell_through_its_frame_referrer():
    """A set held as a cellvar whose sharing function is gone: only
    the frame (reached here through a suspended generator) still
    holds the cell. The cell's own referrer walk must name it."""
    from parlay_bot.discord_app.memory_receipt import largest_sets

    def probe():
        local_hoard = set(range(300_000))

        def inner():
            return len(local_hoard)

        yield local_hoard, inner

    gen = probe()
    _inner = next(gen)[1]  # keep only the sharing function, not the set
    found_list = largest_sets(top=50)
    labels = [label for label, _size, _n in found_list]
    assert any("probe" in label for label in labels), labels
    del gen


def test_id_set_membership_matches_a_builtin_set():
    """The walk's visited store must answer membership EXACTLY like the
    plain set it replaces, across growth doublings and after a clear:
    _deep_size's traversal (and therefore every holder size) is a pure
    function of these answers."""
    import random

    from parlay_bot.discord_app.memory_receipt import _IdSet

    rng = random.Random(20261221)
    base = 0x555555554000
    span = (0x7F0000000000 - base) // 16
    ids = set()
    while len(ids) < 120_000:
        ids.add(base + 16 * rng.randrange(0, span))
    table = _IdSet(16)  # minimum size: forces every growth doubling
    ref = set()
    for oid in ids:
        table.add(oid)
        ref.add(oid)
    assert len(table) == len(ref)
    assert all(oid in table for oid in ref)
    absent = [base + 16 * rng.randrange(0, span) for _ in range(20_000)]
    assert not any(a in table for a in absent if a not in ref)
    for oid in list(ref)[:1000]:  # re-adding is a no-op
        table.add(oid)
    assert len(table) == len(ref)
    capacity = table.capacity
    table.clear()
    assert len(table) == 0
    assert not any(oid in table for oid in ref)
    assert table.capacity == capacity  # clear keeps the allocated table


def test_walk_seen_table_is_cleared_between_walks():
    """Ids are unique only among live objects: a table that kept the
    previous walk's ids could alias a new object at a recycled address
    and skip it, silently shrinking the next walk's holder sizes."""
    from parlay_bot.discord_app.memory_receipt import (
        _acquire_walk_seen,
        _release_walk_seen,
    )

    seen, shared = _acquire_walk_seen()
    marker = id(object())
    seen.add(marker)
    assert marker in seen
    _release_walk_seen(seen, shared=shared)
    seen2, shared2 = _acquire_walk_seen()
    try:
        assert len(seen2) == 0
        assert marker not in seen2
        if shared and shared2:
            assert seen2 is seen  # the same flat table is reused
    finally:
        _release_walk_seen(seen2, shared=shared2)


def test_deep_size_with_id_set_matches_plain_set():
    """Equivalence: _deep_size over a shared-subgraph graph must return
    the identical byte total whether the visited store is a plain set
    (the old code) or the _IdSet (the fix) -- same objects visited,
    shared nodes counted once in both."""
    from parlay_bot.discord_app.memory_receipt import _deep_size, _IdSet

    shared_leaf = [list(range(200)) for _ in range(50)]
    graph = {"a": [shared_leaf, shared_leaf], "b": (shared_leaf, [1, 2, 3])}
    with_plain = _deep_size(graph, set(), [1_000_000])
    with_table = _deep_size(graph, _IdSet(), [1_000_000])
    assert with_plain > 0
    assert with_table == with_plain


def test_holders_walk_does_not_build_a_giant_python_set():
    """Repro for the 2026-12-21 root cause: the holders walk used to
    dedupe the graph in a plain set of id() ints -- for an ~800k-object
    graph that is a ~33 MB set table plus ~22 MB of fresh int objects,
    the same allocation shape that made production walks step RSS by
    60-130 MB at 2.5M objects.

    Two measurements, both on one frozen graph so nothing else in the
    process can move them: (1) _deep_size's allocation with a plain set
    (the old store) vs the shared _IdSet warmed to size (the fix), with
    identical byte totals; (2) the real memory_holders walk reuses the
    one shared table -- same object, same capacity, emptied after --
    and reports the identical size for the frozen graph on both walks.
    """
    import tracemalloc

    from parlay_bot.discord_app import memory_receipt
    from parlay_bot.discord_app.memory_receipt import (
        _acquire_walk_seen,
        _deep_size,
        _release_walk_seen,
        memory_holders,
    )

    class Holder:
        pass

    Holder.__module__ = "parlay_bot.test_fixture"
    holder = Holder()
    # ~800k small live objects under one attribute.
    holder.graph = [{"k": i, "v": [i, i + 1]} for i in range(200_000)]

    def traced_deep_size(graph, seen):
        tracemalloc.start()
        try:
            total = _deep_size(graph, seen, [10_000_000])
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return total, peak

    total_set, peak_set = traced_deep_size(holder.graph, set())
    seen, shared = _acquire_walk_seen()
    _deep_size(holder.graph, seen, [10_000_000])  # warm the table to size
    _release_walk_seen(seen, shared=shared)
    seen, shared = _acquire_walk_seen()
    try:
        total_table, peak_table = traced_deep_size(holder.graph, seen)
    finally:
        _release_walk_seen(seen, shared=shared)
    assert total_table == total_set and total_set > 0
    assert peak_table < peak_set // 3, (peak_set, peak_table)

    holders1, partial1 = memory_holders(top=20)
    table_after_first = memory_receipt._WALK_SEEN
    capacity_after_first = table_after_first.capacity
    holders2, partial2 = memory_holders(top=20)
    assert not partial1 and not partial2
    assert memory_receipt._WALK_SEEN is table_after_first
    assert table_after_first.capacity == capacity_after_first
    assert len(table_after_first) == 0  # cleared on release
    size1 = dict(holders1)["Holder.graph"]
    size2 = dict(holders2)["Holder.graph"]
    assert size1 == size2 > 512 * 1024
    del holder
