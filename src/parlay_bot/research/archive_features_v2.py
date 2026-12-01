"""Archive feature contract v2 (FACTORY-SPEC.md §3.3, step 3).

A strict superset of the v1 contract (``archive_features.py``): the 32
v1 features first, in v1 order, then five new groups --

- ``cross_asset_ext`` (M3): lagged/multi-lag BTC returns, so a
  BTC-leads-alts variant can express the lead instead of only the
  contemporaneous pooled cross-asset group.
- ``vol_compression`` (M7): range compression ratio (short-window mean
  range over long-window mean range).
- ``perp_context``: funding level / 24h change / cross-venue
  dispersion, basis (mark vs index), and open-interest 24h change,
  point-in-time joined from ``perp_market_contexts``.
- ``prediction_market``: Polymarket and Kalshi implied Up/Yes
  probabilities at decision time and their gap, promoted from the
  xmarket family's private input path to a contract input.
- ``cross_venue``: cross-venue close dispersion and the asset's return
  relative to the cross-venue median.

Point-in-time rule (non-negotiable, §3.3): every joined row must
satisfy ``observed_at <= decision_time`` -- for prediction-market
points, both the point time and its ``observed_at`` must be <= the
decision time. Missing groups are NaN with a 0 availability flag,
never imputed or zero-filled (the v1 discipline).

Training-only in this step: no serving path consumes v2 yet; the
single-builder pattern (one ``frame_features`` / ``live_vector`` pair
over one FEATURE_DIGEST) is the anti-skew contract when it does.
"""

from __future__ import annotations

import hashlib
import json
import math

from parlay_bot.research import archive_features as v1

FEATURE_CONTRACT = "archive-candle-premium-calendar-v2"
FAMILY = "archive_v2"

FEATURES = v1.FEATURES + (
    # cross_asset_ext (M3)
    "btc_ret_3",
    "btc_ret_6",
    "btc_ret_24",
    "btc_lag_ret_12",
    # vol_compression (M7)
    "range_compression",
    # perp_context
    "pc_funding",
    "pc_funding_chg_24h",
    "pc_funding_xdisp",
    "pc_basis",
    "pc_oi_chg_24h",
    # prediction_market
    "pm_prob",
    "kalshi_prob",
    "pm_kalshi_gap",
    # cross_venue
    "xv_disp",
    "xv_rel_ret",
)
assert len(FEATURES) == len(v1.FEATURES) + 15

NEW_GROUPS = {
    "cross_asset_ext": tuple(range(32, 36)),
    "vol_compression": (36,),
    "perp_context": tuple(range(37, 42)),
    "prediction_market": tuple(range(42, 45)),
    "cross_venue": tuple(range(45, 47)),
}
GROUPS = {**v1.GROUPS, **NEW_GROUPS}
FLAG_NAMES = v1.FLAG_NAMES + tuple(NEW_GROUPS)

FEATURE_DIGEST = hashlib.sha256(
    json.dumps([FEATURE_CONTRACT, *FEATURES], separators=(",", ":")).encode()
).hexdigest()

_BARS_PER_DAY = 288  # 5-minute bars


def _btc_closes(k, btc, asset):
    import pandas as pd

    if btc is not None:
        closes = btc["close"] if hasattr(btc, "columns") else btc
        return closes.reindex(k.index)
    if asset == "BTC":
        return k["close"]
    return pd.Series(index=k.index, dtype="float64")


def _context_frame(contexts):
    """Aggregate raw perp contexts to one row per observed_at.

    Columns out: funding (cross-venue mean), funding_xdisp (std),
    basis (mean (mark-oracle)/oracle), oi (sum). Input rows are dicts
    or a DataFrame with venue/observed_at/mark_price/oracle_price/
    funding_rate/open_interest_base.
    """
    import pandas as pd

    if contexts is None:
        return None
    frame = contexts if hasattr(contexts, "columns") else pd.DataFrame(list(contexts))
    if frame.empty:
        return None
    frame = frame.copy()
    frame["observed_at"] = pd.to_datetime(frame["observed_at"], utc=True)
    frame["basis_row"] = (frame["mark_price"] - frame["oracle_price"]) / frame["oracle_price"]
    grouped = frame.groupby("observed_at").agg(
        funding=("funding_rate", "mean"),
        funding_xdisp=("funding_rate", "std"),
        basis=("basis_row", "mean"),
        oi=("open_interest_base", "sum"),
    )
    return grouped.sort_index()


