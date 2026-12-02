"""PMUS weather evaluation-only gate (lane slice 4, 2026-12-01).

Pins this lane's OWN floors (>=150 settled decisive + >=21 days per
scope, from the YES-list design -- not N2's floors, which belong to a
registration that excludes Polymarket US), high pooled across cities
with low as a separate scope, pushes never counting as settled, and
the collecting verdict below floors. The gate writes nothing.
"""
from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder
from parlay_bot.perpetuals.pmus_weather_calls import PmusWeatherCalls
from parlay_bot.perpetuals.pmus_weather_gate import (
    PmusWeatherGate,
    scope_key,
)
from parlay_bot.perpetuals.pmus_weather_outcomes import (
    PmusWeatherOutcomeSettler,
)
from parlay_bot.storage.hot import SQLiteHotStore


def test_scope_key_high_pooled_low_separate():
    assert scope_key("high") == "weather_high"
    assert scope_key("low") == "weather_low"


def _seed(tmp_path, *, kind="high", settled=0, days=1, pushes=0,
          edge=0.05, after=0.04, prob=0.6, wins=None):
    store = SQLiteHotStore(tmp_path / "pmus_weather.sqlite")
    PmusWeatherRecorder(store).initialize()
    PmusWeatherCalls(store).initialize()
    PmusWeatherOutcomeSettler(store).initialize()
    wins = settled // 2 if wins is None else wins
    base_day = 1
    with store.connect() as conn:
        for i in range(settled + pushes):
            day = base_day + (i % days)
            local_date = f"2026-11-{day:02d}"
            conn.execute(
                "INSERT INTO rival_pmus_weather_markets (slug, "
                "market_id, city, kind, local_date, bucket_low_f, "
                "bucket_high_f, station, settlement_source, "
                "fee_coefficient, end_date, discovered_at) VALUES "
                "(?, ?, 'NYC', ?, ?, 57, 58, 'KNYC', "
                "'nws_climatological_report_daily', 0.11, "
                "'2026-12-04T10:00:00Z', '2026-11-01T00:00:00+00:00')",
                (f"w-{kind}-{i}", str(i), kind, local_date))
            key = conn.execute(
                "SELECT market_key FROM rival_pmus_weather_markets "
                "WHERE slug=?", (f"w-{kind}-{i}",)).fetchone()[0]
            conn.execute(
                "INSERT INTO rival_pmus_weather_calls (market_key, "
                "model, issued_at, direction, probability_yes, "
                "probability, market_price_at_issue, price_kind, "
                "forecast_value_f, sigma_f, bias_f) VALUES (?, "
                "'pmus-weather-baseline-v1', '2026-11-01T14:00:00+00:00', "
                "'yes', ?, ?, 0.5, 'mid', 57.5, 2.5, 0.0)", (key, prob, prob))
            call_id = conn.execute(
                "SELECT call_id FROM rival_pmus_weather_calls "
                "WHERE market_key=?", (key,)).fetchone()[0]
            is_push = i >= settled
            outcome = "push" if is_push else (
                "win" if i < wins else "loss")
            conn.execute(
                "INSERT INTO rival_pmus_weather_grades (call_id, "
                "market_key, graded_at, venue_result, outcome, "
                "outcome_value, brier_model, brier_market, "
                "edge_vs_market, fee_coefficient_used, fee_at_issue, "
                "after_cost_edge) VALUES (?, ?, "
                "'2026-11-02T00:00:00+00:00', 'Yes', ?, ?, 0.2, 0.25, "
                "?, 0.11, 0.01, ?)",
                (call_id, key, outcome, 0.5 if is_push else 1.0,
                 edge, after))
    return store


def test_gate_collecting_below_floors(tmp_path):
    store = _seed(tmp_path, settled=10, days=3)
    scope = PmusWeatherGate(store).summary()["scopes"]["weather_high"]
    assert scope["settled"] == 10
    assert scope["verdict"] == "collecting"
    assert scope["would_promote"] is False
    assert scope["legs"]["coverage"] is None  # legs not evaluated


def test_gate_pushes_never_count_as_settled(tmp_path):
    store = _seed(tmp_path, settled=5, days=2, pushes=7)
    scope = PmusWeatherGate(store).summary()["scopes"]["weather_high"]
    assert scope["settled"] == 5
    assert scope["pushes"] == 7


def test_gate_would_promote_at_floors_with_passing_legs(tmp_path):
    store = _seed(tmp_path, settled=150, days=21, prob=0.5, wins=75)
    scope = PmusWeatherGate(store).summary()["scopes"]["weather_high"]
    assert scope["settled"] == 150 and scope["days"] == 21
    assert scope["verdict"] == "would_promote"
    assert scope["would_promote"] is True


def test_gate_would_not_promote_on_negative_edge(tmp_path):
    store = _seed(tmp_path, settled=150, days=21, edge=-0.05,
                  after=-0.06, prob=0.5, wins=75)
    scope = PmusWeatherGate(store).summary()["scopes"]["weather_high"]
    assert scope["verdict"] == "would_not_promote"
    assert scope["legs"]["superiority"] is False


def test_gate_low_scope_is_separate(tmp_path):
    store = _seed(tmp_path, kind="low", settled=4, days=2)
    scopes = PmusWeatherGate(store).summary()["scopes"]
    assert set(scopes) == {"weather_low"}
    assert scopes["weather_low"]["settled"] == 4
