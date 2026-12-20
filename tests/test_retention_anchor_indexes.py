"""Retention's anchor indexes: declared by the table owners, and proof
that retention deletes exactly the same rows with and without them.

The daily cleanup pass (``retention._delete_batched``) locates each
part's newly eligible rows by an anchor predicate — family on the
shadow ledger, (state, issued_at) on the family quote shadow, a bare
issued_at range on the AGED_TABLES, opened_at on the candle table. No
index led with those anchors, so every pass seq-scanned the whole heap
of each table (measured 2026-12-19 on production: the retired rule's
batch select took 8.4 s in isolation returning zero rows, the quote
exited rule's 7.3 s, and one pass put five statements at 5 s or more
inside a single minute). The indexes change no
predicate and no deleted set. One statement changes shape: the
retired rule's ``family IN (...) OR family LIKE '%_venue'`` could
never be served by any btree (the leading-% LIKE arm is not
indexable, and it poisoned the whole OR), so the pass now resolves
the LIKE-matching family names once and deletes them through the
same IN predicate — a row matches the LIKE exactly when its family
is in the resolved list. The equivalence test below runs the real
``retention.run`` over identical seeded stores, one carrying the
indexes and one not, and requires identical per-part counts and
identical remaining rows.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from parlay_bot.archive.perpetual_candles import PerpetualColdArchiveService
from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.perpetuals.path_forward import ProspectivePathLedger
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 30, tzinfo=UTC)

# (index name, table, columns in order) — the retention anchors.
ANCHOR_INDEXES = (
    ("idx_rival_model_shadow_retention_family",
     "rival_model_shadow_forecasts", ("family", "issued_at")),
    ("idx_rival_family_quote_retention",
     "rival_family_quote_shadow", ("state", "issued_at")),
    ("idx_rival_path_targets_retention",
     "rival_forward_path_targets", ("issued_at",)),
    ("idx_rival_forward_paths_retention",
     "rival_forward_paths", ("issued_at",)),
    ("idx_perp_forward_audit_retention",
     "perp_forward_audit", ("issued_at",)),
    ("idx_perp_forward_regimes_retention",
     "perp_forward_regimes", ("issued_at",)),
    ("idx_perp_candles_retention",
     "perp_market_candles", ("opened_at",)),
)


def _index_columns(store, table: str, name: str):
    """The index's columns in order, or None when the index is absent."""
    with store.connect() as conn:
        if store.database.backend == "postgres":
            row = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE tablename=? AND indexname=?",
                (table, name),
            ).fetchone()
            if row is None:
                return None
            indexdef = row["indexdef"]
            cols = indexdef[indexdef.index("(") + 1:indexdef.rindex(")")]
            return tuple(part.strip() for part in cols.split(","))
        rows = conn.execute(f"PRAGMA index_info('{name}')").fetchall()
        if not rows:
            return None
        return tuple(r["name"] for r in sorted(rows, key=lambda r: r["seqno"]))


def test_retention_anchor_indexes_declared(learning_store):
    store = learning_store
    ShadowModelCompetition(store).initialize()
    FamilyQuoteShadow(store).initialize()
    ProspectivePathLedger(store).initialize()
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    PerpetualColdArchiveService(store=store, drive=None, writer=None).initialize()
    for name, table, columns in ANCHOR_INDEXES:
        assert _index_columns(store, table, name) == columns, name


