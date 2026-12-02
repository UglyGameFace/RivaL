"""PMUS evaluation-only gate (lane slice 2, 2026-12-01).

Pins the per-scope floors (>=150 settled decisive + >=21 days),
crypto evaluated per coin while oil/gas are single scopes, pushes
never counting as settled, and the collecting verdict below floors.
The gate writes nothing and promotes nothing.
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.pmus_calls import PmusCalls
from parlay_bot.perpetuals.pmus_gate import PmusGate, scope_key
from parlay_bot.perpetuals.pmus_outcomes import PmusOutcomeSettler
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.storage.hot import SQLiteHotStore

T0 = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)


def test_scope_key_crypto_per_coin():
    assert scope_key("crypto_updown", "BTC") == "crypto_updown:BTC"
    assert scope_key("crypto_updown", "ETH") == "crypto_updown:ETH"
    assert scope_key("oil_updown", "WTI") == "oil_updown"
    assert scope_key("gas_updown", "NATGAS") == "gas_updown"


def _seed(tmp_path, *, family="crypto_updown", asset="BTC", settled=0,
          days=1, pushes=0, edge=0.05, after=0.04, prob=0.6, wins=None):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    PmusUpDownRecorder(store).initialize()
    PmusCalls(store).initialize()
    PmusOutcomeSettler(store).initialize()
    wins = settled // 2 if wins is None else wins
    call_no = 0
    with store.connect() as conn:
        for i in range(settled + pushes):
            day = T0 + timedelta(days=i % days)
            end = day + timedelta(hours=1)
            conn.execute(
                "INSERT INTO rival_pmus_markets (slug, market_id, family, "
                "asset, horizon, window_start, window_end, price_to_beat, "
                "settlement_source, fee_coefficient, discovered_at) "
                "VALUES (?, ?, ?, ?, '15m', ?, ?, 100.0, 'pin', 0.095, ?)",
                (f"m-{family}-{asset}-{i}", str(i), family, asset,
                 day.isoformat(), end.isoformat(), day.isoformat()))
            key = conn.execute(
                "SELECT market_key FROM rival_pmus_markets WHERE slug=?",
                (f"m-{family}-{asset}-{i}",)).fetchone()[0]
            conn.execute(
                "INSERT INTO rival_pmus_calls (market_key, model, "
                "issued_at, direction, probability_up, probability, "
                "market_price_at_issue, price_kind, price_to_beat, "
                "underlying_level, reference_kind) VALUES (?, "
                "'pmus-baseline-v1', ?, 'up', ?, ?, 0.5, 'mid', 100.0, "
                "100.0, 'coinbase_spot_proxy')",
                (key, day.isoformat(), prob, prob))
            call_id = conn.execute(
                "SELECT call_id FROM rival_pmus_calls WHERE market_key=?",
                (key,)).fetchone()[0]
            call_no += 1
            is_push = i >= settled
            outcome = "push" if is_push else (
                "win" if i < wins else "loss")
            conn.execute(
                "INSERT INTO rival_pmus_grades (call_id, market_key, "
                "graded_at, venue_result, outcome, outcome_value, "
                "brier_model, brier_market, edge_vs_market, "
                "fee_coefficient_used, fee_at_issue, after_cost_edge) "
                "VALUES (?, ?, ?, 'Up', ?, ?, 0.2, 0.25, ?, 0.095, "
                "0.01, ?)",
                (call_id, key, end.isoformat(), outcome,
                 0.5 if is_push else 1.0, edge, after))
    return store


def test_gate_collecting_below_floors(tmp_path):
    store = _seed(tmp_path, settled=10, days=3)
    summary = PmusGate(store).summary()
    scope = summary["scopes"]["crypto_updown:BTC"]
    assert scope["settled"] == 10
    assert scope["verdict"] == "collecting"
    assert scope["would_promote"] is False
    assert scope["legs"]["floors"] is False


def test_gate_pushes_never_settled(tmp_path):
    store = _seed(tmp_path, settled=5, pushes=7, days=2)
    scope = PmusGate(store).summary()["scopes"]["crypto_updown:BTC"]
    assert scope["settled"] == 5
    assert scope["pushes"] == 7
    assert scope["issued"] == 12


def test_gate_would_promote_at_floors(tmp_path):
    store = _seed(tmp_path, settled=160, days=25, wins=96)
    scope = PmusGate(store).summary()["scopes"]["crypto_updown:BTC"]
    assert scope["legs"]["floors"] is True
    assert scope["coverage"] >= 0.80
    assert scope["verdict"] == "would_promote"
    assert scope["would_promote"] is True


def test_gate_negative_edge_would_not_promote(tmp_path):
    store = _seed(tmp_path, settled=160, days=25, edge=-0.05, after=-0.06,
                  wins=96)
    scope = PmusGate(store).summary()["scopes"]["crypto_updown:BTC"]
    assert scope["legs"]["superiority"] is False
    assert scope["verdict"] == "would_not_promote"


def test_gate_oil_is_single_scope(tmp_path):
    store = _seed(tmp_path, family="oil_updown", asset="WTI", settled=3,
                  days=1)
    summary = PmusGate(store).summary()
    assert list(summary["scopes"]) == ["oil_updown"]
