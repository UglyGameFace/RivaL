"""Archive feature contract v3 (perp gap fill, feature gaps).

A strict superset of the v2 contract (``archive_features_v2.py``): the
47 v2 features first, in v2 order, then fifteen new groups carrying the
indicator families the operator's friend's perp engines computed that
RivaL's contract lacked -- swing structure, trend slopes, volatility
state beyond compression, directional-change leg state (current and
previous leg), return distribution moments, autocorrelation, path
efficiency, range position/volume, and the Bollinger/CCI/ADX/KAMA/
Keltner/DPO extensions of the classic indicator set.

Definitions are stated once here and implemented twice (``frame_features``
pandas twin, ``live_vector`` pure-python twin) from the same formulas;
the twin-equality test pins them together. All statistics are trailing
and causal; population (ddof=0) moments throughout; return-like values
are log returns x100 unless a feature says otherwise. Missing groups
are NaN with a 0 availability flag, never imputed (the v1 discipline).

Notes on individual choices:
- Swing stats sample closes every 3rd bar (15-minute spacing) over the
  trailing 288 bars; the zigzag threshold is half the hourly-scaled
  288-bar sigma (0.5 * sigma_288 * sqrt(12)).
- DC leg state uses the volcal confirmation rule (theta = 1.0 sigma of
  trailing 288-bar log returns, closing-bar confirmation), the same
  rule the issuance-context snapshot records.
- ADX is Wilder-smoothed DX (period 14) seeded at the first valid DX;
  charting packages differ only in warmup seeding.
- KAMA uses Kaufman's published constants (ER window 10, fast 2,
  slow 30) and a 48-bar gap window.
- Keltner %B uses a 48-bar EMA midline and 2x the 48-bar ATR, matching
  the contract's window family rather than the textbook 20.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from itertools import pairwise

from parlay_bot.research import archive_features_v2 as v2

FEATURE_CONTRACT = "archive-candle-premium-calendar-v3"
FAMILY = "archive_v3"

NEW_FEATURES = (
    # swing
    "swing_avg_up", "swing_avg_dn", "swing_asym", "swing_count_24h",
    "swing_med_dur_h",
    # trend_slope
    "slope_48", "slope_288", "slope_r2_48",
    # vol_state
    "vol_rank_288", "vov_288", "vol_term_ratio", "parkinson_288",
    "gk_288", "jump_share_288", "ret_skew_288",
    # dc_state
    "dc_dir", "dc_age_log", "dc_dist_feat", "dc_excursion_feat",
    # dc_prev
    "dc_prev_dir", "dc_prev_age_log", "dc_prev_excursion",
    "dc_since_confirm_log", "dc_confirms_288",
    # dist_moments
    "ret_kurt_288", "ret_q05_288", "ret_q95_288", "vr_288",
    # autocorr
    "ac1_288", "ac12_288",
    # efficiency
    "er_48", "er_288",
    # range_pos
    "pos_range_96", "dist_hi_288", "dist_lo_288", "range_width_288",
    # range_vol
    "atr_pct_48", "hl_mean_288", "up_range_share_48",
    # boll_ext
    "boll_pctb_48", "boll_bw_48", "boll_pctb_288", "boll_bw_288",
    # cci
    "cci_48", "cci_288",
    # adx
    "adx_14", "di_diff_14",
    # illiq
    "amihud_288", "roll_288", "vol_cv_288",
    # osc_ext
    "kama_gap_48", "kelt_pctb_48", "dpo_48",
)
FEATURES = v2.FEATURES + NEW_FEATURES
assert len(FEATURES) == len(v2.FEATURES) + 53

NEW_GROUPS = {
    "swing": tuple(range(47, 52)),
    "trend_slope": tuple(range(52, 55)),
    "vol_state": tuple(range(55, 62)),
    "dc_state": tuple(range(62, 66)),
    "dc_prev": tuple(range(66, 71)),
    "dist_moments": tuple(range(71, 75)),
    "autocorr": tuple(range(75, 77)),
    "efficiency": tuple(range(77, 79)),
    "range_pos": tuple(range(79, 83)),
    "range_vol": tuple(range(83, 86)),
    "boll_ext": tuple(range(86, 90)),
    "cci": tuple(range(90, 92)),
    "adx": tuple(range(92, 94)),
    "illiq": tuple(range(94, 97)),
    "osc_ext": tuple(range(97, 100)),
}
GROUPS = {**v2.GROUPS, **NEW_GROUPS}
FLAG_NAMES = v2.FLAG_NAMES + tuple(NEW_GROUPS)

FEATURE_DIGEST = hashlib.sha256(
    json.dumps([FEATURE_CONTRACT, *FEATURES], separators=(",", ":")).encode()
).hexdigest()

_SIGMA_BARS = 288


def _pstdev(values) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(max(var, 0.0))


def _log_returns(closes: list[float]) -> list[float]:
    """Log returns aligned to bars: index i is the return INTO bar i
    (index 0 is 0.0 and must be excluded by window discipline)."""
    out = [0.0]
    for prev, cur in pairwise(closes):
        out.append(math.log(cur / prev) if prev > 0 and cur > 0 else 0.0)
    return out


def _zigzag(closes: list[float], theta: float) -> list[tuple[float, int]]:
    """Completed swings as (signed log move, duration in sampled bars)."""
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
            up_hit = start_price > 0 and math.log(hi / start_price) >= theta
            dn_hit = start_price > 0 and math.log(start_price / lo) >= theta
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


def _swing_stats(closes: list[float], sigma_288: float | None):
    """(avg_up, avg_dn, asym, count, med_dur_h) over the trailing 288
    bars at 3-bar sampling; Nones where undefined."""
    nan = math.nan
    if sigma_288 is None or len(closes) < 289:
        return nan, nan, nan, nan, nan
    theta = 0.5 * sigma_288 * math.sqrt(12)
    sampled = closes[-288:][::3]
    swings = _zigzag(sampled, theta)
    if not swings:
        return nan, nan, nan, 0.0, nan
    ups = [m for m, _ in swings if m > 0]
    dns = [-m for m, _ in swings if m < 0]
    avg_up = sum(ups) / len(ups) if ups else None
    avg_dn = sum(dns) / len(dns) if dns else None
    asym = nan
    if avg_up is not None or avg_dn is not None:
        up = avg_up or 0.0
        dn = avg_dn or 0.0
        if up + dn > 0:
            asym = (up - dn) / (up + dn)
    durations = sorted(d for _, d in swings)
    mid = len(durations) // 2
    med = durations[mid] if len(durations) % 2 else (
        durations[mid - 1] + durations[mid]) / 2
    return (
        avg_up * 100 if avg_up is not None else nan,
        avg_dn * 100 if avg_dn is not None else nan,
        asym,
        float(len(swings)),
        med * 0.25,
    )


def _dc_series(closes: list[float]):
    """Per-bar DC leg state under the volcal confirmation rule.

    Returns dict of per-bar lists: dir, age_log, dist, excursion,
    prev_dir, prev_age_log, prev_excursion, since_confirm_log,
    confirms_288. NaN where a leg/previous leg has not formed.
    """
    n = len(closes)
    nan = math.nan
    out = {name: [nan] * n for name in (
        "dir", "age_log", "dist", "excursion", "prev_dir", "prev_age_log",
        "prev_excursion", "since_confirm_log", "confirms_288")}
    lr = _log_returns(closes)
    window: deque[float] = deque()
    s = ss = 0.0
    direction = 0
    leg_start = 0
    extreme = closes[0] if n else 0.0
    extreme_idx = 0
    prev = None  # (dir, age_bars, excursion) of the last completed leg
    last_confirm = None
    confirm_bars: deque[int] = deque()
    for i in range(n):
        if i > 0:
            window.append(lr[i])
            s += lr[i]
            ss += lr[i] * lr[i]
            if len(window) > _SIGMA_BARS:
                old = window.popleft()
                s -= old
                ss -= old * old
        m = len(window)
        sigma = 0.0
        if m > 1:
            mean = s / m
            sigma = math.sqrt(max(ss / m - mean * mean, 0.0))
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
        retrace = 0.0
        if sigma > 1e-12 and extreme > 0 and closes[i] > 0:
            retrace = abs(math.log(closes[i] / extreme)) / sigma
        if retrace >= 1.0:
            excursion_done = None
            if sigma > 1e-12 and closes[leg_start] > 0 and extreme > 0:
                excursion_done = abs(math.log(extreme / closes[leg_start])) / sigma
            prev = (direction, extreme_idx - leg_start, excursion_done)
            last_confirm = i
            confirm_bars.append(i)
            direction = -direction
            leg_start = extreme_idx
            extreme = closes[i]
            extreme_idx = i
            dist = min(retrace, 5.0)
        else:
            dist = min(retrace, 5.0)
        while confirm_bars and confirm_bars[0] <= i - 288:
            confirm_bars.popleft()
        out["dir"][i] = float(direction)
        out["age_log"][i] = math.log1p(i - leg_start)
        out["dist"][i] = dist
        if sigma > 1e-12 and closes[leg_start] > 0 and extreme > 0:
            out["excursion"][i] = min(
                abs(math.log(extreme / closes[leg_start])) / sigma, 10.0)
        out["confirms_288"][i] = float(len(confirm_bars))
        if prev is not None:
            out["prev_dir"][i] = float(prev[0])
            out["prev_age_log"][i] = math.log1p(prev[1])
            if prev[2] is not None:
                out["prev_excursion"][i] = min(prev[2], 10.0)
            out["since_confirm_log"][i] = math.log1p(i - last_confirm)
    return out


def _adx_series(highs, lows, closes, period: int = 14):
    """Wilder ADX and +DI/-DI difference per bar (NaN during warmup)."""
    n = len(closes)
    nan = math.nan
    adx = [nan] * n
    di_diff = [nan] * n
    if n < 3:
        return adx, di_diff
    tr = [0.0] * n
    pdm = [0.0] * n
    ndm = [0.0] * n
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm[i] = up if up > dn and up > 0 else 0.0
        ndm[i] = dn if dn > up and dn > 0 else 0.0
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]))
    s_tr = s_p = s_n = 0.0
    dx_sum = 0.0
    dx_count = 0
    adx_val = None
    for i in range(1, n):
        if i <= period:
            s_tr += tr[i]
            s_p += pdm[i]
            s_n += ndm[i]
            if i < period:
                continue
        else:
            s_tr = s_tr - s_tr / period + tr[i]
            s_p = s_p - s_p / period + pdm[i]
            s_n = s_n - s_n / period + ndm[i]
        if s_tr <= 0:
            continue
        p_di = 100 * s_p / s_tr
        n_di = 100 * s_n / s_tr
        di_diff[i] = (p_di - n_di) / 100
        denom = p_di + n_di
        if denom <= 0:
            continue
        dx = 100 * abs(p_di - n_di) / denom
        if adx_val is None:
            dx_sum += dx
            dx_count += 1
            if dx_count == period:
                adx_val = dx_sum / period
                adx[i] = adx_val
        else:
            adx_val = (adx_val * (period - 1) + dx) / period
            adx[i] = adx_val
    return adx, di_diff


def _kama_series(closes, er_window: int = 10):
    """Kaufman adaptive moving average per bar (NaN during warmup)."""
    n = len(closes)
    nan = math.nan
    kama = [nan] * n
    if n <= er_window:
        return kama
    fast = 2 / (2 + 1)
    slow = 2 / (30 + 1)
    prev = None
    for i in range(er_window, n):
        change = abs(closes[i] - closes[i - er_window])
        vol = sum(abs(closes[j] - closes[j - 1])
                  for j in range(i - er_window + 1, i + 1))
        er = change / vol if vol > 0 else 0.0
        sc = (er * (fast - slow) + slow) ** 2
        prev = closes[i] if prev is None else prev + sc * (closes[i] - prev)
        kama[i] = prev
    return kama


def _ema_series(values, span: int):
    alpha = 2 / (span + 1)
    out = []
    prev = None
    for value in values:
        prev = value if prev is None else prev + alpha * (value - prev)
        out.append(prev)
    return out


def _dict_first(candle, *keys):
    for key in keys:
        if candle.get(key) is not None:
            return candle[key]
    return None


def _ohlcv(candles):
    """(opens, highs, lows, closes, volumes) lists from dict/object rows."""
    opens, highs, lows, closes, volumes = [], [], [], [], []
    for candle in candles:
        if isinstance(candle, dict):
            opens.append(float(_dict_first(candle, "open", "open_price")))
            highs.append(float(_dict_first(candle, "high", "high_price")))
            lows.append(float(_dict_first(candle, "low", "low_price")))
            closes.append(float(_dict_first(candle, "close", "close_price")))
            vol = _dict_first(candle, "volume", "volume_base")
            volumes.append(float(vol) if vol is not None else math.nan)
        else:
            opens.append(float(getattr(candle, "open", None) or candle.open_price))
            highs.append(float(getattr(candle, "high", None) or candle.high_price))
            lows.append(float(getattr(candle, "low", None) or candle.low_price))
            closes.append(float(getattr(candle, "close", None) or candle.close_price))
            volumes.append(float(getattr(candle, "volume_base", math.nan)))
    return opens, highs, lows, closes, volumes


def frame_features(k, btc=None, asset: str = "BTC", contexts=None,
                   market=None, venues=None):
    """pandas twin of ``live_vector`` over a whole history (v3).

    Same inputs as v2's frame_features; the v3 groups need only the
    candle frame itself (open/high/low/close/volume).
    """
    import numpy as np
    import pandas as pd

    f = v2.frame_features(k, btc, asset, contexts=contexts, market=market,
                          venues=venues).copy()
    o = k["open"].astype(float)
    h = k["high"].astype(float)
    lo = k["low"].astype(float)
    c = k["close"].astype(float)
    vol = k["volume"].astype(float)
    closes = c.to_numpy()
    n = len(closes)
    lr = pd.Series(np.log(c / c.shift(1)).to_numpy(), index=k.index)
    lr.iloc[0] = np.nan

    def roll(series, window):
        return series.rolling(window, min_periods=window)

    # swing (per-row zigzag over the trailing window)
    sig288_s = roll(lr, 288).std(ddof=0)
    swing_rows = [
        _swing_stats(closes[max(0, t - 288):t + 1],
                     None if not np.isfinite(sig288_s.iloc[t])
                     else float(sig288_s.iloc[t]))
        for t in range(n)
    ]
    for j, name in enumerate(("swing_avg_up", "swing_avg_dn", "swing_asym",
                              "swing_count_24h", "swing_med_dur_h")):
        f[name] = [row[j] for row in swing_rows]

    # trend_slope (OLS of log close on local bar index)
    y = np.log(c)
    idx = pd.Series(np.arange(n, dtype=float), index=k.index)
    for window, name in ((48, "slope_48"), (288, "slope_288")):
        sy = roll(y, window).sum()
        sxy = roll(y * idx, window).sum() - (idx - window + 1) * sy
        sx = window * (window - 1) / 2
        sxx = (window - 1) * window * (2 * window - 1) / 6
        slope = (window * sxy - sx * sy) / (window * sxx - sx * sx)
        f[name] = slope * 12 * 100
    sy = roll(y, 48).sum()
    sxy = roll(y * idx, 48).sum() - (idx - 48 + 1) * sy
    syy = roll(y * y, 48).sum()
    sx = 48 * 47 / 2
    sxx = 47 * 48 * 95 / 6
    num = 48 * sxy - sx * sy
    den = (48 * sxx - sx * sx) * (48 * syy - sy * sy)
    f["slope_r2_48"] = (num * num / den).where(den > 0)

    # vol_state
    sig12 = roll(lr, 12).std(ddof=0)
    sig72 = roll(lr, 72).std(ddof=0)
    sig288 = sig288_s
    sig_arr = sig288.to_numpy()
    rank = np.full(n, np.nan)
    for t in range(287, n):
        window_vals = sig_arr[t - 287:t + 1]
        if np.all(np.isfinite(window_vals)):
            rank[t] = float(np.mean(window_vals <= sig_arr[t]))
    f["vol_rank_288"] = rank
    f["vov_288"] = roll(sig72, 288).std(ddof=0) / roll(sig72, 288).mean()
    f["vol_term_ratio"] = np.log(sig12 / sig288).clip(-2, 2)
    hl_log = np.log(h / lo)
    f["parkinson_288"] = np.sqrt(
        roll(hl_log * hl_log, 288).mean() / (4 * math.log(2))) * 100
    gk_bar = 0.5 * hl_log ** 2 - (2 * math.log(2) - 1) * np.log(c / o) ** 2
    f["gk_288"] = np.sqrt(roll(gk_bar, 288).mean().clip(lower=0)) * 100
    r2 = lr * lr
    big = r2.where(lr.abs() > 3 * sig288, 0.0)
    f["jump_share_288"] = (roll(big, 288).sum() / roll(r2, 288).sum()).where(
        roll(r2, 288).sum() > 0)
    s1 = roll(lr, 288).sum()
    s2 = roll(r2, 288).sum()
    s3 = roll(lr ** 3, 288).sum()
    s4 = roll(lr ** 4, 288).sum()
    mu = s1 / 288
    m2 = s2 / 288 - mu ** 2
    m3 = s3 / 288 - 3 * mu * s2 / 288 + 2 * mu ** 3
    f["ret_skew_288"] = (m3 / m2 ** 1.5).where(m2 > 0)

    # dc_state / dc_prev (shared streaming pass)
    dc = _dc_series([float(x) for x in closes])
    f["dc_dir"] = dc["dir"]
    f["dc_age_log"] = dc["age_log"]
    f["dc_dist_feat"] = dc["dist"]
    f["dc_excursion_feat"] = dc["excursion"]
    f["dc_prev_dir"] = dc["prev_dir"]
    f["dc_prev_age_log"] = dc["prev_age_log"]
    f["dc_prev_excursion"] = dc["prev_excursion"]
    f["dc_since_confirm_log"] = dc["since_confirm_log"]
    f["dc_confirms_288"] = dc["confirms_288"]

    # dist_moments
    m4 = s4 / 288 - 4 * mu * s3 / 288 + 6 * mu ** 2 * s2 / 288 - 3 * mu ** 4
    f["ret_kurt_288"] = (m4 / m2 ** 2 - 3).where(m2 > 0)
    f["ret_q05_288"] = roll(lr, 288).quantile(0.05) * 100
    f["ret_q95_288"] = roll(lr, 288).quantile(0.95) * 100
    r12 = roll(lr, 12).sum()
    var_r12 = roll(r12 * r12, 288).mean() - roll(r12, 288).mean() ** 2
    f["vr_288"] = (var_r12 / (12 * m2)).where(m2 > 0)

    # autocorr (pairs within the trailing 288 returns)
    for lag, name in ((1, "ac1_288"), (12, "ac12_288")):
        w = 288 - lag
        xs = roll(lr, w).sum()
        ys = roll(lr.shift(lag), w).sum()
        xxs = roll(lr * lr, w).sum()
        yys = roll(lr.shift(lag) ** 2, w).sum()
        xys = roll(lr * lr.shift(lag), w).sum()
        den = (w * xxs - xs ** 2) * (w * yys - ys ** 2)
        f[name] = ((w * xys - xs * ys) / np.sqrt(den.clip(lower=0))).where(den > 0)

    # efficiency
    absret = lr.abs()
    for window, name in ((48, "er_48"), (288, "er_288")):
        move = (np.log(c) - np.log(c.shift(window))).abs()
        f[name] = (move / roll(absret, window).sum()).where(
            roll(absret, window).sum() > 0)

    # range_pos
    max_h96 = roll(h, 96).max()
    min_l96 = roll(lo, 96).min()
    f["pos_range_96"] = ((c - min_l96) / (max_h96 - min_l96)).where(
        max_h96 > min_l96)
    max_h288 = roll(h, 288).max()
    min_l288 = roll(lo, 288).min()
    f["dist_hi_288"] = np.log(c / max_h288) * 100
    f["dist_lo_288"] = np.log(c / min_l288) * 100
    f["range_width_288"] = np.log(max_h288 / min_l288) * 100

    # range_vol (TR at bar 0 is high-low by definition in both twins)
    prev_c = c.shift(1)
    tr = pd.concat([(h - lo), (h - prev_c).abs(), (lo - prev_c).abs()],
                   axis=1).max(axis=1)
    tr.iloc[0] = (h - lo).iloc[0]
    atr48 = roll(tr, 48).mean()
    f["atr_pct_48"] = atr48 / c * 100
    f["hl_mean_288"] = roll((h - lo) / c * 100, 288).mean()
    up_tr = tr.where(lr > 0, 0.0)
    f["up_range_share_48"] = (roll(up_tr, 48).sum()
                              / roll(tr, 48).sum()).where(roll(tr, 48).sum() > 0)

    # boll_ext
    for window, pctb_name, bw_name in ((48, "boll_pctb_48", "boll_bw_48"),
                                       (288, "boll_pctb_288", "boll_bw_288")):
        mean = roll(c, window).mean()
        sd = roll(c, window).std(ddof=0)
        f[pctb_name] = ((c - (mean - 2 * sd)) / (4 * sd)).where(sd > 0)
        f[bw_name] = (4 * sd / mean).where(mean > 0)

    # cci
    tp = (h + lo + c) / 3
    for window, name in ((48, "cci_48"), (288, "cci_288")):
        mean = roll(tp, window).mean()
        mad = tp.rolling(window, min_periods=window).apply(
            lambda w: float(np.mean(np.abs(w - w.mean()))), raw=True)
        f[name] = ((tp - mean) / (0.015 * mad)).where(mad > 0)

    # adx (shared Wilder pass)
    adx, di_diff = _adx_series([float(x) for x in h.to_numpy()],
                               [float(x) for x in lo.to_numpy()],
                               [float(x) for x in closes])
    f["adx_14"] = adx
    f["di_diff_14"] = di_diff

    # illiq
    dv = vol * c
    amihud_bar = (lr.abs() / dv).where(dv > 0)
    a_sum = amihud_bar.rolling(288, min_periods=1).sum()
    a_cnt = amihud_bar.notna().rolling(288, min_periods=1).sum()
    f["amihud_288"] = (a_sum / a_cnt * 1e9).where(a_cnt >= 50)
    w = 287
    xs = roll(lr, w).sum()
    ys = roll(lr.shift(1), w).sum()
    xys = roll(lr * lr.shift(1), w).sum()
    cov = xys / w - (xs / w) * (ys / w)
    f["roll_288"] = 2 * np.sqrt((-cov).clip(lower=0)) * 100
    f["vol_cv_288"] = roll(vol, 288).std(ddof=0) / roll(vol, 288).mean()

    # osc_ext
    kama = _kama_series([float(x) for x in closes])
    kama_s = pd.Series(kama, index=k.index)
    f["kama_gap_48"] = (np.log(c / kama_s) * 100).where(kama_s > 0)
    ema48 = pd.Series(_ema_series([float(x) for x in closes], 48), index=k.index)
    f["kelt_pctb_48"] = ((c - (ema48 - 2 * atr48)) / (4 * atr48)).where(atr48 > 0)
    ma_shifted = roll(c, 48).mean().shift(25)
    f["dpo_48"] = (np.log(c / ma_shifted) * 100).where(ma_shifted > 0)

    # v1's continuity discipline: rows v1 blanked stay blank in v3 too.
    blank = f[list(v2.v1.FEATURES)].isna().all(axis=1)
    f.loc[blank, list(NEW_FEATURES)] = np.nan
    return f[list(FEATURES)].replace([np.inf, -np.inf], np.nan).astype("float32")


def _win(values, window):
    """Trailing window slice (the whole list when shorter)."""
    return values[-window:] if len(values) >= window else list(values)


def _mean(values):
    return sum(values) / len(values) if values else math.nan


def _corr_pairs(xs, ys):
    n = len(xs)
    if n < 2:
        return math.nan
    sx, sy = sum(xs), sum(ys)
    sxx = sum(x * x for x in xs)
    syy = sum(y * y for y in ys)
    sxy = sum(x * y for x, y in zip(xs, ys))
    den = (n * sxx - sx * sx) * (n * syy - sy * sy)
    if den <= 0:
        return math.nan
    return (n * sxy - sx * sy) / math.sqrt(den)


def live_vector(candles, *, asset: str, btc_candles=None, context=None,
                perp_context=None, market_probs=None, venue_closes=None):
    """Pure-python twin of ``frame_features`` at the last candle's close.

    Same optional inputs as v2's live_vector (forwarded to it); the v3
    groups compute from ``candles`` alone. Returns (values, flags) with
    len(values) == len(FEATURES), or None when the v2 base is None.
    """
    base = v2.live_vector(
        candles, asset=asset, btc_candles=btc_candles, context=context,
        perp_context=perp_context, market_probs=market_probs,
        venue_closes=venue_closes)
    if base is None:
        return None
    values, base_flags = base
    opens, highs, lows, closes, volumes = _ohlcv(candles)
    n = len(closes)
    nan = math.nan
    lr = _log_returns(closes)  # lr[0] = 0.0 placeholder, excluded below
    rets = lr[1:]              # rets[j] is the return into bar j+1

    def ret_window(window):
        return rets[-window:] if len(rets) >= window else None

    def sigma(window):
        w = ret_window(window)
        return _pstdev(w) if w is not None else None

    sig12, sig288 = sigma(12), sigma(288)
    new: dict[str, float] = {}

    # swing
    new.update(zip(
        ("swing_avg_up", "swing_avg_dn", "swing_asym", "swing_count_24h",
         "swing_med_dur_h"),
        _swing_stats(closes, sig288)))

    # trend_slope
    def slope(window):
        if n <= window:
            return nan, nan
        ys = [math.log(x) for x in closes[-window:]]
        sx = window * (window - 1) / 2
        sxx = (window - 1) * window * (2 * window - 1) / 6
        sy = sum(ys)
        sxy = sum(j * y for j, y in enumerate(ys))
        syy = sum(y * y for y in ys)
        den = window * sxx - sx * sx
        slope_v = (window * sxy - sx * sy) / den if den else nan
        num = window * sxy - sx * sy
        den2 = den * (window * syy - sy * sy)
        r2 = num * num / den2 if den2 > 0 else nan
        return slope_v * 12 * 100, r2

    s48, r2_48 = slope(48)
    s288, _ = slope(288)
    new["slope_48"], new["slope_288"], new["slope_r2_48"] = s48, s288, r2_48

    # vol_state
    if sig288 is not None and n > 575:
        sig_series = []
        for end in range(288, n):
            seg = rets[end - 288:end]
            sig_series.append(_pstdev(seg))
        cur = sig_series[-1]
        win = sig_series[-288:]
        new["vol_rank_288"] = (sum(1 for v in win if v <= cur) / len(win)
                               if all(v is not None for v in win) else nan)
        seg72 = []
        for end in range(72, n):
            seg72.append(_pstdev(rets[end - 72:end]))
        w72 = [v for v in seg72[-288:] if v is not None]
        sd72 = _pstdev(w72)
        new["vov_288"] = (sd72 / _mean(w72)
                          if sd72 is not None and _mean(w72) else nan)
    else:
        new["vol_rank_288"] = nan
        new["vov_288"] = nan
    new["vol_term_ratio"] = (
        max(-2.0, min(2.0, math.log(sig12 / sig288)))
        if sig12 and sig288 else nan)
    hl = [math.log(h / l) if l > 0 else nan
          for h, l in zip(highs, lows)]
    hlw = _win(hl, 288)
    new["parkinson_288"] = (
        math.sqrt(_mean([x * x for x in hlw]) / (4 * math.log(2))) * 100
        if len(hlw) == 288 and all(math.isfinite(x) for x in hlw) else nan)
    gk = [0.5 * a * a - (2 * math.log(2) - 1) * b * b
          for a, b in zip(hl, [math.log(c / o) if o > 0 else nan
                               for o, c in zip(opens, closes)])]
    gkw = _win(gk, 288)
    new["gk_288"] = (
        math.sqrt(max(_mean(gkw), 0.0)) * 100
        if len(gkw) == 288 and all(math.isfinite(x) for x in gkw) else nan)
    # jump share: per-bar flag against that bar's own trailing sigma_288
    if sig288 is not None:
        flags_num = 0.0
        flags_den = 0.0
        run: deque[float] = deque()
        rs_sum = rs_sq = 0.0
        sig_by_bar: dict[int, float | None] = {}
        for j, r in enumerate(rets):
            run.append(r)
            rs_sum += r
            rs_sq += r * r
            if len(run) > 288:
                old = run.popleft()
                rs_sum -= old
                rs_sq -= old * old
            if len(run) == 288:
                mean = rs_sum / 288
                var = rs_sq / 288 - mean * mean
                sig_by_bar[j] = math.sqrt(max(var, 0.0))
        for j in range(len(rets) - 288, len(rets)):
            r = rets[j]
            flags_den += r * r
            s = sig_by_bar.get(j)
            if s is not None and abs(r) > 3 * s:
                flags_num += r * r
        new["jump_share_288"] = flags_num / flags_den if flags_den > 0 else nan
    else:
        new["jump_share_288"] = nan
    w288 = ret_window(288)
    if w288 is not None:
        mu = _mean(w288)
        m2 = _mean([(r - mu) ** 2 for r in w288])
        m3 = _mean([(r - mu) ** 3 for r in w288])
        m4 = _mean([(r - mu) ** 4 for r in w288])
        new["ret_skew_288"] = m3 / m2 ** 1.5 if m2 > 0 else nan
        new["ret_kurt_288"] = m4 / m2 ** 2 - 3 if m2 > 0 else nan
        ordered = sorted(w288)
        def pct(p):
            pos = p * (len(ordered) - 1)
            base_i = int(pos)
            frac = pos - base_i
            if base_i + 1 < len(ordered):
                return ordered[base_i] + frac * (ordered[base_i + 1] - ordered[base_i])
            return ordered[base_i]
        new["ret_q05_288"] = pct(0.05) * 100
        new["ret_q95_288"] = pct(0.95) * 100
        r12 = [sum(rets[j - 11:j + 1]) for j in range(11, len(rets))]
        r12w = r12[-288:]
        if len(r12w) == 288 and m2 > 0:
            mr = _mean(r12w)
            var_r = _mean([(x - mr) ** 2 for x in r12w])
            new["vr_288"] = var_r / (12 * m2)
        else:
            new["vr_288"] = nan
    else:
        new.update({"ret_skew_288": nan, "ret_kurt_288": nan,
                    "ret_q05_288": nan, "ret_q95_288": nan, "vr_288": nan})

    # dc_state / dc_prev (shared streaming pass, last bar)
    dc = _dc_series(closes)
    new["dc_dir"] = dc["dir"][-1]
    new["dc_age_log"] = dc["age_log"][-1]
    new["dc_dist_feat"] = dc["dist"][-1]
    new["dc_excursion_feat"] = dc["excursion"][-1]
    new["dc_prev_dir"] = dc["prev_dir"][-1]
    new["dc_prev_age_log"] = dc["prev_age_log"][-1]
    new["dc_prev_excursion"] = dc["prev_excursion"][-1]
    new["dc_since_confirm_log"] = dc["since_confirm_log"][-1]
    new["dc_confirms_288"] = dc["confirms_288"][-1]

    # autocorr
    for lag, name in ((1, "ac1_288"), (12, "ac12_288")):
        if len(rets) >= 288:
            xs = rets[-288 + lag:]
            ys = rets[-288:-lag] if lag else rets[-288:]
            new[name] = _corr_pairs(xs, ys)
        else:
            new[name] = nan

    # efficiency
    absrets = [abs(r) for r in rets]
    for window, name in ((48, "er_48"), (288, "er_288")):
        if n > window:
            path = sum(absrets[-window:])
            move = abs(math.log(closes[-1] / closes[-1 - window]))
            new[name] = move / path if path > 0 else nan
        else:
            new[name] = nan

    # range_pos
    if n >= 96:
        max_h = max(highs[-96:])
        min_l = min(lows[-96:])
        new["pos_range_96"] = ((closes[-1] - min_l) / (max_h - min_l)
                               if max_h > min_l else nan)
    else:
        new["pos_range_96"] = nan
    if n >= 288:
        max_h = max(highs[-288:])
        min_l = min(lows[-288:])
        new["dist_hi_288"] = math.log(closes[-1] / max_h) * 100
        new["dist_lo_288"] = math.log(closes[-1] / min_l) * 100
        new["range_width_288"] = math.log(max_h / min_l) * 100
    else:
        new.update({"dist_hi_288": nan, "dist_lo_288": nan,
                    "range_width_288": nan})

    # range_vol
    trs = []
    for i in range(n):
        if i == 0:
            trs.append(highs[0] - lows[0])
        else:
            trs.append(max(highs[i] - lows[i],
                           abs(highs[i] - closes[i - 1]),
                           abs(lows[i] - closes[i - 1])))
    atr48 = _mean(trs[-48:]) if n >= 48 else nan
    new["atr_pct_48"] = (atr48 / closes[-1] * 100
                         if math.isfinite(atr48) else nan)
    hlw2 = [(h - l) / c * 100 for h, l, c in zip(highs, lows, closes)][-288:]
    new["hl_mean_288"] = _mean(hlw2) if len(hlw2) == 288 else nan
    if n >= 48:
        tw = trs[-48:]
        up = sum(t for t, r in zip(tw, rets[-48:]) if r > 0)
        new["up_range_share_48"] = up / sum(tw) if sum(tw) > 0 else nan
    else:
        new["up_range_share_48"] = nan

    # boll_ext
    for window, pctb_name, bw_name in ((48, "boll_pctb_48", "boll_bw_48"),
                                       (288, "boll_pctb_288", "boll_bw_288")):
        if n >= window:
            seg = closes[-window:]
            mean = _mean(seg)
            sd = _pstdev(seg)
            new[pctb_name] = ((closes[-1] - (mean - 2 * sd)) / (4 * sd)
                              if sd and sd > 0 else nan)
            new[bw_name] = 4 * sd / mean if sd is not None and mean > 0 else nan
        else:
            new[pctb_name] = nan
            new[bw_name] = nan

    # cci
    tps = [(h + l + c) / 3 for h, l, c in zip(highs, lows, closes)]
    for window, name in ((48, "cci_48"), (288, "cci_288")):
        if n >= window:
            seg = tps[-window:]
            mean = _mean(seg)
            mad = _mean([abs(x - mean) for x in seg])
            new[name] = (tps[-1] - mean) / (0.015 * mad) if mad > 0 else nan
        else:
            new[name] = nan

    # adx (shared Wilder pass, last bar)
    adx, di_diff = _adx_series(highs, lows, closes)
    new["adx_14"] = adx[-1]
    new["di_diff_14"] = di_diff[-1]

    # illiq
    if w288 is not None:
        dv = [v * c for v, c in zip(volumes, closes)]
        terms = []
        for j in range(len(rets) - 288, len(rets)):
            d = dv[j + 1]
            if math.isfinite(d) and d > 0:
                terms.append(abs(rets[j]) / d)
        new["amihud_288"] = (_mean(terms) * 1e9
                             if len(terms) >= 50 else nan)
        xs = rets[-287:]
        ys = rets[-288:-1]
        mx, my = _mean(xs), _mean(ys)
        cov = _mean([(x - mx) * (y - my) for x, y in zip(xs, ys)])
        new["roll_288"] = 2 * math.sqrt(max(-cov, 0.0)) * 100
    else:
        new["amihud_288"] = nan
        new["roll_288"] = nan
    vw = _win(volumes, 288)
    if len(vw) == 288 and all(math.isfinite(x) for x in vw):
        sd = _pstdev(vw)
        new["vol_cv_288"] = sd / _mean(vw) if sd is not None and _mean(vw) else nan
    else:
        new["vol_cv_288"] = nan

    # osc_ext
    kama = _kama_series(closes)
    new["kama_gap_48"] = (math.log(closes[-1] / kama[-1]) * 100
                          if math.isfinite(kama[-1]) and kama[-1] > 0 else nan)
    ema = _ema_series(closes, 48)
    new["kelt_pctb_48"] = ((closes[-1] - (ema[-1] - 2 * atr48)) / (4 * atr48)
                           if math.isfinite(atr48) and atr48 > 0 else nan)
    if n > 72:
        ma = _mean(closes[-73:-25])
        new["dpo_48"] = math.log(closes[-1] / ma) * 100 if ma > 0 else nan
    else:
        new["dpo_48"] = nan

    ordered_values = tuple(values) + tuple(new[name] for name in NEW_FEATURES)
    flags = tuple(base_flags) + tuple(
        1.0 if any(math.isfinite(ordered_values[i]) for i in idxs) else 0.0
        for idxs in NEW_GROUPS.values()
    )
    return ordered_values, flags
