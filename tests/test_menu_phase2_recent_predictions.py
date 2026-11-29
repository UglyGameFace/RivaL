"""Phase 2 / B6: recent predictions must rotate across venues and
separate settled from awaiting.

Before the fix, recent_issued returned at most 3 rows, newest first,
incumbent only: whichever venue issued last filled every slot and the
newest rows are almost always unsettled, so settled predictions were
invisible. The reader now interleaves venues (limit up to 12) and the
ledger renders settled / awaiting as labeled groups.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore


def _seed(store, *, venue: str, minutes_ago: int, settled: bool,
          horizon: int = 5) -> None:
    issued = datetime(2026, 10, 31, 15, tzinfo=UTC) - timedelta(
        minutes=minutes_ago)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,
               target_opened_at,probability_up,baseline_up,
               training_evaluated,settled_at,outcome_up,realized_close,
               model_brier,baseline_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (venue, "BTCUSDT", "USDT", "BTC", horizon, MODEL,
             (issued - timedelta(minutes=5)).isoformat(), 100.0,
             issued.isoformat(),
             (issued + timedelta(minutes=horizon)).isoformat(),
             0.6, 0.5, 10,
             (issued + timedelta(minutes=10)).isoformat() if settled else None,
             1 if settled else None,
             101.0 if settled else None,
             0.16 if settled else None, 0.25 if settled else None),
        )


def test_recent_issued_interleaves_venues(learning_store):
    monitor = ForwardAccuracyMonitor(PerpetualMarketStore(learning_store))
    monitor.initialize()
    # binance issued the four newest rows; hyperliquid's are older.
    for i in range(4):
        _seed(learning_store, venue="binance", minutes_ago=5 + i,
              settled=False)
    for i in range(3):
        _seed(learning_store, venue="hyperliquid", minutes_ago=30 + i,
              settled=True)
    rows = monitor.recent_issued(asset="BTC", limit=6)
    assert len(rows) == 6
    assert [r["venue"] for r in rows[:2]] == ["binance", "hyperliquid"]
    assert {r["venue"] for r in rows} == {"binance", "hyperliquid"}
    # Within a venue the order stays newest first.
    binance_rows = [r for r in rows if r["venue"] == "binance"]
    assert [r["issued_at"] for r in binance_rows] == sorted(
        (r["issued_at"] for r in binance_rows), reverse=True)


def test_recent_issued_limit_cap_is_twelve(learning_store):
    monitor = ForwardAccuracyMonitor(PerpetualMarketStore(learning_store))
    monitor.initialize()
    _seed(learning_store, venue="binance", minutes_ago=5, settled=True)
    assert len(monitor.recent_issued(asset="BTC", limit=12)) == 1
    with pytest.raises(ValueError):
        monitor.recent_issued(asset="BTC", limit=13)


@pytest.mark.asyncio
async def test_ledger_renders_settled_and_awaiting_as_labeled_groups(
        learning_store):
    from parlay_bot.discord_app.research_dashboard import ResearchDashboard

    monitor = ForwardAccuracyMonitor(PerpetualMarketStore(learning_store))
    monitor.initialize()
    _seed(learning_store, venue="binance", minutes_ago=5, settled=False)
    _seed(learning_store, venue="hyperliquid", minutes_ago=40, settled=True)
    view = ResearchDashboard(
        owner_id=42, market=PerpetualMarketStore(learning_store),
        venues=("binance", "hyperliquid"), shadow_enabled=True,
    )
    try:
        view.screen = "accuracy"
        view.section = "ledger"
        view.detail = "ledger"
        view._rebuild()
        embed = await view._render_full()
        fields = {f.name: f.value for f in embed.fields}
        assert "Prediction ledger · graded" in fields
        assert "hyperliquid" in fields["Prediction ledger · graded"]
        assert "Prediction ledger · awaiting outcome" in fields
        assert "binance" in fields["Prediction ledger · awaiting outcome"]
    finally:
        view.stop()
