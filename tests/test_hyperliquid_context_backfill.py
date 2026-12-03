"""Hyperliquid perp-context backfill (hyperliquid_context_backfill).

Pins the landing contract:
- only the main perp (market "<COIN>-PERP", empty dex) qualifies, and
  the hourly grid must be complete per asset-month or it fails closed;
- dataset mark/oracle nulls land as JSON nulls -- never filled, never
  dropped -- while a null open interest fails closed;
- funding is the last settled fundingHistory rate at or before
  observed_at, with venue timestamps floored to their governing hour;
- rows carry the backfill provenance and the live export row shape;
- the span ends 2026-07-31: the dataset has no later file, and the
  withdrawn Aug--Oct 2026 span is never interpolated.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.research import hyperliquid_context_backfill as hl
from parlay_bot.research.free_history import HistoryImportError

T0 = datetime(2026, 6, 1, tzinfo=UTC)  # June: 720 hours, no nulls measured


def _records(hours=720, *, null_hours=()):
    records = []
    for asset in hl.ASSETS:
        for i in range(hours):
            when = T0 + timedelta(hours=i)
            price = None if i in null_hours else 100.0 + i
            records.append({
                "timestamp": when, "market": f"{asset}-PERP", "coin": asset,
                "dex": "", "mark_price": price, "oracle_price": price,
                "open_interest": 1000.0 + i, "open_interest_usd": 1.0})
    return records


def _funding(hours=720, rate=0.0001):
    return [(T0 + timedelta(hours=i), rate) for i in range(hours)]


def test_parse_dataset_rows_complete_grid_and_nulls_kept():
    parsed = hl.parse_dataset_rows(_records(null_hours=(3,)), month="2026-06")
    assert len(parsed["BTC"]) == 720
    mark, oracle, oi = parsed["BTC"][T0 + timedelta(hours=3)]
    assert mark is None and oracle is None and oi == 1003.0


def test_parse_dataset_rows_rejects_incomplete_grid():
    records = _records()
    del records[0]
    with pytest.raises(HistoryImportError):
        hl.parse_dataset_rows(records, month="2026-06")


def test_parse_dataset_rows_rejects_null_open_interest():
    records = _records()
    records[5]["open_interest"] = None
    with pytest.raises(HistoryImportError):
        hl.parse_dataset_rows(records, month="2026-06")


def test_parse_dataset_rows_ignores_other_coins_and_dex_markets():
    records = _records()
    records.append({"timestamp": T0, "market": "HYPE-PERP", "coin": "HYPE",
                    "dex": "", "mark_price": 1.0, "oracle_price": 1.0,
                    "open_interest": 5.0})
    records.append({"timestamp": T0, "market": "BTC-PERP", "coin": "BTC",
                    "dex": "xyz", "mark_price": 1.0, "oracle_price": 1.0,
                    "open_interest": 5.0})
    parsed = hl.parse_dataset_rows(records, month="2026-06")
    assert parsed["BTC"][T0][0] == 100.0  # the main-perp row, not the dex row


def test_parse_funding_history_floors_venue_timestamps_to_the_hour():
    start, end = hl.month_bounds("2026-06")
    page = json.dumps([
        {"coin": "BTC", "fundingRate": "0.0001", "premium": "-0.001",
         "time": int(T0.timestamp() * 1000) + 45},
        {"coin": "BTC", "fundingRate": "-0.0002", "premium": "-0.001",
         "time": int((T0 + timedelta(hours=1)).timestamp() * 1000) + 3},
    ]).encode()
    events = hl.parse_funding_history(page, asset="BTC", start=start, end=end)
    assert events == [(T0, 0.0001), (T0 + timedelta(hours=1), -0.0002)]


def test_parse_funding_history_rejects_wrong_coin_and_duplicates():
    start, end = hl.month_bounds("2026-06")
    stamp = int(T0.timestamp() * 1000)
    wrong = json.dumps([{"coin": "ETH", "fundingRate": "0.1", "time": stamp}]).encode()
    with pytest.raises(HistoryImportError):
        hl.parse_funding_history(wrong, asset="BTC", start=start, end=end)
    dup = json.dumps([
        {"coin": "BTC", "fundingRate": "0.0001", "time": stamp + 10},
        {"coin": "BTC", "fundingRate": "0.0002", "time": stamp + 900},
    ]).encode()
    with pytest.raises(HistoryImportError):
        hl.parse_funding_history(dup, asset="BTC", start=start, end=end)


def test_build_rows_joins_last_settled_funding_and_keeps_nulls():
    dataset = hl.parse_dataset_rows(_records(null_hours=(3,)), month="2026-06")
    funding = _funding()
    funding[5] = (T0 + timedelta(hours=5), 0.0007)
    rows, stats = hl.build_rows(
        asset="BTC", month="2026-06", dataset=dataset["BTC"], funding=funding,
        source_ref="ironflow:BTC:2026-06:shaX+fundingHistory")
    assert len(rows) == 720
    assert rows[4]["funding_rate"] == 0.0001
    assert rows[5]["funding_rate"] == 0.0007  # settlement governs from its hour
    null_row = rows[3]
    assert null_row["mark_price"] is None and null_row["oracle_price"] is None
    assert null_row["open_interest_base"] == 1003.0
    first = rows[0]
    assert first["venue"] == "hyperliquid" and first["contract"] == "BTC"
    assert first["quote"] == "USDC"
    assert first["observed_at"] == "2026-06-01T00:00:00+00:00"
    assert first["source"] == hl.SOURCE and first["backfill"] is True
    assert stats["dataset_rows"] == 720 and stats["funding_rows"] == 720
    assert stats["null_mark_price"] == 1 and stats["null_oracle_price"] == 1


def test_build_rows_skips_hours_before_first_settlement():
    dataset = hl.parse_dataset_rows(_records(), month="2026-06")
    rows, stats = hl.build_rows(
        asset="BTC", month="2026-06", dataset=dataset["BTC"],
        funding=_funding()[2:], source_ref="r")
    assert stats["skipped"]["no_funding_yet"] == 2
    assert rows[0]["observed_at"] == "2026-06-01T02:00:00+00:00"


def test_span_is_may_through_july_2026_only():
    assert hl.SPAN_START.isoformat() == "2026-05-01"
    assert hl.SPAN_END.isoformat() == "2026-07-31"
    assert hl.MONTHS == ("2026-05", "2026-06", "2026-07")
    assert set(hl.EXPECTED_SHA256) == set(hl.MONTHS)
