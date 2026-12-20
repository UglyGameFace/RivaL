"""Owner-approved prediction cleanup: exactly what was approved, nothing else."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import retention, shadow_score_hours
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 30, tzinfo=UTC)


def _row(conn, family, *, issued, settled=True, ref=0):
    target = issued + timedelta(minutes=4)
    conn.execute(
        """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
             horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
             probability_up,incumbent_up,baseline_up,training_count,training_sha256,
             settled_at,outcome_up,model_brier,incumbent_brier)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("okx", "BTC-USDT-SWAP", "USDT", "BTC", 5, family,
         (issued - timedelta(minutes=1, seconds=ref)).isoformat(), issued.isoformat(),
         target.isoformat(), .6, .5, .5, 1, "a" * 64,
         (target + timedelta(minutes=6)).isoformat() if settled else None,
         1 if settled else None, .16 if settled else None, .25 if settled else None))


def _families(store):
    with store.connect() as conn:
        return sorted((r["family"], r["n"]) for r in conn.execute(
            "SELECT family, COUNT(*) AS n FROM rival_model_shadow_forecasts GROUP BY family"))


def test_cleanup_deletes_retired_ungradable_and_old_rows_only(tmp_path, monkeypatch):
    store = SQLiteHotStore(tmp_path / "r.sqlite")
    monkeypatch.setattr(retention, "BATCH", 2)   # exercise the batching
    try:
        ShadowModelCompetition(store).initialize()
        recent = NOW - timedelta(days=3)
        with store.connect() as conn:
            for i, family in enumerate(("liq_v1", "flow_v2", "pooled_5m_1273de73aa15_venue",
                                        "pooled_5m_dea81c66b992")):
                for k in range(3):
                    _row(conn, family, issued=recent, ref=10 * i + k)
            for k in range(3):
                _row(conn, "regime_v1", issued=recent, ref=100 + k)        # kept
                _row(conn, "pooled_5m_1273de73aa15", issued=recent, ref=200 + k)  # kept
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=20), settled=False)  # ungradable
            # > 45 days but settled and NOT folded into score hours: held by
            # the DB-diet fold check (unfolded evidence exists nowhere else).
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=50), ref=1)
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=40), ref=2)          # kept
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=2), settled=False, ref=3)  # kept
            conn.execute("CREATE TABLE rival_liq1_features (issued_at TEXT)")
            for _ in range(5):
                conn.execute("INSERT INTO rival_liq1_features VALUES (?)", (recent.isoformat(),))
        done = retention.run(store, now=NOW)
        assert done["retired_model_calls"] == 12
        assert done["ungradable_calls"] == 1
        assert done["retired_liq_inputs"] == 5
        assert done["older_than_45d:rival_model_shadow_forecasts"] == 0
        assert _families(store) == [("knn21_v1", 3), ("pooled_5m_1273de73aa15", 3),
                                    ("regime_v1", 3)]
        assert retention.run(store, now=NOW)["retired_model_calls"] == 0   # repeat is a no-op
    finally:
        store.close()


def test_cleanup_skips_tables_that_do_not_exist(tmp_path):
    store = SQLiteHotStore(tmp_path / "empty.sqlite")
    try:
        assert retention.run(store, now=NOW) == {}
    finally:
        store.close()


