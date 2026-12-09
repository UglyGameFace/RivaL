"""Production-shaped tests for the 10-source challenger and paired cost proof."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app.multi_proof import multi_proof_embed
from parlay_bot.perpetuals.forward_audit import MODEL as BASE_MODEL
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.live_quotes import PerpReferenceBook
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.multi_exchange import (
    MIN_QUORUM,
    MODEL,
    MultiExchangeResearch,
)
from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore

CONTRACTS = {
    "hyperliquid": ("BTC", "USDC"),
    "dydx": ("BTC-USD", "USD"),
    "bitget": ("BTCUSDT", "USDT"),
    "gate": ("BTC_USDT", "USDT"),
    "okx": ("BTC-USDT-SWAP", "USDT"),
    "kucoin": ("XBTUSDTM", "USDT"),
    "deribit": ("BTC_USDC-PERPETUAL", "USDC"),
    "binance": ("BTCUSDT", "USDT"),
    "lighter": ("BTC", "USD"),
    "phemex": ("BTCUSDT", "USDT"),
}


def seed(store, now, *, venues=tuple(CONTRACTS), target=None, good=True):
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    if target is None:
        target = now + timedelta(minutes=2)
    for number, venue in enumerate(venues):
        contract, quote = CONTRACTS[venue]
        issued = now - timedelta(seconds=30)
        ref_open = now - timedelta(minutes=5)
        with store.connect() as conn:
            conn.execute(
                """INSERT INTO perp_forward_audit
                   (venue,contract,quote,asset,horizon_minutes,model_version,
                    reference_opened_at,reference_close,issued_at,
                    target_opened_at,probability_up,baseline_up,training_evaluated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, contract, quote, "BTC", 5, BASE_MODEL,
                 ref_open.isoformat(), 100.0, issued.isoformat(),
                 target.isoformat(), .62 + number*.012, .5, 90),
            )
        market = PerpetualMarketStore(store)
        market.record_feed_health(
            venue=venue, asset="BTC",
            status="ok" if good else "blocked",
            attempted_at=now, last_candle_close=now-timedelta(minutes=5),
            new_candles=0, total_candles=1,
        )
    return target


def book(at, bid=100, ask=100.1):
    return PerpReferenceBook(
        asset="BTC", venue="hyperliquid", bid=bid, ask=ask,
        bid_quantity=1000, ask_quantity=1000,
        exchange_at=at, received_at=at,
    )


def settle_anchor(store, now, target, *, outcome=1):
    with store.connect() as conn:
        conn.execute(
            """UPDATE perp_forward_audit
               SET outcome_up=?,settled_at=?,model_brier=?,baseline_brier=?
               WHERE venue='hyperliquid' AND target_opened_at=?""",
            (outcome,(now+timedelta(minutes=8)).isoformat(),
             (0.62-outcome)**2,(.5-outcome)**2,
             target.isoformat()),
        )


def settle_venue(store, now, target, *, venue, outcome=1):
    with store.connect() as conn:
        conn.execute(
            """UPDATE perp_forward_audit
               SET outcome_up=?,settled_at=?,model_brier=?,baseline_brier=?
               WHERE venue=? AND target_opened_at=?""",
            (outcome, (now+timedelta(minutes=8)).isoformat(),
             (0.62-outcome)**2, (.5-outcome)**2, venue,
             target.isoformat()),
        )


