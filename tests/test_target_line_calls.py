"""Owner target-line calls: the consult discipline and the grading.

The fixtures drive the engine with a fake composite read (the
production SpotReference combine shape) and fake venue reads, so
every verdict is checked against measured inputs only — the same
inputs the live path supplies.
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


def test_parse_market_ref_kalshi_decimal_strikes():
    # The standard above/below shape carries a DECIMAL strike —
    # the tickers the Desk board's pick flow fills in. Daily and
    # hourly closes, every coin's series, fractional strikes.
    for ticker in (
        "KXBTCD-26DEC3117-T49249.99",   # daily close
        "KXBTCD-26DEC3112-T49249.99",   # hourly close
        "KXETHD-26DEC3117-T3249.99",
        "KXSOLD-26DEC3117-T219.99",
        "KXXRPD-26DEC3117-T0.99",
    ):
        assert parse_market_ref(ticker) == \
            {"venue": "kalshi", "ref": ticker}
    # Case is normalized the same way as dotless tickers.
    assert parse_market_ref("kxbtcd-26dec3117-t49249.99") == \
        {"venue": "kalshi", "ref": "KXBTCD-26DEC3117-T49249.99"}
    # The loosening stops at the strike segment: a dot anywhere
    # else, a trailing dot, or a second dot stays unreadable.
    for bad in (
        "KXBTCD-26DEC31.17-T49249",
        "KXBTCD-26DEC3117-T49249.",
        "KXBTCD-26DEC3117-T.99",
        "KXBTCD-26DEC3117-T49249.99.5",
    ):
        assert "unreadable" in parse_market_ref(bad)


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
    assert row["grade_basis"] == "kalshi_result"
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


# ---------------------------------------------------------------------------
# Auto-follow: both venues found on their own, no named market
# ---------------------------------------------------------------------------

# A settle exactly on the hour: every Polymarket window (1h, 15m,
# 5m) ends there, and a Kalshi ladder expiring then can be found.
SETTLE = NOW + timedelta(hours=1)


def kalshi_ladder(*strikes: float, close: datetime = SETTLE,
                  expiration: str | None = None) -> list[dict]:
    """One Kalshi above/below event's open markets, venue-shaped."""
    markets = []
    for strike in strikes:
        ticker = f"KXBTCD-TEST-T{int(strike)}"
        market = {
            "ticker": ticker, "strike_type": "greater",
            "floor_strike": strike,
            "close_time": close.astimezone(UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "yes_ask_dollars": "0.40", "no_ask_dollars": "0.62",
            "result": "", "expiration_value": ""}
        if expiration is not None:
            market["result"] = "yes"
            market["expiration_value"] = expiration
        markets.append(market)
    return markets


def kalshi_http(markets_by_ticker: dict) -> httpx.AsyncClient:
    """The module's own Kalshi client, serving single markets."""

    def handler(request: httpx.Request) -> httpx.Response:
        ticker = request.url.path.rsplit("/", 1)[-1]
        market = markets_by_ticker.get(ticker)
        if market is None:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"market": market})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://x")


@pytest.mark.asyncio
async def test_auto_follow_finds_both_venues_and_labels_them(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)

    async def poly(asset, horizon, *, opened):
        # Only the hourly window is answered for; its line is the
        # owner's line, so its price is the verdict venue's.
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.50,
                               down_ask=0.52)

    async def series(ticker):
        assert ticker == "KXBTCD"
        return kalshi_ladder(97_000.0, 99_500.0)

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=poly, kalshi_series_markets=series)
    result = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    infos = {info["venue"]: info for info in result["venue_infos"]}
    assert set(infos) == {"polymarket", "kalshi"}
    # Polymarket's line IS the owner's line: it judges the verdict.
    assert infos["polymarket"]["matches"] is True
    assert result["venue"] == "polymarket"
    assert result["venue_side_price"] == 0.50
    # Kalshi's closest strike (99,500) is a different line: shown,
    # labeled with its own line, never gap-judged.
    assert infos["kalshi"]["matches"] is False
    assert infos["kalshi"]["gap"] is None
    card = "\n".join(result["card"])
    assert "Polymarket: 50¢ for the above side" in card
    assert "Kalshi: 40¢ for the above side for its own line $99,500" \
        in card
    # The row records both venues' lines and prices.
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    recorded = {v["venue"]: v
                for v in json.loads(row["venues_json"])}
    assert recorded["polymarket"]["line"] == 99_000.0
    assert recorded["kalshi"]["line"] == 99_500.0
    assert recorded["kalshi"]["up_price"] == 0.40
    # And the Desk record payload carries both venues.
    recent = eng.recent_calls()
    assert {v["venue"] for v in recent[0]["venues"]} == \
        {"polymarket", "kalshi"}


