"""Slow research and outbox preflight must not turn stale books into alerts.

Since the composed-call wiring (2026-12-24), the polymarket
tier's DMs carry the composed engine's calls, not market notices:
the pipeline-level tests below pin the same isolation properties
(polymarket delivery never waits on the forecast pipelines, a
failed research producer cannot cancel a call DM, a stop or tier
toggle landing mid-poll prevents delivery) against the composed
source. The two direct _send_dm tests still pin the notice
freshness machinery the shared send path carries.
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app import auto_hunt
from parlay_bot.discord_app.polymarket_watch import PolymarketNotice
from parlay_bot.storage.hot import SQLiteHotStore


@pytest.fixture
def delivery(tmp_path):
    hot = SQLiteHotStore(tmp_path / "delivery.sqlite")
    hot.initialize()
    store = auto_hunt.AutoHuntStore(hot)
    store.initialize()
    now = datetime.now(UTC)
    store.subscribe("1001", now=now - timedelta(minutes=5))
    store.set_tier("1001", "polymarket", True)
    notice = PolymarketNotice(
        asset="BTC", horizon=5, issued=now - timedelta(seconds=44),
        expires=now + timedelta(minutes=4), slug="test-latency-window",
        up_ask=.55, down_ask=.47, quote_at=now - timedelta(seconds=5),
        received_at=now,
    )
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=555)))
    user = SimpleNamespace(dm_channel=channel, create_dm=AsyncMock())
    service = auto_hunt.AutoHuntService(
        alerts_enabled=True,  # these tests cover the retired mechanism
        bot=SimpleNamespace(get_user=lambda _: user, fetch_user=AsyncMock()),
        market=object(), quotes=object(), store=store,
    )
    service.polymarket.active = AsyncMock(return_value=[notice])
    yield service, store, channel, notice
    hot.close()


@pytest.fixture
def composed(tmp_path):
    """The delivery fixture plus a composed ledger and the DM gate."""
    hot = SQLiteHotStore(tmp_path / "delivery-composed.sqlite")
    hot.initialize()
    store = auto_hunt.AutoHuntStore(hot)
    store.initialize()
    now = datetime.now(UTC)
    store.subscribe("1001", now=now - timedelta(minutes=5))
    store.set_tier("1001", "polymarket", True)
    with hot.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_poly_composed_decisions (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   slug TEXT, asset TEXT, horizon INTEGER,
                   trigger_direction TEXT, entry_price REAL,
                   probability_up REAL, decided_at TEXT,
                   state_detail TEXT, decision TEXT)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_poly_tournament_slots (
                   scope_key TEXT PRIMARY KEY,
                   holder_engine_id TEXT)""")
        for asset in ("BTC", "ETH", "SOL", "XRP"):
            for horizon in (5, 15, 60):
                conn.execute(
                    "INSERT OR IGNORE INTO "
                    "rival_poly_tournament_slots "
                    "(scope_key, holder_engine_id) VALUES (?, ?)",
                    (f"{asset}:{horizon}",
                     "polymarket-composed-engine-v1"))
    channel = SimpleNamespace(
        send=AsyncMock(return_value=SimpleNamespace(id=555)))
    user = SimpleNamespace(dm_channel=channel, create_dm=AsyncMock())
    service = auto_hunt.AutoHuntService(
        alerts_enabled=True, composed_dm_enabled=True,
        bot=SimpleNamespace(get_user=lambda _: user,
                            fetch_user=AsyncMock()),
        market=object(), quotes=object(), store=store,
    )
    # The dispatch quote recheck reads the live market through
    # the reader; stub it fresh (both sides 0.50) so delivery
    # proceeds on the fixture's own timing.
    service.polymarket.market = AsyncMock(
        return_value=SimpleNamespace(up_ask=0.50, down_ask=0.50))
    yield service, store, channel
    hot.close()


def _insert_call(store, *, decided_ago=20, opened_ago=60):
    now = datetime.now(UTC)
    opened = int(now.timestamp()) - opened_ago
    with store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (slug, asset, horizon, trigger_direction, entry_price,
                probability_up, decided_at, state_detail, decision)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (f"btc-updown-5m-{opened}", "BTC", 5, "UP", 0.55, 0.62,
             (now - timedelta(seconds=decided_ago)).isoformat(),
             "composite_primary:no_oracle_reference:stream_not_ready",
             "agree"))


def _call_candidate(now):
    opened = now - timedelta(minutes=2)
    return auto_hunt.ComposedCallCandidate(
        asset="BTC", horizon=5, venue="polymarket", issued=opened,
        expires=now + timedelta(minutes=3),
        decided_at=now - timedelta(seconds=20), direction="UP",
        entry_price=0.55, probability_up=0.62, free_price=True,
        slug=f"btc-updown-5m-{int(opened.timestamp())}")


