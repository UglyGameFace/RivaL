"""The Virginia watcher's OutboxChallenger must expose the full
recorder interface watch_window uses — a missing method crashed
the first live watcher build (fired_models), so the interface is
pinned here — and its signed lines must round-trip through the
bot-side receiver exactly once."""
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "services" / "virginia-watcher"))

import watcher_main

from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import (
    apply_signed_records,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000


def _record(outbox):
    outbox.record_call(
        slug="btc-updown-15m-1796184000", condition_id="0x" + "ab" * 32,
        resolution_source="chainlink", window_start=WS,
        issued_at=datetime.fromtimestamp(WS + 130, UTC),
        direction="Up", entry_price=0.345, mid_price=0.345,
        up_ask=0.35, down_ask=0.66, displacement=0.001,
        reference_price=100.0, spot_price=100.1,
        trigger_meta={"feed": "ws"}, model=BASE_VARIANT.model,
        asset="BTC", window_seconds=900)


def test_outbox_exposes_the_watch_window_interface(tmp_path):
    outbox = watcher_main.OutboxChallenger(tmp_path / "o.jsonl", "s")
    for name in ("already_fired", "fired_models", "record_call",
                 "record_rejection"):
        assert callable(getattr(outbox, name)), name
    assert outbox.fired_models("btc-updown-15m-1796184000") == set()
    _record(outbox)
    assert outbox.already_fired("btc-updown-15m-1796184000",
                                 BASE_VARIANT.model) is True
    assert outbox.fired_models("btc-updown-15m-1796184000") == {
        BASE_VARIANT.model}
    # A restarted watcher reloads its outbox: dedupe survives.
    reloaded = watcher_main.OutboxChallenger(tmp_path / "o.jsonl", "s")
    assert reloaded.fired_models("btc-updown-15m-1796184000") == {
        BASE_VARIANT.model}


def test_outbox_lines_round_trip_through_receiver(tmp_path):
    outbox = watcher_main.OutboxChallenger(tmp_path / "o.jsonl", "s3cr3t")
    _record(outbox)
    outbox.record_rejection(
        slug="eth-updown-5m-1796184000", window_start=WS,
        recorded_at=datetime.fromtimestamp(WS + 300, UTC),
        direction="Up", reject_reason="no_trigger: max |disp| 0.01%",
        mid_price=None, trigger_meta={"feed": "ws"},
        model=BASE_VARIANT.model)
    # The watcher's own no_trigger dedupe mirrors the challenger's.
    assert outbox.record_rejection(
        slug="eth-updown-5m-1796184000", window_start=WS,
        recorded_at=datetime.fromtimestamp(WS + 300, UTC),
        direction="Up", reject_reason="no_trigger: max |disp| 0.01%",
        mid_price=None, trigger_meta={"feed": "ws"},
        model=BASE_VARIANT.model) is False
    lines = (tmp_path / "o.jsonl").read_text().splitlines()
    assert len(lines) == 2
    store = SQLiteHotStore(tmp_path / "db.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    results = apply_signed_records(lines, challenger, secret="s3cr3t")
    assert [r["status"] for r in results] == ["inserted", "inserted"]
    assert challenger.summary()["calls"] == 1
    results = apply_signed_records(lines, challenger, secret="s3cr3t")
    assert [r["status"] for r in results] == ["duplicate", "duplicate"]
