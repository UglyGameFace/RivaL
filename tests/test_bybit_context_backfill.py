"""Bybit perp-context backfill (bybit_context_backfill).

Pins the landing contract and the leak-safe row construction:
- mark/oracle are the close of the 5m bar ENDING at observed_at;
- funding is the last settled rate at or before observed_at;
- open interest stores singleOpenInterest ONLY, with a fail-closed
  assertion that headline openInterest is exactly 2.000x single;
- rows carry the backfill provenance and the live export row shape.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from parlay_bot.research import bybit_context_backfill as bb
from parlay_bot.research.free_history import HistoryImportError

T0 = datetime(2026, 5, 1, tzinfo=UTC)


def _closes(start: datetime, values: list[float]) -> dict[datetime, float]:
    return {start + timedelta(minutes=5 * i): v for i, v in enumerate(values)}


def _inputs(n=6):
    mark = _closes(T0 - timedelta(minutes=5), [100.0 + i for i in range(n + 1)])
    index = _closes(T0 - timedelta(minutes=5), [99.0 + i for i in range(n + 1)])
    funding = [(T0, 0.0001), (T0 + timedelta(hours=8), 0.0002)]
    # headline is the both-sides sum: exactly 2.000x single.
    oi = {T0 + timedelta(minutes=5 * i): (2000.0 + 2 * i, 1000.0 + i)
          for i in range(n)}
    return mark, index, funding, oi


def test_build_rows_uses_bar_close_ending_at_observed_at_and_single_oi():
    mark, index, funding, oi = _inputs()
    rows, stats = bb.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, oi_by_time=oi, source_ref="bybit_v5:BTC:2026-05:x")
    assert len(rows) == 6
    first = rows[0]
    assert first["observed_at"] == "2026-05-01T00:00:00+00:00"
    assert first["mark_price"] == 100.0
    assert first["oracle_price"] == 99.0
    assert first["funding_rate"] == 0.0001
    # singleOpenInterest (1000), NOT the headline both-sides sum (2000).
    assert first["open_interest_base"] == 1000.0
    assert first["venue"] == "bybit" and first["contract"] == "BTCUSDT"
    assert first["quote"] == "USDT"
    assert first["source"] == "bybit_v5" and first["backfill"] is True
    assert stats["oi_unit_check"]["median_headline_over_single"] == 2.0
    assert stats["oi_unit_check"]["stored_field"] == "singleOpenInterest"


def test_build_rows_funding_is_step_function():
    mark, index, funding, oi = _inputs()
    funding.append((T0 + timedelta(minutes=10), 0.0007))
    funding.sort()
    rows, _stats = bb.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, oi_by_time=oi, source_ref="r")
    assert rows[1]["funding_rate"] == 0.0001
    assert rows[2]["funding_rate"] == 0.0007


def test_build_rows_skips_timestamps_before_first_settlement():
    mark, index, _funding, oi = _inputs()
    funding = [(T0 + timedelta(minutes=15), 0.0003)]
    rows, stats = bb.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, oi_by_time=oi, source_ref="r")
    assert stats["skipped"]["no_funding_yet"] == 3
    assert rows[0]["observed_at"] == "2026-05-01T00:15:00+00:00"


def test_oi_assertion_fails_closed_when_headline_is_not_double_single():
    mark, index, funding, oi = _inputs()
    bad = {t: (single, single) for t, (_h, single) in oi.items()}  # ratio 1.0
    with pytest.raises(HistoryImportError):
        bb.build_rows(
            asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
            funding=funding, oi_by_time=bad, source_ref="r")


def test_parse_oi_fails_closed_without_single_field():
    payload = {"retCode": 0, "result": {"list": [
        {"symbol": "BTCUSDT", "openInterest": "2000",
         "timestamp": "1777507200000"}]}}
    with pytest.raises(HistoryImportError):
        bb.parse_oi(payload)


def test_parse_oi_reads_both_fields():
    payload = {"retCode": 0, "result": {"list": [
        {"symbol": "BTCUSDT", "openInterest": "2000.5",
         "singleOpenInterest": "1000.25", "timestamp": "1777507200000"}]}}
    parsed = bb.parse_oi(payload)
    assert list(parsed.values()) == [(2000.5, 1000.25)]


def test_parse_kline_closes_rejects_nonzero_retcode():
    with pytest.raises(HistoryImportError):
        bb.parse_kline_closes({"retCode": 403, "result": {"list": []}})


def test_parse_kline_closes_reads_close():
    payload = {"retCode": 0, "result": {"list": [
        ["1777507200000", "1", "2", "0.5", "1.5", "0", "0"]]}}
    closes = bb.parse_kline_closes(payload)
    assert list(closes.values()) == [1.5]


def test_expected_grid_and_month_days():
    assert bb.EXPECTED_GRID_PER_ASSET == 214 * 288
    assert bb.month_days("2026-05")[0] == date(2026, 5, 1)
    assert len(bb.month_days("2026-11")) == 30
    total_days = sum(len(bb.month_days(m)) for m in bb.MONTHS)
    assert total_days == 214
