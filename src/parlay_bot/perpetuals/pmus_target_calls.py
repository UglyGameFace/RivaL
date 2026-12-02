"""PMUS price-target baseline issuance (Slice 5, model
``pmus-target-baseline-v1``).

Method, honestly labelled: the new US registration ADOPTS N1's Kou
(2002) options-implied method shape (ALIGNMENT section 3), but no
Kou calibration code exists anywhere in this repo (measured by
search at build time: the N1 forward arm records Deribit surfaces
for a future evaluator and ships no calibrator, and the only
in-repo first-passage math is candle-barrier tracing, not a
risk-neutral barrier price). This baseline therefore implements
the Kou family member that the recorded surface can actually
support today and labels it exactly, per row, in ``features_json``:

- ``method = "kou_lite_gbm_first_passage_atm_iv"``
- ``kou_full_calibration = False``, ``jump_intensity = 0.0``

That is the Kou (2002) double-exponential jump-diffusion with the
jump intensity at zero -- i.e. geometric Brownian motion -- whose
volatility is the at-the-money implied volatility read off the
lane's own Deribit surface snapshot (the expiry nearest the
market's window end). The surface IV already embeds the market's
jump premium in the ATM quote; what is NOT claimed is a fitted
DEJD (no lambda / eta / p estimation). A future challenger that
fits the full Kou parameters must register as a new model, never
as a silent change to this baseline.

First-passage (one-touch) probability under drifted Brownian
motion for the log price, by the reflection principle. With
h = ln(barrier / spot) > 0, log-drift nu = -sigma^2 / 2 (zero
risk-free rate, zero dividend -- recorded in features), and
T in years:

    P(hit up barrier before T)
        = N((nu T - h) / (sigma sqrt(T)))
          + exp(2 nu h / sigma^2) * N((-h - nu T) / (sigma sqrt(T)))

The down-barrier form is the same function applied to the mirrored
process. Spot is the surface snapshot's own index/underlying print
(the Deribit index tracks the same complex of venues the RTI
aggregates; it is a model input, never a settlement source --
grading reads only the venue's published result).

Call rule (frozen by the registration; ALIGNMENT section 3):
``wedge = market Yes price - model P(Yes)``; a call issues on the
CHEAP side only when ``|wedge| >= 0.03`` AND ``|wedge| - fee >=
0.02``, where ``fee = fee_coefficient * p * (1 - p)`` from the
market's OWN stored ``feeCoefficient`` and the frozen Yes price p
(the PMUS taker formula used across this lane). A market whose
stored coefficient is missing cannot be checked against the
net-of-fee bar and never issues. At most one call per contract per
UTC day (``UNIQUE (market_key, model, issue_day)``).

Evidence-base honesty: N1's BTC-EOD arm (daily OptionsDX grid,
BTC-only) was KILLed on its frozen floors in 2026-11 -- floors met
(525 calls / 64 contracts / 179 days), legs 1-2 failed. That arm's
result is part of this family's evidence base; it does not transfer
to or from this US registration, and it is cited here so the prior
is on the record, not buried.

The market price and the full feature vector are frozen on the
call row (``features_json`` + sha256); grading never re-reads raw
snapshots and nothing is backfilled. Calls-only: no order is ever
placed from this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.pmus_calls import normal_cdf
from parlay_bot.perpetuals.pmus_targets import PmusTargetsRecorder

_LOG = logging.getLogger(__name__)

MODEL = "pmus-target-baseline-v1"
METHOD = "kou_lite_gbm_first_passage_atm_iv"
MIN_WEDGE = 0.03
MIN_WEDGE_NET = 0.02
SURFACE_MAX_AGE = timedelta(hours=3)
SECONDS_PER_YEAR = 365.25 * 86400.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_pmus_target_calls (
    call_id INTEGER PRIMARY KEY,
    market_key INTEGER NOT NULL,
    model TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    issue_day TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_yes DOUBLE PRECISION NOT NULL,
    probability DOUBLE PRECISION NOT NULL,
    market_price_at_issue DOUBLE PRECISION NOT NULL,
    price_kind TEXT NOT NULL,
    strike DOUBLE PRECISION NOT NULL,
    underlying_level DOUBLE PRECISION NOT NULL,
    surface_snapshot_at TEXT,
    method TEXT NOT NULL,
    features_json TEXT,
    features_sha256 TEXT,
    UNIQUE (market_key, model, issue_day)
);
CREATE INDEX IF NOT EXISTS idx_pmus_target_calls_market
    ON rival_pmus_target_calls (market_key);
"""

_CALL_COLUMNS = (
    "market_key", "model", "issued_at", "issue_day", "direction",
    "probability_yes", "probability", "market_price_at_issue",
    "price_kind", "strike", "underlying_level", "surface_snapshot_at",
    "method", "features_json", "features_sha256",
)


# ---------------------------------------------------------------------------
# One-touch math (pure)
# ---------------------------------------------------------------------------