def test_report_splits_quote_coverage_by_reference_venue(tmp_path):
    store = SQLiteHotStore(tmp_path / "split.sqlite")
    now = datetime.now(UTC).replace(microsecond=0)
    a = MultiExchangeResearch(store)
    try:
        first = seed(store, now, venues=("hyperliquid", "binance", "okx"))
        # No issued rows yet: the split exists and is empty, not missing.
        assert a.report(asset="BTC", horizon_minutes=5, now=now)[
            "quote_coverage_by_reference_venue"] == {}
        assert a.reference_venue_coverage(
            asset="BTC", horizon_minutes=5, now=now) == {
            "settled": 0, "quote_pairs": 0,
            "quote_coverage_by_reference_venue": {},
        }
        assert a.issue(now=now) == 1
        # Second target without hyperliquid: okx becomes the reference venue.
        later = now + timedelta(minutes=10)
        second = seed(store, later, venues=("okx", "bitget", "gate"),
                      target=later + timedelta(minutes=2))
        assert a.issue(now=later) == 1
        with store.connect() as conn:
            refs = [r["reference_venue"] for r in conn.execute(
                "SELECT reference_venue FROM perp_multi_forward "
                "ORDER BY target_opened_at").fetchall()]
        assert refs == ["hyperliquid", "okx"]
        # Only the hyperliquid-referenced target ever sees a book quote.
        entry = now + timedelta(seconds=20)
        exit_time = first + timedelta(minutes=5, seconds=20)
        assert a.observe(book(entry), now=entry)["opened"] == 1
        assert a.observe(book(exit_time, bid=101, ask=101.1),
                         now=exit_time)["closed"] == 1
        settle_anchor(store, now, first)
        settle_venue(store, later, second, venue="okx")
        assert a.settle(now=later + timedelta(minutes=9)) == 2
        proof = a.report(asset="BTC", horizon_minutes=5,
                         now=later + timedelta(minutes=9))
        assert proof["settled"] == 2
        assert proof["quote_pairs"] == 1
        assert proof["quote_coverage_by_reference_venue"] == {
            "hyperliquid": {"settled": 1, "paired": 1, "coverage": 1.0},
            "okx": {"settled": 1, "paired": 0, "coverage": 0.0},
        }
        # The split is a partition of the headline numbers, not new data.
        split = proof["quote_coverage_by_reference_venue"]
        assert sum(v["settled"] for v in split.values()) == proof["settled"]
        assert sum(v["paired"] for v in split.values()) == proof["quote_pairs"]
        # The receipt reads the same split through the cheap one-query
        # helper — identical values, no table creation, no calibration.
        helper = a.reference_venue_coverage(
            asset="BTC", horizon_minutes=5, now=later + timedelta(minutes=9))
        assert helper["quote_coverage_by_reference_venue"] == split
        assert helper["settled"] == proof["settled"]
        assert helper["quote_pairs"] == proof["quote_pairs"]
    finally:
        store.close()


def test_all_ten_actual_source_forecasts_fuse_into_one_frozen_prediction(tmp_path):
    store = SQLiteHotStore(tmp_path / "ten.sqlite")
    now = datetime.now(UTC).replace(microsecond=0)
    target = seed(store, now)
    challenger = MultiExchangeResearch(store)
    try:
        assert challenger.issue(now=now) == 1
        assert challenger.issue(now=now) == 0
        with store.connect() as conn:
            row = conn.execute("SELECT * FROM perp_multi_forward").fetchone()
        assert row["model_version"] == MODEL
        assert row["contributor_count"] == 10
        assert len(json.loads(row["contributors_json"])) == 10
        assert sum(x["weight"] for x in json.loads(row["contributors_json"])) == pytest.approx(1)
        assert row["reference_venue"] == "hyperliquid"
        assert row["reference_quote"] == "USDC"
        assert row["target_opened_at"] == target.isoformat()
        assert row["issued_at"] == now.isoformat()
        assert row["probability_up"] > .5
        assert challenger.report(asset="BTC", horizon_minutes=5,now=now)["settled"] == 0
        rebooted = MultiExchangeResearch(SQLiteHotStore(tmp_path / "ten.sqlite"))
        assert rebooted.issue(now=now) == 0
        assert rebooted.report(asset="BTC",horizon_minutes=5,now=now)["issued"] == 1
    finally:
        store.close()


def test_missing_or_bad_source_quorum_fails_closed(tmp_path):
    store = SQLiteHotStore(tmp_path / "quorum.sqlite")
    now = datetime.now(UTC)
    challenger = MultiExchangeResearch(store)
    try:
        seed(store, now, venues=("hyperliquid", "binance"),good=True)
        assert challenger.issue(now=now) == 0
        seed(store, now, venues=("dydx",),good=False)
        assert challenger.issue(now=now) == 0
        assert MIN_QUORUM == 3
        assert challenger.report(asset="BTC",horizon_minutes=5,now=now)["issued"] == 0
    finally:
        store.close()


