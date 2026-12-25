"""RivaL v2 caller — SHADOW challenger (pre-registered 2026-12-25,
~/workspace/your_files/rival-v2-caller-preregistration-20261225.md).

Why this exists: the incumbent composite-primary caller carries six
measured faults (instant-price reference graded against a 60-second
average settlement; stated confidence worse than the market price
itself, Brier 0.2147 vs 0.2129 on its own recent record; no regime
sense; no learning loop; a shadow stand-in promoted by circumstance;
a fee-thin edge). This module is the corrected design, run as a
shadow challenger under the tournament law: it places no live
calls, sends no DMs, and can take over only by beating the
incumbent on total money under the standing earning bar
(>=300 settled, >=3 days incl. a rough day, both halves positive,
day-clustered 95% LB > 0, Brier not trailing). Kill conditions are
in the preregistration; the Settings flag
``rival_v2_shadow_enabled`` (default OFF) is the kill switch — off,
the caller is never constructed, never spawned, and writes nothing.

Design, per the frozen preregistration:
- Reference: the trailing 60-second average of the composite price,
  read from the composite-TWAP sampler's staging file (the same
  2 s book-sample stream), averaged over the 60 s ending at the
  decision instant — never the instant spot.
- Decision instant: window open + 120 s, once per window per scope
  (BTC/ETH/SOL/XRP x 5m/15m/60m), the fire-offset test's control
  offset — early/mid-window, never the final-seconds book.
- Strike: Gamma's own published priceToBeat for the window, read
  cache-busted from the origin (the #1100/#1112 lesson: the CDN
  copy omits it for whole windows).
- Probability: MAPPING_V0 below — a one-feature logistic on |gap|
  fitted 2026-12-25 on the incumbent's instant-gap record (n=202
  settled; ~/workspace/rival-v2-caller-20261225/REPORT.md). It is a
  starting mapping only: v2's own averaged-gap record is what the
  weekly refit (a separate, later step) re-fits from, and v2's
  Brier against the market price is a takeover-bar leg, so a bad
  mapping cannot promote itself.
- Fire rule (all legs, frozen): |gap| >= 3.0 bp (near-tie refusal,
  built in); entry ask <= $0.75; expected net after the scheduled
  fee >= +2.0 cents. Every decision — fired or refused — is
  written with its features and graded against the venue outcome
  table, so refusals carry a counterfactual record from birth.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime

import httpx

from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_shadow_flow import best_ask

_LOG = logging.getLogger(__name__)

MODEL = "rival-v2-caller-v1"
GAMMA = "https://gamma-api.polymarket.com"
HTTP_TIMEOUT_S = 10.0
POLL_SECONDS = 20.0

ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS_MIN = (5, 15, 60)
DECISION_OFFSET_S = 120
AVERAGE_WINDOW_S = 60
MIN_SAMPLES = 20
MIN_SPAN_S = 40.0
MIN_GAP_BP = 3.0
ENTRY_CAP = 0.75
MIN_EV_CENTS = 2.0

# v0 probability mapping: P(win) = sigmoid(W * ((|gap|-MEAN)/SD) + B),
# fitted 2026-12-25 on the incumbent's settled instant-gap record
# (n=202; Brier in-sample 0.2135). Starting point only — see the
# module docstring. A refit replaces these constants by amendment,
# never silently.
MAPPING_V0 = {"w": 0.233, "b": 0.779, "mean": 8.04, "sd": 6.22}

STATE_FIRED = "fired"
STATE_REFUSED_NEARTIE = "refused_neartie"
STATE_REFUSED_CAP = "refused_cap"
STATE_REFUSED_FEE = "refused_fee"
STATE_NO_AVERAGE = "no_average"
STATE_NO_MARKET = "no_market"


def slug_for(asset: str, horizon_min: int, window_open_epoch: int) -> str:
    suffix = {5: "5m", 15: "15m", 60: "1h"}[horizon_min]
    return f"{asset.lower()}-updown-{suffix}-{window_open_epoch}"


def window_open_for(horizon_min: int, epoch: float) -> int:
    step = horizon_min * 60
    return int(epoch // step) * step


def win_probability(gap_bp: float, mapping=MAPPING_V0) -> float:
    z = mapping["w"] * ((abs(gap_bp) - mapping["mean"]) / mapping["sd"]) \
        + mapping["b"]
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def average_from_samples(samples):
    """The trailing-average formation rule over (ts_ms, composite)
    rows: the mean composite, or None when the stream did not form
    (too few samples or too short a span — an honest absence, the
    same discipline as the TWAP recorder's formation read)."""
    rows = [(int(ts), float(px)) for ts, px in samples if px is not None]
    if len(rows) < MIN_SAMPLES:
        return None
    span_s = (max(ts for ts, _ in rows) - min(ts for ts, _ in rows)) / 1000.0
    if span_s < MIN_SPAN_S:
        return None
    return sum(px for _, px in rows) / len(rows)


def decide(*, avg_price, strike, ask, asset, horizon_min, decided_at):
    """The frozen fire rule as a pure function. Returns the full
    decision record minus identity fields. ``ask`` is the CLOB best
    ask for the called side (None when the book had no ask)."""
    gap_bp = (avg_price - strike) / strike * 10_000.0
    direction = "UP" if avg_price >= strike else "DOWN"
    prob = win_probability(gap_bp)
    rec = {"avg_price": avg_price, "strike": strike, "gap_bp": gap_bp,
           "direction": direction, "prob": prob, "entry_price": ask,
           "ev_cents": None, "state": None, "state_detail": None}
    if abs(gap_bp) < MIN_GAP_BP:
        rec["state"] = STATE_REFUSED_NEARTIE
        rec["state_detail"] = (
            f"|gap| {abs(gap_bp):.2f} bp < {MIN_GAP_BP:.1f} bp floor")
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


def net_cents_for(*, won: bool, entry_price: float, asset: str,
                  horizon_min: int, issued_at: datetime) -> float:
    """The settlement-native net in cents, the Desk exporter's
    formula: (won - entry - fee) x 100 with the scheduled fee."""
    rate = polymarket_scheduled_fee_rate(
        asset=asset, horizon=horizon_min, issued_at=issued_at)
    return ((1.0 if won else 0.0) - entry_price
            - polymarket_fee(entry_price, rate)) * 100.0


def _decode_array(value):
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return []
        if isinstance(parsed, list):
            return [str(v) for v in parsed]
    return []


def gamma_event(slug: str) -> dict | None:
    """The Gamma event for one slug, cache-busted from the origin:
    its published strike (eventMetadata.priceToBeat), condition id
    and the two token ids parallel to outcomes [Up, Down]. None
    when anything needed is missing — unresolved is a state, never
    an empty market."""
    url = f"{GAMMA}/events/slug/{slug}?cb={int(time.time() * 1000)}"
    try:
        with httpx.Client(timeout=httpx.Timeout(HTTP_TIMEOUT_S),
                          follow_redirects=False) as client:
            res = client.get(url)
            res.raise_for_status()
            event = res.json()
    except Exception:  # noqa: BLE001 - unresolved is a state
        return None
    if not isinstance(event, dict) or event.get("slug") != slug:
        return None
    markets = event.get("markets")
    if not isinstance(markets, list) or len(markets) != 1 \
            or not isinstance(markets[0], dict):
        return None
    market = markets[0]
    outcomes = _decode_array(market.get("outcomes"))
    tokens = _decode_array(market.get("clobTokenIds"))
    if outcomes != ["Up", "Down"] or len(tokens) != 2:
        return None
    metadata = event.get("eventMetadata")
    strike = None
    if isinstance(metadata, dict):
        try:
            candidate = float(metadata.get("priceToBeat"))
        except (TypeError, ValueError, OverflowError):
            candidate = None
        if candidate is not None and math.isfinite(candidate) \
                and candidate > 0:
            strike = candidate
    return {"strike": strike, "tokens": tokens,
            "condition_id": market.get("conditionId")}


def read_average(samples_path: str, asset: str,
                 lo_ms: int, hi_ms: int):
    """The trailing average for one asset over [lo_ms, hi_ms) from
    the sampler's staging file, opened read-only. None when the
    file is absent or the stream did not form."""
    if not os.path.exists(samples_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{samples_path}?mode=ro",
                               uri=True, timeout=10)
        try:
            rows = conn.execute(
                "SELECT ts_ms, composite FROM samples "
                "WHERE asset = ? AND ts_ms >= ? AND ts_ms < ? "
                "AND composite IS NOT NULL ORDER BY ts_ms",
                (asset, lo_ms, hi_ms)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an unreadable staging file
        _LOG.debug("v2 shadow: staging read failed", exc_info=True)
        return None
    return average_from_samples(rows)


class V2ShadowCaller:
    """The v2 shadow caller: one decision per window per scope at
    open+120 s, written to its own table and graded in place
    against the venue outcome table. Writes nothing anywhere else,
    ever. All external reads are injectable for tests."""

    def __init__(self, store, *, samples_path=None, gamma_event_fn=None,
                 best_ask_fn=None, average_fn=None, now_fn=None):
        self.store = store
        self._samples_path = samples_path or os.path.join(
            os.getcwd(), "composite_twap_samples.sqlite")
        self._gamma_event = gamma_event_fn or gamma_event
        self._best_ask = best_ask_fn or best_ask
        self._average = average_fn or (
            lambda asset, lo, hi: read_average(
                self._samples_path, asset, lo, hi))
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
                        rival_v2_shadow_decisions (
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
                        outcome TEXT,
                        net_cents DOUBLE PRECISION,
                        graded_at TEXT,
                        model TEXT NOT NULL,
                        UNIQUE(slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_v2_shadow_decided
                        ON rival_v2_shadow_decisions(decided_at);
                """)
            self._initialized = True

    # ---- decisions -------------------------------------------------

    def _decide_scope(self, asset, horizon_min, now):
        epoch = now.timestamp()
        open_epoch = window_open_for(horizon_min, epoch)
        decision_epoch = open_epoch + DECISION_OFFSET_S
        if epoch < decision_epoch or epoch >= open_epoch + horizon_min * 60:
            return None
        slug = slug_for(asset, horizon_min, open_epoch)
        with self.store.connect() as conn:
            exists = conn.execute(
                "SELECT id FROM rival_v2_shadow_decisions "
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
                "ev_cents": None, "state": None, "state_detail": None}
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
            # The strike is published moments after the window
            # opens (origin read; the panel measured 92 s worst
            # case). A missing strike at the decision instant is
            # retried on later polls — the row is written as
            # no_market only on the window's last minute, so the
            # learning loop still records the miss without
            # forfeiting windows to a slow publication.
            if epoch < open_epoch + horizon_min * 60 - 60:
                return None
            base["avg_price"] = avg
            base["state"] = STATE_NO_MARKET
            base["state_detail"] = "Gamma strike not yet published"
            self._insert(base)
            return base["state"]
        base["condition_id"] = str(market["condition_id"])
        direction = "UP" if avg >= market["strike"] else "DOWN"
        token = market["tokens"][0] if direction == "UP" \
            else market["tokens"][1]
        try:
            ask = self._best_ask(token)
        except Exception:  # noqa: BLE001 - an absent ask is a state
            ask = None
        rec = decide(avg_price=avg, strike=market["strike"], ask=ask,
                     asset=asset, horizon_min=horizon_min,
                     decided_at=decided_at)
        base.update(rec)
        base["condition_id"] = str(market["condition_id"])
        self._insert(base)
        return base["state"]

    def _insert(self, rec):
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_v2_shadow_decisions ("
                "slug, condition_id, asset, horizon_min, "
                "window_open_epoch, decided_at, avg_price, strike, "
                "gap_bp, direction, prob, entry_price, ev_cents, "
                "state, state_detail, model) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (slug) DO NOTHING",
                (rec["slug"], rec["condition_id"], rec["asset"],
                 rec["horizon_min"], rec["window_open_epoch"],
                 rec["decided_at"], rec["avg_price"], rec["strike"],
                 rec["gap_bp"], rec["direction"], rec["prob"],
                 rec["entry_price"], rec["ev_cents"], rec["state"],
                 rec["state_detail"], MODEL))
        self.stats["decided"] += 1
        if rec["state"] == STATE_FIRED:
            self.stats["fired"] += 1

    # ---- grading ---------------------------------------------------

    def _grade_pending(self):
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT d.id, d.slug, d.direction, d.entry_price, "
                "d.asset, d.horizon_min, d.decided_at, o.direction "
                "AS actual FROM rival_v2_shadow_decisions d "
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
                    "UPDATE rival_v2_shadow_decisions SET outcome = ?, "
                    "net_cents = ?, graded_at = ? WHERE id = ?",
                    (r["actual"], net, graded_at, r["id"]))
                self.stats["graded"] += 1

    # ---- loop --------------------------------------------------------

    def poll_once(self) -> dict:
        self.initialize()
        now = self._now()
        states = {}
        for asset in ASSETS:
            for horizon_min in HORIZONS_MIN:
                try:
                    state = self._decide_scope(asset, horizon_min, now)
                except Exception:  # noqa: BLE001 - one scope's fault
                    _LOG.exception(
                        "v2 shadow: decide failed asset=%s horizon=%s",
                        asset, horizon_min)
                    state = None
                if state is not None:
                    states[state] = states.get(state, 0) + 1
        try:
            self._grade_pending()
        except Exception:  # noqa: BLE001 - grading never blocks
            _LOG.exception("v2 shadow: grading pass failed")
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
                _LOG.exception("v2 shadow caller cycle failed")
            await asyncio.sleep(POLL_SECONDS)
