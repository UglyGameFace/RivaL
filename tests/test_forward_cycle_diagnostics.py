"""Why did RivaL issue zero predictions? Durable exact-cycle reason counters.

These measure the real prospective engine, not how many exchange calls returned
200 or how much historical data was backfilled in one batch.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app.home import _latest_forward_cycle
from parlay_bot.discord_app.research_dashboard import ResearchDashboard
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor, select_live_streams
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.storage.hot import SQLiteHotStore


def seed(market, *, now: datetime, bars: int, late_backfill: bool = False):
    boundary = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    market.initialize()
    with market.store.connect() as conn:
        for i in range(bars):
            opened = boundary - timedelta(minutes=5 * (bars - i))
            closed = opened + timedelta(minutes=5, milliseconds=-1)
            observed = now if late_backfill else closed + timedelta(milliseconds=1)
            p = 100 + i / 15 + (i % 9) / 8
            conn.execute(
                """INSERT INTO perp_market_candles
                   (venue,contract,quote,interval_minutes,opened_at,closed_at,
                    first_observed_at,open_price,high_price,low_price,close_price,
                    volume_base,trades)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "hyperliquid", "BTC", "USDC", 5,
                    opened.isoformat(), closed.isoformat(), observed.isoformat(),
                    p, p + 2, p - 2, p + 0.5, 10, 12,
                ),
            )


def test_empty_engine_cycle_is_recorded_in_postgres_compatible_schema(tmp_path):
    store = SQLiteHotStore(tmp_path / "empty.sqlite")
    market = PerpetualMarketStore(store)
    monitor = ForwardAccuracyMonitor(market)
    try:
        assert monitor.latest_diagnostics() is None
        assert monitor.run_once() == (0, 0)
        result = ForwardAccuracyMonitor(market).latest_diagnostics()
        assert result is not None
        assert result["discovered_streams"] == 0
        assert result["selected_streams"] == 0
        assert result["short_history"] == 0
        assert result["issued_forecasts"] == 0
        assert result["settled_forecasts"] == 0
        shown = _latest_forward_cycle(market)
        assert shown is not None
        assert shown["issued"] == 0
        assert shown["expired"] == 0
        assert shown["checked_at"].tzinfo is not None
    finally:
        store.close()


def test_short_history_and_bulk_backfill_do_not_create_false_issued_counts(tmp_path):
    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / "short.sqlite")
    market = PerpetualMarketStore(store)
    try:
        seed(market, now=now, bars=50, late_backfill=True)
        monitor = ForwardAccuracyMonitor(market)
        assert monitor.run_once(now=now) == (0, 0)
        result = monitor.latest_diagnostics()
        assert result["discovered_streams"] == 1
        assert result["selected_streams"] == 1
        assert result["short_history"] == 1
        assert result["issued_forecasts"] == 0
        with store.connect() as conn:
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM perp_forward_audit"
            ).fetchone()["n"] == 0
    finally:
        store.close()


def test_live_forward_predictions_are_counted_and_duplicate_replays_explained(tmp_path):
    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / "live.sqlite")
    market = PerpetualMarketStore(store)
    try:
        seed(market, now=now, bars=150)
        monitor = ForwardAccuracyMonitor(market)
        assert monitor.run_once(now=now) == (3, 0)
        first = monitor.latest_diagnostics()
        assert first["discovered_streams"] == 1
        assert first["selected_streams"] == 1
        assert first["issued_forecasts"] == 3
        assert first["duplicate_forecasts"] == 0
        assert first["insufficient_causal_labels"] == 0
        assert monitor.run_once(now=now) == (0, 0)
        again = ForwardAccuracyMonitor(market).latest_diagnostics()
        assert again["issued_forecasts"] == 0
        assert again["duplicate_forecasts"] == 3
        assert again["selected_streams"] == 1
        with store.connect() as conn:
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM perp_forward_cycle_diagnostics"
            ).fetchone()["n"] == 1
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM perp_forward_audit"
            ).fetchone()["n"] == 3
    finally:
        store.close()


