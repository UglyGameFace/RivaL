"""Unattended, production-ledger-shaped acceptance without Discord interactions.

Synthetic fixtures test causality, storage and replay safety. The separate
hosted acceptance receipt MUST still pass on actual live process data.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.features import LabeledExample
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.host_acceptance import (
    capture_restart_baseline,
    host_health,
    verify_restart_baseline,
)
from parlay_bot.perpetuals.live_quotes import PerpReferenceBook
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.perpetuals.runtime_health import RuntimeHealthMonitor
from parlay_bot.perpetuals.unattended_acceptance import unattended_acceptance_receipt
from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore


def _book(at: datetime, *, bid: float = 100.0, ask: float = 100.1):
    return PerpReferenceBook(
        asset="BTC", venue="hyperliquid", bid=bid, ask=ask,
        bid_quantity=100, ask_quantity=100,
        exchange_at=at, received_at=at,
    )


def _samples(at: datetime):
    data = []
    for i in range(140):
        label = int(i % 4 != 0)
        issued = at-timedelta(minutes=5*(150-i))
        data.append(LabeledExample(
            venue="hyperliquid", contract="BTC", quote="USDC",
            horizon_minutes=5, issued_at=issued,
            label_known_at=issued+timedelta(minutes=5),
            features=(.3 if label else -.3,)*10, label_up=label,
        ))
    return data


def _run_acceptance(store, now):
    market = PerpetualMarketStore(store)
    forward = ForwardAccuracyMonitor(market)
    forward.initialize()
    comp = ShadowModelCompetition(store)
    quotes = FamilyQuoteShadow(store)
    quotes.initialize()
    reference = now-timedelta(minutes=5)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,target_opened_at,
               probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid", "BTC", "USDC", "BTC", 5, MODEL,
             reference.isoformat(),100.0,now.isoformat(),now.isoformat(),
             .60,.50,100),
        )
        # Acceptance machinery: the base pair issuing through the
        # funnel is the fixture under test. The pair is funnel-retired
        # in production (2026-12-12); lift that overlay for this call
        # only -- the retirement has its own tests
        # (tests/test_dead_family_retirement.py).
        from unittest import mock

        from parlay_bot.perpetuals import model_competition

        with mock.patch.object(
            model_competition, "funnel_family_retired", lambda family: False,
        ):
            issued_rows = comp.issue(
                conn, samples=_samples(now), features=(.3,)*10,
                now=now, venue="hyperliquid", contract="BTC", quote="USDC",
                asset="BTC", horizon=5, reference_opened_at=reference,
                target_opened_at=now, issued_at=now,
                incumbent_up=.60, baseline_up=.50,
            )
        assert issued_rows == 2
    with store.connect() as conn:
        forecasts = conn.execute(
            "SELECT * FROM rival_model_shadow_forecasts ORDER BY family"
        ).fetchall()
    assert len(forecasts) == 2
    assert all(
        0 < f["probability_up"] < 1
        and f["training_count"] == 140
        and len(f["training_sha256"]) == 64
        and f["issued_at"] == now.isoformat()
        and f["target_opened_at"] == now.isoformat()
        for f in forecasts
    )
    assert comp.settle(now=now+timedelta(minutes=4)) == 0
    assert unattended_acceptance_receipt(
        store,now=now+timedelta(minutes=4),
    )["status"] == "UNVERIFIED"

    enter = now+timedelta(seconds=20)
    leave = now+timedelta(minutes=5,seconds=20)
    assert quotes.observe(_book(enter),now=enter)["opened"] == 2
    assert quotes.observe(_book(enter),now=enter)["opened"] == 0
    assert quotes.observe(_book(leave,bid=101,ask=101.1),now=leave)["closed"] == 2

    observed = now+timedelta(minutes=5,seconds=15)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_market_candles (
               venue,contract,quote,interval_minutes,opened_at,closed_at,
               first_observed_at,open_price,high_price,low_price,close_price,
               volume_base,trades)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid","BTC","USDC",5,now.isoformat(),
             (now+timedelta(minutes=5,milliseconds=-1)).isoformat(),
             observed.isoformat(),100.,101.2,99.9,101.,20.,30),
        )
    settled_at = now+timedelta(minutes=6)
    assert forward._settle(settled_at) == 1
    assert comp.settle(now=settled_at) == 2
    report = comp.report(asset="BTC",horizon=5,now=settled_at)
    assert all(
        proof["targets"] == 1
        and proof["brier"] is not None
        and abs(proof["incumbent_brier"]-.16) < 1e-9
        and not proof["live_approved"]
        for proof in report.values()
    )
    receipt = unattended_acceptance_receipt(store,now=settled_at)
    assert receipt["status"] == "HOST_EVIDENCE_PRESENT"
    assert receipt["matched_issued"] == 2
    assert receipt["source_quoted"] == 2
    assert not receipt["model_approved"]
    assert not receipt["restart_replay_verified"]
    return reference, now, settled_at


def test_causal_issue_quote_settlement_comparison_and_restart_is_idempotent(tmp_path):
    path = tmp_path/"restart.sqlite"
    wall = datetime.now(UTC).replace(second=0,microsecond=0)
    now = wall.replace(minute=wall.minute//5*5)-timedelta(minutes=20)
    first = SQLiteHotStore(path)
    try:
        reference, issued, resolved = _run_acceptance(first,now)
    finally:
        first.close()
    # Recreate all production objects and DB connections after a cold restart.
    restarted = SQLiteHotStore(path)
    try:
        forward = ForwardAccuracyMonitor(PerpetualMarketStore(restarted))
        forward.initialize()
        comp = ShadowModelCompetition(restarted)
        assert forward._settle(resolved+timedelta(minutes=1)) == 0
        assert comp.settle(now=resolved+timedelta(minutes=1)) == 0
        with restarted.connect() as conn:
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM perp_forward_audit"
            ).fetchone()["n"] == 1
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts"
            ).fetchone()["n"] == 2
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM rival_family_quote_shadow"
            ).fetchone()["n"] == 2
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts "
                "WHERE settled_at IS NOT NULL"
            ).fetchone()["n"] == 2
            assert conn.execute(
                "SELECT reference_opened_at FROM perp_forward_audit"
            ).fetchone()["reference_opened_at"] == reference.isoformat()
        assert unattended_acceptance_receipt(
            restarted,now=resolved+timedelta(minutes=1),
        )["source_quoted"] == 2
        assert FamilyQuoteShadow(restarted).observe(
            _book(issued+timedelta(seconds=20)),
            now=issued+timedelta(seconds=20),
        )["opened"] == 0
    finally:
        restarted.close()


def test_health_incident_transitions_persist_and_do_not_spam(tmp_path):
    store = SQLiteHotStore(tmp_path/"health.sqlite")
    market = PerpetualMarketStore(store)
    market.initialize()
    monitor = RuntimeHealthMonitor(store)
    stamp = monitor.started_at+timedelta(minutes=20)
    try:
        faults = monitor.inspect(
            now=stamp,expected_feeds=(("hyperliquid","BTC"),),
        )
        assert faults["feed:hyperliquid:BTC"] == "never attempted"
        events = monitor.publish(faults,now=stamp)
        assert events == [("OPEN","feed:hyperliquid:BTC","never attempted")]
        assert monitor.publish(faults,now=stamp+timedelta(minutes=1)) == []
        assert len(monitor.snapshot()["issues"]) == 1
        recovered = RuntimeHealthMonitor(store)
        assert len(recovered.snapshot()["issues"]) == 1
        market.record_feed_health(
            venue="hyperliquid", asset="BTC", status="ok",
            attempted_at=stamp+timedelta(minutes=2),
            new_candles=1,total_candles=1,
            last_candle_close=stamp+timedelta(minutes=1),
        )
        clear = monitor.inspect(
            now=stamp+timedelta(minutes=2),
            expected_feeds=(("hyperliquid","BTC"),),
        )
        assert clear == {}
        assert monitor.publish(clear,now=stamp+timedelta(minutes=2)) == [
            ("RESOLVED","feed:hyperliquid:BTC","verified clear on current check")
        ]
        assert monitor.snapshot()["issues"] == []
    finally:
        store.close()


def test_backend_acceptance_and_postgres_connection_pool_reboot(learning_store):
    """CI exercises SQLite and real isolated PostgreSQL, not just a mock cursor."""
    store = learning_store
    wall = datetime.now(UTC).replace(second=0,microsecond=0)
    now = wall.replace(minute=wall.minute//5*5)-timedelta(minutes=20)
    _, _, resolved = _run_acceptance(store,now)
    if store.database.backend == "postgres":
        # Simulate a killed app connection pool while keeping its schema and
        # issued evidence, exactly the restart failure mode we care about.
        dsn = store.database.dsn
        store.close()
        reopened = PostgresHotStore(dsn)
    else:
        reopened = store
    try:
        forward = ForwardAccuracyMonitor(PerpetualMarketStore(reopened))
        forward.initialize()
        assert forward._settle(resolved+timedelta(minutes=1)) == 0
        assert ShadowModelCompetition(reopened).settle(
            now=resolved+timedelta(minutes=1),
        ) == 0
        receipt = unattended_acceptance_receipt(
            reopened,now=resolved+timedelta(minutes=1),
        )
        assert receipt["paired_scored"] == 2
        assert receipt["source_quoted"] == 2
        with reopened.connect() as conn:
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM perp_forward_audit"
            ).fetchone()["n"] == 1
            assert conn.execute(
                "SELECT COUNT(*) AS n FROM rival_family_quote_shadow"
            ).fetchone()["n"] == 2
    finally:
        if reopened is not store:
            reopened.close()


def test_host_console_checks_genuine_boot_and_preserved_finalized_records(learning_store):
    store = learning_store
    mark = datetime.now(UTC).replace(second=0, microsecond=0)
    wall = mark.replace(minute=mark.minute//5*5)-timedelta(minutes=20)
    _run_acceptance(store, wall)

    boot1 = RuntimeHealthMonitor(store)
    boot1.publish({}, now=mark)
    health = host_health(store, now=mark)
    assert health["status"] == "HEALTHY"
    assert health["boot_id"] == boot1.boot_id

    baseline = capture_restart_baseline(store, now=mark+timedelta(seconds=1))
    assert baseline["status"] == "BASELINE_SAVED"
    assert baseline["frozen_records"] >= 3
    premature = verify_restart_baseline(store, now=mark+timedelta(seconds=2))
    assert premature["status"] == "UNVERIFIED"
    assert not premature["distinct_host_boot"]
    assert premature["original_records_changed"] == []

    # A forecast issued after the mark but before the reboot does not prove
    # the replacement process has resumed. The verifier must exclude it.
    before_boot = mark+timedelta(minutes=1)
    with store.connect() as conn:
        draft = dict(conn.execute(
            "SELECT * FROM rival_model_shadow_forecasts ORDER BY family LIMIT 1"
        ).fetchone())
        draft.update({
            "reference_opened_at": before_boot.isoformat(),
            "issued_at": before_boot.isoformat(),
            "target_opened_at": before_boot.isoformat(),
            "settled_at": None, "outcome_up": None,
            "model_brier": None, "incumbent_brier": None,
            "baseline_brier": None,
        })
        fields = tuple(draft)
        conn.execute(
            f"INSERT INTO rival_model_shadow_forecasts ({','.join(fields)}) "
            f"VALUES ({','.join('?' for _ in fields)})",
            tuple(draft[k] for k in fields),
        )

    # The new process writes a distinct boot identity on its actual watchdog
    # cycle, not when a separate command-line verifier connects to the DB.
    boot2 = RuntimeHealthMonitor(store)
    boot2.started_at = mark+timedelta(minutes=2)
    after = mark+timedelta(minutes=3)
    regression = {"regression:hyperliquid:BTC:knn21_v1":
                  "paired Brier 0.26 vs incumbent 0.20; promotion must stay gated"}
    boot2.publish(regression, now=after)
    stalled = verify_restart_baseline(store, now=after+timedelta(seconds=2))
    assert stalled["distinct_host_boot"]
    assert stalled["watchdog_advanced"]
    assert stalled["new_forecasts_since_mark"] == 0
    assert stalled["status"] == "UNVERIFIED"

    # A new forecast shows that work continues independently after reboot.
    with store.connect() as conn:
        row = dict(conn.execute(
            "SELECT * FROM rival_model_shadow_forecasts ORDER BY family LIMIT 1"
        ).fetchone())
        row.update({
            "reference_opened_at": after.isoformat(),
            "issued_at": after.isoformat(),
            "target_opened_at": after.isoformat(),
            "settled_at": None,
            "outcome_up": None,
            "model_brier": None,
            "incumbent_brier": None,
            "baseline_brier": None,
        })
        cols = tuple(row)
        conn.execute(
            f"INSERT INTO rival_model_shadow_forecasts ({','.join(cols)}) "
            f"VALUES ({','.join('?' for _ in cols)})",
            tuple(row[col] for col in cols),
        )
    passed = verify_restart_baseline(store, now=after+timedelta(seconds=5))
    assert passed["status"] == "PASS"
    assert passed["original_records_changed"] == []
    assert passed["new_forecasts_since_mark"] == 1
    assert passed["host_health"] == "DEGRADED"
    assert passed["host_operational_status"] == "HEALTHY"
    assert passed["research_status"] == "UNDERPERFORMING"
    assert len(passed["research_regressions"]) == 1

    # Mutating a settled model invalidates the exact before/after proof.
    with store.connect() as conn:
        conn.execute(
            """UPDATE rival_model_shadow_forecasts SET model_brier=0.999
               WHERE reference_opened_at=? AND settled_at IS NOT NULL""",
            ((wall-timedelta(minutes=5)).isoformat(),),
        )
    invalid = verify_restart_baseline(store, now=after+timedelta(seconds=6))
    assert invalid["status"] == "UNVERIFIED"
    assert invalid["original_records_changed"]


def test_host_health_separates_experimental_regression_from_real_host_fault(tmp_path):
    store = SQLiteHotStore(tmp_path/"separate-health.sqlite")
    monitor = RuntimeHealthMonitor(store)
    at = datetime.now(UTC)
    regression = {"regression:bitget:ETHUSDT:knn21_v1":
                  "paired Brier 0.2482 vs incumbent 0.2228, n=293"}
    try:
        monitor.publish(regression, now=at)
        report = host_health(store, now=at+timedelta(seconds=8))
        assert report["status"] == "DEGRADED"  # Existing aggregate is preserved
        assert report["operational_status"] == "HEALTHY"
        assert report["research_status"] == "UNDERPERFORMING"
        assert len(report["research_regressions"]) == 1
        assert not report["operational_incidents"]
        assert len(report["open_incidents"]) == 1  # Never hide poor model outcomes

        monitor.publish({
            **regression, "feed:hyperliquid:BTC": "no fresh candles",
        }, now=at+timedelta(seconds=30))
        broken = host_health(store, now=at+timedelta(seconds=31))
        assert broken["operational_status"] == "DEGRADED"
        assert len(broken["operational_incidents"]) == 1
        assert broken["research_status"] == "UNDERPERFORMING"

        monitor.publish(regression, now=at+timedelta(seconds=40))
        recovered = host_health(store, now=at+timedelta(seconds=41))
        assert recovered["operational_status"] == "HEALTHY"
        assert recovered["research_status"] == "UNDERPERFORMING"

        missing = host_health(store, now=at+timedelta(minutes=7))
        assert missing["operational_status"] == "UNVERIFIED"
        assert missing["research_status"] == "UNDERPERFORMING"
    finally:
        store.close()
