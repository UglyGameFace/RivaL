"""Polymarket US Up/Down baseline issuance (PMUS lane, Slice 2).

Baseline/control issuance mirroring ``stock_calls.py`` structurally
and the baseline-rework discipline: the market's own price at issuance
is frozen on the call row (``market_price_at_issue``) and the feature
vector that produced the fair value is frozen with it
(``features_json`` + sha256), so grading never needs the raw snapshots
back and nothing is ever backfilled.

The baseline model ``pmus-baseline-v1`` is a deterministic
digital-option fair value, no LLM anywhere:

    P(Up) = N(d),  d = (ln(S / K) - 0.5 * sigma_t^2) / sigma_t
    sigma_t = sigma_per_sqrt_second * sqrt(seconds_to_window_end)

with zero drift, ``S`` the latest stored underlying proxy level at or
before issuance, ``K`` the market's stored ``price_to_beat`` (the
venue's own start value from ``assetPriceTerms``, never computed
locally), and sigma the trailing realized volatility of the proxy
underlying's stored snapshots: the sample stdev of log returns scaled
by the square root of their time gaps, requiring at least
``MIN_VOL_SAMPLES`` returns -- with fewer, vol is unmeasurable and the
market is skipped, never fabricated.

One call per market (``UNIQUE (market_key, model)``), issued at the
first eligible capture at or after ``window_start + 60s`` and at least
60s before ``window_end``. 5m markets will often miss that band --
the gate's coverage leg records that honestly. The direction is Up
when fair value >= 0.5; the edge against the market is computed at
grading time, not used as an issuance filter.

``reference_kind`` is recorded per call from the proxy actually used:
``coinbase_spot_proxy`` for crypto (Coinbase spot standing in for the
licensed BRTI pin) and ``yahoo_futures`` for WTI/natural gas.

Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import math
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder, reference_kind

_LOG = logging.getLogger(__name__)

MODEL = "pmus-baseline-v1"
MIN_VOL_SAMPLES = 20
ISSUE_DELAY_SECONDS = 60
MIN_REMAINING_SECONDS = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_pmus_calls (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    model TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_up DOUBLE PRECISION NOT NULL,
    probability DOUBLE PRECISION NOT NULL,
    market_price_at_issue DOUBLE PRECISION NOT NULL,
    price_kind TEXT NOT NULL,
    price_to_beat DOUBLE PRECISION NOT NULL,
    underlying_level DOUBLE PRECISION NOT NULL,
    reference_kind TEXT NOT NULL,
    features_json TEXT,
    features_sha256 TEXT,
    UNIQUE (market_key, model)
);
CREATE INDEX IF NOT EXISTS idx_pmus_calls_market
    ON rival_pmus_calls (market_key);
"""

_CALL_COLUMNS = (
    "market_key", "model", "issued_at", "direction", "probability_up",
    "probability", "market_price_at_issue", "price_kind",
    "price_to_beat", "underlying_level", "reference_kind",
    "features_json", "features_sha256",
)


# ---------------------------------------------------------------------------
# Fair value (pure)
# ---------------------------------------------------------------------------


def normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def digital_fair_value(*, level: float, strike: float,
                       sigma_per_sqrt_second: float,
                       seconds_to_end: float) -> float:
    """P(end >= strike) for a zero-drift lognormal underlying."""
    if level <= 0 or strike <= 0:
        raise ValueError("level and strike must be positive")
    sigma_t = sigma_per_sqrt_second * math.sqrt(max(seconds_to_end, 0.0))
    if sigma_t <= 0:
        return 1.0 if level > strike else 0.0 if level < strike else 0.5
    d = (math.log(level / strike) - 0.5 * sigma_t * sigma_t) / sigma_t
    return min(1.0, max(0.0, normal_cdf(d)))


def realized_vol_per_sqrt_second(
        samples: list[tuple[datetime, float]]) -> float | None:
    """Trailing realized vol from stored underlying snapshots.

    Each consecutive pair contributes its log return scaled by
    1/sqrt(gap seconds); the sample stdev of those scaled returns is
    the per-sqrt-second vol. None with fewer than MIN_VOL_SAMPLES
    usable returns -- vol is then unmeasurable and no call issues.
    """
    ordered = sorted(samples)
    scaled: list[float] = []
    for (t0, level0), (t1, level1) in itertools.pairwise(ordered):
        gap = (t1 - t0).total_seconds()
        if gap <= 0 or level0 <= 0 or level1 <= 0:
            continue
        scaled.append(math.log(level1 / level0) / math.sqrt(gap))
    if len(scaled) < MIN_VOL_SAMPLES:
        return None
    mean = sum(scaled) / len(scaled)
    variance = sum((r - mean) ** 2 for r in scaled) / (len(scaled) - 1)
    return math.sqrt(variance)


def _parse_time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return at.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def issue_eligible(market: dict, moment: datetime) -> bool:
    """True inside [window_start+60s, window_end-60s] for ``market``."""
    start = _parse_time(market.get("window_start"))
    end = _parse_time(market.get("window_end"))
    if start is None or end is None:
        return False
    return (moment.timestamp() >= start.timestamp() + ISSUE_DELAY_SECONDS
            and end.timestamp() - moment.timestamp() >= MIN_REMAINING_SECONDS)


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


