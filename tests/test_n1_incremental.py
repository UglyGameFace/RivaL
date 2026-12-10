"""Equivalence tests for the N1 incremental (checkpointed) evaluator.

The incremental path must reproduce the full pass exactly: same
observation records, same grading sample (bit-for-bit), same report.
Fixtures price three snapshot hours through both paths — including a
simulated interruption/resume between hours and a JSON round-trip of
every checkpoint record — and compare.
"""
from __future__ import annotations

import importlib.util
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from parlay_bot.perpetuals import kou_model
from parlay_bot.perpetuals.n1_forward_evaluation import (
    ObservationBuilder,
    attach_label_fields,
    build_observations,
    builder_checkpoint,
    fold_builder_state,
    grade_n1_forward,
    grade_sample,
    observation_record,
    sample_from_records,
    snapshot_digest,
    summarize_observations,
    surviving_prefix,
)

TRUE_PARAMS = np.array([0.55, 6.0, 0.30, 18.0, 14.0])
SNAP1 = datetime(2026, 12, 1, 0, tzinfo=UTC)
SNAP2 = datetime(2026, 12, 1, 1, tzinfo=UTC)
SNAP3 = datetime(2026, 12, 2, 0, tzinfo=UTC)
STAMPS = [SNAP1, SNAP2, SNAP3]
S0 = 100000.0
OUTCOMES = {"c-yes": True, "c-reach": False, "c-flat": False,
            "eth-1": True}


def _surface_rows(snap, currency, s0):
    rows = []
    for tau_d in (7, 14, 30):
        tau = tau_d / 365
        expiry = snap + timedelta(days=tau_d)
        for k in np.arange(-0.45, 0.46, 0.05):
            for is_call in (True, False):
                iv = kou_model.model_ivs(
                    TRUE_PARAMS, np.array([tau]), np.array([float(k)]),
                    np.array([is_call]))[0]
                if not np.isfinite(iv):
                    continue
                rows.append({
                    "snapshot_at": snap, "currency": currency,
                    "instrument_name": "x", "expiry_at": expiry,
                    "strike": s0 * math.exp(float(k)),
                    "option_type": "call" if is_call else "put",
                    "mark_price": 0.01, "mark_iv": float(iv) * 100.0,
                    "underlying_price": s0,
                })
    return rows


def _market(snap, asset, cid, ctype, end, yes, fee=0.01, low=None,
            high=None):
    return {
        "snapshot_at": snap, "asset": asset, "contract_type": ctype,
        "condition_id": cid, "strike_low": low, "strike_high": high,
        "end_date": end, "yes_price": yes, "fee_rate": fee,
    }


def _fixture():
    """Per-stamp (surface, markets) plus the flat batch lists."""
    per_stamp = {}
    end7_1 = SNAP1 + timedelta(days=7)
    implied_above = float(kou_model.kou_cdf_above(
        np.array([0.0]), 7 / 365, *TRUE_PARAMS)[0])
    cdf = kou_model.kou_cdf_above(
        np.array([math.log(0.9), math.log(1.1)]), 7 / 365, *TRUE_PARAMS)
    implied_range = float(cdf[0] - cdf[1])
    per_stamp[SNAP1] = (
        _surface_rows(SNAP1, "BTC", S0),
        [
            _market(SNAP1, "BTC", "c-yes", "above", end7_1,
                    implied_above + 0.10, low=S0),
            _market(SNAP1, "BTC", "c-nofee", "above", end7_1, 0.50,
                    fee=None, low=S0),
            _market(SNAP1, "BTC", "c-flat", "range", end7_1,
                    implied_range, low=90000.0, high=110000.0),
            _market(SNAP1, "BTC", "c-reach", "reach",
                    SNAP1 + timedelta(days=2), 0.20, low=115000.0),
            _market(SNAP1, "BTC", "c-open", "above", end7_1, 0.50,
                    low=S0),
            _market(SNAP1, "BTC", "c-nostrike", "above", end7_1, 0.50,
                    low=None),
        ])
    per_stamp[SNAP2] = (
        _surface_rows(SNAP2, "BTC", S0 * 1.001)
        + _surface_rows(SNAP2, "ETH", 3000.0),
        [
            # Same contract, same UTC day as SNAP1: thinned at grade.
            _market(SNAP2, "BTC", "c-yes", "above",
                    SNAP2 + timedelta(days=7), implied_above + 0.10,
                    low=S0 * 1.001),
            _market(SNAP2, "ETH", "eth-1", "above",
                    SNAP2 + timedelta(days=7), implied_above + 0.10,
                    low=3000.0),
        ])
    per_stamp[SNAP3] = (
        _surface_rows(SNAP3, "BTC", S0 * 0.999),
        [
            # Same contract, next UTC day: a second thinned call.
            _market(SNAP3, "BTC", "c-yes", "above",
                    SNAP3 + timedelta(days=7), implied_above + 0.10,
                    low=S0 * 0.999),
        ])
    surface = [r for s in STAMPS for r in per_stamp[s][0]]
    markets = [r for s in STAMPS for r in per_stamp[s][1]]
    return per_stamp, surface, markets