def test_no_future_leakage_no_stale_quotes_or_mismatched_time_windows(tmp_path):
    store = SQLiteHotStore(tmp_path / "causal.sqlite")
    now = datetime.now(UTC)
    try:
        target = seed(store,now,venues=("hyperliquid","binance","okx"))
        with store.connect() as conn:
            # Already-settled forecasts have no causal standing as new inputs.
            conn.execute(
                "UPDATE perp_forward_audit SET settled_at=? WHERE venue='okx'",
                ((now-timedelta(seconds=1)).isoformat(),),
            )
        a = MultiExchangeResearch(store)
        assert a.issue(now=now) == 0
        with store.connect() as conn:
            conn.execute("UPDATE perp_forward_audit SET settled_at=NULL WHERE venue='okx'")
        assert a.issue(now=now) == 1
        assert a.settle(now=now) == 0
        # Outcomes recorded after the issue date only, never before.
        settle_anchor(store,now,target)
        assert a.settle(now=now+timedelta(minutes=9)) == 1
        assert a.settle(now=now+timedelta(minutes=9)) == 0
        results = a.report(asset="BTC",horizon_minutes=5,now=now+timedelta(minutes=9))
        assert results["settled"] == 1
        assert results["challenger_brier"] is not None
        assert results["incumbent_brier"] == pytest.approx((.62-1)**2)
        assert not results["replacement_authorized"]
    finally:
        store.close()


def test_same_book_compares_both_models_after_spread_and_costs(tmp_path):
    store = SQLiteHotStore(tmp_path / "quotes.sqlite")
    now = datetime.now(UTC).replace(microsecond=0)
    target = seed(store,now,venues=("hyperliquid","binance","okx","dydx"))
    a = MultiExchangeResearch(store)
    try:
        assert a.issue(now=now) == 1
        entry = now+timedelta(seconds=20)
        exit_time = target+timedelta(minutes=5,seconds=20)
        assert a.observe(book(entry),now=entry)["opened"] == 1
        assert a.observe(book(entry),now=entry)["opened"] == 0
        assert a.observe(book(exit_time,bid=101,ask=101.1),now=exit_time)["closed"] == 1
        assert a.observe(book(exit_time,bid=101,ask=101.1),now=exit_time)["closed"] == 0
        settle_anchor(store, now, target)
        assert a.settle(now=exit_time+timedelta(minutes=1)) == 1
        proof = a.report(asset="BTC",horizon_minutes=5,now=exit_time+timedelta(minutes=1))
        assert proof["quote_pairs"] == 1
        assert proof["quote_missed"] == 0
        assert proof["after_cost"]["conservative"]["challenger_mean_net_bps"] is not None
        assert proof["after_cost"]["severe"]["incumbent_mean_net_bps"] is not None
        assert proof["after_cost"]["severe"]["challenger_mean_net_bps"] < (
            proof["after_cost"]["conservative"]["challenger_mean_net_bps"]
        )
        assert not proof["replacement_authorized"]
        visual=multi_proof_embed(proof)
        assert "Incumbent still active" in visual.description
        assert "Same-market after-cost observations" in [f.name for f in visual.fields]
    finally:
        store.close()


def test_missing_exit_is_never_fabricated_from_future_candle(tmp_path):
    store = SQLiteHotStore(tmp_path / "missed.sqlite")
    now = datetime.now(UTC)
    target = seed(store,now,venues=("hyperliquid","binance","dydx"))
    a = MultiExchangeResearch(store)
    try:
        assert a.issue(now=now) == 1
        assert a.observe(book(now+timedelta(seconds=10)),
                         now=now+timedelta(seconds=10))["opened"] == 1
        assert a.expire(now=now+timedelta(minutes=10)) == 1
        settle_anchor(store, now, target)
        assert a.settle(now=now+timedelta(minutes=10)) == 1
        proof = a.report(asset="BTC",horizon_minutes=5,now=now+timedelta(minutes=10))
        assert proof["quote_pairs"] == 0
        assert proof["quote_missed"] == 1
        assert proof["after_cost"]["conservative"]["challenger_mean_net_bps"] is None
    finally:
        store.close()


