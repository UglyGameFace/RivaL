"""Backup-reference shadow (2026-12-23): the composed engine's
would-be decisions recomputed from the SpotReference composite when
the Chainlink TWAP read fails — recorded in a segregated ledger,
graded on real settlements, and provably invisible to every live
surface (composed ledger, Desk, tournament, training)."""
import hashlib
import itertools
import json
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
    METHOD,
    MODEL,
    PROVENANCE,
    CompositeShadowRecorder,
    composite_shadow_features,
    composite_volatility_pct,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MIN_LABELS,
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_oracle import OracleReference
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


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "shadow.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    composed = PolymarketComposedEngine(store)
    composed.initialize()
    PolymarketFullContextChallenger(store).initialize()
    PolymarketResearch(store).initialize()
    tournament = PolymarketTournamentRecorder(store)
    tournament.initialize()
    shadow = CompositeShadowRecorder(store)
    shadow.initialize()
    return store, challenger, composed, tournament, shadow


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
    """Consecutive 1-minute bars ending at the last closed minute."""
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
              detail="no_oracle_reference:stream_not_ready",
              probability=None, direction=None):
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


def _shadow_rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_composite_shadow_decisions"
        ).fetchall()


def _count(store, table):
    with store.connect() as conn:
        return int(conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


# ---- the frozen volatility estimator ---------------------------------

def test_volatility_estimator_matches_frozen_formula():
    candles = _candles()
    remaining = 270.0
    estimate = composite_volatility_pct(candles,
                                        remaining_seconds=remaining)
    assert estimate is not None
    vol, returns_used, span, closes = estimate
    closes_only = [c for _t, _o, c in candles]
    squared = [math.log(b / a) ** 2
               for a, b in itertools.pairwise(closes_only)]
    expected = 100.0 * math.sqrt(
        (sum(squared) / len(squared)) * remaining / 60.0)
    assert vol == pytest.approx(expected)
    assert returns_used == 10
    assert span == 600.0
    assert len(closes) == 11


def test_volatility_estimator_refuses_thin_or_gapped_series():
    assert composite_volatility_pct(
        _candles(count=4), remaining_seconds=270.0) is None
    gapped = _candles()
    del gapped[5]  # a missing minute truncates the trailing run
    estimate = composite_volatility_pct(gapped, remaining_seconds=270.0)
    assert estimate is not None
    assert estimate[1] == 4  # only the post-gap run: 5 closes, 4 returns
    assert composite_volatility_pct(
        _candles(), remaining_seconds=0) is None
    assert composite_volatility_pct([], remaining_seconds=270.0) is None


# ---- the shadow feature vector ---------------------------------------

def test_shadow_features_layout_distance_and_bars(tmp_path):
    store, *_ = _store(tmp_path)
    notice = _notice()
    composite = _composite()
    estimate = composite_volatility_pct(
        composite["candles"], remaining_seconds=270.0)
    features = composite_shadow_features(
        store, notice, composite_price=composite["price"],
        composite_volatility_pct=estimate[0],
        composite_at=composite["at"], now=NOW)
    assert len(features) == 20
    distance = 100.0 * math.log(65100.0 / 65000.0)
    assert features[10] == pytest.approx(distance)
    assert features[11] == pytest.approx(distance / estimate[0])
    assert features[12] == pytest.approx(min(5.0, estimate[0]))
    assert features[13:] == (0., 0., 0., 0., 0., 0., 0.)  # no estate
    with pytest.raises(ValueError, match="composite_stale"):
        composite_shadow_features(
            store, notice, composite_price=65100.0,
            composite_volatility_pct=estimate[0],
            composite_at=NOW - timedelta(seconds=26), now=NOW)
    with pytest.raises(ValueError, match="no_strike"):
        composite_shadow_features(
            store, _notice(price_to_beat=None),
            composite_price=65100.0,
            composite_volatility_pct=estimate[0],
            composite_at=composite["at"], now=NOW)
    with pytest.raises(ValueError, match="volatility_invalid"):
        composite_shadow_features(
            store, notice, composite_price=65100.0,
            composite_volatility_pct=0.0,
            composite_at=composite["at"], now=NOW)


# ---- recording --------------------------------------------------------

def test_record_scores_and_decides_agree(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)  # P(up) = sigmoid(2) ~ 0.88
    _read_row(store)  # the primary read: failed, stream not ready
    state = shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(),
        primary_read_state="missing_features", now=NOW)
    assert state == "ok"
    rows = _shadow_rows(store)
    assert len(rows) == 1
    row = rows[0]
    assert row["shadow_model"] == MODEL
    assert row["provenance"] == PROVENANCE
    assert row["method"] == METHOD
    assert row["decision"] == "agree"
    assert row["probability_up"] == pytest.approx(
        1 / (1 + math.exp(-2.0)))
    assert row["learner_direction"] == "UP"
    assert row["composite_price"] == pytest.approx(65100.0)
    assert row["composite_sources"] == "bitstamp,coinbase,gemini"
    assert row["primary_read_state"] == "missing_features"
    assert row["primary_state_detail"] == \
        "no_oracle_reference:stream_not_ready"
    assert row["primary_decision"] is None
    assert row["deviation_bp"] is None  # no primary reference existed
    features = json.loads(row["features_json"])
    assert len(features) == 20
    assert row["distance_pct"] == pytest.approx(
        100.0 * math.log(65100.0 / 65000.0))
    assert row["vol_returns"] == 10


