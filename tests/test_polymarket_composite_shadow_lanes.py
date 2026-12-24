"""Fire-offset test lanes (pre-registered 2026-12-24,
rival-fire-offset-test-preregistration-20261223): the composite
shadow also records the fires of the +30 s / +60 s / +180 s
earliest-fire trigger variants alongside the +120 s base control,
each under its own trigger-model identity, and grades them per
lane with the shadow's own settlement math plus the paired
same-window comparison against the control. The lanes are shadow
rows only: nothing live reads them."""
import hashlib
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app import polymarket_watch as poly
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_composite_shadow import (
    OFFSET_CONTROL_MODEL,
    OFFSET_LANES,
    CompositeShadowRecorder,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
from parlay_bot.perpetuals.polymarket_tournament import (
    PolymarketTournamentRecorder,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    EARLY30_MODEL,
    VARIANTS_BY_MODEL,
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "a" * 64
SOURCE = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
EARLY60 = "polymarket-desk-trigger-early60-v1"
LATE180 = "polymarket-desk-trigger-late180-v1"

DAY1 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
DAY2 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _store(tmp_path):
    store = SQLiteHotStore(str(tmp_path / "hot.sqlite3"))
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    measurement = TriggerLearnerMeasurement(store)
    measurement.initialize()
    composed = PolymarketComposedEngine(store)
    composed.initialize()
    fullctx = PolymarketFullContextChallenger(store)
    fullctx.initialize()
    research = PolymarketResearch(store)
    research.initialize()
    tournament = PolymarketTournamentRecorder(store)
    tournament.initialize()
    shadow = CompositeShadowRecorder(store)
    shadow.initialize()
    return store, challenger, composed, tournament, shadow


def _now(day):
    return day + timedelta(seconds=30)


def _slug(day):
    return f"btc-updown-5m-{int(day.timestamp())}"


def _notice(day, **overrides):
    start = day
    notice = poly.PolymarketNotice(
        asset="BTC", horizon=5, slug=_slug(day),
        issued=start, expires=start + timedelta(minutes=5),
        quote_at=_now(day), received_at=_now(day),
        up_ask=.60, down_ask=.42,
        up_average_ask=.61, down_average_ask=.43,
        condition_id=CONDITION, up_token_id="1" * 60,
        down_token_id="2" * 60, resolution_source=SOURCE,
        price_to_beat=65000.,
        rules="This market uses Chainlink BTC/USD 60-second TWAP "
              "at open and close.")
    return replace(notice, **overrides) if overrides else notice


def _candles(now, *, drift=0.0004, count=11, start_price=64900.):
    last = int(now.timestamp()) // 60 * 60 - 60
    rows = []
    price = start_price
    for i in range(count):
        t = last - (count - 1 - i) * 60
        open_ = price
        price = price * math.exp(drift)
        rows.append((t, open_, price))
    return rows


def _composite(now, *, price=65100.):
    candles = _candles(now)
    return {
        "price": price, "open": 64950.0,
        "closes": [c for _t, _o, c in candles],
        "at": now - timedelta(seconds=2),
        "sources": {
            "coinbase": {"price": price, "at": now.isoformat(),
                         "clock": "book"},
            "bitstamp": {"price": price, "at": now.isoformat(),
                         "clock": "book"},
            "gemini": {"price": price, "at": now.isoformat(),
                       "clock": "http-snapshot"},
        },
        "candles": candles,
    }


def _fire(day, model, *, direction="UP", entry=0.60):
    ws = int(day.timestamp())
    return {
        "trigger_model": model, "slug": _slug(day),
        "condition_id": CONDITION, "asset": "BTC", "horizon": 5,
        "resolution_source": SOURCE,
        "issued_at": datetime.fromtimestamp(ws + 30, UTC),
        "direction": direction, "entry_price": entry,
    }


def _seed_weights(store, *, bias=2.0, updates=150):
    weights = [0.0] * 21
    weights[0] = bias
    encoded = canonical(weights)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_fullctx_weights
               (asset,horizon,resolution_source,model_version,
                weights_json,weights_sha256,updates,trained_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT DO NOTHING""",
            ("BTC", 5, SOURCE, LEARNER_MODEL, encoded,
             hashlib.sha256(encoded.encode()).hexdigest(), updates,
             _now(DAY1).isoformat()),
        )


def _outcome(store, day, *, direction="UP"):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (_slug(day), CONDITION, direction,
             (_now(day) + timedelta(minutes=6)).isoformat(),
             (_now(day) + timedelta(minutes=6)).isoformat(),
             "cd" * 32, "{}"),
        )


def _shadow_rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_composite_shadow_decisions"
        ).fetchall()


def _count(store, table):
    with store.connect() as conn:
        return int(conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


def _record(shadow, day, model, **fire_kwargs):
    return shadow.record_for_fire(
        fire=_fire(day, model, **fire_kwargs), notice=_notice(day),
        composite=_composite(_now(day)), now=_now(day))


def _expected_net(*, entry, won, decided_at):
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=5, issued_at=decided_at)
    return (1.0 if won else 0.0) - entry - polymarket_fee(entry, rate)


# ---- the lane matrix ---------------------------------------------------

def test_offset_lanes_are_one_setting_variants_of_the_base():
    assert OFFSET_LANES == {
        EARLY30_MODEL: 30,
        EARLY60: 60,
        BASE_MODEL: 120,
        LATE180: 180,
    }
    assert OFFSET_CONTROL_MODEL == BASE_MODEL
    for model, offset in OFFSET_LANES.items():
        variant = VARIANTS_BY_MODEL[model]
        assert variant.min_elapsed_s == offset
        # Exactly one setting off the base rule — the same
        # one-setting doctrine the S1b matrix is held to (the
        # control lane IS the base rule: zero settings off).
        changed = [
            field for field in (
                "min_elapsed_s", "min_displacement", "max_mid",
                "min_remaining_s", "windows")
            if getattr(variant, field) != getattr(BASE_VARIANT, field)]
        assert changed == (
            [] if model == BASE_MODEL else ["min_elapsed_s"]), model
    assert EARLY30_MODEL == "polymarket-desk-trigger-early30-v1"


# ---- recording ---------------------------------------------------------

def test_lane_rows_record_under_their_own_model(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)  # P(up) ~ 0.88 -> agree with UP
    assert _record(shadow, DAY1, BASE_MODEL) == "ok"
    assert _record(shadow, DAY1, EARLY60) == "ok"
    assert _record(shadow, DAY1, EARLY30_MODEL) == "ok"
    rows = _shadow_rows(store)
    assert len(rows) == 3
    assert {row["trigger_model"] for row in rows} == {
        BASE_MODEL, EARLY60, EARLY30_MODEL}
    assert all(row["decision"] == "agree" for row in rows)
    # Exactly-once is per (trigger_model, slug): a second record of
    # the same lane's fire is a duplicate and changes nothing.
    assert _record(shadow, DAY1, EARLY60) == "duplicate"
    assert len(_shadow_rows(store)) == 3


def test_lane_rows_write_only_the_shadow_table(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    composed_before = _count(store, "rival_poly_composed_decisions")
    reads_before = _count(store, "rival_poly_trigger_learner_reads")
    _record(shadow, DAY1, EARLY60)
    _record(shadow, DAY1, LATE180)
    assert _count(store, "rival_poly_composed_decisions") \
        == composed_before
    assert _count(store, "rival_poly_trigger_learner_reads") \
        == reads_before


# ---- grading -----------------------------------------------------------

def test_lane_summary_control_matches_pooled_summary(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    day3 = DAY2 + timedelta(days=1)
    for day in (DAY1, DAY2, day3):
        assert _record(shadow, day, BASE_MODEL) == "ok"
        _outcome(store, day, direction="UP")
    pooled = shadow.summary()["scopes"]["BTC-5m"]
    control = shadow.lane_summary()["lanes"][BASE_MODEL]
    assert control["control"] is True
    assert control["offset_seconds"] == 120
    scope = control["scopes"]["BTC-5m"]
    assert scope["settled_agrees"] == pooled["settled_agrees"] == 3
    assert scope["settled_days"] == pooled["settled_days"] == 3
    assert scope["mean_net_cents"] == pytest.approx(
        pooled["mean_net_cents"])
    assert scope["day_clustered_ci95_low_cents"] == pytest.approx(
        pooled["day_clustered_ci95_low_cents"])
    assert scope["brier"] == pytest.approx(pooled["brier"])
    assert scope["halves_settled"] == pooled["halves_settled"]
    net = _expected_net(entry=0.60, won=True, decided_at=_now(DAY1))
    assert scope["halves_mean_net_cents"] == [
        pytest.approx(net * 100), pytest.approx(net * 100)]


def test_lane_summary_paired_comparison_same_windows_only(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    # Two days where BOTH lanes agree on the same window, at
    # different entry prices (the earlier lane buys cheaper).
    for day in (DAY1, DAY2):
        assert _record(shadow, day, BASE_MODEL, entry=0.60) == "ok"
        assert _record(shadow, day, EARLY60, entry=0.50) == "ok"
        _outcome(store, day, direction="UP")
    # A third window where only the lane agrees (the control's
    # fire pointed DOWN against the learner): never paired.
    day3 = DAY2 + timedelta(days=1)
    assert _record(shadow, day3, EARLY60, entry=0.50) == "ok"
    assert _record(shadow, day3, BASE_MODEL, direction="DOWN",
                   entry=0.40) == "ok"
    _outcome(store, day3, direction="UP")

    lanes = shadow.lane_summary()["lanes"]
    lane_scope = lanes[EARLY60]["scopes"]["BTC-5m"]
    assert lane_scope["settled_agrees"] == 3
    paired = lane_scope["paired_vs_control"]
    assert paired["paired_settled_agrees"] == 2
    control_net = _expected_net(
        entry=0.60, won=True, decided_at=_now(DAY1))
    lane_net = _expected_net(
        entry=0.50, won=True, decided_at=_now(DAY1))
    assert paired["control_mean_net_cents"] == pytest.approx(
        control_net * 100)
    assert paired["lane_mean_net_cents"] == pytest.approx(
        lane_net * 100)
    assert paired["difference_cents"] == pytest.approx(
        (lane_net - control_net) * 100)
    assert paired["difference_ci95"] is not None
    low, high = paired["difference_ci95"]
    assert low <= paired["difference_cents"] <= high
    # The control lane carries no paired block; the report never
    # promotes anything.
    control_scope = lanes[BASE_MODEL]["scopes"]["BTC-5m"]
    assert "paired_vs_control" not in control_scope
    assert shadow.lane_summary()["promoted"] is False


def test_lane_summary_since_excludes_preregistration_tape(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    for day in (DAY1, DAY2):
        assert _record(shadow, day, BASE_MODEL) == "ok"
        _outcome(store, day, direction="UP")
    since = DAY2.isoformat()
    lanes = shadow.lane_summary(since=since)["lanes"]
    control = lanes[BASE_MODEL]
    assert control["rows"] == 1
    assert control["scopes"]["BTC-5m"]["settled_agrees"] == 1
    # The unfiltered summary still sees both days.
    assert shadow.lane_summary()["lanes"][BASE_MODEL]["rows"] == 2
