"""Archive feature contract v4 (factory M5: book-depth join).

A strict superset of the v3 contract (``archive_features_v3.py``): the
100 v3 features first, in v3 order, then one new group, ``book_depth``
-- the 15 per-5-minute-bar L2 features produced by
``research/depth_features.py`` from the Drive book-depth estate
(Binance bookDepth band imbalances/slopes, Bitget L2 replay spread /
top / band features and trades flow / VPIN, Gate slice spread / top
features), method M5 in the factory registry.

The group is NOT candle-derived: ``frame_features`` computes the v3
frame exactly as v3 does and then joins a caller-supplied depth frame
onto it by bar close. The depth frame is the output of
``depth_features.rows_to_frame`` -- a DataFrame indexed by bar CLOSE
whose columns are ``depth_features.FEATURES``. The join is an exact
index alignment, never a resample or a nearest match:

- a depth row lands only on the bar whose close equals its index;
  a row one bar off contributes nothing to its neighbours (no
  look-ahead, no smearing);
- bars with no depth row, and features a source/era honestly lacks
  (no spread or flow from Binance bookDepth in any era, no 20 bps
  family before the 2026-01-15 band-era boundary, Bitget/Gate
  coverage on sample days/hours only), stay NaN -- never zero-filled,
  never imputed (the v1 discipline; the trainer's standardiser maps
  a missing context group to its group mean, and the anchor-drop
  logic never requires a book_depth feature).

``depth=None`` (the default) leaves the whole group NaN, so a caller
that cannot restore the estate trains exactly the v3 feature values
under the v4 contract identity. The weekly sweep restores the Binance
bookDepth estate from Binance Vision (SHA-256 verified against the
provider .CHECKSUM, converted days cached) and passes the binance
stream's depth frame; the Bitget/Gate sample estates are not yet
restored by the training job, so those streams' book_depth features
stay NaN and the sweep report marks the group partially available
with per-stream coverage counts.

``live_vector`` mirrors the same shape: the caller may pass
``depth_values`` (a mapping of depth feature name -> value at the
last bar's close, from whatever live depth snapshot it holds); the
bot does not wire a live depth source yet, so production callers
pass None and the group is NaN live, exactly like an unrestored
training stream.
"""

from __future__ import annotations

import hashlib
import json
import math

from parlay_bot.research import archive_features_v3 as v3
from parlay_bot.research import depth_features

FEATURE_CONTRACT = "archive-candle-premium-calendar-v4"
FAMILY = "archive_v4"

NEW_FEATURES = depth_features.FEATURES
FEATURES = v3.FEATURES + NEW_FEATURES
assert len(FEATURES) == len(v3.FEATURES) + 15

NEW_GROUPS = {
    "book_depth": tuple(range(len(v3.FEATURES), len(FEATURES))),
}
GROUPS = {**v3.GROUPS, **NEW_GROUPS}
FLAG_NAMES = v3.FLAG_NAMES + tuple(NEW_GROUPS)

FEATURE_DIGEST = hashlib.sha256(
    json.dumps([FEATURE_CONTRACT, *FEATURES], separators=(",", ":")).encode()
).hexdigest()


def frame_features(k, btc=None, asset: str = "BTC", contexts=None,
                   market=None, venues=None, depth=None):
    """pandas twin of ``live_vector`` over a whole history (v4).

    Same inputs as v3's frame_features, plus ``depth``: a
    bar-close-indexed DataFrame with ``depth_features.FEATURES``
    columns (``depth_features.rows_to_frame`` output) for this
    stream, or None. Depth values are joined by exact index
    alignment onto the candle frame's bars; anything else stays NaN.
    """
    import numpy as np

    f = v3.frame_features(k, btc, asset, contexts=contexts, market=market,
                          venues=venues).copy()
    if depth is not None:
        joined = depth.reindex(k.index)
        for name in NEW_FEATURES:
            if name in joined.columns:
                f[name] = joined[name].to_numpy(dtype=float)
            else:
                f[name] = np.nan
    else:
        for name in NEW_FEATURES:
            f[name] = np.nan
    return f[list(FEATURES)].replace([np.inf, -np.inf], np.nan).astype("float32")


def live_vector(candles, *, asset: str, btc_candles=None, context=None,
                perp_context=None, market_probs=None, venue_closes=None,
                depth_values=None):
    """Pure-python twin of ``frame_features`` at the last candle's close.

    Same optional inputs as v3's live_vector (forwarded to it), plus
    ``depth_values``: a mapping of depth feature name -> value (or
    None) describing the book at the last bar's close, or None when
    the caller has no depth snapshot (the whole group is NaN and its
    availability flag is 0). Returns (values, flags) with
    len(values) == len(FEATURES), or None when the v3 base is None.
    """
    base = v3.live_vector(
        candles, asset=asset, btc_candles=btc_candles, context=context,
        perp_context=perp_context, market_probs=market_probs,
        venue_closes=venue_closes)
    if base is None:
        return None
    values, base_flags = base
    source = depth_values or {}
    new_values = tuple(
        float(source[name]) if source.get(name) is not None else math.nan
        for name in NEW_FEATURES)
    ordered_values = tuple(values) + new_values
    flags = tuple(base_flags) + tuple(
        1.0 if any(math.isfinite(ordered_values[i]) for i in idxs) else 0.0
        for idxs in NEW_GROUPS.values()
    )
    return ordered_values, flags