@pytest.mark.asyncio
async def test_mobile_accuracy_engine_exposes_measured_blocker_not_stale_guess(tmp_path):
    store = SQLiteHotStore(tmp_path / "dashboard.sqlite")
    market = PerpetualMarketStore(store)
    view = None
    try:
        seed(market, now=datetime.now(UTC), bars=42, late_backfill=True)
        ForwardAccuracyMonitor(market).run_once()
        view = ResearchDashboard(
            owner_id=42, market=market,
            venues=("hyperliquid",), shadow_enabled=True,
        )
        view.screen = "accuracy"
        view.section = "engine"
        view._rebuild()
        # Audit Step 3: the old engine section lands on the consolidated
        # "Is it running?" card; the issue audit is its detail topic.
        embed = await view.render()
        assert view.section == "running"
        assert len(embed.fields) <= 3
        assert "Automatic learning engine · LIVE" in [
            f.name for f in embed.fields]
        view.detail = "engine"
        view._rebuild()
        embed = await view.render()
        details = next(
            f.value for f in embed.fields
            if f.name == "Forward issue audit · LIVE"
        )
        assert "short history **1**" in details.lower()
        assert "Discovered **1**" in details
        assert "Issued **0**" in details
        assert "stale" not in details.lower() or "stale **0**" in details.lower()
    finally:
        if view is not None:
            view.stop()
        store.close()


def test_each_five_minute_cycle_samples_all_available_assets_and_rotates_venues():
    sources = [
        (f"venue-{n}", coin, "USDT")
        for coin in ("BTC", "ETH", "SOL")
        for n in range(10)
    ]
    # Venue grouping previously left entire assets unforecast for 10+ minutes.
    observed = {"BTC": set(), "ETH": set(), "SOL": set()}
    for slot in range(10):
        selected = select_live_streams(sources, slot=slot)
        assert len(selected) == 30
        for coin, seen in observed.items():
            this_asset = [row for row in selected if row[1] == coin]
            assert len(this_asset) == 10
            seen.update(row[0] for row in this_asset)
    assert all(len(sources_seen) == 10 for sources_seen in observed.values())

    assert select_live_streams([], slot=0) == []
    with pytest.raises(ValueError):
        select_live_streams(sources, slot=-1)


def _cycle_metrics(**overrides):
    metrics = {key: 0 for key in (
        "discovered_streams", "selected_streams", "short_history",
        "stale_last_candle", "invalid_data", "insufficient_causal_labels",
        "insufficient_training", "target_expired", "duplicate_forecasts",
        "issued_forecasts", "settled_forecasts", "settled_graded",
        "settled_no_trade")}
    metrics.update(overrides)
    return metrics


def _insert_target_candle(conn, *, target, trades, close):
    closed = target + timedelta(minutes=5) - timedelta(milliseconds=1)
    conn.execute(
        """INSERT INTO perp_market_candles
           (venue,contract,quote,interval_minutes,opened_at,closed_at,
            first_observed_at,open_price,high_price,low_price,close_price,
            volume_base,trades) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "hyperliquid", "BTC", "USDC", 5, target.isoformat(),
            closed.isoformat(),
            (target + timedelta(minutes=6)).isoformat(),
            close, close + 1, close - 1, close, 10, trades,
        ),
    )


def _insert_pending_forecast(conn, *, target):
    from parlay_bot.perpetuals.forward_audit import MODEL

    conn.execute(
        """INSERT INTO perp_forward_audit
           (venue,contract,quote,asset,horizon_minutes,model_version,
            reference_opened_at,reference_close,issued_at,target_opened_at,
            probability_up,baseline_up,training_evaluated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "hyperliquid", "BTC", "USDC", "BTC", 5, MODEL,
            (target - timedelta(minutes=5)).isoformat(), 100.0,
            (target - timedelta(minutes=30)).isoformat(),
            target.isoformat(), .7, .5, 50,
        ),
    )


