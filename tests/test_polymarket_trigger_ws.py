"""Slice S3 — websocket speed path: the feed state machines are the
Desk's (book snapshots + price_change deltas, ticker spot, stream
health), the watcher evaluates on events with REST fallback after
>15s of stream silence, rows are stamped with the producing feed,
and a REST shadow evaluation writes one parity row per variant."""
import asyncio
import json
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    REST_SHADOW_ENV,
    WS_EVAL_MIN_INTERVAL_S,
    PolymarketTriggerChallenger,
    rest_shadow_enabled,
    watch_window,
)
from parlay_bot.perpetuals.polymarket_trigger_ws import (
    ClobBookState,
    FeedNotReady,
    SpotState,
    TriggerFeed,
    TriggerParityRecorder,
    build_poll_from_feed,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000
UP = "1" * 40
DOWN = "2" * 40


def _book_msg(token, *, ask="0.34", bid="0.33", size="500", ts_ms=None):
    return {"event_type": "book", "asset_id": token,
            "bids": [{"price": bid, "size": "10"}],
            "asks": [{"price": ask, "size": size}],
            "timestamp": str(ts_ms if ts_ms is not None
                             else (WS + 130) * 1000)}


def test_clob_book_state_snapshots_and_deltas():
    state = ClobBookState([UP, DOWN])
    state.handle_message(_book_msg(UP), recv_mono=10.0)
    snap = state.snapshot(UP)
    assert snap["best_ask"] == 0.34 and snap["best_bid"] == 0.33
    assert snap["ask_depth"] == 500.0 and snap["book_events"] == 1
    # A price_change updates the level; size 0 removes it.
    state.handle_message(
        {"event_type": "price_change", "timestamp": str((WS + 131) * 1000),
         "price_changes": [{"asset_id": UP, "price": "0.34", "size": "50",
                            "side": "SELL"},
                           {"asset_id": UP, "price": "0.36", "size": "70",
                            "side": "SELL"}]}, recv_mono=11.0)
    snap = state.snapshot(UP)
    assert snap["ask_depth"] == 120.0 and snap["best_ask"] == 0.34
    state.handle_message(
        {"event_type": "price_change", "timestamp": str((WS + 132) * 1000),
         "price_changes": [{"asset_id": UP, "price": "0.34", "size": "0",
                            "side": "SELL"}]}, recv_mono=12.0)
    assert state.snapshot(UP)["best_ask"] == 0.36
    # The initial dump may arrive as a list; unknown tokens are ignored.
    state.handle_message([_book_msg(DOWN), _book_msg("9" * 40)],
                         recv_mono=13.0)
    assert state.snapshot(DOWN)["book_events"] == 1
    # best_bid_ask is only a fallback when a side has no levels.
    empty = ClobBookState([UP])
    empty.handle_message(
        {"event_type": "best_bid_ask", "asset_id": UP,
         "best_bid": "0.40", "best_ask": "0.42"}, recv_mono=1.0)
    snap = empty.snapshot(UP)
    assert snap["best_bid"] == 0.40 and snap["best_ask"] == 0.42
    assert snap["ask_depth"] == 0.0


def test_clob_book_state_reports_only_book_changes():
    """CPU coalescing: liveness-only CLOB messages (trade prints,
    events for unwatched tokens) count for health but must not
    report a book change — the feed bumps its version and wakes the
    watcher only on a reported change, and the watcher evaluates at
    most once per WS_EVAL_MIN_INTERVAL_S regardless."""
    state = ClobBookState([UP, DOWN])
    assert state.handle_message(_book_msg(UP), recv_mono=10.0) is True
    assert state.handle_message(
        {"event_type": "last_trade_price", "asset_id": UP,
         "price": "0.34", "timestamp": str((WS + 131) * 1000)},
        recv_mono=11.0) is False
    assert state.handle_message(_book_msg("9" * 40), recv_mono=12.0) \
        is False
    assert state.handle_message(
        {"event_type": "price_change", "timestamp": str((WS + 132) * 1000),
         "price_changes": [{"asset_id": "9" * 40, "price": "0.5",
                            "size": "5", "side": "BUY"}]},
        recv_mono=13.0) is False
    assert state.handle_message(
        {"event_type": "price_change", "timestamp": str((WS + 133) * 1000),
         "price_changes": [{"asset_id": UP, "price": "0.35",
                            "size": "5", "side": "SELL"}]},
        recv_mono=14.0) is True
    # A list reports True when any item changed the book.
    assert state.handle_message(
        [{"event_type": "last_trade_price", "asset_id": UP,
          "price": "0.35", "timestamp": str((WS + 134) * 1000)},
         _book_msg(DOWN)], recv_mono=15.0) is True
    # Every message still counted for liveness/health.
    assert state.events == 7


def test_trigger_feed_liveness_messages_do_not_bump_clob_version():
    feed = TriggerFeed([UP, DOWN], "BTC-USD")
    feed._on_clob_text(json.dumps(_book_msg(UP)))
    assert feed.versions() == (1, 0)
    feed._on_clob_text(json.dumps(
        {"event_type": "last_trade_price", "asset_id": UP,
         "price": "0.34", "timestamp": str((WS + 131) * 1000)}))
    assert feed.versions() == (1, 0)  # health moved, version did not
    health = feed.health(100.0)
    assert health["clob"][0] is True


def test_spot_state_ticker_moves_price_heartbeat_does_not():
    spot = SpotState("BTC-USD")
    spot.handle_message({"type": "heartbeat"}, recv_mono=1.0)
    assert spot.price is None and spot.events == 1 and spot.ticks == 0
    spot.handle_message(
        {"type": "ticker", "product_id": "BTC-USD", "price": "100.5"},
        recv_mono=2.0)
    assert spot.price == 100.5 and spot.ticks == 1
    spot.handle_message(
        {"type": "ticker", "product_id": "ETH-USD", "price": "5"},
        recv_mono=3.0)
    assert spot.price == 100.5  # other products never move this state


def test_build_poll_from_feed_uses_local_book_mid_and_server_age():
    feed = TriggerFeed([UP, DOWN], "BTC-USD")
    feed.spot_state.handle_message(
        {"type": "ticker", "product_id": "BTC-USD", "price": "100.10"},
        recv_mono=5.0)
    with pytest.raises(FeedNotReady):
        build_poll_from_feed(feed, up_token_id=UP, down_token_id=DOWN,
                             reference=100.0, now_epoch=WS + 130,
                             now_mono=6.0)
    feed.clob_state.handle_message(_book_msg(UP), recv_mono=5.5)
    poll = build_poll_from_feed(feed, up_token_id=UP, down_token_id=DOWN,
                                reference=100.0, now_epoch=WS + 132,
                                now_mono=6.0)
    assert poll["direction"] == "Up"
    assert poll["displacement"] == pytest.approx(0.001)
    assert poll["mid"] == pytest.approx(0.335)  # (0.34 + 0.33) / 2
    assert poll["best_ask"] == 0.34 and poll["ask_depth"] == 500.0
    assert poll["book_age_s"] == pytest.approx(2.0)  # server book clock
    assert poll["token_id"] == UP and poll["other_token_id"] == DOWN


def test_trigger_feed_text_handlers_bump_versions_and_health():
    feed = TriggerFeed([UP, DOWN], "BTC-USD")
    assert feed.versions() == (0, 0)
    health = feed.health(100.0)
    assert health["clob"][0] is False  # never connected: down
    feed._on_clob_text(json.dumps(_book_msg(UP)))
    feed._on_spot_text(json.dumps(
        {"type": "ticker", "product_id": "BTC-USD", "price": "100.1"}))
    assert feed.versions() == (1, 1)
    health = feed.health(100.0)
    assert health["clob"][0] is True and health["spot"][0] is True
    feed._on_clob_text("not json")  # garbage never reaches the state
    assert feed.versions() == (1, 1)


def _feed_state(feed):
    """Everything the watcher can observe from a feed, minus the
    monotonic receive stamps (which legitimately differ run to run)."""
    books = {}
    for token in (UP, DOWN):
        snap = feed.clob_state.snapshot(token)
        books[token] = {
            "best_ask": snap["best_ask"], "best_bid": snap["best_bid"],
            "ask_depth": snap["ask_depth"], "bid_depth": snap["bid_depth"],
            "last_book_ts_ms": snap["last_book_ts_ms"],
            "book_events": snap["book_events"],
            "bids": dict(feed.clob_state.books[token]["bids"]),
            "asks": dict(feed.clob_state.books[token]["asks"]),
            "best_bid_ask": feed.clob_state.books[token]["best_bid_ask"],
        }
    return {"books": books, "events": feed.clob_state.events,
            "versions": feed.versions(),
            "clob_connected": feed._clob_health.connected,
            "spot_connected": feed._spot_health.connected}


def test_clob_wire_parse_matches_inline_parse():
    """Step 1 equivalence: parsing on the feed's worker thread and
    applying on the loop lands in exactly the state the inline path
    produces for the same wire texts, in the same order."""
    texts = [
        json.dumps(_book_msg(UP)),
        json.dumps(_book_msg(DOWN)),
        json.dumps({
            "event_type": "price_change",
            "timestamp": str((WS + 140) * 1000),
            "price_changes": [
                {"asset_id": UP, "price": "0.40", "size": "25",
                 "side": "BUY"},
                {"asset_id": UP, "price": "0.33", "size": "0",
                 "side": "BUY"},
            ]}),
        "not json",
        json.dumps({"event_type": "last_trade_price", "asset_id": UP,
                    "price": "0.35", "timestamp": str((WS + 141) * 1000)}),
        json.dumps([_book_msg(UP, ask="0.50", bid="0.49")]),
        json.dumps({"event_type": "best_bid_ask", "asset_id": DOWN,
                    "best_bid": "0.20", "best_ask": "0.21",
                    "timestamp": str((WS + 142) * 1000)}),
    ]
    inline = TriggerFeed([UP, DOWN], "BTC-USD")
    wired = TriggerFeed([UP, DOWN], "BTC-USD")

    async def drive():
        for text in texts:
            await wired._on_clob_wire(text)

    try:
        for text in texts:
            inline._on_clob_text(text)
        asyncio.run(drive())
    finally:
        inline._parse_executor.shutdown(wait=True)
        wired._parse_executor.shutdown(wait=True)
    assert _feed_state(wired) == _feed_state(inline)
    # Order held end to end: the final book snapshot replaced the
    # levels the earlier price_change had written.
    assert inline.clob_state.books[UP]["bids"] == {0.49: 10.0}
    assert inline.versions() == (5, 0)
    assert inline.clob_state.events == 6


def test_clob_wire_parse_runs_off_the_calling_thread(monkeypatch):
    """The point of the wire path: json.loads burns a worker thread,
    not the event loop thread the handler was called on."""
    from parlay_bot.perpetuals import polymarket_trigger_ws as ws_module

    seen: list[int] = []
    real_loads = json.loads

    def recording_loads(text, *args, **kwargs):
        seen.append(threading.get_ident())
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(
        ws_module, "json",
        SimpleNamespace(loads=recording_loads, dumps=json.dumps))
    feed = TriggerFeed([UP, DOWN], "BTC-USD")
    calling_thread = threading.get_ident()
    feed._on_clob_text(json.dumps(_book_msg(UP)))
    assert seen == [calling_thread]  # the direct path still parses inline

    async def drive():
        await feed._on_clob_wire(json.dumps(_book_msg(DOWN)))

    try:
        asyncio.run(drive())
    finally:
        feed._parse_executor.shutdown(wait=True)
    assert len(seen) == 2 and seen[1] != calling_thread
    assert feed.versions() == (2, 0)


class _Clock:
    def __init__(self, start):
        self.t = float(start)

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += max(0.0, seconds) + 0.05


class _FakeFeed:
    """The TriggerFeed interface with scripted health; state is the
    real state machines, preloaded by the test."""

    def __init__(self, clock, *, down_for=0.0):
        self.clob_state = ClobBookState([UP, DOWN])
        self.spot_state = SpotState("BTC-USD")
        self._clock = clock
        self._down_for = down_for
        self.stopped = False

    def versions(self):
        return (self.clob_state.events, self.spot_state.ticks)

    def health(self, now_mono):
        if self._down_for:
            return {"clob": (False, self._down_for, None),
                    "spot": (True, 0.0, 0.1)}
        return {"clob": (True, 0.0, 0.1), "spot": (True, 0.0, 0.1)}

    async def wait_for_change(self, timeout_s):
        self._clock.t += timeout_s
        # A live stream keeps ticking as time passes: re-stamp the
        # last tick's receive time (the price itself does not move)
        # so the fake is a live-but-quiet feed, not the frozen-feed
        # shape the staleness guard exists to reject.
        if self.spot_state.price is not None:
            self.spot_state.last_tick_mono = self._clock.t
        return True

    async def stop(self):
        self.stopped = True


def _challenger(tmp_path, name="ws.sqlite"):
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


def _candles(displacement, now):
    # A live endpoint's answer: one candle per minute from the
    # window start through the current minute (the staleness guard
    # rejects a series whose newest candle is minutes old).
    close = 100.0 * (1 + displacement)
    end_minute = int(now) // 60 * 60
    return [[t, 99.0, 101.0, 100.0, close, 5.0]
            for t in range(WS, end_minute + 1, 60)]


def _run_ws_watch(challenger, clock, feed, *, displacement=0.001,
                  parity=None):
    async def fetch_spot():
        return _candles(displacement, clock.t)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": "500"}],
                 "bids": [{"price": "0.33", "size": "10"}]}, 0.345)

    async def fetch_recheck(token_id):
        return 0.345

    async def feed_factory():
        return feed

    return watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        variants=(BASE_VARIANT,), feed_factory=feed_factory,
        parity_recorder=parity,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep, mono_fn=clock.now)