def test_postgres_causal_fusion_persists_on_restart():
    dsn=os.getenv("RIVAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("PostgreSQL16 integration service unavailable")
    store=PostgresHotStore(dsn)
    now=datetime.now(UTC).replace(microsecond=0)
    target=seed(store,now,venues=("hyperliquid","binance","okx"))
    try:
        first=MultiExchangeResearch(store)
        assert first.issue(now=now) == 1
        restarted=MultiExchangeResearch(PostgresHotStore(dsn))
        assert restarted.issue(now=now) == 0
        settle_anchor(store,now,target)
        assert restarted.settle(now=now+timedelta(minutes=9)) == 1
        assert restarted.report(
            asset="BTC",horizon_minutes=5,now=now+timedelta(minutes=9),
        )["settled"] >= 1
    finally:
        with store.connect() as conn:
            conn.execute(
                "DELETE FROM perp_multi_quote_shadow WHERE asset='BTC' "
                "AND target_opened_at=?",(target.isoformat(),),
            )
            conn.execute(
                "DELETE FROM perp_multi_forward WHERE asset='BTC' "
                "AND target_opened_at=?",(target.isoformat(),),
            )
            conn.execute(
                "DELETE FROM perp_forward_audit WHERE asset='BTC' "
                "AND target_opened_at=? AND model_version=?",
                (target.isoformat(),BASE_MODEL),
            )
            for venue in ("hyperliquid","binance","okx"):
                conn.execute("DELETE FROM perp_feed_health WHERE venue=? AND asset='BTC'",
                             (venue,))
        store.close()


def test_fusion_withdraws_outcomes_copied_from_withdrawn_incumbent(tmp_path):
    # P1-8 remainder: fusion rows settled from an incumbent result that was
    # later withdrawn (zero-trade target candle) must lose their outcome
    # too, while rows whose incumbent outcome still stands are untouched.
    store = SQLiteHotStore(tmp_path / "fusion-withdraw.sqlite")
    now = datetime.now(UTC).replace(microsecond=0)
    try:
        first = seed(store, now)
        a = MultiExchangeResearch(store)
        assert a.issue(now=now) == 1
        # Seed the second target only after issuing the first: seeding
        # overwrites feed health with the later attempt time, which would
        # make the earlier issue look like it ran before any success.
        second = seed(store, now + timedelta(minutes=10))
        assert a.issue(now=now + timedelta(minutes=10)) == 1
        settle_anchor(store, now, first)
        settle_anchor(store, now + timedelta(minutes=10), second)
        assert a.settle(now=now + timedelta(minutes=19)) == 2
        with store.connect() as conn:
            assert [
                r["outcome_up"]
                for r in conn.execute(
                    "SELECT outcome_up FROM perp_multi_forward ORDER BY target_opened_at"
                ).fetchall()
            ] == [1, 1]
        # The incumbent withdraws the first result: its target candle had
        # no trades, so the label it carried is revoked upstream.
        with store.connect() as conn:
            conn.execute(
                "UPDATE perp_forward_audit SET outcome_up=NULL, model_brier=NULL,"
                " baseline_brier=NULL WHERE venue='hyperliquid' AND target_opened_at=?",
                (first.isoformat(),),
            )
        # A fresh instance runs the withdrawal on initialize().
        MultiExchangeResearch(store).initialize()
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT target_opened_at,settled_at,outcome_up,challenger_brier,"
                " incumbent_brier FROM perp_multi_forward ORDER BY target_opened_at"
            ).fetchall()
        assert rows[0]["outcome_up"] is None
        assert rows[0]["challenger_brier"] is None
        assert rows[0]["incumbent_brier"] is None
        assert rows[0]["settled_at"] is not None  # row kept, outcome revoked
        assert rows[1]["outcome_up"] == 1  # valid incumbent outcome untouched
        assert rows[1]["challenger_brier"] is not None
        # The withdrawn row never settles again.
        assert MultiExchangeResearch(store).settle(now=now + timedelta(minutes=20)) == 0
    finally:
        store.close()


def test_stale_but_accepted_source_gets_less_influence(tmp_path):
    now = datetime(2026, 10, 30, 14, tzinfo=UTC)
    store = SQLiteHotStore(tmp_path / "freshweights.sqlite")
    try:
        seed(store, now, venues=("hyperliquid", "binance", "okx"))
        # All sources are accepted, but the last two were observed earlier.
        with store.connect() as conn:
            conn.execute(
                """UPDATE perp_forward_audit SET issued_at=?
                   WHERE venue IN ('binance','okx')""",
                ((now-timedelta(minutes=2)).isoformat(),),
            )
        assert MultiExchangeResearch(store).issue(now=now) == 1
        with store.connect() as conn:
            row = conn.execute("SELECT contributors_json FROM perp_multi_forward").fetchone()
        contributions = {x["venue"]: x for x in json.loads(row["contributors_json"])}
        assert len(contributions) == 3
        assert contributions["hyperliquid"]["quality"] > contributions["okx"]["quality"]
        assert contributions["hyperliquid"]["quality"] > contributions["binance"]["quality"]
        assert contributions["hyperliquid"]["weight"] >= contributions["okx"]["weight"]
        assert sum(x["weight"] for x in contributions.values()) == pytest.approx(1.)
    finally:
        store.close()