def _asof(target_index, source):
    """Backward asof-join of a timestamp-indexed frame onto target times."""
    import pandas as pd

    left = pd.DataFrame({"t": target_index})
    right = source.reset_index().rename(columns={source.index.name or "observed_at": "t"})
    right = right.rename(columns={"index": "t"})
    merged = pd.merge_asof(left, right, on="t", direction="backward")
    return merged.set_index("t")


def _market_series(points):
    """Effective-time series for one prediction-market source.

    A point is knowable only from max(at, observed_at) onward; sorting
    by that effective time and asof-joining enforces the point-in-time
    rule for both timestamps at once.
    """
    import pandas as pd

    if not points:
        return None
    frame = pd.DataFrame(list(points))
    at = pd.to_datetime(frame["at"], utc=True)
    observed = pd.to_datetime(frame["observed_at"], utc=True)
    frame["t"] = at.where(at > observed, observed)
    frame = frame.sort_values("t")
    return frame[["t", "price"]].drop_duplicates("t", keep="last")


def frame_features(k, btc=None, asset: str = "BTC", contexts=None,
                   market=None, venues=None):
    """pandas twin of ``live_vector`` over a whole history (v2).

    k: DataFrame indexed by bar CLOSE time (see archive_features).
    contexts: raw perp_market_contexts rows/DataFrame for this asset.
    market: {"polymarket": points, "kalshi": points} as exported by
    xmarket_history.export_market_probabilities.
    venues: {venue: close Series} for the cross-venue group.
    """
    import numpy as np
    import pandas as pd

    f = v1.frame_features(k, btc, asset).copy()
    index = k.index
    # cross_asset_ext from BTC closes (lagged values read only past bars).
    btc_close = _btc_closes(k, btc, asset)
    lb = np.log(btc_close)
    f["btc_ret_3"] = (lb.diff(3) * 100).clip(-5, 5)
    f["btc_ret_6"] = (lb.diff(6) * 100).clip(-5, 5)
    f["btc_ret_24"] = (lb.diff(24) * 100).clip(-5, 5)
    f["btc_lag_ret_12"] = (lb.diff(12).shift(1) * 100).clip(-5, 5)
    # vol_compression: 5-bar mean range over 48-bar mean range.
    range_pct = (k["high"] - k["low"]) / k["close"]
    f["range_compression"] = (range_pct.rolling(5).mean()
                              / range_pct.rolling(48).mean()).clip(0, 5)
    # perp_context via asof joins at t and t-24h.
    grouped = _context_frame(contexts)
    if grouped is None:
        for name in ("pc_funding", "pc_funding_chg_24h", "pc_funding_xdisp",
                     "pc_basis", "pc_oi_chg_24h"):
            f[name] = np.nan
    else:
        now = _asof(index, grouped)
        past = _asof(index - pd.Timedelta(days=1), grouped)
        past.index = index
        f["pc_funding"] = now["funding"].to_numpy()
        f["pc_funding_xdisp"] = now["funding_xdisp"].to_numpy()
        f["pc_basis"] = now["basis"].to_numpy()
        f["pc_funding_chg_24h"] = (now["funding"] - past["funding"]).to_numpy()
        f["pc_oi_chg_24h"] = ((now["oi"] - past["oi"]) / past["oi"]).to_numpy()
    # prediction_market via effective-time asof joins.
    probs = {}
    for source in ("polymarket", "kalshi"):
        series = _market_series((market or {}).get(source))
        if series is None:
            probs[source] = pd.Series(np.nan, index=index)
        else:
            joined = _asof(index, series.set_index("t"))
            probs[source] = joined["price"]
    f["pm_prob"] = probs["polymarket"].to_numpy()
    f["kalshi_prob"] = probs["kalshi"].to_numpy()
    f["pm_kalshi_gap"] = (probs["polymarket"] - probs["kalshi"]).to_numpy()
    # cross_venue dispersion / relative return over 12 bars.
    if venues:
        rets = {}
        for venue, closes in venues.items():
            series = closes["close"] if hasattr(closes, "columns") else closes
            rets[venue] = (np.log(series.reindex(index)).diff(12) * 100)
        matrix = pd.DataFrame(rets)
        own = (np.log(k["close"]).diff(12) * 100)
        f["xv_disp"] = matrix.std(axis=1).to_numpy()
        f["xv_rel_ret"] = (own - matrix.median(axis=1)).to_numpy()
    else:
        f["xv_disp"] = np.nan
        f["xv_rel_ret"] = np.nan
    return f[list(FEATURES)].replace([np.inf, -np.inf], np.nan).astype("float32")


