"""The trigger scope loop's window-notice lookup.

Regression for the 2026-12-02T18:20Z stall: the lookup used to run
the reader's full 12-market bulk scan (``active()``) under a 16 s
aggregate cap, once per scope loop per window; when every scan hit
the cap, every scope skipped every window for ~19 hours while the
same reader answered single lookups in ~0.1 s. The lookup now asks
for the one market the scope needs, through the same reader call
``active()`` fans out to, with the same identity validation.
"""
import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app.bot import RivalDiscordClient

WINDOW_START = 1_796_300_400  # aligned 5m boundary


def _notice(**overrides):
    fields = {
        "asset": "BTC",
        "horizon": 5,
        "issued": datetime.fromtimestamp(WINDOW_START, UTC),
        "condition_id": "0x" + "ab" * 32,
        "up_token_id": "1" * 40,
        "down_token_id": "2" * 40,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _client(reader):
    return SimpleNamespace(
        auto_hunt=SimpleNamespace(polymarket=reader))


async def _run(reader, clock):
    bot_module_time = time.time
    ticks = iter(clock)
    original_time = bot_module_time
    time.time = lambda: next(ticks, clock[-1])
    original_sleep = asyncio.sleep
    asyncio.sleep = AsyncMock()
    try:
        return await RivalDiscordClient._trigger_window_notice(
            _client(reader), WINDOW_START, "BTC", 5)
    finally:
        time.time = original_time
        asyncio.sleep = original_sleep


@pytest.mark.asyncio
async def test_notice_asks_for_the_single_market_by_open():
    reader = SimpleNamespace(market=AsyncMock(return_value=_notice()))
    result = await _run(reader, [WINDOW_START])
    assert result is not None
    assert result.condition_id == "0x" + "ab" * 32
    reader.market.assert_awaited_once_with(
        "BTC", 5, opened=datetime.fromtimestamp(WINDOW_START, UTC))


@pytest.mark.asyncio
async def test_notice_rejects_mismatched_identity():
    wrong_window = _notice(
        issued=datetime.fromtimestamp(WINDOW_START + 300, UTC))
    reader = SimpleNamespace(market=AsyncMock(return_value=wrong_window))
    result = await _run(reader, [WINDOW_START, WINDOW_START + 121])
    assert result is None


@pytest.mark.asyncio
async def test_notice_rejects_degenerate_tokens():
    degenerate = _notice(down_token_id="1" * 40)
    reader = SimpleNamespace(market=AsyncMock(return_value=degenerate))
    result = await _run(reader, [WINDOW_START, WINDOW_START + 121])
    assert result is None


@pytest.mark.asyncio
async def test_notice_survives_reader_timeout_and_returns_none():
    reader = SimpleNamespace(
        market=AsyncMock(side_effect=TimeoutError("slow")))
    result = await _run(reader, [WINDOW_START, WINDOW_START + 121])
    assert result is None
