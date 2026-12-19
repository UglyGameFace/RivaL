"""The composed sweep's pending scan and the coverage provenance read
must have their covering index over the S2 reads ledger.

``_compose_pending`` filters the reads on ``trigger_model``, orders by
``recorded_at`` and reads only ``slug``; ``coverage()`` groups the same
filter by ``provenance``. Without a covering index each call
bitmap-heap-scans the model's whole accumulated history of wide rows
(measured 14.5k heap pages per call and repeated slow-operation
clusters, 2026-12-19). The covering index is what lets both be
index-only scans over the model's own slice. The index changes no
statement and no result — the second test proves composition and
coverage return identical output with and without it.
"""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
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

COVER_INDEX = "idx_poly_trigger_learner_reads_cover"
READS_TABLE = "rival_poly_trigger_learner_reads"

WS = 1_796_184_000
ISSUED = datetime.fromtimestamp(WS + 181, UTC)
OTHER_MODEL = "polymarket-desk-trigger-cap80-v1"


def _index_exists(store, table: str, name: str) -> bool:
    with store.connect() as conn:
        if store.database.backend == "postgres":
            row = conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename=? AND indexname=?",
                (table, name),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? AND name=?",
                (table, name),
            ).fetchone()
    return row is not None


def test_reads_covering_index_declared(learning_store):
    TriggerLearnerMeasurement(learning_store).initialize()
    assert _index_exists(learning_store, READS_TABLE, COVER_INDEX)


def _store(tmp_path, name: str, *, drop_cover: bool):
    store = SQLiteHotStore(tmp_path / name)
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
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
        """)
        if drop_cover:
            conn.execute(f"DROP INDEX {COVER_INDEX}")
    return store, challenger, engine


def _slug(asset: str, window: int, start: int) -> str:
    unit = {300: "5m", 900: "15m", 3600: "1h"}[window]
    return f"{asset.lower()}-updown-{unit}-{start}"


def _call(challenger, *, slug, direction="Up", entry=0.77,
          model=BASE_MODEL, asset="BTC", window=900, start=WS):
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=start,
        issued_at=ISSUED, direction=direction, entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=0.24,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=model, asset=asset, window_seconds=window)
    assert inserted
    return slug


def _read(store, *, slug, state="ok", learner_direction="UP",
          probability=0.62, trigger_model=BASE_MODEL,
          trigger_direction="UP", entry=0.77, asset="BTC", horizon=15,
          recorded_at=ISSUED, provenance="fire_moment"):
    evidence = canonical({"slug": slug, "state": state})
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
            (trigger_model, slug, f"cond-{slug}", asset, horizon,
             "polymarket", recorded_at.isoformat(), trigger_direction,
             entry, "polymarket-fullcontext-logistic-v1", state,
             None if state == "ok" else "seeded", probability,
             learner_direction, "ab" * 32, 137, None, provenance,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _seed(store, challenger):
    """One identical production-shaped seed for both stores: a mixed
    backlog (agree / veto / cold / unavailable), both coverage gaps,
    a second provenance, and another variant's rows that composition
    must leave alone. Reads are seeded newest-first on purpose — the
    sweep must still compose oldest-first."""
    agree = _call(challenger, slug=_slug("BTC", 900, WS))
    _read(store, slug=agree, probability=0.90,
          recorded_at=ISSUED + timedelta(minutes=30))
    veto = _call(challenger, slug=_slug("ETH", 900, WS), asset="ETH")
    _read(store, slug=veto, learner_direction="DOWN",
          recorded_at=ISSUED + timedelta(minutes=10))
    cold = _call(challenger, slug=_slug("SOL", 900, WS), asset="SOL")
    _read(store, slug=cold, state="cold", learner_direction="DOWN",
          probability=0.43832, recorded_at=ISSUED + timedelta(minutes=20))
    unavail = _call(challenger, slug=_slug("XRP", 900, WS), asset="XRP")
    _read(store, slug=unavail, state="missing_features",
          learner_direction=None, probability=None,
          recorded_at=ISSUED, provenance="ingest_asof")
    orphan = _slug("BTC", 300, WS)
    _read(store, slug=orphan, recorded_at=ISSUED + timedelta(minutes=5))
    _call(challenger, slug=_slug("ETH", 300, WS), asset="ETH", window=300)
    other = _call(challenger, slug=_slug("BTC", 3600, WS), window=3600,
                  model=OTHER_MODEL)
    _read(store, slug=other, trigger_model=OTHER_MODEL)


def _decision_rows(store):
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM rival_poly_composed_decisions "
            "ORDER BY slug").fetchall()
    return [
        # Rows are sqlite3.Row / dict_row, not plain dicts: keys()
        # is the cross-backend way to enumerate their columns.
        {key: row[key] for key in row.keys()  # noqa: SIM118
         if key not in ("id", "decided_at")}
        for row in rows
    ]


def _composition_order(store):
    """Slugs in decision-insertion order, with their reads'
    recorded_at — the sweep's replay order, which the covering index
    must not disturb."""
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT d.slug AS slug, r.recorded_at AS recorded_at
               FROM rival_poly_composed_decisions d
               JOIN rival_poly_trigger_learner_reads r
                 ON r.trigger_model=d.trigger_model AND r.slug=d.slug
               ORDER BY d.id""").fetchall()
    return [(row["slug"], row["recorded_at"]) for row in rows]