def _closes(candles) -> list[float]:
    out = []
    for candle in candles:
        if isinstance(candle, dict):
            value = candle.get("close", candle.get("close_price"))
        else:
            value = getattr(candle, "close", None)
            if value is None:
                value = candle.close_price
        out.append(float(value))
    return out


def _log_ret(closes, bars, lag=0):
    end = len(closes) - 1 - lag
    start = end - bars
    if start < 0 or closes[start] <= 0 or closes[end] <= 0:
        return math.nan
    return max(-5.0, min(5.0, math.log(closes[end] / closes[start]) * 100))


def live_vector(candles, *, asset: str, btc_candles=None, context=None,
                perp_context=None, market_probs=None, venue_closes=None):
    """Pure-python twin of ``frame_features`` at the last candle's close.

    ``perp_context`` is the caller's point-in-time aggregate dict with
    keys funding / funding_chg_24h / funding_xdisp / basis / oi_chg_24h
    (from market_store.read_contexts at the decision time).
    ``market_probs`` is {"polymarket": p|None, "kalshi": p|None}.
    ``venue_closes`` is {venue: [closes...]} for the cross-venue group.
    Returns (values, flags) with len(values) == len(FEATURES), or None
    when the v1 base vector is unavailable.
    """
    base = v1.live_vector(candles, asset=asset, btc_candles=btc_candles,
                          context=context)
    if base is None:
        return None
    values, base_flags = base
    closes = _closes(candles)
    btc = _closes(btc_candles) if btc_candles is not None else (
        closes if asset == "BTC" else [])
    new_values = [
        _log_ret(btc, 3), _log_ret(btc, 6), _log_ret(btc, 24),
        _log_ret(btc, 12, lag=1),
    ]
    # range compression from the last 48 bars of (high-low)/close.
    ranges = []
    for candle in candles[-48:]:
        if isinstance(candle, dict):
            high = float(candle.get("high", candle.get("high_price")))
            low = float(candle.get("low", candle.get("low_price")))
            close = float(candle.get("close", candle.get("close_price")))
        else:
            high = float(getattr(candle, "high", None) or candle.high_price)
            low = float(getattr(candle, "low", None) or candle.low_price)
            close = float(getattr(candle, "close", None) or candle.close_price)
        ranges.append((high - low) / close if close > 0 else math.nan)
    if len(ranges) == 48 and all(math.isfinite(r) for r in ranges):
        short = sum(ranges[-5:]) / 5
        long = sum(ranges) / 48
        new_values.append(max(0.0, min(5.0, short / long)) if long > 0 else math.nan)
    else:
        new_values.append(math.nan)
    pc = perp_context or {}
    new_values += [
        float(pc["funding"]) if pc.get("funding") is not None else math.nan,
        float(pc["funding_chg_24h"]) if pc.get("funding_chg_24h") is not None else math.nan,
        float(pc["funding_xdisp"]) if pc.get("funding_xdisp") is not None else math.nan,
        float(pc["basis"]) if pc.get("basis") is not None else math.nan,
        float(pc["oi_chg_24h"]) if pc.get("oi_chg_24h") is not None else math.nan,
    ]
    mp = market_probs or {}
    pm = float(mp["polymarket"]) if mp.get("polymarket") is not None else math.nan
    kal = float(mp["kalshi"]) if mp.get("kalshi") is not None else math.nan
    gap = pm - kal if math.isfinite(pm) and math.isfinite(kal) else math.nan
    new_values += [pm, kal, gap]
    if venue_closes:
        rets = [_log_ret(seq, 12) for seq in venue_closes.values() if len(seq) > 12]
        rets = [r for r in rets if math.isfinite(r)]
        own = _log_ret(closes, 12)
        if rets and math.isfinite(own):
            mean = sum(rets) / len(rets)
            disp = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
            ordered = sorted(rets)
            median = ordered[len(ordered) // 2] if len(ordered) % 2 else (
                ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
            new_values += [disp, own - median]
        else:
            new_values += [math.nan, math.nan]
    else:
        new_values += [math.nan, math.nan]
    ordered_values = tuple(values) + tuple(new_values)
    flags = tuple(base_flags) + tuple(
        1.0 if any(math.isfinite(ordered_values[i]) for i in idxs) else 0.0
        for idxs in NEW_GROUPS.values()
    )
    return ordered_values, flags