def _fold(conn, family, issued):
    """Insert the score-hours bucket a tally of this row's hour produces."""
    conn.execute(
        """INSERT INTO rival_shadow_score_hours (venue,contract,quote,horizon_minutes,
             family,hour,n,model_sum,incumbent_sum,loss_sq_sum,first_day,last_day,
             last_issued) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("okx", "BTC-USDT-SWAP", "USDT", 5, family, issued.isoformat()[:13],
         1, .16, .25, .0081, "2026-12-01", "2026-12-01", issued.isoformat()))


def test_folded_shadow_rule_deletes_only_folded_settled_old_nonexempt(tmp_path):
    store = SQLiteHotStore(tmp_path / "diet.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        shadow_score_hours.initialize(store)
        old = NOW - timedelta(days=40)
        exempt_old = NOW - timedelta(days=50)
        with store.connect() as conn:
            _row(conn, "knn21_v1", issued=old, ref=1)                 # folded: deleted
            _fold(conn, "knn21_v1", old)
            _row(conn, "gaussian_nb_v1", issued=old, ref=2)           # unfolded: held
            _row(conn, "pooled_5m_1273de73aa15", issued=old, ref=3)   # exempt: held
            _fold(conn, "pooled_5m_1273de73aa15", old)
            _row(conn, "pooled_15m_1a10acfb6945", issued=exempt_old, ref=4)  # exempt >45d
            # Unsettled with a >14d target: the pre-existing ungradable
            # purge takes it (never the folded rule, which needs settled_at).
            _row(conn, "knn21_v1", issued=old, settled=False, ref=5)
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=10), ref=6)   # folded, young
            _fold(conn, "knn21_v1", NOW - timedelta(days=10))
            _row(conn, "knn21_v1", issued=NOW - timedelta(days=10),
                 settled=False, ref=7)                        # unsettled: held
        done = retention.run(store, now=NOW)
        assert done["folded_shadow_calls"] == 1
        assert done["ungradable_calls"] == 1
        assert done["older_than_45d:rival_model_shadow_forecasts"] == 1
        assert _families(store) == [("gaussian_nb_v1", 1), ("knn21_v1", 2),
                                    ("pooled_5m_1273de73aa15", 1)]
    finally:
        store.close()


def test_score_hours_cap_deletes_only_buckets_older_than_45d(tmp_path):
    """Rule 8 (owner-approved 2026-11-30): buckets and built marks older
    than 45 days by hour go; younger stay. The cap runs last, so a
    50-day folded raw row is still deleted by the folded rule in the
    same pass (its bucket existed at the fold check) before its bucket
    is capped away — the fold-proof ordering is the load-bearing part."""
    store = SQLiteHotStore(tmp_path / "score-hours.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        shadow_score_hours.initialize(store)
        old50 = NOW - timedelta(days=50)
        old46 = NOW - timedelta(days=46)
        young44 = NOW - timedelta(days=44)
        with store.connect() as conn:
            _row(conn, "knn21_v1", issued=old50, ref=1)   # folded, >45d
            _fold(conn, "knn21_v1", old50)                # bucket: capped after fold
            _fold(conn, "knn21_v1", old46)                # bucket only: capped
            _fold(conn, "knn21_v1", young44)              # bucket only: kept
            for stamp in (old50, old46, young44):
                conn.execute(
                    "INSERT INTO rival_shadow_score_built VALUES (?,?,?)",
                    ("okx", stamp.isoformat()[:13], stamp.isoformat()))
        done = retention.run(store, now=NOW)
        assert done["folded_shadow_calls"] == 1
        assert done["older_than_45d:rival_shadow_score_hours"] == 2
        assert done["older_than_45d:rival_shadow_score_built"] == 2
        with store.connect() as conn:
            kept = [r["hour"] for r in conn.execute(
                "SELECT hour FROM rival_shadow_score_hours")]
            kept_marks = [r["hour"] for r in conn.execute(
                "SELECT hour FROM rival_shadow_score_built")]
        assert kept == [young44.isoformat()[:13]]
        assert kept_marks == [young44.isoformat()[:13]]
        repeat = retention.run(store, now=NOW)
        assert repeat["older_than_45d:rival_shadow_score_hours"] == 0
        assert repeat["older_than_45d:rival_shadow_score_built"] == 0
    finally:
        store.close()


def test_post_settlement_rules_hold_unresolved_rows(tmp_path):
    store = SQLiteHotStore(tmp_path / "post.sqlite")
    try:
        old = (NOW - timedelta(days=20)).isoformat()
        ancient = (NOW - timedelta(days=40)).isoformat()
        recent = (NOW - timedelta(days=3)).isoformat()
        with store.connect() as conn:
            conn.execute("CREATE TABLE rival_forward_paths "
                         "(state TEXT, settled_at TEXT, issued_at TEXT)")
            conn.execute("INSERT INTO rival_forward_paths VALUES ('settled', ?, ?)",
                         (old, old))                       # deleted
            conn.execute("INSERT INTO rival_forward_paths VALUES ('ambiguous', ?, ?)",
                         (old, old))                       # settled_at set: deleted
            conn.execute("INSERT INTO rival_forward_paths VALUES ('pending', NULL, ?)",
                         (old,))                           # pending: held
            conn.execute("INSERT INTO rival_forward_paths VALUES ('settled', ?, ?)",
                         (recent, recent))                 # young: held
            for table in ("rival_family_quote_shadow", "rival_stream_shadow"):
                conn.execute(f"CREATE TABLE {table} "
                             "(state TEXT, exit_at TEXT, issued_at TEXT)")
                # Quote shadows keep a 35-day evidence window (the gate
                # reads 30 days of them), so the 20-day rows below are
                # all held and only the 40-day terminal rows go.
                conn.execute(f"INSERT INTO {table} VALUES ('EXIT_QUOTED', ?, ?)",
                             (ancient, ancient))           # deleted: past 35d
                conn.execute(f"INSERT INTO {table} VALUES ('MISSED_EXIT', NULL, ?)",
                             (ancient,))                   # deleted: terminal, past 35d
                conn.execute(f"INSERT INTO {table} VALUES ('EXIT_QUOTED', ?, ?)",
                             (old, old))                   # held: inside 35d
                conn.execute(f"INSERT INTO {table} VALUES ('MISSED_EXIT', NULL, ?)",
                             (old,))                       # held: inside 35d
                conn.execute(f"INSERT INTO {table} VALUES ('OPEN', NULL, ?)",
                             (ancient,))                   # held: never terminal
            conn.execute("CREATE TABLE rival_polymarket_observations "
                         "(observed_at TEXT, learned_at TEXT, expires_at TEXT)")
            conn.execute("INSERT INTO rival_polymarket_observations VALUES (?, ?, ?)",
                         (old, old, old))                  # deleted
            conn.execute("INSERT INTO rival_polymarket_observations VALUES (?, NULL, ?)",
                         (old, old))                       # unlearned: held
            conn.execute("INSERT INTO rival_polymarket_observations VALUES (?, ?, ?)",
                         (old, old, (NOW + timedelta(days=1)).isoformat()))  # unexpired
            conn.execute("CREATE TABLE odds_changes "
                         "(archived_batch_id TEXT, first_seen TEXT, last_seen TEXT)")
            conn.execute("INSERT INTO odds_changes VALUES ('b1', ?, ?)",
                         (old, old))                       # deleted
            conn.execute("INSERT INTO odds_changes VALUES (NULL, ?, ?)",
                         (old, old))                       # unarchived: held
            conn.execute("INSERT INTO odds_changes VALUES ('b2', ?, ?)",
                         (old, recent))                    # last_seen young: held
        done = retention.run(store, now=NOW)
        assert done["settled_older_than_14d:rival_forward_paths"] == 2
        assert done["exited_older_than_35d:rival_family_quote_shadow"] == 1
        assert done["exited_older_than_35d:rival_stream_shadow"] == 1
        assert done["missed_older_than_35d:rival_family_quote_shadow"] == 1
        assert done["missed_older_than_35d:rival_stream_shadow"] == 1
        assert done["learned_older_than_14d:rival_polymarket_observations"] == 1
        assert done["archived_older_than_14d:odds_changes"] == 1
        with store.connect() as conn:
            assert conn.execute("SELECT COUNT(*) AS n FROM rival_forward_paths"
                                ).fetchone()["n"] == 2
            for table in ("rival_family_quote_shadow", "rival_stream_shadow"):
                states = sorted(r["state"] for r in conn.execute(
                    f"SELECT state FROM {table}"))
                assert states == ["EXIT_QUOTED", "MISSED_EXIT", "OPEN"]
    finally:
        store.close()


def _candle(conn, *, opened, interval=5):
    conn.execute(
        "INSERT INTO perp_market_candles (venue,contract,quote,interval_minutes,"
        "opened_at) VALUES (?,?,?,?,?)",
        ("okx", "BTC-USDT-SWAP", "USDT", interval, opened.isoformat()))


def _receipt(conn, *, opened, interval=5):
    conn.execute(
        "INSERT INTO perp_candle_archive_receipts (venue,contract,quote,"
        "interval_minutes,opened_at,batch_id,archived_at) VALUES (?,?,?,?,?,?,?)",
        ("okx", "BTC-USDT-SWAP", "USDT", interval, opened.isoformat(),
         "perp-test", opened.isoformat()))


def test_candle_hot_window_deletes_only_receipted_candles_older_than_90d(
        tmp_path, monkeypatch):
    store = SQLiteHotStore(tmp_path / "candles.sqlite")
    monkeypatch.setattr(retention, "BATCH", 2)   # exercise the batching
    try:
        with store.connect() as conn:
            conn.execute("CREATE TABLE perp_market_candles (venue TEXT, "
                         "contract TEXT, quote TEXT, interval_minutes INTEGER, "
                         "opened_at TEXT)")
            conn.execute("CREATE TABLE perp_candle_archive_receipts (venue TEXT, "
                         "contract TEXT, quote TEXT, interval_minutes INTEGER, "
                         "opened_at TEXT, batch_id TEXT, archived_at TEXT)")
            # NOW is 2026-12-30, so the six-complete-months evidence
            # floor is 2026-06-01: only a receipted candle older than
            # BOTH 90 days and that floor may be deleted.
            old = NOW - timedelta(days=250)
            young = NOW - timedelta(days=30)
            in_window = NOW - timedelta(days=100)
            _candle(conn, opened=old)                       # receipted + past floor: deleted
            _receipt(conn, opened=old)
            _candle(conn, opened=old + timedelta(days=1))   # past floor, no receipt: held
            _candle(conn, opened=young)                     # receipted, young: held
            _receipt(conn, opened=young)
            _candle(conn, opened=old + timedelta(days=2))   # receipt on the wrong
            _receipt(conn, opened=old + timedelta(days=2), interval=15)  # key: held
            _candle(conn, opened=in_window)                 # receipted + >90d but
            _receipt(conn, opened=in_window)                # inside evidence window: held
        done = retention.run(store, now=NOW)
        assert done["archived_older_than_90d:perp_market_candles"] == 1
        with store.connect() as conn:
            kept = sorted(r["opened_at"] for r in conn.execute(
                "SELECT opened_at FROM perp_market_candles"))
        assert kept == sorted([
            (NOW - timedelta(days=249)).isoformat(),
            (NOW - timedelta(days=30)).isoformat(),
            (NOW - timedelta(days=248)).isoformat(),
            (NOW - timedelta(days=100)).isoformat(),
        ])
        # Repeat is a no-op: the held rows never become deletable.
        assert retention.run(store, now=NOW)[
            "archived_older_than_90d:perp_market_candles"] == 0
    finally:
        store.close()


def test_new_path_target_rows_obey_their_35_day_prediction_retention(tmp_path):
    store = SQLiteHotStore(tmp_path / "path-retention.sqlite")
    try:
        with store.connect() as conn:
            conn.execute(
                "CREATE TABLE rival_forward_path_targets (issued_at TEXT NOT NULL)"
            )
            old = (NOW - timedelta(days=50)).isoformat()
            band = (NOW - timedelta(days=40)).isoformat()
            recent = (NOW - timedelta(days=28)).isoformat()
            conn.execute("INSERT INTO rival_forward_path_targets VALUES (?)", (old,))
            conn.execute("INSERT INTO rival_forward_path_targets VALUES (?)", (band,))
            conn.execute("INSERT INTO rival_forward_path_targets VALUES (?)", (recent,))
        report = retention.run(store, now=NOW)
        # Path targets keep 35 days (deepest read-back is 28 days), so
        # both the 50-day and the 40-day rows go; the 28-day row stays.
        assert report["older_than_35d:rival_forward_path_targets"] == 2
        with store.connect() as conn:
            values = conn.execute(
                "SELECT issued_at FROM rival_forward_path_targets"
            ).fetchall()
        assert [row["issued_at"] for row in values] == [recent]
    finally:
        store.close()


def test_advance_records_obey_their_45_day_retention(tmp_path):
    store = SQLiteHotStore(tmp_path / "advance-retention.sqlite")
    try:
        with store.connect() as conn:
            conn.execute(
                "CREATE TABLE rival_advance_forecasts (issued_at TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE rival_advance_readiness (checked_at TEXT NOT NULL)")
            old = (NOW - timedelta(days=50)).isoformat()
            recent = (NOW - timedelta(days=10)).isoformat()
            conn.execute("INSERT INTO rival_advance_forecasts VALUES (?)", (old,))
            conn.execute("INSERT INTO rival_advance_forecasts VALUES (?)", (recent,))
            conn.execute("INSERT INTO rival_advance_readiness VALUES (?)", (old,))
            conn.execute("INSERT INTO rival_advance_readiness VALUES (?)", (recent,))
        report = retention.run(store, now=NOW)
        assert report["older_than_45d:rival_advance_forecasts"] == 1
        assert report["older_than_45d:rival_advance_readiness"] == 1
    finally:
        store.close()


def _fail_on(monkeypatch, marker):
    """Make _delete_batched raise for parts whose predicate contains
    ``marker``; every other part runs the real batched delete."""
    original = retention._delete_batched

    def flaky(store, table, where, params):
        if marker in where:
            raise RuntimeError(f"injected failure: {marker}")
        return original(store, table, where, params)

    monkeypatch.setattr(retention, "_delete_batched", flaky)


def test_one_part_failure_does_not_starve_later_parts(tmp_path, monkeypatch):
    """The folded part times out (its predicate carries the SUBSTR fold
    check); the candle part runs last and must still delete, and run()
    must still surface the failure after every part had its chance."""
    store = SQLiteHotStore(tmp_path / "isolation.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        shadow_score_hours.initialize(store)
        old = NOW - timedelta(days=40)
        with store.connect() as conn:
            _row(conn, "knn21_v1", issued=old, ref=1)   # folded: would delete
            _fold(conn, "knn21_v1", old)
            conn.execute("CREATE TABLE perp_market_candles (venue TEXT, "
                         "contract TEXT, quote TEXT, interval_minutes INTEGER, "
                         "opened_at TEXT)")
            conn.execute("CREATE TABLE perp_candle_archive_receipts (venue TEXT, "
                         "contract TEXT, quote TEXT, interval_minutes INTEGER, "
                         "opened_at TEXT, batch_id TEXT, archived_at TEXT)")
            # Past both the 90-day hot window and the six-month
            # evidence floor (2026-06-01 at NOW), so the candle part
            # may delete it.
            _candle(conn, opened=NOW - timedelta(days=250))
            _receipt(conn, opened=NOW - timedelta(days=250))
        _fail_on(monkeypatch, "SUBSTR")
        with pytest.raises(retention.RetentionPartFailure) as caught:
            retention.run(store, now=NOW)
        assert "folded_shadow_calls" in str(caught.value)
        with store.connect() as conn:
            # The candle part (last) ran despite the folded failure...
            assert conn.execute("SELECT COUNT(*) AS n FROM perp_market_candles"
                                ).fetchone()["n"] == 0
            # ...and the folded rows were not deleted by anything else.
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts"
            ).fetchone()["n"] == 1
    finally:
        store.close()


def test_first_part_failure_does_not_starve_the_folded_part(tmp_path, monkeypatch):
    """Symmetric: the retired part (first) fails; the folded part must
    still delete exactly its folded rows before run() re-raises."""
    store = SQLiteHotStore(tmp_path / "isolation2.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        shadow_score_hours.initialize(store)
        old = NOW - timedelta(days=40)
        with store.connect() as conn:
            _row(conn, "knn21_v1", issued=old, ref=1)   # folded: deleted
            _fold(conn, "knn21_v1", old)
            _row(conn, "gaussian_nb_v1", issued=old, ref=2)  # unfolded: held
        # The retired part's predicate is the named-family IN list (the
        # LIKE arm moved into a resolve query when the part was split
        # for index servability); fail exactly that part.
        _fail_on(monkeypatch,
                 "family IN (" + ",".join(
                     "?" for _ in retention.RETIRED_FAMILIES) + ")")
        with pytest.raises(retention.RetentionPartFailure) as caught:
            retention.run(store, now=NOW)
        assert "retired_model_calls" in str(caught.value)
        assert _families(store) == [("gaussian_nb_v1", 1)]
    finally:
        store.close()


def test_collection_cuts_tables_age_out_at_their_registered_windows(tmp_path):
    """Rule 9 (2026-12-08): the previously unruled tables delete only
    rows past their own windows; the learner log keeps 45 days (a
    40-day row survives), and an OPEN multi quote row is never aged
    out."""
    store = SQLiteHotStore(tmp_path / "cuts.sqlite")
    try:
        old35 = (NOW - timedelta(days=40)).isoformat()
        old45 = (NOW - timedelta(days=50)).isoformat()
        mid = (NOW - timedelta(days=40)).isoformat()
        new = (NOW - timedelta(days=3)).isoformat()
        with store.connect() as conn:
            conn.execute(
                "CREATE TABLE rival_shadow_issuance_context ("
                "venue TEXT, contract TEXT, quote TEXT,"
                " horizon_minutes INTEGER, reference_opened_at TEXT,"
                " context_json TEXT)")
            conn.execute(
                "CREATE TABLE rival_xmarket_observations ("
                "asset TEXT, source TEXT, contract_id TEXT, at TEXT,"
                " observed_at TEXT, sample_json TEXT)")
            conn.execute(
                "CREATE TABLE rival_convergence_book_snapshots ("
                "venue TEXT, asset TEXT, contract_id TEXT,"
                " window_open TEXT, window_close TEXT, source_at TEXT,"
                " received_at TEXT)")
            conn.execute(
                "CREATE TABLE perp_multi_forward ("
                "asset TEXT, horizon_minutes INTEGER,"
                " target_opened_at TEXT, issued_at TEXT)")
            conn.execute(
                "CREATE TABLE rival_poly_trigger_learner_reads ("
                "trigger_model TEXT, slug TEXT, recorded_at TEXT)")
            conn.execute(
                "CREATE TABLE perp_multi_quote_shadow ("
                "asset TEXT, horizon_minutes INTEGER,"
                " target_opened_at TEXT, venue TEXT, entry_at TEXT,"
                " state TEXT, exit_at TEXT)")
            for table, column in (
                    ("rival_shadow_issuance_context", "reference_opened_at"),
                    ("rival_xmarket_observations", "observed_at"),
                    ("rival_convergence_book_snapshots", "received_at"),
                    ("perp_multi_forward", "issued_at")):
                conn.execute(
                    f"INSERT INTO {table} ({column}) VALUES (?)", (old35,))
                conn.execute(
                    f"INSERT INTO {table} ({column}) VALUES (?)", (new,))
            conn.execute(
                "INSERT INTO rival_poly_trigger_learner_reads"
                " (recorded_at) VALUES (?)", (old45,))
            conn.execute(
                "INSERT INTO rival_poly_trigger_learner_reads"
                " (recorded_at) VALUES (?)", (mid,))   # 40d: inside 45
            conn.execute(
                "INSERT INTO rival_poly_trigger_learner_reads"
                " (recorded_at) VALUES (?)", (new,))
            conn.execute(
                "INSERT INTO perp_multi_quote_shadow"
                " (entry_at, state, exit_at) VALUES (?, 'EXIT_QUOTED', ?)",
                (old35, old35))
            conn.execute(
                "INSERT INTO perp_multi_quote_shadow"
                " (entry_at, state, exit_at) VALUES (?, 'MISSED_EXIT', NULL)",
                (old35,))
            conn.execute(
                "INSERT INTO perp_multi_quote_shadow"
                " (entry_at, state, exit_at) VALUES (?, 'OPEN', NULL)",
                (old35,))                              # OPEN: never aged
            conn.execute(
                "INSERT INTO perp_multi_quote_shadow"
                " (entry_at, state, exit_at) VALUES (?, 'EXIT_QUOTED', ?)",
                (new, new))
        done = retention.run(store, now=NOW)
        assert done["older_than_35d:rival_shadow_issuance_context"] == 1
        assert done["older_than_35d:rival_xmarket_observations"] == 1
        assert done["older_than_35d:rival_convergence_book_snapshots"] == 1
        assert done["older_than_35d:perp_multi_forward"] == 1
        assert done["older_than_45d:rival_poly_trigger_learner_reads"] == 1
        assert done["exited_older_than_35d:perp_multi_quote_shadow"] == 1
        assert done["missed_older_than_35d:perp_multi_quote_shadow"] == 1
        with store.connect() as conn:
            def n(table):
                return conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            assert n("rival_shadow_issuance_context") == 1
            assert n("rival_xmarket_observations") == 1
            assert n("rival_convergence_book_snapshots") == 1
            assert n("perp_multi_forward") == 1
            assert n("rival_poly_trigger_learner_reads") == 2
            assert n("perp_multi_quote_shadow") == 2  # OPEN old + new exit
    finally:
        store.close()
