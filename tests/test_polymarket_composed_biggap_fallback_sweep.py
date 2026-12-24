"""Big-gap fallback — the replay-sweep race (regression tests for
the 2026-12-24 miss of eth-updown-1h-1798077600).

The shipped fallback (PR #1097) decided inside composition and
relied on the bot's live path recording the composite shadow
BEFORE composing in the stream-refusal state. But composition has
a second caller: the 120 s replay sweep (``compose_pending``).
The shadow step can spend minutes in its notice refresh (Gamma
publishes a 1h window's strike late), and when a sweep pass landed
inside that window it composed the pending read first — the
fallback's consult found no shadow row, stood down fail-safe, and
wrote a plain ``unavailable``, final, because composition is
write-once. Measured live on the missed fire: read recorded
02:02:47.997Z, composed (by the sweep) 02:03:39.804Z, shadow row
(agree, gap 31.709975059894695 bp, UP/UP, entry 0.62) at
02:04:08.301Z — every trigger condition met, zero fallback rows.

The fix: the sweep defers a stream-refusal read younger than
``BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS`` while its shadow row is
outstanding (armed only when the fallback is enabled AND the
shadow is recording). These tests replay the missed fire's exact
sequence and values, then pin the release and the two disarmed
configurations."""
import hashlib
import json
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    BIGGAP_FALLBACK_MARKER,
    BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS,
    PolymarketComposedEngine,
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
WS = int(datetime(2026, 12, 23, 12, 0, tzinfo=UTC).timestamp())
SLUG = f"btc-updown-5m-{WS}"
STREAM_DOWN = "no_oracle_reference:stream_not_ready"
# The missed fire's own recorded values (eth-updown-1h-1798077600):
# gap 31.709975059894695 bp, trigger UP, learner UP, entry 0.62.
FIRE_DISTANCE_PCT = 0.31709975059894696
FIRE_ENTRY = 0.62


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "biggap-sweep.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    PolymarketFullContextChallenger(store).initialize()
    PolymarketResearch(store).initialize()
    PolymarketTournamentRecorder(store).initialize()
    CompositeShadowRecorder(store).initialize()
    return store, challenger


def _engine(store, *, fallback=True, shadow_expected=True):
    engine = PolymarketComposedEngine(
        store, entry_price_cap_enabled=True,
        biggap_fallback_enabled=fallback,
        biggap_fallback_shadow_expected=shadow_expected)
    engine.initialize()
    return engine


def _call(challenger, *, entry=FIRE_ENTRY):
    inserted = challenger.record_call(
        slug=SLUG, condition_id=CONDITION, resolution_source=SOURCE,
        window_start=WS,
        issued_at=datetime.fromtimestamp(WS + 30, UTC),
        direction="Up", entry_price=entry, mid_price=entry - 0.005,
        up_ask=entry, down_ask=0.42, displacement=0.001,
        reference_price=100.0, spot_price=100.1, trigger_meta={},
        model=BASE_MODEL, asset="BTC", window_seconds=300)
    assert inserted


def _read_row(store, *, detail=STREAM_DOWN, recorded_at=None):
    recorded_at = recorded_at or datetime.now(UTC)
    evidence = canonical({"slug": SLUG, "state": "missing_features"})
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
            (BASE_MODEL, SLUG, CONDITION, "BTC", 5, SOURCE,
             recorded_at.isoformat(), "UP", FIRE_ENTRY, LEARNER_MODEL,
             "missing_features", detail, None, None, "ab" * 32, 137,
             None, hashlib.sha256(evidence.encode()).hexdigest(),
             evidence),
        )


def _shadow_row(store, *, decision="agree",
                distance_pct=FIRE_DISTANCE_PCT):
    evidence = canonical({"slug": SLUG, "shadow": "hand"})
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
            (SHADOW_MODEL, BASE_MODEL, SLUG, CONDITION, "BTC", 5,
             SOURCE, datetime.now(UTC).isoformat(), SHADOW_PROVENANCE,
             SHADOW_METHOD, "missing_features", STREAM_DOWN, "UP",
             FIRE_ENTRY, 65000.0, "gamma", 65195.0, 0.42, distance_pct,
             LEARNER_MODEL, "ok", 0.88, "UP", "cd" * 32, 150, decision,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _decision_row(store):
    with store.connect() as conn:
        return conn.execute(
            """SELECT * FROM rival_poly_composed_decisions
               WHERE trigger_model=? AND slug=?""",
            (BASE_MODEL, SLUG)).fetchone()


# ---- the regression: the missed fire's exact sequence ---------------

def test_sweep_race_replay_of_the_missed_fire(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store)  # refusal read, recorded just now
    engine = _engine(store)
    # Sweep pass 1 lands while the shadow step is still in its
    # notice refresh — pre-fix this wrote the final `unavailable`.
    counts = engine.compose_pending()
    assert counts["composed"] == 0
    assert _decision_row(store) is None
    # The shadow row lands, with the missed fire's exact gap.
    _shadow_row(store)
    # Sweep pass 2 (the live compose step would do the same):
    # the fallback fires, in final form, under the marker.
    counts = engine.compose_pending()
    assert counts["agree"] == 1
    row = _decision_row(store)
    assert row["decision"] == "agree"
    assert row["state_detail"] == f"{BIGGAP_FALLBACK_MARKER}:{STREAM_DOWN}"
    evidence = json.loads(row["evidence_json"])
    assert evidence["fallback"]["gap_bp"] == \
        abs(FIRE_DISTANCE_PCT) * 100.0
    # Written once: a third pass changes nothing.
    assert engine.compose_pending()["composed"] == 0
    assert _decision_row(store)["decision"] == "agree"


def test_sweep_defers_then_shadow_non_agree_still_unavailable(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    engine = _engine(store)
    assert engine.compose_pending()["composed"] == 0
    _shadow_row(store, decision="veto")
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN


# ---- the release: a shadow row that never lands ----------------------

def test_sweep_releases_refusal_read_after_defer_window(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    old = datetime.now(UTC) - timedelta(
        seconds=BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS + 120)
    _read_row(store, recorded_at=old)
    engine = _engine(store)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    row = _decision_row(store)
    assert row["decision"] == "unavailable"
    assert row["state_detail"] == STREAM_DOWN


# ---- the disarmed configurations keep the pre-fix sweep -------------

def test_sweep_no_deferral_when_shadow_not_expected(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    engine = _engine(store, shadow_expected=False)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


def test_sweep_no_deferral_when_fallback_disabled(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    engine = _engine(store, fallback=False)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    assert _decision_row(store)["state_detail"] == STREAM_DOWN


# ---- the deferral is narrow ------------------------------------------

def test_sweep_deferral_keys_only_on_the_refusal_state(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store, detail="no_fresh_notice")
    engine = _engine(store)
    counts = engine.compose_pending()
    assert counts["unavailable"] == 1
    assert _decision_row(store)["state_detail"] == "no_fresh_notice"


def test_sweep_composes_at_once_when_shadow_row_present(tmp_path):
    store, challenger = _store(tmp_path)
    _call(challenger)
    _read_row(store)
    _shadow_row(store)  # the live path's order: shadow already landed
    engine = _engine(store)
    counts = engine.compose_pending()
    assert counts["agree"] == 1
    row = _decision_row(store)
    assert row["state_detail"].startswith(BIGGAP_FALLBACK_MARKER)
