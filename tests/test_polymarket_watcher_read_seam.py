"""Slice S5b — the watcher-read seam: every trigger fire carries a
learner read, and every base-variant read a composed decision.

Watcher-origin fires (and in-bot orphans) never got a fire-moment
read — S2's observer runs only on the in-bot watcher's own fires.
The seam closes with as-of reads: provenance ``ingest_asof``, state
``missing_features`` (the fire-moment notice + oracle reference were
never recorded, so no probability is fabricated), with the estate
features and weights knowability proven as of the fire under their
recording-time bars and carried in the read's evidence. These tests
pin the bars: a candle recorded after the fire must not count even
when its close predates the fire; a context observed after the fire
must not count; weights that moved after the fire are named
unknowable, never scored.
"""
import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    PolymarketFullContextChallenger,
    perp_context_features,
    perp_context_features_asof,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import (
    make_http_app,
    signed_line,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    ASOF_STATE_DETAIL,
    TriggerLearnerMeasurement,
    weights_asof_status,
)
from parlay_bot.storage.hot import SQLiteHotStore

SECRET = "seam-test-secret"
CAP80 = "polymarket-desk-trigger-cap80-v1"
SOURCE = "chainlink"


def _store(tmp_path, name="s5b.sqlite"):
    store = SQLiteHotStore(tmp_path / name)
    PolymarketFullContextChallenger(store).initialize()
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    measurement = TriggerLearnerMeasurement(store)
    measurement.initialize()
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS perp_market_candles (
                venue TEXT NOT NULL, contract TEXT NOT NULL,
                quote TEXT NOT NULL, interval_minutes INTEGER NOT NULL,
                opened_at TEXT NOT NULL, closed_at TEXT NOT NULL,
                first_observed_at TEXT NOT NULL,
                open_price DOUBLE PRECISION NOT NULL,
                high_price DOUBLE PRECISION NOT NULL,
                low_price DOUBLE PRECISION NOT NULL,
                close_price DOUBLE PRECISION NOT NULL,
                volume_base DOUBLE PRECISION NOT NULL,
                trades INTEGER NOT NULL,
                PRIMARY KEY (venue,contract,quote,interval_minutes,opened_at)
            );
            CREATE TABLE IF NOT EXISTS perp_market_contexts (
                venue TEXT NOT NULL, contract TEXT NOT NULL,
                quote TEXT NOT NULL, observed_at TEXT NOT NULL,
                mark_price DOUBLE PRECISION NOT NULL,
                oracle_price DOUBLE PRECISION NOT NULL,
                funding_rate DOUBLE PRECISION NOT NULL,
                open_interest_base DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (venue,contract,quote,observed_at)
            );
        """)
    return store, challenger, measurement, engine


def _seed_estate(store, fire, *, poison_candle=False,
                 poison_context=False):
    closed = (fire - timedelta(minutes=2)).isoformat()
    opened = (fire - timedelta(minutes=7)).isoformat()
    with store.connect() as conn:
        for venue, contract, close in (
            ("binance", "BTCUSDT", 65100.), ("hyperliquid", "BTC", 65200.),
            ("okx", "BTC-USDT-SWAP", 65050.),
        ):
            conn.execute(
                """INSERT INTO perp_market_candles
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, contract, "USDT", 5, opened, closed, closed,
                 65000., 65300., 64900., close, 10., 100),
            )
            conn.execute(
                """INSERT INTO perp_market_contexts
                   VALUES (?,?,?,?,?,?,?,?)""",
                (venue, contract, "USDT", closed, close + 10., close,
                 0.0001, 12000000.),
            )
        if poison_candle:
            # Archive-style arrival: the bar closed before the fire
            # but only reached the store an hour after it. Extreme
            # price so any leak moves the features visibly.
            conn.execute(
                """INSERT INTO perp_market_candles
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("binance", "BTCUSDT", "USDT", 5,
                 (fire - timedelta(minutes=6)).isoformat(),
                 (fire - timedelta(minutes=1)).isoformat(),
                 (fire + timedelta(hours=1)).isoformat(),
                 65000., 65300., 29000., 30000., 10., 100),
            )
        if poison_context:
            conn.execute(
                """INSERT INTO perp_market_contexts
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("bitget", "BTCUSDT", "USDT",
                 (fire + timedelta(minutes=5)).isoformat(),
                 65110., 65100., 0.01, 12000000.),
            )


