"""The multi-exchange issuer's 30-day skill aggregate must have its
partial covering index over the forward audit ledger.

``MultiExchangeResearch.issue`` runs, once per cycle and per model, a
30-day ``GROUP BY asset, venue, horizon_minutes`` with ``COUNT(*)`` /
``SUM(model_brier)`` over the settled, scored rows of one model in
``perp_forward_audit``. No index led with model_version, so the
aggregate seq-scanned the whole audit heap (measured on production
2026-12-20: ~846k matching rows, ~44k heap pages per call, 5.7-6.5 s
under load, and it could not warm up because seq scans bypass the
buffer cache's working set). ``idx_perp_forward_skill`` is a partial
covering index over exactly that slice — model_version plus the
issued_at window, settled and scored rows only, the grouped columns
carried in the index — so the aggregate becomes an index-only scan
over the model's own rows. The index changes no statement and no
result: the second test runs the issuer's exact aggregate over
identical seeded stores, one carrying the index and one not, and
requires identical output.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.forward_audit import MODEL as SOURCE_MODEL
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.storage.hot import SQLiteHotStore

SKILL_INDEX = "idx_perp_forward_skill"
AUDIT_TABLE = "perp_forward_audit"
SKILL_COLUMNS = (
    "model_version", "issued_at", "asset", "venue",
    "horizon_minutes", "model_brier",
)

STAMP = datetime(2026, 12, 20, 11, 0, tzinfo=UTC)
CUTOFF = STAMP - timedelta(days=30)

# The issuer's skill aggregate, verbatim from
# MultiExchangeResearch.issue (multi_exchange.py).
SKILL_SQL = """SELECT asset,venue,horizon_minutes,
                      COUNT(*) AS n,SUM(model_brier) AS loss
               FROM perp_forward_audit
               WHERE model_version=? AND settled_at IS NOT NULL
                 AND model_brier IS NOT NULL
                 AND settled_at<? AND issued_at>=?
               GROUP BY asset,venue,horizon_minutes"""


def _index_columns(store, table: str, name: str):
    """The index's key columns in order, or None when absent."""
    with store.connect() as conn:
        if store.database.backend == "postgres":
            row = conn.execute(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename=? AND indexname=?",
                (table, name),
            ).fetchone()
            if row is None:
                return None
            indexdef = row["indexdef"]
            start = indexdef.index("btree (") + len("btree (")
            depth, end = 1, start
            while depth:
                if indexdef[end] == "(":
                    depth += 1
                elif indexdef[end] == ")":
                    depth -= 1
                end += 1
            cols = indexdef[start:end - 1]
            return tuple(part.strip() for part in cols.split(","))
        rows = conn.execute(f"PRAGMA index_info('{name}')").fetchall()
        if not rows:
            return None
        return tuple(r["name"] for r in sorted(rows, key=lambda r: r["seqno"]))


def _initialize(store) -> None:
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()


def _audit_row(store, *, venue="binance", asset="BTC", horizon=5,
               model=SOURCE_MODEL, ref_opened: datetime,
               issued: datetime, settled: datetime | None,
               brier: float | None) -> None:
    target = ref_opened + timedelta(minutes=horizon)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit
               (venue,contract,quote,asset,horizon_minutes,model_version,
                reference_opened_at,reference_close,issued_at,
                target_opened_at,probability_up,baseline_up,
                training_evaluated,settled_at,outcome_up,realized_close,
                model_brier,baseline_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (venue, f"{asset}-USDT-SWAP", "USDT", asset, horizon, model,
             ref_opened.isoformat(), 100.0, issued.isoformat(),
             target.isoformat(), 0.6, 0.5, 1,
             settled.isoformat() if settled is not None else None,
             1 if settled is not None else None,
             101.0 if settled is not None else None,
             brier, 0.25 if brier is not None else None),
        )


def _seed(store) -> None:
    """One identical production-shaped seed: in-window settled scored
    rows across three groups, plus every exclusion the aggregate's
    predicates carry. Brier values are dyadic rationals so the sums
    are exact in any scan order."""
    base = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    # BTC / binance / 5 — two in-window rows plus the issued_at
    # boundary row (issued exactly at the 30-day cutoff: included).
    _audit_row(store, ref_opened=base, issued=base,
               settled=base + timedelta(hours=1), brier=0.25)
    _audit_row(store, ref_opened=base + timedelta(minutes=5),
               issued=base + timedelta(minutes=5),
               settled=base + timedelta(hours=2), brier=0.0625)
    _audit_row(store, ref_opened=CUTOFF - timedelta(minutes=5),
               issued=CUTOFF, settled=CUTOFF + timedelta(hours=1),
               brier=0.25)
    # BTC / binance / 15 — one in-window row.
    _audit_row(store, horizon=15, ref_opened=base,
               issued=base, settled=base + timedelta(hours=1),
               brier=0.5)
    # ETH / okx / 60 — three in-window rows.
    for i, brier in enumerate((0.140625, 0.140625, 0.25)):
        opened = base + timedelta(minutes=60 * i)
        _audit_row(store, venue="okx", asset="ETH", horizon=60,
                   ref_opened=opened, issued=opened,
                   settled=opened + timedelta(hours=2), brier=brier)
    # Exclusions — none of these may reach the aggregate.
    _audit_row(store, ref_opened=base + timedelta(days=1),
               issued=base + timedelta(days=1), settled=None,
               brier=None)  # still pending
    _audit_row(store, ref_opened=base + timedelta(days=2),
               issued=base + timedelta(days=2),
               settled=base + timedelta(days=2, hours=1),
               brier=None)  # settled but unscored
    _audit_row(store, model="some-other-model-v9",
               ref_opened=base + timedelta(days=3),
               issued=base + timedelta(days=3),
               settled=base + timedelta(days=3, hours=1),
               brier=0.5)  # another model's rows
    _audit_row(store, ref_opened=CUTOFF - timedelta(days=2),
               issued=CUTOFF - timedelta(days=1),
               settled=CUTOFF - timedelta(hours=12),
               brier=0.5)  # issued before the window
    _audit_row(store, ref_opened=base + timedelta(days=4),
               issued=base + timedelta(days=4), settled=STAMP,
               brier=0.5)  # settled exactly at the stamp: excluded
    _audit_row(store, ref_opened=base + timedelta(days=5),
               issued=base + timedelta(days=5),
               settled=STAMP + timedelta(hours=1),
               brier=0.5)  # settled after the stamp


