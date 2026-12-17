"""The odds-lag learner runs without parallel query plans; nothing else does.

The shared database keeps parallel-query DSM segments in /dev/shm
(dynamic_shared_memory_type=posix), and the learner's batch read kept
exhausting it — the recurring DiskFull (SQLSTATE 53100) saturation
episodes under owner polymarket_lag.learn. The fix is a scope, not a
global setting: checkouts made inside ``no_parallel_queries`` run
``SET LOCAL max_parallel_workers_per_gather = 0``. The learner's
learn/forecast path was the first caller in that scope; the
trigger-measurement, composed, and learner-race sweeps opted in later
after their own DiskFull episode (2026-12-16) — their borrows are
pinned in test_sweeps_no_parallel.py. These tests pin the learner's
half — applied on its borrows, absent on its other paths, and gone
from the pooled connection once the borrow ends.
"""
from __future__ import annotations

import contextvars
import os
from datetime import timedelta

import pytest

from parlay_bot.perpetuals.model_league import settlement_schema
from parlay_bot.perpetuals.polymarket_lag import OddsLagLearner
from parlay_bot.storage.database import PostgresDatabase
from parlay_bot.storage.query_scope import (
    current_parallel_disabled,
    no_parallel_queries,
)
from tests.test_model_league import notice, setup
from tests.test_polymarket_lag import _lagging_market

# --- The scope itself ---------------------------------------------------------

def test_scope_is_off_by_default_and_restores():
    assert current_parallel_disabled() is False
    with no_parallel_queries():
        assert current_parallel_disabled() is True
        with no_parallel_queries():
            assert current_parallel_disabled() is True
        assert current_parallel_disabled() is True
    assert current_parallel_disabled() is False
    # A fresh context never inherits the opt-out.
    assert contextvars.Context().run(current_parallel_disabled) is False


# --- The learner's borrows ----------------------------------------------------

class _RecordingStore:
    """Delegates to a real store, recording the scope flag at each borrow."""

    def __init__(self, inner):
        self.inner = inner
        self.seen: list[bool] = []

    def connect(self):
        self.seen.append(current_parallel_disabled())
        return self.inner.connect()


def test_learner_learn_and_forecast_borrows_are_scoped(learning_store):
    contest = setup(learning_store)
    last = _lagging_market(learning_store, contest, 60)
    store = _RecordingStore(learning_store)
    learner = OddsLagLearner(store)

    assert learner.learn(now=last.expires + timedelta(hours=1), force=True) == 60
    assert store.seen and all(store.seen), store.seen

    store.seen.clear()
    nxt = notice(start=last.expires, horizon=60)
    result = learner.forecast(nxt, settlement_schema(nxt), formula=.8,
                              pressure=None, now=nxt.quote_at)
    assert result is not None
    assert store.seen and all(store.seen), store.seen

    # The scope ended with the calls: nothing leaks into the caller's
    # context, and the learner's own status read — a different path from
    # the measured fault — stays outside it.
    assert current_parallel_disabled() is False
    store.seen.clear()
    learner.status()
    assert store.seen == [False]


# --- PostgreSQL end-to-end (CI service only) ----------------------------------

def _pg() -> PostgresDatabase:
    dsn = os.getenv("RIVAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("No PostgreSQL CI service")
    return PostgresDatabase(dsn, max_size=1)


def _show_gather(db: PostgresDatabase) -> str:
    with db.connect() as conn:
        row = conn.execute("SHOW max_parallel_workers_per_gather").fetchone()
    return str(row["max_parallel_workers_per_gather"])


def test_postgres_gather_disabled_only_inside_scope_and_resets():
    db = _pg()
    try:
        default = _show_gather(db)
        assert default != "0"  # the server default allows Gather nodes

        def scoped():
            with no_parallel_queries():
                return _show_gather(db)

        assert contextvars.Context().run(scoped) == "0"
        # Same pooled connection (max_size=1): SET LOCAL died with the
        # scoped borrow's transaction, so the next borrower is untouched.
        assert _show_gather(db) == default
    finally:
        db.close()