def _process(builder, per_stamp, stamps):
    """The CLI's per-stamp checkpoint loop, in-process."""
    records = []
    for stamp in stamps:
        surface, markets = per_stamp[stamp]
        rmse_before = len(builder.calib_rmse)
        observations = builder.add_snapshot(surface, markets)
        records.append({
            "snapshot_at": stamp.isoformat(),
            "n_market": len(markets),
            "n_surface": len(surface),
            "digest": snapshot_digest(markets, surface),
            "observations": [observation_record(o) for o in observations],
            "builder": builder_checkpoint(builder, rmse_before),
        })
    return records


def _json_roundtrip(records):
    return [json.loads(json.dumps(r, sort_keys=True)) for r in records]


def _folded_stats(records, outcomes):
    builder = ObservationBuilder(outcomes)
    builder.load_state(fold_builder_state(records))
    return dict(builder.exclusions), builder.stats()


def test_incremental_matches_full_pass():
    per_stamp, surface, markets = _fixture()
    observations, exclusions, stats = build_observations(
        surface, markets, OUTCOMES)
    report_full = grade_n1_forward(
        observations, now=SNAP1, exclusions=exclusions,
        calibration=stats)

    builder = ObservationBuilder(OUTCOMES)
    records = _json_roundtrip(_process(builder, per_stamp, STAMPS))
    # The persisted records are exactly the full pass's observations,
    # label-free, in emission order.
    assert [r for rec in records for r in rec["observations"]] == [
        observation_record(o) for o in observations]
    sample_incr = sample_from_records(records, OUTCOMES)
    assert sample_incr == summarize_observations(observations)
    excl_incr, stats_incr = _folded_stats(records, OUTCOMES)
    assert excl_incr == exclusions
    assert stats_incr == stats
    report_incr = grade_sample(
        sample_incr, now=SNAP1, exclusions=excl_incr,
        calibration=stats_incr)
    assert report_incr == report_full
    # The fixture really exercised thinning: c-yes is a settled call
    # at SNAP1 and SNAP2 (same UTC day) and again at SNAP3 (next
    # day), so exactly one of its call observations is thinned away.
    thinned = [o for o in observations
               if o["condition_id"] == "c-yes" and o["is_call"]]
    assert len(thinned) == 3
    kept = [c for c in sample_incr["calls"]]
    assert len(kept) == sum(
        1 for o in observations if o["is_call"] and o["settled"]) - 1


def test_resume_midway_matches_uninterrupted():
    per_stamp, _surface, _markets = _fixture()
    whole = _process(ObservationBuilder(OUTCOMES), per_stamp, STAMPS)

    first = ObservationBuilder(OUTCOMES)
    part = _json_roundtrip(_process(first, per_stamp, STAMPS[:2]))
    resumed = ObservationBuilder(OUTCOMES)
    resumed.load_state(fold_builder_state(part))
    rest = _process(resumed, per_stamp, STAMPS[2:])
    # The post-resume record (warm start folded from the checkpoint)
    # is identical to the uninterrupted run's, byte for byte.
    assert _json_roundtrip(rest) == _json_roundtrip(whole[2:])
    assert part == _json_roundtrip(whole[:2])


