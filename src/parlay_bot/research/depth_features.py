"""Book-depth estate -> per-5-minute-bar L2 features (factory group
``book_depth``, method M5).

The Drive warehouse holds three book-depth estates that no learner
could read (inventory: rival-depth-estate-inventory-20261201):

- Binance ``bookDepth`` daily zips -- aggregated depth-band snapshots
  (cumulative qty/notional within +/-0.2/1/5 % of a reference price),
  near-complete daily 2023-01-01 -> 2026-11-26, 4 symbols. Two band
  eras: 10 bands through 2026-01-14, 12 bands (adding +/-0.2 %) from
  2026-01-15 (mid-file at 07:01:04 UTC, measured).
- Bitget ``incremental_book_L2`` via Tardis -- true incremental L2,
  28 month-start sample days only (Jul 2025 -> Jun 2026). ``amount``
  is the base asset (proven 2026-11-30: the venue spec has no
  contracts unit for USDT-M futures). Plus 5 Tardis ``trades``
  day-files, the only flow input in the estate.
- Gate hourly L2 slices -- top-10 snapshot slices, one sample hour
  per month (25th 05:00 UTC), BTC+ETH; every probed slice is stored
  twice in Drive byte-identically (dedupe by sha before converting).
  Sizes are unverified-unit contracts, so Gate contributes only
  unit-free ratios and prices.

This module converts each source into ONE row shape: one row per
(symbol, 5-minute bucket) carrying the ``FEATURES`` below with a
per-feature honesty label (``exact`` / ``archive`` / ``approximation``
/ ``unavailable``), in the sidecar discipline of
``research/liquidity_converter.py`` (converted rows are never
training-eligible on their own and never readable as live rows).
``rows_to_frame`` renders rows as the trainer's frame shape: a
DataFrame indexed by bar CLOSE (``available_after`` = bucket start +
5 m) whose columns are exactly ``FEATURES``.

Alignment / causality contract (pinned by tests):

- Buckets are ``floor(timestamp, 5 m)`` on UTC source timestamps --
  never an exact-timestamp join (Binance snapshot times jitter
  +/-seconds around the nominal 30 s grid).
- A bar's features aggregate only source events with timestamps in
  [bucket_start, bucket_start + 5 m). An event exactly at the bar
  close belongs to the NEXT bar. Nothing at or after the close can
  enter the bar's features.
- Missing data is ``None`` (-> NaN in the frame), never zero-filled:
  Binance has no top-of-book and no trades, so spread / top-N /
  flow features are unavailable there in every era, and the 20 bps
  family is unavailable before 2026-01-15; Bitget band features at
  500 bps are unavailable in any bar whose sampled book does not
  extend past the band edge (a truncated cumulative is a lower
  bound, not a measurement); VPIN exists only on days with a trades
  file.

Feature definitions (one exact math per name, every source):

- ``bd_imb_20bps`` / ``bd_imb_100bps`` / ``bd_imb_500bps``:
  (cumBidQty - cumAskQty) / (cumBidQty + cumAskQty) for depth resting
  within +/-band of the reference/mid price. Binance reads its native
  cumulative bands (0.2 % = 20 bps, 1 % = 100 bps, 5 % = 500 bps);
  Bitget sums replayed levels inside the band around the sampled
  mid. Bar value = mean over the bucket's snapshots/samples.
- ``bd_imb_20bps_notional``: the same ratio on quote notionals.
- ``bd_inner_share``: qty within +/-20 bps / qty within +/-500 bps.
- ``bd_slope_bid`` / ``bd_slope_ask``: per side,
  (cum@100bps - cum@20bps) / (cum@500bps - cum@20bps) -- where in the
  band structure the depth sits.
- ``bd_total_log_notional``: log of total quote notional within
  +/-500 bps (liquidity scale).
- ``bd_spread_bps_mean`` / ``bd_spread_bps_last``: top-of-book spread
  in bps, mean over the bucket / last sample (Bitget, Gate only).
- ``bd_imb_top5`` / ``bd_imb_top10``: (bidQty - askQty) / (bidQty +
  askQty) over the top 5 / 10 levels (Bitget, Gate only; Gate sizes
  are contracts but the ratio is unit-free).
- ``bd_flow_imb``: per-bar (buyQty - sellQty) / (buyQty + sellQty)
  from the trades file (taker side as recorded by the venue feed).
- ``bd_vpin``: VPIN-style flow toxicity -- volume buckets of
  total-day-volume / 250, per-bucket imbalance |buy - sell| /
  bucketVolume, trailing mean over the last 50 completed buckets,
  emitted once >= 10 buckets have completed, valued as of bar end.
  Caveat, stated not hidden: the bucket size is a same-day
  statistic (the textbook VPIN calibration); within-day bars share
  it. It is an archive feature for offline training under the
  factory's chronological splits, not a live-causal quantity.
- ``bd_book_samples``: snapshots/samples aggregated into the bar
  (exact count).

Binance conversion delegates to the estate's proven converter
(``liquidity_converter.convert_binance_bookdepth`` -- era handling,
fail-closed validation, per-feature labels) and re-names its
``extra`` features into this group; ``bin_bd_ref_price`` is
deliberately NOT carried: a price level is not a learner feature
(the 2026-11-30 ablation excluded it for the same reason).

Bitget replay is a small purpose-built book: Tardis rows carry no
sequence ids, so the sequence-linked ``okx_l2_replay.ArchivedBook``
contract does not transfer. Snapshot blocks (``is_snapshot`` rows)
replace the book wholesale whenever a new block starts; increments
set the level's post-update amount (0 removes the level). The book
is sampled on a 5-second grid; bar features are means over the
samples inside the bar. Events are consumed in file order (the
files are sorted by local_timestamp; bucket assignment uses the
exchange timestamp).

M5's library grade (METHOD-LIBRARY.md) is Grade B as FEATURES, not
as a directional method: these features feed factory variants as a
context group under the unchanged offline gates and promotion gate.
The 2026-11-30 retrospective ablation of the Binance band features
against the candle logistic was negative (41 of 42 paired gains
below zero); nothing in this module asserts an edge -- it makes the
features consumable so the sweep can judge them under its own
discipline (purged walk-forward, locked holdout).
"""
from __future__ import annotations

