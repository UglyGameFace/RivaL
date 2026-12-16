"""Slice S2 — learner-at-trigger measurement: at every trigger fire the
full-context learner's current read is recorded next to the call,
without changing issuance. States are explicit per fire (ok / cold /
no_weights / missing_features / error), never silently skipped, and
the summary publishes agreement / veto / Brier over ok reads only."""
import asyncio
import hashlib
import math
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MIN_LABELS,
    PolymarketFullContextChallenger,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    MODEL,
    PolymarketTriggerChallenger,
    watch_window,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
    learner_read,
)
from parlay_bot.storage.hot import SQLiteHotStore
from tests.test_polymarket_oracle_challenger import current_inputs

WS = 1_796_184_000  # a 15m (and 5m) window start


def _store(tmp_path, name="s2.sqlite"):
    store = SQLiteHotStore(tmp_path / name)
    PolymarketFullContextChallenger(store).initialize()
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger


def _seed_weights(store, market, *, updates, bias=None):
    weights = [math.log(4.0) if bias is None else bias] + [0.0] * 20
    encoded = canonical(weights)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_fullctx_weights
               (asset,horizon,resolution_source,model_version,weights_json,
                weights_sha256,updates,trained_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (market.asset, market.horizon, market.resolution_source,
             LEARNER_MODEL, encoded,
             hashlib.sha256(encoded.encode()).hexdigest(), updates,
             datetime.now(UTC).isoformat()),
        )


def _fire(market, **overrides):
    fire = {
        "trigger_model": MODEL, "slug": market.slug,
        "condition_id": market.condition_id, "asset": market.asset,
        "horizon": market.horizon,
        "resolution_source": market.resolution_source,
        "issued_at": datetime.now(UTC), "direction": "UP",
        "entry_price": 0.34, "mid_price": 0.345, "displacement": 0.001,
    }
    fire.update(overrides)
    return fire


def test_learner_read_states_and_probability(tmp_path):
    store, _ = _store(tmp_path)
    market, _ref = current_inputs(datetime.now(UTC))
    features = (0.0,) * 20
    read = learner_read(store, asset="BTC", horizon=5,
                        resolution_source=market.resolution_source,
                        features=features)
    assert read["state"] == "no_weights"
    assert read["probability_up"] is None and read["direction"] is None
    _seed_weights(store, market, updates=MIN_LABELS - 1)
    read = learner_read(store, asset="BTC", horizon=5,
                        resolution_source=market.resolution_source,
                        features=features)
    assert read["state"] == "cold"
    assert read["probability_up"] == pytest.approx(0.8)  # sigmoid(ln 4)
    assert read["direction"] == "UP"
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_poly_fullctx_weights SET updates=?",
            (MIN_LABELS,))
    read = learner_read(store, asset="BTC", horizon=5,
                        resolution_source=market.resolution_source,
                        features=features)
    assert read["state"] == "ok" and read["weights_updates"] == MIN_LABELS


def test_learner_read_corrupt_weights_are_an_error_state(tmp_path):
    store, _ = _store(tmp_path)
    market, _ref = current_inputs(datetime.now(UTC))
    _seed_weights(store, market, updates=MIN_LABELS)
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_poly_fullctx_weights SET weights_json=?",
            (canonical([0.0] * 5),))  # wrong length + sha mismatch
    read = learner_read(store, asset="BTC", horizon=5,
                        resolution_source=market.resolution_source,
                        features=(0.0,) * 20)
    assert read["state"] == "error"
    assert read["probability_up"] is None