def _seed_weights(store, *, updates, trained_at, asset="BTC",
                  horizon=15):
    weights = [0.0] * 21
    encoded = canonical(weights)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_fullctx_weights
               (asset,horizon,resolution_source,model_version,
                weights_json,weights_sha256,updates,trained_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(asset,horizon,resolution_source,model_version)
               DO UPDATE SET weights_json=excluded.weights_json,
                   weights_sha256=excluded.weights_sha256,
                   updates=excluded.updates,
                   trained_at=excluded.trained_at""",
            (asset, horizon, SOURCE, LEARNER_MODEL, encoded,
             hashlib.sha256(encoded.encode()).hexdigest(), updates,
             trained_at.isoformat()),
        )


def _call(challenger, *, slug, issued_at, model=BASE_MODEL,
          origin=None, window=900):
    meta = {"feed": "ws"}
    if origin:
        meta["origin"] = origin
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source=SOURCE,
        window_start=int(issued_at.timestamp()) - 130,
        issued_at=issued_at, direction="Up", entry_price=0.35,
        mid_price=0.345, up_ask=0.35, down_ask=0.66,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta=meta, model=model, asset="BTC",
        window_seconds=window)
    assert inserted
    return slug


def _read_row(store, slug, model=BASE_MODEL):
    with store.connect() as conn:
        return conn.execute(
            """SELECT * FROM rival_poly_trigger_learner_reads
               WHERE trigger_model=? AND slug=?""",
            (model, slug),
        ).fetchone()


# ---- the as-of estate bars --------------------------------------------


def test_estate_asof_matches_live_when_all_recorded_in_time(tmp_path):
    store, *_ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _seed_estate(store, fire)
    asof = perp_context_features_asof(store, "BTC", as_of=fire)
    live = perp_context_features(store, "BTC", now=fire)
    assert asof == live
    assert asof[2] == 3 / 11  # all three venues fresh


def test_estate_asof_excludes_candle_recorded_after_fire(tmp_path):
    store, *_ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _seed_estate(store, fire, poison_candle=True)
    asof = perp_context_features_asof(store, "BTC", as_of=fire)
    live = perp_context_features(store, "BTC", now=fire)
    # The poison bar is the latest binance close before the fire, so
    # the event-time-only live path uses it; the recording-time bar
    # is the only thing keeping it out of the as-of read.
    assert live != asof
    assert asof[0] == pytest.approx(100 * 0.001537, abs=1e-3)


def test_estate_asof_excludes_context_observed_after_fire(tmp_path):
    store, *_ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _seed_estate(store, fire, poison_context=True)
    asof = perp_context_features_asof(store, "BTC", as_of=fire)
    assert asof[3] == pytest.approx(0.1)  # median funding of 3 venues
    assert asof[4] == 0.0  # identical fundings: zero dispersion
    late = perp_context_features(
        store, "BTC", now=fire + timedelta(minutes=10))
    # A late live read sees the post-fire context: the funding
    # dispersion feature moves even though the median does not.
    assert late[4] > 1.0


def test_estate_asof_rejects_naive_clock(tmp_path):
    store, *_ = _store(tmp_path)
    with pytest.raises(ValueError):
        perp_context_features_asof(
            store, "BTC", as_of=datetime(2026, 1, 1))


# ---- the as-of weights verdict -----------------------------------------


def test_weights_asof_status_verdicts(tmp_path):
    store, *_ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    absent = weights_asof_status(
        store, asset="BTC", horizon=15, resolution_source=SOURCE,
        as_of=fire)
    assert absent["status"] == "absent"
    _seed_weights(store, updates=5,
                  trained_at=fire - timedelta(minutes=1))
    cold = weights_asof_status(
        store, asset="BTC", horizon=15, resolution_source=SOURCE,
        as_of=fire)
    assert cold["status"] == "asof" and cold["would_be_state"] == "cold"
    assert cold["weights_updates"] == 5 and cold["weights_sha256"]
    _seed_weights(store, updates=150,
                  trained_at=fire - timedelta(minutes=1))
    ok = weights_asof_status(
        store, asset="BTC", horizon=15, resolution_source=SOURCE,
        as_of=fire)
    assert ok["status"] == "asof" and ok["would_be_state"] == "ok"
    _seed_weights(store, updates=150,
                  trained_at=fire + timedelta(minutes=1))
    moved = weights_asof_status(
        store, asset="BTC", horizon=15, resolution_source=SOURCE,
        as_of=fire)
    assert moved["status"] == "advanced"
    assert moved["weights_sha256"] is None  # later weights never shown


# ---- the as-of read itself ----------------------------------------------


def test_record_asof_writes_honest_ingest_row(tmp_path):
    store, challenger, measurement, _ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _seed_estate(store, fire)
    _seed_weights(store, updates=5,
                  trained_at=fire - timedelta(minutes=1))
    slug = _call(challenger, slug="btc-updown-15m-seam-a",
                 issued_at=fire, origin="virginia-watcher")
    with store.connect() as conn:
        call = conn.execute(
            "SELECT * FROM rival_poly_trigger_calls WHERE slug=?",
            (slug,)).fetchone()
    assert measurement.record_asof_for_call(call) == "missing_features"
    assert measurement.record_asof_for_call(call) == "duplicate"
    row = _read_row(store, slug)
    assert row["provenance"] == "ingest_asof"
    assert row["learner_state"] == "missing_features"
    assert row["state_detail"] == ASOF_STATE_DETAIL
    # Nothing fabricated: no probability, direction, features, or
    # weights claimed on the read itself.
    assert row["probability_up"] is None
    assert row["learner_direction"] is None
    assert row["features_json"] is None
    assert row["weights_sha256"] is None
    assert row["recorded_at"] > fire.isoformat()
    evidence = json.loads(row["evidence_json"])
    assert evidence["provenance"] == "ingest_asof"
    assert evidence["origin"] == "virginia-watcher"
    proof = evidence["asof_proof"]
    assert proof["missing_inputs"] == ["fresh_notice", "oracle_reference"]
    assert proof["weights"]["status"] == "asof"
    assert proof["weights"]["would_be_state"] == "cold"
    assert list(proof["estate_features"]) == list(
        perp_context_features_asof(store, "BTC", as_of=fire))


def test_record_asof_names_advanced_weights_unprovable(tmp_path):
    store, challenger, measurement, _ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _seed_weights(store, updates=150,
                  trained_at=fire + timedelta(minutes=3))
    slug = _call(challenger, slug="btc-updown-15m-seam-b",
                 issued_at=fire, origin="virginia-watcher")
    with store.connect() as conn:
        call = conn.execute(
            "SELECT * FROM rival_poly_trigger_calls WHERE slug=?",
            (slug,)).fetchone()
    assert measurement.record_asof_for_call(call) == "missing_features"
    evidence = json.loads(_read_row(store, slug)["evidence_json"])
    assert evidence["asof_proof"]["weights"]["status"] == "advanced"


# ---- the sweep: coverage for every orphan --------------------------------


def test_sweep_covers_watcher_and_inbot_orphans_any_variant(tmp_path):
    store, challenger, measurement, _ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    _call(challenger, slug="btc-updown-15m-seam-c", issued_at=fire,
          origin="virginia-watcher")
    _call(challenger, slug="btc-updown-15m-seam-d", issued_at=fire)
    _call(challenger, slug="btc-updown-15m-seam-e", issued_at=fire,
          model=CAP80, origin="virginia-watcher")
    young = datetime.now(UTC) - timedelta(seconds=30)
    _call(challenger, slug="btc-updown-15m-seam-f", issued_at=young,
          origin="virginia-watcher")
    counts = measurement.record_missing_reads()
    assert counts["recorded"] == 3 and counts["errors"] == 0
    assert counts["by_state"] == {"missing_features": 3}
    # The young fire is left for a possible fire-moment read.
    assert _read_row(store, "btc-updown-15m-seam-f") is None
    for slug, model in (("btc-updown-15m-seam-c", BASE_MODEL),
                        ("btc-updown-15m-seam-d", BASE_MODEL),
                        ("btc-updown-15m-seam-e", CAP80)):
        row = _read_row(store, slug, model)
        assert row is not None and row["provenance"] == "ingest_asof"
    # Exactly-once: a second sweep records nothing.
    assert measurement.record_missing_reads()["recorded"] == 0
    summary = measurement.summary()
    assert summary["by_state"]["missing_features"] == 3


def test_fire_moment_and_asof_reads_never_double(tmp_path):
    store, challenger, measurement, _ = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    slug_a = _call(challenger, slug="btc-updown-15m-seam-g",
                   issued_at=fire, origin="virginia-watcher")
    slug_b = _call(challenger, slug="btc-updown-15m-seam-h",
                   issued_at=fire)
    # A: the as-of sweep lands first; a later fire-moment attempt
    # must not overwrite it (the row's provenance stays honest).
    assert measurement.record_missing_reads()["recorded"] == 2
    fire_dict = {
        "trigger_model": BASE_MODEL, "slug": slug_a,
        "condition_id": f"cond-{slug_a}", "asset": "BTC", "horizon": 15,
        "resolution_source": SOURCE, "issued_at": fire,
        "direction": "UP", "entry_price": 0.35,
    }
    measurement.record_for_fire(fire=fire_dict, notice=None,
                                reference=None)
    assert _read_row(store, slug_a)["provenance"] == "ingest_asof"
    # B was covered by the same sweep; remove its read to prove the
    # opposite order too: fire-moment first, sweep finds nothing.
    with store.connect() as conn:
        conn.execute(
            "DELETE FROM rival_poly_trigger_learner_reads WHERE slug=?",
            (slug_b,))
    fire_dict["slug"] = slug_b
    fire_dict["condition_id"] = f"cond-{slug_b}"
    state = measurement.record_for_fire(
        fire=fire_dict, notice=None, reference=None)
    assert state == "missing_features"
    assert _read_row(store, slug_b)["provenance"] == "fire_moment"
    assert measurement.record_missing_reads()["recorded"] == 0


# ---- composition over as-of reads -----------------------------------------


def test_composed_decision_for_asof_read_is_unavailable(tmp_path):
    store, challenger, measurement, engine = _store(tmp_path)
    fire = datetime.now(UTC) - timedelta(minutes=12)
    slug = _call(challenger, slug="btc-updown-15m-seam-i",
                 issued_at=fire, origin="virginia-watcher")
    assert measurement.record_missing_reads()["recorded"] == 1
    assert engine.compose_for_slug(slug) == "unavailable"
    with store.connect() as conn:
        row = conn.execute(
            """SELECT * FROM rival_poly_composed_decisions
               WHERE slug=?""", (slug,)).fetchone()
    assert row["decision"] == "unavailable"
    assert row["read_provenance"] == "ingest_asof"
    assert row["probability_up"] is None
    coverage = engine.coverage()
    assert coverage["calls_without_read"] == 0
    assert coverage["reads_without_decision"] == 0
    assert coverage["decisions_without_read"] == 0
    assert coverage["reads_by_provenance"] == {"ingest_asof": 1}
    # Replay is exactly-once.
    assert engine.compose_pending()["composed"] == 0


# ---- migrations -------------------------------------------------------------


def test_reads_provenance_migration_defaults_existing_rows(tmp_path):
    store = SQLiteHotStore(tmp_path / "mig.sqlite")
    PolymarketFullContextChallenger(store).initialize()
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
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
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                UNIQUE(trigger_model, slug)
            );
            INSERT INTO rival_poly_trigger_learner_reads
                (trigger_model,slug,condition_id,asset,horizon,
                 resolution_source,recorded_at,trigger_direction,
                 entry_price,learner_model,learner_state,state_detail,
                 probability_up,learner_direction,weights_sha256,
                 weights_updates,features_json,evidence_sha256,
                 evidence_json)
                VALUES ('m','s','c','BTC',15,'chainlink','2026-12-02',
                        'UP',0.5,'learner','cold',NULL,0.4,'DOWN',
                        NULL,3,NULL,'aa','{}');
        """)
    TriggerLearnerMeasurement(store).initialize()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT provenance FROM rival_poly_trigger_learner_reads"
        ).fetchone()
    assert row["provenance"] == "fire_moment"


