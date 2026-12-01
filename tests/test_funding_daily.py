"""Daily track proof (FACTORY-SPEC step 7).

Label builder on fixture contexts: no lookahead (funding known only at
the decision stamp), purge respected at split boundaries; the sweep
readiness gate reports the skip reason while context history is short;
the perp-context retention fold lands and is idempotent.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.market_store import PerpetualMarketStore, context_history, fold_contexts
from parlay_bot.research import funding_daily
from parlay_bot.research.drive_source_census import perp_context_history_section
from parlay_bot.storage.hot import SQLiteHotStore


def _contexts(days=10, *, start=datetime(2026, 11, 1, tzinfo=UTC)):
    rows = []
    for d in range(days):
        for asset, fund in (("BTC", 0.0001), ("ETH", 0.0004),
                            ("SOL", -0.0002), ("XRP", 0.0)):
            rows.append({
                "venue": "bitget", "contract": f"{asset}USDT", "quote": "USDT",
                "observed_at": (start + timedelta(days=d, hours=23)).isoformat(),
                "mark_price": 101.0, "oracle_price": 100.0,
                "funding_rate": fund, "open_interest_base": 10.0})
    return rows


def _closes(days=10, *, start=datetime(2026, 11, 1, tzinfo=UTC)):
    closes = {}
    for asset, drift in (("BTC", 0.001), ("ETH", 0.004), ("SOL", -0.003), ("XRP", 0.0)):
        price, series = 100.0, {}
        for d in range(days + 1):
            day = (start + timedelta(days=d)).date().isoformat()
            series[day] = price
            price *= (1 + drift)
        closes[asset] = series
    return closes


def test_daily_rows_are_point_in_time_and_labeled():
    rows = funding_daily.build_daily_rows(_contexts(), _closes())
    assert rows, "fixture should produce labeled rows"
    # The context observed at 23:00 on day D is NOT knowable at day D's
    # 00:00 stamp: day D's features carry the previous day's observation.
    first_day = min(r["day"] for r in rows)
    day_rows = [r for r in rows if r["day"] == first_day]
    assert all(r["context_observed_at"] < f"{first_day}T23" for r in day_rows)
    # ETH drifts up fastest every day, so it is above the median daily.
    eth = [r for r in rows if r["asset"] == "ETH"]
    assert all(r["label_up"] == 1 for r in eth)
    assert all(r["funding"] == pytest.approx(0.0004) for r in eth)


def test_split_purges_boundary_day():
    rows = funding_daily.build_daily_rows(_contexts(), _closes())
    parts = funding_daily.split_rows(rows, train_end="2026-11-05", test_start="2026-11-06")
    assert all(r["day"] < "2026-11-05" for r in parts["train"])
    assert all(r["day"] >= "2026-11-06" for r in parts["test"])
    assert {r["day"] for r in parts["purged"]} == {"2026-11-05"}


def test_ranking_evaluation_shape():
    rows = funding_daily.build_daily_rows(_contexts(), _closes())
    result = funding_daily.evaluate_ranking(rows, feature="basis")
    assert result["days"] > 0
    assert result["funding_extreme_threshold"] is not None


def test_readiness_gate_reports_skip_reason():
    history = {"venues": {"bitget": {"days": 3}}, "venues_with_28_days": 0, "max_days": 3}
    verdict = funding_daily.context_readiness(history)
    assert verdict["ready"] is False
    assert verdict["reason"] == "daily_track: insufficient_context_history"
    section = perp_context_history_section(history)
    assert section["daily_track_ready"] is False
    ready = funding_daily.context_readiness(
        {"venues": {}, "venues_with_28_days": 3, "max_days": 40})
    assert ready["ready"] is True and ready["reason"] is None
    unmeasured = perp_context_history_section(None)
    assert unmeasured["measured"] is False


def test_context_retention_fold(tmp_path):
    store = SQLiteHotStore(tmp_path / "ctx.sqlite")
    try:
        market = PerpetualMarketStore(store)
        market.initialize()
        with store.connect() as conn:
            for stamp in ("2026-09-01T00:15:00+00:00", "2026-09-01T00:45:00+00:00",
                          "2026-11-30T00:15:00+00:00"):
                conn.execute(
                    "INSERT INTO perp_market_contexts VALUES (?,?,?,?,?,?,?,?)",
                    ("bitget", "BTCUSDT", "USDT", stamp,
                     100.5, 100.0, 0.0001, 50.0))
        result = fold_contexts(store, raw_days=35, now=datetime(2026, 12, 1, tzinfo=UTC))
        assert result["deleted_raw_rows"] == 2 and result["folded_hours"] == 1
        again = fold_contexts(store, raw_days=35, now=datetime(2026, 12, 1, tzinfo=UTC))
        assert again["deleted_raw_rows"] == 0
        history = context_history(store)
        assert history["venues"]["bitget"]["days"] == 1  # only the recent raw row remains
        with store.connect() as conn:
            folded = conn.execute(
                "SELECT samples FROM perp_market_contexts_hourly").fetchall()
        assert [r["samples"] for r in folded] == [2]
    finally:
        store.close()