def _live_feed(clock, *, displacement=0.001):
    feed = _FakeFeed(clock)
    feed.spot_state.handle_message(
        {"type": "ticker", "product_id": "BTC-USD",
         "price": str(100.0 * (1 + displacement))}, recv_mono=clock.t)
    feed.clob_state.handle_message(_book_msg(UP), recv_mono=clock.t)
    feed.clob_state.handle_message(_book_msg(DOWN), recv_mono=clock.t)
    return feed


def _call_feed(store):
    with store.connect() as conn:
        row = conn.execute(
            "SELECT evidence_json FROM rival_poly_trigger_calls "
            "WHERE slug='btc-updown-15m-1796184000'").fetchone()
    return json.loads(row["evidence_json"])["trigger"]["feed"]


def test_watch_window_ws_fires_and_stamps_ws(tmp_path):
    store, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 130)
    feed = _live_feed(clock)
    result = asyncio.run(_run_ws_watch(challenger, clock, feed))
    assert result["outcome"] == "fired" and result["feed"] == "ws"
    assert result["feed_stats"]["clob_events"] == 2
    assert challenger.summary()["calls"] == 1
    assert _call_feed(store) == "ws"
    assert feed.stopped is True


def test_rest_shadow_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(REST_SHADOW_ENV, raising=False)
    assert rest_shadow_enabled() is False
    monkeypatch.setenv(REST_SHADOW_ENV, "0")
    assert rest_shadow_enabled() is False
    monkeypatch.setenv(REST_SHADOW_ENV, "1")
    assert rest_shadow_enabled() is True
    monkeypatch.setenv(REST_SHADOW_ENV, "true")
    assert rest_shadow_enabled() is True