import bisect
import csv
import gzip
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.liquidity_converter import convert_binance_bookdepth

SCHEMA_VERSION = "rival-depth-features-v1"
FEATURE_GROUP = "book_depth"
BAR = timedelta(minutes=5)
BAR_US = 300_000_000
SAMPLE_US = 5_000_000  # Bitget book-state sampling grid (5 s)
VPIN_BUCKET_SHARE = 1.0 / 250.0
VPIN_WINDOW = 50
VPIN_MIN_BUCKETS = 10

FEATURES = (
    "bd_imb_20bps",
    "bd_imb_20bps_notional",
    "bd_imb_100bps",
    "bd_imb_500bps",
    "bd_inner_share",
    "bd_slope_bid",
    "bd_slope_ask",
    "bd_total_log_notional",
    "bd_spread_bps_mean",
    "bd_spread_bps_last",
    "bd_imb_top5",
    "bd_imb_top10",
    "bd_flow_imb",
    "bd_vpin",
    "bd_book_samples",
)

_BANDS_BPS = (20, 100, 500)


def _imbalance(bid: float, ask: float) -> float | None:
    total = bid + ask
    if total <= 0:
        return None
    return (bid - ask) / total


def _base_row(*, venue: str, asset: str, contract: str, source_family: str,
              source_sha256: str, bucket_start: datetime) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "venue": venue,
        "asset": asset,
        "contract": contract,
        "quote": "USDT",
        "bucket_start": bucket_start.isoformat(),
        "available_after": (bucket_start + BAR).isoformat(),
        "source_family": source_family,
        "source_sha256": source_sha256,
        # Sidecar discipline (liquidity_converter): converted rows are
        # never training-eligible on their own, never live rows.
        "model_training_eligible": False,
        "features": {name: None for name in FEATURES},
        "labels": {name: "unavailable" for name in FEATURES},
    }