def _hit_probability_up(h: float, nu: float, sigma: float,
                        years: float) -> float:
    """P(a drifted BM with log-drift nu first reaches +h by T)."""
    root = sigma * math.sqrt(years)
    return (normal_cdf((nu * years - h) / root)
            + math.exp(2.0 * nu * h / (sigma * sigma))
            * normal_cdf((-h - nu * years) / root))


def one_touch_probability(*, spot: float, barrier: float, sigma: float,
                          years: float, direction: str) -> float:
    """Risk-neutral one-touch probability under GBM (Kou lambda=0).

    ``sigma`` is the annualized implied volatility as a fraction.
    A barrier already reached prices at 1.0; a non-positive horizon
    or volatility prices an unreached barrier at 0.0.
    """
    if spot <= 0 or barrier <= 0:
        raise ValueError("spot and barrier must be positive")
    if direction not in ("up", "down"):
        raise ValueError("direction must be 'up' or 'down'")
    if direction == "up" and spot >= barrier:
        return 1.0
    if direction == "down" and spot <= barrier:
        return 1.0
    if sigma <= 0 or years <= 0:
        return 0.0
    nu = -0.5 * sigma * sigma
    if direction == "up":
        prob = _hit_probability_up(math.log(barrier / spot), nu, sigma, years)
    else:
        prob = _hit_probability_up(math.log(spot / barrier), -nu, sigma, years)
    return min(1.0, max(0.0, prob))


def fee_amount(fee_coefficient: float | None, price: float) -> float | None:
    """The PMUS taker fee at a frozen price; None when unmeasured."""
    if fee_coefficient is None:
        return None
    return float(fee_coefficient) * price * (1.0 - price)


def call_decision(*, wedge: float, fee: float | None) -> str | None:
    """The cheap side to call ('yes'/'no'), or None under the bar.

    wedge > 0 means the market prices Yes above the model, so the
    cheap side is No; wedge < 0 makes Yes the cheap side.
    """
    if fee is None:
        return None
    # 1e-9 tolerance so a wedge stated at exactly the bar (0.03 with
    # a 0.01 fee) is not lost to binary floating-point subtraction.
    if (abs(wedge) < MIN_WEDGE - 1e-9
            or abs(wedge) - fee < MIN_WEDGE_NET - 1e-9):
        return None
    return "no" if wedge > 0 else "yes"


def atm_implied_vol(rows: list[dict], *, spot: float,
                    window_end: datetime) -> dict | None:
    """ATM IV (fraction) from one surface snapshot's rows.

    Expiry choice: the earliest expiry at or after the market's
    window end, else the latest expiry on the snapshot. The ATM
    strike is the listed strike nearest spot; the IV is the mean
    mark IV (Deribit quotes IV in percent) over that strike's rows.
    Returns {"sigma", "expiry_at", "strike", "rows"} or None.
    """
    by_expiry: dict[str, list[dict]] = {}
    for row in rows:
        by_expiry.setdefault(str(row["expiry_at"]), []).append(row)
    if not by_expiry:
        return None
    expiries = sorted(by_expiry)
    chosen = next((e for e in expiries
                   if _parse_time(e) is not None
                   and _parse_time(e) >= window_end), expiries[-1])
    expiry_rows = by_expiry[chosen]
    strike = min((float(r["strike"]) for r in expiry_rows),
                 key=lambda k: abs(k - spot))
    ivs = [float(r["mark_iv"]) for r in expiry_rows
           if float(r["strike"]) == strike]
    if not ivs:
        return None
    return {"sigma": (sum(ivs) / len(ivs)) / 100.0,
            "expiry_at": chosen, "strike": strike, "rows": len(ivs)}