def test_record_for_fire_missing_inputs_are_recorded_not_skipped(tmp_path):
    store, _ = _store(tmp_path)
    market, ref = current_inputs(datetime.now(UTC))
    measurement = TriggerLearnerMeasurement(store)
    assert measurement.record_for_fire(fire=_fire(market)) \
        == "missing_features"
    assert measurement.record_for_fire(
        fire=_fire(market, slug="other-slug"), notice=market) \
        == "missing_features"
    summary = measurement.summary()
    assert summary["reads"] == 2
    assert summary["by_state"]["missing_features"] == 2
    assert summary["ok_reads"] == 0
    assert summary["agreement_rate"] is None
    with store.connect() as conn:
        details = {row["slug"]: row["state_detail"] for row in conn.execute(
            "SELECT slug,state_detail "
            "FROM rival_poly_trigger_learner_reads").fetchall()}
    assert details[market.slug] == "no_fresh_notice"
    assert details["other-slug"] == "no_oracle_reference"
    assert ref is not None  # the valid reference was simply not passed


def test_record_for_fire_ok_read_and_summary(tmp_path):
    store, challenger = _store(tmp_path)
    market, ref = current_inputs(datetime.now(UTC))
    _seed_weights(store, market, updates=MIN_LABELS)
    assert challenger.record_call(
        slug=market.slug, condition_id=market.condition_id,
        resolution_source=market.resolution_source,
        window_start=int(market.issued.timestamp()),
        issued_at=datetime.now(UTC), direction="Up", entry_price=0.34,
        mid_price=0.345, up_ask=0.34, down_ask=0.65, displacement=0.001,
        reference_price=65000.0, spot_price=65100.0, trigger_meta={},
        model=MODEL, asset="BTC", window_seconds=300) is True
    measurement = TriggerLearnerMeasurement(store)
    state = measurement.record_for_fire(
        fire=_fire(market), notice=market, reference=ref)
    assert state == "ok"
    # One read per (variant, slug): a repeat fire records nothing new.
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market, reference=ref) == "ok"
    summary = measurement.summary()
    assert summary["reads"] == 1 and summary["ok_reads"] == 1
    assert summary["agreement_rate"] == 1.0 and summary["veto_rate"] == 0.0
    assert summary["graded_ok_reads"] == 0
    assert summary["learner_brier_on_trigger_windows"] is None
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes VALUES (?,?,?,?,?,?,?)",
            (market.slug, market.condition_id, "UP",
             datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(),
             "x", "{}"),
        )
    summary = measurement.summary()
    assert summary["graded_ok_reads"] == 1
    assert summary["learner_brier_on_trigger_windows"] == \
        pytest.approx((0.8 - 1.0) ** 2)
    assert summary["trigger_brier_same_windows"] == 0.0
    assert summary["trigger_after_fee_mean_net_cents_same_windows"] > 0
    assert summary["promoted"] is False


def test_record_for_fire_veto_direction_counts_against_agreement(tmp_path):
    store, _ = _store(tmp_path)
    market, ref = current_inputs(datetime.now(UTC))
    _seed_weights(store, market, updates=MIN_LABELS, bias=-math.log(4.0))
    measurement = TriggerLearnerMeasurement(store)
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market, reference=ref) == "ok"
    summary = measurement.summary()
    assert summary["agreement_rate"] == 0.0 and summary["veto_rate"] == 1.0


class _Clock:
    def __init__(self, start):
        self.t = float(start)

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += max(0.0, seconds) + 0.05


def _candles(displacement):
    close = 100.0 * (1 + displacement)
    return [[WS, 99.0, 101.0, 100.0, close, 5.0],
            [WS + 60, 99.0, 101.0, 100.0, close, 5.0]]


