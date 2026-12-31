"""Owner target-line watches and the Desk market board.

Watch mode (owner order 2026-12-31): a standing line request the
engine evaluates on its sweep cadence through the SAME consult the
instant path runs, firing the call itself the first time the call
is genuinely confident — the shared discipline passed, the
favored side inside the honest band (at or above the near-tie
floor, below the already-decided line), the fee rule cleared when
a venue price matches the line. The board is the Desk form's
pick list: only markets the auto-follow actually finds, with
their real lines.
"""
from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from parlay_bot.perpetuals.target_line_calls import (
    MAX_OPEN_WATCHES,
    TargetLineCalls,
    preset_settle,
)
from parlay_bot.perpetuals.target_line_desk import (
    TargetLineDeskBridge,
    sign,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 3:00 PM ET
SECRET = "<redacted>"


def closes_around(price: float, *, per_minute_sigma: float,
                  minutes: int = 240, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    closes = [price]
    for _ in range(minutes - 1):
        closes.append(closes[-1] * math.exp(
            rng.gauss(0.0, per_minute_sigma)))
    return closes


class RefBox:
    """A composite read the test can move between evaluations."""

    def __init__(self, *, price: float, closes: list[float],
                 now: datetime = NOW) -> None:
        self.price = price
        self.closes = closes
        self.now = now

    def read(self) -> dict:
        return {"price": self.price, "closes": self.closes,
                "at": self.now,
                "sources": {"coinbase": {}, "kraken": {},
                            "gemini": {}},
                "reference_label": "median of 3+ USD spot exchanges"}


@pytest.fixture()
def store(tmp_path):
    store = SQLiteHotStore(tmp_path / "owner_line.sqlite")
    yield store
    store.close()


def make_engine(store, box: RefBox, **kwargs) -> TargetLineCalls:
    async def reference_for(asset: str):
        return box.read()

    return TargetLineCalls(store, reference_for=reference_for,
                           **kwargs)


# ---------------------------------------------------------------------------
# Presets and the market board
# ---------------------------------------------------------------------------

def test_preset_settles_resolve_to_real_closes():
    # NOW is exactly on the 5-minute and hour marks (20:00Z).
    assert preset_settle("5m", now=NOW) == NOW + timedelta(minutes=5)
    assert preset_settle("15m", now=NOW) == NOW + timedelta(minutes=15)
    assert preset_settle("1h", now=NOW) == NOW + timedelta(hours=1)
    assert preset_settle("4h", now=NOW) == NOW + timedelta(hours=4)
    # 3:00 PM ET: today's Kalshi close (5:00 PM ET) is ahead.
    assert preset_settle("kalshi_close", now=NOW) == \
        NOW + timedelta(hours=2)
    # 6:00 PM ET: today's close has passed, so tomorrow's.
    evening = datetime(2026, 12, 30, 23, 0, tzinfo=UTC)
    assert preset_settle("kalshi_close", now=evening) == \
        evening + timedelta(hours=23)
    with pytest.raises(ValueError):
        preset_settle("whenever", now=NOW)


def kalshi_ladder(*strikes: float, close: datetime) -> list[dict]:
    markets = []
    for strike in strikes:
        markets.append({
            "ticker": f"KXBTCD-TEST-T{int(strike)}",
            "strike_type": "greater", "floor_strike": strike,
            "close_time": close.astimezone(UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "yes_ask_dollars": "0.40", "no_ask_dollars": "0.62",
            "result": "", "expiration_value": ""})
    return markets


@pytest.mark.asyncio
async def test_board_lists_only_found_markets_with_real_lines(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.50,
                               down_ask=0.52)

    kalshi_close = preset_settle("kalshi_close", now=NOW)

    async def series(ticker):
        assert ticker == "KXBTCD"
        return kalshi_ladder(97_000.0, 98_000.0, 99_000.0, 100_000.0,
                             101_000.0, 102_000.0, 103_000.0,
                             close=kalshi_close)

    eng = make_engine(store, box, polymarket_market=poly,
                      kalshi_series_markets=series)
    board = await eng.market_board(now=NOW)
    btc = board["assets"]["BTC"]
    assert btc["spot"] == 100_000.0
    frames = {frame["id"]: frame for frame in btc["timeframes"]}
    # Every preset resolves to the settle the one function names.
    for preset_id, frame in frames.items():
        assert frame["settle_at"] == preset_settle(
            preset_id, now=NOW).isoformat()
    # The hourly frame carries the found Polymarket window, with
    # the venue's own line and prices.
    hourly = frames["1h"]["markets"]
    assert len(hourly) == 1
    assert hourly[0]["venue"] == "polymarket"
    assert hourly[0]["line"] == 99_000.0
    assert hourly[0]["up_price"] == 0.50
    # The Kalshi frame carries the ladder's strikes near the
    # price, each with its own real line. (The Polymarket hourly
    # window also ends at 5:00 PM ET and is listed beside them.)
    close_frame = frames["kalshi_close"]["markets"]
    assert close_frame[0]["venue"] == "polymarket"
    ladder = [entry for entry in close_frame
              if entry["venue"] == "kalshi"]
    assert [entry["line"] for entry in ladder] == [
        97_000.0, 98_000.0, 99_000.0, 100_000.0, 101_000.0,
        102_000.0, 103_000.0]
    assert all(entry["ref"].startswith("KXBTCD-") for entry in ladder)
    # The 5-minute frame found nothing (no 5m window answered, the
    # ladder does not expire then): it lists no market rather than
    # inventing one.
    assert frames["5m"]["markets"] == []


# ---------------------------------------------------------------------------
# Watch mode: firing
# ---------------------------------------------------------------------------

async def _watch(eng, *, line=100_000.0, settle_minutes=30,
                 key="watch-1", now=NOW):
    return await eng.create_watch(
        asset="BTC", line=line,
        settle_at=now + timedelta(minutes=settle_minutes),
        now=now, source="desk", request_key=key)


@pytest.mark.asyncio
async def test_watch_fires_once_when_the_band_is_entered(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)
    eng = make_engine(store, box)
    watch = await _watch(eng)
    assert watch["state"] == "watching"
    assert any("WATCHING" in line for line in watch["card"])
    # Spot sits on the line: a coin flip, no fire, no row.
    counts = await eng.evaluate_watches(now=NOW)
    assert counts == {"evaluated": 1, "fired": 0, "closed": 0}
    assert eng.summary()["requests"] == 0
    # The price moves so the favored side lands in the honest
    # band (~79¢): the watch fires, logging exactly an instant
    # call's row, marked with the watch's key.
    box.price = 100_800.0
    box.now = NOW + timedelta(minutes=5)
    counts = await eng.evaluate_watches(now=box.now)
    assert counts["fired"] == 1
    rows = eng.recent_calls()
    assert len(rows) == 1
    assert rows[0]["decision"] == "call"
    assert rows[0]["side"] == "above"
    assert rows[0]["spot"] == 100_800.0
    assert rows[0]["watch_key"] == watch["watch_key"]
    assert 0.60 <= rows[0]["fair_side"] < 0.95
    standing = eng.recent_watches()[0]
    assert standing["state"] == "fired"
    assert standing["fired_call_key"] == rows[0]["call_key"]
    # Repeat evaluations never fire a second call.
    counts = await eng.evaluate_watches(
        now=NOW + timedelta(minutes=6))
    assert counts == {"evaluated": 0, "fired": 0, "closed": 0}
    assert eng.summary()["requests"] == 1


@pytest.mark.asyncio
async def test_watch_never_fires_already_decided(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=103_000.0, closes=closes)
    eng = make_engine(store, box)
    await _watch(eng)
    # The favored side prices ~99.7¢: an instant consult would
    # call it with the flag; a watch must not fire there.
    counts = await eng.evaluate_watches(now=NOW)
    assert counts["fired"] == 0
    assert eng.summary()["requests"] == 0
    # Back inside the band, the same watch fires — it was the
    # band holding it, not a dead watch.
    box.price = 100_800.0
    counts = await eng.evaluate_watches(now=NOW)
    assert counts["fired"] == 1


@pytest.mark.asyncio
async def test_watch_never_fires_a_near_tie_then_closes(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)
    eng = make_engine(store, box)
    watch = await _watch(eng, settle_minutes=10)
    for step in (0, 3, 6, 9):
        box.now = NOW + timedelta(minutes=step)
        counts = await eng.evaluate_watches(now=box.now)
        assert counts["fired"] == 0
    assert eng.summary()["requests"] == 0
    # The settle arrives with no confident moment: the watch
    # closes as a no-call on the record, reason named.
    box.now = NOW + timedelta(minutes=11)
    counts = await eng.evaluate_watches(now=box.now)
    assert counts["closed"] == 1
    rows = eng.recent_calls()
    assert len(rows) == 1
    assert rows[0]["decision"] == "no_call"
    assert rows[0]["reason"] == "never_confident"
    assert rows[0]["watch_key"] == watch["watch_key"]
    standing = eng.recent_watches()[0]
    assert standing["state"] == "closed"
    assert standing["closed_reason"] == "never_confident"
    # A closed watch stays closed; nothing more is ever logged.
    counts = await eng.evaluate_watches(
        now=NOW + timedelta(minutes=12))
    assert counts == {"evaluated": 0, "fired": 0, "closed": 0}
    assert eng.summary()["requests"] == 1


@pytest.mark.asyncio
async def test_watch_blocked_when_the_fee_eats_the_gap(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_800.0, closes=closes)

    async def poly(asset, horizon, *, opened):
        if horizon != 15:
            return None
        # The venue's line IS the watch's line, and its price for
        # the favored side sits a hair under RivaL's fair price —
        # the venue's fee eats the whole gap.
        return SimpleNamespace(price_to_beat=100_000.0,
                               up_ask=0.765, down_ask=0.25)

    eng = make_engine(store, box, polymarket_market=poly)
    await _watch(eng, settle_minutes=30)
    counts = await eng.evaluate_watches(now=NOW)
    assert counts["fired"] == 0
    assert eng.summary()["requests"] == 0

    async def poly_room(asset, horizon, *, opened):
        if horizon != 15:
            return None
        return SimpleNamespace(price_to_beat=100_000.0,
                               up_ask=0.60, down_ask=0.42)

    eng2 = make_engine(store, box, polymarket_market=poly_room)
    counts = await eng2.evaluate_watches(now=NOW)
    assert counts["fired"] == 1
    row = eng2.recent_calls()[0]
    assert row["venue"] == "polymarket"
    assert row["gap"] is not None and row["gap"] > 0


# ---------------------------------------------------------------------------
# Watch mode: cancel, cap, creation rules
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watch_cancel_is_a_state_change_never_a_delete(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)
    eng = make_engine(store, box)
    watch = await _watch(eng)
    cancelled = await eng.cancel_watch(watch["watch_key"], now=NOW)
    assert cancelled["state"] == "cancelled"
    # The watch stays on the record, marked cancelled.
    standing = eng.recent_watches()
    assert len(standing) == 1
    assert standing[0]["state"] == "cancelled"
    # A cancelled watch never fires, even in the band.
    box.price = 100_800.0
    counts = await eng.evaluate_watches(now=NOW)
    assert counts == {"evaluated": 0, "fired": 0, "closed": 0}
    assert eng.summary()["requests"] == 0
    # Cancelling again answers with the same state, not an error.
    again = await eng.cancel_watch(watch["watch_key"], now=NOW)
    assert again["state"] == "cancelled"
    # A fired watch cannot be cancelled.
    watch2 = await _watch(eng, key="watch-2")
    counts = await eng.evaluate_watches(now=NOW)
    assert counts["fired"] == 1
    with pytest.raises(ValueError, match="already fired"):
        await eng.cancel_watch(watch2["watch_key"], now=NOW)
    with pytest.raises(ValueError, match="not on the record"):
        await eng.cancel_watch("no-such-watch", now=NOW)


@pytest.mark.asyncio
async def test_watch_creation_rules(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)
    eng = make_engine(store, box)
    # A settle too close to leave any time to call into refuses.
    with pytest.raises(ValueError, match="too close to watch"):
        await eng.create_watch(
            asset="BTC", line=100_000.0,
            settle_at=NOW + timedelta(seconds=60), now=NOW,
            source="desk", request_key="too-close")
    # The open-watch cap holds.
    keys = {}
    for index in range(MAX_OPEN_WATCHES):
        created = await _watch(eng, key=f"cap-{index}",
                               line=90_000.0 + index * 1000.0)
        keys[f"cap-{index}"] = created["watch_key"]
    with pytest.raises(ValueError, match="watches standing"):
        await _watch(eng, key="cap-overflow", line=80_000.0)
    # A repeat delivery of one submission is the same watch.
    first = await _watch(eng, key="cap-0", line=90_000.0)
    assert first["watch_key"] == keys["cap-0"]
    assert len(eng.recent_watches()) == MAX_OPEN_WATCHES


# ---------------------------------------------------------------------------
# The Desk door for watches and the board
# ---------------------------------------------------------------------------

class FakeDesk:
    """The worker's line endpoints, in-process (watch edition)."""

    def __init__(self, pending):
        self.pending = list(pending)
        self.results: dict[str, dict] = {}
        self.records: list[dict] = []
        self.boards: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        provided = request.headers.get("x-desk-signature") or ""
        assert provided == sign(SECRET, body), "unsigned bridge post"
        payload = json.loads(body)
        assert "sent_at" in payload
        path = request.url.path
        if path == "/line-pending":
            return httpx.Response(200, json={"requests": self.pending})
        if path == "/line-result":
            self.results[payload["id"]] = payload
            return httpx.Response(200, json={"ok": True})
        if path == "/line-record":
            self.records.append(payload["record"])
            return httpx.Response(200, json={"ok": True})
        if path == "/line-markets":
            self.boards.append(payload["board"])
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "not_found"})


def make_bridge(engine, desk: FakeDesk) -> TargetLineDeskBridge:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(desk.handler),
        base_url="https://desk.example")
    return TargetLineDeskBridge(
        engine, base_url="https://desk.example", secret=SECRET,
        client=client)


