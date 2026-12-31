"""The Desk-face door for owner target-line calls.

A fake Desk worker (httpx MockTransport) queues line requests the
way the real worker does; the bridge must answer each one through
the SAME engine the /line command consults — identical verdicts on
identical inputs, the family's rows marked source='desk', and a
repeat delivery of one request never logging a second row.
"""
from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from parlay_bot.perpetuals.target_line_calls import TargetLineCalls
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


def reference(*, price: float, closes: list[float],
              at: datetime = NOW) -> dict:
    return {"price": price, "closes": closes, "at": at,
            "sources": {"coinbase": {}, "kraken": {}, "gemini": {}},
            "reference_label": "median of 3+ USD spot exchanges"}


@pytest.fixture()
def store(tmp_path):
    store = SQLiteHotStore(tmp_path / "owner_line.sqlite")
    yield store
    store.close()


def make_engine(store, ref) -> TargetLineCalls:
    async def reference_for(asset: str):
        return ref

    return TargetLineCalls(store, reference_for=reference_for)


class FakeDesk:
    """The worker's line endpoints, in-process.

    ``pending`` is what /line-pending hands out (the test controls
    redelivery by leaving a request in the list); /line-result and
    /line-record posts are captured for assertion. Every post must
    carry the line signature over its exact bytes.
    """

    def __init__(self, pending):
        self.pending = list(pending)
        self.results: dict[str, dict] = {}
        self.records: list[dict] = []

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
        return httpx.Response(404, json={"error": "not_found"})


def make_bridge(engine, desk: FakeDesk) -> TargetLineDeskBridge:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(desk.handler),
        base_url="https://desk.example")
    return TargetLineDeskBridge(
        engine, base_url="https://desk.example", secret=SECRET,
        client=client)


FAR_REQUEST = {"id": "req-far", "asset": "BTC", "line": 90_000.0,
               "settle": "2h", "market": None}
NEAR_REQUEST = {"id": "req-near", "asset": "BTC", "line": 100_000.0,
                "settle": "5m", "market": None}


@pytest.mark.asyncio
async def test_desk_call_matches_the_command_verdict(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    desk = FakeDesk([FAR_REQUEST])
    bridge = make_bridge(make_engine(store, ref), desk)
    assert await bridge.poll_once(now=NOW) == 1
    posted = desk.results["req-far"]
    assert posted["status"] == "done"
    assert posted["decision"] == "call"
    assert any("CALL: ABOVE" in line for line in posted["card"])
    # The same inputs through the command door reach the identical
    # verdict (and log their own discord-door row beside the Desk one).
    direct = await make_engine(store, ref).request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    assert direct["decision"] == posted["decision"]
    assert direct["side"] == "above"
    assert direct["card"] == posted["card"]
    # The Desk row is on the one family record, marked as Desk.
    recent = make_engine(store, ref).recent_calls()
    desk_rows = [r for r in recent if r["source"] == "desk"]
    assert len(desk_rows) == 1
    assert desk_rows[0]["decision"] == "call"
    await bridge.aclose()


@pytest.mark.asyncio
async def test_desk_refusal_matches_and_logs_once(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    desk = FakeDesk([NEAR_REQUEST])
    engine = make_engine(store, ref)
    bridge = make_bridge(engine, desk)
    assert await bridge.poll_once(now=NOW) == 1
    posted = desk.results["req-near"]
    assert posted["status"] == "done"
    assert posted["decision"] == "no_call"
    assert any("NO CALL" in line for line in posted["card"])
    assert engine.summary()["requests"] == 1
    assert engine.recent_calls()[0]["source"] == "desk"
    await bridge.aclose()


@pytest.mark.asyncio
async def test_repeat_delivery_never_double_logs(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    # The worker re-offers the same request (its first result post
    # was lost, say); the bridge answers again from the stored row.
    desk = FakeDesk([FAR_REQUEST])
    engine = make_engine(store, ref)
    bridge = make_bridge(engine, desk)
    assert await bridge.poll_once(now=NOW) == 1
    first_card = desk.results["req-far"]["card"]
    assert await bridge.poll_once(now=NOW + timedelta(minutes=1)) == 1
    assert desk.results["req-far"]["card"] == first_card
    assert engine.summary()["requests"] == 1
    await bridge.aclose()


@pytest.mark.asyncio
async def test_unparseable_request_is_answered_not_logged(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    bad = {"id": "req-bad", "asset": "BTC", "line": 90_000.0,
           "settle": "whenever", "market": None}
    desk = FakeDesk([bad])
    engine = make_engine(store, ref)
    bridge = make_bridge(engine, desk)
    assert await bridge.poll_once(now=NOW) == 1
    posted = desk.results["req-bad"]
    assert posted["status"] == "error"
    assert engine.summary()["requests"] == 0
    await bridge.aclose()


@pytest.mark.asyncio
async def test_record_sync_posts_the_family_record(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    desk = FakeDesk([FAR_REQUEST])
    engine = make_engine(store, ref)
    bridge = make_bridge(engine, desk)
    await bridge.poll_once(now=NOW)
    assert await bridge.sync_record(now=NOW) is True
    assert len(desk.records) == 1
    record = desk.records[0]
    assert record["summary"]["requests"] == 1
    assert record["calls"][0]["source"] == "desk"
    # Unchanged record: no second post.
    assert await bridge.sync_record(
        now=NOW + timedelta(minutes=1)) is False
    assert len(desk.records) == 1
    await bridge.aclose()
