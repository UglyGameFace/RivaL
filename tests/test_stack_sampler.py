"""Stack sampler: aggregation correctness, bounds, and the off default.

The sampler exists to attribute event-loop CPU at function level. Its
aggregate must (a) credit the functions actually on the loop stack,
(b) stay inside its declared output bounds, (c) stop at max_samples,
and (d) never run unless the env gate is on.
"""
from __future__ import annotations

import asyncio
import sys
import threading
from datetime import UTC, datetime

from parlay_bot.discord_app import stack_sampler
from parlay_bot.discord_app.stack_sampler import StackSampler


def _sampler(max_samples: int = 10) -> StackSampler:
    return StackSampler(max_samples=max_samples, interval_seconds=10,
                        started_at=datetime.now(UTC))


def _level_two(sampler: StackSampler, ident: int) -> None:
    frames = sys._current_frames()
    sampler.observe_frames(frames, {ident: "MainThread"}, ident, own_ident=-1)


def _level_one(sampler: StackSampler, ident: int) -> None:
    _level_two(sampler, ident)


def test_presence_and_leaf_credit_the_loop_stack():
    sampler = _sampler()
    ident = threading.get_ident()
    _level_one(sampler, ident)
    snap = sampler.snapshot(ended_at=datetime.now(UTC))
    assert snap["samples"] == 1
    presence = {row["key"]: row for row in snap["loop_function_presence"]}
    assert any(key.endswith(":_level_one") for key in presence)
    assert any(key.endswith(":_level_two") for key in presence)
    assert all(row["pct"] == 100.0 for row in presence.values())
    leaf = snap["loop_leaf"]
    assert len(leaf) == 1
    assert leaf[0]["key"].endswith("_level_two")
    assert leaf[0]["pct"] == 100.0


def test_samples_stop_at_max():
    sampler = _sampler(max_samples=2)
    ident = threading.get_ident()
    for _ in range(5):
        _level_one(sampler, ident)
    assert sampler.samples == 2
    assert sampler.done()
    snap = sampler.snapshot(ended_at=datetime.now(UTC))
    assert snap["status"] == "complete"
    presence = {row["key"]: row for row in snap["loop_function_presence"]}
    assert all(row["samples"] == 2 for row in presence.values())


def test_snapshot_output_is_bounded():
    sampler = _sampler()
    for index in range(stack_sampler.TOP_FUNCTIONS + 25):
        sampler._loop_presence.update([f"mod{i}:fn{i}" for i in range(index)])
    snap = sampler.snapshot(ended_at=datetime.now(UTC))
    assert len(snap["loop_function_presence"]) == stack_sampler.TOP_FUNCTIONS
    counts = [row["samples"] for row in snap["loop_function_presence"]]
    assert counts == sorted(counts, reverse=True)


async def test_task_stacks_are_counted_by_coroutine():
    sampler = _sampler()
    gate = asyncio.Event()

    async def _waiter():
        await gate.wait()

    task = asyncio.create_task(_waiter())
    await asyncio.sleep(0)
    try:
        sampler.observe_tasks(asyncio.all_tasks())
    finally:
        gate.set()
        await task
    snap = sampler.snapshot(ended_at=datetime.now(UTC))
    coros = {row["key"]: row for row in snap["task_coro"]}
    assert any(key.endswith("_waiter") for key in coros)
    assert snap["task_observations"] == 1
    assert snap["tasks_seen_max"] >= 1
    # The sampler's own machinery must never attribute itself.
    assert not any(key.endswith(("_stack_sampler_loop", "run_stack_sampler"))
                   for key in coros)


async def test_runner_records_once_and_stops(monkeypatch):
    recorded = []
    from parlay_bot.storage import diagnostics

    monkeypatch.setattr(
        diagnostics, "record_component",
        lambda store, component, payload, *, now: recorded.append(
            (component, payload)))
    payload = await stack_sampler.run_stack_sampler(
        object(), interval_seconds=0.05, max_samples=3,
        is_closed=lambda: False)
    assert payload["samples"] == 3
    assert payload["status"] == "complete"
    assert len(recorded) == 1
    component, recorded_payload = recorded[0]
    assert component == stack_sampler.COMPONENT
    assert recorded_payload is payload


def test_sampler_settings_default_off(monkeypatch):
    for name in ("RIVAL_STACK_SAMPLER_ENABLED",
                 "RIVAL_STACK_SAMPLER_INTERVAL_SECONDS",
                 "RIVAL_STACK_SAMPLER_MAX_SAMPLES"):
        monkeypatch.delenv(name, raising=False)
    from parlay_bot.config import Settings

    settings = Settings()
    assert settings.rival_stack_sampler_enabled is False
    assert settings.rival_stack_sampler_interval_seconds == 10
    assert settings.rival_stack_sampler_max_samples == 60
