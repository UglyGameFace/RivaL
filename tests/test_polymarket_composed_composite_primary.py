"""Composite-primary mode (owner-ordered 2026-12-24): while the
PolyBolt Chainlink TWAP stream is refused, the composite shadow
is the composed engine's caller of record — in the
no_oracle_reference:stream_not_ready state, ANY composite-shadow
agreement for the fire, at any fired gap, is written once as the
live agree under the composite_primary marker. The big-gap
fallback is subsumed while the mode is on; with the mode off the
fallback behaves exactly as before; with both off composition is
exactly what it was before the fallback existed.

These tests prove, in order: (i) primary down + shadow agree at
a SMALL gap (3 bp — far below the big-gap line) -> a live agree
under the composite_primary marker, with the gap in its evidence
and no gap line applied; (ii) the genuine shadow computation
below the big-gap line fires too; (iii) above the big-gap line
with both modes on, the marker is composite_primary (subsumption);
(iv) the mode off -> big-gap-only behaviour unchanged (small gap
still holds); (v) primary available -> the mode never engages and
the primary's own agree stands untouched; (vi) shadow decisions
other than agree (capped — the entry-price cap's own enforcement
— and skip) never become calls; (vii) the engine default is off;
(viii) a composite-primary agree grades on settlement like any
primary call; (ix) the replay sweep's shadow-row deferral covers
this mode identically — armed by the mode alone, released the
same way, and absent when both modes are off."""
import hashlib
import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app import polymarket_watch as poly
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    BIGGAP_FALLBACK_MARKER,
    BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS,
    COMPOSITE_PRIMARY_MARKER,
    COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER,
    PolymarketComposedEngine,
    presents,
)
from parlay_bot.perpetuals.polymarket_composite_shadow import (
    METHOD as SHADOW_METHOD,
)
from parlay_bot.perpetuals.polymarket_composite_shadow import (
    MODEL as SHADOW_MODEL,
)
from parlay_bot.perpetuals.polymarket_composite_shadow import (
    PROVENANCE as SHADOW_PROVENANCE,
)
from parlay_bot.perpetuals.polymarket_composite_shadow import (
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
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "a" * 64
SOURCE = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
NOW = datetime(2026, 12, 23, 12, 0, 30, tzinfo=UTC)
WS = int(datetime(2026, 12, 23, 12, 0, tzinfo=UTC).timestamp())
SLUG = f"btc-updown-5m-{WS}"
SLUG2 = f"btc-updown-5m-{WS + 300}"
STREAM_DOWN = "no_oracle_reference:stream_not_ready"
SMALL_GAP_PCT = 0.03  # 3 bp — far below the 25 bp big-gap line


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "composite-primary.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    PolymarketFullContextChallenger(store).initialize()
    PolymarketResearch(store).initialize()
    tournament = PolymarketTournamentRecorder(store)
    tournament.initialize()
    shadow = CompositeShadowRecorder(store)
    shadow.initialize()
    return store, challenger, tournament, shadow


def _engine(store, *, fallback=True, cap=True, primary=True,
            shadow_expected=False, min_gap_bp=0.0):
    engine = PolymarketComposedEngine(
        store, entry_price_cap_enabled=cap,
        biggap_fallback_enabled=fallback,
        biggap_fallback_shadow_expected=shadow_expected,
        composite_primary_enabled=primary,
        composite_primary_min_gap_bp=min_gap_bp)
    engine.initialize()
    return engine


def _notice(now=NOW, **overrides):
    start = datetime.fromtimestamp(WS, UTC)
    notice = poly.PolymarketNotice(
        asset="BTC", horizon=5, slug=SLUG,
        issued=start, expires=start + timedelta(minutes=5),
        quote_at=now, received_at=now, up_ask=.60, down_ask=.42,
        up_average_ask=.61, down_average_ask=.43,
        condition_id=CONDITION, up_token_id="1" * 60,
        down_token_id="2" * 60, resolution_source=SOURCE,
        price_to_beat=65000.,
        rules="This market uses Chainlink BTC/USD 60-second TWAP "
              "at open and close.")
    return replace(notice, **overrides) if overrides else notice


def _candles(now=NOW, *, drift=0.0004, count=11, start_price=64900.):
    last = int(now.timestamp()) // 60 * 60 - 60
    rows = []
    price = start_price
    for i in range(count):
        t = last - (count - 1 - i) * 60
        open_ = price
        price = price * math.exp(drift)
        rows.append((t, open_, price))
    return rows


def _composite(now=NOW, *, price=65100., candles=None):
    candles = _candles(now) if candles is None else candles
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


def _fire(**overrides):
    fire = {
        "trigger_model": BASE_MODEL, "slug": SLUG,
        "condition_id": CONDITION, "asset": "BTC", "horizon": 5,
        "resolution_source": SOURCE,
        "issued_at": datetime.fromtimestamp(WS + 30, UTC),
        "direction": "UP", "entry_price": 0.60,
    }
    fire.update(overrides)
    return fire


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
             NOW.isoformat()),
        )


