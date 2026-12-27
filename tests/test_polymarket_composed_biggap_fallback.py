"""Big-gap fallback (owner-approved 2026-12-23): while the PolyBolt
Chainlink TWAP stream is refused, the composed engine may write a
LIVE agree from the composite shadow's recorded recomputation of
the same fire — only when that recomputation agrees and its fired
gap exceeds BIGGAP_FALLBACK_MIN_GAP_BP (25 bp, above the
composite's worst measured deviation from the index). The decision
is written once, in the composed ledger, in its final form,
carrying the composite_fallback_biggap marker so the fallback set
is separable from primary-fired calls forever.

These tests prove, in order: (i) primary available -> the fallback
never fires and the primary's own agree stands untouched; (ii)
primary down + shadow agree at or below the line (including
exactly 25 bp) -> still unavailable; (iii) primary down + shadow
agree above the line -> a live agree on the shadow's read, with
the marker, graded on settlement like any primary call; (iv) the
kill switch off (Settings flag or engine default) -> never fires;
(v) the shadow's own record is unchanged by a fallback fire."""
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
    BIGGAP_FALLBACK_MIN_GAP_BP,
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
STREAM_DOWN = "no_oracle_reference:stream_not_ready"


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "biggap.sqlite")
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


def _engine(store, *, fallback=True, cap=True):
    engine = PolymarketComposedEngine(
        store, entry_price_cap_enabled=cap,
        biggap_fallback_enabled=fallback)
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
              detail=STREAM_DOWN, probability=None, direction=None):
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
             NOW.isoformat(), "UP", 0.60, LEARNER_MODEL, state, detail,
             probability, direction, "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _shadow_row(store, *, slug=SLUG, decision="agree",
                distance_pct=0.30, probability=0.88, direction="UP",
                state="ok"):
    """A hand-written shadow row with an exact gap, for the
    boundary and non-agree cases the live computation cannot be
    steered to precisely."""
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
    recorder itself — the mirror the fallback consults in
    production."""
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


# ---- (iii) the fallback fires above the line -------------------------

def test_fallback_fires_live_agree_above_line(tmp_path):
    # Composite ~30 bp above the strike: 100*log(p/65000) ~= 0.30.
    store, shadow_row = _down_setup(
        tmp_path, price=65000.0 * math.exp(0.0030))
    assert shadow_row["distance_pct"] == pytest.approx(0.30, abs=0.01)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["decision"] == "agree"
    # Written on the shadow's read, under the marker.
    assert row["learner_state"] == "ok"
    assert row["state_detail"] == f"{BIGGAP_FALLBACK_MARKER}:{STREAM_DOWN}"
    assert row["probability_up"] == pytest.approx(
        shadow_row["probability_up"])
    assert row["learner_direction"] == "UP"
    assert row["weights_sha256"] == shadow_row["weights_sha256"]
    assert row["weights_updates"] == shadow_row["weights_updates"]
    assert row["strike_source"] == "gamma"
    evidence = json.loads(row["evidence_json"])
    assert evidence["decision"] == "agree"
    assert evidence["primary_learner_state"] == "missing_features"
    assert evidence["primary_state_detail"] == STREAM_DOWN
    fallback = evidence["fallback"]
    assert fallback["marker"] == BIGGAP_FALLBACK_MARKER
    assert fallback["min_gap_bp"] == BIGGAP_FALLBACK_MIN_GAP_BP
    assert fallback["gap_bp"] == pytest.approx(
        abs(shadow_row["distance_pct"]) * 100.0)
    assert fallback["gap_bp"] > BIGGAP_FALLBACK_MIN_GAP_BP
    assert fallback["shadow_model"] == SHADOW_MODEL
    assert fallback["shadow_evidence_sha256"] == \
        shadow_row["evidence_sha256"]
    # It is a live call: the Desk read presents it.
    window = engine.decision_for_window(
        asset="BTC", horizon=5, window_start=WS)
    assert window["decision"] == "agree"
    assert presents(window["decision"])


def test_fallback_agree_grades_on_settlement_like_a_primary(tmp_path):
    store, _row = _down_setup(
        tmp_path, price=65000.0 * math.exp(0.0030))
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


# ---- (i) primary available: the fallback never fires -----------------

def test_fallback_never_fires_when_primary_available(tmp_path):
    store, challenger, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    _call(challenger)
    # The primary read succeeded, with its own distinguishable
    # probability; the shadow still agrees above the line.
    _read_row(store, state="ok", detail=None, probability=0.71,
              direction="UP")
    _shadow_agree_via_recorder(store, shadow,
                               price=65000.0 * math.exp(0.0030))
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


# ---- (ii) primary down, gap at or below the line: still unavailable --

def test_fallback_holds_below_the_line(tmp_path):
    # The recorder's default composite sits ~15.4 bp above the
    # strike: an agree, but inside the line.
    store, shadow_row = _down_setup(tmp_path, price=65100.0)
    assert abs(shadow_row["distance_pct"]) * 100 == \
        pytest.approx(15.38, abs=0.05)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN
    assert "fallback" not in json.loads(row["evidence_json"])


def test_fallback_consult_recorded_below_the_line(tmp_path):
    # A declined consult leaves its outcome in the evidence: an
    # armed fallback that correctly held must be visibly
    # different from one that never ran (2026-12-27: 7+ hours of
    # correct below-line declines after the composite-primary
    # stand-down were indistinguishable from a dead fallback).
    store, shadow_row = _down_setup(tmp_path, price=65100.0)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    evidence = json.loads(row["evidence_json"])
    assert "fallback" not in evidence
    consult = evidence["fallback_consult"]
    assert consult["marker"] == BIGGAP_FALLBACK_MARKER
    assert consult["min_gap_bp"] == BIGGAP_FALLBACK_MIN_GAP_BP
    assert consult["outcome"] == "below_line"
    assert consult["shadow_decision"] == "agree"
    assert consult["gap_bp"] == pytest.approx(
        abs(shadow_row["distance_pct"]) * 100.0)


def test_fallback_consult_recorded_without_a_shadow_row(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    evidence = json.loads(_decision_row(store)["evidence_json"])
    consult = evidence["fallback_consult"]
    assert consult["outcome"] == "no_shadow_row"
    assert "gap_bp" not in consult


def test_fallback_consult_recorded_for_a_non_agree_shadow(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, decision="skip", distance_pct=0.40)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    evidence = json.loads(_decision_row(store)["evidence_json"])
    consult = evidence["fallback_consult"]
    assert consult["outcome"] == "shadow_not_agree"
    assert consult["shadow_decision"] == "skip"


def test_fallback_consult_absent_when_the_fallback_is_off(tmp_path):
    # Kill switch off: composition is exactly what it was before
    # the fallback existed — no consult block either.
    store, _row = _down_setup(tmp_path, price=65100.0)
    engine = _engine(store, fallback=False)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    evidence = json.loads(_decision_row(store)["evidence_json"])
    assert "fallback_consult" not in evidence
    assert "fallback" not in evidence


def test_fallback_holds_at_exactly_the_line(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    # distance_pct 0.25 -> gap exactly 25.0 bp: "exceeds" is strict.
    _shadow_row(store, distance_pct=0.25)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


def test_fallback_fires_just_above_the_line(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, distance_pct=0.2501)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    row = _decision_row(store)
    assert row["state_detail"].startswith(BIGGAP_FALLBACK_MARKER)


def test_fallback_ignores_non_agree_shadow_decisions(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store, decision="veto", distance_pct=0.30)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"


def test_fallback_keys_only_on_the_stream_refusal_state(tmp_path):
    store, challenger, _t, _s = _store(tmp_path)
    _call(challenger)
    # A different unavailable: the read never got a fresh notice.
    _read_row(store, detail="no_fresh_notice")
    _shadow_row(store, decision="agree", distance_pct=0.30)
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    assert _decision_row(store)["state_detail"] == "no_fresh_notice"


# ---- (iv) the kill switch ---------------------------------------------

def test_fallback_kill_switch_off_never_fires(tmp_path):
    store, _row = _down_setup(
        tmp_path, price=65000.0 * math.exp(0.0030))
    engine = _engine(store, fallback=False)
    assert engine.compose_for_slug(SLUG) == "unavailable"
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN


def test_fallback_engine_default_is_off(tmp_path):
    # The engine-level default stays off (the pre-fallback
    # behaviour); the bot wires the Settings flag, whose default
    # is on by the owner's order.
    store, _row = _down_setup(
        tmp_path, price=65000.0 * math.exp(0.0030))
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    assert engine.compose_for_slug(SLUG) == "unavailable"


# ---- (v) the shadow's own record is unchanged --------------------------

def test_shadow_record_unchanged_by_a_fallback_fire(tmp_path):
    store, _shadow_row = _down_setup(
        tmp_path, price=65000.0 * math.exp(0.0030))
    before = [dict(r) for r in _shadow_rows(store)]
    engine = _engine(store)
    assert engine.compose_for_slug(SLUG) == "agree"
    after = _shadow_rows(store)
    assert len(after) == 1
    assert dict(after[0]) == before[0]
    assert after[0]["provenance"] == SHADOW_PROVENANCE
    assert after[0]["decision"] == "agree"
    # The shadow's own summary still reads only its own table and
    # still never promotes anything.
    shadow = CompositeShadowRecorder(store)
    summary = shadow.summary()
    assert summary["rows"] == 1
    assert summary["promoted"] is False
    # And the composed ledger holds exactly one row for the fire:
    # the fallback agree, written once.
    with store.connect() as conn:
        n = int(conn.execute(
            "SELECT COUNT(*) AS n FROM rival_poly_composed_decisions"
        ).fetchone()["n"])
    assert n == 1