def test_watch_window_ws_no_parity_rows_by_default(tmp_path, monkeypatch):
    # The REST parity shadow is gated OFF by default: a WS window with
    # a parity recorder still fires and stamps ws, but no shadow runs,
    # so no parity row is written.
    monkeypatch.delenv(REST_SHADOW_ENV, raising=False)
    store, challenger = _challenger(tmp_path, "ws-noshadow.sqlite")
    parity = TriggerParityRecorder(store)
    clock = _Clock(WS + 130)
    feed = _live_feed(clock)
    result = asyncio.run(_run_ws_watch(
        challenger, clock, feed, parity=parity))
    assert result["outcome"] == "fired" and result["feed"] == "ws"
    assert challenger.summary()["calls"] == 1
    assert parity.summary()["windows_compared"] == 0


def test_watch_window_ws_parity_agrees_when_shadow_also_fires(
        tmp_path, monkeypatch):
    monkeypatch.setenv(REST_SHADOW_ENV, "1")
    store, challenger = _challenger(tmp_path)
    parity = TriggerParityRecorder(store)
    clock = _Clock(WS + 130)
    feed = _live_feed(clock)
    result = asyncio.run(_run_ws_watch(
        challenger, clock, feed, parity=parity))
    assert result["outcome"] == "fired"
    summary = parity.summary()
    assert summary["windows_compared"] == 1
    assert summary["agreement_rate"] == 1.0
    assert summary["feeds"] == ["ws"]


