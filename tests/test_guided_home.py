"""Beginner RivaL menu contracts: actual navigation, actions and owner privacy."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from parlay_bot.config import Settings
from parlay_bot.discord_app.bot import RivalDiscordClient
from parlay_bot.discord_app.home import EXPLAIN, GuidedHome, crypto_snapshot_card
from parlay_bot.discord_app.targeting import TargetSnapshot
from parlay_bot.perpetuals.live_quotes import BookQuote


def _client(tmp_path):
    return RivalDiscordClient(Settings(
        _env_file=None, rival_storage_backend="sqlite",
        rival_db_path=str(tmp_path / "beginner.sqlite"), discord_token=None,
    ))


def _home(bot, owner=1234567):
    return GuidedHome(
        owner_id=owner,
        location=bot.location_service,
        builder=bot.parlay_builder,
        collector=bot.current_collector,
        market=bot.perp_collector.market if bot.perp_collector else None,
        targets=bot.direction_targets, paper=bot.paper_ledger,
        quotes=bot.public_quotes, profit=bot.quote_profit,
    )


def _interaction(owner=1234567, interaction_id=9000001):
    return SimpleNamespace(
        id=interaction_id, user=SimpleNamespace(id=owner),
        response=SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(),
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _labels(view):
    return [i.label for i in view.children if isinstance(i, discord.ui.Button)]


@pytest.mark.asyncio
async def test_beginner_home_begins_simple_and_keeps_advanced_features(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        assert bot.tree.get_command("rival") is not None
        assert "simple private home" in bot.tree.get_command("rival").description
        tools = bot.tree.get_command("rival-tools")
        assert tools is not None
        assert tools.get_command("research") is None
        assert tools.get_command("status") is not None
        # Everything the home menu already covers is no longer a separate command.
        for gone in ("picks", "opportunities", "profit-proof", "practice", "paper-open",
                     "paper-close", "paper-results", "target", "multi-proof", "stream-proof",
                     "leagues", "sport-proof", "health", "source-health", "stream-status"):
            assert tools.get_command(gone) is None, gone
        assert {c.name for c in tools.commands} == {
            "status", "data", "quote", "sports"}
        assert home.page == "home"
        # Cleanup (Nov 11): five tiles, one per job; Sports and Help are in
        # More, the live panel in Markets and Tracking.
        assert _labels(home) == [
            "Markets", "Bot Performance", "Tracking", "Practice", "More"]
        assert len(home.children) <= 25
        assert max(item.row for item in home.children) <= 4
        embed = await home.render()
        assert "bot's predictions" in embed.description
        assert "No real bets" in embed.description
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_every_page_has_home_back_explain_without_dead_buttons(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        for page in ("discover", "sports", "crypto", "crypto-desk", "practice", "results",
                     "performance",
                     "help", "advanced", "live", "slip", "forecast", "quote",
                     "feeds", "trust"):
            home.navigate("home")
            home.navigate(page)
            home._buttons()
            buttons = _labels(home)
            assert {"Home", "Back"}.issubset(set(buttons))
            assert len(home.children) <= 25
            assert all(0 <= item.row <= 4 for item in home.children)
            assert page in EXPLAIN
        i = _interaction()
        await home.act(i, "back")
        assert home.page == "home"
        await home.act(i, "help")
        assert home.page == "help"
        assert "Getting Started" in (await home.render()).title
        await home.act(i, "explain")
        i.response.send_message.assert_awaited_with(EXPLAIN["help"], ephemeral=True)
        await home.act(i, "home")
        assert home.page == "home"
        assert not home.back_stack
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_user_isolation_prevents_other_people_using_private_menu(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        stranger = _interaction(owner=887777)
        assert not await home.interaction_check(stranger)
        stranger.response.send_message.assert_awaited_once()
        assert home.page == "home"
        assert await home.interaction_check(_interaction())
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_sports_guided_onboarding_and_helpful_pass(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        i = _interaction()
        await home.act(i, "sports")
        assert "Sports & Odds" in (await home.render()).title
        assert "Not set" in (await home.render()).fields[0].value
        await home.submit(i, "state", "Connecticut")
        assert home.page == "sports"
        assert "Saved" in home.note
        assert "Sports & Odds" in (await home.render()).title
        await home.act(i, "slip")
        assert "PASS" in home.note or home.page == "slip"
        await home.act(i, "home")
        assert home.page == "home"
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_crypto_watch_and_price_goal_are_existing_service_actions(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    bot.direction_targets.follow = AsyncMock(return_value=(True, "DM watch started"))
    try:
        i = _interaction()
        await home.act(i, "crypto")
        display = i.edit_original_response.await_args.kwargs["view"]
        assert "Choose a coin" in next(
            item.placeholder for item in display.children
            if isinstance(item, discord.ui.Select)
        )
        home.coin = "ETH"
        home.horizon = 15
        await home.act(i, "follow")
        bot.direction_targets.follow.assert_awaited_with(
            i.user, asset="ETH", horizon_minutes=15,
        )
        assert "DM watch started" in home.note
        await home.submit(i, "target", "4200.00")
        call = bot.direction_targets.follow.await_args
        assert call.kwargs["target_price"] == "4200"
        assert call.kwargs["asset"] == "ETH"
        assert call.kwargs["horizon_minutes"] == 15
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_practice_uses_fake_balance_and_real_quote_gate(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        i = _interaction()
        await home.act(i, "practice")
        assert "My Practice Money" in (await home.render()).title
        assert bot.paper_ledger.summary(str(home.owner_id))["practice"]["funded"] == 10000
        await home.submit(i, "funds", "2500")
        assert bot.paper_ledger.summary(str(home.owner_id))["practice"]["funded"] == 2500
        entry_at = datetime.now(UTC) - timedelta(seconds=3)
        exit_at = datetime.now(UTC) - timedelta(seconds=1)

        async def quote(_asset):
            observed = entry_at if bot.paper_ledger.summary(
                str(home.owner_id),
            )["open"] == 0 else exit_at
            return BookQuote(
                "BTC", "binance_usdm", "BTCUSDT",
                100.0, 10.0, 100.1, 10.0, observed, observed,
            )

        bot.public_quotes.get = quote
        await home.act(i, "buy")
        assert bot.paper_ledger.summary(str(home.owner_id))["open"] == 1
        assert bot.paper_ledger.summary(str(home.owner_id))[
            "practice"
        ]["committed"] == 25
        await home.act(i, "close")
        assert bot.paper_ledger.summary(str(home.owner_id))["open"] == 0
        assert bot.paper_ledger.summary(str(home.owner_id))["closed"] == 1
        assert bot.paper_ledger.summary(str(home.owner_id))[
            "actual_profit_verified"
        ] is False
        await home.act(i, "results")
        result = await home.render()
        assert "My Practice Results" in result.title
        assert "Practice is not performance" in [f.name for f in result.fields]
        assert "Bot Forecasts" not in str(result.to_dict())
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_live_quote_failure_is_not_masked_as_a_practice_success(tmp_path):
    from parlay_bot.perpetuals.live_quotes import QuoteUnavailable

    bot = _client(tmp_path)
    home = _home(bot)
    try:
        i = _interaction()
        await home.act(i, "practice")
        bot.public_quotes.get = AsyncMock(
            side_effect=QuoteUnavailable("Region blocked"),
        )
        await home.act(i, "buy")
        assert "Region blocked" in home.note
        assert bot.paper_ledger.summary(str(home.owner_id))["open"] == 0
        await home.act(i, "home")
        assert home.page == "home"
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_actual_rival_slash_callback_opens_guided_private_home(tmp_path):
    bot = _client(tmp_path)
    try:
        interaction = _interaction()
        await bot.tree.get_command("rival").callback(interaction)
        interaction.response.defer.assert_awaited_once_with(
            ephemeral=True, thinking=True,
        )
        interaction.edit_original_response.assert_awaited_once()
        sent = interaction.edit_original_response.await_args.kwargs
        assert isinstance(sent["view"], GuidedHome)
        assert sent["view"].owner_id == interaction.user.id
        assert sent["embed"].title == "RivaL | Betting Genie"
        assert "No real bets" in sent["embed"].description
        assert "Markets" in _labels(sent["view"])
        sent["view"].stop()
    finally:
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_private_signal_button_explains_no_forecast_without_fake_prices(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("crypto")
        home._buttons()
        assert "Get Signal" in _labels(home)
        assert "See Forecast" not in _labels(home)
        assert "Collector unavailable — signals paused" in (await home.render()).description
        i = _interaction()
        await home.act(i, "forecast")
        assert home.page == "forecast"
        sent = i.edit_original_response.await_args.kwargs["embed"]
        assert "No prediction right now" in sent.title
        assert "Market collection is disconnected" in sent.description
        assert "Home" in _labels(home)
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_rival_signal_slash_command_is_private_and_uses_same_signal_engine(tmp_path):
    from discord import app_commands

    bot = _client(tmp_path)
    try:
        command = bot.tree.get_command("rival-signal")
        assert command is not None
        i = _interaction()
        await command.callback(
            i,
            app_commands.Choice(name="Bitcoin (BTC)", value="BTC"),
            app_commands.Choice(name="5 minutes", value=5),
        )
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.edit_original_response.assert_awaited_once()
        assert "No prediction right now" in i.edit_original_response.await_args.kwargs["embed"].title
    finally:
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_guided_results_uses_strict_source_matched_cost_proof(tmp_path):
    from unittest.mock import Mock

    bot = _client(tmp_path)
    home = _home(bot)
    audit = Mock()
    audit.report.return_value = {
        "status": "NOT_PROVEN", "closed": 2, "eligible_windows": 9,
        "days": 1, "costs": {"severe": {"mean_net_bps": -14.25}},
    }
    home.stream_shadow = audit
    try:
        home.navigate("performance")
        home._buttons()
        assert "Profit Proof" not in _labels(home)
        i = _interaction()
        await home.act(i, "proof")
        audit.report.assert_called_once_with(
            asset="BTC", horizon_minutes=5,
        )
        # The compact performance overview retains the after-cost proof note.
        embeds = i.edit_original_response.await_args.kwargs["embeds"]
        assert len(embeds) == 1
        assert "2/9" in str(embeds[0].to_dict())
        assert "-14.2 bps" in str(embeds[0].to_dict())
        assert "NOT_PROVEN" in str(embeds[0].to_dict())
        assert "Real-money profit NOT PROVEN" in str(embeds[0].to_dict())
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_menus_reach_what_the_removed_commands_did(tmp_path):
    """The removed /rival-tools proof and target commands stay reachable in /rival."""
    from unittest.mock import Mock

    bot = _client(tmp_path)
    shadow = Mock()
    shadow.report.return_value = {
        "status": "NOT_PROVEN", "closed": 2, "eligible_windows": 7, "days": 1,
        "costs": {"severe": {"mean_net_bps": -69}},
    }
    home = _home(bot)
    home.stream_shadow = shadow
    try:
        i = _interaction()
        home.navigate("help")
        home._buttons()
        assert "More" in _labels(home)
        home.navigate("advanced")
        home._buttons()
        assert "Manual Price Target" in _labels(home)
        home.navigate("performance")
        home._buttons()
        # Phase 3 cut the After-Cost Check button (the verdict is a
        # permanent Models line now); a stale menu's tap still lands
        # on the handler's truthful note, exercised just below.
        assert "After-Cost Check" not in _labels(home)
        await home.act(i, "proof")
        assert shadow.report.call_count == 1
        assert "NOT_PROVEN" in home.note and "NOT PROVEN" in home.note
    finally:
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()



@pytest.mark.asyncio
async def test_ten_source_and_ensemble_discord_commands_are_private_on_android(tmp_path):
    from discord import app_commands

    bot = _client(tmp_path)
    try:
        asset = app_commands.Choice(name="BTC", value="BTC")
        sources = app_commands.Choice(name="Exchange sources", value="sources")
        for name, args in (
            ("status", (sources, asset)),
        ):
            command = bot.tree.get_command("rival-tools").get_command(name)
            assert command is not None
            interaction = _interaction()
            await command.callback(interaction, *args)
            interaction.response.defer.assert_awaited_once_with(
                ephemeral=True, thinking=True,
            )
            interaction.edit_original_response.assert_awaited_once()
            message = interaction.edit_original_response.await_args.kwargs
            assert "disabled" in message["content"]
    finally:
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_advanced_tools_and_legacy_pages_do_not_duplicate_metrics(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("advanced")
        home._buttons()
        labels = set(_labels(home))
        # More holds everything that isn't one of the five Home jobs. This
        # test bot has no research panel, so Detailed Research is absent.
        assert {"Sports", "Help", "API Limits",
                "Manual Price Target"}.issubset(labels)
        assert "Bot Performance" not in labels        # it's a Home tile
        assert "Technical Research" not in labels     # one name: Detailed Research
        assert "Are My Prices Fresh?" not in labels
        assert "Is RivaL Improving?" not in labels
        assert (await home.render()).title == "⚙️ More"

        # Old persisted buttons must work, but should not open a second report.
        home.navigate("feeds")
        assert home.page == "performance"
        home.navigate("trust")
        assert home.page == "performance"
        home._buttons()
        assert "Refresh" in _labels(home)
        assert "Learning Details" not in _labels(home)
        assert "Data Health" not in _labels(home)
        assert "Profit Proof" not in _labels(home)
        assert "Home" in _labels(home)
        embeds = await home.render_embeds()
        assert embeds[0].title == "📊 Bitcoin · 5-minute · Health"
        # Phase 1 dedup: the XMarket block's one home is the Models
        # view; Health no longer repeats it.
        assert [f.name for e in embeds for f in e.fields] == [
            "Running and baseline checks",
        ]
        assert all(len(field.value) < 1025 for e in embeds for field in e.fields)
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


def test_every_legacy_tool_is_grouped_without_duplicate_global_commands(tmp_path):
    bot = _client(tmp_path)
    try:
        roots = {c.name for c in bot.tree.get_commands()}
        # "stocks" joined the shortcuts 2026-12-01 (stock lane slice 3).
        # "pmus" joined the shortcuts 2026-12-01 (PMUS lane slice 3).
        # "line" joined the shortcuts 2026-12-30 (owner target-line calls).
        assert roots == {
            "line", "pmus", "rival", "rival-signal", "rival-stop",
            "rival-tools", "stocks"}
        group = bot.tree.get_command("rival-tools")
        names = [c.name for c in group.commands]
        # health, source-health and stream-status became views of status;
        # leagues and sport-proof became views of sports; the rest live in /rival.
        assert len(names) == len(set(names)) == 4
        assert set(names) == {"status", "data", "quote", "sports"}
        assert not {"health", "source-health", "stream-status"} & set(names)
        assert all(not name.startswith("rival-") for name in names)
    finally:
        bot.store.close()


@pytest.mark.asyncio
async def test_live_mode_and_retired_shift_toggles_do_not_restart_spam(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    service = SimpleNamespace(
        bot=SimpleNamespace(live_stream=object()),
        store=SimpleNamespace(
            enabled=lambda _id: False,
            preferences=lambda _id: {
                "assets": ("BTC", "ETH"), "daily_limit": 12,
                "live_shifts": False,
            },
        ),
        update_preference=AsyncMock(
            return_value={"assets": ("BTC", "ETH"), "daily_limit": 12,
                          "live_shifts": True},
        ),
    )
    home.auto_hunt = service
    try:
        assert "Markets" in _labels(home)
        interaction = _interaction()
        await home.act(interaction, "crypto-desk")
        assert home.live_source is None
        home.live_source = "polymarket"
        await home.act(interaction, "desk-call")
        shown = interaction.edit_original_response.await_args.kwargs["view"]
        assert "Show DM Panel" in _labels(shown)
        assert "Stop Tracking" in _labels(shown)
        await home.act(interaction, "hunt")
        settings = interaction.edit_original_response.await_args.kwargs["view"]
        # Tracking hub (Nov 11 cleanup): one place for every follow.
        assert {"Live Panel", "Follow Forecast", "Stop All"}.issubset(set(_labels(settings)))
        assert "Changes ON" not in _labels(settings)
        assert "Changes OFF" not in _labels(settings)
        # Old live-shift buttons cannot reactivate notifications after retirement.
        await home.act(interaction, "live-on")
        assert "retired" in home.note
        await home.act(interaction, "live-off")
        assert "retired" in home.note
        service.update_preference.assert_not_awaited()
        assert home.page == "hunt"
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_live_mode_opens_one_automatic_tracker_without_extra_market_polls(
    tmp_path,
):
    bot = _client(tmp_path)
    home = _home(bot)
    tracker = SimpleNamespace(asset="BTC", horizon=5, channel_id="555", message_id="901")
    board_service = SimpleNamespace(
        store=SimpleNamespace(get=lambda _id: tracker),
        start=AsyncMock(return_value=(
            True, "Auto-tracking BTC 5m in one updated DM.",
        )),
        stop=AsyncMock(return_value=True),
    )
    provider = SimpleNamespace(
        window_board=AsyncMock(
            side_effect=AssertionError("Live menu must not poll Gamma"),
        ),
    )
    home.auto_hunt = SimpleNamespace(
        bot=SimpleNamespace(
            live_stream=object(), polymarket_board=board_service,
        ),
        polymarket=provider,
    )
    try:
        interaction = _interaction()
        home.live_source = "polymarket"
        await home.act(interaction, "live")
        rendered = interaction.edit_original_response.await_args.kwargs["view"]
        labels = _labels(rendered)
        assert "Show DM Panel" in labels
        assert "Stop Tracking" in labels
        assert "Alert Settings" not in labels
        assert "Follow Polymarket" not in labels
        assert "Check Now" not in labels
        embed = await home.render()
        assert "ON • A single live DM panel" in " ".join(str(f.value) for f in embed.fields)
        assert "https://discord.com/channels/@me/555/901" in str(embed.to_dict())
        provider.window_board.assert_not_awaited()
        await home.act(interaction, "poly-start")
        board_service.start.assert_awaited_once_with(
            interaction.user, asset="BTC", horizon=5,
        )
        assert home.page == "live"
        assert "Auto-tracking" in home.note
        await home.act(interaction, "poly-stop")
        board_service.stop.assert_awaited_once_with(home.owner_id)
        assert "stopped" in home.note
        provider.window_board.assert_not_awaited()
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


def test_crypto_card_restores_four_visible_metrics_without_fake_accuracy():
    now = datetime(2026, 10, 30, 18, 0, tzinfo=UTC)
    available = TargetSnapshot(
        asset="BTC", horizon_minutes=5, direction="UP",
        detail="Research only", venue="hyperliquid",
        probability=0.59, price=78000.0,
        issued_at=now - timedelta(seconds=10),
        ends_at=now + timedelta(minutes=5),
        status="ok", training_evaluated=600,
    )
    embed = crypto_snapshot_card(
        available, asset="BTC", horizon=5, checked_at=now,
    )
    assert "UP LEAN" in embed.title
    assert len(embed.fields) == 6
    assert all(f.inline for f in embed.fields)
    assert [f.name for f in embed.fields] == [
        "💰 Reference price", "⏱️ Expires", "\u200b",
        "⚡ Strength", "📊 Accuracy", "\u200b",
    ]
    assert "$78,000.00" in embed.fields[0].value
    assert "59.0% raw" in embed.fields[3].value
    assert "600 walk-forward examples" in embed.fields[3].value
    assert "Refresh Signal" in embed.fields[4].value
    assert "58%" not in str(embed.to_dict())
    assert "not a Polymarket" in embed.description

    expired = TargetSnapshot(
        asset="BTC", horizon_minutes=5, direction="UP",
        detail="old model", venue="hyperliquid",
        probability=0.98, price=78000.0,
        issued_at=now-timedelta(minutes=10),
        ends_at=now-timedelta(seconds=1),
        status="ok",
    )
    stale = crypto_snapshot_card(
        expired, asset="BTC", horizon=5, checked_at=now,
    )
    assert "WAIT" in stale.title
    assert "98.0%" not in str(stale.to_dict())
    assert "Unavailable" == stale.fields[0].value


@pytest.mark.asyncio
async def test_polymarket_live_page_can_refresh_to_the_next_contract(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.live_source = "polymarket"
        home.navigate("live")
        home._buttons()
        assert "Refresh" in _labels(home)
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()

@pytest.mark.asyncio
async def test_quote_menu_handles_both_quote_sources_unavailable(tmp_path):
    from parlay_bot.perpetuals.live_quotes import QuoteUnavailable

    bot = _client(tmp_path)
    home = _home(bot)
    home.page = "quote"
    home.coin = "BTC"
    home.quotes = SimpleNamespace(
        get=AsyncMock(side_effect=QuoteUnavailable("Binance blocked")),
        get_reference=AsyncMock(side_effect=QuoteUnavailable("Hyperliquid stale")),
    )
    try:
        embed = await home.render()
        assert "Quote unavailable" in embed.title
        assert "Neither the Binance-USDT" in embed.description
        assert "No current price or executable trade is confirmed" in embed.description
        home.quotes.get.assert_awaited_once_with("BTC")
        home.quotes.get_reference.assert_awaited_once_with("BTC")
    finally:
        await bot.close()


def _call_dm_service(**overrides):
    service = SimpleNamespace(
        bot=SimpleNamespace(live_stream=None),
        store=SimpleNamespace(
            enabled=lambda _id: True,
            tiers=lambda _id: {
                "research": False, "qualified": False, "polymarket": True},
            preferences=lambda _id: {
                "assets": ("BTC", "ETH", "SOL"), "horizons": (5, 15),
                "side": "both", "max_ask_pct": 100,
                "min_remaining_seconds": 90, "direction_changes": False,
                "live_shifts": False, "daily_limit": 12,
            },
        ),
        toggle_tier=AsyncMock(return_value=(True, "Polymarket alerts ON.")),
        subscribe=AsyncMock(return_value=(True, "Now following.")),
        stop=AsyncMock(return_value=True),
        status=AsyncMock(return_value="ON • Polymarket on"),
    )
    for key, value in overrides.items():
        setattr(service, key, value)
    return service


@pytest.mark.asyncio
async def test_tracking_page_shows_call_dm_state_and_buttons(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    home.auto_hunt = _call_dm_service()
    try:
        interaction = _interaction()
        await home.act(interaction, "hunt")
        kwargs = interaction.edit_original_response.await_args.kwargs
        assert "Call DMs:** ON" in kwargs["embed"].description
        labels = _labels(kwargs["view"])
        assert "Toggle Call DMs" in labels
        assert "Customize Call DMs" in labels
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_call_dm_buttons_drive_the_service(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    service = _call_dm_service()
    home.auto_hunt = service
    try:
        interaction = _interaction()
        await home.act(interaction, "hunt-poly")
        service.toggle_tier.assert_awaited_once_with(1234567, "polymarket")
        assert "Polymarket alerts ON" in home.note
        await home.act(interaction, "hunt-on")
        service.subscribe.assert_awaited_once()
        assert "Now following" in home.note
        await home.act(interaction, "hunt-status")
        assert home.note == "ON • Polymarket on"
        await home.act(interaction, "hunt-off")
        service.stop.assert_awaited_once_with(1234567)
        assert "off" in home.note
        # The retired forecast tiers stay retired and never reach a toggle.
        service.toggle_tier.reset_mock()
        await home.act(interaction, "hunt-research")
        assert "retired" in home.note
        service.toggle_tier.assert_not_awaited()
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_customize_call_dms_opens_the_settings_view(tmp_path):
    from parlay_bot.discord_app.hunt_settings import HuntSettingsView

    bot = _client(tmp_path)
    home = _home(bot)
    home.auto_hunt = _call_dm_service()
    try:
        interaction = _interaction()
        await home.act(interaction, "hunt-customize")
        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        assert isinstance(kwargs["view"], HuntSettingsView)
        assert "Customize Auto-Hunt" in kwargs["content"]
        assert kwargs["ephemeral"] is True
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()