@pytest.mark.asyncio
async def test_auto_kalshi_same_line_strike_grades_on_kalshi(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    markets = kalshi_ladder(90_000.0, expiration="101500.00")
    by_ticker = {m["ticker"]: m for m in markets}

    async def series(ticker):
        return markets

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 kalshi_series_markets=series,
                 client=kalshi_http(by_ticker))
    result = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["venue"] == "kalshi"
    assert result["venue_side_price"] == 0.40
    assert await eng.settle(now=SETTLE + timedelta(minutes=1)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "kalshi_result"
    assert row["reference_at_settle"] == 101_500.0
    assert row["won"] == 1
    await eng.aclose()


@pytest.mark.asyncio
async def test_auto_nonmatching_lines_fall_back_to_blend(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    live = {"ref": reference(price=100_000.0, closes=closes)}

    async def reference_for(asset: str):
        return live["ref"]

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        # The venue's window line is 2% away from the owner's line.
        return SimpleNamespace(price_to_beat=92_000.0, up_ask=0.30,
                               down_ask=0.72)

    async def series(ticker):
        return kalshi_ladder(92_500.0)

    eng = TargetLineCalls(
        store, reference_for=reference_for, polymarket_market=poly,
        kalshi_series_markets=series)
    result = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    # Neither venue's line is the owner's: no gap, no venue price
    # recorded as the call's, both shown labeled with their lines.
    assert result["gap"] is None
    assert result["venue_side_price"] is None
    assert result["venue"] is None
    card = "\n".join(result["card"])
    assert "for its own line $92,000" in card
    assert "for its own line $92,500" in card
    live["ref"] = reference(price=101_000.0, closes=closes,
                            at=SETTLE + timedelta(minutes=1))
    assert await eng.settle(now=SETTLE + timedelta(minutes=1)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "blend_print_at_settle"
    assert row["won"] == 1


@pytest.mark.asyncio
async def test_auto_lookup_failure_still_answers_on_the_blend(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)

    async def poly(asset, horizon, *, opened):
        raise RuntimeError("venue down")

    async def series(ticker):
        raise RuntimeError("venue down")

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=poly, kalshi_series_markets=series)
    result = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["venue_infos"] == []
    assert result["venue"] is None
    assert eng.summary()["calls"] == 1


@pytest.mark.asyncio
async def test_named_market_takes_precedence_and_auto_fills_in(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    named = {"ticker": "KXBTCD-NAMED-1", "strike_type": "greater",
             "floor_strike": 90_000.0, "close_time": "x",
             "yes_ask_dollars": "0.40", "no_ask_dollars": "0.62",
             "result": "yes", "expiration_value": "101500.00"}

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=95_000.0, up_ask=0.30,
                               down_ask=0.72)

    async def series(ticker):  # pragma: no cover - must not be read
        raise AssertionError("auto Kalshi must not run when named")

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=poly, kalshi_series_markets=series,
                 client=kalshi_http({"KXBTCD-NAMED-1": named}))
    result = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=SETTLE,
        market_text="KXBTCD-NAMED-1", now=NOW)
    assert result["decision"] == "call"
    # The named Kalshi market identifies the Kalshi side; auto
    # Polymarket still fills in beside it.
    assert result["venue"] == "kalshi"
    assert result["venue_ref"] == "KXBTCD-NAMED-1"
    assert {i["venue"] for i in result["venue_infos"]} == \
        {"kalshi", "polymarket"}
    assert await eng.settle(now=SETTLE + timedelta(minutes=1)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "kalshi_result"
    await eng.aclose()


@pytest.mark.asyncio
async def test_named_decimal_strike_ticker_takes_precedence(store):
    """A named Kalshi ticker with a decimal strike — the standard
    above/below shape, and exactly what the Desk board's pick flow
    fills in — parses, is used as that venue's entry (auto Kalshi
    never runs for the venue), carries no "(could not be used)"
    note, and grades on the named market like the dotless case."""
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ticker = "KXBTCD-26DEC3120-T90000.25"
    named = {"ticker": ticker, "strike_type": "greater",
             "floor_strike": 90_000.25, "close_time": "x",
             "yes_ask_dollars": "0.40", "no_ask_dollars": "0.62",
             "result": "yes", "expiration_value": "101500.00"}

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=95_000.0, up_ask=0.30,
                               down_ask=0.72)

    async def series(ticker):  # pragma: no cover - must not be read
        raise AssertionError("auto Kalshi must not run when named")

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=poly, kalshi_series_markets=series,
                 client=kalshi_http({ticker: named}))
    result = await eng.request_call(
        asset="BTC", line=90_000.25, settle_at=SETTLE,
        market_text=ticker, now=NOW)
    assert result["decision"] == "call"
    assert result["venue"] == "kalshi"
    assert result["venue_ref"] == ticker
    assert not result["venue_unreadable"]
    assert "could not be used" not in "\n".join(result["card"])
    assert {i["venue"] for i in result["venue_infos"]} == \
        {"kalshi", "polymarket"}
    assert await eng.settle(now=SETTLE + timedelta(minutes=1)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "kalshi_result"
    assert row["won"] == 1
    await eng.aclose()


@pytest.mark.asyncio
async def test_auto_follow_both_doors_identical(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)

    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=99_000.0, up_ask=0.50,
                               down_ask=0.52)

    async def series(ticker):
        return kalshi_ladder(99_500.0)

    eng = engine(store, reference(price=100_000.0, closes=closes),
                 polymarket_market=poly, kalshi_series_markets=series)
    via_command = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    via_desk = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW,
        source="desk", request_key="desk-auto-1")
    assert via_desk["card"] == via_command["card"]
    repeat = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE,
        now=NOW + timedelta(minutes=2),
        source="desk", request_key="desk-auto-1")
    assert repeat["card"] == via_desk["card"]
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


