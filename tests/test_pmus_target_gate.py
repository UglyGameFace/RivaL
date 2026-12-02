"""PMUS target gate (slice 5): evaluation-only, per-scope floors from
the new US registration adopting N1's floor shape -- >=150 calls,
>=60 contracts, >=30 UTC days, >=50 per chronological half -- and
the -0.005 paired-Brier superiority bar. Scopes never pool.
"""
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.pmus_target_gate import (
    PmusTargetGate,
    render_lines,
)
from parlay_bot.perpetuals.pmus_target_outcomes import PmusTargetOutcomeSettler
from parlay_bot.storage.hot import SQLiteHotStore

BASE = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)


def _seed(tmp_path, *, calls=150, contracts=60, days=30, edge=0.02,
          scope="targets_btceth", asset="BTC", after=0.01):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    PmusTargetOutcomeSettler(store).initialize()
    with store.connect() as conn:
        keys = []
        for i in range(contracts):
            conn.execute(
                "INSERT INTO rival_pmus_target_markets (slug, market_id, "
                "family, scope, asset, direction, strike, window_start, "
                "window_end, settlement_source, discovered_at) VALUES "
                "(?, ?, 'crypto_targets', ?, ?, 'up', 100.0, ?, ?, "
                "'pin', ?)",
                (f"mkt-{scope}-{i}", str(i), scope, asset,
                 BASE.isoformat(), (BASE + timedelta(days=90)).isoformat(),
                 BASE.isoformat()))
            keys.append(conn.execute(
                "SELECT market_key FROM rival_pmus_target_markets "
                "WHERE slug=?", (f"mkt-{scope}-{i}",)).fetchone()[0])
        for n in range(calls):
            # Unique (contract, UTC day) pairs -- the calls table's
            # one-call-per-contract-per-day constraint is real.
            day = n % days
            contract_idx = (n * 37 + n // days) % contracts
            issued = BASE + timedelta(days=day, hours=contract_idx % 12,
                                      minutes=n % 60)
            key = keys[contract_idx]
            conn.execute(
                "INSERT INTO rival_pmus_target_calls (market_key, model, "
                "issued_at, issue_day, direction, probability_yes, "
                "probability, market_price_at_issue, price_kind, strike, "
                "underlying_level, method) VALUES (?, "
                "'pmus-target-baseline-v1', ?, ?, 'yes', 0.75, 0.75, 0.5, "
                "'mid', 100.0, 90.0, 'kou_lite_gbm_first_passage_atm_iv')",
                (key, issued.isoformat(), issued.date().isoformat()))
            call_id = conn.execute(
                "SELECT call_id FROM rival_pmus_target_calls WHERE "
                "market_key=? AND issued_at=?",
                (key, issued.isoformat())).fetchone()[0]
            # 80% win rate against a 0.75 called probability keeps the
            # calibration leg honest while the stored edge drives the
            # superiority leg.
            won = n % 5 != 4
            conn.execute(
                "INSERT INTO rival_pmus_target_grades (call_id, "
                "market_key, graded_at, venue_result, outcome, "
                "outcome_value, brier_model, brier_market, "
                "edge_vs_market, fee_coefficient_used, fee_at_issue, "
                "after_cost_edge) VALUES (?, ?, ?, ?, ?, ?, "
                "0.16, ?, ?, 0.11, 0.0275, ?)",
                (call_id, key, issued.isoformat(),
                 "Yes" if won else "No", "win" if won else "loss",
                 1.0 if won else 0.0, 0.16 + edge, edge, after))
    return store


def test_empty_gate_is_collecting_both_scopes(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    gate = PmusTargetGate(store)
    summary = gate.summary()
    assert set(summary["scopes"]) == {"targets_btceth", "targets_solxrp"}
    for scope in summary["scopes"].values():
        assert scope["verdict"] == "collecting"
        assert scope["would_promote"] is False
        assert scope["legs"]["floors"] is False
    assert any("evaluation only" in line
               for line in render_lines(summary))


def test_below_floors_stays_collecting(tmp_path):
    store = _seed(tmp_path, calls=100)
    scope = PmusTargetGate(store).summary()["scopes"]["targets_btceth"]
    assert scope["settled"] == 100
    assert scope["legs"]["calls_floor"] is False
    assert scope["verdict"] == "collecting"


def test_full_floors_good_legs_would_promote(tmp_path):
    store = _seed(tmp_path)
    summary = PmusTargetGate(store).summary()
    scope = summary["scopes"]["targets_btceth"]
    assert scope["settled"] == 150 and scope["contracts"] == 60
    assert scope["days"] == 30
    assert scope["first_half_calls"] >= 50
    assert scope["second_half_calls"] >= 50
    assert scope["legs"]["floors"] is True
    assert scope["legs"]["superiority_brier"] is True
    assert scope["mean_delta_brier"] == pytest.approx(-0.02)
    assert scope["legs"]["after_cost_both_halves"] is True
    assert scope["verdict"] == "would_promote"
    assert scope["would_promote"] is True
    # The other scope is untouched and still collecting: no pooling.
    other = summary["scopes"]["targets_solxrp"]
    assert other["settled"] == 0 and other["verdict"] == "collecting"


def test_full_floors_weak_edge_would_not_promote(tmp_path):
    store = _seed(tmp_path, edge=0.001)  # below the -0.005 Brier bar
    scope = PmusTargetGate(store).summary()["scopes"]["targets_btceth"]
    assert scope["legs"]["floors"] is True
    assert scope["legs"]["superiority_brier"] is False
    assert scope["verdict"] == "would_not_promote"
    assert scope["would_promote"] is False


def test_contracts_floor_is_separate(tmp_path):
    store = _seed(tmp_path, contracts=30)
    scope = PmusTargetGate(store).summary()["scopes"]["targets_btceth"]
    assert scope["contracts"] == 30
    assert scope["legs"]["contracts_floor"] is False
    assert scope["verdict"] == "collecting"
