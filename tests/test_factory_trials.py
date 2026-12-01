"""Factory trial ledger proof (FACTORY-SPEC step 2).

A fixture run of train_weekly_archive writes one trial row per fit,
including a deliberately failing family, and the outcomes summary
shows trials-to-date per method next to the winners.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from parlay_bot.research import factory_trials, gbm_training, training_outcomes, weekly_archive


def _frames():
    idx = pd.date_range("2026-01-01", periods=12, freq="5min", tz="UTC")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)
    return {"binance|BTC": (candles, candles)}


@pytest.mark.asyncio
async def test_weekly_run_records_one_trial_per_fit_including_failures(tmp_path, monkeypatch):
    def fit(module, frames, training, **kwargs):
        if module is gbm_training:
            raise RuntimeError("deliberate fit failure")
        return {"gates_passed": False, "gate_failures": ["fixture blocked"]}, None, "blocked"

    monkeypatch.setattr(weekly_archive, "_fit", fit)
    training = {"asset": "BTC", "horizon": 5,
                "trained_through": "2026-01-02T00:00:00+00:00",
                "provenance": {"provider_sha256_by_month": {"2026-01": "a" * 64}}}
    out = tmp_path / "models"
    result = await weekly_archive.train_weekly_archive(
        _frames(), training=training, census={}, out=out, publish=False)
    assert result == 1  # the failing family fails the run, peers still finish

    rows = factory_trials.read_trials(out / "factory-trials.jsonl")
    # One row per ordinary-family fit (the factory sweep adds its own
    # variant rows in the same ledger since step 4).
    ordinary = [r for r in rows if r["family"] in
                ("archive_v1", "gbm_v1", "volcal_v1", "xmarket_v1")]
    assert len(ordinary) == 4
    by_family = {r["family"]: r for r in ordinary}
    assert by_family["gbm_v1"]["outcome"] == "error"
    assert by_family["archive_v1"]["outcome"] == "blocked"
    assert all(r["asset"] == "BTC" and r["horizon_minutes"] == 5 for r in ordinary)

    summary = training_outcomes.summarize(out, asset="BTC")
    assert summary["factory_trials_total"] == len(rows)
    assert summary["factory_trials"]["gbm_v1"]["error"] == 1
    assert summary["factory_trials"]["archive_v1"]["blocked"] == 1


def test_trial_ledger_round_trip_and_import(tmp_path):
    path = tmp_path / "factory-trials.jsonl"
    factory_trials.record_trial(path, method_id="M3", family="factory_m3_btc_leads_alts_v1",
                                asset="ETH", horizon=15, run_id="r1", outcome="passed")
    factory_trials.record_trial(path, method_id="M3", family="factory_m3_btc_leads_alts_v1",
                                asset="ETH", horizon=15, run_id="r1", outcome="rejected",
                                gate_failures=["brier"])
    rows = factory_trials.read_trials(path)
    summary = factory_trials.trials_summary(rows)
    assert summary["M3"]["trials"] == 2 and summary["M3"]["passed"] == 1

    from parlay_bot.storage.hot import SQLiteHotStore

    store = SQLiteHotStore(tmp_path / "trials.sqlite")
    try:
        assert factory_trials.import_trials(store, rows) == 2
        assert factory_trials.import_trials(store, rows) == 0  # idempotent
    finally:
        store.close()


def test_trial_row_rejects_unknown_outcome(tmp_path):
    with pytest.raises(ValueError):
        factory_trials.record_trial(tmp_path / "t.jsonl", method_id="M3", family="f",
                                    asset="BTC", horizon=5, run_id="r", outcome="won")
    # The ledger file itself is plain JSONL, one row per line.
    path = tmp_path / "t2.jsonl"
    factory_trials.record_trial(path, method_id="M7", family="f7", asset="SOL",
                                horizon=60, run_id="r", outcome="blocked")
    assert json.loads(path.read_text().strip())["method_id"] == "M7"
