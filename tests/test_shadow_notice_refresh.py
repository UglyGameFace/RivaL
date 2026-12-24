"""The composite shadow's strike refresh (RivalDiscordClient
._shadow_notice_with_strike).

History: PR #1096 added the refresh because Gamma publishes the
window's price-to-beat after the fire-moment notice is captured.
The 2026-12-24 latency profile measured the refresh's wait as
mostly NOT Gamma's publication: the events endpoint is CDN-cached
(max-age=300), so the old loop's plain 15 s polls kept reading the
copy cached before the strike existed — the strike was already
visible at Gamma's origin (open+21 s / +28.6 s on sampled windows)
while the loop still saw "not yet".

These tests pin the replacement loop: poll the ORIGIN state with
the reader's cache-busting probe (no initial sleep, 5 s cadence),
fetch the notice through the same origin-fresh read once the
strike is visible, keep the 120 s budget and the 40 s expiry
abort, and keep every give-up shape the old loop had.
"""
from __future__ import annotations

import asyncio
import time as time_module
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from parlay_bot.discord_app.bot import RivalDiscordClient

REFRESH = RivalDiscordClient._shadow_notice_with_strike

ISSUED = datetime(2026, 12, 24, 5, 2, 30, tzinfo=UTC)
SLUG = "btc-updown-5m-1798087200"


def _notice(*, strike=None, expires_in=240.0, slug=SLUG):
    return SimpleNamespace(
        slug=slug, price_to_beat=strike,
        expires=datetime.now(UTC) + timedelta(seconds=expires_in),
    )


def _fire():
    return {"slug": SLUG, "asset": "BTC", "horizon": 5,
            "issued_at": ISSUED}


def _client(reader):
    return SimpleNamespace(
        auto_hunt=SimpleNamespace(polymarket=reader))


def _no_sleep(monkeypatch):
    """Replace asyncio.sleep with an instant recorder."""
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return sleeps


def _jumping_clock(monkeypatch, step=30.0):
    """A monotonic clock that leaps `step` seconds per call, so the
    120 s budget is reached in a handful of iterations."""
    state = {"t": 1_000.0}

    def fake_monotonic():
        state["t"] += step
        return state["t"]

    monkeypatch.setattr(time_module, "monotonic", fake_monotonic)
    return state


def test_strike_at_origin_is_used_on_the_first_probe(monkeypatch):
    struck = _notice(strike=47160.16)
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=47160.16),
        market=AsyncMock(return_value=struck),
    )
    sleeps = _no_sleep(monkeypatch)
    result = asyncio.run(REFRESH(_client(reader), _fire(), _notice()))
    assert result is struck
    assert sleeps == []  # no initial sleep, no trailing poll
    reader.published_price_to_beat.assert_awaited_once_with(
        SLUG, cache_bust=True)
    _, kwargs = reader.market.await_args
    assert kwargs["cache_bust"] is True
    assert kwargs["opened"] == ISSUED


def test_unpublished_strike_polls_origin_until_the_budget(monkeypatch):
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=None),
        market=AsyncMock(),
    )
    _no_sleep(monkeypatch)
    _jumping_clock(monkeypatch, step=30.0)
    original = _notice()
    result = asyncio.run(REFRESH(_client(reader), _fire(), original))
    assert result is original
    assert reader.market.await_count == 0  # never fetch blind
    # Probes at ~30/60/90 s of fake elapsed budget, then the 120 s
    # cap stops the loop before a fourth.
    assert reader.published_price_to_beat.await_count == 3


def test_expiring_window_aborts_before_any_probe(monkeypatch):
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=47160.16),
        market=AsyncMock(),
    )
    original = _notice(expires_in=30.0)  # inside the 40 s abort margin
    result = asyncio.run(REFRESH(_client(reader), _fire(), original))
    assert result is original
    assert reader.published_price_to_beat.await_count == 0


def test_wrong_slug_fetch_still_abandons_the_refresh(monkeypatch):
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=47160.16),
        market=AsyncMock(return_value=_notice(
            strike=47160.16, slug="eth-updown-5m-1798087200")),
    )
    original = _notice()
    result = asyncio.run(REFRESH(_client(reader), _fire(), original))
    assert result is original
    assert reader.market.await_count == 1


def test_failed_fetch_after_a_hit_still_abandons_the_refresh(monkeypatch):
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=47160.16),
        market=AsyncMock(return_value=None),
    )
    original = _notice()
    result = asyncio.run(REFRESH(_client(reader), _fire(), original))
    assert result is original
    assert reader.market.await_count == 1


def test_stale_race_fetch_keeps_polling_until_the_notice_carries_it(
        monkeypatch):
    # The origin probe saw the strike, but the first notice fetch was
    # served by a shared in-flight plain read that predates it. The
    # strike provably exists, so the loop polls again instead of
    # abandoning the refresh the way a blind fetch loop concludes
    # "no strike" from a stale copy.
    stale = _notice()
    struck = _notice(strike=47160.16)
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(return_value=47160.16),
        market=AsyncMock(side_effect=[stale, struck]),
    )
    _no_sleep(monkeypatch)
    result = asyncio.run(REFRESH(_client(reader), _fire(), _notice()))
    assert result is struck
    assert reader.market.await_count == 2


def test_probe_failure_is_a_miss_not_an_abort(monkeypatch):
    reader = SimpleNamespace(
        published_price_to_beat=AsyncMock(
            side_effect=[RuntimeError("boom"), 47160.16]),
        market=AsyncMock(return_value=_notice(strike=47160.16)),
    )
    _no_sleep(monkeypatch)
    result = asyncio.run(REFRESH(_client(reader), _fire(), _notice()))
    assert result.price_to_beat == 47160.16
    assert reader.published_price_to_beat.await_count == 2
