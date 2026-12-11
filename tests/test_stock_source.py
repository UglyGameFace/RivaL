"""Stock call-source selector + automatic fallback (2026-12-10).

The switch machinery for a future learner promotion, built with
the switch OFF: the default (empty) setting resolves every scope
to the baseline, the selector never touches the store while
disarmed, and the fallback only arms when a scope is configured
to the learner. A flip is durable (override row) and one-way --
nothing here ever flips a scope TO the learner.
"""
from datetime import UTC, datetime

from parlay_bot.config import Settings
from parlay_bot.perpetuals.stock_learner import StockLearner
from parlay_bot.perpetuals.stock_source import (
    StockCallSource,
    parse_call_source_config,
    switch_armed,
)
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime(2026, 12, 10, 21, 0, tzinfo=UTC)


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _seed_learner_calls(store, *, venue="kalshi", graded=30,
                        brier_learner=0.05, brier_market=0.25,
                        id_offset=0):
    StockLearner(store).initialize()
    with store.connect() as conn:
        for i in range(graded):
            conn.execute(
                "INSERT INTO rival_stock_learner_calls (baseline_call_id,"
                " market_key, venue, underlying, family, issued_at,"
                " issued_window, direction, probability_yes,"
                " raw_probability_yes, market_yes_at_issue,"
                " baseline_probability_yes, features_json,"
                " features_sha256, outcome_value, graded_at,"
                " brier_learner, brier_market) VALUES (?, 1, ?, 'SPX',"
                " 'dud', '2026-12-10T15:00:00+00:00', '10:00', 'yes',"
                " 0.8, 0.8, 0.5, 0.6, '{}', 'x', 1.0,"
                " '2026-12-10T21:00:00+00:00', ?, ?)",
                (1000 + id_offset + i, venue, brier_learner,
                 brier_market))


def _table_names(store):
    with store.connect() as conn:
        return {dict(r)["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}


# -- config parsing -----------------------------------------------------------


def test_parse_empty_and_baseline_entries_arm_nothing():
    assert parse_call_source_config("") == {}
    assert parse_call_source_config(None) == {}
    assert parse_call_source_config("kalshi:dud=baseline") == {}
    assert switch_armed("") is False
    assert switch_armed("kalshi:dud=baseline") is False


def test_parse_arms_only_exact_learner_entries():
    armed = parse_call_source_config(
        " kalshi:dud=learner , polymarket:dud=LEARNER, junk,"
        " kalshi:hourly=yes, :dud=learner, kalshi:=learner")
    assert armed == {("kalshi", "dud"): "learner",
                     ("polymarket", "dud"): "learner"}
    assert switch_armed("kalshi:dud=learner") is True


def test_setting_default_is_empty_switch_off():
    assert Settings.model_fields["rival_stock_call_source"].default == ""


# -- disarmed: strict no-op -----------------------------------------------------


def test_disarmed_selector_is_baseline_and_touches_nothing(tmp_path):
    store = _store(tmp_path)
    selector = StockCallSource(store, "")
    assert selector.configured_source("kalshi", "dud") == "baseline"
    assert selector.effective_source("kalshi", "dud") == "baseline"
    assert selector.effective_source("polymarket", "dud") == "baseline"
    assert selector.evaluate_fallback(now=NOW) == []
    # Not even the overrides table may appear while disarmed.
    assert "rival_stock_source_overrides" not in _table_names(store)


def test_disarmed_even_with_collapsed_learner_does_nothing(tmp_path):
    store = _store(tmp_path)
    _seed_learner_calls(store, brier_learner=0.40, brier_market=0.05)
    selector = StockCallSource(store, "")
    assert selector.evaluate_fallback(now=NOW) == []
    assert "rival_stock_source_overrides" not in _table_names(store)


# -- armed: resolution and fallback ----------------------------------------------


def test_armed_scope_resolves_to_learner(tmp_path):
    store = _store(tmp_path)
    selector = StockCallSource(store, "kalshi:dud=learner")
    assert selector.configured_source("kalshi", "dud") == "learner"
    assert selector.effective_source("kalshi", "dud") == "learner"
    assert selector.effective_source("polymarket", "dud") == "baseline"
    assert selector.overrides() == []


def test_armed_healthy_learner_never_flips(tmp_path):
    store = _store(tmp_path)
    _seed_learner_calls(store, brier_learner=0.05, brier_market=0.25)
    selector = StockCallSource(store, "kalshi:dud=learner")
    assert selector.evaluate_fallback(now=NOW) == []
    assert selector.effective_source("kalshi", "dud") == "learner"
    assert selector.overrides() == []


def test_armed_collapsed_learner_flips_back_once(tmp_path):
    store = _store(tmp_path)
    # Gap = 0.35 - 0.10 = 0.25 over 30 graded calls: past the line.
    _seed_learner_calls(store, brier_learner=0.35, brier_market=0.10)
    selector = StockCallSource(store, "kalshi:dud=learner")
    flipped = selector.evaluate_fallback(now=NOW)
    assert [(f["venue"], f["family"]) for f in flipped] == [
        ("kalshi", "dud")]
    assert "0.2500" in flipped[0]["reason"]
    assert selector.effective_source("kalshi", "dud") == "baseline"
    overrides = selector.overrides()
    assert len(overrides) == 1
    assert overrides[0]["venue"] == "kalshi"
    assert overrides[0]["family"] == "dud"
    # A second pass flips nothing new and keeps the override.
    assert selector.evaluate_fallback(now=NOW) == []
    assert len(selector.overrides()) == 1


def test_fallback_needs_the_full_30_graded_calls(tmp_path):
    store = _store(tmp_path)
    _seed_learner_calls(store, graded=29, brier_learner=0.40,
                        brier_market=0.05)
    selector = StockCallSource(store, "kalshi:dud=learner")
    assert selector.evaluate_fallback(now=NOW) == []
    assert selector.effective_source("kalshi", "dud") == "learner"


def test_fallback_is_per_venue(tmp_path):
    store = _store(tmp_path)
    _seed_learner_calls(store, venue="kalshi", brier_learner=0.35,
                        brier_market=0.10)
    _seed_learner_calls(store, venue="polymarket", brier_learner=0.05,
                        brier_market=0.25, id_offset=10000)
    selector = StockCallSource(
        store, "kalshi:dud=learner,polymarket:dud=learner")
    flipped = selector.evaluate_fallback(now=NOW)
    assert [(f["venue"], f["family"]) for f in flipped] == [
        ("kalshi", "dud")]
    assert selector.effective_source("kalshi", "dud") == "baseline"
    assert selector.effective_source("polymarket", "dud") == "learner"
