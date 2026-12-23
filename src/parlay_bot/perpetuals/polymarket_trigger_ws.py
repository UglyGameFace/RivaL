"""Slice S3 — the websocket speed path for the Desk trigger watcher.

A data-path port of the Trading Desk's WS design (``ws_feed.py`` +
``live_trigger_ws.py``, read 2026-12-02), rebuilt on the ``websockets``
library RivaL already depends on. The rule, the Skeptic, the record
shapes and the dedupe are NOT here — they live in
``polymarket_trigger.py`` and are shared verbatim; this module only
changes where a poll comes from:

  * Polymarket CLOB market channel (websocket) maintains a local book
    per token from ``book`` snapshots and ``price_change`` events.
  * Coinbase websocket (ticker + heartbeat) maintains tick-level spot.
  * The watcher evaluates ON EVENTS with a 1s housekeeping backstop.
  * The window-start reference keeps its REST definition (the open of
    the Coinbase window-start 1m candle, fetched once per window).
  * If a stream is down > 15s (or the streams are up but produced no
    spot ticker 15s into the window), the watcher falls back to the
    REST poll path FOR THE REST OF THAT WINDOW and stamps those rows
    ``rest-fallback``; WS-produced rows stamp ``ws``; the pure REST
    watcher stamps ``rest-poll``. The record always says which path
    produced it.

Parity: while the WS path issues, a REST shadow evaluation runs the
same rule over REST polls without recording anything, and one parity
row per (window, variant) is written at window end comparing the two
paths' fire/no-fire decisions — the slice's parity evidence.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
DOWN_THRESHOLD_S = 15.0     # stream down longer than this -> fallback
HOUSEKEEPING_TICK_S = 1.0   # backstop evaluation cadence in WS mode
# Spot staleness bar for the WS path (2026-12-21): the rule already
# refuses to fire on a Polymarket book older than
# TRIGGER_MAX_BOOK_AGE_S (10s); the spot leg gets the same bar. A
# ticker older than this is not live data even when the stream is
# up — on 2026-12-19 Coinbase kept heartbeats (and HTTP 200s)
# flowing while its data froze, and nothing on this path ever
# expired the last tick.
SPOT_MAX_TICK_AGE_S = 10.0


class FeedNotReady(Exception):
    """Stream state cannot yet produce a poll (no ticker yet, or no
    book event yet for the travelled token). Not a data failure while
    the streams themselves are up."""


class StaleSpot(FeedNotReady):
    """The newest spot ticker is older than SPOT_MAX_TICK_AGE_S:
    the price is not live even though the stream (heartbeats
    included) is up. Carries the observed tick age in seconds so
    the watcher can log the rejection with its evidence."""

    def __init__(self, age_s):
        super().__init__(
            f"spot ticker stale: {age_s:.1f}s old "
            f"(> {SPOT_MAX_TICK_AGE_S:.0f}s)")
        self.age_s = age_s


class ClobBookState:
    """Local copy of the watched tokens' CLOB books, maintained purely
    from market-channel messages. Pure message handling — no I/O — so
    tests drive it with recorded fixtures. Ported from the Desk."""

    def __init__(self, token_ids):
        self.token_ids = [str(t) for t in token_ids]
        self.books = {tid: {"bids": {}, "asks": {},
                            "best_bid_ask": (None, None),
                            "last_book_ts_ms": None,
                            "last_book_recv_mono": None,
                            "book_events": 0}
                      for tid in self.token_ids}
        self.events = 0
        self.last_recv_mono = None

    def handle_message(self, msg, recv_mono):
        """Apply one decoded message (dict, or list of dicts — the
        channel's initial book dump can arrive as a list).

        Returns True only when the message changed book state the
        watcher can evaluate (a book / price_change / best_bid_ask
        event applied to a watched token). Liveness-only messages
        (last_trade_price, tick-size notices, events for unwatched
        tokens) still count in ``events`` for health, but report
        False so the feed does not wake the watcher for them: on the
        BTC scopes the CLOB channel delivers hundreds of messages a
        second, and every wake costs the watcher a wait_for cycle
        even though evaluations are coalesced to 4/second."""
        if isinstance(msg, list):
            changed = False
            for item in msg:
                changed = self.handle_message(item, recv_mono) or changed
            return changed
        if not isinstance(msg, dict):
            return False
        self.events += 1
        self.last_recv_mono = recv_mono
        etype = msg.get("event_type")
        ts = msg.get("timestamp")
        ts_ms = int(ts) if ts is not None else None
        if etype == "book":
            book = self.books.get(str(msg.get("asset_id")))
            if book is None:
                return False
            book["bids"] = {float(level["price"]): float(level["size"])
                            for level in msg.get("bids", [])
                            if float(level["size"]) > 0}
            book["asks"] = {float(level["price"]): float(level["size"])
                            for level in msg.get("asks", [])
                            if float(level["size"]) > 0}
            self._touch(book, ts_ms, recv_mono)
            return True
        elif etype == "price_change":
            changed = False
            for change in msg.get("price_changes", []):
                book = self.books.get(str(change.get("asset_id")))
                if book is None:
                    continue
                price = float(change["price"])
                size = float(change["size"])
                side = book["bids"] if change.get("side") == "BUY" \
                    else book["asks"]
                if size <= 0:
                    side.pop(price, None)
                else:
                    side[price] = size
                self._touch(book, ts_ms, recv_mono)
                changed = True
            return changed
        elif etype == "best_bid_ask":
            book = self.books.get(str(msg.get("asset_id")))
            if book is None:
                return False
            bb, ba = msg.get("best_bid"), msg.get("best_ask")
            book["best_bid_ask"] = (
                float(bb) if bb not in (None, "") else None,
                float(ba) if ba not in (None, "") else None)
            self._touch(book, ts_ms, recv_mono)
            return True
        # last_trade_price and anything else: stream liveness only
        # (counted in self.events above), not a book event.
        return False

    @staticmethod
    def _touch(book, ts_ms, recv_mono):
        book["book_events"] += 1
        book["last_book_recv_mono"] = recv_mono
        if ts_ms is not None:
            book["last_book_ts_ms"] = ts_ms

    def snapshot(self, token_id):
        """Best ask/bid, full ask/bid depth and freshness for one
        token. Best prices come from the maintained levels; the
        best_bid_ask fallback is used only when a side has no levels."""
        book = self.books[str(token_id)]
        asks, bids = book["asks"], book["bids"]
        best_ask = min(asks) if asks else book["best_bid_ask"][1]
        best_bid = max(bids) if bids else book["best_bid_ask"][0]
        return {
            "best_ask": best_ask,
            "best_bid": best_bid,
            "ask_depth": sum(asks.values()),
            "bid_depth": sum(bids.values()),
            "last_book_ts_ms": book["last_book_ts_ms"],
            "last_book_recv_mono": book["last_book_recv_mono"],
            "book_events": book["book_events"],
        }


class SpotState:
    """Latest ticker price from the Coinbase feed. Heartbeats count as
    stream liveness but never move the price. Ported from the Desk."""

    def __init__(self, product_id):
        self.product_id = product_id
        self.price = None
        self.server_time = None
        self.last_recv_mono = None
        self.last_tick_mono = None
        self.ticks = 0
        self.events = 0

    def handle_message(self, msg, recv_mono):
        if not isinstance(msg, dict):
            return
        self.events += 1
        self.last_recv_mono = recv_mono
        if msg.get("type") == "ticker" \
                and msg.get("product_id") == self.product_id \
                and msg.get("price"):
            self.price = float(msg["price"])
            self.server_time = msg.get("time")
            # Only a real ticker stamps the tick clock: heartbeats
            # keep the stream's liveness but must never make a
            # frozen price look fresh (2026-12-19).
            self.last_tick_mono = recv_mono
            self.ticks += 1

    def tick_age_s(self, now_mono):
        """Seconds since the last actual ticker for this product,
        or None when no ticker has ever arrived. Heartbeats do not
        count — they carry no price."""
        if self.last_tick_mono is None:
            return None
        return now_mono - self.last_tick_mono


class _StreamHealth:
    """One stream's liveness: down from the moment its connection
    drops (or from feed start if it never connected) until its next
    message. Ported from the Desk's health accounting."""

    def __init__(self, started_mono):
        self.started_mono = started_mono
        self.connected = False
        self.down_since_mono = None
        self.last_msg_mono = None

    def on_connect(self):
        self.connected = True

    def on_message(self, now_mono):
        self.connected = True
        self.down_since_mono = None
        self.last_msg_mono = now_mono

    def on_drop(self, now_mono):
        if self.down_since_mono is None:
            self.down_since_mono = now_mono
        self.connected = False

    def health(self, now_mono):
        age = (now_mono - self.last_msg_mono) \
            if self.last_msg_mono is not None else None
        if self.connected and self.down_since_mono is None:
            return True, 0.0, age
        down_since = self.down_since_mono or self.started_mono
        return False, now_mono - down_since, age


class TriggerFeed:
    """Both streams' state for one window's tokens + one spot pair,
    with change notification so the watcher evaluates on events.

    Lifecycle: construct, ``await start()``, read state, ``await
    stop()``. All state access is single-event-loop (the reader tasks
    and the watcher share the loop); no locks."""

    def __init__(self, token_ids, pair, *, log=lambda message: None):
        self.clob_state = ClobBookState(token_ids)
        self.spot_state = SpotState(pair)
        self.pair = pair
        self.token_ids = [str(t) for t in token_ids]
        self._log = log
        self._changed = asyncio.Event()
        # One worker thread for CLOB JSON parsing (see _on_clob_wire);
        # threads spawn lazily on the first submitted parse.
        self._parse_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="rival-clob-parse")
        self._tasks = []
        started = time.monotonic()
        self._clob_health = _StreamHealth(started)
        self._spot_health = _StreamHealth(started)
        self._clob_version = 0
        self._spot_version = 0

    async def start(self):
        self._tasks = [
            asyncio.create_task(self._run_clob()),
            asyncio.create_task(self._run_spot()),
        ]

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        self._parse_executor.shutdown(wait=False, cancel_futures=True)

    def versions(self):
        return (self._clob_version, self._spot_version)

    def health(self, now_mono):
        return {
            "clob": self._clob_health.health(now_mono),
            "spot": self._spot_health.health(now_mono),
        }

    async def wait_for_change(self, timeout_s):
        """Wait until any stream state changes, or the timeout lapses
        (the watcher's 1s housekeeping tick). Returns True on change."""
        try:
            await asyncio.wait_for(self._changed.wait(), timeout_s)
            self._changed.clear()
            return True
        except TimeoutError:
            return False

    def _on_clob_text(self, text):
        try:
            msg = json.loads(text)
        except ValueError:
            return
        self._apply_clob(msg, time.monotonic())

    def _apply_clob(self, msg, recv_mono):
        self._clob_health.on_message(recv_mono)
        if self.clob_state.handle_message(msg, recv_mono):
            self._clob_version += 1
            self._changed.set()

    async def _on_clob_wire(self, text):
        """The stream path: the JSON parse runs on the feed's parse
        thread; the book application stays on the loop.

        Parsing inline put ``json/decoder.py raw_decode`` on the
        event loop for every message — the 2026-12-21 loop-stall
        investigation caught the loop inside it — and the CLOB
        channel delivers hundreds of messages a second on the BTC
        scopes. One worker thread and one awaited parse at a time
        keep the messages in exact receive order with the same
        backpressure as the inline path; only the thread the parse
        burns changes. ``recv_mono`` is stamped at receive, before
        the parse instead of after it; health, versions and the
        applied state are otherwise unchanged.
        """
        recv_mono = time.monotonic()
        try:
            msg = await asyncio.get_running_loop().run_in_executor(
                self._parse_executor, json.loads, text)
        except ValueError:
            return
        self._apply_clob(msg, recv_mono)

    def _on_spot_text(self, text):
        try:
            msg = json.loads(text)
        except ValueError:
            return
        now_mono = time.monotonic()
        self._spot_health.on_message(now_mono)
        before = self.spot_state.ticks
        self.spot_state.handle_message(msg, now_mono)
        if self.spot_state.ticks != before:
            self._spot_version += 1
            self._changed.set()

    async def _run_clob(self):
        await self._run_stream(
            "clob", CLOB_WS_URL, self._clob_health,
            {"assets_ids": self.token_ids, "type": "market"},
            self._on_clob_wire, heartbeat_text="PING")

    async def _run_spot(self):
        await self._run_stream(
            "spot", COINBASE_WS_URL, self._spot_health,
            {"type": "subscribe", "product_ids": [self.pair],
             "channels": ["ticker", "heartbeat"]},
            self._on_spot_text, heartbeat_text=None)

    async def _run_stream(self, name, url, health, subscribe_payload,
                          on_text, *, heartbeat_text):
        import websockets  # local: keeps module import light for tests

        backoff = 1.0
        while True:
            try:
                # compression=None: permessage-deflate inflation runs
                # synchronously on the event loop inside the library's
                # receive path (measured in the loop watchdog's stall
                # samples, 2026-12-23); frames are identical uncompressed.
                async with websockets.connect(
                        url, open_timeout=10, ping_interval=20,
                        close_timeout=4, compression=None) as socket:
                    await socket.send(json.dumps(subscribe_payload))
                    health.on_connect()
                    backoff = 1.0
                    heartbeat_task = None
                    if heartbeat_text is not None:
                        heartbeat_task = asyncio.create_task(
                            self._heartbeat(socket, heartbeat_text))
                    try:
                        async for raw in socket:
                            if isinstance(raw, str):
                                result = on_text(raw)
                                if inspect.isawaitable(result):
                                    await result
                    finally:
                        if heartbeat_task is not None:
                            heartbeat_task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect discipline
                self._log(f"trigger feed {name} stream down: "
                          f"{type(exc).__name__}")
            health.on_drop(time.monotonic())
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2.0)

    @staticmethod
    async def _heartbeat(socket, text):
        while True:
            await asyncio.sleep(9.0)
            await socket.send(text)


