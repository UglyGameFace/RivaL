"""No default betting market; accuracy evidence and actions stay source-matched."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_guided_home import _client, _home, _interaction, _labels


@pytest.mark.asyncio
async def test_crypto_entry_starts_with_analysis_and_no_implicit_market(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        assert home.live_source is None
        event = _interaction()
        await home.act(event, "crypto-desk")
        assert home.page == "crypto-desk"
        assert home.live_source is None
        home._buttons()  # Real Discord receives a replacement view after navigation.
        assert "View Contract Call" not in _labels(home)
        assert "Track Market" not in _labels(home)
        assert "Get Exchange Forecast" not in _labels(home)
        assert "Check Kalshi Contracts" not in _labels(home)
        market = next(
            item for item in home.children
            if item.custom_id == "rival:guided:market"
        )
        assert all(not option.default for option in market.options)
        embed = await home.render()
        assert "Analysis" in embed.title
        assert "Not selected" in embed.description
        assert "Start here" in [field.name for field in embed.fields]
        # No tracking or AI call can start while the market is unselected.
        await home.act(event, "desk-call")
        assert "Choose a market first" in home.note
        assert home.page == "crypto-desk"
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_source_choice_changes_calls_and_does_not_substitute_contracts(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("crypto-desk")
        home.live_source = "kalshi"
        home._buttons()
        assert "Check Kalshi Contracts" in _labels(home)
        assert "Track Market" not in _labels(home)
        assert "Follow Forecast" not in _labels(home)
        embed = await home.render()
        assert "No validated Kalshi-specific RivaL model" in str(embed.to_dict())
        await home.act(_interaction(), "desk-call")
        assert home.page == "live"
        assert "Kalshi" in (await home.render()).title

        home.navigate("crypto-desk")
        home.live_source = "exchange"
        home._buttons()
        assert "Get Exchange Forecast" in _labels(home)
        assert "Follow Forecast" in _labels(home)
        assert "View Contract Call" not in _labels(home)
        home.targets.follow = AsyncMock(return_value=(True, "Watching exchange forecast"))
        await home.act(_interaction(), "desk-track")
        home.targets.follow.assert_awaited_once()
        assert "Watching exchange forecast" in home.note
        assert home.page == "crypto-desk"
    finally:
        home.stop()
        await bot.kalshi_browser.aclose()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_selected_polymarket_tracks_only_explicit_contract(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    tracker = SimpleNamespace(start=AsyncMock(return_value=(True, "Tracking only this market")))
    home.auto_hunt = SimpleNamespace(bot=SimpleNamespace(polymarket_board=tracker))
    try:
        home.navigate("crypto-desk")
        home.live_source = "polymarket"
        home.coin = "ETH"
        home.horizon = 15
        home._buttons()
        assert "View Contract Call" in _labels(home)
        assert "Track Market" in _labels(home)
        assert "Get Exchange Forecast" not in _labels(home)
        await home.act(_interaction(), "desk-track")
        tracker.start.assert_awaited_once()
        call = tracker.start.await_args
        assert call.kwargs == {"asset": "ETH", "horizon": 15}
        assert "Tracking only this market" in home.note
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_legacy_live_button_cannot_auto_pick_polymarket(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        await home.act(_interaction(), "live")
        assert home.page == "crypto-desk"
        assert home.live_source is None
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_platform_choice_explains_perpetuals_and_draftkings_without_fake_calls(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("crypto-desk")
        home._buttons()
        selector = next(
            x for x in home.children if x.custom_id == "rival:guided:market"
        )
        assert [o.value for o in selector.options] == [
            "polymarket", "exchange", "kalshi", "draftkings",
        ]
        assert "DraftKings" in next(
            o.description for o in selector.options if o.value == "exchange"
        )
        start = await home.render()
        text = "\n".join(x.value for x in start.fields)
        assert "DraftKings Predictions" in text
        assert "Not DraftKings" in text
        assert "Hyperliquid" in text
        assert "Exchange forecast results" not in str(start.to_dict())

        home.live_source = "draftkings"
        home._buttons()
        assert any(
            getattr(x, "url", None) == "https://predictions.draftkings.com/en"
            for x in home.children
        )
        assert "View Contract Call" not in _labels(home)
        assert "Get Exchange Forecast" not in _labels(home)
        assert "Follow Forecast" not in _labels(home)
        assert any(x.custom_id == "rival:guided:coin" for x in home.children)
        assert any(x.custom_id == "rival:guided:horizon" for x in home.children)
        assert "Independent AI" not in _labels(home)
        assert "Find My Coin" in _labels(home)
        assert "Check CDNA Quote" in _labels(home)
        # Old Discord components can still be clicked after switching the
        # selected provider. They must never borrow a Polymarket signal.
        await home.act(_interaction(), "desk-call")
        assert home.page == "crypto-desk"
        assert "not connected" in home.note
        draft = await home.render()
        draft_text = str(draft.to_dict())
        assert "not connected" in home.note
        assert "No verified DraftKings" in draft_text
        assert "Exchange forecast results" not in draft_text

        home.live_source = "exchange"
        exchange = await home.render()
        exchange_text = str(exchange.to_dict())
        assert "Crypto perpetual futures" in exchange_text
        assert "not** matched Polymarket" in exchange_text
        assert "Polymarket model progress" not in exchange_text
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_dashboard_shows_polymarket_outcomes_without_market_choice(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("performance")
        home.performance_section = "overview"
        assert home.live_source is None
        home._buttons()
        assert all(x.custom_id != "rival:guided:market" for x in home.children)
        home.polymarket_status = lambda asset, horizon: {
            "observed_contracts": 99,
            "learned_contracts": 99,
            "settled_forward_contracts": 0,
            "forward_brier": None,
            "market_baseline_brier": None,
        }
        embeds = await home.render_embeds()
        assert embeds[0].description.startswith(
            "**Too early to compare with Polymarket's odds.**")
        assert "Choose a market" not in str([e.to_dict() for e in embeds])
        # Phase 3: the scoreboard's one home is the Contests section.
        home.performance_section = "contests"
        embeds = await home.render_embeds()
        fields = {x.name: x.value for e in embeds for x in e.fields}
        score = fields["Against the market's own odds"]
        assert "99 past contracts studied" in score
        assert "0 contracts so far, too few" in score

        home.polymarket_status = None
        home.performance_section = "overview"
        offline = await home.render_embeds()
        assert "Couldn't load the Polymarket scores right now" in str(
            [e.to_dict() for e in offline])
        assert "0% win rate" not in str([e.to_dict() for e in offline])
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_polymarket_stats_do_not_require_exchange_or_drive(tmp_path):
    bot = _client(tmp_path)
    home = _home(bot)
    try:
        home.navigate("performance")
        home.performance_section = "contests"

        def unrelated_training(_asset, _horizon):
            raise RuntimeError("Unrelated exchange/Drive query failed")

        home.training_status = unrelated_training
        home.polymarket_status = lambda _asset, _horizon: {
            "observed_contracts": 18,
            "learned_contracts": 12,
            "settled_forward_contracts": 5,
            "forward_brier": .21,
            "market_baseline_brier": .24,
        }
        view = await home.render_embeds()
        home.performance_section = "health"
        view = [*view, *await home.render_embeds()]
        body = str([e.to_dict() for e in view])
        assert "12 past contracts studied (history, not live predictions)" in body
        assert "🎯 **vs Polymarket odds — ahead**" in body
        assert "Error 0.210 vs 0.240 · 5 contracts" in body
        # A healthy empty heartbeat table means no cycle, not a failed read.
        assert "⚠️ grading/review: no run recorded yet" in body
        home.navigate("trust")
        assert home.page == "performance"
        detail = await home.render_embeds()
        # Phase 1 dedup: Health keeps only its own checks field; the
        # XMarket block's one home is the Models view.
        assert {x.name for e in detail for x in e.fields} == {
            "Running and baseline checks"}
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()


@pytest.mark.asyncio
async def test_exchange_performance_one_page_shows_sample_and_learning(
    tmp_path, monkeypatch,
):
    from parlay_bot.discord_app import home as home_module

    bot = _client(tmp_path)
    home = _home(bot)
    try:
        class Audit:
            def summary(self, *, asset):
                assert asset == "BTC"
                recent = {
                    "issued": 4159, "settled": 4150, "decided": 4150,
                    "correct": 2063, "hit_rate": 2063/4150,
                    "brier": .251, "baseline_brier": .249,
                    "model_beats_baseline": False,
                }
                return {"last_7d": {5: recent}, "prior_7d": {5: {"hit_rate": .52}}}

            def learning_lineage_summary(self, *, asset, horizon_minutes):
                assert (asset, horizon_minutes) == ("BTC", 5)
                return {
                    "forecasts": 100, "lineage_proven": 100,
                    "lineage_unknown": 0, "historically_seeded": 14,
                }

        monkeypatch.setattr(
            home_module, "ForwardAccuracyMonitor", lambda _market: Audit(),
        )
        home.market = object()
        from datetime import UTC, datetime

        # Training registry/Drive queries must never be called by the overview.
        home.training_status = lambda *_: (_ for _ in ()).throw(
            AssertionError("Performance invoked expensive training read")
        )
        monkeypatch.setattr(home_module, "_performance_cycles", lambda *_: {
            "learning": {
                "status": "recorded", "checked_at": datetime.now(UTC),
                "math_ok": True, "model_review_ok": True,
                "issued": 4, "settled": 7,
            },
            "forecast": None,
        })
        home.polymarket_status = lambda _asset, _horizon: {
            "learned_contracts": 99, "settled_forward_contracts": 0,
            "forward_brier": None, "market_baseline_brier": None,
        }
        home.navigate("performance")
        home.performance_section = "models"
        home._buttons()
        assert "Refresh" in _labels(home)
        assert "Learning Details" not in _labels(home)
        assert "Data Health" not in _labels(home)
        assert len(home.children) <= 25
        assert max(x.row for x in home.children) <= 4
        # Phase 3: the page's facts render per section — Models
        # (workbench), Accuracy (exchange scoreboard segment), Contests
        # (market scoreboard) and Health. This harness's bare market
        # object cannot serve the workbench read, so that field shows
        # its couldn't-load copy, not standings.
        pane = await home.render_embeds()
        fields = {x.name: x.value for e in pane for x in e.fields}
        assert "Couldn't load the replay results" in fields["Replay workbench"]
        for section in ("overview", "accuracy", "contests", "health"):
            home.performance_section = section
            pane = [*pane, *await home.render_embeds()]
        body = str([e.to_dict() for e in pane])
        assert "4,150 of 4,159 predictions checked" in body
        assert "right **49.7%**" in body and "(2,063 of 4,150)" in body
        assert "(0.251 vs 0.249)" in body
        assert "99 past contracts studied" in body
        assert "Too early to compare with Polymarket's odds" in body
        assert "✅ grading/review just now" in body
        assert "After-fee money result: not measured yet" in body
        assert "Baseline skill:** couldn't check right now" in body
        assert "practice usdt" not in body.lower()
    finally:
        home.stop()
        await bot.zip_resolver.aclose()
        await bot.public_quotes.aclose()
        bot.store.close()