def _call(challenger, *, slug=SLUG, direction="Up", entry=0.60):
    inserted = challenger.record_call(
        slug=slug, condition_id=CONDITION, resolution_source=SOURCE,
        window_start=WS,
        issued_at=datetime.fromtimestamp(WS + 30, UTC),
        direction=direction, entry_price=entry, mid_price=entry - 0.005,
        up_ask=entry, down_ask=0.42, displacement=0.001,
        reference_price=100.0, spot_price=100.1, trigger_meta={},
        model=BASE_MODEL, asset="BTC", window_seconds=300)
    assert inserted
    return slug


def _read_row(store, *, slug=SLUG, state="missing_features",
              detail=STREAM_DOWN, probability=None, direction=None,
              recorded_at=None):
    evidence = canonical({"slug": slug, "state": state})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,evidence_sha256,
                evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, CONDITION, "BTC", 5, SOURCE,
             (recorded_at or NOW).isoformat(), "UP", 0.60,
             LEARNER_MODEL, state, detail,
             probability, direction, "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _shadow_row(store, *, slug=SLUG, decision="agree",
                distance_pct=SMALL_GAP_PCT, probability=0.88,
                direction="UP", state="ok"):
    """A hand-written shadow row with an exact gap, for the small-
    gap and non-agree cases the live computation cannot be steered
    to precisely."""
    evidence = canonical({"slug": slug, "shadow": "hand"})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composite_shadow_decisions
               (shadow_model,trigger_model,slug,condition_id,asset,
                horizon,resolution_source,decided_at,provenance,
                method,primary_read_state,primary_state_detail,
                trigger_direction,entry_price,strike_price,
                strike_source,composite_price,composite_volatility_pct,
                distance_pct,learner_model,learner_state,
                probability_up,learner_direction,weights_sha256,
                weights_updates,decision,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (SHADOW_MODEL, BASE_MODEL, slug, CONDITION, "BTC", 5,
             SOURCE, NOW.isoformat(), SHADOW_PROVENANCE, SHADOW_METHOD,
             "missing_features", STREAM_DOWN, direction, 0.60, 65000.0,
             "gamma", 65195.0, 0.42, distance_pct, LEARNER_MODEL, state,
             probability, direction, "cd" * 32, 150, decision,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _shadow_agree_via_recorder(store, shadow, *, price):
    """The genuine shadow computation for this fire, from the
    recorder itself — the mirror the mode consults in production."""
    state = shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(price=price),
        primary_read_state="missing_features", strike_source="gamma",
        entry_price_cap_enabled=True, now=NOW)
    assert state == "ok"
    rows = _shadow_rows(store)
    assert len(rows) == 1
    assert rows[0]["decision"] == "agree"
    return rows[0]


def _shadow_rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_composite_shadow_decisions"
        ).fetchall()


def _decision_row(store, *, slug=SLUG):
    with store.connect() as conn:
        return conn.execute(
            """SELECT * FROM rival_poly_composed_decisions
               WHERE trigger_model=? AND slug=?""",
            (BASE_MODEL, slug)).fetchone()


def _outcome(store, *, slug=SLUG, direction="UP"):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, CONDITION, direction,
             (NOW + timedelta(minutes=6)).isoformat(),
             (NOW + timedelta(minutes=6)).isoformat(), "cd" * 32, "{}"),
        )


def _down_setup(tmp_path, *, price):
    """Call + stream-down primary read + genuine shadow record."""
    store, challenger, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    _call(challenger)
    _read_row(store)
    shadow_row = _shadow_agree_via_recorder(store, shadow, price=price)
    return store, shadow_row


# ---- (i) a small gap carries the call --------------------------------

def test_composite_primary_fires_live_agree_at_small_gap(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["decision"] == "agree"
    # Written on the shadow's read, under the composite_primary
    # marker — not the big-gap one.
    assert row["learner_state"] == "ok"
    assert row["state_detail"] == \
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}"
    assert not row["state_detail"].startswith(BIGGAP_FALLBACK_MARKER)
    assert row["probability_up"] == pytest.approx(0.88)
    assert row["learner_direction"] == "UP"
    evidence = json.loads(row["evidence_json"])
    assert evidence["decision"] == "agree"
    assert evidence["primary_learner_state"] == "missing_features"
    assert evidence["primary_state_detail"] == STREAM_DOWN
    fallback = evidence["fallback"]
    assert fallback["marker"] == COMPOSITE_PRIMARY_MARKER
    # No gap line applies in this mode — the evidence says so, and
    # still carries the gap value itself.
    assert fallback["min_gap_bp"] is None
    assert fallback["gap_bp"] == pytest.approx(SMALL_GAP_PCT * 100.0)
    assert fallback["gap_bp"] < 25.0
    assert fallback["shadow_model"] == SHADOW_MODEL
    # It is a live call: the Desk read presents it.
    window = engine.decision_for_window(
        asset="BTC", horizon=5, window_start=WS)
    assert window["decision"] == "agree"
    assert presents(window["decision"])