def _set(row: dict, name: str, value, label: str) -> None:
    row["features"][name] = value
    row["labels"][name] = label if value is not None else "unavailable"


# ---------- Binance bookDepth (via the proven converter) ----------

_BINANCE_MAP = {
    "bin_bd_imb_20bps": "bd_imb_20bps",
    "bin_bd_imb_20bps_notional": "bd_imb_20bps_notional",
    "bin_bd_imb_100bps": "bd_imb_100bps",
    "bin_bd_imb_500bps": "bd_imb_500bps",
    "bin_bd_inner_share": "bd_inner_share",
    "bin_bd_band_slope_bid": "bd_slope_bid",
    "bin_bd_band_slope_ask": "bd_slope_ask",
    "bin_bd_total5_log_notional": "bd_total_log_notional",
}


def binance_bookdepth_features(raw: bytes, *, asset: str,
                               source_sha256: str) -> list[dict]:
    """Binance bookDepth daily zip -> depth-feature rows.

    Delegates parsing/era handling to
    ``liquidity_converter.convert_binance_bookdepth`` (fail-closed:
    incomplete band sets, era regressions and out-of-date timestamps
    raise) and re-names its band features into the ``book_depth``
    group, carrying the converter's per-feature labels. Spread,
    top-N and flow features stay unavailable -- the archive has no
    top-of-book and no trades, in either era.
    """
    converted = convert_binance_bookdepth(
        raw, asset=asset, source_sha256=source_sha256)
    rows = []
    for item in converted:
        bucket = datetime.fromisoformat(item["bucket_start"])
        row = _base_row(
            venue="binance", asset=asset, contract=f"{asset}USDT",
            source_family="binance/bookdepth",
            source_sha256=source_sha256, bucket_start=bucket)
        extra = item.get("extra") or {}
        labels = item.get("feature_labels") or {}
        for source_name, name in _BINANCE_MAP.items():
            _set(row, name, extra.get(source_name),
                 labels.get(source_name, "unavailable"))
        _set(row, "bd_book_samples",
             (item.get("fields") or {}).get("book_samples"), "exact")
        rows.append(row)
    return rows


# ---------- Bitget incremental_book_L2 replay ----------

