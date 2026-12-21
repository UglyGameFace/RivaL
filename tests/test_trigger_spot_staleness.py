"""Spot staleness guards + shadow spot-source parity (2026-12-21).

The defect (reproduced on main a7ca6461 before this change): the
trigger's spot read had no freshness check on either path. On
2026-12-19 Coinbase answered 200 for ~35 minutes with candle data
frozen at the outage start and the trigger treated it as live;
the WS path's ticker likewise never expired, so a frozen price
with live heartbeats read as healthy. These tests feed the frozen
shapes and require rejection — and require healthy data to pass
with exactly the values the unguarded code produced.
"""
import asyncio
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    SPOT_CANDLE_MAX_AGE_S,
    PolymarketTriggerChallenger,
    StaleSpotData,
    TriggerSpotParityRecorder,
    spot_displacement,
    watch_window,
)
from parlay_bot.perpetuals.polymarket_trigger_ws import (
    SPOT_MAX_TICK_AGE_S,
    ClobBookState,
    FeedNotReady,
    SpotState,
    StaleSpot,
    build_poll_from_feed,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000  # a 15m window start (multiple of 900)
UP = "1" * 40
DOWN = "2" * 40


def _series(displacement, *, start=WS, end_minute):
    """A live endpoint's answer: one candle per minute from the
    window start through ``end_minute``, constant displacement."""
    close = 100.0 * (1 + displacement)
    return [[t, 99.0, 101.0, 100.0, close, 5.0]
            for t in range(start, end_minute + 1, 60)]


# ---- Candle path guard ----

def test_candle_guard_rejects_dec19_frozen_candles():
    # The feed froze at WS+600; the trigger polls at WS+2700 and
    # the newest candle is 35 minutes old. Unguarded code computed
    # a displacement from it.
    candles = _series(0.001, end_minute=WS + 600)
    with pytest.raises(StaleSpotData) as caught:
        spot_displacement(candles, WS, now_epoch=WS + 2700)
    assert caught.value.age_s == pytest.approx(2100.0)


def test_candle_guard_rejects_missing_window_start_candle():
    # Fresh tail, but no candle at the window start: the unguarded
    # code silently substituted the earliest candle's open as the
    # reference.
    candles = [[WS + 60, 99.0, 101.0, 100.05, 100.10, 5.0],
               [WS + 120, 99.0, 101.0, 100.05, 100.10, 5.0]]
    with pytest.raises(StaleSpotData):
        spot_displacement(candles, WS, now_epoch=WS + 120)


def test_candle_guard_accepts_healthy_data_with_legacy_values():
    candles = [
        [WS + 120, 99.0, 101.0, 100.2, 100.08, 5.0],
        [WS, 99.0, 101.0, 100.0, 100.05, 5.0],
        [WS + 60, 99.0, 101.0, 100.05, 100.02, 5.0],
    ]
    reference, spot_now, displacement, direction = spot_displacement(
        candles, WS, now_epoch=WS + 120)
    assert reference == 100.0
    assert spot_now == 100.08
    assert displacement == pytest.approx(0.0008)
    assert direction == "Up"
    # The bar's edge: a newest candle exactly at the bar is live;
    # one second past it is not.
    edge = _series(0.0, end_minute=WS + 600)
    spot_displacement(edge, WS, now_epoch=WS + 600 + SPOT_CANDLE_MAX_AGE_S)
    with pytest.raises(StaleSpotData):
        spot_displacement(edge, WS,
                          now_epoch=WS + 601 + SPOT_CANDLE_MAX_AGE_S)


# ---- WS ticker path guard ----

class _Feed:
    def __init__(self):
        self.spot_state = SpotState("BTC-USD")
        self.clob_state = ClobBookState([UP, DOWN])
        self.clob_state.handle_message(
            {"event_type": "book", "asset_id": UP,
             "bids": [{"price": "0.33", "size": "10"}],
             "asks": [{"price": "0.34", "size": "500"}],
             "timestamp": str((WS + 130) * 1000)}, recv_mono=100.0)


def test_ws_guard_rejects_frozen_ticker_despite_heartbeats():
    feed = _Feed()
    feed.spot_state.handle_message(
        {"type": "ticker", "product_id": "BTC-USD", "price": "100.10"},
        recv_mono=100.0)
    # An hour of heartbeats: stream liveness, no price. The
    # unguarded code built polls from the frozen tick forever.
    for i in range(360):
        feed.spot_state.handle_message(
            {"type": "heartbeat"}, recv_mono=100.0 + i * 10)
    assert feed.spot_state.tick_age_s(4600.0) == pytest.approx(4500.0)
    with pytest.raises(StaleSpot) as caught:
        build_poll_from_feed(feed, up_token_id=UP, down_token_id=DOWN,
                             reference=100.0, now_epoch=WS + 130,
                             now_mono=100.0 + SPOT_MAX_TICK_AGE_S + 1.0)
    assert caught.value.age_s == pytest.approx(SPOT_MAX_TICK_AGE_S + 1.0)
    assert isinstance(caught.value, FeedNotReady)


def test_ws_guard_accepts_fresh_ticker():
    feed = _Feed()
    feed.spot_state.handle_message(
        {"type": "ticker", "product_id": "BTC-USD", "price": "100.10"},
        recv_mono=100.0)
    poll = build_poll_from_feed(
        feed, up_token_id=UP, down_token_id=DOWN, reference=100.0,
        now_epoch=WS + 130, now_mono=100.0 + SPOT_MAX_TICK_AGE_S)
    assert poll["displacement"] == pytest.approx(0.001)


# ---- Watch-level integration ----

class _Clock:
    def __init__(self, start):
        self.t = float(start)

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += max(0.0, seconds) + 0.05


def _challenger(tmp_path, name="guard.sqlite"):
    store = SQLiteHotStore(tmp_path / name)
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
    return store, challenger


def _book_fetch(clock, mid=0.345):
    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": "500"}],
                 "bids": [{"price": "0.33", "size": "10"}]}, mid)

    async def fetch_recheck(token_id):
        return mid

    return fetch_book, fetch_recheck


