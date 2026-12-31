"""Owner target-line calls: the profit bar.

The bar (owner order 2026-12-31) marks a CALL actionable only
when a venue whose line matches the owner's sells the called
side, the after-fee gap against that verdict venue reaches 5¢,
and RivaL's fair price sits in the money band (60–85¢) — the
zone where a correct call pays real money instead of pennies
against a near-dollar loss. It is a label: it never refuses a
call, never changes the verdict or the grading venue, and a
watch-fired call carries it like any other. The fixtures drive
the engine with a fake composite read and fake venue reads, and
each venue price is set relative to the fair price a first
venue-less consult actually measured, so every mark is checked
against the same numbers the live path would see.
"""
from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from parlay_bot.perpetuals.kalshi_updown import kalshi_fee
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.target_line_calls import (
    PROFIT_MIN_GAP_AFTER_FEE,
    TargetLineCalls,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 3:00 PM ET
SETTLE = NOW + timedelta(hours=1)  # on the hour: both venues align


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


async def _no_poly(asset, horizon, *, opened):
    return None


async def _no_series(ticker):
    return []


def engine(store, ref, **kwargs) -> TargetLineCalls:
    async def reference_for(asset: str):
        return ref

    kwargs.setdefault("polymarket_market", _no_poly)
    kwargs.setdefault("kalshi_series_markets", _no_series)
    return TargetLineCalls(store, reference_for=reference_for,
                           **kwargs)


async def measure_fair(store, ref, *, line: float,
                       settle_at: datetime) -> tuple[float, str]:
    """The fair side a venue-less consult measures for these
    inputs — the number every venue price below is set against."""
    eng = engine(store, ref)
    result = await eng.request_call(
        asset="BTC", line=line, settle_at=settle_at, now=NOW)
    assert result["decision"] == "call"
    return result["fair_side"], result["side"]


def kalshi_market(*, strike: float, yes: float, no: float,
                  close: datetime = SETTLE) -> dict:
    return {
        "ticker": f"KXBTCD-TEST-T{int(strike)}",
        "strike_type": "greater", "floor_strike": strike,
        "close_time": close.astimezone(UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "yes_ask_dollars": f"{yes:.2f}",
        "no_ask_dollars": f"{no:.2f}",
        "result": "", "expiration_value": ""}


def poly_at(line: float, *, up: float, down: float):
    async def poly(asset, horizon, *, opened):
        if horizon != 60:
            return None
        return SimpleNamespace(price_to_beat=line, up_ask=up,
                               down_ask=down)

    return poly


def row_for(store, call_key: str) -> dict:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_owner_line_calls "
            "WHERE call_key = ?", (call_key,)).fetchone()
    return dict(row)


# ---------------------------------------------------------------------------
# The bar itself
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_actionable_call_carries_the_mark_everywhere(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    fair, side = await measure_fair(store, ref, line=99_000.0,
                                    settle_at=SETTLE)
    assert side == "above"
    assert 0.62 <= fair <= 0.83  # the fixture lands in the band
    up = fair - 0.10  # a 10¢ raw gap; the 1h fee is a fifth of a cent
    eng = engine(store, ref, polymarket_market=poly_at(
        99_000.0, up=up, down=0.30))
    result = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["actionable"] is True
    assert result["profit_reason"] is None
    # The ranking prices the one matching venue after its fee,
    # and agrees with the verdict's own after-fee edge.
    ranking = result["profit_ranking"]
    assert len(ranking) == 1 and ranking[0]["venue"] == "polymarket"
    fee = polymarket_fee(up, polymarket_scheduled_fee_rate(
        asset="BTC", horizon=60, issued_at=NOW))
    assert ranking[0]["edge_after_fee"] == pytest.approx(
        fair - up - fee)
    assert ranking[0]["edge_after_fee"] >= PROFIT_MIN_GAP_AFTER_FEE
    assert ranking[0]["edge_after_fee"] == pytest.approx(
        result["edge_after_fee"])
    card = "\n".join(result["card"])
    assert "**ACTIONABLE**" in card
    assert "Polymarket:" in card and "after its fee" in card
    # The row and the Desk record payload carry the same mark.
    row = row_for(store, result["call_key"])
    assert row["actionable"] == 1 and row["profit_reason"] is None
    recent = {item["call_key"]: item
              for item in eng.recent_calls()}
    item = recent[result["call_key"]]
    assert item["actionable"] == 1
    assert item["profit_reason"] is None
    assert item["profit_reason_text"] is None
    # Both doors render the identical marked card, and a repeat
    # Desk delivery rebuilds it from the stored row unchanged.
    via_desk = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW,
        source="desk", request_key="desk-profit-1")
    assert via_desk["card"] == result["card"]
    repeat = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE,
        now=NOW + timedelta(minutes=2),
        source="desk", request_key="desk-profit-1")
    assert repeat["call_key"] == via_desk["call_key"]
    assert repeat["card"] == via_desk["card"]
    assert eng.summary()["requests"] == 3


