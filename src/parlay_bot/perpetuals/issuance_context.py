"""Issuance context snapshot for shadow forecasts (perp gap fill A1-A6).

The friend's perp engine annotated every prediction it logged with a
feature snapshot -- exactly what its model computed at issuance -- so any
row could later be re-scored or segmented against the market state that
produced it. RivaL's shadow ledger recorded probabilities and provenance
hashes only: no volatility state, no swing state, no leg state, nothing
about the market at issuance. This module computes that snapshot
natively, from the same 5-minute candles the forward cycle already read.

Design rules (mirroring the Step 4.5 market capture):
- Pure function of candles that exist at issuance; causal by
  construction (trailing windows only).
- Every field degrades independently to None when the candle read is
  too short -- a partial snapshot is stored, never a fabricated one.
- Sigma is tracked as DATA. No sizing rule, stake, or bankroll quantity
  is computed anywhere in this module: RivaL is indicator-only.
- The DC leg tracker uses the same confirmation rule as volcal's
  ``dc_leg_series`` (theta = 1.0 sigma of trailing 288-bar log returns,
  leg ends on a closing-bar retrace reaching theta); it additionally
  reports leg direction, raw age in bars, and excursion in sigma, which
  volcal's feature triple does not carry.
"""

from __future__ import annotations

import math
from collections import deque
from itertools import pairwise

CONTEXT_VERSION = 1

_SIGMA_BARS = 288          # trailing window for the DC theta sigma (volcal rule)
_THETA_SIGMA = 1.0


def _close_of(candle) -> float:
    if isinstance(candle, dict):
        value = candle.get("close", candle.get("close_price"))
    else:
        value = getattr(candle, "close", None)
        if value is None:
            value = candle.close_price
    return float(value)


def _r6(value):
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), 6)


def _log_returns(closes: list[float]) -> list[float]:
    out = []
    for prev, cur in pairwise(closes):
        if prev > 0 and cur > 0:
            out.append(math.log(cur / prev))
        else:
            out.append(0.0)
    return out


def _pstdev(values) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(max(var, 0.0))


def dc_leg_state(closes: list[float]) -> dict | None:
    """Directional-change leg state at the final bar.

    Same state machine as volcal's dc_leg_series (single pass, causal
    trailing-288 sigma, closing-bar confirmation at theta = 1.0 sigma),
    extended with the leg's direction, its age in raw bars, and the
    excursion from leg start to the extreme in sigma units. Returns
    None when no leg has formed yet.
    """
    n = len(closes)
    if n < 3:
        return None
    window: deque[float] = deque()
    s = 0.0
    ss = 0.0
    direction = 0
    leg_start = 0
    extreme = closes[0]
    extreme_idx = 0
    confirmed = 0.0
    dist = 0.0
    sigma = 0.0
    for i in range(n):
        if i > 0:
            prev, cur = closes[i - 1], closes[i]
            lr = math.log(cur / prev) if prev > 0 and cur > 0 else 0.0
            window.append(lr)
            s += lr
            ss += lr * lr
            if len(window) > _SIGMA_BARS:
                old = window.popleft()
                s -= old
                ss -= old * old
        m = len(window)
        if m > 1:
            mean = s / m
            var = ss / m - mean * mean
            sigma = math.sqrt(max(var, 0.0))
        else:
            sigma = 0.0
        if i == 0:
            continue
        if direction == 0:
            if closes[i] > closes[i - 1]:
                direction = 1
            elif closes[i] < closes[i - 1]:
                direction = -1
            leg_start = i - 1
            extreme = closes[i]
            extreme_idx = i
            continue
        if ((direction == 1 and closes[i] > extreme)
                or (direction == -1 and closes[i] < extreme)):
            extreme = closes[i]
            extreme_idx = i
        if sigma > 1e-12 and extreme > 0 and closes[i] > 0:
            retrace = abs(math.log(closes[i] / extreme)) / sigma
        else:
            retrace = 0.0
        if retrace >= _THETA_SIGMA:
            confirmed = 1.0
            dist = min(retrace, 5.0)
            direction = -direction
            leg_start = extreme_idx
            extreme = closes[i]
            extreme_idx = i
        else:
            confirmed = 0.0
            dist = min(retrace, 5.0)
    if direction == 0:
        return None
    excursion = None
    if sigma > 1e-12 and closes[leg_start] > 0 and extreme > 0:
        excursion = abs(math.log(extreme / closes[leg_start])) / sigma
    return {
        "dir": direction,
        "age_bars": (n - 1) - leg_start,
        "excursion_sigma": _r6(excursion),
        "dist": _r6(dist),
        "confirmed": confirmed,
    }