def test_watch_window_never_fires_on_frozen_candles(tmp_path):
    # The window opens after the feed has already been frozen for
    # minutes: every poll's newest candle is far past the bar.
    # Unguarded code fired on the first poll.
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 400)
    frozen = _series(0.001, end_minute=WS + 120)

    async def fetch_spot():
        return frozen

    fetch_book, fetch_recheck = _book_fetch(clock)
    result = asyncio.run(watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        variants=(BASE_VARIANT,),
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep))
    assert result["outcome"] == "error"
    assert challenger.summary()["calls"] == 0


class _FrozenTickerFeed:
    """Streams up, books live, one ticker ever — the Dec 19 WS
    shape. wait_for_change advances the shared clock."""

    def __init__(self, clock):
        self._clock = clock
        self.clob_state = ClobBookState([UP, DOWN])
        self.spot_state = SpotState("BTC-USD")
        self.spot_state.handle_message(
            {"type": "ticker", "product_id": "BTC-USD",
             "price": "100.0"}, recv_mono=clock.t)
        for token in (UP, DOWN):
            self.clob_state.handle_message(
                {"event_type": "book", "asset_id": token,
                 "bids": [{"price": "0.33", "size": "10"}],
                 "asks": [{"price": "0.34", "size": "500"}],
                 "timestamp": str(int(clock.t * 1000))},
                recv_mono=clock.t)
        self.stopped = False

    def versions(self):
        return (self.clob_state.events, self.spot_state.ticks)

    def health(self, now_mono):
        return {"clob": (True, 0.0, 0.1), "spot": (True, 0.0, 0.1)}

    async def wait_for_change(self, timeout_s):
        self._clock.t += timeout_s
        return True

    async def stop(self):
        self.stopped = True


def test_watch_window_falls_back_to_rest_when_ticker_freezes(tmp_path):
    # The frozen WS price never moves (displacement 0 — the WS path
    # could never fire even unguarded), while live REST candles
    # carry a real move. Once the tick is past the fallback bar the
    # window must switch rulers to the guarded REST path and fire
    # there. Unguarded code stayed on WS and recorded no_trigger.
    _, challenger = _challenger(tmp_path, "guard-ws.sqlite")
    clock = _Clock(WS + 130)
    feed = _FrozenTickerFeed(clock)

    async def fetch_spot():
        return _series(0.001, end_minute=int(clock.t) // 60 * 60)

    fetch_book, fetch_recheck = _book_fetch(clock)

    async def feed_factory():
        return feed

    result = asyncio.run(watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        variants=(BASE_VARIANT,), feed_factory=feed_factory,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep, mono_fn=clock.now))
    assert result["outcome"] == "fired"
    assert result["feed"] == "rest-fallback"
    assert "stale" in result["feed_stats"]["fallback_reason"]
    assert challenger.summary()["calls"] == 1