def test_watch_window_fire_observer_measures_without_touching_issuance(
        tmp_path):
    _, challenger = _store(tmp_path)
    clock = _Clock(WS + 130)
    fires = []

    async def fetch_spot():
        return _candles(0.001)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": "500"}],
                 "bids": [{"price": "0.33", "size": "10"}]}, 0.345)

    async def fetch_recheck(token_id):
        return 0.345

    async def observer(fire):
        fires.append(fire)

    async def broken_observer(fire):
        raise RuntimeError("measurement exploded")

    result = asyncio.run(watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id="1" * 40, down_token_id="2" * 40,
        variants=(BASE_VARIANT,), fetch_spot=fetch_spot,
        fetch_book=fetch_book, fetch_recheck=fetch_recheck,
        fire_observer=observer, now_fn=clock.now, sleep_fn=clock.sleep))
    assert result["outcome"] == "fired"
    assert len(fires) == 1
    assert fires[0]["trigger_model"] == MODEL
    assert fires[0]["direction"] == "UP"
    assert fires[0]["entry_price"] == 0.34
    assert fires[0]["horizon"] == 15

    # A broken observer never reaches issuance: the call still records.
    _, challenger2 = _store(tmp_path, "s2-broken.sqlite")
    clock2 = _Clock(WS + 130)
    result = asyncio.run(watch_window(
        challenger2, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id="1" * 40, down_token_id="2" * 40,
        variants=(BASE_VARIANT,), fetch_spot=fetch_spot,
        fetch_book=fetch_book, fetch_recheck=fetch_recheck,
        fire_observer=broken_observer,
        now_fn=clock2.now, sleep_fn=clock2.sleep))
    assert result["outcome"] == "fired"
    assert challenger2.summary()["calls"] == 1


def test_record_for_fire_records_the_reference_failure_reason(tmp_path):
    store, _ = _store(tmp_path)
    market, _ref = current_inputs(datetime.now(UTC))
    measurement = TriggerLearnerMeasurement(store)
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market,
        reference_reason="tick_stale") == "missing_features"
    with store.connect() as conn:
        row = conn.execute(
            "SELECT state_detail,evidence_json "
            "FROM rival_poly_trigger_learner_reads").fetchone()
    assert row["state_detail"] == "no_oracle_reference:tick_stale"
    import json as _json
    evidence = _json.loads(row["evidence_json"])
    assert evidence["reference_reason"] == "tick_stale"


def test_reference_failure_transience_matches_the_measured_split():
    from parlay_bot.perpetuals.polymarket_trigger_measurement import (
        TRANSIENT_REFERENCE_REASONS,
        reference_failure_is_transient,
    )
    # The bars a bounded in-window retry can cure.
    for reason in ("notice_incomplete", "tick_stale", "tick_ahead",
                   "too_few_ticks", "span_insufficient",
                   "quote_misaligned"):
        assert reason in TRANSIENT_REFERENCE_REASONS
        assert reference_failure_is_transient(
            notice_found=True, reason=reason)
    # Final bars: recorded at once, never retried into another label.
    for reason in ("stream_not_ready", "notice_scope", "rules_mismatch",
                   "window_remaining", "volatility_invalid",
                   "clock_unaware", None):
        assert not reference_failure_is_transient(
            notice_found=True, reason=reason)
    # A notice the scan never returned can still arrive on a re-fetch.
    assert reference_failure_is_transient(notice_found=False, reason=None)


def test_record_for_fire_stamps_strike_source_in_evidence(tmp_path):
    import json as _json

    store, _ = _store(tmp_path)
    market, ref = current_inputs(datetime.now(UTC))
    measurement = TriggerLearnerMeasurement(store)
    # A completed read on the notice's own Gamma strike.
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market, reference=ref,
        strike_source="gamma") == "no_weights"
    # A completed read rescued by the boundary-tick fallback.
    assert measurement.record_for_fire(
        fire=_fire(market, slug="boundary-slug"), notice=market,
        reference=ref, strike_source="boundary_tick") == "no_weights"
    # No strike ever in play: the field is present and null.
    assert measurement.record_for_fire(
        fire=_fire(market, slug="bare-slug")) == "missing_features"
    with store.connect() as conn:
        rows = {row["slug"]: _json.loads(row["evidence_json"])
                for row in conn.execute(
                    "SELECT slug,evidence_json "
                    "FROM rival_poly_trigger_learner_reads").fetchall()}
    assert rows[market.slug]["strike_source"] == "gamma"
    assert rows["boundary-slug"]["strike_source"] == "boundary_tick"
    assert rows["bare-slug"]["strike_source"] is None


