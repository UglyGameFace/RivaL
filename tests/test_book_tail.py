"""Tail book recording for Polymarket 15m windows, through close.

The recording is fail-closed like the convergence collector it
reuses: stale or post-close books never become rows, and the
simulator's union (attach_tail_windows) never invents a strike,
settlement or tick -- a tail-era window missing any of them is
seeded with the gap visible, for the call builder to exclude.
"""
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.book_tail import (
    BookTailQuotes,
    attach_tail_windows,
    tail_rows,
)
from parlay_bot.storage.hot import SQLiteHotStore

OPEN = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=15)
SLUG = "btc-updown-15m-1797000000"


def _book(stamp: datetime):
    return {
        "timestamp": str(int(stamp.timestamp() * 1000)),
        "bids": [{"price": "0.50", "size": "3"}, {"price": "0.52", "size": "9"}],
        "asks": [{"price": "0.55", "size": "4"}, {"price": "0.53", "size": "8"},
                 {"price": "0.60", "size": "50"}],
    }


def _record(tail: BookTailQuotes, at: datetime, *, slug: str = SLUG) -> bool:
    return tail.record_polymarket(
        asset="BTC", slug=slug, window_open=OPEN, window_close=CLOSE,
        fee_rate=0.05, book=_book(at - timedelta(seconds=2)),
        received_at=at)


def test_record_roundtrip_and_dedupe(tmp_path):
    tail = BookTailQuotes(SQLiteHotStore(tmp_path / "tail.sqlite"))
    at = OPEN + timedelta(seconds=845)
    assert _record(tail, at) is True
    # Same book again: the (contract, source_at) key dedupes.
    assert _record(tail, at) is False
    rows = tail.snapshots(contract_id=SLUG)
    assert len(rows) == 1
    row = rows[0]
    assert row["venue"] == "polymarket"
    assert row["best_ask"] == pytest.approx(0.53)
    assert row["avg_bid"] == pytest.approx((9 * 0.52 + 1 * 0.50) / 10)
    assert row["fee_rate"] == pytest.approx(0.05)


def test_record_rejects_post_close_source(tmp_path):
    tail = BookTailQuotes(SQLiteHotStore(tmp_path / "tail.sqlite"))
    after = CLOSE + timedelta(seconds=10)
    assert _record(tail, after) is False
    assert tail.snapshots(contract_id=SLUG) == []


def test_record_drops_stale_book(tmp_path):
    tail = BookTailQuotes(SQLiteHotStore(tmp_path / "tail.sqlite"))
    at = OPEN + timedelta(seconds=845)
    stale = _book(at - timedelta(seconds=120))
    assert tail.record_polymarket(
        asset="BTC", slug=SLUG, window_open=OPEN, window_close=CLOSE,
        fee_rate=0.05, book=stale, received_at=at) is False
    assert tail.snapshots(contract_id=SLUG) == []


def test_due_throttles_per_contract(tmp_path):
    tail = BookTailQuotes(SQLiteHotStore(tmp_path / "tail.sqlite"))
    now = OPEN + timedelta(seconds=700)
    assert tail.due(SLUG, now, cooldown_seconds=30) is True
    assert tail.due(SLUG, now + timedelta(seconds=10),
                    cooldown_seconds=30) is False
    assert tail.due(SLUG, now + timedelta(seconds=31),
                    cooldown_seconds=30) is True
    assert tail.due("eth-updown-15m-1", now + timedelta(seconds=10),
                    cooldown_seconds=30) is True


def _seed_aux(store) -> None:
    with store.connect() as conn:
        conn.executescript("""
        CREATE TABLE rival_convergence_reference_levels (
            venue TEXT, asset TEXT, contract_id TEXT, window_open TEXT,
            window_close TEXT, reference_level DOUBLE PRECISION,
            resolved_at TEXT);
        CREATE TABLE rival_polymarket_ai_outcomes (
            slug TEXT, direction TEXT);
        CREATE TABLE rival_settlement_index_ticks (
            venue TEXT, asset TEXT, source_at TEXT, value DOUBLE PRECISION);
        """)
        conn.execute(
            "INSERT INTO rival_convergence_reference_levels VALUES"
            " ('polymarket','BTC',?,?,?,?,?)",
            (SLUG, OPEN.isoformat(), CLOSE.isoformat(), 100000.0,
             CLOSE.isoformat()))
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes VALUES (?, 'UP')",
            (SLUG,))
        stamp = OPEN - timedelta(seconds=60)
        while stamp <= CLOSE:
            conn.execute(
                "INSERT INTO rival_settlement_index_ticks VALUES"
                " ('polymarket','BTC',?,?)",
                (stamp.isoformat(), 100100.0))
            stamp += timedelta(seconds=60)


def test_attach_merges_and_seeds(tmp_path):
    store = SQLiteHotStore(tmp_path / "tail.sqlite")
    tail = BookTailQuotes(store)
    assert _record(tail, OPEN + timedelta(seconds=845)) is True
    assert _record(tail, OPEN + timedelta(seconds=875)) is True
    _seed_aux(store)

    existing = {
        "venue": "polymarket", "asset": "BTC", "contract_id": "other",
        "window_open": OPEN, "window_close": CLOSE, "strike": 1.0,
        "settlement": 1, "snapshots": [], "index_ticks": [],
        "recording_days": 0, "recording_first_full_start": None,
        "recording_last_tick": None,
    }
    windows = [existing]
    stats = attach_tail_windows(store, windows)
    assert stats == {"tail_rows": 2, "merged_windows": 0,
                     "seeded_windows": 1}
    seeded = windows[-1]
    assert seeded["contract_id"] == SLUG
    assert seeded["strike"] == pytest.approx(100000.0)
    assert seeded["settlement"] == 1
    assert len(seeded["snapshots"]) == 2
    assert len(seeded["index_ticks"]) > 0
    assert tail_rows(store)[0]["contract_id"] == SLUG


def test_attach_merges_into_existing_window(tmp_path):
    store = SQLiteHotStore(tmp_path / "tail.sqlite")
    tail = BookTailQuotes(store)
    assert _record(tail, OPEN + timedelta(seconds=875)) is True
    window = {
        "venue": "polymarket", "asset": "BTC", "contract_id": SLUG,
        "window_open": OPEN, "window_close": CLOSE, "strike": 1.0,
        "settlement": 1,
        "snapshots": [{"source_at": (OPEN + timedelta(seconds=805)).isoformat(),
                       "avg_bid": 0.5, "avg_ask": 0.51, "fee_rate": 0.05}],
        "index_ticks": [], "recording_days": 0,
        "recording_first_full_start": None, "recording_last_tick": None,
    }
    stats = attach_tail_windows(store, [window])
    assert stats["merged_windows"] == 1 and stats["seeded_windows"] == 0
    offsets = [
        (datetime.fromisoformat(str(s["source_at"])) - OPEN).total_seconds()
        for s in window["snapshots"]]
    assert offsets == [805.0, 873.0]
