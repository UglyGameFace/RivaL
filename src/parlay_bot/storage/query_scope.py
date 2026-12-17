"""Per-task PostgreSQL statement limits for Discord interaction work.

A Discord tap waits on its queries; a background worker may legitimately
run long ones (archiving, history recovery). The limit therefore follows
the asyncio task that serves an interaction, and every ``asyncio.to_thread``
call it makes, through a context variable. Every background worker is
created through ``run_background`` (see ``RivalBot._spawn_worker``), which
sets the 60 s bound for the whole task: a statement parked on a lock aborts
with QueryCanceled and returns its pooled connection instead of holding
one of the pool's slots indefinitely — including in loops that abandon the
*wait* on a shielded thread but not the thread itself. Tighter scopes
still override per block: interactions get 8 s, the Performance page 28 s,
and the watchdog health check sets a 12 s bound for its own block via
``statement_timeout`` (never the whole loop: the one-time acceptance join
spawned beside it needs ~20 s, which fits inside the 60 s task default).
"""
from __future__ import annotations

import contextvars
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

# 8 s: below the 10 s dashboard render wait and the 9 s forecast render
# wait, so a parked render query aborts before the render gives up instead
# of holding a pooled connection for up to 5 s after it (the RIVAL-N
# shape). It is the largest value that still does that: the 12 s GuidedHome
# redraw and the 10 s signal wait are total budgets for sequences of
# individually capped reads (largest single-statement budgets on the
# interaction path are the 8 s tracking starts; the Performance page's
# improvement check runs under its own PERFORMANCE_STATEMENT_TIMEOUT_MS
# scope), and the 11 s CDNA lookup is HTTP, not a statement — so no
# interaction-path query that could still serve its caller is killed by it.
INTERACTIVE_STATEMENT_TIMEOUT_MS = 8_000

# 28 s: the Performance page waits up to 30 s per reader (patient render,
# PERFORMANCE_READ_SECONDS in discord_app.home). The 14-day improvement
# check takes 3-7 s and ran past the 8 s interactive cap on a cold cache
# right after a restart (RIVAL-18). 28 s lets it finish while still
# aborting before the page abandons the read, so a parked statement never
# holds a pooled connection after its caller has given up.
PERFORMANCE_STATEMENT_TIMEOUT_MS = 28_000

# 12 s: under every 15 s wait on the watchdog health-check path (inspect,
# settlement repair, publish), so a parked statement aborts before the wait
# abandons it — the abandoned thread no longer holds a pooled connection
# indefinitely. Long enough for a warm health check (point reads plus
# 10-minute-cached aggregates); the one-time post-restart acceptance join
# (~20 s) is deliberately outside this scope.
WATCHDOG_STATEMENT_TIMEOUT_MS = 12_000

# 60 s: an order of magnitude above the longest legitimate single statement
# on the 5-minute perp cycle path, 5x below the 300 s cycle budget. A
# statement parked on a Postgres lock aborts with QueryCanceled instead of
# parking the cycle; the stage logs it and the iteration still heartbeats.
BACKGROUND_STATEMENT_TIMEOUT_MS = 60_000

_statement_timeout_ms: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "rival_statement_timeout_ms", default=None,
)

# Parallel-query opt-out, for the measured cases where a parallel plan
# is itself the fault. The shared database runs with
# dynamic_shared_memory_type=posix, so every parallel worker's dynamic
# shared-memory segment lives in /dev/shm on the database host. First
# measured exhaustor: the Polymarket odds-lag learner's batch read — the
# DiskFull (SQLSTATE 53100) saturation episodes recorded against owner
# polymarket_lag.learn (diagnosis 2026-12-05; ~40 episodes Dec 9-11).
# Second: the trigger-measurement and composed sweeps, phase-aligned on
# the same 120 s cadence, whose parallel anti-joins exhausted it again
# on 2026-12-16 (25 sweep failures in one hour; the learner-race sweep
# in the same minute failed as collateral). A checkout made while this
# scope is active runs ``SET LOCAL max_parallel_workers_per_gather = 0``
# (see PostgresDatabase.connect), so the borrower's transaction can plan
# no Gather node and allocates no DSM segment. SET LOCAL dies with the
# transaction at checkin, exactly like the statement timeout, so the
# setting can never leak to the pool's next borrower. Only the measured
# paths opt in; every other path keeps the planner's default
# parallelism.
_parallel_disabled: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rival_parallel_disabled", default=False,
)


def current_parallel_disabled() -> bool:
    """True while the calling context has opted out of parallel queries."""
    return _parallel_disabled.get()


@contextmanager
def no_parallel_queries() -> Iterator[None]:
    """Forbid parallel query plans for the enclosed block's checkouts.

    Scoped to one block, like ``statement_timeout``: it follows the
    calling thread (and ``asyncio.to_thread`` calls it makes) for the
    block only, then restores the previous value. Used by the odds-lag
    learner's learn/forecast path (see polymarket_lag) and by the
    trigger-measurement, composed, and learner-race sweeps (see
    polymarket_trigger_measurement).
    """
    token = _parallel_disabled.set(True)
    try:
        yield
    finally:
        _parallel_disabled.reset(token)


def mark_interactive(timeout_ms: int = INTERACTIVE_STATEMENT_TIMEOUT_MS) -> None:
    """Limit queries for the rest of the current task (and threads it starts)."""
    if not 100 <= timeout_ms <= 600_000:
        raise ValueError("statement timeout must be 100 ms to 10 minutes")
    _statement_timeout_ms.set(timeout_ms)


def mark_background(timeout_ms: int = BACKGROUND_STATEMENT_TIMEOUT_MS) -> None:
    """Limit queries for the rest of the current background task (and threads it starts).

    Same mechanism as ``mark_interactive`` with a longer bound: the 5-minute
    perp cycle calls this once, and every ``to_thread`` in that task then
    issues ``SET LOCAL statement_timeout`` per checkout.
    """
    if not 100 <= timeout_ms <= 600_000:
        raise ValueError("statement timeout must be 100 ms to 10 minutes")
    _statement_timeout_ms.set(timeout_ms)


def current_statement_timeout_ms() -> int | None:
    return _statement_timeout_ms.get()


_T = TypeVar("_T")


async def run_background(coro: Coroutine[Any, Any, _T]) -> _T:
    """Run one background worker under the default 60 s statement bound.

    Worker tasks are created already running, so the bound cannot be set
    from outside the task; wrapping the worker's coroutine sets it as the
    first step inside the task's own context, where it then follows every
    ``asyncio.to_thread`` the worker makes and every task it spawns.
    60 s is headroom, not a guillotine: the slowest legitimate single
    statement observed in the incident ledger is ~24 s (most are ≤ ~12 s),
    and per-batch writers (history recovery, archiving, records backup)
    issue many short statements rather than one long one.
    """
    mark_background()
    return await coro


@contextmanager
def statement_timeout(timeout_ms: int) -> Iterator[None]:
    """Bound statements for the enclosed block, then restore the previous bound.

    ``mark_*`` set the bound for the rest of the task; this scopes it to one
    block instead, so a short bound for the watchdog health check cannot leak
    into the one-time acceptance join spawned beside it (which needs ~20 s).
    The bound follows into ``asyncio.to_thread`` calls made inside the block
    and into tasks spawned inside it, but not into tasks spawned after it.
    """
    if not 100 <= timeout_ms <= 600_000:
        raise ValueError("statement timeout must be 100 ms to 10 minutes")
    token = _statement_timeout_ms.set(timeout_ms)
    try:
        yield
    finally:
        _statement_timeout_ms.reset(token)
