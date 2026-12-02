"""Polymarket US weather baseline issuance (PMUS weather lane, Slice 4).

Baseline/control issuance mirroring ``pmus_calls.py``: the market's
own price at issuance is frozen on the call row and the feature
vector that produced the probability is frozen with it
(``features_json`` + sha256), so grading never needs the raw
snapshots back and nothing is ever backfilled.

The baseline model ``pmus-weather-baseline-v1`` is deterministic, no
LLM anywhere. For a market's bucket [low, high] (inclusive whole
degrees F, either end open) the Yes probability is the mass of a
normal forecast distribution inside the bucket, with the standard
continuity correction for whole-degree settlement values:

    P(Yes) = Phi((high + 0.5 - mu) / sigma) - Phi((low - 0.5 - mu) / sigma)

- ``mu`` = the latest stored NWS gridpoint forecast daily high/low
  for the market's station and local date, plus a station bias.
- The bias is MEASURED from this lane's own graded history: for each
  decisive graded market at the station/kind, the settled value is
  estimated by its winning bucket's midpoint (open-ended winning
  buckets are excluded -- no midpoint exists), and the bias is the
  mean of (settled estimate - forecast value frozen on that call).
  With fewer than ``MIN_BIAS_SAMPLES`` such rows the bias is 0.0 and
  the feature row says so (``bias_source = "none_below_min_samples"``).
  This is the climate-report-vs-forecast gap the N2 work measured
  (the climate-report value is a 1-minute-reading maximum, the
  forecast an hourly gridpoint value); it is measured here per
  station from US-lane rows only, never imported from N2.
- ``sigma`` = the spread of successive stored forecast values for the
  same station/kind/target date (forecast-revision stdev), floored
  at ``MIN_SIGMA_F``; with fewer than 2 revisions the recorded
  default ``DEFAULT_SIGMA_F`` is used and named in the features.

One call per market (``UNIQUE (market_key, model)`` -- each market
is a single city-date bucket, so this is also at most one call per
market per day), issued only inside a fixed morning-ET window on
the day before the market's local date: 07:00-11:00 ET
(12:00-16:00 UTC during EST; the window is computed in ET, so it
tracks DST). No market price (empty BBO and no last price) or no
forecast means no call -- skipped, never invented.

Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import statistics
import threading
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder

_LOG = logging.getLogger(__name__)

MODEL = "pmus-weather-baseline-v1"
ET = ZoneInfo("America/New_York")
ISSUE_START_ET = time(7, 0)
ISSUE_END_ET = time(11, 0)
MIN_SIGMA_F = 1.0
DEFAULT_SIGMA_F = 2.5
MIN_BIAS_SAMPLES = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_pmus_weather_calls (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    model TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_yes DOUBLE PRECISION NOT NULL,
    probability DOUBLE PRECISION NOT NULL,
    market_price_at_issue DOUBLE PRECISION NOT NULL,
    price_kind TEXT NOT NULL,
    forecast_value_f DOUBLE PRECISION NOT NULL,
    sigma_f DOUBLE PRECISION NOT NULL,
    bias_f DOUBLE PRECISION NOT NULL,
    features_json TEXT,
    features_sha256 TEXT,
    UNIQUE (market_key, model)
);
CREATE INDEX IF NOT EXISTS idx_pmus_weather_calls_market
    ON rival_pmus_weather_calls (market_key);
"""

_CALL_COLUMNS = (
    "market_key", "model", "issued_at", "direction", "probability_yes",
    "probability", "market_price_at_issue", "price_kind",
    "forecast_value_f", "sigma_f", "bias_f", "features_json",
    "features_sha256",
)


# ---------------------------------------------------------------------------
# Bucket probability (pure)
# ---------------------------------------------------------------------------


def normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def bucket_probability(*, mean_f: float, sigma_f: float,
                       bucket_low_f: int | None,
                       bucket_high_f: int | None) -> float:
    """P(settled whole-degree value lands in the inclusive bucket)."""
    if sigma_f <= 0:
        raise ValueError("sigma_f must be positive")
    upper = (1.0 if bucket_high_f is None else
             normal_cdf((bucket_high_f + 0.5 - mean_f) / sigma_f))
    lower = (0.0 if bucket_low_f is None else
             normal_cdf((bucket_low_f - 0.5 - mean_f) / sigma_f))
    return min(1.0, max(0.0, upper - lower))


def issue_window(local_date: str) -> tuple[datetime, datetime]:
    """The fixed morning-ET issuance window for one local date.

    07:00-11:00 ET on the day BEFORE the market's local date, so the
    call is a day-ahead forecast call for every city.
    """
    day = datetime.fromisoformat(local_date).date() - timedelta(days=1)
    start = datetime.combine(day, ISSUE_START_ET, tzinfo=ET)
    end = datetime.combine(day, ISSUE_END_ET, tzinfo=ET)
    return start.astimezone(UTC), end.astimezone(UTC)


def issue_eligible(market: dict, moment: datetime) -> bool:
    start, end = issue_window(str(market.get("local_date")))
    return start <= moment.astimezone(UTC) < end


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


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