def _seed_report_rows(store, *, day_diffs):
    """Insert settled perp_multi_forward rows directly.

    day_diffs: one (probability_up, reference_probability_up, outcome)
    tuple per UTC day; 8 identical windows are written per day, so the
    paired Brier gain for a day is exactly (ref-outcome)^2 -
    (prob-outcome)^2 with zero within-day variance.
    """
    a = MultiExchangeResearch(store)
    a.initialize()
    base = datetime(2026, 11, 1, tzinfo=UTC)
    with store.connect() as conn:
        for day, (prob, ref, outcome) in enumerate(day_diffs):
            for k in range(8):
                target = base + timedelta(days=day, hours=k)
                conn.execute(
                    """INSERT INTO perp_multi_forward
                       (asset,horizon_minutes,target_opened_at,issued_at,
                        model_version,probability_up,reference_probability_up,
                        reference_venue,reference_contract,reference_quote,
                        reference_opened_at,contributor_count,contributors_json,
                        settled_at,outcome_up,challenger_brier,incumbent_brier)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("BTC", 5, target.isoformat(),
                     (target - timedelta(minutes=2)).isoformat(),
                     MODEL, prob, ref, "hyperliquid", "BTC", "USDC",
                     target.isoformat(), 3, "[]",
                     (target + timedelta(minutes=6)).isoformat(), outcome,
                     (prob - outcome) ** 2, (ref - outcome) ** 2),
                )
    now = base + timedelta(days=len(day_diffs), hours=1)
    return a.report(asset="BTC", horizon_minutes=5, now=now)


def test_model_advantage_uses_positivity_not_retired_005(tmp_path):
    # Paired Brier gain +0.004975: positive but below the retired
    # 0.005 constant, identical every day, so the day-block lower
    # bound is the gain itself and every day is positive.
    store = SQLiteHotStore(tmp_path / "advantage.sqlite")
    try:
        proof = _seed_report_rows(store, day_diffs=[(.505, .500, 1)] * 21)
        assert proof["settled"] == 168
        assert proof["brier_improvement"] == pytest.approx(0.004975)
        assert proof["calibration"]["day_block_lower"] == pytest.approx(0.004975)
        assert proof["calibration"]["positive_days"] == 21
        assert proof["model_advantage_qualified"] is True
        # The advantage leg alone never qualifies a candidate: the
        # after-cost quote leg still fails with no recorded quotes.
        assert proof["shadow_candidate_qualified"] is False
    finally:
        store.close()


def test_model_advantage_rejects_inconsistent_small_gain(tmp_path):
    # Same small positive gain on 11 days, a slightly larger loss on
    # 10 days: the pooled gain is ~zero and only 11/21 days are
    # positive, below the 80%-positive-days rule.
    store = SQLiteHotStore(tmp_path / "inconsistent.sqlite")
    try:
        diffs = [(.505, .500, 1) if d % 2 == 0 else (.505, .500, 0)
                 for d in range(21)]
        proof = _seed_report_rows(store, day_diffs=diffs)
        assert proof["calibration"]["positive_days"] == 11
        assert proof["model_advantage_qualified"] is False
    finally:
        store.close()


def test_model_advantage_rejects_zero_gain(tmp_path):
    # Challenger identical to the incumbent: gain exactly 0 is not
    # positive, so the leg fails even with perfect consistency.
    store = SQLiteHotStore(tmp_path / "zerogain.sqlite")
    try:
        proof = _seed_report_rows(store, day_diffs=[(.500, .500, 1)] * 21)
        assert proof["brier_improvement"] == pytest.approx(0.0)
        assert proof["model_advantage_qualified"] is False
    finally:
        store.close()
