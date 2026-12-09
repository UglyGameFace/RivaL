"""Kou (2002) double-exponential jump-diffusion: calibration + probabilities.

Provenance: verbatim port of the N1 historical pre-test's reference
implementation (``kou.py``, written for the options-implied design of
2026-11-19 and exercised by its own test suite), moved into the repo
so the N1 forward evaluator (``n1_forward_evaluation``) runs the same
tested code the design's receipts specify -- the method of Fabi et
al., adopted verbatim. Only the module header and placement differ;
the numerics are the reference's own.

Risk-neutral log-price dynamics (r = 0, Deribit inverse convention):
  X_t = mu*t + sigma*W_t + sum_{i<=N_t} Y_i,  N ~ Poisson(lam),
  Y double-exponential: up w.p. p (rate eta1 > 1), down w.p. 1-p (rate eta2).
Martingale drift: mu = -sigma^2/2 - lam * zeta,
  zeta = p*eta1/(eta1-1) + (1-p)*eta2/(eta2+1) - 1.

Prices/CDF via the closed-form characteristic function; barrier
(first-passage) probabilities by Monte Carlo with a Brownian-bridge
crossing correction for the diffusion component within each step.
"""
from __future__ import annotations

import numpy as np
from scipy.optimize import least_squares

YEAR_US = 365.0 * 24 * 3600 * 1_000_000


# ---------------------------------------------------------------- CF / CDF
def kou_cf(u: np.ndarray, tau: float, sigma: float, lam: float, p: float,
           eta1: float, eta2: float) -> np.ndarray:
    """Characteristic function E[exp(i u X_tau)] of the log-return."""
    zeta = p * eta1 / (eta1 - 1.0) + (1.0 - p) * eta2 / (eta2 + 1.0) - 1.0
    mu = -0.5 * sigma * sigma - lam * zeta
    jump = lam * (
        p * eta1 / (eta1 - 1j * u) + (1.0 - p) * eta2 / (eta2 + 1j * u) - 1.0
    )
    psi = 1j * u * mu - 0.5 * sigma * sigma * u * u + jump
    return np.exp(tau * psi)


def kou_cdf_above(log_moneyness: np.ndarray, tau: float, sigma: float,
                  lam: float, p: float, eta1: float, eta2: float) -> np.ndarray:
    """P(X_tau >= x) for x = log(K/S0), via Gil-Pelaez inversion.

    P(X >= x) = 1/2 + (1/pi) * int_0^inf Re[ exp(-i u x) cf(u) / (i u) ] du
    (continuous distribution, so >= and > coincide).
    """
    x = np.atleast_1d(np.asarray(log_moneyness, dtype=float))
    if tau <= 0:
        return (x <= 0).astype(float)
    # Integration grid: short horizons need a wider u range. The u=0
    # endpoint uses the integrand's limit E[X_tau] - x (the naive grid
    # starting at u=du loses ~du*(E[X]-x)/pi of area — a ~1e-2 error).
    u_max = 400.0 if tau < 3.0 / 365.0 else 250.0
    du = 0.01
    u = np.arange(0.0, u_max + du, du)
    zeta = p * eta1 / (eta1 - 1.0) + (1.0 - p) * eta2 / (eta2 + 1.0) - 1.0
    mu = -0.5 * sigma * sigma - lam * zeta
    with np.errstate(divide="ignore", invalid="ignore"):
        cf = kou_cf(u, tau, sigma, lam, p, eta1, eta2)
        phase = np.exp(-1j * np.outer(x, u))  # (nx, nu)
        integ = np.real(phase * (cf / (1j * u))[None, :])
    integ[:, 0] = mu * tau - x
    area = np.trapezoid(integ, dx=du, axis=1)
    return np.clip(0.5 + area / np.pi, 0.0, 1.0)


