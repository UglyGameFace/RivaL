"""RivaL v3 learner — SHADOW challenger (pre-registered 2026-12-27,
~/workspace/your_files/rival-v3-learner-preregistration-20261227.md).

The owner's ordered design: a model that continuously learns and
self-adjusts, learning across all exchanges. This module is the
shadow body of that design (build step 3 of the preregistration):
it decides on the same windows, at the same instant, as the
incumbent and the v2 shadow, writes every decision with its
decision-time features to its own table, and grades in place
against the venue outcome table. It places no live calls, sends
no DMs, and feeds no live decision. It earns the live seat only
through the preregistration's tournament bar; it never promotes
itself. The Settings flag ``rival_v3_learner_enabled`` (default
OFF) is the kill switch — off, the learner is never constructed,
never spawned, and writes nothing.

What it learns from (all knowable at the decision instant,
window open + 120 s, BTC/ETH/SOL/XRP x 5m/15m — plus 60m from
2026-12-27 under Amendment 1 to the preregistration, owner
order: same features, same fire legs, no backfill):
- the spot composite gap: the trailing-60 s average of the live
  composite (Coinbase, Bitstamp, Gemini, Kraken) vs Gamma's
  price to beat — v2's reference definition, read from the same
  sampler staging file;
- Kalshi's price for the overlapping window: the normalized
  ask-implied probability of Up, yes_ask / (yes_ask + no_ask) —
  fit1's definition — and its edge over Polymarket's own
  normalized implied probability. Where no Kalshi row overlaps,
  the feature is recorded ABSENT (kalshi_present = 0), never
  filled in silently;
- Polymarket's own implied probability at the decision instant
  (both sides' best asks, normalized the same way);
- the decision hour in ET, recorded in-row. (BTC day-move regime
  descriptors are joined by the daily refit from public hourly
  candles — deterministic from data knowable at the decision
  instant, never from the future.)

Probability mapping: a logistic over the signed gap plus the
Kalshi edge, in standardized form. The STARTING coefficients are
fit1's method (single-feature logistic on the signed gap,
standardized, L2 = 1.0) fitted on all 2,152 of v2's graded
5m/15m rows (2026-12-27, startfit.py in the build record;
in-sample Brier 0.196); the Kalshi weight starts at 0.0 — fit1's
Kalshi slice (138 windows) showed the feature helping the refit
but was far from proof, so Kalshi earns its weight in the daily
refit (build step 4), not by assertion here. Parameters live in
the rival_v3_learner_params row and are re-read every cycle:
the daily refit updates that row (bounded: the fire threshold
may move at most 0.5 bp per refit and is clamped to [3, 6] bp
again here on every read), every decision records the parameter
provenance it was made under, and the seatbelt/revert logic
lives in the refit job.

Fire rule (frozen legs, same as v2's): |gap| >= the parameter
threshold (floor 3.0 bp — the shipped near-tie refusal); entry
ask <= $0.75; expected net after the scheduled fee >= +2.0
cents. Direction is the mapping's own call (the side it prices
more likely), so a learned Kalshi weight can call against the
spot gap. Every decision — fired or refused — is written with
its features and graded, so refusals carry a counterfactual
record from birth.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_shadow_flow import best_ask
from parlay_bot.perpetuals.polymarket_v2_shadow import (
    gamma_event,
    net_cents_for,
    read_average,
    slug_for,
    window_open_for,
)

_LOG = logging.getLogger(__name__)

MODEL = "rival-v3-learner-v1"
POLL_SECONDS = 20.0

ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS_MIN = (5, 15, 60)
DECISION_OFFSET_S = 120
AVERAGE_WINDOW_S = 60
ENTRY_CAP = 0.75
MIN_EV_CENTS = 2.0
THRESHOLD_MIN_BP = 3.0
THRESHOLD_MAX_BP = 6.0

ET = ZoneInfo("America/New_York")

# Starting parameters (see the module docstring): the gap
# coefficients are the 2026-12-27 full-data fit on v2's graded
# rows; the Kalshi weight starts at zero and is earned by the
# daily refit. threshold_bp starts at the 3.0 bp floor.
START_PARAMS = {
    "w_gap": 1.2736, "b": 0.0075, "mean_gap": 0.146, "sd_gap": 7.299,
    "w_kalshi": 0.0, "mean_kalshi": 0.0, "sd_kalshi": 1.0,
    "threshold_bp": 3.0, "source": "start-20261227",
}

STATE_FIRED = "fired"
STATE_REFUSED_NEARTIE = "refused_neartie"
STATE_REFUSED_CAP = "refused_cap"
STATE_REFUSED_FEE = "refused_fee"
STATE_NO_AVERAGE = "no_average"
STATE_NO_MARKET = "no_market"


def clamp_threshold(value: float) -> float:
    """The preregistration fence, enforced on every parameter
    read: the fire threshold lives in [3, 6] bp no matter what
    a refit wrote."""
    return max(THRESHOLD_MIN_BP, min(THRESHOLD_MAX_BP, float(value)))


def prob_up_for(*, gap_bp, kalshi_edge_pp, params) -> float:
    """P(Up) under the current parameters. The Kalshi term
    enters only when the feature is present (kalshi_edge_pp is
    not None) — an absent feature is never imputed."""
    z = params["w_gap"] * ((gap_bp - params["mean_gap"])
                           / params["sd_gap"]) + params["b"]
    if kalshi_edge_pp is not None:
        z += params["w_kalshi"] * (
            (kalshi_edge_pp - params["mean_kalshi"])
            / params["sd_kalshi"])
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def normalized_prob_up(yes_or_up_ask, no_or_down_ask):
    """The normalized ask-implied probability of Up from a pair
    of asks — fit1's Kalshi definition, applied to both venues
    identically. None when either side is missing."""
    if yes_or_up_ask is None or no_or_down_ask is None:
        return None
    total = float(yes_or_up_ask) + float(no_or_down_ask)
    if total <= 0:
        return None
    return float(yes_or_up_ask) / total


def decide(*, avg_price, strike, up_ask, down_ask, kalshi_prob_up,
           params, asset, horizon_min, decided_at):
    """The fire rule as a pure function over the decision-time
    features. Returns the full decision record minus identity
    fields."""
    gap_bp = (avg_price - strike) / strike * 10_000.0
    poly_prob_up = normalized_prob_up(up_ask, down_ask)
    kalshi_edge_pp = None
    if kalshi_prob_up is not None and poly_prob_up is not None:
        kalshi_edge_pp = (kalshi_prob_up - poly_prob_up) * 100.0
    prob_up = prob_up_for(gap_bp=gap_bp,
                          kalshi_edge_pp=kalshi_edge_pp,
                          params=params)
    direction = "UP" if prob_up >= 0.5 else "DOWN"
    prob = prob_up if direction == "UP" else 1.0 - prob_up
    ask = up_ask if direction == "UP" else down_ask
    threshold = clamp_threshold(params["threshold_bp"])
    rec = {"avg_price": avg_price, "strike": strike,
           "gap_bp": gap_bp, "direction": direction, "prob": prob,
           "entry_price": ask, "ev_cents": None, "state": None,
           "state_detail": None, "up_ask": up_ask,
           "down_ask": down_ask, "poly_prob_up": poly_prob_up,
           "kalshi_prob_up": kalshi_prob_up,
           "kalshi_edge_pp": kalshi_edge_pp,
           "kalshi_present": 1 if kalshi_prob_up is not None else 0,
           "threshold_bp": threshold}
    if abs(gap_bp) < threshold:
        rec["state"] = STATE_REFUSED_NEARTIE
        rec["state_detail"] = (
            f"|gap| {abs(gap_bp):.2f} bp < {threshold:.1f} bp floor")
        return rec
    if ask is None:
        rec["state"] = STATE_NO_MARKET
        rec["state_detail"] = "no ask on the called side"
        return rec
    if ask > ENTRY_CAP:
        rec["state"] = STATE_REFUSED_CAP
        rec["state_detail"] = f"ask {ask:.3f} > cap {ENTRY_CAP:.2f}"
        return rec
    rate = polymarket_scheduled_fee_rate(
        asset=asset, horizon=horizon_min, issued_at=decided_at)
    ev = (prob - ask - polymarket_fee(ask, rate)) * 100.0
    rec["ev_cents"] = ev
    if ev < MIN_EV_CENTS:
        rec["state"] = STATE_REFUSED_FEE
        rec["state_detail"] = (
            f"expected net {ev:+.2f}c < +{MIN_EV_CENTS:.1f}c hurdle")
        return rec
    rec["state"] = STATE_FIRED
    rec["state_detail"] = f"expected net {ev:+.2f}c"
    return rec


class V3Learner:
    """The v3 shadow learner: one decision per window per scope
    at open+120 s, features recorded at decision time, graded in
    place against the venue outcome table. Writes nothing
    anywhere else, ever. All external reads are injectable for
    tests."""

    def __init__(self, store, *, samples_path=None, gamma_event_fn=None,
                 best_ask_fn=None, average_fn=None, kalshi_fn=None,
                 now_fn=None):
        self.store = store
        self._samples_path = samples_path or os.path.join(
            os.getcwd(), "composite_twap_samples.sqlite")
        self._gamma_event = gamma_event_fn or gamma_event
        self._best_ask = best_ask_fn or best_ask
        self._average = average_fn or (
            lambda asset, lo, hi: read_average(
                self._samples_path, asset, lo, hi))
        self._kalshi = kalshi_fn or self._kalshi_lookup
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._initialized = False
        self._market_cache: dict[str, dict | None] = {}
        self.stats = {"decided": 0, "fired": 0, "graded": 0,
                      "cycles": 0, "cycle_errors": 0}

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            auto_id = self.store.database.auto_increment_primary_key
            with self.store.connect() as conn:
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS
                        rival_v3_learner_decisions (
                        id {auto_id},
                        slug TEXT NOT NULL,
                        condition_id TEXT,
                        asset TEXT NOT NULL,
                        horizon_min INTEGER NOT NULL,
                        window_open_epoch INTEGER NOT NULL,
                        decided_at TEXT NOT NULL,
                        avg_price DOUBLE PRECISION,
                        strike DOUBLE PRECISION,
                        gap_bp DOUBLE PRECISION,
                        direction TEXT,
                        prob DOUBLE PRECISION,
                        entry_price DOUBLE PRECISION,
                        ev_cents DOUBLE PRECISION,
                        state TEXT NOT NULL,
                        state_detail TEXT,
                        up_ask DOUBLE PRECISION,
                        down_ask DOUBLE PRECISION,
                        poly_prob_up DOUBLE PRECISION,
                        kalshi_prob_up DOUBLE PRECISION,
                        kalshi_edge_pp DOUBLE PRECISION,
                        kalshi_present INTEGER NOT NULL DEFAULT 0,
                        hour_et INTEGER,
                        threshold_bp DOUBLE PRECISION,
                        params_source TEXT,
                        outcome TEXT,
                        net_cents DOUBLE PRECISION,
                        graded_at TEXT,
                        model TEXT NOT NULL,
                        UNIQUE(slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_v3_learner_decided
                        ON rival_v3_learner_decisions(decided_at);
                    CREATE TABLE IF NOT EXISTS
                        rival_v3_learner_params (
                        id INTEGER PRIMARY KEY,
                        w_gap DOUBLE PRECISION NOT NULL,
                        b DOUBLE PRECISION NOT NULL,
                        mean_gap DOUBLE PRECISION NOT NULL,
                        sd_gap DOUBLE PRECISION NOT NULL,
                        w_kalshi DOUBLE PRECISION NOT NULL,
                        mean_kalshi DOUBLE PRECISION NOT NULL,
                        sd_kalshi DOUBLE PRECISION NOT NULL,
                        threshold_bp DOUBLE PRECISION NOT NULL,
                        updated_at TEXT,
                        source TEXT
                    );
                """)
                row = conn.execute(
                    "SELECT id FROM rival_v3_learner_params "
                    "WHERE id = 1").fetchone()
                if row is None:
                    p = START_PARAMS
                    conn.execute(
                        "INSERT INTO rival_v3_learner_params ("
                        "id, w_gap, b, mean_gap, sd_gap, w_kalshi, "
                        "mean_kalshi, sd_kalshi, threshold_bp, "
                        "updated_at, source) VALUES "
                        "(1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (p["w_gap"], p["b"], p["mean_gap"],
                         p["sd_gap"], p["w_kalshi"], p["mean_kalshi"],
                         p["sd_kalshi"], p["threshold_bp"],
                         self._now().isoformat(), p["source"]))
            self._initialized = True

    # ---- parameters ---------------------------------------------

    def _load_params(self) -> dict:
        """The current parameter row, re-read every cycle so a
        refit's update takes effect without a restart. Falls
        back to the starting parameters if the row is missing;
        the threshold is clamped to its fence here, always."""
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT w_gap, b, mean_gap, sd_gap, w_kalshi, "
                "mean_kalshi, sd_kalshi, threshold_bp, source "
                "FROM rival_v3_learner_params WHERE id = 1").fetchone()
        if row is None:
            return dict(START_PARAMS)
        # Named access only: the production Postgres store
        # returns dict rows (positional indexing raises), the
        # SQLite test store returns rows that support both.
        params = {"w_gap": float(row["w_gap"]),
                  "b": float(row["b"]),
                  "mean_gap": float(row["mean_gap"]),
                  "sd_gap": float(row["sd_gap"]),
                  "w_kalshi": float(row["w_kalshi"]),
                  "mean_kalshi": float(row["mean_kalshi"]),
                  "sd_kalshi": float(row["sd_kalshi"]),
                  "threshold_bp": clamp_threshold(
                      row["threshold_bp"]),
                  "source": row["source"] or START_PARAMS["source"]}
        return params

    # ---- Kalshi feature ------------------------------------------

    def _kalshi_lookup(self, asset, window_open_epoch,
                       horizon_min, decided_at):
        """Kalshi's normalized implied probability of Up for the
        15-minute Kalshi window containing this window's open,
        from the newest Kalshi row issued no later than the
        decision instant (knowability enforced in the query).
        None when no Kalshi row overlaps — an honest absence."""
        open_dt = datetime.fromtimestamp(window_open_epoch, UTC)
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT yes_ask, no_ask FROM rival_kalshi_updown "
                "WHERE asset = ? AND opens_at <= ? AND closes_at > ? "
                "AND issued_at <= ? AND yes_ask IS NOT NULL "
                "AND no_ask IS NOT NULL "
                "ORDER BY issued_at DESC LIMIT 1",
                (asset, open_dt.isoformat(), open_dt.isoformat(),
                 decided_at.isoformat())).fetchone()
        if row is None:
            return None
        return normalized_prob_up(row["yes_ask"], row["no_ask"])

    # ---- decisions -------------------------------------------------

    def _decide_scope(self, asset, horizon_min, now, params):
        epoch = now.timestamp()
        open_epoch = window_open_for(horizon_min, epoch)
        decision_epoch = open_epoch + DECISION_OFFSET_S
        if epoch < decision_epoch or epoch >= open_epoch + horizon_min * 60:
            return None
        slug = slug_for(asset, horizon_min, open_epoch)
        with self.store.connect() as conn:
            exists = conn.execute(
                "SELECT id FROM rival_v3_learner_decisions "
                "WHERE slug = ?", (slug,)).fetchone()
        if exists is not None:
            return None
        decided_at = datetime.fromtimestamp(decision_epoch, UTC)
        lo_ms = int((decision_epoch - AVERAGE_WINDOW_S) * 1000)
        hi_ms = int(decision_epoch * 1000)
        avg = self._average(asset, lo_ms, hi_ms)
        base = {"slug": slug, "condition_id": None, "asset": asset,
                "horizon_min": horizon_min,
                "window_open_epoch": open_epoch,
                "decided_at": decided_at.isoformat(),
                "avg_price": None, "strike": None, "gap_bp": None,
                "direction": None, "prob": None, "entry_price": None,
                "ev_cents": None, "state": None, "state_detail": None,
                "up_ask": None, "down_ask": None, "poly_prob_up": None,
                "kalshi_prob_up": None, "kalshi_edge_pp": None,
                "kalshi_present": 0,
                "hour_et": decided_at.astimezone(ET).hour,
                "threshold_bp": clamp_threshold(params["threshold_bp"]),
                "params_source": params["source"]}
        if avg is None:
            base["state"] = STATE_NO_AVERAGE
            base["state_detail"] = (
                "averaged stream did not form over the trailing 60 s")
            self._insert(base)
            return base["state"]
        market = self._market_cache.get(slug)
        if market is None:
            try:
                market = self._gamma_event(slug)
            except Exception:  # noqa: BLE001 - unresolved is a state
                market = None
            if market is not None and market.get("strike") is not None:
                self._market_cache[slug] = market
        if market is None or market.get("strike") is None \
                or not market.get("condition_id"):
            # Same discipline as v2: a strike not yet published is
            # retried on later polls; the row is written as
            # no_market only on the window's last minute.
            if epoch < open_epoch + horizon_min * 60 - 60:
                return None
            base["avg_price"] = avg
            base["state"] = STATE_NO_MARKET
            base["state_detail"] = "Gamma strike not yet published"
            self._insert(base)
            return base["state"]
        base["condition_id"] = str(market["condition_id"])
        try:
            up_ask = self._best_ask(market["tokens"][0])
        except Exception:  # noqa: BLE001 - an absent ask is a state
            up_ask = None
        try:
            down_ask = self._best_ask(market["tokens"][1])
        except Exception:  # noqa: BLE001 - an absent ask is a state
            down_ask = None
        try:
            kalshi_prob_up = self._kalshi(
                asset, open_epoch, horizon_min, decided_at)
        except Exception:  # noqa: BLE001 - an absent feature is a state
            _LOG.debug("v3 learner: kalshi lookup failed",
                       exc_info=True)
            kalshi_prob_up = None
        rec = decide(avg_price=avg, strike=market["strike"],
                     up_ask=up_ask, down_ask=down_ask,
                     kalshi_prob_up=kalshi_prob_up, params=params,
                     asset=asset, horizon_min=horizon_min,
                     decided_at=decided_at)
        base.update(rec)
        base["condition_id"] = str(market["condition_id"])
        self._insert(base)
        return base["state"]

    def _insert(self, rec):
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_v3_learner_decisions ("
                "slug, condition_id, asset, horizon_min, "
                "window_open_epoch, decided_at, avg_price, strike, "
                "gap_bp, direction, prob, entry_price, ev_cents, "
                "state, state_detail, up_ask, down_ask, "
                "poly_prob_up, kalshi_prob_up, kalshi_edge_pp, "
                "kalshi_present, hour_et, threshold_bp, "
                "params_source, model) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (slug) DO NOTHING",
                (rec["slug"], rec["condition_id"], rec["asset"],
                 rec["horizon_min"], rec["window_open_epoch"],
                 rec["decided_at"], rec["avg_price"], rec["strike"],
                 rec["gap_bp"], rec["direction"], rec["prob"],
                 rec["entry_price"], rec["ev_cents"], rec["state"],
                 rec["state_detail"], rec["up_ask"], rec["down_ask"],
                 rec["poly_prob_up"], rec["kalshi_prob_up"],
                 rec["kalshi_edge_pp"], rec["kalshi_present"],
                 rec["hour_et"], rec["threshold_bp"],
                 rec["params_source"], MODEL))
        self.stats["decided"] += 1
        if rec["state"] == STATE_FIRED:
            self.stats["fired"] += 1

    # ---- grading ---------------------------------------------------

    def _grade_pending(self):
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT d.id, d.slug, d.direction, d.entry_price, "
                "d.asset, d.horizon_min, d.decided_at, o.direction "
                "AS actual FROM rival_v3_learner_decisions d "
                "JOIN rival_polymarket_ai_outcomes o "
                "ON o.slug = d.slug "
                "WHERE d.outcome IS NULL AND d.direction IS NOT NULL "
                "AND o.direction IN ('UP', 'DOWN')").fetchall()
            graded_at = self._now().isoformat()
            for r in rows:
                net = None
                if r["entry_price"] is not None:
                    net = net_cents_for(
                        won=r["actual"] == r["direction"],
                        entry_price=float(r["entry_price"]),
                        asset=r["asset"],
                        horizon_min=int(r["horizon_min"]),
                        issued_at=datetime.fromisoformat(
                            r["decided_at"]))
                conn.execute(
                    "UPDATE rival_v3_learner_decisions SET outcome = ?, "
                    "net_cents = ?, graded_at = ? WHERE id = ?",
                    (r["actual"], net, graded_at, r["id"]))
                self.stats["graded"] += 1

    # ---- loop --------------------------------------------------------

    def poll_once(self) -> dict:
        self.initialize()
        params = self._load_params()
        now = self._now()
        states = {}
        for asset in ASSETS:
            for horizon_min in HORIZONS_MIN:
                try:
                    state = self._decide_scope(
                        asset, horizon_min, now, params)
                except Exception:  # noqa: BLE001 - one scope's fault
                    _LOG.exception(
                        "v3 learner: decide failed asset=%s horizon=%s",
                        asset, horizon_min)
                    state = None
                if state is not None:
                    states[state] = states.get(state, 0) + 1
        try:
            self._grade_pending()
        except Exception:  # noqa: BLE001 - grading never blocks
            _LOG.exception("v3 learner: grading pass failed")
        self.stats["cycles"] += 1
        return states

    async def run_forever(self, *, should_stop) -> None:
        """The standing loop: poll on POLL_SECONDS for the life of
        the process. Fully guarded — a cycle fault is logged and
        counted, never raised into the bot."""
        while not should_stop():
            try:
                await asyncio.to_thread(self.poll_once)
            except Exception:  # noqa: BLE001 - shadow never fatal
                self.stats["cycle_errors"] += 1
                _LOG.exception("v3 learner cycle failed")
            await asyncio.sleep(POLL_SECONDS)