def test_decisions_provenance_migration_backfills_from_read(tmp_path):
    # Manual setup: the composed engine must NOT be initialized
    # before the old-shape decisions table exists.
    store = SQLiteHotStore(tmp_path / "mig2.sqlite")
    PolymarketFullContextChallenger(store).initialize()
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    slug = "btc-updown-15m-seam-j"
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,provenance,
                evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, f"cond-{slug}", "BTC", 15, SOURCE,
             "2026-12-02T00:00:00+00:00", "UP", 0.35,
             LEARNER_MODEL, "missing_features", ASOF_STATE_DETAIL,
             None, None, None, None, None, "ingest_asof",
             "aa" * 32, "{}"),
        )
        conn.executescript("""
            CREATE TABLE rival_poly_composed_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL,
                trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                read_recorded_at TEXT NOT NULL,
                trigger_direction TEXT NOT NULL,
                entry_price DOUBLE PRECISION,
                learner_model TEXT NOT NULL,
                learner_state TEXT NOT NULL,
                state_detail TEXT,
                probability_up DOUBLE PRECISION,
                learner_direction TEXT,
                weights_sha256 TEXT, weights_updates INTEGER,
                decision TEXT NOT NULL,
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                UNIQUE(trigger_model, slug)
            );
        """)
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (model,trigger_model,slug,condition_id,asset,horizon,
                resolution_source,decided_at,read_recorded_at,
                trigger_direction,entry_price,learner_model,
                learner_state,state_detail,probability_up,
                learner_direction,weights_sha256,weights_updates,
                decision,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("polymarket-composed-engine-v1", BASE_MODEL, slug,
             f"cond-{slug}", "BTC", 15, SOURCE,
             "2026-12-02T00:01:00+00:00", "2026-12-02T00:00:00+00:00",
             "UP", 0.35, LEARNER_MODEL, "missing_features",
             ASOF_STATE_DETAIL, None, None, None, None,
             "unavailable", "bb" * 32, "{}"),
        )
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    with store.connect() as conn:
        row = conn.execute(
            """SELECT read_provenance FROM rival_poly_composed_decisions
               WHERE slug=?""", (slug,)).fetchone()
    assert row["read_provenance"] == "ingest_asof"