# ------------------------------------------------------------------- FFT
def kou_call_prices(log_strikes: np.ndarray, tau: float, sigma: float,
                    lam: float, p: float, eta1: float, eta2: float,
                    alpha: float = 1.5) -> np.ndarray:
    """European call prices (in units of S0=1) via Carr-Madan, one expiry.

    Evaluated by direct quadrature on a fixed v-grid (deterministic,
    strike-vectorized) rather than an FFT grid, for exact strike placement.
    """
    k = np.atleast_1d(np.asarray(log_strikes, dtype=float))
    if tau <= 0:
        return np.maximum(1.0 - np.exp(k), 0.0)
    # The CF decays like exp(-0.5 sigma^2 tau v^2): short horizons need a
    # proportionally wider v range. Keep ~5000 grid points throughout.
    v_max = 250.0 if tau >= 0.0027 else 250.0 * np.sqrt(0.0027 / tau)
    v_max = min(v_max, 4000.0)
    dv = v_max / 5000.0
    v = np.arange(0.0, v_max + dv, dv)
    cf_shift = kou_cf(v - (alpha + 1.0) * 1j, tau, sigma, lam, p, eta1, eta2)
    denom = alpha * alpha + alpha - v * v + 1j * (2.0 * alpha + 1.0) * v
    psi = cf_shift / denom
    integ = np.real(np.exp(-1j * np.outer(k, v)) * psi[None, :])
    # v=0 endpoint: psi(0) = E[exp((alpha+1) X_tau)] / (alpha^2 + alpha), real.
    integ[:, 0] = float(np.real(cf_shift[0])) / (alpha * alpha + alpha)
    area = np.trapezoid(integ, dx=dv, axis=1)
    return np.exp(-alpha * k) * area / np.pi


def bs_price(sigma: float, tau: float, log_strike: float, is_call: bool) -> float:
    from scipy.stats import norm

    if tau <= 0 or sigma <= 0:
        fwd = 1.0
        return max(fwd - np.exp(log_strike), 0.0) if is_call else max(np.exp(log_strike) - fwd, 0.0)
    d1 = (-log_strike + 0.5 * sigma * sigma * tau) / (sigma * np.sqrt(tau))
    d2 = d1 - sigma * np.sqrt(tau)
    if is_call:
        return float(norm.cdf(d1) - np.exp(log_strike) * norm.cdf(d2))
    return float(np.exp(log_strike) * norm.cdf(-d2) - norm.cdf(-d1))


def bs_iv(price: float, tau: float, log_strike: float, is_call: bool) -> float:
    """Scalar BS IV inversion (bisection, robust)."""
    intrinsic = max(1.0 - np.exp(log_strike), 0.0) if is_call else max(np.exp(log_strike) - 1.0, 0.0)
    if price <= intrinsic + 1e-12 or tau <= 0:
        return np.nan
    lo, hi = 1e-4, 4.0
    if bs_price(hi, tau, log_strike, is_call) < price:
        return np.nan
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if bs_price(mid, tau, log_strike, is_call) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def bs_prices_vec(sigma: np.ndarray, tau: float, log_strike: np.ndarray,
                  is_call: np.ndarray) -> np.ndarray:
    from scipy.stats import norm

    sig = np.asarray(sigma, dtype=float)
    k = np.asarray(log_strike, dtype=float)
    ek = np.exp(k)
    sq = sig * np.sqrt(tau)
    d1 = (-k + 0.5 * sig * sig * tau) / sq
    d2 = d1 - sq
    call = norm.cdf(d1) - ek * norm.cdf(d2)
    put = ek * norm.cdf(-d2) - norm.cdf(-d1)
    return np.where(is_call, call, put)


def bs_iv_vec(prices: np.ndarray, tau: float, log_strikes: np.ndarray,
              is_call: np.ndarray) -> np.ndarray:
    """Vectorized BS IV inversion by bisection on arrays (robust)."""
    prices = np.asarray(prices, dtype=float)
    k = np.asarray(log_strikes, dtype=float)
    ek = np.exp(k)
    intrinsic = np.where(is_call, np.maximum(1.0 - ek, 0.0), np.maximum(ek - 1.0, 0.0))
    valid = (prices > intrinsic + 1e-12) & (tau > 0)
    lo = np.full(len(prices), 1e-4)
    hi = np.full(len(prices), 4.0)
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        pm = bs_prices_vec(mid, tau, k, is_call)
        too_low = pm < prices
        lo = np.where(too_low, mid, lo)
        hi = np.where(too_low, hi, mid)
    out = 0.5 * (lo + hi)
    return np.where(valid, out, np.nan)


# ------------------------------------------------------------- calibration
def model_ivs(params: np.ndarray, taus: np.ndarray, log_strikes: np.ndarray,
              is_call: np.ndarray) -> np.ndarray:
    sigma, lam, p, eta1, eta2 = params
    out = np.full(len(taus), np.nan)
    for tau in np.unique(taus):
        m = taus == tau
        idx = np.where(m)[0]
        calls = kou_call_prices(log_strikes[m], tau, sigma, lam, p, eta1, eta2)
        prices = np.where(
            is_call[idx], calls, calls - (1.0 - np.exp(log_strikes[idx]))
        )
        out[idx] = bs_iv_vec(prices, float(tau), log_strikes[idx], is_call[idx])
    return out