class PmusWeatherCalls:
    """Baseline weather issuance into ``rival_pmus_weather_calls``."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._recorder = PmusWeatherRecorder(store)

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
        """Markets in/near their issue window with no call yet."""
        self.initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_pmus_weather_markets m WHERE NOT "
                "EXISTS (SELECT 1 FROM rival_pmus_weather_calls c WHERE "
                "c.market_key = m.market_key AND c.model = ?) "
                "ORDER BY m.market_key", (MODEL,))]
        return [r for r in rows if issue_eligible(r, now)]

    def _market_price_at(self, market_key: int, moment: datetime):
        """(price, kind): BBO mid, else last price, else (None, None)."""
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT best_bid, best_ask, last_price FROM "
                "rival_pmus_weather_market_snapshots WHERE market_key=? "
                "AND snapshot_at<=? ORDER BY snapshot_at DESC LIMIT 1",
                (market_key, _iso(moment))).fetchone()
        if row is None:
            return None, None
        item = dict(row)
        if item["best_bid"] is not None and item["best_ask"] is not None:
            return (float(item["best_bid"]) + float(item["best_ask"])) / 2.0, "mid"
        if item["last_price"] is not None:
            return float(item["last_price"]), "last"
        return None, None

    def _forecast(self, station: str, kind: str, target_date: str,
                  moment: datetime) -> dict | None:
        """Latest forecast + revision spread for one station/date/kind.

        Returns {"value_f", "sigma_f", "sigma_source", "snapshot_at",
        "source"} or None when no forecast row exists at/before moment.
        """
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT snapshot_at, value_f, source FROM "
                "rival_pmus_weather_forecast_snapshots WHERE station=? "
                "AND kind=? AND target_date=? AND snapshot_at<=? "
                "ORDER BY snapshot_at DESC",
                (station, kind, target_date, _iso(moment)))]
        if not rows:
            return None
        values = [float(r["value_f"]) for r in rows]
        if len(values) >= 2:
            sigma = max(MIN_SIGMA_F, statistics.pstdev(values))
            sigma_source = "forecast_revisions"
        else:
            sigma = DEFAULT_SIGMA_F
            sigma_source = "default_below_min_revisions"
        latest = rows[0]
        return {"value_f": values[0], "sigma_f": sigma,
                "sigma_source": sigma_source,
                "snapshot_at": latest["snapshot_at"],
                "source": latest["source"]}

    def _station_bias(self, station: str, kind: str) -> tuple[float, int, str]:
        """Measured station bias from this lane's own graded calls.

        (bias_f, samples, source). The settled value of a decisive
        graded call is estimated by the midpoint of the bucket that
        WON (the call's own bucket when the venue result is Yes, the
        complement is unknowable for a No -- so only Yes-winning
        buckets with both bounds contribute). Below MIN_BIAS_SAMPLES
        the bias is 0.0 and the source names that honestly.
        """
        try:
            with self.store.connect() as conn:
                rows = [dict(r) for r in conn.execute(
                    "SELECT m.bucket_low_f, m.bucket_high_f, "
                    "c.forecast_value_f FROM rival_pmus_weather_calls c "
                    "JOIN rival_pmus_weather_markets m "
                    "ON m.market_key = c.market_key "
                    "JOIN rival_pmus_weather_grades g "
                    "ON g.call_id = c.call_id "
                    "WHERE m.station=? AND m.kind=? "
                    "AND g.venue_result='Yes' "
                    "AND m.bucket_low_f IS NOT NULL "
                    "AND m.bucket_high_f IS NOT NULL", (station, kind))]
        except Exception:  # noqa: BLE001 - grades table not created yet
            return 0.0, 0, "none_below_min_samples"
        diffs = [((float(r["bucket_low_f"]) + float(r["bucket_high_f"])) / 2.0
                  - float(r["forecast_value_f"])) for r in rows]
        if len(diffs) < MIN_BIAS_SAMPLES:
            return 0.0, len(diffs), "none_below_min_samples"
        return sum(diffs) / len(diffs), len(diffs), "graded_bucket_midpoints"

    # -- issuance ---------------------------------------------------------------

    def _record(self, values: tuple) -> bool:
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_weather_calls ("
                + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _CALL_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                values).fetchall()
        return bool(landed)

    async def issue(self, *, now: datetime) -> dict:
        """Issue one baseline call per eligible market in its window."""
        self.initialize()
        receipt: dict = {"issued": 0, "skipped": {}}
        markets = await asyncio.to_thread(self._open_markets, now)
        bias_cache: dict[tuple[str, str], tuple[float, int, str]] = {}
        for market in markets:
            slug = market["slug"]

            def skip(reason: str, _slug=slug) -> None:
                receipt["skipped"][_slug] = reason

            price, kind = await asyncio.to_thread(
                self._market_price_at, market["market_key"], now)
            if price is None:
                skip("no_market_price")
                continue
            forecast = await asyncio.to_thread(
                self._forecast, market["station"], market["kind"],
                market["local_date"], now)
            if forecast is None:
                skip("no_forecast")
                continue
            key = (market["station"], market["kind"])
            if key not in bias_cache:
                bias_cache[key] = await asyncio.to_thread(
                    self._station_bias, *key)
            bias_f, bias_n, bias_source = bias_cache[key]
            mean_f = forecast["value_f"] + bias_f
            prob_yes = bucket_probability(
                mean_f=mean_f, sigma_f=forecast["sigma_f"],
                bucket_low_f=market["bucket_low_f"],
                bucket_high_f=market["bucket_high_f"])
            features = {
                "city": market["city"], "kind": market["kind"],
                "station": market["station"],
                "local_date": market["local_date"],
                "bucket_low_f": market["bucket_low_f"],
                "bucket_high_f": market["bucket_high_f"],
                "forecast_value_f": forecast["value_f"],
                "forecast_source": forecast["source"],
                "forecast_snapshot_at": forecast["snapshot_at"],
                "bias_f": bias_f, "bias_samples": bias_n,
                "bias_source": bias_source,
                "sigma_f": forecast["sigma_f"],
                "sigma_source": forecast["sigma_source"],
                "mean_f": mean_f, "market_price_kind": kind,
                "settlement_source": market["settlement_source"],
            }
            features_json = json.dumps(features, sort_keys=True)
            landed = await asyncio.to_thread(self._record, (
                market["market_key"], MODEL, _iso(now),
                "yes" if prob_yes >= 0.5 else "no", prob_yes,
                prob_yes if prob_yes >= 0.5 else 1.0 - prob_yes,
                price, kind, forecast["value_f"], forecast["sigma_f"],
                bias_f, features_json,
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
                "SELECT * FROM rival_pmus_weather_calls ORDER BY call_id")]


__all__ = [
    "DEFAULT_SIGMA_F",
    "MIN_BIAS_SAMPLES",
    "MODEL",
    "PmusWeatherCalls",
    "bucket_probability",
    "issue_eligible",
    "issue_window",
    "normal_cdf",
]