# ---- the ingest endpoint hook -----------------------------------------------


def _http_payload(slug):
    kwargs = {
        "slug": slug, "condition_id": "0x" + "ab" * 32,
        "resolution_source": SOURCE, "window_start": 1_796_184_000,
        "issued_at": datetime.fromtimestamp(
            1_796_184_000 + 130, UTC).isoformat(),
        "direction": "Up", "entry_price": 0.345, "mid_price": 0.345,
        "up_ask": 0.35, "down_ask": 0.66, "displacement": 0.001,
        "reference_price": 100.0, "spot_price": 100.1,
        "trigger_meta": {"feed": "ws", "origin": "virginia-watcher"},
        "model": BASE_MODEL, "asset": "BTC", "window_seconds": 900,
    }
    return {"kind": "call", "model": BASE_MODEL, "slug": slug,
            "kwargs": kwargs}


def test_ingest_endpoint_after_apply_hook(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    store = SQLiteHotStore(tmp_path / "hook.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    seen = []
    app = make_http_app(challenger, secret=SECRET,
                        after_apply=seen.append)

    async def post(slug):
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/trigger-ingest",
                json={"lines": [signed_line(SECRET,
                                             _http_payload(slug))]})
            return resp.status, await resp.json()
        finally:
            await client.close()

    status, body = asyncio.run(post("btc-updown-15m-seam-k"))
    assert status == 200 and body["counts"] == {"inserted": 1}
    assert len(seen) == 1 and seen[0][0]["status"] == "inserted"

    def boom(results):
        raise RuntimeError("hook failure must not fail ingest")

    app2 = make_http_app(challenger, secret=SECRET, after_apply=boom)

    async def post2(slug):
        client = TestClient(TestServer(app2))
        await client.start_server()
        try:
            resp = await client.post(
                "/trigger-ingest",
                json={"lines": [signed_line(SECRET,
                                             _http_payload(slug))]})
            return resp.status
        finally:
            await client.close()

    assert asyncio.run(post2("btc-updown-15m-seam-l")) == 200