def test_watch_window_ws_parity_records_disagreement(
        tmp_path, monkeypatch):
    monkeypatch.setenv(REST_SHADOW_ENV, "1")
    store, challenger = _challenger(tmp_path)
    parity = TriggerParityRecorder(store)
    clock = _Clock(WS + 130)
    # The stream's spot never moves (displacement 0): WS cannot fire.
    # The REST shadow's candles say +0.1%: it would have fired.
    feed = _live_feed(clock, displacement=0.0)
    result = asyncio.run(_run_ws_watch(
        challenger, clock, feed, displacement=0.001, parity=parity))
    assert result["outcome"] == "no_trigger"
    assert challenger.summary()["calls"] == 0
    summary = parity.summary()
    assert summary["windows_compared"] == 1
    assert summary["agreement_rate"] == 0.0
    assert summary["disagreement_shapes"] == [
        {"ws": "no_trigger", "rest": "fired"}]


def test_watch_window_stream_down_falls_back_to_rest(tmp_path):
    store, challenger = _challenger(tmp_path, "ws-fallback.sqlite")
    clock = _Clock(WS + 130)
    feed = _FakeFeed(clock, down_for=20.0)
    result = asyncio.run(_run_ws_watch(challenger, clock, feed))
    assert result["outcome"] == "fired"
    assert result["feed"] == "rest-fallback"
    assert result["feed_stats"]["fallback_reason"] is not None
    assert _call_feed(store) == "rest-fallback"
    assert feed.stopped is True