# ---- Shadow spot-source parity ----

def _live_watch(tmp_path, clock, *, spot_shadow, recorder, name):
    _, challenger = _challenger(tmp_path, name)

    async def fetch_spot():
        return _series(0.001, end_minute=int(clock.t) // 60 * 60)

    fetch_book, fetch_recheck = _book_fetch(clock)
    result = asyncio.run(watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        variants=(BASE_VARIANT,), spot_shadow=spot_shadow,
        spot_parity_recorder=recorder,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep))
    return result, challenger


def test_spot_parity_row_written_with_fire_point_gap(tmp_path):
    store, _ = _challenger(tmp_path, "parity-store.sqlite")
    recorder = TriggerSpotParityRecorder(store)
    clock = _Clock(WS + 130)

    async def spot_shadow():
        # The composite sits 2bp above Coinbase on both legs; the
        # venue set rides along as the optional 4th element.
        return (100.0, 100.12, 2.0, "bitstamp,coinbase,gemini")

    result, _challenger_used = _live_watch(
        tmp_path, clock, spot_shadow=spot_shadow, recorder=recorder,
        name="parity-watch.sqlite")
    assert result["outcome"] == "fired"
    summary = recorder.summary()
    assert summary["windows"] == 1
    assert summary["windows_with_shadow"] == 1
    assert summary["shadow_availability"] == 1.0
    assert summary["fire_points_compared"] == 1
    # Shadow displacement 0.12% vs Coinbase 0.10%: |diff| = 2bp.
    assert summary["fire_abs_diff_bp_mean"] == pytest.approx(2.0)
    assert summary["fire_direction_agreement"] == 1.0
    assert summary["coinbase_in_shadow_share"] == 1.0
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_poly_trigger_spot_parity").fetchone()
    assert row["base_outcome"] == "fired"
    assert row["samples"] >= 1 and row["floor_hits"] >= 1
    assert row["shadow_venues"] == "bitstamp,coinbase,gemini"


def test_spot_parity_row_records_shadow_abstention(tmp_path):
    store, _ = _challenger(tmp_path, "parity-store2.sqlite")
    recorder = TriggerSpotParityRecorder(store)
    clock = _Clock(WS + 130)

    async def spot_shadow():
        return None  # the composite abstains all window

    result, _ = _live_watch(
        tmp_path, clock, spot_shadow=spot_shadow, recorder=recorder,
        name="parity-watch2.sqlite")
    # Issuance is untouched by the shadow's absence.
    assert result["outcome"] == "fired"
    summary = recorder.summary()
    assert summary["windows"] == 1
    assert summary["windows_with_shadow"] == 0
    assert summary["fire_points_compared"] == 0


def test_spot_parity_retention_prunes_old_rows(tmp_path):
    store, _ = _challenger(tmp_path, "parity-store3.sqlite")
    recorder = TriggerSpotParityRecorder(store)
    recorder.initialize()
    old_start = int(datetime.now(UTC).timestamp()) - 31 * 86400
    sample = {"elapsed_s": 200, "cb_reference": 100.0,
              "cb_spot": 100.1, "cb_disp": 0.001,
              "sh_reference": 100.0, "sh_spot": 100.1,
              "sh_disp": 0.001, "sh_age_s": 1.0}
    assert recorder.record(
        slug="old-window", asset="BTC", horizon=15,
        window_start=old_start,
        recorded_at=datetime.fromtimestamp(old_start + 900, UTC),
        feed="ws", base_outcome="fired",
        base_fire_at=datetime.fromtimestamp(old_start + 300, UTC),
        samples=5, floor_hits=1, first_hit_elapsed_s=200,
        early=sample, fire=sample, fire_sample_seen=True,
        end=sample) is True
    # A fresh recorder's initialize prunes past the retention line.
    fresh = TriggerSpotParityRecorder(store)
    fresh.initialize()
    assert fresh.summary()["windows"] == 0