def test_retention_anchor_indexes_serve_the_batch_selects(learning_store):
    """Postgres only: with sequential scans disabled, the planner must
    be able to answer the retired / exempt / quote-exited batch selects
    from the new indexes. If a predicate cannot be served, this fails
    here instead of silently staying a heap scan in production."""
    store = learning_store
    if store.database.backend != "postgres":
        return
    ShadowModelCompetition(store).initialize()
    FamilyQuoteShadow(store).initialize()
    issued = NOW - timedelta(days=3)
    with store.connect() as conn:
        for i in range(3000):
            family = "regime_v1" if i % 3 else "knn21_v1"
            ref = issued - timedelta(minutes=1, seconds=i)
            target = issued + timedelta(minutes=4)
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                     horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                     probability_up,incumbent_up,baseline_up,training_count,training_sha256,
                     settled_at,outcome_up,model_brier,incumbent_brier)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, family,
                 ref.isoformat(), issued.isoformat(), target.isoformat(),
                 .6, .5, .5, 1, "a" * 64,
                 (target + timedelta(minutes=6)).isoformat(), 1, .16, .25))
            conn.execute(
                """INSERT INTO rival_family_quote_shadow (venue,contract,quote,asset,
                     horizon_minutes,family,reference_opened_at,issued_at,target_close_at,
                     training_sha256,challenger_up,incumbent_up,challenger_side,
                     incumbent_side,entry_at,entry_bid,entry_ask,quantity,state,
                     exit_at,exit_bid,exit_ask,challenger_gross_bps,incumbent_gross_bps)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, "knn21_v1",
                 ref.isoformat(), issued.isoformat(), target.isoformat(),
                 "a" * 64, .6, .5, "UP", "UP", issued.isoformat(), .5, .6, 1.0,
                 "EXIT_QUOTED", target.isoformat(), .5, .6, 1.0, 1.0))
        conn.execute("ANALYZE rival_model_shadow_forecasts")
        conn.execute("ANALYZE rival_family_quote_shadow")
        conn.execute("SET enable_seqscan=off")
        try:
            retired = "\n".join(
                r["QUERY PLAN"] for r in conn.execute(
                    "EXPLAIN SELECT ctid FROM rival_model_shadow_forecasts WHERE "
                    "family IN ('liq_v1','flow_v1','flow_v2','flow_v3',"
                    "'pooled_15m_218257cd35a7','pooled_60m_798009383b39',"
                    "'pooled_5m_dea81c66b992') LIMIT 5000"))
            # The LIKE-resolve query's plan shape is scale-dependent
            # (on this small table the planner bitmap-scans an existing
            # index; at production scale the family index answers it
            # index-only) — assert its RESULT here instead: exactly the
            # suffix-matching families, near-misses excluded.
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                     horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                     probability_up,incumbent_up,baseline_up,training_count,training_sha256,
                     settled_at,outcome_up,model_brier,incumbent_brier)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, "apex_venue",
                 issued.isoformat(), issued.isoformat(), issued.isoformat(),
                 .6, .5, .5, 1, "a" * 64, issued.isoformat(), 1, .16, .25))
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                     horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                     probability_up,incumbent_up,baseline_up,training_count,training_sha256,
                     settled_at,outcome_up,model_brier,incumbent_brier)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, "venue",
                 issued.isoformat(), issued.isoformat(), issued.isoformat(),
                 .6, .5, .5, 1, "a" * 64, issued.isoformat(), 1, .16, .25))
            resolved = sorted(
                r["family"] for r in conn.execute(
                    "SELECT DISTINCT family FROM rival_model_shadow_forecasts "
                    "WHERE family LIKE '%_venue'").fetchall())
            exempt = "\n".join(
                r["QUERY PLAN"] for r in conn.execute(
                    "EXPLAIN SELECT ctid FROM rival_model_shadow_forecasts WHERE "
                    "family IN ('pooled_5m_1273de73aa15') AND issued_at<? LIMIT 5000",
                    ((NOW - timedelta(days=45)).isoformat(),)))
            exited = "\n".join(
                r["QUERY PLAN"] for r in conn.execute(
                    "EXPLAIN SELECT ctid FROM rival_family_quote_shadow WHERE "
                    "state='EXIT_QUOTED' AND exit_at IS NOT NULL AND issued_at<? "
                    "LIMIT 5000",
                    ((NOW - timedelta(days=35)).isoformat(),)))
        finally:
            conn.execute("RESET enable_seqscan")
    assert "idx_rival_model_shadow_retention_family" in retired
    assert resolved == ["apex_venue"]
    assert "idx_rival_model_shadow_retention_family" in exempt
    assert "idx_rival_family_quote_retention" in exited


_MINIMAL_TABLES = """
CREATE TABLE rival_model_shadow_forecasts (
    venue TEXT, contract TEXT, quote TEXT, horizon_minutes INTEGER,
    family TEXT, issued_at TEXT, settled_at TEXT, target_opened_at TEXT,
    tag TEXT);
CREATE TABLE rival_shadow_score_hours (
    venue TEXT, contract TEXT, quote TEXT, horizon_minutes INTEGER,
    family TEXT, hour TEXT);
CREATE TABLE rival_family_quote_shadow (
    state TEXT, exit_at TEXT, issued_at TEXT, tag TEXT);
CREATE TABLE rival_forward_path_targets (issued_at TEXT, tag TEXT);
CREATE TABLE rival_forward_paths (
    state TEXT, settled_at TEXT, issued_at TEXT, tag TEXT);
CREATE TABLE perp_forward_audit (issued_at TEXT, tag TEXT);
CREATE TABLE perp_forward_regimes (issued_at TEXT, tag TEXT);
CREATE TABLE perp_market_candles (
    venue TEXT, contract TEXT, quote TEXT, interval_minutes INTEGER,
    opened_at TEXT, tag TEXT);
CREATE TABLE perp_candle_archive_receipts (
    venue TEXT, contract TEXT, quote TEXT, interval_minutes INTEGER,
    opened_at TEXT, batch_id TEXT, archived_at TEXT);
"""

_SEEDED_TABLES = (
    "rival_model_shadow_forecasts", "rival_shadow_score_hours",
    "rival_family_quote_shadow", "rival_forward_path_targets",
    "rival_forward_paths", "perp_forward_audit", "perp_forward_regimes",
    "perp_market_candles", "perp_candle_archive_receipts",
)


def _shadow(conn, tag, family, *, issued, settled=True, target=None):
    conn.execute(
        "INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,"
        "horizon_minutes,family,issued_at,settled_at,target_opened_at,tag) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("okx", "BTC-USDT-SWAP", "USDT", 5, family, issued.isoformat(),
         (issued + timedelta(minutes=10)).isoformat() if settled else None,
         (target or (issued + timedelta(minutes=4))).isoformat(), tag))


def _fold_bucket(conn, family, issued):
    conn.execute(
        "INSERT INTO rival_shadow_score_hours (venue,contract,quote,"
        "horizon_minutes,family,hour) VALUES (?,?,?,?,?,?)",
        ("okx", "BTC-USDT-SWAP", "USDT", 5, family, issued.isoformat()[:13]))


def _seed(store):
    old40 = NOW - timedelta(days=40)
    old50 = NOW - timedelta(days=50)
    recent = NOW - timedelta(days=3)
    with store.connect() as conn:
        conn.executescript(_MINIMAL_TABLES)
        # Shadow ledger: retired IN arm, retired LIKE arm, near-misses,
        # gate-exempt old/recent, folded/unfolded, ungradable, plain kept.
        for k in range(4):
            _shadow(conn, f"ret-in-{k}", "liq_v1", issued=recent)
        for k in range(2):
            _shadow(conn, f"ret-like-{k}", "apex_venue", issued=recent)
        _shadow(conn, "keep-venue-word", "venue", issued=recent)
        _shadow(conn, "keep-plain", "regime_v1", issued=recent)
        for k in range(3):
            _shadow(conn, f"exempt-old-{k}", "pooled_5m_1273de73aa15", issued=old50)
        for k in range(2):
            _shadow(conn, f"exempt-mid-{k}", "pooled_5m_1273de73aa15", issued=old40)
        for k in range(2):
            _shadow(conn, f"folded-{k}", "knn21_v1", issued=old40)
            _fold_bucket(conn, "knn21_v1", old40)
        for k in range(2):
            # A different issued hour than the bucketed rows: the fold
            # check keys on the row's own hour, so these stay unfolded.
            _shadow(conn, f"unfolded-{k}", "knn21_v1",
                    issued=NOW - timedelta(days=41))
        for k in range(2):
            _shadow(conn, f"ungradable-{k}", "knn21_v1", issued=NOW - timedelta(days=21),
                    settled=False, target=NOW - timedelta(days=20))
        _shadow(conn, "keep-unsettled-young", "knn21_v1",
                issued=NOW - timedelta(days=2), settled=False)
        # Family quote shadow.
        for k in range(4):
            conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                         ("EXIT_QUOTED", old40.isoformat(), old40.isoformat(),
                          f"q-exit-old-{k}"))
        conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                     ("EXIT_QUOTED", None, old40.isoformat(), "q-exit-noexit"))
        for k in range(2):
            conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                         ("EXIT_QUOTED", recent.isoformat(), recent.isoformat(),
                          f"q-exit-young-{k}"))
        for k in range(2):
            conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                         ("MISSED_EXIT", None, old40.isoformat(), f"q-missed-old-{k}"))
        conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                     ("MISSED_EXIT", None, recent.isoformat(), "q-missed-young"))
        conn.execute("INSERT INTO rival_family_quote_shadow VALUES (?,?,?,?)",
                     ("OPEN", None, old40.isoformat(), "q-open-old"))
        # Age-rule tables.
        for k in range(4):
            conn.execute("INSERT INTO rival_forward_path_targets VALUES (?,?)",
                         (old40.isoformat(), f"t-old-{k}"))
        for k in range(2):
            conn.execute("INSERT INTO rival_forward_path_targets VALUES (?,?)",
                         ((NOW - timedelta(days=20)).isoformat(), f"t-young-{k}"))
        old20 = (NOW - timedelta(days=20)).isoformat()
        for k in range(2):
            conn.execute("INSERT INTO rival_forward_paths VALUES (?,?,?,?)",
                         ("settled", old20, old20, f"p-settled-old-{k}"))
        conn.execute("INSERT INTO rival_forward_paths VALUES (?,?,?,?)",
                     ("open", old20, old20, "p-open-stamped-old"))
        conn.execute("INSERT INTO rival_forward_paths VALUES (?,?,?,?)",
                     ("open", None, old20, "p-open-old"))
        conn.execute("INSERT INTO rival_forward_paths VALUES (?,?,?,?)",
                     ("settled", (NOW - timedelta(days=5)).isoformat(),
                      (NOW - timedelta(days=5)).isoformat(), "p-settled-young"))
        for k in range(4):
            conn.execute("INSERT INTO perp_forward_audit VALUES (?,?)",
                         (old50.isoformat(), f"a-old-{k}"))
        for k in range(2):
            conn.execute("INSERT INTO perp_forward_audit VALUES (?,?)",
                         ((NOW - timedelta(days=10)).isoformat(), f"a-young-{k}"))
        for k in range(2):
            conn.execute("INSERT INTO perp_forward_regimes VALUES (?,?)",
                         (old50.isoformat(), f"r-old-{k}"))
        conn.execute("INSERT INTO perp_forward_regimes VALUES (?,?)",
                     ((NOW - timedelta(days=10)).isoformat(), "r-young"))
        # Candles: NOW is 2026-12-30, so the evidence floor is
        # 2026-06-01 — only receipted candles older than both 90 days
        # and the floor may go.
        cold = datetime(2026, 5, 15, tzinfo=UTC)
        in_window = datetime(2026, 9, 21, tzinfo=UTC)
        for k in range(2):
            opened = cold + timedelta(minutes=5 * k)
            conn.execute("INSERT INTO perp_market_candles VALUES (?,?,?,?,?,?)",
                         ("okx", "BTC-USDT-SWAP", "USDT", 5, opened.isoformat(),
                          f"c-cold-{k}"))
            conn.execute("INSERT INTO perp_candle_archive_receipts VALUES (?,?,?,?,?,?,?)",
                         ("okx", "BTC-USDT-SWAP", "USDT", 5, opened.isoformat(),
                          "b1", NOW.isoformat()))
        conn.execute("INSERT INTO perp_market_candles VALUES (?,?,?,?,?,?)",
                     ("okx", "BTC-USDT-SWAP", "USDT", 5,
                      (cold + timedelta(days=1)).isoformat(), "c-cold-noreceipt"))
        conn.execute("INSERT INTO perp_market_candles VALUES (?,?,?,?,?,?)",
                     ("okx", "BTC-USDT-SWAP", "USDT", 5, in_window.isoformat(),
                      "c-in-window"))
        conn.execute("INSERT INTO perp_candle_archive_receipts VALUES (?,?,?,?,?,?,?)",
                     ("okx", "BTC-USDT-SWAP", "USDT", 5, in_window.isoformat(),
                      "b1", NOW.isoformat()))
        # The anchor indexes, on exactly the declared columns.
        for name, table, columns in ANCHOR_INDEXES:
            conn.execute(
                f"CREATE INDEX {name} ON {table} ({','.join(columns)})")


def _remaining(store):
    out = {}
    with store.connect() as conn:
        for table in _SEEDED_TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            # sqlite rows iterate values, not keys: go through .keys().
            keys = rows[0].keys() if rows else ()
            out[table] = sorted(
                tuple(str(row[key]) for key in keys) for row in rows)
    return out


def test_retention_deletes_identical_sets_with_and_without_anchor_indexes(
        tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "BATCH", 3)   # exercise the batching
    stores = []
    try:
        results = []
        for label, with_indexes in (("indexed", True), ("plain", False)):
            store = SQLiteHotStore(tmp_path / f"{label}.sqlite")
            stores.append(store)
            _seed(store)
            if not with_indexes:
                with store.connect() as conn:
                    for name, _table, _cols in ANCHOR_INDEXES:
                        conn.execute(f"DROP INDEX {name}")
            results.append((retention.run(store, now=NOW), _remaining(store)))
        (done_indexed, left_indexed), (done_plain, left_plain) = results
        assert done_indexed == done_plain
        assert left_indexed == left_plain
        # The proof is not vacuous: every anchored part deleted its
        # seeded eligible rows, and only those.
        assert done_indexed["retired_model_calls"] == 6
        assert done_indexed["ungradable_calls"] == 2
        assert done_indexed["folded_shadow_calls"] == 2
        assert done_indexed[
            "older_than_45d:rival_model_shadow_forecasts"] == 3
        assert done_indexed[
            "exited_older_than_35d:rival_family_quote_shadow"] == 4
        assert done_indexed[
            "missed_older_than_35d:rival_family_quote_shadow"] == 2
        assert done_indexed["older_than_35d:rival_forward_path_targets"] == 4
        assert done_indexed[
            "settled_older_than_14d:rival_forward_paths"] == 3
        assert done_indexed["older_than_45d:perp_forward_audit"] == 4
        assert done_indexed["older_than_45d:perp_forward_regimes"] == 2
        assert done_indexed[
            "archived_older_than_90d:perp_market_candles"] == 2
    finally:
        for store in stores:
            store.close()
