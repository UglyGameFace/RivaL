"""The /stocks PROVING panel (lane slice 3, 2026-12-01).

The panel is display-only: it groups today's collected markets, shows
the latest market price per market, renders the baseline's calls with
their issuance-frozen market price, always carries the PROVING --
not qualified label, and renders an honest empty state when the lane
has collected nothing (or its tables do not exist yet).
"""
from datetime import UTC, datetime

import pytest

from parlay_bot.discord_app.stock_panel import (
    build_stock_embed,
    read_stock_panel,
)
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    POLY_DUD_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
    poly_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)  # 10:00 ET, trading day

KALSHI_SPEC = {spec.series_ticker: spec for spec in KALSHI_SERIES}
POLY_SPEC = {spec.underlying: spec for spec in POLY_DUD_SERIES}


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _seed(store) -> None:
    recorder = StockThresholdsRecorder(store)
    kalshi = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "strike_type": "greater",
        "floor_strike": 7344.45,
        "close_time": "2026-12-01T21:00:00Z",
        "open_time": "2026-11-30T01:00:00Z",
        "title": "S&P 500 Daily Up/Down",
        "rules_primary": "rules",
        "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.44",
        "no_bid_dollars": "0.56", "no_ask_dollars": "0.60",
        "last_price_dollars": "0.43",
    })
    poly = poly_market_row("NVDA", "dud", POLY_SPEC["NVDA"].series_slug, {
        "slug": "nvda-up-or-down-on-december-1-2026",
        "startDate": "2026-11-30T14:30:00Z",
        "endDate": "2026-12-01T21:00:00Z",
    }, {
        "conditionId": "0xabc",
        "question": "NVIDIA (NVDA) Up or Down on December 1?",
        "description": "rules",
        "resolutionSource": "https://pyth.network/price-feeds/"
                            "Equity.US.NVDA/USD",
        "endDate": "2026-12-01T21:00:00Z",
        "feeSchedule": {"rate": 0.05},
        "outcomePrices": ["0.62", "0.38"],
        "bestBid": 0.61, "bestAsk": 0.63,
    })
    assert kalshi is not None and poly is not None
    recorder.record_rows([kalshi, poly], snapshot_at=T0)


def test_panel_groups_todays_markets_with_latest_prices(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    data = read_stock_panel(store, T0)
    assert data["trading_day"] is True
    by_underlying = {m["underlying"]: m for m in data["markets"]}
    assert set(by_underlying) == {"SPX", "NVDA"}
    assert by_underlying["SPX"]["price"] == pytest.approx(0.42)
    assert by_underlying["NVDA"]["price"] == pytest.approx(0.62)
    assert data["calls"] == []


def test_embed_carries_proving_label_and_footer(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    embed = build_stock_embed(read_stock_panel(store, T0))
    assert "PROVING" in embed.title
    assert "not qualified" in embed.description
    assert "no orders are placed" in embed.footer.text
    text = "\n".join(f.value for f in embed.fields)
    assert "SPX" in text and "NVDA" in text


def test_panel_empty_store_renders_honest_state(tmp_path):
    store = _store(tmp_path)
    data = read_stock_panel(store, T0)
    assert data["markets"] == [] and data["calls"] == []
    embed = build_stock_embed(data)
    text = "\n".join(f.value for f in embed.fields)
    assert "No stock markets collected yet" in text


def test_panel_tolerates_missing_calls_tables(tmp_path):
    # Only Slice 1 tables exist (seeded); calls/grades reads must not
    # raise and the gate section simply stays absent or collecting.
    store = _store(tmp_path)
    _seed(store)
    data = read_stock_panel(store, T0)
    assert data["calls"] == []
    build_stock_embed(data)