def build_poll_from_feed(feed, *, up_token_id, down_token_id, reference,
                         now_epoch, now_mono):
    """Assemble the same poll fields the REST acquisition returns,
    from websocket state. Raises FeedNotReady when state is
    incomplete. The mid is the local book's (best ask + best bid) / 2
    — the Desk's WS construction; the REST path's mid comes from the
    midpoint endpoint. Same rule, different data path."""
    spot = feed.spot_state.price
    if spot is None:
        raise FeedNotReady("no spot ticker received yet")
    tick_age = feed.spot_state.tick_age_s(now_mono)
    if tick_age is not None and tick_age > SPOT_MAX_TICK_AGE_S:
        # Fail closed: a frozen ticker with live heartbeats is
        # indistinguishable from a live price without this check.
        raise StaleSpot(tick_age)
    displacement = (spot - reference) / reference
    direction = "Up" if displacement >= 0 else "Down"
    token_id = up_token_id if direction == "Up" else down_token_id
    other_token_id = down_token_id if direction == "Up" else up_token_id
    snap = feed.clob_state.snapshot(token_id)
    if snap["book_events"] == 0:
        raise FeedNotReady(
            f"no book events yet for the {direction} token")
    best_ask, best_bid = snap["best_ask"], snap["best_bid"]
    mid = (best_ask + best_bid) / 2.0 \
        if best_ask is not None and best_bid is not None else None
    if snap["last_book_ts_ms"] is not None:
        book_age_s = now_epoch - snap["last_book_ts_ms"] / 1000.0
    elif snap["last_book_recv_mono"] is not None:
        book_age_s = now_mono - snap["last_book_recv_mono"]
    else:
        book_age_s = float("inf")
    return {
        "displacement": displacement,
        "direction": direction,
        "reference": reference,
        "spot_now": spot,
        "token_id": token_id,
        "other_token_id": other_token_id,
        "mid": mid,
        "best_ask": best_ask,
        "best_bid": best_bid,
        "ask_depth": snap["ask_depth"],
        "bid_depth": snap["bid_depth"],
        "book_age_s": book_age_s,
    }


