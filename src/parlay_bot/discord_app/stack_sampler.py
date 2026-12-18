"""Env-gated, bounded stack sampler for event-loop CPU attribution.

The loop thread burns ~73% of one core, but microbenchmarks of the parse
paths price only ~10 of those points; the rest cannot be ranked without
stack samples, and the production container has no profiler (installing
one was ruled out). This sampler is the built-in substitute: while
``RIVAL_STACK_SAMPLER_ENABLED`` is on, a capture thread snapshots every
thread's stack on a fixed interval and the sampler task aggregates the
asyncio task stacks beside it. After a bounded number of samples it
records ONE aggregate payload under the ``stack_sampler`` component of
``rival_runtime_diagnostics`` and stops for the life of the process.

Off by default: with the flag unset the bot never spawns the worker, so
the steady-state overhead is exactly zero. When on, the cost is one
frame walk per interval plus one task-stack walk per interval. Records
contain file/line/function names only -- no locals, arguments or values.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import traceback
from collections import Counter
from datetime import UTC, datetime

COMPONENT = "stack_sampler"
SAMPLER_VERSION = 1
_OWN_FILE = os.path.abspath(__file__)
TOP_FUNCTIONS = 40
TOP_LEAVES = 25
TOP_TASKS = 25
TOP_TASK_LEAVES = 20
TOP_THREAD_LEAVES = 15
# Leaves that mean "waiting", copied in spirit from loop_watch: a thread
# parked in one of these is not consuming CPU worth attributing.
_IDLE_LEAVES = frozenset({
    "wait", "_wait_for_tstate_lock", "get", "select", "poll", "_worker",
    "sleep", "accept", "recv_into", "read",
})


def _short_path(filename: str) -> str:
    for marker in ("parlay_bot/", "site-packages/", "lib/python3"):
        if marker in filename:
            return filename.rsplit(marker, 1)[-1]
    return filename.rsplit("/", 1)[-1]


def _func_key(filename: str, name: str) -> str:
    return f"{_short_path(filename)}:{name}"


def _leaf_key(filename: str, lineno: int, name: str) -> str:
    return f"{_short_path(filename)}:{lineno} {name}"


class StackSampler:
    """Thread-safe aggregation of periodic stack captures.

    Presence counts are per-sample unique: a function on the loop stack
    in 90% of samples was executing (inclusively) for ~90% of the loop's
    time, which is the ranking the CPU question needs. Leaf counts say
    where the loop was actually interrupted most often.
    """

    def __init__(self, *, max_samples: int, interval_seconds: float,
                 started_at: datetime) -> None:
        self.max_samples = max_samples
        self.interval_seconds = interval_seconds
        self.started_at = started_at
        self.samples = 0
        self.task_observations = 0
        self.tasks_seen_max = 0
        self._lock = threading.Lock()
        self._loop_presence: Counter = Counter()
        self._loop_leaf: Counter = Counter()
        self._task_coro: Counter = Counter()
        self._task_leaf: Counter = Counter()
        self._thread_leaf: Counter = Counter()

    def observe_frames(self, frames, thread_names: dict, main_ident: int,
                       own_ident: int) -> None:
        """Fold one all-thread capture into the aggregate."""
        with self._lock:
            if self.samples >= self.max_samples:
                return
            self.samples += 1
            for ident, frame in frames.items():
                if ident == own_ident or frame is None:
                    continue
                stack = traceback.extract_stack(frame)
                if not stack:
                    continue
                # The innermost frame that is not the sampler itself:
                # a capture can coincide with sampler code on the
                # captured thread (and always does in synchronous tests).
                leaf = next(
                    (f for f in reversed(stack)
                     if os.path.abspath(f.filename) != _OWN_FILE), stack[-1])
                if ident == main_ident:
                    presence = {
                        _func_key(f.filename, f.name) for f in stack
                        if os.path.abspath(f.filename) != _OWN_FILE
                    }
                    self._loop_presence.update(presence)
                    if os.path.abspath(leaf.filename) != _OWN_FILE:
                        self._loop_leaf.update(
                            [_leaf_key(leaf.filename, leaf.lineno, leaf.name)])
                elif leaf.name not in _IDLE_LEAVES:
                    name = thread_names.get(ident, str(ident))
                    self._thread_leaf.update(
                        [f"{name}|{_leaf_key(leaf.filename, leaf.lineno, leaf.name)}"])

    def observe_tasks(self, tasks) -> None:
        """Fold the asyncio task stacks (gathered on the loop) in."""
        with self._lock:
            self.task_observations += 1
            self.tasks_seen_max = max(self.tasks_seen_max, len(tasks))
            for task in tasks:
                coro = task.get_coro()
                qualname = getattr(coro, "__qualname__", None) or repr(coro)
                if qualname.rsplit(".", 1)[-1] in (
                        "_stack_sampler_loop", "run_stack_sampler"):
                    continue
                self._task_coro.update([qualname])
                stack = task.get_stack()
                if stack:
                    leaf = stack[-1]
                    self._task_leaf.update(
                        [_func_key(leaf.f_code.co_filename, leaf.f_code.co_name)])

    def done(self) -> bool:
        with self._lock:
            return self.samples >= self.max_samples

    def snapshot(self, *, ended_at: datetime) -> dict:
        with self._lock:
            frame_samples = max(self.samples, 1)
            task_samples = max(self.task_observations, 1)

            def ranked(counter: Counter, limit: int, denominator: int) -> list[dict]:
                return [
                    {"key": key, "samples": count,
                     "pct": round(100.0 * count / denominator, 1)}
                    for key, count in counter.most_common(limit)
                ]

            return {
                "version": SAMPLER_VERSION,
                "status": "complete" if self.samples >= self.max_samples else "partial",
                "samples": self.samples,
                "max_samples": self.max_samples,
                "interval_seconds": self.interval_seconds,
                "window_started_at": self.started_at.isoformat(),
                "window_ended_at": ended_at.isoformat(),
                "task_observations": self.task_observations,
                "tasks_seen_max": self.tasks_seen_max,
                "loop_function_presence": ranked(
                    self._loop_presence, TOP_FUNCTIONS, frame_samples),
                "loop_leaf": ranked(self._loop_leaf, TOP_LEAVES, frame_samples),
                "task_coro": ranked(self._task_coro, TOP_TASKS, task_samples),
                "task_leaf": ranked(self._task_leaf, TOP_TASK_LEAVES, task_samples),
                "other_thread_leaf": ranked(
                    self._thread_leaf, TOP_THREAD_LEAVES, frame_samples),
            }


def _capture_loop(sampler: StackSampler, stop: threading.Event, *,
                  main_ident: int) -> None:
    own_ident = threading.get_ident()
    while not stop.is_set():
        frames = sys._current_frames()
        names = {t.ident: t.name for t in threading.enumerate()}
        sampler.observe_frames(frames, names, main_ident, own_ident)
        if sampler.done():
            return
        stop.wait(sampler.interval_seconds)


async def run_stack_sampler(store, *, interval_seconds: float,
                            max_samples: int, is_closed) -> dict:
    """Sample for one bounded window, record the aggregate, return it.

    Runs the frame captures on a daemon thread (a capture taken from the
    loop itself would always find the sampler on the loop's stack), and
    folds task stacks from the loop on the same cadence. Stops at
    ``max_samples`` captures or when the bot closes, whichever first.
    """
    from parlay_bot.storage.diagnostics import record_component

    sampler = StackSampler(max_samples=max_samples,
                           interval_seconds=interval_seconds,
                           started_at=datetime.now(UTC))
    stop = threading.Event()
    capture = threading.Thread(
        target=_capture_loop,
        args=(sampler, stop),
        kwargs={"main_ident": threading.main_thread().ident},
        daemon=True, name="rival-stack-sampler-capture")
    capture.start()
    try:
        while not is_closed() and not sampler.done():
            sampler.observe_tasks(asyncio.all_tasks())
            waited = 0.0
            while (waited < interval_seconds and not is_closed()
                    and not sampler.done()):
                await asyncio.sleep(0.5)
                waited += 0.5
    finally:
        stop.set()
        capture.join(timeout=2.0)
    payload = sampler.snapshot(ended_at=datetime.now(UTC))
    await asyncio.to_thread(
        record_component, store, COMPONENT, payload, now=datetime.now(UTC))
    return payload