def _skill_rows(store):
    with store.connect() as conn:
        rows = conn.execute(
            SKILL_SQL,
            (SOURCE_MODEL, STAMP.isoformat(), CUTOFF.isoformat()),
        ).fetchall()
    return sorted(
        (r["asset"], r["venue"], int(r["horizon_minutes"]),
         int(r["n"]), float(r["loss"]))
        for r in rows
    )


def test_skill_index_declared(learning_store):
    _initialize(learning_store)
    assert _index_columns(learning_store, AUDIT_TABLE, SKILL_INDEX) \
        == SKILL_COLUMNS


def test_skill_groupby_identical_with_and_without_index(tmp_path):
    covered = SQLiteHotStore(tmp_path / "covered.sqlite")
    bare = SQLiteHotStore(tmp_path / "bare.sqlite")
    try:
        _initialize(covered)
        _initialize(bare)
        assert _index_columns(covered, AUDIT_TABLE, SKILL_INDEX) \
            == SKILL_COLUMNS
        with bare.connect() as conn:
            conn.execute(f"DROP INDEX {SKILL_INDEX}")
        assert _index_columns(bare, AUDIT_TABLE, SKILL_INDEX) is None
        _seed(covered)
        _seed(bare)
        expected = [
            ("BTC", "binance", 5, 3, 0.5625),
            ("BTC", "binance", 15, 1, 0.5),
            ("ETH", "okx", 60, 3, 0.53125),
        ]
        assert _skill_rows(covered) == expected
        assert _skill_rows(bare) == expected
    finally:
        covered.close()
        bare.close()


def test_skill_groupby_served_by_index(learning_store):
    """Postgres only: the new index must be able to serve the issuer's
    aggregate — the planner must reach the rows through it, with the
    model / window / settled / scored predicates pushed into the
    index condition, and no sequential scan of the heap. The competing
    audit indexes are dropped for this test and sequential scans are
    disabled, so the planner has exactly one index path to prove or
    disprove: if the partial predicate or column order cannot serve
    the aggregate, this fails here instead of silently staying a heap
    scan in production. The assertion names the property that
    matters — the aggregate is answered through this index — not one
    plan node: whether the planner wraps the index in an index-only
    scan or a bitmap heap scan is its cost choice on a small fresh
    table (an unset visibility map taxes index-only scans in its
    estimates), and which index it prefers among all of them on
    production's real table statistics is a production measurement
    (taken at deploy time), not something a seeded test schema can
    honestly assert next to the 1.5 GB production heap."""
    store = learning_store
    if store.database.backend != "postgres":
        return
    _initialize(store)
    with store.connect() as conn:
        # Production shape: the source model's settled rows spread
        # across the whole 30-day window, settled an hour after
        # issuance, with other models' rows interleaved — the same
        # distribution the production aggregate aggregates.
        for i in range(3000):
            issued = CUTOFF + timedelta(minutes=14.4 * i)
            for model in (SOURCE_MODEL, "some-other-model-v9"):
                conn.execute(
                    """INSERT INTO perp_forward_audit
                       (venue,contract,quote,asset,horizon_minutes,
                        model_version,reference_opened_at,reference_close,
                        issued_at,target_opened_at,probability_up,
                        baseline_up,training_evaluated,settled_at,
                        outcome_up,realized_close,model_brier,baseline_brier)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("binance", "BTC-USDT-SWAP", "USDT", "BTC", 5,
                     model, issued.isoformat(), 100.0,
                     issued.isoformat(),
                     (issued + timedelta(minutes=5)).isoformat(),
                     0.6, 0.5, 1,
                     (issued + timedelta(hours=1)).isoformat(),
                     1, 101.0, 0.25, 0.25))
        conn.execute("ANALYZE perp_forward_audit")
        for competing in (
                "idx_perp_forward_pending",
                "idx_perp_forward_asset_horizon",
                "idx_perp_forward_score_recent",
                "idx_perp_forward_intel_target",
                "idx_perp_forward_asset_issued",
                "idx_perp_forward_shadow_observe",
                "idx_perp_forward_audit_retention"):
            conn.execute(f"DROP INDEX {competing}")
        conn.execute("SET enable_seqscan=off")
        try:
            plan = "\n".join(
                r["QUERY PLAN"] for r in conn.execute(
                    "EXPLAIN " + SKILL_SQL,
                    (SOURCE_MODEL, STAMP.isoformat(),
                     CUTOFF.isoformat())).fetchall())
        finally:
            conn.execute("SET enable_seqscan=on")
    assert (f"Index Only Scan using {SKILL_INDEX}" in plan
            or f"Bitmap Index Scan on {SKILL_INDEX}" in plan)
    assert "Seq Scan on perp_forward_audit" not in plan