class TriggerParityRecorder:
    """One parity row per (window, variant): the WS path's actual
    outcome next to the REST shadow evaluation's would-be outcome."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            auto_id = self.store.database.auto_increment_primary_key
            with self.store.connect() as conn:
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS rival_poly_trigger_parity (
                        id {auto_id},
                        slug TEXT NOT NULL, model TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        window_start INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL,
                        feed TEXT NOT NULL,
                        ws_outcome TEXT NOT NULL, ws_fire_at TEXT,
                        rest_outcome TEXT NOT NULL, rest_fire_at TEXT,
                        agree INTEGER NOT NULL,
                        stats_json TEXT NOT NULL,
                        UNIQUE(slug, model)
                    );
                    CREATE INDEX IF NOT EXISTS idx_poly_trigger_parity_slug
                        ON rival_poly_trigger_parity(slug);
                """)
            self._initialized = True

    def record(self, *, slug, model, asset, horizon, window_start,
               recorded_at: datetime, feed, ws_outcome, ws_fire_at,
               rest_outcome, rest_fire_at, stats) -> bool:
        """Insert one parity row; False when the (slug, variant) row
        already exists. Agreement is on the FIRE decision: both fired
        or both did not (rejected vs no_trigger are recorded in the
        outcome fields, not flattened away)."""
        self.initialize()
        from parlay_bot.perpetuals.model_checkpoints import canonical

        agree = int((ws_outcome == "fired") == (rest_outcome == "fired"))
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_trigger_parity
                   (slug,model,asset,horizon,window_start,recorded_at,
                    feed,ws_outcome,ws_fire_at,rest_outcome,rest_fire_at,
                    agree,stats_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(slug,model) DO NOTHING""",
                (slug, model, asset, horizon, window_start,
                 recorded_at.isoformat(), feed, ws_outcome,
                 ws_fire_at.isoformat() if ws_fire_at else None,
                 rest_outcome,
                 rest_fire_at.isoformat() if rest_fire_at else None,
                 agree, canonical(stats or {})),
            )
        return cur.rowcount > 0

    def summary(self) -> dict:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT agree, ws_outcome, rest_outcome, feed "
                "FROM rival_poly_trigger_parity").fetchall()
        compared = len(rows)
        agreed = sum(int(row["agree"]) for row in rows)
        disagreements = [
            {"ws": row["ws_outcome"], "rest": row["rest_outcome"]}
            for row in rows if not row["agree"]]
        return {
            "windows_compared": compared,
            "agreement_rate": agreed / compared if compared else None,
            "disagreements": len(disagreements),
            "disagreement_shapes": disagreements[:20],
            "feeds": sorted({row["feed"] for row in rows}),
        }