@pytest.mark.asyncio
async def test_no_venue_price_is_not_actionable(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    eng = engine(store, ref)
    result = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["actionable"] is False
    assert result["profit_reason"] == "no_venue_price"
    assert result["profit_ranking"] == []
    card = "\n".join(result["card"])
    assert "**NOT ACTIONABLE** — No venue price to buy at" in card
    row = row_for(store, result["call_key"])
    assert row["actionable"] == 0
    assert row["profit_reason"] == "no_venue_price"
    recent = eng.recent_calls()
    assert recent[0]["profit_reason_text"] == \
        "No venue price to buy at for this line."


@pytest.mark.asyncio
async def test_gap_under_five_cents_after_fees_is_not_actionable(
        store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    fair, _side = await measure_fair(store, ref, line=99_000.0,
                                     settle_at=SETTLE)
    up = fair - 0.03  # 3¢ of raw gap: a call, but under the bar
    eng = engine(store, ref, polymarket_market=poly_at(
        99_000.0, up=up, down=0.30))
    result = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert 0 < result["edge_after_fee"] < PROFIT_MIN_GAP_AFTER_FEE
    assert result["actionable"] is False
    assert result["profit_reason"] == "gap_too_small"
    card = "\n".join(result["card"])
    assert "**NOT ACTIONABLE** — The gap is under 5¢ after " \
        "the venue's fee." in card
    row = row_for(store, result["call_key"])
    assert row["profit_reason"] == "gap_too_small"


@pytest.mark.asyncio
async def test_price_outside_the_money_band_is_not_actionable(
        store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    fair, _side = await measure_fair(store, ref, line=98_000.0,
                                     settle_at=SETTLE)
    # The fixture lands above the band but below already-decided:
    # the band reason, not the flag, is what the bar answers.
    assert 0.86 <= fair <= 0.94
    up = fair - 0.20  # a fat gap — the band is the only failure
    eng = engine(store, ref, polymarket_market=poly_at(
        98_000.0, up=up, down=0.10))
    result = await eng.request_call(
        asset="BTC", line=98_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    assert result["already_decided"] == 0
    assert result["edge_after_fee"] >= PROFIT_MIN_GAP_AFTER_FEE
    assert result["actionable"] is False
    assert result["profit_reason"] == "outside_money_band"
    card = "\n".join(result["card"])
    assert "**NOT ACTIONABLE** — The price is outside the " \
        "money band (60¢ to 85¢)." in card


@pytest.mark.asyncio
async def test_ranking_prefers_the_better_fee_venue(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    fair, _side = await measure_fair(store, ref, line=99_000.0,
                                     settle_at=SETTLE)
    assert 0.62 <= fair <= 0.83
    # Kalshi sells the side cheaper (the better raw price) but
    # its taker fee is the heavier one; Polymarket's raw price is
    # worse, its fee a fifth of a cent — after fees Polymarket
    # leaves more, so it must rank first.
    kalshi_yes = round(fair - 0.10, 2)
    poly_up = fair - 0.09
    kalshi_edge = fair - kalshi_yes - kalshi_fee(kalshi_yes)
    poly_edge = fair - poly_up - polymarket_fee(
        poly_up, polymarket_scheduled_fee_rate(
            asset="BTC", horizon=60, issued_at=NOW))
    assert kalshi_yes < poly_up  # the worse raw price is Poly's
    assert poly_edge > kalshi_edge >= PROFIT_MIN_GAP_AFTER_FEE

    async def series(ticker):
        assert ticker == "KXBTCD"
        return [kalshi_market(strike=99_000.0, yes=kalshi_yes,
                              no=round(1.02 - kalshi_yes, 2))]

    eng = engine(store, ref,
                 polymarket_market=poly_at(99_000.0, up=poly_up,
                                           down=0.30),
                 kalshi_series_markets=series)
    result = await eng.request_call(
        asset="BTC", line=99_000.0, settle_at=SETTLE, now=NOW)
    assert result["decision"] == "call"
    # The verdict (and grading) venue is Kalshi — the tie on line
    # distance breaks its way — and the ranking does not move it.
    assert result["venue"] == "kalshi"
    ranking = result["profit_ranking"]
    assert [entry["venue"] for entry in ranking] == \
        ["polymarket", "kalshi"]
    assert ranking[0]["edge_after_fee"] == pytest.approx(poly_edge)
    assert ranking[1]["edge_after_fee"] == \
        pytest.approx(kalshi_edge)
    # The mark answers to the verdict venue (Kalshi's edge also
    # clears the bar, and the fair price is in the band).
    assert result["actionable"] is True
    card = "\n".join(result["card"])
    assert "Best price: Polymarket —" in card
    assert "after fees" in card


@pytest.mark.asyncio
async def test_no_call_carries_no_profit_mark(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.0005)
    ref = reference(price=100_000.0, closes=closes)
    eng = engine(store, ref)
    result = await eng.request_call(
        asset="BTC", line=100_000.0,
        settle_at=NOW + timedelta(minutes=5), now=NOW)
    assert result["decision"] == "no_call"
    assert result["reason"] == "near_tie"
    # A refusal already carries its own reason: no profit mark on
    # the result, the card, or the row.
    assert result["actionable"] is None
    assert result["profit_reason"] is None
    card = "\n".join(result["card"])
    assert "ACTIONABLE" not in card
    row = row_for(store, result["call_key"])
    assert row["actionable"] == 0 and row["profit_reason"] is None


# ---------------------------------------------------------------------------
# Watch mode: the fired call carries its mark
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watch_fired_call_carries_its_profit_mark(store):
    closes = closes_around(100_000.0, per_minute_sigma=0.002)
    ref = reference(price=100_000.0, closes=closes)
    settle = NOW + timedelta(minutes=30)
    fair, _side = await measure_fair(store, ref, line=99_000.0,
                                     settle_at=settle)
    assert 0.62 <= fair <= 0.83
    notice = {"value": None}

    async def poly(asset, horizon, *, opened):
        return notice["value"]

    async def series(ticker):
        return []

    eng = engine(store, ref, polymarket_market=poly,
                 kalshi_series_markets=series)
    # The venue appears with a price 12¢ under the fair price:
    # when the watch evaluates, the consult is a call in the
    # honest band with a fat after-fee gap — it fires, marked.
    notice["value"] = SimpleNamespace(
        price_to_beat=99_000.0, up_ask=fair - 0.12, down_ask=0.30)
    watch = await eng.create_watch(
        asset="BTC", line=99_000.0, settle_at=settle, now=NOW,
        source="desk", request_key="watch-profit-1")
    counts = await eng.evaluate_watches(now=NOW)
    assert counts["fired"] == 1
    rows = [item for item in eng.recent_calls()
            if item.get("watch_key") == watch["watch_key"]]
    assert len(rows) == 1
    fired = rows[0]
    assert fired["actionable"] == 1
    assert fired["profit_reason"] is None
    row = row_for(store, fired["call_key"])
    assert row["actionable"] == 1 and row["profit_reason"] is None
    evidence = json.loads(row["evidence_json"])
    assert evidence["card_context"]["profit"]["actionable"] is True