def test_record_for_fire_stamps_strike_source_column(tmp_path):
    # The 2026-12-16 promotion: the same values the evidence carries,
    # in the row's own column, so settled reads group by strike
    # source with one query.
    store, _ = _store(tmp_path)
    market, ref = current_inputs(datetime.now(UTC))
    measurement = TriggerLearnerMeasurement(store)
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market, reference=ref,
        strike_source="gamma") == "no_weights"
    assert measurement.record_for_fire(
        fire=_fire(market, slug="boundary-slug"), notice=market,
        reference=ref, strike_source="boundary_tick") == "no_weights"
    assert measurement.record_for_fire(
        fire=_fire(market, slug="bare-slug")) == "missing_features"
    with store.connect() as conn:
        rows = {row["slug"]: row["strike_source"]
                for row in conn.execute(
                    "SELECT slug,strike_source "
                    "FROM rival_poly_trigger_learner_reads").fetchall()}
    assert rows[market.slug] == "gamma"
    assert rows["boundary-slug"] == "boundary_tick"
    assert rows["bare-slug"] is None


def test_strike_source_migration_backfills_from_evidence(tmp_path):
    # A reads table created before the column existed: initialize()
    # adds the column and backfills it from each row's own evidence;
    # a row whose evidence never named a source stays NULL.
    import json as _json

    store = SQLiteHotStore(tmp_path / "legacy.sqlite")
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE rival_poly_trigger_learner_reads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                trigger_direction TEXT NOT NULL,
                entry_price DOUBLE PRECISION,
                learner_model TEXT NOT NULL,
                learner_state TEXT NOT NULL,
                state_detail TEXT,
                probability_up DOUBLE PRECISION,
                learner_direction TEXT,
                weights_sha256 TEXT, weights_updates INTEGER,
                features_json TEXT,
                provenance TEXT NOT NULL DEFAULT 'fire_moment',
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                UNIQUE(trigger_model, slug)
            );
        """)
        for slug, source in (("gamma-slug", "gamma"),
                             ("tick-slug", "boundary_tick"),
                             ("bare-slug", None)):
            evidence = _json.dumps({"slug": slug,
                                    "strike_source": source})
            conn.execute(
                """INSERT INTO rival_poly_trigger_learner_reads
                   (trigger_model,slug,condition_id,asset,horizon,
                    resolution_source,recorded_at,trigger_direction,
                    entry_price,learner_model,learner_state,
                    state_detail,probability_up,learner_direction,
                    weights_sha256,weights_updates,features_json,
                    provenance,evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (MODEL, slug, f"cond-{slug}", "BTC", 15, "polymarket",
                 datetime.now(UTC).isoformat(), "UP", 0.34,
                 LEARNER_MODEL, "no_weights", None, None, None, None,
                 None, None, "fire_moment", "x" * 64, evidence))
    TriggerLearnerMeasurement(store).initialize()
    with store.connect() as conn:
        rows = {row["slug"]: row["strike_source"]
                for row in conn.execute(
                    "SELECT slug,strike_source "
                    "FROM rival_poly_trigger_learner_reads").fetchall()}
    assert rows == {"gamma-slug": "gamma",
                    "tick-slug": "boundary_tick",
                    "bare-slug": None}


def test_record_for_fire_carries_reference_attempts_in_evidence(tmp_path):
    import json as _json

    store, _ = _store(tmp_path)
    market, _ref = current_inputs(datetime.now(UTC))
    measurement = TriggerLearnerMeasurement(store)
    assert measurement.record_for_fire(
        fire=_fire(market), notice=market,
        reference_reason="notice_incomplete",
        reference_attempts=7) == "missing_features"
    with store.connect() as conn:
        row = conn.execute(
            "SELECT state_detail,evidence_json "
            "FROM rival_poly_trigger_learner_reads").fetchone()
    assert row["state_detail"] == "no_oracle_reference:notice_incomplete"
    evidence = _json.loads(row["evidence_json"])
    assert evidence["reference_attempts"] == 7
    assert evidence["reference_reason"] == "notice_incomplete"
