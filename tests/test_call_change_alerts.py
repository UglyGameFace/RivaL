"""One immutable first forecast per contract and one recoverable live DM panel."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
from parlay_bot.perpetuals import polymarket_learning
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_learning import MODEL
from parlay_bot.perpetuals.polymarket_research import ContractCall, PolymarketResearch
from parlay_bot.storage.hot import SQLiteHotStore


def _notice() -> PolymarketNotice:
    now = datetime.now(UTC)
    start = now - timedelta(minutes=1)
    return PolymarketNotice(
        asset="BTC", horizon=5, issued=start,
        expires=now + timedelta(minutes=4),
        slug=f"btc-updown-5m-{int(start.timestamp())}",
        up_ask=.52, down_ask=.49, quote_at=now,
        condition_id="0x" + "1" * 64,
        up_token_id="1" * 60, down_token_id="2" * 60,
        resolution_source="https://data.chain.link/streams/btc-usd-twap-60s-streams",
        rules="Chainlink TWAP 60 seconds",
    )


def test_book_quote_and_new_weights_cannot_flip_the_first_saved_forecast(tmp_path, monkeypatch):
    hot = SQLiteHotStore(tmp_path / "first.sqlite")
    hot.initialize()
    research = PolymarketResearch(hot)
    research.initialize()  # Creates the shared terminal-outcome receipt table.
    learner = research.learner
    # First issuance with zero-valued weights is neutral. Then simulate
    # a newly trained model and an enormous live price shift.
    monkeypatch.setattr(polymarket_learning, "MIN_LABELS", 0)
    notice = _notice()
    try:
        first = learner.observe(notice)
        assert first is not None
        assert first["direction"] == "WAIT"
        assert first["probability_up"] == .5
        weights = canonical([0.0, 10.0, -10.0] + [0.0] * 8)
        weight_sha = hashlib.sha256(weights.encode()).hexdigest()
        with hot.connect() as conn:
            conn.execute(
                "UPDATE rival_polymarket_model_state SET weights_json=?,"
                "weights_sha256=?,updates=100 WHERE model_version=?",
                (weights, weight_sha, MODEL),
            )
        later = replace(
            notice, quote_at=datetime.now(UTC), up_ask=.95, down_ask=.06,
        )
        second = learner.observe(later)
        assert second is not None
        for key in ("direction", "probability_up", "issued_at",
                    "weights_sha256", "evidence_sha256"):
            assert second[key] == first[key]
        with hot.connect() as conn:
            rows = conn.execute(
                "SELECT probability_up,issued_at FROM rival_polymarket_model_forward "
                "WHERE slug=? AND model_version=?", (notice.slug, MODEL),
            ).fetchall()
        assert len(rows) == 1
        assert rows[0]["issued_at"] == first["issued_at"].isoformat()
    finally:
        hot.close()


def test_first_model_call_is_the_only_call_peek_can_return(tmp_path):
    hot = SQLiteHotStore(tmp_path / "calls.sqlite")
    research = PolymarketResearch(hot)
    now = datetime.now(UTC)
    close = now + timedelta(minutes=3)
    initial = ContractCall(
        slug="s", asset="BTC", horizon=5, issued_at=now - timedelta(minutes=2),
        expires=close, direction="DOWN", model=MODEL, thesis="first",
        risk="research", evidence_sha256="a" * 64, kind="model",
    )
    try:
        research._math_calls["s"] = initial
        # No AI-review store exists anymore: the first model call is the
        # only call peek can ever return for the slug.
        assert not hasattr(research, "_calls")
        assert research.peek("s") is initial
    finally:
        hot.close()



@pytest.mark.asyncio
async def test_quote_refreshes_edit_only_one_dm_and_send_no_flip_alerts(tmp_path, monkeypatch):
    hot = SQLiteHotStore(tmp_path / "panel.sqlite")
    hot.initialize()
    store = LivePolymarketBoardStore(hot)
    store.initialize()
    edited = AsyncMock()
    channel = SimpleNamespace(
        send=AsyncMock(),
        get_partial_message=lambda _message_id: SimpleNamespace(edit=edited),
    )
    bot = SimpleNamespace(get_partial_messageable=lambda _channel_id: channel)
    service = LivePolymarketBoardService(
        bot=bot, store=store, reader=SimpleNamespace(), market=None,
    )
    store.save(LivePolymarketTracker("123", "BTC", 5, "555", "901", "old"))
    monkeypatch.setattr(service, "_observation", AsyncMock(side_effect=[
        (discord.Embed(title="BTC first quote"), "first"),
        (discord.Embed(title="BTC second quote"), "second"),
    ]))
    try:
        assert await service.cycle() == 1
        assert await service.cycle() == 1
        assert edited.await_count == 2
        channel.send.assert_not_awaited()
        assert store.get("123").message_id == "901"
        assert store.get("123").fingerprint == "second"
    finally:
        await service.aclose()
        hot.close()


def test_live_panel_ignores_research_call_and_keeps_quotes_separate():
    """Owner correction 2026-12-05: only the Desk's Live 2 call
    headlines the panel. A frozen research call passed as the old
    snapshot renders as no call; the live quotes still show."""
    now = datetime.now(UTC)
    window = PolymarketListedWindow(
        asset="BTC", horizon=5, slug="btc-updown-5m-panel",
        opens=now - timedelta(minutes=1), closes=now + timedelta(minutes=4),
        accepting_orders=True, price_to_beat=None,
    )
    notice = replace(_notice(), slug=window.slug, issued=window.opens,
                     expires=window.closes, up_ask=.07, down_ask=.94)
    board = PolymarketWindowBoard(
        checked_at=now, current=window, next_window=None, current_quote=notice,
    )
    call = ContractCall(
        slug=window.slug, asset="BTC", horizon=5,
        issued_at=now - timedelta(seconds=40), expires=window.closes,
        direction="DOWN", model=MODEL, thesis="Frozen first estimate",
        risk="research", evidence_sha256="a" * 64, kind="model",
    )
    embed = live_polymarket_embed(board, call, asset="BTC", horizon=5)
    fields = {field.name: field.value for field in embed.fields}
    frozen = [value for name, value in fields.items()
              if name.startswith("🧠 RivaL's call")]
    assert len(frozen) == 1
    assert "No call yet" in embed.title
    assert "DOWN" not in frozen[0] and "Frozen first estimate" not in frozen[0]
    assert "UP $0.07" in fields["💰 Share prices now"]
    assert "DOWN $0.94" in fields["💰 Share prices now"]
    assert all("Call changed" not in name for name in fields)
    assert "first call is locked" in embed.footer.text