def test_compose_and_coverage_identical_with_and_without_cover(tmp_path):
    covered, covered_challenger, covered_engine = _store(
        tmp_path, "covered.sqlite", drop_cover=False)
    bare, bare_challenger, bare_engine = _store(
        tmp_path, "bare.sqlite", drop_cover=True)
    assert _index_exists(covered, READS_TABLE, COVER_INDEX)
    assert not _index_exists(bare, READS_TABLE, COVER_INDEX)
    _seed(covered, covered_challenger)
    _seed(bare, bare_challenger)

    covered_counts = covered_engine.compose_pending()
    bare_counts = bare_engine.compose_pending()
    assert covered_counts == bare_counts
    assert covered_counts["composed"] == 4

    assert _decision_rows(covered) == _decision_rows(bare)
    covered_order = _composition_order(covered)
    assert covered_order == _composition_order(bare)
    stamps = [recorded for _, recorded in covered_order]
    assert stamps == sorted(stamps)  # oldest-first replay preserved

    covered_coverage = covered_engine.coverage()
    assert covered_coverage == bare_engine.coverage()
    # The orphan read (no call behind it) can never be composed, so
    # it stands in both gap counts — the coverage read names it
    # rather than the sweep inventing a decision for it.
    assert covered_coverage["reads_without_decision"] == 1
    assert covered_coverage["reads_without_call"] == 1
    assert covered_coverage["calls_without_read"] == 1
    assert covered_coverage["reads_by_provenance"] == {
        "fire_moment": 4, "ingest_asof": 1}


def test_cover_after_legacy_provenance_upgrade(learning_store):
    """An S2 ledger predating provenance must upgrade before the index is built."""
    store = learning_store
    TriggerLearnerMeasurement(store).initialize()
    with store.connect() as conn:
        conn.execute(f"DROP INDEX {COVER_INDEX}")
        conn.execute(f"ALTER TABLE {READS_TABLE} DROP COLUMN provenance")
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,resolution_source,
                recorded_at,trigger_direction,learner_model,learner_state,
                evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, "older", "condition", "BTC", 15, "polymarket",
             ISSUED.isoformat(), "UP", "learner", "cold", "a" * 64, "{}"))
    TriggerLearnerMeasurement(store).initialize()
    TriggerLearnerMeasurement(store).initialize()
    with store.connect() as conn:
        row = conn.execute(
            f"SELECT slug,provenance FROM {READS_TABLE}").fetchone()
        assert (row["slug"], row["provenance"]) == ("older", "fire_moment")
        if store.database.backend == "postgres":
            columns = conn.execute(
                """SELECT attname AS name FROM pg_attribute
                   WHERE attrelid=?::regclass AND attnum>0 ORDER BY attnum""",
                (COVER_INDEX,)).fetchall()
        else:
            columns = conn.execute(f"PRAGMA index_info({COVER_INDEX})").fetchall()
        assert [column["name"] for column in columns] == [
            "trigger_model", "recorded_at", "provenance", "slug"]