def test_record_veto_is_never_a_flip(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=-2.0)  # P(up) ~ 0.12 -> DOWN
    state = shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    assert state == "ok"
    row = _shadow_rows(store)[0]
    assert row["learner_direction"] == "DOWN"
    assert row["decision"] == "veto"


def test_record_skip_when_edge_is_negative(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=0.1)  # P(up) ~ 0.525 < entry 0.60 + fee
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    row = _shadow_rows(store)[0]
    assert row["decision"] == "skip"


def test_record_primary_down_states_are_honest(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store)
    # No composite at all (quorum failed / venues dark).
    assert shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=None,
        now=NOW) == "missing_features"
    row = _shadow_rows(store)[0]
    assert row["state_detail"] == "no_composite"
    assert row["decision"] == "unavailable"
    # No notice: nothing to score against.
    slug2 = f"btc-updown-5m-{WS + 300}"
    assert shadow.record_for_fire(
        fire=_fire(slug=slug2), notice=None, composite=None,
        now=NOW) == "missing_features"
    row2 = next(r for r in _shadow_rows(store) if r["slug"] == slug2)
    assert row2["state_detail"] == "no_notice"
    # Too few closes for the volatility: recorded, not invented.
    slug3 = f"btc-updown-5m-{WS + 600}"
    assert shadow.record_for_fire(
        fire=_fire(slug=slug3), notice=_notice(),
        composite=_composite(candles=_candles(count=3)),
        now=NOW) == "missing_features"
    row3 = next(r for r in _shadow_rows(store) if r["slug"] == slug3)
    assert row3["state_detail"] == "vol_insufficient"


def test_record_overlap_carries_the_primary(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    _read_row(store, state="ok", detail=None, probability=0.70,
              direction="UP")
    reference = OracleReference(
        asset="BTC", resolution_source=SOURCE, observed_at=NOW,
        price=65100.0, horizon_volatility_pct=0.35,
        source_receipt_sha256="a" * 64, method="chainlink-twap-60s")
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(),
        composite=_composite(price=65150.0),
        primary_reference=reference, primary_read_state="ok", now=NOW)
    row = _shadow_rows(store)[0]
    assert row["primary_price"] == pytest.approx(65100.0)
    assert row["primary_volatility_pct"] == pytest.approx(0.35)
    assert row["primary_probability_up"] == pytest.approx(0.70)
    assert row["primary_direction"] == "UP"
    assert row["deviation_bp"] == pytest.approx(
        10000.0 * math.log(65150.0 / 65100.0))
    summary = shadow.summary()
    assert summary["deviation_bp"]["n"] == 1
    assert summary["volatility_ratio"]["n"] == 1
    assert summary["direction_agreement"] == {
        "both_ok": 1, "agree": 1, "rate": 1.0}