@pytest.mark.asyncio
async def test_matched_venue_waits_for_its_published_result(store):
    """A venue-matched row must NOT fall back to the blend just
    because the venue has not published yet (live proof D,
    2026-12-31: the shipped settle graded a matched Polymarket
    call on the blend 11 seconds after settle). It stays pending
    until the venue publishes, then grades on the venue."""
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    markets = kalshi_ladder(90_000.0)  # unpublished: no result yet
    by_ticker = {m["ticker"]: m for m in markets}
    live = {"ref": reference(price=100_000.0, closes=closes)}

    async def reference_for(asset: str):
        return live["ref"]

    async def series(ticker):
        return markets

    eng = TargetLineCalls(
        store, reference_for=reference_for,
        kalshi_series_markets=series, client=kalshi_http(by_ticker))
    result = await eng.request_call(
        asset="BTC", line=90_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["venue"] == "kalshi"
    # The blend could grade this row right now (it reads 101,000,
    # above the line) — it must not: Kalshi owns this grade.
    live["ref"] = reference(price=101_000.0, closes=closes,
                             at=SETTLE + timedelta(minutes=1))
    assert await eng.settle(now=SETTLE + timedelta(minutes=1)) == 0
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] is None
    # The venue publishes; the next sweep grades on it.
    markets[0]["result"] = "yes"
    markets[0]["expiration_value"] = "101500.00"
    assert await eng.settle(now=SETTLE + timedelta(minutes=2)) == 1
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls").fetchone()
    assert row["grade_basis"] == "kalshi_result"
    assert row["reference_at_settle"] == 101_500.0
    assert row["won"] == 1
    await eng.aclose()
