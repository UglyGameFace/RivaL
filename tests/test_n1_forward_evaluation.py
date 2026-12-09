"""Tests for the N1 forward evaluator (frozen design, forward arm)."""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
from scipy.stats import norm

from parlay_bot.perpetuals import kou_model
from parlay_bot.perpetuals.n1_forward_evaluation import (
    _bridge_extremes,
    barrier_probability,
    build_observations,
    grade_n1_forward,
)

TRUE_PARAMS = np.array([0.55, 6.0, 0.30, 18.0, 14.0])
SNAP = datetime(2026, 12, 1, tzinfo=UTC)
S0 = 100000.0


def _surface_rows() -> list[dict]:
    rows = []
    for tau_d in (7, 14, 30):
        tau = tau_d / 365
        expiry = SNAP + timedelta(days=tau_d)
        ks = np.arange(-0.45, 0.46, 0.05)
        for k in ks:
            for is_call in (True, False):
                iv = kou_model.model_ivs(
                    TRUE_PARAMS, np.array([tau]), np.array([k]),
                    np.array([is_call]))[0]
                if not np.isfinite(iv):
                    continue
                rows.append({
                    "snapshot_at": SNAP, "currency": "BTC",
                    "instrument_name": "x", "expiry_at": expiry,
                    "strike": S0 * math.exp(float(k)),
                    "option_type": "call" if is_call else "put",
                    "mark_price": 0.01, "mark_iv": float(iv) * 100.0,
                    "underlying_price": S0,
                })
    return rows


def _market_row(cid, ctype, end, yes, fee=0.01, low=None, high=None):
    return {
        "snapshot_at": SNAP, "asset": "BTC", "contract_type": ctype,
        "condition_id": cid, "strike_low": low, "strike_high": high,
        "end_date": end, "yes_price": yes, "fee_rate": fee,
    }


def test_bridge_extremes_match_gbm_formula():
    sigma, tau = 0.6, 14 / 365
    b = 0.15
    mu = -0.5 * sigma * sigma
    extremes = _bridge_extremes(
        (sigma, 0.0, 0.35, 25.0, 20.0), tau, n_paths=20000)
    got = barrier_probability(extremes, b, tau, upper=True)
    want = norm.cdf((mu * tau - b) / (sigma * np.sqrt(tau))) + np.exp(
        2 * mu * b / sigma**2
    ) * norm.cdf((-b - mu * tau) / (sigma * np.sqrt(tau)))
    assert abs(got - want) < 0.012
    got_dn = barrier_probability(extremes, -b, tau, upper=False)
    want_dn = norm.cdf((-mu * tau - b) / (sigma * np.sqrt(tau))) + np.exp(
        -2 * mu * b / sigma**2
    ) * norm.cdf((-b + mu * tau) / (sigma * np.sqrt(tau)))
    assert abs(got_dn - want_dn) < 0.012


def test_bridge_extremes_agree_with_reference_mc():
    params = (0.55, 6.0, 0.30, 18.0, 14.0)
    tau = 2 / 365
    extremes = _bridge_extremes(params, tau, n_paths=20000)
    got = barrier_probability(extremes, 0.05, tau, upper=True)
    ref = kou_model.barrier_touch_prob(
        0.05, tau, *params, upper=True, n_paths=20000, seed=999, chunk=1000)
    assert abs(got - ref) < 0.02


