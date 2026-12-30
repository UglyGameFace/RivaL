"""Automatic live Polymarket DM keeps one private message current."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from parlay_bot.discord_app.polymarket_live_board import (
    LivePolymarketBoardService,
    LivePolymarketBoardStore,
    LivePolymarketTracker,
    live_polymarket_embed,
)
from parlay_bot.discord_app.polymarket_watch import (
    PolymarketListedWindow,
    PolymarketNotice,
    PolymarketWindowBoard,
)
from parlay_bot.discord_app.targeting import TargetSnapshot
from parlay_bot.storage.hot import SQLiteHotStore


@pytest.mark.asyncio
async def test_slow_market_cannot_hold_other_boards_or_stop(tmp_path, monkeypatch):
    hot, store, service, _channel, user, edited = _setup(tmp_path)
    slow_started, release, fast_edited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
    store.save(LivePolymarketTracker("987654321", "ETH", 5, "556", "902", "old"))

    async def observe(asset, horizon):
        if asset == "BTC":
            slow_started.set()
            await release.wait()
        return discord.Embed(title=asset), "new"

    async def edit(**kw):
        if kw["embed"].title == "ETH":
            fast_edited.set()

    edited.side_effect = edit
    monkeypatch.setattr(service, "_observation", observe)
    cycle = asyncio.create_task(service.cycle())
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=1)
        await asyncio.wait_for(fast_edited.wait(), timeout=1)
        # Stop does not wait for another market's slow read, and that read
        # cannot restore the card after it completes.
        assert await asyncio.wait_for(service.stop(user.id), timeout=1)
    finally:
        release.set()
    try:
        assert await cycle == 1
        assert all(call.kwargs["embed"].title != "BTC" for call in edited.await_args_list)
        assert store.get(str(user.id)) is None
        assert store.get("987654321").fingerprint == "new"
    finally:
        hot.close()


def _setup(tmp_path):
    hot = SQLiteHotStore(tmp_path / "live_board.sqlite")
    hot.initialize()
    store = LivePolymarketBoardStore(hot)
    store.initialize()
    edited = AsyncMock()
    partial = SimpleNamespace(edit=edited)
    channel = SimpleNamespace(
        id=555,
        send=AsyncMock(return_value=SimpleNamespace(id=901)),
        get_partial_message=lambda _id: partial,
    )
    bot = SimpleNamespace(
        get_partial_messageable=lambda _id: channel,
    )
    user = SimpleNamespace(
        id=123456789, dm_channel=channel, create_dm=AsyncMock(),
    )
    service = LivePolymarketBoardService(
        bot=bot, store=store,
        reader=SimpleNamespace(), market=None,
    )
    return hot, store, service, channel, user, edited


@pytest.mark.asyncio
async def test_auto_tracking_persists_sends_a_fresh_card_and_stops(tmp_path, monkeypatch):
    hot, store, service, channel, user, edited = _setup(tmp_path)
    one = discord.Embed(title="Current 5m")
    two = discord.Embed(title="Next 5m")
    monkeypatch.setattr(
        service, "_observation", AsyncMock(return_value=(one, "fingerprint-1")),
    )
    try:
        ok, message = await service.start(user, asset="BTC", horizon=5)
        assert ok and "Auto-tracking BTC" in message
        channel.send.assert_awaited_once()
        assert channel.send.await_args.kwargs["view"] is service.dm_view
        assert service.dm_view.timeout is None
        assert {button.custom_id for button in service.dm_view.children} == {
            "rival:poly:dm:refresh", "rival:poly:dm:stop", "rival:poly:dm:pings",
            "rival:poly:dm:record", "rival:poly:dm:market",
        }
        tracker = store.get(str(user.id))
        assert tracker is not None
        assert tracker.message_id == "901"
        assert tracker.fingerprint == "fingerprint-1"
        assert await service.cycle() == 0
        assert edited.await_count == 0

        # Another tap sends a fresh card at the bottom of the DMs (the old
        # one is retired), so pressing Track always visibly does something.
        channel.send.return_value = SimpleNamespace(id=902)
        ok, message = await service.start(user, asset="XRP", horizon=15)
        assert ok and "XRP 15m" in message
        assert channel.send.await_count == 2
        assert store.get(str(user.id)).message_id == "902"
        assert "moved to a newer message" in edited.await_args.kwargs["embed"].description
        assert edited.await_args.kwargs["view"] is None
        edited.reset_mock()
        assert store.get(str(user.id)).asset == "XRP"

        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(two, "fingerprint-2")),
        )
        # Recreated service recovers the same durable message ID.
        restarted = LivePolymarketBoardService(
            bot=service.bot, store=LivePolymarketBoardStore(hot),
            reader=SimpleNamespace(), market=None,
        )
        monkeypatch.setattr(
            restarted, "_observation", service._observation,
        )
        assert await restarted.cycle() == 1
        edited.assert_awaited_once()
        assert edited.await_args.kwargs["embed"].title == "Next 5m"
        assert store.get(str(user.id)).fingerprint == "fingerprint-2"
        assert await restarted.cycle() == 0
        assert edited.await_count == 1

        assert await restarted.stop(user.id) is True
        assert store.get(str(user.id)) is None
        assert await restarted.cycle() == 0
        assert channel.send.await_count == 2  # stop/cycles send nothing new
        assert not await restarted.stop(user.id)
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_deleted_panel_is_recreated_and_keeps_tracking(
    tmp_path, monkeypatch,
):
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        ok, _message = await service.start(user, asset="XRP", horizon=60)
        assert not ok and store.active() == []
        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(discord.Embed(title="Current"), "a")),
        )
        ok, _ = await service.start(user, asset="BTC", horizon=5)
        assert ok
        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(discord.Embed(title="Next"), "b")),
        )

        class MissingMessage:
            async def edit(self, **_kw):
                raise discord.NotFound(
                    SimpleNamespace(status=404, reason="Not Found"),
                    {"code": 10008, "message": "Unknown Message"},
                )

        channel.get_partial_message = lambda _id: MissingMessage()
        channel.send.return_value = SimpleNamespace(id=902)
        assert await service.cycle() == 1
        assert store.get(str(user.id)).message_id == "902"
        assert store.get(str(user.id)).fingerprint == "b"
        assert channel.send.await_count == 2
        assert channel.send.await_args.kwargs["view"] is service.dm_view
        assert await service.cycle() == 0
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_unknown_dm_destination_does_not_disable_tracking(tmp_path, monkeypatch):
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(discord.Embed(title="Current"), "a")),
        )
        ok, _ = await service.start(user, asset="BTC", horizon=5)
        assert ok
        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(discord.Embed(title="Next"), "b")),
        )

        class MissingChannel:
            async def edit(self, **_kw):
                raise discord.NotFound(
                    SimpleNamespace(status=404, reason="Not Found"),
                    {"code": 10003, "message": "Unknown Channel"},
                )

        channel.get_partial_message = lambda _id: MissingChannel()
        assert await service.cycle() == 0
        assert store.get(str(user.id)).message_id == "901"
        channel.send.assert_awaited_once()  # never publish into unknown destination
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_dm_panel_actions_authorized_to_current_card(tmp_path, monkeypatch):
    hot, store, service, _channel, user, edited = _setup(tmp_path)
    try:
        monkeypatch.setattr(
            service, "_observation",
            AsyncMock(return_value=(discord.Embed(title="Current"), "a")),
        )
        ok, _ = await service.start(user, asset="BTC", horizon=5)
        assert ok
        response = SimpleNamespace(defer=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(
            user=user, message=SimpleNamespace(id=901), channel_id=555,
            response=response, followup=followup,
        )
        await service.handle_dm_action(interaction, "refresh")
        response.defer.assert_awaited_once()
        followup.send.assert_awaited_once()
        assert "refreshed" in followup.send.await_args.args[0]
        assert edited.await_args.kwargs["view"] is service.dm_view

        # Old panels and another channel cannot stop an active tracker.
        assert not await service.stop(user.id, expected_message_id="902",
                                      expected_channel_id="555")
        assert not await service.stop(user.id, expected_message_id="901",
                                      expected_channel_id="666")
        assert store.get(str(user.id)) is not None

        interaction.message.id = 902
        await service.handle_dm_action(interaction, "stop")
        assert "older panel" in followup.send.await_args.args[0]
        assert store.get(str(user.id)) is not None
        interaction.message.id = 901
        await service.handle_dm_action(interaction, "stop")
        assert store.get(str(user.id)) is None
        assert edited.await_args.kwargs["view"] is None
    finally:
        hot.close()



def test_live_market_and_model_predictions_are_clearly_separate():
    now = datetime(2026, 10, 30, 19, 15, tzinfo=UTC)
    current = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-1793406900",
        opens=now, closes=now + timedelta(minutes=5),
        accepting_orders=True, price_to_beat=None,
    )
    next_window = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-1793407200",
        opens=now + timedelta(minutes=5),
        closes=now + timedelta(minutes=10),
        accepting_orders=False, price_to_beat=None,
    )
    book = PolymarketNotice(
        asset="BTC", horizon=5, issued=now,
        expires=current.closes, slug=current.slug,
        up_ask=0.61, down_ask=0.45, quote_at=now,
    )
    board = PolymarketWindowBoard(
        checked_at=now, current=current,
        next_window=next_window, current_quote=book,
    )
    model = TargetSnapshot(
        asset="BTC", horizon_minutes=5, direction="UP",
        detail="Research only", venue="hyperliquid",
        probability=0.59, price=78000.0, issued_at=now,
        ends_at=current.closes, status="ok",
    )
    embed = live_polymarket_embed(board, model, asset="BTC", horizon=5)
    assert "No call yet" in embed.title
    assert "No call for this contract yet" in embed.description
    full = str(embed.to_dict())
    assert "UP $0.61" in full and "DOWN $0.45" in full
    assert "hyperliquid" not in full and "59.0%" not in full
    assert next_window.slug in full
    assert "⏭️ Next contract" in full
    assert "NEXT NOT ISSUED" in full
    assert "published price to beat" in full
    assert "current call is never reused" in full
    assert "first call is locked" in embed.footer.text


def test_15m_model_leans_up_for_a_different_five_minute_candle_only():
    now = datetime(2026, 10, 30, 19, 15, tzinfo=UTC)
    current = PolymarketListedWindow(
        asset="BTC", horizon=15, slug="btc-updown-15m-1",
        opens=now, closes=now + timedelta(minutes=15),
        accepting_orders=True, price_to_beat=75000.0,
    )
    board = PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None,
        current_quote=PolymarketNotice(
            asset="BTC", horizon=15, issued=now,
            expires=current.closes, slug=current.slug,
            up_ask=0.82, down_ask=0.19, quote_at=now,
        ),
    )
    model = TargetSnapshot(
        asset="BTC", horizon_minutes=15, direction="UP",
        detail="not calibrated", venue="hyperliquid",
        probability=0.95, price=75000.0, issued_at=now,
        ends_at=current.closes, status="ok",
    )
    embed = live_polymarket_embed(board, model, asset="BTC", horizon=15)
    assert "No call yet" in embed.title
    full = str(embed.to_dict())
    assert "No call for this contract yet" in full
    assert "hyperliquid" not in full and "95.0%" not in full


def test_stale_or_unavailable_model_never_becomes_directional_call():
    now = datetime(2026, 10, 30, 19, 15, tzinfo=UTC)
    current = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-1",
        opens=now, closes=now + timedelta(minutes=5),
        accepting_orders=True, price_to_beat=None,
    )
    board = PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None,
        current_quote=None,
    )
    for snapshot in (
        None,
        TargetSnapshot(
            asset="BTC", horizon_minutes=5, direction="DOWN",
            detail="expired candle", venue="okx",
            probability=0.99, price=75000.0,
            issued_at=now - timedelta(minutes=5),
            ends_at=now - timedelta(seconds=1), status="ok",
        ),
    ):
        embed = live_polymarket_embed(board, snapshot, asset="BTC", horizon=5)
        assert "No call for this contract yet" in embed.description
        assert "No call yet" in embed.title
        assert "99.0%" not in str(embed.to_dict())


def test_live_polymarket_hourly_settlement_source_follows_quote_not_timeframe():
    now = datetime(2026, 10, 30, 12, 10, tzinfo=UTC)
    start = now.replace(minute=0)
    market = PolymarketListedWindow(
        asset="BTC", horizon=60, slug="btc-up-or-down-test",
        opens=start, closes=start+timedelta(hours=1),
        accepting_orders=True, price_to_beat=72000.,
    )
    def picture(source):
        notice = PolymarketNotice(
            asset="BTC", horizon=60, issued=start, expires=market.closes,
            slug=market.slug, up_ask=.55, down_ask=.48,
            quote_at=now, resolution_source=source,
        )
        board = PolymarketWindowBoard(
            checked_at=now, current=market, next_window=None,
            current_quote=notice,
        )
        result = live_polymarket_embed(board, None, asset="BTC", horizon=60)
        return next(f.value for f in result.fields if f.name == "🎯 This contract")

    assert "Chainlink" in picture(
        "https://data.chain.link/streams/btc-usd-twap-60s-streams"
    )
    assert "Binance" not in picture(
        "https://data.chain.link/streams/btc-usd-twap-60s-streams"
    )
    assert "Binance" in picture("https://www.binance.com/en/trade/BTC_USDT")
    assert "not verified" in picture(None)


@pytest.mark.asyncio
async def test_market_picker_and_live_board_stay_math_only(tmp_path):
    hot, _store, service, _channel, _user, _edited = _setup(tmp_path)
    now = datetime.now(UTC)
    start = datetime.fromtimestamp(int(now.timestamp()) // 300 * 300, UTC)
    current = PolymarketListedWindow(
        asset="BTC", horizon=5, slug=f"btc-updown-5m-{int(start.timestamp())}",
        opens=start, closes=now+timedelta(minutes=4),
        accepting_orders=True, price_to_beat=65000.,
    )
    notice = PolymarketNotice(
        asset="BTC", horizon=5, slug=current.slug, issued=start,
        expires=current.closes, up_ask=.6, down_ask=.4, quote_at=now,
        condition_id="0x"+"1"*64,
        up_token_id="1"*60, down_token_id="2"*60,
        resolution_source="https://data.chain.link",
    )
    board = PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None,
        current_quote=notice,
    )
    calls = Mock(return_value=None)
    research = SimpleNamespace(
        ai=SimpleNamespace(available=True),
        observe=calls, peek=lambda slug: None,
        status=lambda slug: "No call requested.",
        refresh_note=lambda slug: None,
        wait=AsyncMock(),
    )
    service.reader = SimpleNamespace(window_board=AsyncMock(return_value=board))
    service.research = research
    try:
        await service._observation("BTC", 5)
        calls.assert_called_once_with(notice)
        # Further auto board/price refreshes remain math-only, and the
        # board no longer exposes any contract-AI request path.
        await service._observation("BTC", 5)
        assert calls.call_args.kwargs == {}
        assert not hasattr(service, "request_contract_ai")
    finally:
        await service.aclose()
        hot.close()


@pytest.mark.asyncio
async def test_live_boards_bound_quote_reads_but_do_not_hold_dm_edits(tmp_path, monkeypatch):
    """A full 12-contract tracker fanout does not hammer Gamma/CLOB."""
    from parlay_bot.discord_app.polymarket_watch import ASSETS, HORIZONS

    hot, store, service, _channel, _user, edited = _setup(tmp_path)
    ongoing = 0
    maximum = 0
    started = asyncio.Event()
    release = asyncio.Event()
    observed = []

    for n, (asset, horizon) in enumerate(
        (pair for asset in ASSETS for pair in ((asset, h) for h in HORIZONS)),
        start=1001,
    ):
        store.save(LivePolymarketTracker(
            str(n), asset, horizon, "555", str(n+5000), "old",
        ))

    async def quote_observation(asset, horizon):
        nonlocal ongoing, maximum
        ongoing += 1
        maximum = max(maximum, ongoing)
        if ongoing == 4:
            started.set()
        try:
            await release.wait()
            observed.append((asset, horizon))
            return discord.Embed(title=f"{asset}/{horizon}"), "new"
        finally:
            ongoing -= 1

    monkeypatch.setattr(service, "_observation", quote_observation)
    cycle = asyncio.create_task(service.cycle())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert ongoing == 4
        assert maximum == 4
    finally:
        release.set()
    try:
        assert await asyncio.wait_for(cycle, timeout=3) == 12
        assert maximum == 4
        assert len(observed) == len(ASSETS) * len(HORIZONS)
        assert edited.await_count == 12
        assert all(tracker.fingerprint == "new" for tracker in store.active())
    finally:
        hot.close()


def _frozen_call(current, *, direction="DOWN", issued=None, p=0.417):
    from parlay_bot.perpetuals.polymarket_research import ContractCall
    return ContractCall(
        slug=current.slug, asset=current.asset, horizon=current.horizon,
        issued_at=issued or current.opens, expires=current.closes,
        direction=direction, model="book", thesis="frozen", risk="research",
        evidence_sha256="e" * 64, kind="model", probability_up=p,
    )


def _open_board(now, *, quote=True):
    current = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-77",
        opens=now - timedelta(seconds=5), closes=now + timedelta(seconds=295),
        accepting_orders=True, price_to_beat=None,
    )
    book = PolymarketNotice(
        asset="BTC", horizon=5, issued=current.opens, expires=current.closes,
        slug=current.slug, up_ask=0.46, down_ask=0.55, quote_at=now,
    ) if quote else None
    return current, PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None, current_quote=book,
        quote_unavailable_reason=None if quote else "no_liquidity",
    )


@pytest.mark.asyncio
async def test_card_never_headlines_the_research_forecast(tmp_path):
    """Owner correction 2026-12-05: the panel's call is the Desk's
    Live 2 call. A stored research forecast — even with the quote
    dropped out (the 2026-11-06 shape) — never headlines the card."""
    hot, _store, service, *_ = _setup(tmp_path)
    try:
        current, board = _open_board(datetime.now(UTC), quote=False)
        call = _frozen_call(current)
        service.reader = SimpleNamespace(window_board=AsyncMock(return_value=board))
        service.research = SimpleNamespace(
            peek=Mock(return_value=call), observe=Mock(),
            refresh_note=Mock(return_value=None), status=Mock(return_value=""),
        )
        embed, _ = await service._observation("BTC", 5)
        assert "No call yet" in embed.title
        call_field = next(f for f in embed.fields if "RivaL's call" in f.name)
        assert "Test call" not in call_field.value
        assert "Frozen research forecast" not in call_field.value
        assert "can fire from 40s in" in call_field.value
        # Product pass PR-3: the call field sits above the "Is any model
        # proven here?" league explainer — answer first.
        names = [f.name for f in embed.fields]
        call_at = next(i for i, n in enumerate(names) if "RivaL's call" in n)
        league_at = next(
            i for i, n in enumerate(names) if "Is any model proven here?" in n)
        assert call_at < league_at
        service.research.observe.assert_not_called()
        assert "No verified sell-side liquidity" in next(
            f.value for f in embed.fields if "Share prices now" in f.name)
    finally:
        hot.close()


def _desk_call(current, *, direction="Down", entry=0.76, elapsed=58,
               received=None, replay=False, call_id=None):
    from parlay_bot.discord_app.polymarket_live_board import DeskCall
    return DeskCall(
        call_id=call_id or f"btc-5m-live2-{int(current.opens.timestamp())}-down",
        lane="btc-5m-live2", label="Desk Live 2 · 5-minute banded trigger",
        asset=current.asset, horizon=current.horizon, direction=direction,
        entry_price=entry,
        window_start=int(current.opens.timestamp()),
        window_end=int(current.closes.timestamp()),
        elapsed_s=elapsed,
        received_at=received if received is not None else datetime.now(UTC),
        replay=replay,
    )


def test_ping_text_is_one_short_line():
    from zoneinfo import ZoneInfo

    from parlay_bot.discord_app.polymarket_live_board import DeskCall, desk_ping_text
    close_et = datetime(2026, 12, 5, 12, 55, tzinfo=ZoneInfo("America/New_York"))
    call = DeskCall(
        call_id="xrp-5m-live2-1-down", lane="xrp-5m-live2",
        label="Desk Live 2 · 5-minute banded trigger", asset="XRP",
        horizon=5, direction="Down", entry_price=0.76,
        window_start=int(close_et.timestamp()) - 300,
        window_end=int(close_et.timestamp()), elapsed_s=57,
    )
    text = desk_ping_text(call)
    assert text == "XRP 5m — DOWN @ $0.76 · closes 12:55 PM"
    assert "\n" not in text


@pytest.mark.asyncio
async def test_one_ping_per_contract_only_for_fresh_desk_calls(tmp_path, monkeypatch):
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
        now = datetime.now(UTC)
        current, board = _open_board(now)
        call = _desk_call(current)

        async def observe(asset, horizon):
            service._live_cache[(asset, horizon)] = (datetime.now(UTC), board, None)
            service._desk_cache[(asset, horizon)] = current_call
            return discord.Embed(title="card"), "fp"

        monkeypatch.setattr(service, "_observation", observe)
        current_call = call
        await service.cycle()
        await service.cycle()
        pings = [c for c in channel.send.await_args_list if "content" in c.kwargs]
        assert len(pings) == 1  # a second cycle never re-pings the same contract
        from parlay_bot.discord_app.polymarket_live_board import desk_ping_text
        assert pings[0].kwargs["content"] == desk_ping_text(call)

        # A stale relay landing (e.g. after a restart) and a replay
        # never ping.
        from dataclasses import replace
        for current_call in (
            replace(call, call_id="stale", received_at=now - timedelta(seconds=90)),
            replace(call, call_id="replay", replay=True),
        ):
            service._pinged.clear()
            await service.cycle()
        assert len([c for c in channel.send.await_args_list if "content" in c.kwargs]) == 1

        # The final minute never pings.
        late = PolymarketListedWindow(
            asset="BTC", horizon=5, slug="btc-updown-5m-78",
            opens=now - timedelta(seconds=250), closes=now + timedelta(seconds=50),
            accepting_orders=True, price_to_beat=None,
        )
        board = PolymarketWindowBoard(checked_at=now, current=late, next_window=None,
                                      current_quote=None)
        current_call = _desk_call(late)
        service._pinged.clear()
        await service.cycle()
        assert len([c for c in channel.send.await_args_list if "content" in c.kwargs]) == 1
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_dm_card_switches_market_in_place_and_toggles_pings(tmp_path, monkeypatch):
    hot, store, service, channel, user, edited = _setup(tmp_path)
    try:
        seen = []

        async def observe(asset, horizon):
            seen.append((asset, horizon))
            return discord.Embed(title=f"{asset} {horizon}"), f"{asset}{horizon}"

        monkeypatch.setattr(service, "_observation", observe)
        assert (await service.start(user, asset="BTC", horizon=5))[0]
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(
            user=user, message=SimpleNamespace(id=901), channel_id=555,
            response=SimpleNamespace(defer=AsyncMock()), followup=followup,
        )
        await service.handle_dm_action(interaction, "market:ETH:15")
        assert "now tracks ETH 15m" in followup.send.await_args.args[0]
        tracker = store.get(str(user.id))
        assert (tracker.asset, tracker.horizon, tracker.message_id) == ("ETH", 15, "901")
        assert edited.await_args.kwargs["embed"].title == "ETH 15"
        assert channel.send.await_count == 1  # same card, no new message

        assert store.pings_on(str(user.id))
        await service.handle_dm_action(interaction, "pings")
        assert "Pings OFF" in followup.send.await_args.args[0]
        assert not store.pings_on(str(user.id))
        await service.handle_dm_action(interaction, "pings")
        assert "Pings ON" in followup.send.await_args.args[0]

        # An old card cannot retarget or toggle the active tracker.
        interaction.message.id = 777
        await service.handle_dm_action(interaction, "market:SOL:60")
        assert "older or inactive panel" in followup.send.await_args.args[0]
        assert store.get(str(user.id)).asset == "ETH"
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_dm_tap_latency_is_logged_and_an_expired_tap_is_recorded(tmp_path, caplog):
    import logging

    hot, _store, service, *_ = _setup(tmp_path)

    class Expired(discord.HTTPException):
        def __init__(self):
            pass

    try:
        late = SimpleNamespace(
            user=SimpleNamespace(id=1), message=SimpleNamespace(id=1), channel_id=1,
            created_at=datetime.now(UTC) - timedelta(seconds=4),
            response=SimpleNamespace(defer=AsyncMock(side_effect=Expired())),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with caplog.at_level(logging.INFO, logger="parlay_bot.discord_app.polymarket_live_board"):
            await service.handle_dm_action(late, "refresh")
        late.followup.send.assert_not_awaited()
        warning = next(r for r in caplog.records if "not acknowledged" in r.getMessage())
        assert warning.levelno == logging.WARNING and "receipt_ms=4" in warning.getMessage()
    finally:
        hot.close()


def test_price_check_line():
    from parlay_bot.discord_app.polymarket_live_board import value_line
    from parlay_bot.perpetuals.polymarket_research import ContractCall

    def call(direction, p):
        return ContractCall(slug="s", asset="BTC", horizon=5, issued_at=datetime.now(UTC),
                            expires=datetime.now(UTC) + timedelta(minutes=5), direction=direction,
                            model="m", thesis="t", risk="r", evidence_sha256="e",
                            kind="model", probability_up=p)
    expensive = value_line(call("UP", 0.559), SimpleNamespace(up_ask=0.66, down_ask=0.35, up_cost=.6757, down_cost=.3659))
    assert "costs 68¢" in expensive and "skip at this price" in expensive
    cheap = value_line(call("DOWN", 0.436), SimpleNamespace(up_ask=0.52, down_ask=0.49, up_cost=.5375, down_cost=.5075))
    assert "DOWN 56%" in cheap and "cheaper than the model's own chance" in cheap
    assert value_line(call("WAIT", 0.5), SimpleNamespace(up_ask=0.5, down_ask=0.5)) == ""


def test_price_check_never_invents_missing_costs():
    from parlay_bot.discord_app.polymarket_live_board import value_line
    from parlay_bot.perpetuals.polymarket_research import ContractCall

    call = ContractCall(slug="s", asset="BTC", horizon=5, issued_at=datetime.now(UTC),
                        expires=datetime.now(UTC)+timedelta(minutes=5), direction="UP", model="m",
                        thesis="t", risk="r", evidence_sha256="e", probability_up=.8)
    assert "unavailable" in value_line(call, SimpleNamespace(up_ask=.5, down_ask=.5))


@pytest.mark.asyncio
async def test_qualified_formula_can_serve_from_its_exact_frozen_round(tmp_path):
    from parlay_bot.perpetuals.model_league import FORMULA, Contest, settlement_schema
    from tests.test_model_league import SHA, notice

    hot, _store, service, _channel, _user, _ = _setup(tmp_path)
    try:
        now = datetime.now(UTC)
        quote = notice(start=now-timedelta(minutes=1), horizon=5)
        contest = Contest(hot)
        contest.initialize()
        assert contest.capture(quote, {FORMULA:(.9,SHA)}, now=now)
        current = PolymarketListedWindow('BTC',5,quote.slug,quote.issued,quote.expires,True,None)
        board = PolymarketWindowBoard(now,current,None,quote)
        service.research = SimpleNamespace(learner=SimpleNamespace(store=hot,summary=lambda **_: {}))
        service._league = (now, {'markets': {('BTC',5): {'scopes': {
            settlement_schema(quote): {'champion':FORMULA,'models':[]}}}}})
        call = await service._qualified_call(board, None, 'BTC', 5)
        assert call.model == FORMULA and call.direction == 'UP'
        assert call.probability_up == .9 and call.condition_id == quote.condition_id
        # The contest snapshot is a cache/research surface only: the
        # panel's headline call and its pings come from the Desk
        # relay store, never from this call.
        card = live_polymarket_embed(board, call, asset='BTC', horizon=5)
        assert 'No call yet' in card.title
        call_field = next(f for f in card.fields if "RivaL's call" in f.name)
        assert 'Test call' not in call_field.value
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_unqualified_checkpoint_forecast_never_reaches_the_panel(tmp_path):
    from parlay_bot.perpetuals.model_league import BOOK, FORMULA, Contest, settlement_schema
    from tests.test_model_league import SHA, notice

    hot, _store, service, channel, _user, _ = _setup(tmp_path)
    try:
        now = datetime.now(UTC)
        quote = notice(start=now-timedelta(minutes=1), horizon=5)
        contest = Contest(hot)
        assert contest.capture(quote, {FORMULA: (.52,SHA), BOOK: (.1,SHA)}, now=now)
        current = PolymarketListedWindow('BTC',5,quote.slug,quote.issued,quote.expires,True,None)
        board = PolymarketWindowBoard(now,current,None,quote)
        service.research = SimpleNamespace(learner=SimpleNamespace(store=hot))
        service._league = (now, {'markets': {('BTC',5): {'scopes': {
            settlement_schema(quote): {'champion':None,'models':[]}}}}})
        call = await service._qualified_call(board, None, 'BTC', 5)
        assert call.model == FORMULA and call.direction == 'UP'  # forecast, despite no priced edge
        assert call.qualified_at_issue is False
        # The forecast still exists for the research/cache surfaces,
        # but the live panel never shows it as the call (owner
        # correction 2026-12-05: only the Desk's Live 2 call does).
        card = live_polymarket_embed(board,call,asset='BTC',horizon=5)
        assert 'No call yet' in card.title
        full = str(card.to_dict())
        assert '52.0% UP' not in full
        call_field = next(f for f in card.fields if "RivaL's call" in f.name)
        assert 'Test call' not in call_field.value
        assert 'Frozen research forecast' not in call_field.value
        # A different model qualifying cannot flip this contract's forecast.
        service._league[1]['markets']['BTC',5]['scopes'][settlement_schema(quote)]['champion'] = BOOK
        again = await service._qualified_call(board,call,'BTC',5)
        assert again.direction == 'UP' and again.model == FORMULA
        service._league[1]['markets']['BTC',5]['scopes'][settlement_schema(quote)]['champion'] = FORMULA
        promoted = await service._qualified_call(board,again,'BTC',5)
        assert promoted.direction == 'UP' and promoted.qualified_at_issue is False
        card = live_polymarket_embed(board,promoted,asset='BTC',horizon=5,
                                     league={'champion':FORMULA,'models':[]})
        assert 'No call yet' in card.title
        call_field = next(f for f in card.fields if "RivaL's call" in f.name)
        assert 'Test call' not in call_field.value
        assert not channel.send.await_args_list
    finally:
        hot.close()


def test_panel_headlines_the_desk_live2_call():
    now = datetime.now(UTC)
    current, board = _open_board(now)
    desk = _desk_call(current)
    research = _frozen_call(current)  # the old headline: must not appear
    embed = live_polymarket_embed(board, research, asset="BTC", horizon=5,
                                  desk_call=desk)
    assert embed.title.endswith("Call DOWN @ $0.76")
    field = next(f for f in embed.fields if "RivaL's call" in f.name)
    assert "Desk Live 2 · 5-minute banded trigger" in field.name
    assert "**DOWN @ $0.76**" in field.value
    assert "fired 58s in" in field.value
    full = str(embed.to_dict())
    assert "Frozen research forecast" not in full
    assert "test model, not proven" not in full


def test_panel_no_fire_lines_name_the_earliest_fire_point():
    now = datetime.now(UTC)
    _current, board = _open_board(now)
    embed = live_polymarket_embed(board, None, asset="BTC", horizon=5)
    field = next(f for f in embed.fields if "RivaL's call" in f.name)
    assert "No call yet" in embed.title
    assert "can fire from 40s in" in field.value
    # A closed window with no fire says so plainly.
    past = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-1",
        opens=now - timedelta(minutes=10), closes=now - timedelta(minutes=5),
        accepting_orders=False, price_to_beat=None,
    )
    closed = PolymarketWindowBoard(
        checked_at=now, current=past, next_window=None, current_quote=None)
    embed = live_polymarket_embed(closed, None, asset="BTC", horizon=5)
    field = next(f for f in embed.fields if "RivaL's call" in f.name)
    assert field.value == "No call this contract — no qualifying move."


@pytest.mark.asyncio
async def test_observation_renders_the_relayed_live2_call(tmp_path):
    """End to end inside the service: a signed Desk call lands in the
    relay store and the very next observation headlines it."""
    from parlay_bot.perpetuals.desk_feed import apply_signed_desk_records
    from parlay_bot.perpetuals.polymarket_trigger_ingest import signed_line

    hot, _store, service, *_ = _setup(tmp_path)
    try:
        now = datetime.now(UTC)
        start = datetime.fromtimestamp(int(now.timestamp()) // 300 * 300, UTC)
        current = PolymarketListedWindow(
            asset="BTC", horizon=5,
            slug=f"btc-updown-5m-{int(start.timestamp())}",
            opens=start, closes=start + timedelta(minutes=5),
            accepting_orders=True, price_to_beat=None,
        )
        board = PolymarketWindowBoard(
            checked_at=now, current=current, next_window=None,
            current_quote=PolymarketNotice(
                asset="BTC", horizon=5, issued=start, expires=current.closes,
                slug=current.slug, up_ask=0.25, down_ask=0.76, quote_at=now,
            ),
        )
        service.reader = SimpleNamespace(window_board=AsyncMock(return_value=board))
        service.research = None
        ws = int(start.timestamp())
        payload = {
            "kind": "desk_call",
            "call_id": f"btc-5m-live2-{ws}-down",
            "lane": "btc-5m-live2", "asset": "BTC",
            "window_start": ws, "window_end": ws + 300,
            "direction": "Down", "entry_price": 0.76, "mid_price": 0.755,
            "fired_at": "2026-12-05T00:55:57-05:00",
            "trigger": {"elapsed_at_trigger_s": 58,
                        "displacement_pct": 0.1366, "feed": "ws"},
            "replay": False,
        }
        key = "panel-test-" + "key"
        result = apply_signed_desk_records(
            [signed_line(key, payload)], service.desk_relay, secret=key)
        assert [r["status"] for r in result] == ["inserted"]
        embed, _ = await service._observation("BTC", 5)
        assert "Call DOWN @ $0.76" in embed.title
        field = next(f for f in embed.fields if "RivaL's call" in f.name)
        assert "fired 58s in" in field.value
        assert service._desk_cache[("BTC", 5)] is not None
        assert service._desk_cache[("BTC", 5)].entry_price == 0.76
    finally:
        hot.close()


def test_contract_call_card_has_a_fixed_field_skeleton():
    # Menu untangle Phase 3: the card's fields exist in one fixed
    # order whether or not the data behind them has arrived — a
    # missing fact renders as a not-yet line, never a vanished field.
    empty = live_polymarket_embed(None, None, asset="BTC", horizon=5)
    assert [f.name for f in empty.fields] == [
        "💰 Share prices now", "🎯 This contract", "🧠 RivaL's call",
        "⚠️ Limits", "🏆 Is any model proven here?",
        "📐 Price-formula check (locked)", "⏭️ Next contract",
    ]
    values = {f.name: f.value for f in empty.fields}
    assert "not loaded yet" in values["🎯 This contract"]
    assert "No call yet" in values["🧠 RivaL's call"]
    assert "never trades" in values["⚠️ Limits"]
    assert "No locked price-formula reading" in values["📐 Price-formula check (locked)"]
    assert values["⏭️ Next contract"] == "Next contract not loaded yet."


# -- Decision-time ping loop + render freshness (2026-12-24) ------------
# Owner: the ping must go out "as soon as RivaL can determine" the
# call, not when the render cycle next notices it; and the card must
# never render a quote that went stale while the card was built.


def _scope_call(now, *, decided_ago_s):
    from dataclasses import replace

    from parlay_bot.discord_app.polymarket_watch import market_slug
    start_ts = int(now.timestamp()) // 300 * 300
    opens = datetime.fromtimestamp(start_ts, UTC)
    current = PolymarketListedWindow(
        asset="BTC", horizon=5, slug=market_slug("BTC", 5, opens),
        opens=opens, closes=opens + timedelta(seconds=300),
        accepting_orders=True, price_to_beat=None)
    return replace(_desk_call(current),
                   decided_at=now - timedelta(seconds=decided_ago_s))


@pytest.mark.asyncio
async def test_ping_scope_fires_once_for_a_fresh_decision(tmp_path):
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        service.callmaker = True
        service.composed_engine = object()
        store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
        tracker = store.get(str(user.id))
        # Fixed clock, mid-window: _ping_scope refuses inside
        # a window's final minute by design, and _ping reads
        # the REAL clock for the same rule — so a wall-clock
        # `now` (or even a now pinned relative to it) made
        # this test fail whenever the suite reached it late in
        # a window: the long-standing flake documented on PR
        # #1120. A fixed future window satisfies both clocks
        # at any execution phase.
        now = datetime(2030, 1, 1, 0, 2, 0, tzinfo=UTC)
        call = _scope_call(now, decided_ago_s=10)
        service._desk_call = AsyncMock(return_value=call)
        service._desk_state_cache[("BTC", 5)] = ("kept state", None)

        await service._ping_scope("BTC", 5, [tracker], now)
        pings = [c for c in channel.send.await_args_list if "content" in c.kwargs]
        assert len(pings) == 1
        # The loop's poll never clobbers the render cycle's state line.
        assert service._desk_state_cache[("BTC", 5)] == ("kept state", None)

        await service._ping_scope("BTC", 5, [tracker], now)
        pings = [c for c in channel.send.await_args_list if "content" in c.kwargs]
        assert len(pings) == 1  # the same decision never pings twice
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_ping_scope_never_replays_a_preexisting_decision(tmp_path):
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        service.callmaker = True
        service.composed_engine = object()
        store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
        tracker = store.get(str(user.id))
        now = datetime.now(UTC)
        # A decision that landed ten minutes ago (e.g. before a bot
        # restart) is accounted for silently, on first sight and after.
        service._desk_call = AsyncMock(
            return_value=_scope_call(now, decided_ago_s=600))
        await service._ping_scope("BTC", 5, [tracker], now)
        await service._ping_scope("BTC", 5, [tracker], now)
        pings = [c for c in channel.send.await_args_list if "content" in c.kwargs]
        assert pings == []
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_ping_scope_decision_fresh_beats_the_minute_rule(tmp_path):
    """A decision 90 s old is beyond the render cycle's 60 s ping
    rule, but the decision-time loop still pings it on first sight:
    it is fresh news to the loop's watermark, not a stale replay."""
    hot, store, service, channel, user, _edited = _setup(tmp_path)
    try:
        service.callmaker = True
        service.composed_engine = object()
        store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
        tracker = store.get(str(user.id))
        # Same fixed clock as the fresh-decision test above:
        # _ping reads the real clock for its final-minute
        # rule, so any wall-clock-derived `now` flakes this
        # test late in a window.
        now = datetime(2030, 1, 1, 0, 2, 0, tzinfo=UTC)
        call = _scope_call(now, decided_ago_s=90)
        service._desk_call = AsyncMock(return_value=call)

        # Control: the render-cycle path refuses it (stamp > 60 s old).
        start_ts = int(now.timestamp()) // 300 * 300
        opens = datetime.fromtimestamp(start_ts, UTC)
        from parlay_bot.discord_app.polymarket_watch import market_slug
        board = PolymarketWindowBoard(
            checked_at=now,
            current=PolymarketListedWindow(
                asset="BTC", horizon=5, slug=market_slug("BTC", 5, opens),
                opens=opens, closes=opens + timedelta(seconds=300),
                accepting_orders=True, price_to_beat=None),
            next_window=None, current_quote=None)
        assert await service._ping(tracker, board, call) is False
        assert channel.send.await_args_list == []

        await service._ping_scope("BTC", 5, [tracker], now)
        pings = [c for c in channel.send.await_args_list if "content" in c.kwargs]
        assert len(pings) == 1
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_ping_scope_skips_the_final_minute(tmp_path):
    hot, store, service, _channel, user, _edited = _setup(tmp_path)
    try:
        service.callmaker = True
        service.composed_engine = object()
        store.save(LivePolymarketTracker(str(user.id), "BTC", 5, "555", "901", "old"))
        tracker = store.get(str(user.id))
        now = datetime.now(UTC)
        call = _scope_call(now, decided_ago_s=10)
        service._desk_call = AsyncMock(return_value=call)
        service._ping = AsyncMock(return_value=True)
        late = datetime.fromtimestamp(call.window_end - 40, UTC)
        await service._ping_scope("BTC", 5, [tracker], late)
        service._ping.assert_not_awaited()
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_observation_reloads_a_quote_that_went_stale_rendering(tmp_path):
    """The desk/research reads can take seconds; a quote that was
    fresh at load can be old at render (the owner's 27 s-old prices).
    The observation reloads the board once and renders the fresh
    quote for the same contract."""
    hot, _store, service, *_ = _setup(tmp_path)
    try:
        now = datetime.now(UTC)
        _current, stale_board = _open_board(now - timedelta(seconds=30))
        _current, fresh_board = _open_board(now)
        assert stale_board.current.slug == fresh_board.current.slug
        from dataclasses import replace as _replace
        stale_board = _replace(stale_board, current_quote=_replace(
            stale_board.current_quote, up_ask=0.30, down_ask=0.71))
        service.reader = SimpleNamespace(
            window_board=AsyncMock(side_effect=[stale_board, fresh_board]))
        embed, _fp = await service._observation("BTC", 5)
        fields = {f["name"]: f["value"] for f in embed.to_dict()["fields"]}
        prices = next(v for k, v in fields.items() if "Share prices" in k)
        assert "$0.46" in prices and "$0.55" in prices
        assert "$0.30" not in prices and "$0.71" not in prices
        assert service.reader.window_board.await_count == 2
    finally:
        hot.close()