def test_settle_split_separates_graded_from_no_trade(tmp_path):
    """The cycle record splits settlements into graded vs no-trade.

    Tracking audit 2026-11-30 section 3.4: settled_forecasts counts
    settlement events, including zero-trade targets that settle with
    no outcome. The split must satisfy graded + no_trade == settled.
    """
    base = datetime(2026, 10, 20, tzinfo=UTC)
    now = base + timedelta(hours=2)
    store = SQLiteHotStore(tmp_path / "split.sqlite")
    market = PerpetualMarketStore(store)
    monitor = ForwardAccuracyMonitor(market)
    try:
        market.initialize()
        monitor.initialize()
        with store.connect() as conn:
            _insert_target_candle(
                conn, target=base + timedelta(minutes=60),
                trades=20, close=101.0)
            _insert_pending_forecast(
                conn, target=base + timedelta(minutes=60))
            _insert_target_candle(
                conn, target=base + timedelta(minutes=65),
                trades=0, close=100.0)
            _insert_pending_forecast(
                conn, target=base + timedelta(minutes=65))
        assert monitor._settle(now) == 2
        graded, no_trade = monitor._last_settle_split
        assert (graded, no_trade) == (1, 1)
        monitor._record_cycle(now, _cycle_metrics(
            settled_forecasts=2, settled_graded=graded,
            settled_no_trade=no_trade))
        result = monitor.latest_diagnostics()
        assert result["settled_forecasts"] == 2
        assert result["settled_graded"] == 1
        assert result["settled_no_trade"] == 1
    finally:
        store.close()


def test_split_columns_added_to_pre_change_diagnostics_table(tmp_path):
    """A diagnostics table created before the split gains the columns.

    Pre-change rows keep the DEFAULT 0 split (never reconstructed);
    only cycles recorded after the migration carry a measured split.
    """
    store = SQLiteHotStore(tmp_path / "pre-change.sqlite")
    market = PerpetualMarketStore(store)
    try:
        market.initialize()
        with store.connect() as conn:
            conn.execute(
                """CREATE TABLE perp_forward_cycle_diagnostics (
                    slot_utc TEXT PRIMARY KEY,
                    checked_at TEXT NOT NULL,
                    discovered_streams INTEGER NOT NULL,
                    selected_streams INTEGER NOT NULL,
                    short_history INTEGER NOT NULL,
                    stale_last_candle INTEGER NOT NULL,
                    invalid_data INTEGER NOT NULL,
                    insufficient_causal_labels INTEGER NOT NULL,
                    insufficient_training INTEGER NOT NULL,
                    target_expired INTEGER NOT NULL,
                    duplicate_forecasts INTEGER NOT NULL,
                    issued_forecasts INTEGER NOT NULL,
                    settled_forecasts INTEGER NOT NULL
                )""")
            conn.execute(
                "INSERT INTO perp_forward_cycle_diagnostics VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("2026-10-20T00:00:00+00:00", "2026-10-20T00:00:00+00:00",
                 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 7),
            )
        monitor = ForwardAccuracyMonitor(market)
        monitor.initialize()
        result = monitor.latest_diagnostics()
        assert result["settled_forecasts"] == 7
        assert result["settled_graded"] == 0
        assert result["settled_no_trade"] == 0
        monitor._record_cycle(datetime.now(UTC), _cycle_metrics(
            settled_forecasts=5, settled_graded=4, settled_no_trade=1))
        result = monitor.latest_diagnostics()
        assert result["settled_forecasts"] == 5
        assert result["settled_graded"] == 4
        assert result["settled_no_trade"] == 1
    finally:
        store.close()


def test_record_cycle_tolerates_metrics_without_split_keys(tmp_path):
    """A metrics dict built before the split records zeros, not a crash."""
    store = SQLiteHotStore(tmp_path / "legacy-metrics.sqlite")
    market = PerpetualMarketStore(store)
    monitor = ForwardAccuracyMonitor(market)
    try:
        monitor.initialize()
        legacy = _cycle_metrics(settled_forecasts=3)
        del legacy["settled_graded"], legacy["settled_no_trade"]
        monitor._record_cycle(datetime.now(UTC), legacy)
        result = monitor.latest_diagnostics()
        assert result["settled_forecasts"] == 3
        assert result["settled_graded"] == 0
        assert result["settled_no_trade"] == 0
    finally:
        store.close()


def test_failed_cycle_read_is_not_reported_as_no_cycle(tmp_path):
    store = SQLiteHotStore(tmp_path / 'unavailable.sqlite')
    market = PerpetualMarketStore(store)
    # Missing table is a failed read, not evidence the worker has never run.
    assert _latest_forward_cycle(market) == {'status': 'unavailable'}
    ForwardAccuracyMonitor(market).initialize()
    assert _latest_forward_cycle(market) is None
    store.close()