def test_build_observations_end_to_end():
    surface = _surface_rows()
    end7 = SNAP + timedelta(days=7)
    implied_above = float(kou_model.kou_cdf_above(
        np.array([0.0]), 7 / 365, *TRUE_PARAMS)[0])
    cdf = kou_model.kou_cdf_above(
        np.array([math.log(0.9), math.log(1.1)]), 7 / 365, *TRUE_PARAMS)
    implied_range = float(cdf[0] - cdf[1])
    markets = [
        # Planted +10pp wedge: conditioned, cheap side is "no".
        _market_row("c-yes", "above", end7, implied_above + 0.10,
                    low=S0),
        # No recorded fee schedule: fails closed, excluded + counted.
        _market_row("c-nofee", "above", end7, 0.50, fee=None, low=S0),
        # Market agrees with the benchmark: not conditioned.
        _market_row("c-flat", "range", end7, implied_range, low=90000.0,
                    high=110000.0),
        # Barrier contract: gets a Monte Carlo probability.
        _market_row("c-reach", "reach", end7, 0.20, low=115000.0),
        # Unsettled: observed but not settled.
        _market_row("c-open", "above", end7, 0.50, low=S0),
        # Level parse failed at collection: skipped + counted.
        _market_row("c-nostrike", "above", end7, 0.50, low=None),
    ]
    outcomes = {"c-yes": True, "c-nofee": False, "c-flat": False,
                "c-reach": False}
    observations, exclusions, stats = build_observations(
        surface, markets, outcomes)
    by_id = {o["condition_id"]: o for o in observations}
    assert exclusions["fee_unavailable"] == 1
    assert "c-nofee" not in by_id
    assert exclusions["missing_fields"] == 1
    assert "c-nostrike" not in by_id
    assert stats["calibration_iv_rmse_mean"] < 0.02
    yes = by_id["c-yes"]
    assert yes["conditioned"] and yes["is_call"]
    assert yes["call_side"] == "no"
    assert abs(yes["wedge"] - 0.10) < 0.02
    assert abs(yes["fee"] - 0.01 * yes["market_price"]
               * (1 - yes["market_price"])) < 1e-12
    # Bought the no side at 1 - market, label is yes -> payoff 0.
    assert yes["call_net"] < 0
    assert not by_id["c-flat"]["conditioned"]
    reach = by_id["c-reach"]
    assert 0.0 < reach["implied_prob"] < 1.0
    assert not by_id["c-open"]["settled"]


def _fabricated(n_calls=200, *, d_ll=-0.01, d_br=-0.01, net=0.05):
    obs = []
    base = datetime(2026, 11, 20, tzinfo=UTC)
    for i in range(n_calls):
        ts = base + timedelta(days=(i * 40) // n_calls, hours=i % 24)
        obs.append({
            "snapshot_at": ts, "day": ts.date().isoformat(),
            "condition_id": f"c{i % 70}", "asset": "BTC",
            "contract_type": "above", "market_price": 0.4,
            "implied_prob": 0.5, "wedge": 0.1, "fee": 0.002,
            "conditioned": True, "is_call": True, "call_side": "no",
            "entry_price": 0.6, "settled": True, "label": 1,
            "d_logloss": d_ll, "d_brier": d_br, "call_net": net,
        })
    return obs


def test_grade_accrual_below_floors_reports_counts_only():
    report = grade_n1_forward(_fabricated(10), now=SNAP)
    assert report["status"] == "ACCRUAL"
    assert report["verdict"] is None
    assert "metrics" not in report
    assert report["floors"]["calls"]["have"] == 10


def test_grade_pass_when_all_legs_hold():
    report = grade_n1_forward(_fabricated(), now=SNAP)
    assert report["status"] == "EVALUATED"
    assert report["verdict"] == "PASS"
    assert all(report["legs"].values())


def test_grade_kill_when_brier_leg_fails():
    report = grade_n1_forward(_fabricated(d_br=0.001), now=SNAP)
    assert report["status"] == "EVALUATED"
    assert report["verdict"] == "KILL"
    assert not report["legs"]["dbrier_at_most_minus_0_005"]


def test_grade_borderline_brier_extends():
    report = grade_n1_forward(_fabricated(d_br=-0.0035), now=SNAP)
    assert report["status"] == "BORDERLINE_EXTENSION"
    assert report["verdict"] is None


def test_grade_unsettled_pipeline_counted_not_graded():
    obs = _fabricated(10)
    extra = dict(obs[0])
    extra["settled"] = False
    extra.pop("d_logloss"), extra.pop("d_brier"), extra.pop("call_net")
    report = grade_n1_forward(obs + [extra], now=SNAP)
    assert report["pipeline"]["unsettled_conditioned"] == 1
    assert report["floors"]["calls"]["have"] == 10