def test_records_do_not_depend_on_outcomes():
    per_stamp, surface, markets = _fixture()
    blind = _process(ObservationBuilder({}), per_stamp, STAMPS)
    sighted = _process(ObservationBuilder(OUTCOMES), per_stamp, STAMPS)
    assert _json_roundtrip(blind) == _json_roundtrip(sighted)
    # Finalizing blind-built records with the real outcomes gives
    # the full pass's sample: labels are a finalize-time input only.
    observations, _excl, _stats = build_observations(
        surface, markets, OUTCOMES)
    assert sample_from_records(_json_roundtrip(blind), OUTCOMES) == \
        summarize_observations(observations)


def test_verdict_path_identical_from_records():
    # A floors-met sample built two ways: directly, and through
    # label-free records + finalize. The legs (incl. the clustered
    # bootstrap CI) are deterministic functions of the sample.
    obs = []
    base = datetime(2026, 11, 20, tzinfo=UTC)
    for i in range(200):
        # Monotonic in i, as builder emission order always is.
        ts = base + timedelta(hours=i * 5)
        o = {
            "snapshot_at": ts, "day": ts.date().isoformat(),
            "condition_id": f"c{i % 70}", "asset": "BTC",
            "contract_type": "above", "market_price": 0.4,
            "implied_prob": 0.5, "wedge": 0.1, "fee": 0.002,
            "conditioned": True, "is_call": True, "call_side": "yes",
            "entry_price": 0.4,
        }
        # Self-consistent derived fields, via the one shared path:
        # d_logloss ~ -0.223, d_brier = -0.11, call_net = +0.598.
        obs.append(attach_label_fields(o, True))
    outcomes = {f"c{i}": True for i in range(70)}
    records = [{
        "snapshot_at": base.isoformat(), "n_market": 0, "n_surface": 0,
        "observations": [observation_record(o) for o in obs],
        "builder": {"exclusions": {}, "calibrations": 0,
                    "calibration_failures": 0, "calib_rmse_new": [],
                    "warm": {}},
    }]
    records = _json_roundtrip(records)
    sample_incr = sample_from_records(records, outcomes)
    assert sample_incr == summarize_observations(obs)
    report_incr = grade_sample(sample_incr, now=base)
    report_full = grade_n1_forward(obs, now=base)
    assert report_incr == report_full
    assert report_incr["verdict"] == "PASS"


def test_surviving_prefix_truncates_at_first_mismatch():
    records = [
        {"snapshot_at": "t1", "digest": "d1"},
        {"snapshot_at": "t2", "digest": "d2"},
        {"snapshot_at": "t3", "digest": "d3"},
    ]
    expected = [("t1", "d1"), ("t2", "d2"), ("t3", "d3")]
    assert surviving_prefix(records, expected) == 3
    rewritten = [("t1", "d1"), ("t2", "dX"), ("t3", "d3")]
    assert surviving_prefix(records, rewritten) == 1
    assert surviving_prefix(records, [("tX", "d1")]) == 0
    assert surviving_prefix([], expected) == 0


def test_snapshot_digest_catches_in_place_rewrite():
    markets = [{
        "snapshot_at": SNAP1, "asset": "BTC", "contract_type": "above",
        "condition_id": "c1", "strike_low": 100.0, "strike_high": None,
        "end_date": SNAP1, "yes_price": 0.5, "fee_rate": 0.01,
    }]
    surface = [{
        "snapshot_at": SNAP1, "currency": "BTC", "expiry_at": SNAP1,
        "strike": 100.0, "option_type": "call", "mark_price": 0.01,
        "mark_iv": 55.0, "underlying_price": 100.0,
    }]
    base = snapshot_digest(markets, surface)
    assert base == snapshot_digest(markets, surface)
    changed = [dict(markets[0], yes_price=0.51)]
    assert snapshot_digest(changed, surface) != base
    assert snapshot_digest(markets + markets, surface) != base


def test_checkpoint_loader_drops_partial_tail(tmp_path):
    tool_path = (Path(__file__).resolve().parents[1]
                 / "tools" / "evaluate_n1_forward.py")
    spec = importlib.util.spec_from_file_location("evaluate_n1", tool_path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    path = tmp_path / "checkpoints.jsonl"
    good = {"snapshot_at": "t1", "observations": []}
    with path.open("w") as handle:
        handle.write(json.dumps(good) + "\n")
        handle.write(json.dumps(good) + "\n")
        handle.write('{"snapshot_at": "t3", "observ')  # torn write
    records = tool._load_checkpoints(path)
    assert records == [good, good]
    assert tool._load_checkpoints(tmp_path / "absent.jsonl") == []