def test_record_is_exactly_once(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store)
    assert shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(),
        now=NOW) == "ok"
    assert shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(),
        now=NOW) == "duplicate"
    assert len(_shadow_rows(store)) == 1


# ---- the grading loop --------------------------------------------------

def test_grading_loop_closes_on_real_settlements(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    _outcome(store, direction="UP")  # the agreement won
    summary = shadow.summary()
    assert summary["rows"] == 1
    assert summary["by_decision"]["agree"] == 1
    scope = summary["scopes"]["BTC-5m"]
    assert scope["settled_agrees"] == 1
    assert scope["settled_days"] == 1
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=5,
        issued_at=datetime.fromisoformat(
            _shadow_rows(store)[0]["decided_at"]))
    expected = (1.0 - 0.60 - polymarket_fee(0.60, rate)) * 100
    assert scope["mean_net_cents"] == pytest.approx(expected)
    p = 1 / (1 + math.exp(-2.0))
    assert scope["brier"] == pytest.approx((p - 1.0) ** 2)
    assert summary["promoted"] is False


# ---- segregation -------------------------------------------------------

def test_shadow_writes_only_its_own_table(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store)
    before = {
        table: _count(store, table) for table in (
            "rival_poly_composed_decisions",
            "rival_poly_trigger_learner_reads",
            "rival_poly_fullctx_observations",
            "rival_poly_fullctx_forward",
            "rival_poly_tournament_rows",
        )}
    with store.connect() as conn:
        weights_before = conn.execute(
            "SELECT weights_sha256, updates FROM "
            "rival_poly_fullctx_weights").fetchall()
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    assert len(_shadow_rows(store)) == 1
    for table, n in before.items():
        assert _count(store, table) == n, table
    with store.connect() as conn:
        weights_after = conn.execute(
            "SELECT weights_sha256, updates FROM "
            "rival_poly_fullctx_weights").fetchall()
    assert [tuple(r) for r in weights_after] == \
        [tuple(r) for r in weights_before]


def test_live_decision_and_desk_read_unaffected(tmp_path):
    store, challenger, composed, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    _call(challenger)
    _read_row(store)  # primary read failed: stream not ready
    # The live path composes exactly what it composes today.
    assert composed.compose_for_slug(SLUG) == "unavailable"
    # The shadow scores the same fire on the composite and agrees.
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    assert _shadow_rows(store)[0]["decision"] == "agree"
    # The live ledger still holds exactly the one live decision.
    with store.connect() as conn:
        live = conn.execute(
            "SELECT * FROM rival_poly_composed_decisions").fetchall()
    assert len(live) == 1 and live[0]["decision"] == "unavailable"
    # The Desk's read of this window is the live decision, never
    # the shadow's.
    presented = composed.decision_for_window(
        asset="BTC", horizon=5, window_start=WS)
    assert presented is not None
    assert presented["decision"] == "unavailable"
    summary = composed.summary()
    assert summary["agrees"] == 0


def test_tournament_projection_never_sees_the_shadow(tmp_path):
    store, challenger, composed, tournament, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0)
    _call(challenger)
    _read_row(store)
    assert composed.compose_for_slug(SLUG) == "unavailable"
    tournament.record_pending()
    rows_before = _count(store, "rival_poly_tournament_rows")
    assert rows_before > 0  # the live decision did project
    shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    tournament.record_pending()
    assert _count(store, "rival_poly_tournament_rows") == rows_before
    with store.connect() as conn:
        sources = {row["source_ref"] for row in conn.execute(
            "SELECT DISTINCT source_ref FROM rival_poly_tournament_rows"
        ).fetchall()}
    assert "composite_shadow" not in sources
    assert MODEL not in sources


def test_cold_weights_record_cold_not_agreement(tmp_path):
    store, _ch, _co, _t, shadow = _store(tmp_path)
    _seed_weights(store, bias=2.0, updates=MIN_LABELS - 1)
    state = shadow.record_for_fire(
        fire=_fire(), notice=_notice(), composite=_composite(), now=NOW)
    assert state == "cold"
    row = _shadow_rows(store)[0]
    assert row["decision"] == "cold"
    assert row["probability_up"] is not None  # recorded, not decided on