def _zigzag_swings(closes: list[float], theta: float) -> list[tuple[float, int]]:
    """Completed swings as (signed log move, duration in bars).

    A swing completes when price retraces theta (in log terms) from the
    running extreme; the swing recorded is extreme-to-extreme.
    """
    swings: list[tuple[float, int]] = []
    if len(closes) < 3 or theta <= 0:
        return swings
    direction = 0
    start_idx = 0
    start_price = closes[0]
    extreme = closes[0]
    extreme_idx = 0
    hi = lo = closes[0]
    hi_idx = lo_idx = 0
    for i in range(1, len(closes)):
        price = closes[i]
        if direction == 0:
            if price > hi:
                hi, hi_idx = price, i
            if price < lo:
                lo, lo_idx = price, i
            up_hit = start_price > 0 and hi > 0 and math.log(hi / start_price) >= theta
            dn_hit = start_price > 0 and lo > 0 and math.log(start_price / lo) >= theta
            if up_hit and (not dn_hit or hi_idx <= lo_idx):
                direction = 1
                extreme, extreme_idx = hi, hi_idx
            elif dn_hit:
                direction = -1
                extreme, extreme_idx = lo, lo_idx
            continue
        if direction == 1:
            if price > extreme:
                extreme, extreme_idx = price, i
            elif extreme > 0 and price > 0 and math.log(extreme / price) >= theta:
                swings.append((math.log(extreme / start_price), extreme_idx - start_idx))
                direction = -1
                start_idx, start_price = extreme_idx, extreme
                extreme, extreme_idx = price, i
        else:
            if price < extreme:
                extreme, extreme_idx = price, i
            elif extreme > 0 and price > 0 and math.log(price / extreme) >= theta:
                swings.append((math.log(extreme / start_price), extreme_idx - start_idx))
                direction = 1
                start_idx, start_price = extreme_idx, extreme
                extreme, extreme_idx = price, i
    return swings


def _swing_block(closes: list[float]) -> dict | None:
    """Swing stats over the trailing 24h of 15-minute closes.

    Theta is half the hourly log-return sigma over the available read,
    the engines' threshold idea restated on RivaL's own bars.
    """
    if len(closes) < 300:
        return None
    hourly = closes[::12]
    hourly_lr = _log_returns(hourly)
    sigma_h = _pstdev(hourly_lr[-168:])
    if not sigma_h:
        return None
    theta = 0.5 * sigma_h
    closes15 = closes[-288:][::3]
    swings = _zigzag_swings(closes15, theta)
    if not swings:
        return {"avg_up": None, "avg_dn": None, "n": 0,
                "med_dur_min": None, "asym": None}
    ups = [move for move, _ in swings if move > 0]
    dns = [-move for move, _ in swings if move < 0]
    avg_up = sum(ups) / len(ups) if ups else 0.0
    avg_dn = sum(dns) / len(dns) if dns else 0.0
    durations = sorted(dur for _, dur in swings)
    mid = len(durations) // 2
    med_dur = (durations[mid] if len(durations) % 2
               else (durations[mid - 1] + durations[mid]) / 2)
    asym = None
    if avg_up + avg_dn > 0:
        asym = (avg_up - avg_dn) / (avg_up + avg_dn)
    return {
        "avg_up": _r6(avg_up),
        "avg_dn": _r6(avg_dn),
        "n": len(swings),
        "med_dur_min": _r6(med_dur * 15),
        "asym": _r6(asym),
    }


def _vol_rank_pct(closes: list[float]) -> float | None:
    """Percentile of the current 288-bar sigma within its own history."""
    lr = _log_returns(closes)
    if len(lr) < _SIGMA_BARS + 24:
        return None
    sigmas = []
    for end in range(_SIGMA_BARS, len(lr) + 1, 12):
        value = _pstdev(lr[end - _SIGMA_BARS:end])
        if value is not None:
            sigmas.append(value)
    if len(sigmas) < 4:
        return None
    current = sigmas[-1]
    rank = sum(1 for v in sigmas if v <= current) / len(sigmas)
    return _r6(rank)


def issuance_context(candles, *, horizon_minutes: int) -> dict:
    """Market-state snapshot at issuance from trailing 5-minute candles.

    ``candles`` is the stream's candle read ending at the reference bar
    (MarketCandle objects or dicts with close/close_price). Never
    raises on short reads: unavailable blocks are None per field.
    """
    closes = [_close_of(c) for c in candles]
    closes = [c for c in closes if c > 0]
    lr = _log_returns(closes)

    def sigma(bars: int):
        if len(lr) < bars:
            return None
        return _pstdev(lr[-bars:])

    sigma_288 = sigma(288)
    horizon_bars = max(1, int(horizon_minutes) // 5)
    sigma_horizon = (sigma_288 * math.sqrt(horizon_bars)
                     if sigma_288 is not None else None)

    def ret(bars: int):
        if len(closes) <= bars or closes[-bars - 1] <= 0:
            return None
        return math.log(closes[-1] / closes[-bars - 1])

    def trend_ph(bars: int, hours: float):
        value = ret(bars)
        return value / hours if value is not None else None

    ret_24h = ret(288)
    context = {
        "v": CONTEXT_VERSION,
        "vol": {
            "sigma_12": _r6(sigma(12)),
            "sigma_72": _r6(sigma(72)),
            "sigma_288": _r6(sigma_288),
            "sigma_horizon": _r6(sigma_horizon),
            "expected_move_pct": _r6(
                sigma_horizon * 100 if sigma_horizon is not None else None),
        },
        "returns": {
            "ret_24h": _r6(ret_24h),
            "ret_7d": _r6(ret(2016)),
        },
        "trend_ph": {
            "m15": _r6(trend_ph(3, 0.25)),
            "h1": _r6(trend_ph(12, 1.0)),
            "h4": _r6(trend_ph(48, 4.0)),
        },
        "swings": _swing_block(closes),
        "dc": dc_leg_state(closes),
        "regime": {
            "trend": (None if ret_24h is None
                      else "down" if ret_24h < 0 else "up"),
            "vol_rank_pct": _vol_rank_pct(closes),
        },
    }
    return context
