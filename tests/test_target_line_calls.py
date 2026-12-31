"""Owner target-line calls: the consult discipline and the grading.

The fixtures drive the engine with a fake composite read (the
production SpotReference combine shape) and fake venue reads, so
every verdict is checked against measured inputs only — the same
inputs the live path supplies.
"""
from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from parlay_bot.perpetuals.target_line_calls import (
    ALREADY_DECIDED_MIN_SIDE,
    TargetLineCalls,
    decide,
    parse_market_ref,
    parse_settle,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 3:00 PM ET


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


def engine(store, ref, **kwargs) -> TargetLineCalls:
    async def reference_for(asset: str):
        return ref

    return TargetLineCalls(store, reference_for=reference_for, **kwargs)


@pytest.fixture()
def store(tmp_path):
    store = SQLiteHotStore(tmp_path / "owner_line.sqlite")
    yield store
    store.close()


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def test_parse_settle_durations_and_clock_times():
    assert parse_settle("30m", now=NOW) == NOW + timedelta(minutes=30)
    assert parse_settle("2h", now=NOW) == NOW + timedelta(hours=2)
    assert parse_settle("45", now=NOW) == NOW + timedelta(minutes=45)
    # 4:00 PM ET is an hour ahead of the 3:00 PM ET fixture instant.
    assert parse_settle("4:00 PM", now=NOW) == NOW + timedelta(hours=1)
    # 2:00 PM ET has passed today, so it lands tomorrow.
    assert parse_settle("2:00 PM", now=NOW) == NOW + timedelta(hours=23)
    assert parse_settle("16:00", now=NOW) == NOW + timedelta(hours=1)
    with pytest.raises(ValueError):
        parse_settle("whenever", now=NOW)
    with pytest.raises(ValueError):
        parse_settle("", now=NOW)


def test_parse_market_ref_shapes():
    opened = 1798671600
    ref = parse_market_ref(
        f"https://polymarket.com/event/btc-updown-5m-{opened}")
    assert ref["venue"] == "polymarket" and ref["asset"] == "BTC"
    assert ref["horizon"] == 5
    assert ref["opened"] == datetime.fromtimestamp(opened, UTC)
    ref = parse_market_ref(f"eth-updown-1h-{opened}")
    assert ref["horizon"] == 60 and ref["asset"] == "ETH"
    ref = parse_market_ref("KXBTC15M-26DEC301715-15")
    assert ref == {"venue": "kalshi", "ref": "KXBTC15M-26DEC301715-15"}
    assert parse_market_ref("") is None
    assert parse_market_ref(None) is None
    assert "unreadable" in parse_market_ref("some random text")


# ---------------------------------------------------------------------------
# The consult
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_far_line_with_time_left_is_a_call(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    assert result["decision"] == "call"
    assert result["side"] == "above"
    assert result["fair_side"] > 0.99
    assert any("CALL: ABOVE" in line for line in result["card"])
    summary = eng.summary()
    assert summary["requests"] == 1 and summary["calls"] == 1


@pytest.mark.asyncio
async def test_line_at_the_price_near_expiry_refuses(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    result = await eng.request_call(
        asset="BTC", line=100_000.0,
        settle_at=NOW + timedelta(minutes=5), now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "near_tie"
    assert eng.summary()["no_calls"] == 1


@pytest.mark.asyncio
async def test_stale_blend_refuses(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    stale = reference(price=100_000.0, closes=closes,
                      at=NOW - timedelta(seconds=120))
    eng = engine(store, stale)
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "stale_read"
    eng = engine(store, None)
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "stale_read"


@pytest.mark.asyncio
async def test_too_close_to_settle_refuses(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(seconds=30), now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "too_late"


@pytest.mark.asyncio
async def test_polymarket_price_must_clear_the_fee(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    opened = NOW - timedelta(minutes=1)
    slug = f"btc-updown-5m-{int(opened.timestamp())}"
    url = f"https://polymarket.com/event/{slug}"

    async def cheap(asset, horizon, *, opened):
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.50,
                               down_ask=0.52)

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=cheap)
    result = await eng.request_call(
        asset="BTC", line=99_000.0,
        settle_at=NOW + timedelta(minutes=30), market_text=url, now=NOW)
    assert result["decision"] == "call"
    assert result["venue_side_price"] == 0.50
    assert result["edge_after_fee"] > 0

    async def dear(asset, horizon, *, opened):
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.99,
                               down_ask=0.02)

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=dear)
    result = await eng.request_call(
        asset="BTC", line=99_000.0,
        settle_at=NOW + timedelta(minutes=30), market_text=url, now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "no_room_after_fees"


@pytest.mark.asyncio
async def test_venue_line_mismatch_is_context_never_a_gap(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    opened = NOW - timedelta(minutes=1)
    slug = f"btc-updown-5m-{int(opened.timestamp())}"

    async def other_line(asset, horizon, *, opened):
        # The venue's own line is 95k; the owner asked about 90k.
        return SimpleNamespace(price_to_beat=95_000.0, up_ask=0.01,
                               down_ask=0.99)

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=other_line)
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), market_text=slug, now=NOW)
    # The cheap venue price is for a DIFFERENT line: it must not
    # manufacture a call, and no gap may be recorded from it.
    assert result["gap"] is None
    assert result["venue_side_price"] is None
    assert result["venue_info"]["matches"] is False


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_blend_print_grades_a_known_case(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    live = {"ref": reference(price=100_000.0, closes=closes)}

    async def reference_for(asset: str):
        return live["ref"]

    eng = TargetLineCalls(store, reference_for=reference_for)
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(minutes=10), now=NOW)
    assert result["decision"] == "call"
    assert await eng.settle(now=NOW + timedelta(minutes=5)) == 0
    # The settle moment passes with the price still above the line.
    live["ref"] = reference(price=101_000.0, closes=closes,
                            at=NOW + timedelta(minutes=11))
    assert await eng.settle(now=NOW + timedelta(minutes=11)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "blend_print_at_settle"
    assert row["outcome_up"] == 1 and row["won"] == 1
    # Exactly once: a second sweep grades nothing again.
    assert await eng.settle(now=NOW + timedelta(minutes=12)) == 0


@pytest.mark.asyncio
async def test_kalshi_published_value_grades_the_line(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    payload = {"market": {
        "ticker": "KXBTC-TEST-1", "yes_ask_dollars": "0.40",
        "no_ask_dollars": "0.62", "floor_strike": 90_000.0,
        "result": "yes", "expiration_value": "101500.00"}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/markets/KXBTC-TEST-1")
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://x")
    eng = engine(store, reference(price=100_000.0, closes=closes),
                 client=client)
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(minutes=30),
        market_text="KXBTC-TEST-1", now=NOW)
    assert result["decision"] == "call"
    assert result["venue"] == "kalshi"
    assert result["venue_side_price"] == 0.40
    assert await eng.settle(now=NOW + timedelta(minutes=31)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "venue_published_value"
    assert row["reference_at_settle"] == 101_500.0
    assert row["won"] == 1
    await eng.aclose()


@pytest.mark.asyncio
async def test_no_calls_are_graded_too(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    live = {"ref": reference(price=100_000.0, closes=closes)}

    async def reference_for(asset: str):
        return live["ref"]

    eng = TargetLineCalls(store, reference_for=reference_for)
    result = await eng.request_call(
        asset="BTC", line=100_000.0,
        settle_at=NOW + timedelta(minutes=10), now=NOW)
    assert result["decision"] == "no_call"
    live["ref"] = reference(price=99_000.0, closes=closes,
                            at=NOW + timedelta(minutes=11))
    assert await eng.settle(now=NOW + timedelta(minutes=11)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    # The refusal is on the record with what would have happened:
    # the price finished below the line, and no win is claimed.
    assert row["outcome_up"] == 0 and row["won"] is None


# ---------------------------------------------------------------------------
# The Desk door: source marking + request-key exactly-once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_desk_request_is_marked_and_never_double_logged(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    first = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW,
        source="desk", request_key="desk-req-1")
    assert first["decision"] == "call"
    # A repeat delivery of the same Desk request answers with the
    # stored card and logs nothing new.
    second = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2),
        now=NOW + timedelta(minutes=3),
        source="desk", request_key="desk-req-1")
    assert second["call_key"] == first["call_key"]
    assert second["card"] == first["card"]
    summary = eng.summary()
    assert summary["requests"] == 1 and summary["calls"] == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["source"] == "desk"
    assert row["request_key"] == "desk-req-1"


@pytest.mark.asyncio
async def test_command_requests_default_to_the_discord_door(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    recent = eng.recent_calls()
    assert len(recent) == 1
    assert recent[0]["source"] == "discord"
    assert recent[0]["decision"] == "call"
    assert recent[0]["won"] is None  # ungraded until settle


# ---------------------------------------------------------------------------
# The already-decided guard: a label on a standing call, never a refusal
# ---------------------------------------------------------------------------

def _decide(fair_up: float) -> dict:
    return decide(
        fair_up=fair_up, spot=100_000.0, line=90_000.0,
        seconds_left=3600.0, reference_age_seconds=1.0,
        venue=None, asset="BTC", issued_at=NOW)


def test_decide_flags_at_and_beyond_the_line_only():
    assert ALREADY_DECIDED_MIN_SIDE == 0.95
    for fair_up in (0.95, 0.96, 0.999):
        verdict = _decide(fair_up)
        assert verdict["decision"] == "call"
        assert verdict["already_decided"] is True
    verdict = _decide(0.94)
    assert verdict["decision"] == "call"
    assert verdict["already_decided"] is False
    # A refusal never carries the flag: it labels standing calls.
    verdict = _decide(0.55)
    assert verdict["decision"] == "no_call"
    assert verdict["already_decided"] is False


@pytest.mark.asyncio
async def test_already_decided_call_is_flagged_on_card_and_row(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    result = await eng.request_call(
        asset="BTC", line=90_000.0,
        settle_at=NOW + timedelta(hours=2), now=NOW)
    assert result["decision"] == "call"
    assert result["fair_side"] >= ALREADY_DECIDED_MIN_SIDE
    assert result["already_decided"] == 1
    card = result["card"]
    call_at = next(i for i, text in enumerate(card)
                   if "CALL: ABOVE" in text)
    assert "ALREADY DECIDED" in card[call_at + 1]
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["already_decided"] == 1
    # The Desk record payload carries the flag beside the call.
    recent = eng.recent_calls()
    assert recent[0]["already_decided"] == 1
    # It still counts as a call — the flag is a label, not a refusal.
    summary = eng.summary()
    assert summary["requests"] == 1 and summary["calls"] == 1


@pytest.mark.asyncio
async def test_call_below_the_line_has_no_flag(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    result = await eng.request_call(
        asset="BTC", line=98_300.0,
        settle_at=NOW + timedelta(minutes=30), now=NOW)
    assert result["decision"] == "call"
    assert 0.90 < result["fair_side"] < ALREADY_DECIDED_MIN_SIDE
    assert result["already_decided"] == 0
    assert not any("ALREADY DECIDED" in text
                   for text in result["card"])
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["already_decided"] == 0


@pytest.mark.asyncio
async def test_both_doors_flag_identically_and_repeat_stays_flagged(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    settle = NOW + timedelta(hours=2)
    via_command = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=settle, now=NOW)
    via_desk = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=settle, now=NOW,
        source="desk", request_key="desk-req-flagged")
    assert via_command["already_decided"] == 1
    assert via_desk["already_decided"] == 1
    assert via_desk["card"] == via_command["card"]
    # A repeat Desk delivery rebuilds the flagged card from the
    # stored row and logs nothing new.
    repeat = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=settle,
        now=NOW + timedelta(minutes=3),
        source="desk", request_key="desk-req-flagged")
    assert repeat["call_key"] == via_desk["call_key"]
    assert repeat["card"] == via_desk["card"]
    assert any("ALREADY DECIDED" in text for text in repeat["card"])
    assert eng.summary()["requests"] == 2


@pytest.mark.asyncio
async def test_unknown_door_is_not_a_request(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    eng = engine(store, reference(price=100_000.0, closes=closes))
    with pytest.raises(ValueError):
        await eng.request_call(
            asset="BTC", line=90_000.0,
            settle_at=NOW + timedelta(hours=2), now=NOW,
            source="carrier-pigeon")
    assert eng.summary()["requests"] == 0