def test_watch_window_feed_start_failure_uses_rest(tmp_path):
    store, challenger = _challenger(tmp_path, "ws-nofeed.sqlite")
    clock = _Clock(WS + 130)

    async def fetch_spot():
        return _candles(0.001, clock.t)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": "500"}],
                 "bids": [{"price": "0.33", "size": "10"}]}, 0.345)

    async def fetch_recheck(token_id):
        return 0.345

    async def broken_factory():
        raise RuntimeError("streams unreachable")

    result = asyncio.run(watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        variants=(BASE_VARIANT,), feed_factory=broken_factory,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep))
    assert result["outcome"] == "fired"
    assert result["feed"] == "rest-fallback"
    assert _call_feed(store) == "rest-fallback"
    assert datetime.now(UTC) is not None  # module import sanity


# ---- Evaluation coalescing + poll-log gating (2026-12-15) ----
# The live WS firehose drove ~69 evaluations/second/scope and one
# log line per evaluation (~650 lines/second across scopes), pinning
# the event-loop thread. Coalescing caps evaluations at one per
# WS_EVAL_MIN_INTERVAL_S per scope and never re-evaluates unchanged
# feed state; the poll log line fires only on outcome-class change.

def _deliver(feed, clock, price):
    feed.spot_state.handle_message(
        {"type": "ticker", "product_id": "BTC-USD",
         "price": str(price)}, recv_mono=clock.t)
    feed.clob_state.handle_message(
        _book_msg(UP, ts_ms=int(clock.t * 1000)), recv_mono=clock.t)
    feed.clob_state.handle_message(
        _book_msg(DOWN, ts_ms=int(clock.t * 1000)), recv_mono=clock.t)


