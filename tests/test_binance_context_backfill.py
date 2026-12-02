"""Binance perp-context backfill (binance_context_backfill).

Pins the landing contract and the leak-safe row construction:
- mark/oracle are the close of the 5m bar ENDING at observed_at;
- funding is the last settled rate at or before observed_at, with the
  governing interval reported per asset-month;
- OI unit verification fails closed when sum_open_interest is not base;
- rows carry the backfill provenance and the live export row shape.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from parlay_bot.research import binance_context_backfill as bc
from parlay_bot.research.free_history import HistoryImportError

DAY = date(2026, 5, 1)
T0 = datetime(2026, 5, 1, tzinfo=UTC)


def _closes(start: datetime, values: list[float]) -> dict[datetime, float]:
    return {start + timedelta(minutes=5 * i): v for i, v in enumerate(values)}


def _inputs(n=6):
    mark = _closes(T0 - timedelta(minutes=5), [100.0 + i for i in range(n + 1)])
    index = _closes(T0 - timedelta(minutes=5), [99.0 + i for i in range(n + 1)])
    funding = [(T0, 8.0, 0.0001), (T0 + timedelta(hours=8), 8.0, 0.0002)]
    metrics = {T0 + timedelta(minutes=5 * i): (1000.0 + i, (1000.0 + i) * (100.0 + i))
               for i in range(n)}
    return mark, index, funding, {DAY: metrics}


def test_build_rows_uses_bar_close_ending_at_observed_at():
    mark, index, funding, by_day = _inputs()
    rows, stats = bc.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, metrics_by_day=by_day, source_ref="vision:BTC:2026-05:x")
    assert len(rows) == 6
    first = rows[0]
    # observed 00:00 takes the bar that OPENED at 23:55 the day before.
    assert first["observed_at"] == "2026-05-01T00:00:00+00:00"
    assert first["mark_price"] == 100.0
    assert first["oracle_price"] == 99.0
    assert first["funding_rate"] == 0.0001
    assert first["open_interest_base"] == 1000.0
    assert first["venue"] == "binance" and first["contract"] == "BTCUSDT"
    assert first["quote"] == "USDT"
    assert first["source"] == "binance_vision" and first["backfill"] is True
    assert stats["funding_interval_hours"] == [8.0]
    assert stats["oi_unit_checks"][0]["unit"] == "base"


def test_build_rows_funding_is_step_function_and_reports_mixed_intervals():
    mark, index, funding, by_day = _inputs()
    funding.append((T0 + timedelta(minutes=10), 4.0, 0.0007))
    funding.sort()
    rows, stats = bc.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, metrics_by_day=by_day, source_ref="r")
    assert rows[1]["funding_rate"] == 0.0001  # 00:05, before the 00:10 settlement
    assert rows[2]["funding_rate"] == 0.0007  # 00:10 settlement governs from 00:10
    assert stats["funding_interval_hours"] == [4.0, 8.0]


def test_build_rows_skips_timestamps_before_first_settlement():
    mark, index, funding, by_day = _inputs()
    funding = [(T0 + timedelta(minutes=15), 8.0, 0.0003)]
    rows, stats = bc.build_rows(
        asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
        funding=funding, metrics_by_day=by_day, source_ref="r")
    assert stats["skipped"]["no_funding_yet"] == 3
    assert rows[0]["observed_at"] == "2026-05-01T00:15:00+00:00"


def test_oi_unit_check_fails_closed_on_quote_denominated_series():
    mark, index, funding, by_day = _inputs()
    # OI values doubled (a both-sides style sum): value/price no longer agrees.
    bad = {day: {t: (oi * 2, val) for t, (oi, val) in m.items()}
           for day, m in by_day.items()}
    with pytest.raises(HistoryImportError):
        bc.build_rows(
            asset="BTC", month="2026-05", mark_closes=mark, index_closes=index,
            funding=funding, metrics_by_day=bad, source_ref="r")


def test_parse_funding_rejects_wrong_header():
    with pytest.raises(HistoryImportError):
        bc.parse_funding(b"time,rate\n0,0.1\n")


def test_parse_kline_closes_skips_header_and_reads_close():
    csv_bytes = (b"open_time,open,high,low,close,volume\n"
                 b"1777507200000,1,2,0.5,1.5,10\n")
    closes = bc.parse_kline_closes(csv_bytes)
    assert list(closes.values()) == [1.5]


def test_month_days_span():
    assert bc.month_days("2026-05")[0] == date(2026, 5, 1)
    assert bc.month_days("2026-05")[-1] == date(2026, 5, 31)
    assert len(bc.month_days("2026-11")) == 30