def surface_spot(rows: list[dict]) -> float | None:
    """The snapshot's spot print: index price preferred, else underlying."""
    for field in ("index_price", "underlying_price"):
        values = sorted(float(r[field]) for r in rows
                        if r.get(field) is not None)
        if values:
            return values[len(values) // 2]
    return None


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


class PmusTargetCalls:
    """Baseline one-touch issuance into ``rival_pmus_target_calls``."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._recorder = PmusTargetsRecorder(store)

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
        """Markets inside their window with no call yet today (UTC)."""
        self.initialize()
        day = now.astimezone(UTC).date().isoformat()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.* FROM rival_pmus_target_markets m WHERE "
                "NOT EXISTS (SELECT 1 FROM rival_pmus_target_calls c "
                "WHERE c.market_key = m.market_key AND c.model = ? "
                "AND c.issue_day = ?) ORDER BY m.market_key",
                (MODEL, day))]
        open_rows = []
        for row in rows:
            start = _parse_time(row["window_start"])
            end = _parse_time(row["window_end"])
            if start is not None and end is not None and start <= now < end:
                open_rows.append(row)
        return open_rows

    def _market_price_at(self, market_key: int, moment: datetime):
        """(Yes price, kind) from the latest BBO snapshot at/before moment."""
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT best_bid, best_ask, last_price FROM "
                "rival_pmus_target_snapshots WHERE market_key=? AND "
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

    def _latest_surface(self, asset: str, moment: datetime):
        """(snapshot_at, rows) of the newest surface at/before moment."""
        with self.store.connect() as conn:
            head = conn.execute(
                "SELECT MAX(snapshot_at) AS stamp FROM "
                "rival_pmus_target_surface_snapshots WHERE asset=? "
                "AND snapshot_at<=?", (asset, _iso(moment))).fetchone()
            stamp = dict(head)["stamp"] if head is not None else None
            if stamp is None:
                return None, []
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM rival_pmus_target_surface_snapshots "
                "WHERE asset=? AND snapshot_at=? ORDER BY strike",
                (asset, stamp))]
        return stamp, rows

    # -- issuance ---------------------------------------------------------------

    def _record(self, values: tuple) -> bool:
        with self._lock, self.store.connect() as conn:
            landed = conn.execute(
                "INSERT INTO rival_pmus_target_calls ("
                + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _CALL_COLUMNS)
                + ") ON CONFLICT DO NOTHING RETURNING market_key",
                values).fetchall()
        return bool(landed)

    async def issue(self, *, now: datetime) -> dict:
        """Issue at most one qualifying call per contract for this UTC day."""
        self.initialize()
        receipt: dict = {"issued": 0, "skipped": {}}
        markets = await asyncio.to_thread(self._open_markets, now)
        surface_cache: dict[str, tuple] = {}
        for market in markets:
            slug = market["slug"]

            def skip(reason: str, _slug=slug) -> None:
                receipt["skipped"][_slug] = reason

            price, kind = await asyncio.to_thread(
                self._market_price_at, market["market_key"], now)
            if price is None:
                skip("no_market_price")
                continue
            asset = market["asset"]
            if asset not in surface_cache:
                surface_cache[asset] = await asyncio.to_thread(
                    self._latest_surface, asset, now)
            stamp, rows = surface_cache[asset]
            if stamp is None or not rows:
                skip("no_surface_snapshot")
                continue
            surface_at = _parse_time(stamp)
            if surface_at is None or now - surface_at > SURFACE_MAX_AGE:
                skip("surface_stale")
                continue
            spot = surface_spot(rows)
            if spot is None:
                skip("no_underlying_level")
                continue
            end = _parse_time(market["window_end"])
            atm = atm_implied_vol(rows, spot=spot, window_end=end)
            if atm is None or atm["sigma"] <= 0:
                skip("vol_unmeasurable")
                continue
            seconds = max(0.0, (end - now).total_seconds())
            years = seconds / SECONDS_PER_YEAR
            strike = float(market["strike"])
            prob_yes = one_touch_probability(
                spot=spot, barrier=strike, sigma=atm["sigma"],
                years=years, direction=market["direction"])
            wedge = price - prob_yes
            fee = fee_amount(market.get("fee_coefficient"), price)
            side = call_decision(wedge=wedge, fee=fee)
            if side is None:
                skip("fee_unknown" if fee is None else "wedge_below_bar")
                continue
            features = {
                "asset": asset, "scope": market["scope"],
                "horizon": market.get("horizon"),
                "direction_barrier": market["direction"],
                "strike": strike, "spot": spot,
                "index_symbol": market.get("index_symbol"),
                "settlement_source": market.get("settlement_source"),
                "rules_sha256": market.get("rules_sha256"),
                "method": METHOD, "kou_full_calibration": False,
                "jump_intensity": 0.0, "risk_free_rate": 0.0,
                "sigma_atm_iv": atm["sigma"],
                "surface_snapshot_at": stamp,
                "surface_expiry_used": atm["expiry_at"],
                "surface_atm_strike": atm["strike"],
                "seconds_to_end": seconds, "years_to_end": years,
                "probability_yes": prob_yes, "wedge": wedge,
                "fee_coefficient": market.get("fee_coefficient"),
                "fee_at_issue_price": fee,
                "market_price_kind": kind,
            }
            features_json = json.dumps(features, sort_keys=True)
            landed = await asyncio.to_thread(self._record, (
                market["market_key"], MODEL, _iso(now),
                now.astimezone(UTC).date().isoformat(), side, prob_yes,
                prob_yes if side == "yes" else 1.0 - prob_yes,
                price, kind, strike, spot, stamp, METHOD, features_json,
                hashlib.sha256(features_json.encode()).hexdigest()))
            if landed:
                receipt["issued"] += 1
            else:
                skip("already_issued_today")
        return receipt

    # -- reads ---------------------------------------------------------------------

    def calls(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_pmus_target_calls ORDER BY call_id")]


__all__ = [
    "METHOD",
    "MIN_WEDGE",
    "MIN_WEDGE_NET",
    "MODEL",
    "PmusTargetCalls",
    "atm_implied_vol",
    "call_decision",
    "fee_amount",
    "one_touch_probability",
    "surface_spot",
]
