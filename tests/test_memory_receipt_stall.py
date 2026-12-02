"""The receipt loop must never die silently (2026-12-01 stoppage).

The stored memory-receipt stream stopped at 2026-12-01T20:24Z and did
not resume across five process restarts: the receipt worker was not in
the health watchdog's restart list, and its loop waited without a bound
on a sample that never returned, so nothing restarted it, faulted it,
or logged anything. These tests pin the two guards: the watchdog owns
the memory workers like every other worker, and a sample that does not
finish is abandoned loudly for the watchdog to restart.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from parlay_bot.config import Settings
from parlay_bot.discord_app import bot as bot_module
from parlay_bot.discord_app import memory_receipt
from parlay_bot.discord_app.bot import RivalDiscordClient


def _client(tmp_path) -> RivalDiscordClient:
    return RivalDiscordClient(Settings(
        _env_file=None, rival_storage_backend="sqlite",
        rival_db_path=str(tmp_path / "rival.sqlite"), discord_token="x",
        rival_llm_background_opt_in=False,
    ))


async def _stop(task: asyncio.Task) -> None:
    while not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=1)
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_watchdog_restarts_dead_memory_workers(tmp_path):
    """A finished receipt (or container-census) task is faulted and
    restarted by the health watchdog, like every other worker."""
    client = _client(tmp_path)
    loop = asyncio.get_running_loop()
    published: list[dict] = []
    published_event = asyncio.Event()

    def fake_publish(faults, now=None, quote_streams=None):
        published.append(dict(faults))
        loop.call_soon_threadsafe(published_event.set)
        return []

    client.health_monitor.inspect = lambda now, **kwargs: {}  # type: ignore[method-assign]
    client.health_monitor.publish = fake_publish  # type: ignore[method-assign]
    client.autonomous = SimpleNamespace()
    client._boot_at = datetime.now(UTC)  # just booted: no aggregate/diagnostic spawns

    async def already_ready() -> None:
        return None

    client.wait_until_ready = already_ready  # type: ignore[method-assign]
    client.is_closed = lambda: False  # type: ignore[method-assign]

    async def _dead() -> None:
        return None

    dead_receipt = asyncio.ensure_future(_dead())
    dead_census = asyncio.ensure_future(_dead())
    await asyncio.gather(dead_receipt, dead_census)
    client._memory_task = dead_receipt
    client._container_census_task = dead_census

    health = asyncio.create_task(client._health_loop())
    restarted: dict[str, asyncio.Task | None] = {}
    try:
        await asyncio.wait_for(published_event.wait(), timeout=10)
        # Capture the restarted tasks before cleanup cancels them.
        restarted["receipt"] = client._memory_task
        restarted["census"] = client._container_census_task
        restarted["receipt_alive"] = (
            restarted["receipt"] is not None and not restarted["receipt"].done())
        restarted["census_alive"] = (
            restarted["census"] is not None and not restarted["census"].done())
    finally:
        await _stop(health)
        for task in (client._memory_task, client._container_census_task):
            if task is not None and not task.done():
                await _stop(task)
        await client.zip_resolver.aclose()

    faults = published[0]
    assert faults.get("worker:rival-memory-receipt") == (
        "background worker exited unexpectedly")
    assert faults.get("worker:rival-container-census") == (
        "background worker exited unexpectedly")
    # Both workers were restarted: a fresh, still-running task each.
    assert restarted["receipt"] is not dead_receipt
    assert restarted["receipt_alive"]
    assert restarted["census"] is not dead_census
    assert restarted["census_alive"]


@pytest.mark.asyncio
async def test_receipt_loop_abandons_a_sample_that_never_returns(
        tmp_path, monkeypatch, caplog):
    """A sample stuck in its worker thread must not park the loop for
    the life of the process: the loop stops waiting, says so at
    WARNING (the level the problem log stores), and exits so the
    watchdog can restart the worker."""
    client = _client(tmp_path)
    release = threading.Event()
    monkeypatch.setattr(
        bot_module, "MEMORY_RECEIPT_SAMPLE_TIMEOUT_S", 0.2)
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args, **kwargs):
        if delay >= 60:  # the loop's startup/cadence sleeps only
            return
        await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(
        memory_receipt.MemoryReceipt, "sample",
        lambda self: release.wait(timeout=10))
    client.is_closed = lambda: False  # type: ignore[method-assign]

    task = asyncio.create_task(client._memory_receipt_loop())
    try:
        with caplog.at_level(logging.WARNING, logger=bot_module.__name__):
            await asyncio.wait_for(task, timeout=10)
    finally:
        release.set()
        if not task.done():
            await _stop(task)
        await client.zip_resolver.aclose()

    assert task.done() and task.exception() is None
    assert "did not finish within" in caplog.text
    assert "abandoning it for the watchdog" in caplog.text