def calibrate(taus: np.ndarray, log_strikes: np.ndarray, is_call: np.ndarray,
              mark_ivs: np.ndarray, x0: np.ndarray | None = None,
              min_options: int = 30):
    """Fit Kou params to one surface snapshot in IV space.

    Returns (params, iv_rmse, n_used). Raises on hard failure.
    """
    m = np.isfinite(mark_ivs) & (mark_ivs > 0.01) & (mark_ivs < 3.0) & (taus > 0)
    taus, log_strikes, is_call, mark_ivs = taus[m], log_strikes[m], is_call[m], mark_ivs[m]
    n = len(taus)
    if n < min_options:
        raise ValueError(f"too few usable options: {n}")
    if x0 is None:
        atm = mark_ivs[np.argsort(np.abs(log_strikes))[: max(10, n // 10)]]
        s0 = float(np.median(atm)) if len(atm) else 0.6
        x0 = np.array([s0, 3.0, 0.35, 25.0, 20.0])
    bounds_lo = np.array([0.02, 0.0, 0.01, 1.05, 0.05])
    bounds_hi = np.array([3.0, 60.0, 0.99, 300.0, 300.0])
    x0 = np.clip(x0, bounds_lo + 1e-9, bounds_hi - 1e-9)

    def resid(params: np.ndarray) -> np.ndarray:
        ivs = model_ivs(params, taus, log_strikes, is_call)
        r = ivs - mark_ivs
        return np.where(np.isfinite(r), r, 0.5)

    res = least_squares(resid, x0, bounds=(bounds_lo, bounds_hi),
                        method="trf", max_nfev=60, xtol=1e-6, ftol=1e-6)
    ivs = model_ivs(res.x, taus, log_strikes, is_call)
    ok = np.isfinite(ivs)
    rmse = float(np.sqrt(np.mean((ivs[ok] - mark_ivs[ok]) ** 2))) if ok.any() else np.inf
    return res.x, rmse, int(ok.sum())


# ---------------------------------------------------------------- barrier
def barrier_touch_prob(log_barrier: float, tau_years: float, sigma: float,
                       lam: float, p: float, eta1: float, eta2: float,
                       upper: bool, n_paths: int = 20000, seed: int = 12345,
                       chunk: int = 4000) -> float:
    """Risk-neutral P(touch barrier within tau) under calibrated Kou.

    5-minute steps (tau <= 16d) else 10-minute steps; step-end monitoring
    plus Brownian-bridge crossing correction for the diffusion part.
    """
    if tau_years <= 0:
        return 0.0
    days = tau_years * 365.0
    step_min = 5.0 if days <= 16.0 else 10.0
    n_steps = max(1, int(np.ceil(days * 24 * 60 / step_min)))
    dt = tau_years / n_steps
    zeta = p * eta1 / (eta1 - 1.0) + (1.0 - p) * eta2 / (eta2 + 1.0) - 1.0
    mu = -0.5 * sigma * sigma - lam * zeta
    rng = np.random.default_rng(seed)
    b = log_barrier
    touched_total = 0
    done = 0
    while done < n_paths:
        m = min(chunk, n_paths - done)
        z = rng.standard_normal((m, n_steps), dtype=np.float64)
        x = z * (sigma * np.sqrt(dt)) + mu * dt
        # jumps: at most one per step (lam*dt << 1), double-exponential size
        pj = lam * dt
        if pj > 0:
            u = rng.random((m, n_steps))
            hit = u < pj
            if hit.any():
                up = rng.random((m, n_steps)) < p
                mag_up = rng.exponential(1.0 / eta1, (m, n_steps))
                mag_dn = rng.exponential(1.0 / eta2, (m, n_steps))
                jump = np.where(up, mag_up, -mag_dn)
                x = x + np.where(hit, jump, 0.0)
        path = np.cumsum(x, axis=1)
        if upper:
            step_hit = (path >= b).any(axis=1)
        else:
            step_hit = (path <= b).any(axis=1)
        # Brownian bridge correction on steps not already counted as hit
        prev = np.concatenate([np.zeros((m, 1)), path[:, :-1]], axis=1)
        if upper:
            gap0 = b - prev
            gap1 = b - path
        else:
            gap0 = prev - b
            gap1 = path - b
        with np.errstate(over="ignore", invalid="ignore"):
            pcross = np.exp(-2.0 * gap0 * gap1 / (sigma * sigma * dt))
        pcross = np.where((gap0 > 0) & (gap1 > 0), pcross, 0.0)
        bridge_hit = (rng.random((m, n_steps)) < pcross).any(axis=1)
        touched_total += int((step_hit | bridge_hit).sum())
        done += m
    return touched_total / n_paths
