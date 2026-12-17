"""The trigger-measurement, composed, and learner-race sweeps run
without parallel query plans.

The shared database keeps parallel-query DSM segments in /dev/shm
(dynamic_shared_memory_type=posix). On 2026-12-16 the two 120 s sweeps'
parallel anti-joins — phase-aligned, sharing the pool with ingest-time
measurement reads — exhausted that space: 25 trigger-sweep failures in
one hour plus a learner-race failure as collateral, all DiskFull
(SQLSTATE 53100). Measured live: 5 of 8 concurrent parallel sweep
queries failed; 16 of 16 with parallelism disabled passed. The fix is
the same scope the odds-lag learner already uses (PR #994): checkouts
made inside ``no_parallel_queries`` run
``SET LOCAL max_parallel_workers_per_gather = 0``. These tests pin
that every borrow each sweep entry point makes happens inside the
scope, and that the scope never leaks into the caller's context.
"""
from __future__ import annotations

from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_learner_race import (
    LearnerRaceRecorder,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore
from parlay_bot.storage.query_scope import current_parallel_disabled


def _wired_store(tmp_path):
    """A store with every sibling schema the sweeps read already up,
    so an empty sweep exercises its real queries, not missing tables."""
    store = SQLiteHotStore(tmp_path / "sweeps.sqlite")
    PolymarketTriggerChallenger(store).initialize()
    TriggerLearnerMeasurement(store).initialize()
    PolymarketFullContextChallenger(store).initialize()
    PolymarketComposedEngine(store).initialize()
    LearnerRaceRecorder(store).initialize()
    return store


class _RecordingStore:
    """Delegates to a real store, recording the scope flag at each borrow."""

    def __init__(self, inner):
        self.inner = inner
        self.seen: list[bool] = []

    def connect(self):
        self.seen.append(current_parallel_disabled())
        return self.inner.connect()

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _assert_all_borrows_scoped(store: _RecordingStore) -> None:
    assert store.seen and all(store.seen), store.seen
    # The scope ended with the call: nothing leaks to the caller.
    assert current_parallel_disabled() is False


def test_trigger_measurement_sweep_borrows_are_scoped(tmp_path):
    store = _RecordingStore(_wired_store(tmp_path))
    measurement = TriggerLearnerMeasurement(store)

    assert measurement.record_missing_reads() == {
        "recorded": 0, "by_state": {}, "errors": 0, "duplicates": 0}
    _assert_all_borrows_scoped(store)


def test_composed_sweep_borrows_are_scoped(tmp_path):
    store = _RecordingStore(_wired_store(tmp_path))
    engine = PolymarketComposedEngine(store)

    counts = engine.compose_pending()
    assert counts["composed"] == 0
    _assert_all_borrows_scoped(store)


def test_learner_race_sweep_borrows_are_scoped(tmp_path):
    store = _RecordingStore(_wired_store(tmp_path))
    race = LearnerRaceRecorder(store)

    # No live weights in an empty store: the sweep freezes nothing and
    # pairs nothing, but every borrow it makes on the way there — the
    # freeze check included — is inside the scope.
    result = race.race_pending()
    assert result["recorded"] == 0
    _assert_all_borrows_scoped(store)