# ---- (ii) the genuine computation below the big-gap line -------------

def test_composite_primary_fires_via_recorder_below_biggap_line(
        tmp_path):
    # The recorder's default composite sits ~15.4 bp above the
    # strike: an agree the big-gap fallback holds, and this mode
    # carries.
    store, shadow_row = _down_setup(tmp_path, price=65100.0)
    assert abs(shadow_row["distance_pct"]) * 100 == \
        pytest.approx(15.38, abs=0.05)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["state_detail"] == \
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}"
    evidence = json.loads(row["evidence_json"])
    assert evidence["fallback"]["gap_bp"] == pytest.approx(
        abs(shadow_row["distance_pct"]) * 100.0)


# ---- (iii) subsumption above the line ---------------------------------

def test_composite_primary_subsumes_biggap_above_the_line(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=0.30)  # 30 bp: the fallback's set
    engine = _engine(store)  # both modes on
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["state_detail"] == \
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}"
    assert json.loads(row["evidence_json"])["fallback"]["marker"] == \
        COMPOSITE_PRIMARY_MARKER


# ---- (iv) the mode off: big-gap-only behaviour unchanged --------------

def test_composite_primary_off_small_gap_still_holds(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    engine = _engine(store, primary=False)  # fallback still on
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN
    assert "fallback" not in json.loads(row["evidence_json"])


# ---- (v) primary available: the mode never engages --------------------

def test_composite_primary_never_engages_when_primary_available(
        tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    # The primary read succeeded, with its own distinguishable
    # probability; the shadow still agrees at a small gap.
    _read_row(store, state="ok", detail=None, probability=0.71,
              direction="UP")
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["decision"] == "agree"
    # The primary's own call: its probability, no marker, no
    # fallback block in the evidence.
    assert row["probability_up"] == pytest.approx(0.71)
    assert row["state_detail"] is None
    evidence = json.loads(row["evidence_json"])
    assert "fallback" not in evidence


def test_composite_primary_keys_only_on_the_stream_refusal_state(
        tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    # A different unavailable: the read never got a fresh notice.
    _read_row(store, detail="no_fresh_notice")
    _shadow_row(store, decision="agree", distance_pct=SMALL_GAP_PCT)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert _decision_row(store)["state_detail"] == "no_fresh_notice"


# ---- (vi) non-agree shadow decisions never become calls ---------------

def test_composite_primary_ignores_capped_shadow_decision(tmp_path):
    # The shadow's capped is the entry-price cap's own verdict on
    # an over-cap agreement — it must never ride this mode (or the
    # fallback) into a live call.
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, decision="capped", distance_pct=0.30)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


def test_composite_primary_ignores_skip_and_veto_shadow_decisions(
        tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger, slug=SLUG)
    _read_row(store, slug=SLUG)
    _shadow_row(store, slug=SLUG, decision="skip",
                distance_pct=SMALL_GAP_PCT)
    _call(challenger, slug=SLUG2)
    _read_row(store, slug=SLUG2)
    _shadow_row(store, slug=SLUG2, decision="veto",
                distance_pct=SMALL_GAP_PCT)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert engine.compose_for_slug(SLUG2) == "unavailable"
    assert _decision_row(store, slug=SLUG)["state_detail"] == \
        STREAM_DOWN
    assert _decision_row(store, slug=SLUG2)["state_detail"] == \
        STREAM_DOWN


# ---- (vii) the engine default is off -----------------------------------

def test_composite_primary_engine_default_is_off(tmp_path):
    # The engine-level default stays off (the pre-fallback
    # behaviour); the bot wires the Settings flag, whose default
    # is on by the owner's order.
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    assert engine.compose_for_slug(SLUG) == "unavailable"


def test_both_modes_off_never_fire(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=0.30)
    engine = _engine(store, fallback=False, primary=False)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


# ---- (viii) grading ----------------------------------------------------

def test_composite_primary_agree_grades_on_settlement(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    _outcome(store, direction="DOWN")  # the UP call loses
    summary = engine.summary()
    assert summary["agrees"] == 1
    assert summary["agreed_graded"] == 1
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=5,
        issued_at=datetime.fromtimestamp(WS + 30, UTC))
    expected = (0.0 - 0.60 - polymarket_fee(0.60, rate)) * 100
    assert summary["agreed_after_fee_mean_net_cents"] == \
        pytest.approx(expected)


# ---- (ix) the sweep deferral covers this mode identically --------------

def test_sweep_defers_for_composite_primary_then_fires(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    # A refusal read recorded just now: younger than the defer
    # window, its shadow row still outstanding.
    _read_row(store, recorded_at=datetime.now(UTC))
    engine = _engine(store, fallback=False, shadow_expected=True)
    # Pass 1: the mode alone arms the deferral — nothing composes.
    counts = engine.compose_pending()
    assert counts["composed"] == 0
    assert _decision_row(store) is None
    # The shadow row lands, agreeing at a small gap.
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)
    # Pass 2: the mode fires, in final form, under its marker.
    counts = engine.compose_pending()
    assert counts["agree"] == 1
    row = _decision_row(store)
    assert row["decision"] == "agree"
    assert row["state_detail"] == \
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}"
    # Written once: a third pass changes nothing.
    assert engine.compose_pending()["composed"] == 0


def test_sweep_defers_for_composite_primary_then_non_agree(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store, recorded_at=datetime.now(UTC))
    engine = _engine(store, fallback=False, shadow_expected=True)
    assert engine.compose_pending()["composed"] == 0
    _shadow_row(store, decision="veto", distance_pct=SMALL_GAP_PCT)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN


def test_sweep_no_deferral_when_both_modes_off(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store, recorded_at=datetime.now(UTC))
    engine = _engine(store, fallback=False, primary=False,
                     shadow_expected=True)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


def test_sweep_composite_primary_releases_after_defer_window(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    old = datetime.now(UTC) - timedelta(
        seconds=BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS + 120)
    _read_row(store, recorded_at=old)
    engine = _engine(store, fallback=False, shadow_expected=True)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


# ---- (x) the near-tie refusal (owner-ordered 2026-12-24) ------------
# While the refusal line is armed (min_gap_bp=3.0), a
# composite-primary candidate under the line is NOT promoted: the
# composed row stands on the primary read as unavailable, headed
# by the refusal marker, with the refused gap in its evidence. At
# or above the line the promotion is unchanged; with the line at
# 0 the any-gap behaviour is unchanged; and the line never leaks
# into the big-gap fallback's own consult.

NEARTIE_GAP_PCT = 0.029  # 2.9 bp — under the 3.0 bp refusal line


def test_neartie_refusal_blocks_small_gap_promotion(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=NEARTIE_GAP_PCT)
    engine = _engine(store, min_gap_bp=3.0)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == (
        f"{COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER}:{STREAM_DOWN}")
    assert not row["state_detail"].startswith(
        f"{COMPOSITE_PRIMARY_MARKER}:")
    # The row stands on the primary read, not the shadow's.
    assert row["learner_state"] == "missing_features"
    evidence = json.loads(row["evidence_json"])
    assert evidence["decision"] == "unavailable"
    assert "fallback" not in evidence
    refusal = evidence["composite_primary_refusal"]
    assert refusal["marker"] == COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER
    assert refusal["min_gap_bp"] == pytest.approx(3.0)
    assert refusal["gap_bp"] == pytest.approx(NEARTIE_GAP_PCT * 100.0)
    assert refusal["shadow_model"] == SHADOW_MODEL
    # Not a call: the Desk read does not present it.
    window = engine.decision_for_window(
        asset="BTC", horizon=5, window_start=WS)
    assert window["decision"] == "unavailable"
    assert not presents(window["decision"])
    # The shadow row itself is untouched — it keeps grading the
    # would-be call.
    shadow_rows = _shadow_rows(store)
    assert len(shadow_rows) == 1
    assert shadow_rows[0]["decision"] == "agree"


def test_neartie_refusal_keeps_gap_at_the_line(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=SMALL_GAP_PCT)  # exactly 3.0 bp
    engine = _engine(store, min_gap_bp=3.0)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["decision"] == "agree"
    assert row["state_detail"] == (
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}")
    evidence = json.loads(row["evidence_json"])
    assert "composite_primary_refusal" not in evidence
    assert evidence["fallback"]["gap_bp"] == pytest.approx(3.0)


def test_neartie_refusal_off_promotes_any_gap(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=NEARTIE_GAP_PCT)
    engine = _engine(store, min_gap_bp=0.0)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["state_detail"] == (
        f"{COMPOSITE_PRIMARY_MARKER}:{STREAM_DOWN}")


def test_neartie_line_never_leaks_into_biggap_fallback(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=NEARTIE_GAP_PCT)
    # Composite-primary OFF, big-gap fallback ON, refusal line set:
    # the fallback consults on its own 25 bp line and the row is a
    # plain unavailable — no refusal marker anywhere.
    engine = _engine(store, primary=False, fallback=True,
                     min_gap_bp=3.0)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    assert row["state_detail"] == STREAM_DOWN
    evidence = json.loads(row["evidence_json"])
    assert "composite_primary_refusal" not in evidence