class PmusCalls:
    """Baseline Up/Down issuance into ``rival_pmus_calls``."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._recorder = PmusUpDownRecorder(store)

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            self._recorder.initialize()
            with self.store.connect() as conn:
                conn.executescript(self._schema())
            self._ready = True

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return _SCHEMA.replace(
            "call_id INTEGER PRIMARY KEY", f"call_id {auto_id}")

    # -- stored-data reads ---------------------------------------------------

    def _open_markets(self, now: datetime) -> list[dict]:
        """Markets whose window has not ended and have no call yet."""
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_pmus_markets m WHERE NOT EXISTS ("
                " SELECT 1 FROM rival_pmus_calls c WHERE c.market_key = "
                " m.market_key AND c.model = ?) ORDER BY m.market_key",
                (MODEL,))]
        return [r for r in rows
                if (end := _parse_time(r["window_end"])) is not None
                and end > now]

    def _market_price_at(self, market_key: int, moment: datetime):
        """(price, kind) from the latest BBO snapshot at/before moment.

        Mid when both sides are present, else the last traded price;
        (None, None) when neither exists -- skipped, never invented.
        """
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT best_bid, best_ask, last_price FROM "
                "rival_pmus_market_snapshots WHERE market_key=? AND "
                "snapshot_at<=? ORDER BY snapshot_at DESC LIMIT 1",
                (market_key, _iso(moment))).fetchone()
        if row is None:
            return None, None
        item = dict(row)
        if item["best_bid"] is not None and item["best_ask"] is not None:
            return (float(item["best_bid"]) + float(item["best_ask"])) / 2.0, "mid"
        if item["last_price"] is not None:
            return float(item["last_price"]), "last"
        return None, None

    def _underlying_samples(self, asset: str, moment: datetime,
                            *, limit: int = 500) -> list[tuple[datetime, float]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT snapshot_at, level FROM "
                "rival_pmus_underlying_snapshots WHERE asset=? AND "
                "snapshot_at<=? ORDER BY snapshot_at DESC LIMIT ?",
                (asset, _iso(moment), limit)).fetchall()
        samples = []
        for raw in rows:
            item = dict(raw)
            stamp = _parse_time(item["snapshot_at"])
            if stamp is not None:
                samples.append((stamp, float(item["level"])))
        return samples

    # -- issuance ---------------------------------------------------------------

    def _record(self, values: tuple) -> bool:
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_calls ("
                + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _CALL_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                values).fetchall()
        return bool(landed)

    async def issue(self, *, now: datetime) -> dict:
        """Issue one baseline call per eligible open market."""
        self.initialize()
        receipt: dict = {"issued": 0, "skipped": {}}
        markets = await asyncio.to_thread(self._open_markets, now)
        vol_cache: dict[str, float | None] = {}
        level_cache: dict[str, float | None] = {}
        for market in markets:
            slug = market["slug"]

            def skip(reason: str, _slug=slug) -> None:
                receipt["skipped"][_slug] = reason

            if not issue_eligible(market, now):
                skip("outside_issue_window")
                continue
            price, kind = await asyncio.to_thread(
                self._market_price_at, market["market_key"], now)
            if price is None:
                skip("no_market_price")
                continue
            asset = market["asset"]
            if asset not in vol_cache:
                samples = await asyncio.to_thread(
                    self._underlying_samples, asset, now)
                vol_cache[asset] = realized_vol_per_sqrt_second(samples)
                # Samples arrive newest-first (DESC read): the level is
                # the newest sample.
                level_cache[asset] = samples[0][1] if samples else None
            sigma = vol_cache[asset]
            level = level_cache[asset]
            if level is None:
                skip("no_underlying_level")
                continue
            if sigma is None:
                skip("vol_unmeasurable")
                continue
            end = _parse_time(market["window_end"])
            seconds = max(0.0, (end - now).total_seconds())
            strike = float(market["price_to_beat"])
            prob_up = digital_fair_value(
                level=level, strike=strike,
                sigma_per_sqrt_second=float(sigma), seconds_to_end=seconds)
            kind_ref = ("coinbase_spot_proxy"
                        if reference_kind(asset) == "spot_proxy_not_brti"
                        else "yahoo_futures")
            features = {
                "asset": asset, "family": market["family"],
                "horizon": market["horizon"], "level": level,
                "price_to_beat": strike, "reference_kind": kind_ref,
                "sigma_per_sqrt_second": float(sigma),
                "seconds_to_end": seconds, "market_price_kind": kind,
                "index_symbol": market.get("index_symbol"),
            }
            features_json = json.dumps(features, sort_keys=True)
            landed = await asyncio.to_thread(self._record, (
                market["market_key"], MODEL, _iso(now),
                "up" if prob_up >= 0.5 else "down", prob_up,
                prob_up if prob_up >= 0.5 else 1.0 - prob_up,
                price, kind, strike, level, kind_ref, features_json,
                hashlib.sha256(features_json.encode()).hexdigest()))
            if landed:
                receipt["issued"] += 1
            else:
                skip("already_issued")
        return receipt

    # -- reads ---------------------------------------------------------------------

    def calls(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_pmus_calls ORDER BY call_id")]


__all__ = [
    "MIN_VOL_SAMPLES",
    "MODEL",
    "PmusCalls",
    "digital_fair_value",
    "issue_eligible",
    "normal_cdf",
    "realized_vol_per_sqrt_second",
]