@pytest.mark.asyncio
async def test_desk_watch_lifecycle_through_the_bridge(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)
    eng = make_engine(store, box)
    start = {"id": "req-watch", "kind": "watch", "asset": "BTC",
             "line": 100_000.0, "settle": "30m", "market": None}
    desk = FakeDesk([start])
    bridge = make_bridge(eng, desk)
    assert await bridge.poll_once(now=NOW) == 1
    posted = desk.results["req-watch"]
    assert posted["status"] == "done"
    assert posted["decision"] == "watching"
    watch_key = posted["watch_key"]
    assert watch_key
    assert any("WATCHING" in line for line in posted["card"])
    assert eng.recent_watches()[0]["watch_key"] == watch_key
    # A repeat delivery of the same submission is the same watch.
    assert await bridge.poll_once(now=NOW) == 1
    assert desk.results["req-watch"]["watch_key"] == watch_key
    assert len(eng.recent_watches()) == 1
    # The record the Desk renders carries the watch and its state.
    record = await bridge.record_payload(now=NOW)
    assert record["watches"][0]["watch_key"] == watch_key
    assert record["watches"][0]["state"] == "watching"
    # Cancel through the bridge: a state change on the record.
    desk.pending = [{"id": "req-cancel", "kind": "cancel_watch",
                     "watch_id": watch_key}]
    assert await bridge.poll_once(now=NOW) == 1
    reply = desk.results["req-cancel"]
    assert reply["status"] == "done"
    assert eng.recent_watches()[0]["state"] == "cancelled"
    await bridge.aclose()


@pytest.mark.asyncio
async def test_bridge_publishes_the_market_board(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    box = RefBox(price=100_000.0, closes=closes)

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.50,
                               down_ask=0.52)

    eng = make_engine(store, box, polymarket_market=poly)
    desk = FakeDesk([])
    bridge = make_bridge(eng, desk)
    assert await bridge.publish_markets(now=NOW) is True
    assert len(desk.boards) == 1
    board = desk.boards[0]
    frames = {frame["id"]: frame
              for frame in board["assets"]["BTC"]["timeframes"]}
    assert frames["1h"]["markets"][0]["line"] == 99_000.0
    await bridge.aclose()