@pytest.mark.asyncio
async def test_polymarket_delivers_while_forecast_scan_is_still_waiting(
        composed, monkeypatch):
    service, store, channel = composed
    store.set_tier("1001", "qualified", True)
    started, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow(*a, **kw):
        started.set()
        await release.wait()
        return []

    async def send(**kwargs):
        sent.set()
        return SimpleNamespace(id=555)

    channel.send.side_effect = send
    monkeypatch.setattr(auto_hunt, "qualified_watches", slow)
    monkeypatch.setattr(auto_hunt, "new_forecast_watches", AsyncMock(return_value=[]))
    assert await service.cycle(scope="polymarket") == 0  # prime the poll
    _insert_call(store)
    cycle = asyncio.create_task(service.cycle())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(sent.wait(), timeout=1)
        assert not cycle.done()
    finally:
        release.set()
    assert await cycle == 1
    assert store.delivery_health("1001") == {"sent": 1}


@pytest.mark.asyncio
async def test_next_polymarket_cycle_does_not_wait_for_forecast_cycle(
        composed, monkeypatch):
    service, store, _ = composed
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*a, **kw):
        started.set()
        await release.wait()
        return []

    monkeypatch.setattr(auto_hunt, "new_forecast_watches", slow)
    cycle = asyncio.create_task(service.cycle(scope="forecasts"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert await asyncio.wait_for(
            service.cycle(scope="polymarket"), timeout=1) == 0  # prime
        _insert_call(store)
        assert await asyncio.wait_for(
            service.cycle(scope="polymarket"), timeout=1) == 1
        # Exactly-once: the next polymarket pass sends nothing more,
        # and the notice reader was never a DM source in any pass.
        assert await asyncio.wait_for(
            service.cycle(scope="polymarket"), timeout=1) == 0
        assert not cycle.done()
    finally:
        release.set()
    assert await cycle == 0
    assert store.delivery_health("1001") == {"sent": 1}


@pytest.mark.asyncio
async def test_failed_research_producer_does_not_cancel_call_dm(
        composed, monkeypatch):
    service, store, channel = composed
    monkeypatch.setattr(
        auto_hunt, "new_forecast_watches",
        AsyncMock(side_effect=RuntimeError()))
    assert await service.cycle(scope="polymarket") == 0  # prime the poll
    _insert_call(store)
    assert await service.cycle() == 1
    channel.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_polymarket_metrics_separate_window_age_from_local_delay(delivery, monkeypatch, caplog):
    service, store, _, notice = delivery

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return notice.received_at

    monkeypatch.setattr(auto_hunt, "datetime", Clock)
    assert store.claim("1001", notice, now=notice.received_at)
    with caplog.at_level("INFO"):
        result = await service._send_dm("1001", notice, notice.received_at, tier=None)
    assert result is not None
    assert "window_age_ms=44000" in caplog.text
    assert "observed_to_attempt_ms=0" in caplog.text
    assert "source_quote_age_ms=5000" in caplog.text
    assert "status=sent" in caplog.text
    assert "issue_to_attempt_ms" not in caplog.text


@pytest.mark.asyncio
async def test_quote_expiring_during_pg_checkout_is_never_sent(delivery, monkeypatch):
    service, store, channel, notice = delivery
    clock = [notice.received_at]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(auto_hunt, "datetime", Clock)
    assert store.claim("1001", notice, now=clock[0])
    begin = store.begin_delivery

    def slow_checkout(*a, **kw):
        result = begin(*a, **kw)
        clock[0] += timedelta(seconds=21)  # old 5s source book is now stale
        return result

    monkeypatch.setattr(store, "begin_delivery", slow_checkout)
    result = await service._send_dm("1001", notice, clock[0], tier=None)
    assert result is None
    channel.send.assert_not_awaited()
    store.finish("1001", notice, sent=False)
    assert not store.claim("1001", notice, now=clock[0] + timedelta(seconds=30))


@pytest.mark.asyncio
async def test_stop_during_poll_prevents_call_dm(composed):
    service, store, channel = composed
    started, release = threading.Event(), threading.Event()
    candidate = _call_candidate(datetime.now(UTC))

    def slow_poll(now):
        started.set()
        release.wait(timeout=5)
        return [candidate]

    service._poll_composed_calls = slow_poll
    cycle = asyncio.create_task(service.cycle(scope="polymarket"))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        await service.stop(1001)
    finally:
        release.set()
    assert await cycle == 0
    channel.send.assert_not_awaited()
    assert store.delivery_health("1001") == {}


@pytest.mark.asyncio
async def test_stale_cached_notice_is_rejected_before_claim(delivery):
    service, store, channel, notice = delivery
    stale = replace(notice, quote_at=datetime.now(UTC) - timedelta(seconds=26))
    service.polymarket.active = AsyncMock(return_value=[stale])
    assert await service.cycle(scope="polymarket") == 0
    assert store.delivery_health("1001") == {}
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabling_only_polymarket_during_poll_prevents_call_dm(composed):
    service, store, channel = composed
    started, release = threading.Event(), threading.Event()
    candidate = _call_candidate(datetime.now(UTC))

    def slow_poll(now):
        started.set()
        release.wait(timeout=5)
        return [candidate]

    service._poll_composed_calls = slow_poll
    cycle = asyncio.create_task(service.cycle(scope="polymarket"))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        assert not (await service.toggle_tier(1001, "polymarket"))[0]
    finally:
        release.set()
    assert await cycle == 0
    assert store.enabled("1001")
    channel.send.assert_not_awaited()