class _TardisBook:
    """Replayed Bitget book: price -> base-qty per side, sorted prices.

    Snapshot blocks replace the book; increments set a level's
    post-update amount (0 removes it). No sequence ids exist in the
    Tardis rows, so continuity is the file's own ordering.
    """

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.bid_prices: list[float] = []  # ascending
        self.ask_prices: list[float] = []  # ascending

    def clear(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.bid_prices.clear()
        self.ask_prices.clear()

    def set_level(self, side: str, price: float, amount: float) -> None:
        book = self.bids if side == "bid" else self.asks
        prices = self.bid_prices if side == "bid" else self.ask_prices
        if amount <= 0:
            if price in book:
                del book[price]
                del prices[bisect.bisect_left(prices, price)]
            return
        if price not in book:
            bisect.insort(prices, price)
        book[price] = amount

    def _cum(self, prices: list[float], book: dict[float, float],
             lo: float, hi: float, *, reverse: bool) -> tuple[float, float]:
        """(qty, notional) summed over levels with lo <= price <= hi.

        Iterates from the best price outward (descending for bids,
        ascending for asks) and stops at the band edge.
        """
        qty = 0.0
        notional = 0.0
        iterable = reversed(prices) if reverse else iter(prices)
        for price in iterable:
            if reverse and price < lo:
                break
            if not reverse and price > hi:
                break
            size = book[price]
            qty += size
            notional += size * price
        return qty, notional

    def sample(self) -> dict | None:
        """Feature vector of the current book state, or None if unusable."""
        if not self.bid_prices or not self.ask_prices:
            return None
        best_bid = self.bid_prices[-1]
        best_ask = self.ask_prices[0]
        if best_bid >= best_ask:
            return None
        mid = (best_bid + best_ask) / 2.0
        out: dict[str, float | None] = {
            "bd_spread_bps_last": (best_ask - best_bid) / mid * 10_000.0,
        }
        for name, count in (("bd_imb_top5", 5), ("bd_imb_top10", 10)):
            bid_qty = sum(self.bids[p] for p in self.bid_prices[-count:])
            ask_qty = sum(self.asks[p] for p in self.ask_prices[:count])
            out[name] = _imbalance(bid_qty, ask_qty)
        cum: dict[int, tuple[float, float, float, float]] = {}
        truncated_500 = False
        for band in _BANDS_BPS:
            lo = mid * (1.0 - band / 10_000.0)
            hi = mid * (1.0 + band / 10_000.0)
            bid_qty, bid_not = self._cum(
                self.bid_prices, self.bids, lo, best_bid, reverse=True)
            ask_qty, ask_not = self._cum(
                self.ask_prices, self.asks, best_ask, hi, reverse=False)
            cum[band] = (bid_qty, ask_qty, bid_not, ask_not)
            if band == 500 and (self.bid_prices[0] > lo
                                or self.ask_prices[-1] < hi):
                # The book ends inside the band: cumulative depth is a
                # lower bound, not a measurement.
                truncated_500 = True
        for band in _BANDS_BPS:
            bid_qty, ask_qty, bid_not, ask_not = cum[band]
            if band == 500 and truncated_500:
                out["bd_imb_500bps"] = None
                continue
            out[f"bd_imb_{band}bps"] = _imbalance(bid_qty, ask_qty)
            if band == 20:
                out["bd_imb_20bps_notional"] = _imbalance(bid_not, ask_not)
        if truncated_500:
            out["bd_inner_share"] = None
            out["bd_slope_bid"] = None
            out["bd_slope_ask"] = None
            out["bd_total_log_notional"] = None
        else:
            inner = cum[20][0] + cum[20][1]
            outer = cum[500][0] + cum[500][1]
            out["bd_inner_share"] = inner / outer if outer > 0 else None
            for side, key in ((0, "bd_slope_bid"), (1, "bd_slope_ask")):
                denom = cum[500][side] - cum[20][side]
                out[key] = ((cum[100][side] - cum[20][side]) / denom
                            if denom > 0 else None)
            total_notional = cum[500][2] + cum[500][3]
            out["bd_total_log_notional"] = (
                math.log(total_notional) if total_notional > 0 else None)
        return out


def _bucket_start_us(ts_us: int) -> int:
    return ts_us - ts_us % BAR_US


def _us_to_dt(ts_us: int) -> datetime:
    return datetime.fromtimestamp(ts_us / 1_000_000, tz=UTC)


def bitget_l2_features(lines, *, asset: str,
                       source_sha256: str) -> list[dict]:
    """Bitget Tardis ``incremental_book_L2`` CSV lines -> feature rows.

    ``lines`` is an iterable of CSV text lines (header first), e.g. an
    open gzip text stream. Rows are consumed in file order; bucket
    assignment uses the exchange timestamp (us epoch). The replayed
    book is sampled on a 5-second grid; a bar's features are the mean
    of its samples (spread also keeps its last sample). A new
    ``is_snapshot`` block replaces the book before its rows apply.
    Bars with no usable sample produce no row.
    """
    reader = csv.reader(lines)
    header = next(reader, None)
    expected = ["exchange", "symbol", "timestamp", "local_timestamp",
                "is_snapshot", "side", "price", "amount"]
    if header != expected:
        raise HistoryImportError(f"Bitget L2 header mismatch: {header!r}")
    book = _TardisBook()
    in_snapshot = False
    # bucket_us -> [sample_count, {feature: [sum, n]}, last_spread]
    buckets: dict[int, list] = {}
    next_sample: int | None = None
    last_ts: int | None = None

    def take_samples(upto_us: int) -> None:
        nonlocal next_sample
        if next_sample is None:
            return
        while next_sample < upto_us:
            state = book.sample()
            if state is not None:
                slot = buckets.setdefault(
                    _bucket_start_us(next_sample), [0, {}, None])
                slot[0] += 1
                for name, value in state.items():
                    if value is None:
                        continue
                    acc = slot[1].setdefault(name, [0.0, 0])
                    acc[0] += value
                    acc[1] += 1
                slot[2] = state["bd_spread_bps_last"]
            next_sample += SAMPLE_US

    for parts in reader:
        if len(parts) != 8:
            raise HistoryImportError("Bitget L2 row is not 8 fields")
        _, symbol, ts_text, _, snap_text, side, price_text, amount_text = parts
        if symbol != f"{asset}USDT":
            raise HistoryImportError(f"Bitget L2 symbol mismatch: {symbol!r}")
        if side not in ("bid", "ask"):
            raise HistoryImportError(f"Bitget L2 side mismatch: {side!r}")
        ts = int(ts_text)
        price = float(price_text)
        amount = float(amount_text)
        if not (math.isfinite(price) and math.isfinite(amount)
                and price > 0 and amount >= 0):
            raise HistoryImportError("Bitget L2 negative/non-finite value")
        if next_sample is None:
            # First grid point at or after the first event: a sample
            # never describes a state from before its own timestamp.
            next_sample = ts - ts % SAMPLE_US
            if next_sample < ts:
                next_sample += SAMPLE_US
        last_ts = ts
        take_samples(ts)
        is_snapshot = snap_text == "true"
        if is_snapshot and not in_snapshot:
            book.clear()
        in_snapshot = is_snapshot
        book.set_level(side, price, amount)
    if last_ts is not None:
        # Flush the grid points up to the last event, nothing beyond:
        # later bars belong to the next day-file, not this one.
        take_samples(last_ts + 1)
    rows = []
    for bucket_us in sorted(buckets):
        count, sums, last_spread = buckets[bucket_us]
        if count <= 0:
            continue
        row = _base_row(
            venue="bitget", asset=asset, contract=f"{asset}USDT",
            source_family="bitget/incremental_book_L2",
            source_sha256=source_sha256,
            bucket_start=_us_to_dt(bucket_us))
        for name, (total, n) in sums.items():
            if name == "bd_spread_bps_last":
                # The instantaneous spread accumulates under its own
                # name in the sampler; the bar mean is bd_spread_bps_mean.
                _set(row, "bd_spread_bps_mean", total / n, "archive")
            else:
                _set(row, name, total / n, "archive")
        _set(row, "bd_spread_bps_last", last_spread, "archive")
        _set(row, "bd_book_samples", int(count), "exact")
        rows.append(row)
    return rows


def iter_bitget_trades(lines) -> list[tuple[int, str, float, float]]:
    """Parse Bitget Tardis ``trades`` CSV lines -> (ts_us, side, price, amount)."""
    reader = csv.reader(lines)
    header = next(reader, None)
    expected = ["exchange", "symbol", "timestamp", "local_timestamp",
                "id", "side", "price", "amount"]
    if header != expected:
        raise HistoryImportError(f"Bitget trades header mismatch: {header!r}")
    trades = []
    for parts in reader:
        if len(parts) != 8:
            raise HistoryImportError("Bitget trades row is not 8 fields")
        ts = int(parts[2])
        side = parts[5]
        if side not in ("buy", "sell"):
            raise HistoryImportError(f"Bitget trades side mismatch: {side!r}")
        price = float(parts[6])
        amount = float(parts[7])
        if not (math.isfinite(price) and math.isfinite(amount)
                and price > 0 and amount >= 0):
            raise HistoryImportError("Bitget trades negative/non-finite value")
        trades.append((ts, side, price, amount))
    trades.sort(key=lambda item: item[0])
    return trades


def bitget_flow_features(trades: list[tuple[int, str, float, float]]) -> dict:
    """Trades -> {bucket_start_us: (bd_flow_imb, bd_vpin)} for one day.

    ``bd_flow_imb`` is the bar's own taker-flow imbalance (no
    calibration, no look-ahead). ``bd_vpin`` is the trailing-50-bucket
    mean absolute volume-bucket imbalance as of bar end (see the
    module docstring for the same-day bucket-size caveat); buckets
    are VPIN_BUCKET_SHARE of the day's total volume, a trade that
    straddles a bucket boundary is split proportionally, and a value
    is emitted only once VPIN_MIN_BUCKETS buckets have completed.
    """
    if not trades:
        return {}
    total_volume = sum(amount for _, _, _, amount in trades)
    if total_volume <= 0:
        return {}
    bucket_volume = total_volume * VPIN_BUCKET_SHARE
    flow: dict[int, list[float]] = {}
    for ts, side, _, amount in trades:
        slot = flow.setdefault(_bucket_start_us(ts), [0.0, 0.0])
        slot[0 if side == "buy" else 1] += amount
    completions: list[tuple[int, float]] = []  # (completion ts, vpin)
    imbalances: list[float] = []
    buy = sell = filled = 0.0
    for ts, side, _, amount in trades:
        remaining = amount
        while remaining > 0:
            room = bucket_volume - filled
            take = min(room, remaining)
            if side == "buy":
                buy += take
            else:
                sell += take
            filled += take
            remaining -= take
            if filled >= bucket_volume:
                imbalances.append(abs(buy - sell) / bucket_volume)
                if len(imbalances) >= VPIN_MIN_BUCKETS:
                    window = imbalances[-VPIN_WINDOW:]
                    completions.append((ts, sum(window) / len(window)))
                buy = sell = filled = 0.0
    out: dict[int, tuple[float | None, float | None]] = {}
    comp_index = 0
    for bucket_us in sorted(flow):
        buy_qty, sell_qty = flow[bucket_us]
        flow_imb = _imbalance(buy_qty, sell_qty)
        bar_end = bucket_us + BAR_US
        vpin = None
        while (comp_index < len(completions)
               and completions[comp_index][0] < bar_end):
            vpin = completions[comp_index][1]
            comp_index += 1
        out[bucket_us] = (flow_imb, vpin)
    return out


def merge_flow_features(rows: list[dict],
                        flow: dict[int, tuple]) -> list[dict]:
    """Attach trades-derived features to Bitget L2 rows by bucket."""
    for row in rows:
        if row["venue"] != "bitget":
            continue
        bucket_us = int(datetime.fromisoformat(
            row["bucket_start"]).timestamp() * 1_000_000)
        values = flow.get(bucket_us)
        if values is None:
            continue
        flow_imb, vpin = values
        _set(row, "bd_flow_imb", flow_imb, "archive")
        _set(row, "bd_vpin", vpin, "archive")
    return rows


# ---------- Gate hourly L2 slices ----------

def gate_slice_features(raw: bytes, *, asset: str, contract: str,
                        source_sha256: str) -> list[dict]:
    """Gate ``orderbooks_slice`` hour (.gz JSON lines) -> feature rows.

    Each line is one full top-10 snapshot (``asks``/``bids`` arrays of
    {s, p}, best-first). Features per 5-minute bucket are means over
    the snapshots inside it. Only unit-free quantities are emitted:
    sizes are unverified-unit contracts (the slice receipts say so),
    so band notionals and depth beyond the top 10 are unavailable --
    the top 10 spans ~1 bp on the probed BTC slice, far inside the
    narrowest band, so band features would be fabrication.
    """
    try:
        text = gzip.decompress(raw).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HistoryImportError("Gate slice is not gzip JSON lines") from exc
    buckets: dict[int, list] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            snap = json.loads(line)
            ts = float(snap["current"])
            asks = snap["asks"]
            bids = snap["bids"]
            ask_px = [float(level["p"]) for level in asks]
            bid_px = [float(level["p"]) for level in bids]
            ask_qty = [float(level["s"]) for level in asks]
            bid_qty = [float(level["s"]) for level in bids]
        except (KeyError, TypeError, ValueError) as exc:
            raise HistoryImportError("Gate slice snapshot malformed") from exc
        if not ask_px or not bid_px or bid_px[0] >= ask_px[0]:
            continue
        mid = (bid_px[0] + ask_px[0]) / 2.0
        bucket_us = _bucket_start_us(int(ts * 1_000_000))
        slot = buckets.setdefault(bucket_us, [0, {}, None])
        slot[0] += 1
        values = {
            "bd_spread_bps_last": (ask_px[0] - bid_px[0]) / mid * 10_000.0,
            "bd_imb_top5": _imbalance(sum(bid_qty[:5]), sum(ask_qty[:5])),
            "bd_imb_top10": _imbalance(sum(bid_qty[:10]), sum(ask_qty[:10])),
        }
        for name, value in values.items():
            if value is None:
                continue
            acc = slot[1].setdefault(name, [0.0, 0])
            acc[0] += value
            acc[1] += 1
        slot[2] = values["bd_spread_bps_last"]
    rows = []
    for bucket_us in sorted(buckets):
        count, sums, last_spread = buckets[bucket_us]
        row = _base_row(
            venue="gate", asset=asset, contract=contract,
            source_family="gate/orderbooks_slice",
            source_sha256=source_sha256,
            bucket_start=_us_to_dt(bucket_us))
        spread_acc = sums.get("bd_spread_bps_last")
        if spread_acc is not None:
            _set(row, "bd_spread_bps_mean", spread_acc[0] / spread_acc[1],
                 "archive")
        _set(row, "bd_spread_bps_last", last_spread, "archive")
        for name in ("bd_imb_top5", "bd_imb_top10"):
            acc = sums.get(name)
            if acc is not None:
                _set(row, name, acc[0] / acc[1], "archive")
        _set(row, "bd_book_samples", int(count), "exact")
        rows.append(row)
    return rows


# ---------- frame rendering ----------

def rows_to_frame(rows: list[dict]):
    """Rows -> trainer-shaped DataFrame indexed by bar close.

    Columns are exactly ``FEATURES`` (float, NaN where a feature is
    unavailable); the index is each row's ``available_after``
    (bucket start + 5 m), i.e. the close of the 5-minute bar the
    features describe. Duplicate closes raise -- a stream's bars are
    unique or the input is wrong.
    """
    import pandas as pd

    records = {}
    for row in rows:
        close = pd.Timestamp(row["available_after"])
        if close in records:
            raise HistoryImportError(
                f"duplicate depth-feature bar close: {close}")
        records[close] = [row["features"].get(name) for name in FEATURES]
    frame = pd.DataFrame.from_dict(records, orient="index",
                                   columns=list(FEATURES), dtype=float)
    frame.index.name = "time"
    return frame.sort_index()


def main(argv: list[str] | None = None) -> int:
    """Convert one estate file to depth-feature NDJSON on stdout."""
    import argparse
    import hashlib

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_bin = sub.add_parser("binance-bookdepth")
    p_bin.add_argument("path", type=Path)
    p_bin.add_argument("--asset", required=True,
                       choices=["BTC", "ETH", "SOL", "XRP"])
    p_bit = sub.add_parser("bitget-l2")
    p_bit.add_argument("path", type=Path)
    p_bit.add_argument("--asset", required=True,
                       choices=["BTC", "ETH", "SOL", "XRP"])
    p_bit.add_argument("--trades", type=Path, default=None)
    p_gate = sub.add_parser("gate-slice")
    p_gate.add_argument("path", type=Path)
    p_gate.add_argument("--asset", required=True,
                        choices=["BTC", "ETH", "SOL", "XRP"])
    p_gate.add_argument("--contract", required=True)
    args = parser.parse_args(argv)
    raw = args.path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if args.command == "binance-bookdepth":
        rows = binance_bookdepth_features(raw, asset=args.asset,
                                          source_sha256=digest)
    elif args.command == "bitget-l2":
        with gzip.open(args.path, "rt", encoding="utf-8", newline="") as fh:
            rows = bitget_l2_features(fh, asset=args.asset,
                                      source_sha256=digest)
        if args.trades is not None:
            with gzip.open(args.trades, "rt", encoding="utf-8",
                           newline="") as fh:
                flow = bitget_flow_features(iter_bitget_trades(fh))
            rows = merge_flow_features(rows, flow)
    else:
        rows = gate_slice_features(raw, asset=args.asset,
                                   contract=args.contract,
                                   source_sha256=digest)
    for row in rows:
        print(json.dumps(row, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
