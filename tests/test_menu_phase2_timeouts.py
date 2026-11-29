"""Phase 2 / B5: interaction timeout trio + selection-preserving
recovery.

- The owner gate's cold application_info() lookup is capped at 2.5s so
  it fits Discord's 3-second acknowledgement window (the cache is
  warmed at startup; a cold lookup means that attempt failed).
- The Practice page's summary read is capped like its neighbours; a
  slow store renders a retry note instead of hanging the screen.
- Parlay callbacks defer before re-rendering, and the selection scan
  is cached instead of re-filtering every row on every access.
- GuidedHome.on_error keeps the user's page, back stack and choices
  instead of resetting to a fresh home menu.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from parlay_bot.discord_app import manual_parlay as mp
from parlay_bot.discord_app.owner_gate import OwnerGate
from tests.test_guided_home import _client, _home
from tests.test_manual_parlay_interactions import picker


@pytest.mark.asyncio
async def test_owner_lookup_fits_the_ack_window(monkeypatch):
    seen = {}
    real_wait_for = asyncio.wait_for

    async def spy(coro, timeout=None):
        seen["timeout"] = timeout
        return await real_wait_for(coro, timeout=timeout)

    info = SimpleNamespace(owner=SimpleNamespace(id=42), team=None)
    client = SimpleNamespace(
        application_info=AsyncMock(return_value=info))
    gate = OwnerGate(client, "")
    monkeypatch.setattr(asyncio, "wait_for", spy)
    assert await gate.owner_ids() == frozenset({42})
    assert seen["timeout"] == 2.5


@pytest.mark.asyncio
async def test_slow_practice_summary_renders_a_retry_note(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        def slow_summary(_user_id):
            time.sleep(3)
            raise AssertionError("must be cut off by the cap")

        home.paper = SimpleNamespace(summary=slow_summary)
        home.page = "practice"
        started = time.monotonic()
        embed = await home.render()
        elapsed = time.monotonic() - started
        assert elapsed < 2.5
        assert "taking too long to load" in (embed.description or "")
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_error_recovery_keeps_page_stack_and_choices(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.page = "help"
        home.back_stack = ["home"]
        home.coin = "ETH"
        sent = {}

        async def capture(**kwargs):
            sent.update(kwargs)

        interaction = SimpleNamespace(
            response=SimpleNamespace(
                is_done=lambda: False, send_message=capture),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await home.on_error(interaction, RuntimeError("boom"), MagicMock())
        fresh = sent["view"]
        assert fresh.page == "help"          # not reset to "home"
        assert fresh.back_stack == ["home"]  # stack preserved
        assert fresh.coin == "ETH"           # selections preserved
        assert "kept below" in fresh.note
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


def test_parlay_selection_scan_is_cached_within_a_bucket():
    view = picker()
    first = view.visible
    assert len(first) == 3
    with patch.object(mp, "quote_is_fresh",
                      side_effect=AssertionError("rescan")):
        # Same filters, same 30s bucket: served from the cache.
        assert view.visible == first
        assert view.render() is not None
