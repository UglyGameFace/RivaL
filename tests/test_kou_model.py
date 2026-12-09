"""Equivalence checks for the ported Kou reference implementation.

Adapted from the N1 historical pre-test's own test suite for the
same code (GBM limits, the analytic first-passage formula, and
calibration recovery on a synthetic Kou surface).
"""
from __future__ import annotations

import numpy as np
from scipy.stats import norm

from parlay_bot.perpetuals.kou_model import (
    barrier_touch_prob,
    bs_price,
    calibrate,
    kou_call_prices,
    kou_cdf_above,
    model_ivs,
)


def test_cdf_gbm_limit():
    sigma, tau = 0.6, 30 / 365
    x = np.array([-0.3, -0.1, 0.0, 0.1, 0.3])
    got = kou_cdf_above(x, tau, sigma, 0.0, 0.35, 25.0, 20.0)
    mu = -0.5 * sigma * sigma
    want = norm.cdf((mu * tau - x) / (sigma * np.sqrt(tau)))
    assert np.max(np.abs(got - want)) < 3e-3


def test_call_gbm_limit():
    sigma, tau = 0.55, 60 / 365
    k = np.array([-0.2, 0.0, 0.2])
    got = kou_call_prices(k, tau, sigma, 0.0, 0.35, 25.0, 20.0)
    want = np.array([bs_price(sigma, tau, kk, True) for kk in k])
    assert np.max(np.abs(got - want)) < 3e-3


def test_barrier_gbm_formula():
    sigma, tau = 0.6, 14 / 365
    b = 0.15
    mu = -0.5 * sigma * sigma
    got = barrier_touch_prob(b, tau, sigma, 0.0, 0.35, 25.0, 20.0,
                             upper=True, n_paths=40000, seed=7)
    want = norm.cdf((mu * tau - b) / (sigma * np.sqrt(tau))) + np.exp(
        2 * mu * b / sigma**2
    ) * norm.cdf((-b - mu * tau) / (sigma * np.sqrt(tau)))
    assert abs(got - want) < 0.01
    got_dn = barrier_touch_prob(-b, tau, sigma, 0.0, 0.35, 25.0, 20.0,
                                upper=False, n_paths=40000, seed=11)
    want_dn = norm.cdf((-mu * tau - b) / (sigma * np.sqrt(tau))) + np.exp(
        -2 * mu * b / sigma**2
    ) * norm.cdf((-b + mu * tau) / (sigma * np.sqrt(tau)))
    assert abs(got_dn - want_dn) < 0.01


def test_calibration_recovery():
    true = np.array([0.55, 6.0, 0.30, 18.0, 14.0])
    taus, ks, ic = [], [], []
    for tau_d in (7, 14, 30):
        tau = tau_d / 365
        for k in np.arange(-0.45, 0.46, 0.05):
            for is_call in (True, False):
                taus.append(tau)
                ks.append(k)
                ic.append(is_call)
    taus = np.array(taus)
    ks = np.array(ks)
    ic = np.array(ic)
    ivs = model_ivs(true, taus, ks, ic)
    ok = np.isfinite(ivs)
    params, rmse, _n = calibrate(taus[ok], ks[ok], ic[ok], ivs[ok])
    assert rmse < 0.01
    ivs2 = model_ivs(params, taus[ok], ks[ok], ic[ok])
    assert np.nanmax(np.abs(ivs2 - ivs[ok])) < 0.02