class _ScriptedFeed(_FakeFeed):
    """wait_for_change runs a script of (advance, price-or-None)
    steps; after the script, housekeeping wakes with no new data."""

    def __init__(self, clock, script):
        super().__init__(clock)
        self._script = list(script)

    async def wait_for_change(self, timeout_s):
        if self._script:
            advance, price = self._script.pop(0)
            self._clock.t += advance
            if price is not None:
                _deliver(self, self._clock, price)
            return price is not None
        self._clock.t += 0.3
        return False


class _FastFeed(_FakeFeed):
    """Every wake delivers fresh versions (~20 wakes/second)."""

    async def wait_for_change(self, timeout_s):
        self._clock.t += 0.05
        _deliver(self, self._clock, 100.01)
        return True


def _run_coalesced_watch(challenger, clock, feed, *, logs=None):
    async def fetch_spot():
        return _candles(0.0, clock.t)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": "500"}],
                 "bids": [{"price": "0.33", "size": "10"}]}, 0.345)

    async def fetch_recheck(token_id):
        return 0.345

    async def feed_factory():
        return feed

    kwargs = {}
    if logs is not None:
        kwargs["log"] = logs.append
    return watch_window(
        challenger, slug="btc-updown-5m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id=UP, down_token_id=DOWN,
        window_seconds=300, variants=(BASE_VARIANT,),
        feed_factory=feed_factory,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now,
        sleep_fn=clock.sleep, mono_fn=clock.now, **kwargs)


def _poll_logs(logs):
    return [line for line in logs if line.startswith("poll ")]


def test_ws_coalescing_skips_unchanged_versions(tmp_path):
    _store, challenger = _challenger(tmp_path, "ws-unchanged.sqlite")
    clock = _Clock(WS + 130)
    feed = _live_feed(clock, displacement=0.0001)
    result = asyncio.run(_run_coalesced_watch(challenger, clock, feed))
    assert result["outcome"] == "no_trigger"
    assert result["polls"] == 1
    assert result["feed_stats"]["evaluations"] == 1


def test_ws_coalescing_defers_then_evaluates_latest(tmp_path):
    # Eval 1 on small data; triggering data arrives 0.05s later
    # (inside the interval) and is deferred; the next housekeeping
    # wake runs it with the latest state and it fires — not dropped.
    _store, challenger = _challenger(tmp_path, "ws-deferred.sqlite")
    clock = _Clock(WS + 130)
    feed = _ScriptedFeed(clock, [(0.05, 100.01), (0.05, 100.10)])
    _deliver(feed, clock, 100.01)
    logs = []
    result = asyncio.run(
        _run_coalesced_watch(challenger, clock, feed, logs=logs))
    assert result["outcome"] == "fired"
    assert result["polls"] == 2
    assert any(line.startswith("FIRED") for line in logs)


def test_ws_poll_log_only_on_outcome_class_change(tmp_path):
    _store, challenger = _challenger(tmp_path, "ws-log-gate.sqlite")
    clock = _Clock(WS + 130)
    feed = _ScriptedFeed(
        clock, [(0.3, 100.01)] * 5 + [(0.3, 100.10)] * 5)
    _deliver(feed, clock, 100.01)
    logs = []
    result = asyncio.run(
        _run_coalesced_watch(challenger, clock, feed, logs=logs))
    assert result["outcome"] == "fired"
    assert result["polls"] == 10
    # "move too small" once, "TRIGGER" once — the other eight
    # evaluations changed no outcome class and logged nothing.
    assert len(_poll_logs(logs)) == 2


def test_ws_fast_feed_evaluation_and_log_counts_capped(tmp_path):
    _store, challenger = _challenger(tmp_path, "ws-fast.sqlite")
    clock = _Clock(WS + 130)
    feed = _FastFeed(clock)
    _deliver(feed, clock, 100.01)
    logs = []
    result = asyncio.run(
        _run_coalesced_watch(challenger, clock, feed, logs=logs))
    assert result["outcome"] == "no_trigger"
    max_polls = int(170 / WS_EVAL_MIN_INTERVAL_S) + 2
    assert 1 < result["polls"] <= max_polls
    # Classes over the window: "move too small", then "too late".
    assert len(_poll_logs(logs)) == 2
