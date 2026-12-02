"""Desk trigger rule, ported as-is, as a Polymarket shadow challenger.

Slice 1 of the engine rebuild (owner order 2026-12-01; plan in the
rebuild program folder). The WHEN of the new engine: the Trading Desk's
live trigger lane (``btc-15m-live``), read from the Desk's own code —
``runner/live_trigger.py`` (rule, frozen constants, watcher) and
``runner/lane_engine.py`` (Skeptic constants, spot/book construction) —
as it stood 2026-12-02 ~04:11Z. The Desk's websocket file is a
data-path variant that imports this identical rule; the rule ported
here is the shared one, unchanged, thresholds untuned.

The rule: watch the whole 15-minute window; fire once, the moment spot
has travelled (|displacement| >= 0.05% vs the window-start reference —
the open of the Coinbase window-start 1m candle) but the travelled
side's book has not finished repricing (midpoint <= 0.90, book <= 10s
old, travelled-side ask depth >= 100 shares), no earlier than 120s in
and never with < 45s left; then pass the frozen Skeptic's final check
at the trigger moment (coin-flip band, re-check midpoint drift > 0.10,
no asks). One call per window, ever. Windows that never trigger are
part of the record (a ``no_trigger`` rejection carrying the closest
approach).

Shadow only: this challenger writes its own tables, is graded on
``rival_polymarket_ai_outcomes`` like every Polymarket challenger, is
scored against the market price at issuance (the Dec 1 baseline), and
is never wired into ``selected()`` or any presented call. ``promoted``
is always False; promotion, if it ever happens, goes through the
unchanged gate on this family's own forward record.

Desk-side history, context only — it counts as ZERO RivaL evidence:
the Desk's frozen 15m lane stands at 12 graded / 6 wins / about -5c
per call average, and the Desk's small 5m lanes are 2-for-2 on tiny
samples. This challenger starts at zero in RivaL's ledger.
"""
from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)

MODEL = "polymarket-desk-trigger-v1"
ASSET = "BTC"
COINBASE_PAIR = "BTC-USD"
WINDOW_SECONDS = 900  # the Desk lane is BTC 15m only
COINBASE = "https://api.exchange.coinbase.com"

DESK_HISTORY_NOTE = (
    "Desk-side history (context only, zero RivaL evidence): Desk frozen "
    "15m lane 12 graded / 6 wins / about -5c per call average; Desk 5m "
    "lanes 2-for-2 on tiny samples. This challenger starts at zero."
)

# ---- PRE-REGISTERED TRIGGER CONSTANTS (Desk, frozen 2026-12-01) ----
POLL_TARGET_S = 3.0
MIN_ELAPSED_S = 120
MIN_REMAINING_S = 45
TRIGGER_MIN_DISPLACEMENT = 0.0005   # 0.05%
TRIGGER_MAX_MID = 0.90
TRIGGER_MAX_BOOK_AGE_S = 10.0
TRIGGER_MIN_ASK_DEPTH = 100.0
MAX_CONSECUTIVE_POLL_FAILURES = 3

# ---- Frozen Skeptic constants (Desk lane_engine) ----
COINFLIP_BAND = (0.47, 0.53)
COINFLIP_MIN_MOVE = 0.0005    # 0.05% — edge must be at least this in the band
RECHECK_DRIFT = 0.10


def evaluate_trigger(poll):
    """Pure trigger evaluation on one poll dict. Returns (True, 'TRIGGER')
    or (False, reason). Poll keys: elapsed_s, remaining_s, displacement
    (signed fraction), mid, book_age_s, ask_depth. Ported 1:1."""
    if poll["elapsed_s"] < MIN_ELAPSED_S:
        return False, f"too early: {poll['elapsed_s']}s < {MIN_ELAPSED_S}s"
    if poll["remaining_s"] < MIN_REMAINING_S:
        return False, (f"too late: {poll['remaining_s']}s remaining < "
                       f"{MIN_REMAINING_S}s")
    if abs(poll["displacement"]) < TRIGGER_MIN_DISPLACEMENT:
        return False, (f"move too small: |displacement| "
                       f"{abs(poll['displacement']):.4%} < "
                       f"{TRIGGER_MIN_DISPLACEMENT:.2%}")
    if poll["mid"] is None or poll["mid"] > TRIGGER_MAX_MID:
        return False, (f"already repriced: travelled mid {poll['mid']} > "
                       f"{TRIGGER_MAX_MID}")
    if poll["book_age_s"] > TRIGGER_MAX_BOOK_AGE_S:
        return False, (f"book stale: age {poll['book_age_s']:.1f}s > "
                       f"{TRIGGER_MAX_BOOK_AGE_S:.0f}s")
    if poll["ask_depth"] < TRIGGER_MIN_ASK_DEPTH:
        return False, (f"thin book: ask depth {poll['ask_depth']:.1f} < "
                       f"{TRIGGER_MIN_ASK_DEPTH:.0f}")
    return True, "TRIGGER"


def final_skeptic_check(poll, recheck_mid):
    """The frozen Skeptic filters not subsumed by the trigger, applied
    at the trigger moment. Returns a rejection string or None. Ported 1:1."""
    mid = poll["mid"]
    if (COINFLIP_BAND[0] <= mid <= COINFLIP_BAND[1]
            and abs(poll["displacement"]) < COINFLIP_MIN_MOVE):
        return (f"~50c coin-flip: mid {mid:.3f} in "
                f"[{COINFLIP_BAND[0]}, {COINFLIP_BAND[1]}] and "
                f"|displacement| {abs(poll['displacement']):.4%} < "
                f"{COINFLIP_MIN_MOVE:.2%} — no edge stated")
    if poll["best_ask"] is None:
        return "thin book: no asks on the called side"
    if recheck_mid is not None and abs(recheck_mid - mid) > RECHECK_DRIFT:
        return (f"conflicting data on re-check: mid moved {mid:.3f} -> "
                f"{recheck_mid:.3f} (> {RECHECK_DRIFT}) between checks")
    return None


def spot_displacement(candles, window_start):
    """(reference, spot_now, displacement, direction) from Coinbase 1m
    candles, the Desk's construction exactly: the reference is the open
    of the window-start candle (falling back to the earliest candle's
    open), spot_now is the close of the latest candle. Candle rows are
    [time, low, high, open, close, volume]."""
    if not candles:
        raise RuntimeError("Coinbase returned no candles")
    by_time = {int(c[0]): c for c in candles}
    ref_candle = by_time.get(window_start)
    if ref_candle is None:
        ref_candle = by_time[min(by_time)]
    reference = float(ref_candle[3])          # open of window-start candle
    latest = by_time[max(by_time)]
    spot_now = float(latest[4])               # close of latest candle
    displacement = (spot_now - reference) / reference
    direction = "Up" if displacement >= 0 else "Down"
    return reference, spot_now, displacement, direction


def book_snapshot(book, mid, *, now_epoch):
    """Best ask/bid, total ask/bid depth and book age from one CLOB book
    payload, the Desk's construction exactly (depth = sum of ALL levels
    on the side; age from the book's own millisecond timestamp)."""
    asks = book.get("asks") or []
    bids = book.get("bids") or []
    best_ask = min((float(a["price"]) for a in asks), default=None)
    best_bid = max((float(b["price"]) for b in bids), default=None)
    return {
        "mid": mid,
        "best_ask": best_ask,
        "best_bid": best_bid,
        "ask_depth": sum(float(a["size"]) for a in asks),
        "bid_depth": sum(float(b["size"]) for b in bids),
        "book_age_s": now_epoch - int(book["timestamp"]) / 1000.0,
    }


class PolymarketTriggerChallenger:
    """The ported trigger rule's RivaL ledger: own tables, shadow only."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            auto_id = self.store.database.auto_increment_primary_key
            with self.store.connect() as conn:
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS rival_poly_trigger_calls (
                        slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        window_start INTEGER NOT NULL,
                        opens_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                        issued_at TEXT NOT NULL, direction TEXT NOT NULL,
                        entry_price DOUBLE PRECISION NOT NULL,
                        mid_price DOUBLE PRECISION NOT NULL,
                        up_ask DOUBLE PRECISION, down_ask DOUBLE PRECISION,
                        market_baseline DOUBLE PRECISION,
                        displacement DOUBLE PRECISION NOT NULL,
                        reference_price DOUBLE PRECISION NOT NULL,
                        spot_price DOUBLE PRECISION NOT NULL,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_trigger_rejections (
                        id {auto_id}, slug TEXT NOT NULL,
                        window_start INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL, direction TEXT NOT NULL,
                        reject_reason TEXT NOT NULL,
                        mid_price DOUBLE PRECISION,
                        trigger_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_poly_trigger_rejections_slug
                        ON rival_poly_trigger_rejections(slug);
                """)
            self._initialized = True

    def already_fired(self, slug: str) -> bool:
        self.initialize()
        with self.store.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM rival_poly_trigger_calls WHERE slug=?",
                (slug,),
            ).fetchone() is not None

    def _no_trigger_logged(self, slug: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM rival_poly_trigger_rejections "
                "WHERE slug=? AND reject_reason LIKE 'no_trigger%'",
                (slug,),
            ).fetchone() is not None

    def record_call(self, *, slug, condition_id, resolution_source,
                    window_start, issued_at: datetime, direction,
                    entry_price, mid_price, up_ask, down_ask, displacement,
                    reference_price, spot_price, trigger_meta) -> bool:
        """Insert the one call for this window; False when it already had
        one (the Desk's restart dedupe, enforced by the primary key)."""
        self.initialize()
        opens = datetime.fromtimestamp(window_start, UTC)
        expires = datetime.fromtimestamp(window_start + WINDOW_SECONDS, UTC)
        baseline = (up_ask / (up_ask + down_ask)
                    if up_ask is not None and down_ask is not None
                    and up_ask + down_ask > 0 else None)
        evidence = canonical({
            "model": MODEL, "slug": slug, "condition_id": condition_id,
            "window_start": window_start, "direction": direction,
            "entry_price": entry_price, "mid_price": mid_price,
            "up_ask": up_ask, "down_ask": down_ask,
            "displacement": displacement, "reference_price": reference_price,
            "spot_price": spot_price, "trigger": trigger_meta,
            "rule_source": "trading-desk live_trigger.py/lane_engine.py "
                           "as read 2026-12-02",
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_trigger_calls
                   (slug,condition_id,asset,horizon,resolution_source,
                    window_start,opens_at,expires_at,issued_at,direction,
                    entry_price,mid_price,up_ask,down_ask,market_baseline,
                    displacement,reference_price,spot_price,
                    evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(slug) DO NOTHING""",
                (slug, condition_id, ASSET, WINDOW_SECONDS // 60,
                 resolution_source, window_start, opens.isoformat(),
                 expires.isoformat(), issued_at.isoformat(),
                 "UP" if direction == "Up" else "DOWN",
                 entry_price, mid_price, up_ask, down_ask, baseline,
                 displacement, reference_price, spot_price, digest, evidence),
            )
        return cur.rowcount > 0

    def record_rejection(self, *, slug, window_start, recorded_at: datetime,
                         direction, reject_reason, mid_price,
                         trigger_meta) -> bool:
        """Append a rejection row. A ``no_trigger`` row is written at most
        once per window (the Desk's idempotence rule); final-check
        rejections append per failed attempt, as the Desk's ledger does."""
        self.initialize()
        if reject_reason.startswith("no_trigger") \
                and self._no_trigger_logged(slug):
            return False
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_trigger_rejections
                   (slug,window_start,recorded_at,direction,reject_reason,
                    mid_price,trigger_json) VALUES (?,?,?,?,?,?,?)""",
                (slug, window_start, recorded_at.isoformat(),
                 "UP" if direction == "Up" else "DOWN", reject_reason,
                 mid_price, canonical(trigger_meta or {})),
            )
        return True

    def summary(self) -> dict:
        self.initialize()
        with self.store.connect() as conn:
            calls = conn.execute(
                """SELECT c.*, o.direction AS outcome
                   FROM rival_poly_trigger_calls c
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=c.slug AND o.condition_id=c.condition_id"""
            ).fetchall()
            rejections = conn.execute(
                "SELECT COUNT(*) AS n, "
                "SUM(CASE WHEN reject_reason LIKE 'no_trigger%' "
                "THEN 1 ELSE 0 END) AS no_trigger "
                "FROM rival_poly_trigger_rejections"
            ).fetchone()
        graded = wins = 0
        nets = []
        call_brier = market_brier = 0.0
        brier_n = 0
        for row in calls:
            outcome = row["outcome"]
            if outcome not in ("UP", "DOWN"):
                continue
            graded += 1
            won = outcome == row["direction"]
            wins += int(won)
            issued = datetime.fromisoformat(str(row["issued_at"]))
            rate = polymarket_scheduled_fee_rate(
                asset=row["asset"], horizon=int(row["horizon"]),
                issued_at=issued)
            entry = float(row["entry_price"])
            nets.append((1.0 if won else 0.0) - entry
                        - polymarket_fee(entry, rate))
            if row["market_baseline"] is not None:
                y = 1.0 if outcome == "UP" else 0.0
                p = 1.0 if row["direction"] == "UP" else 0.0
                call_brier += (p - y) ** 2
                market_brier += (float(row["market_baseline"]) - y) ** 2
                brier_n += 1
        return {
            "model": MODEL,
            "calls": len(calls),
            "graded": graded,
            "wins": wins,
            "pending": len(calls) - graded,
            "after_fee_mean_net_cents": (
                sum(nets) / len(nets) * 100 if nets else None),
            "call_brier": call_brier / brier_n if brier_n else None,
            "market_baseline_brier": market_brier / brier_n if brier_n else None,
            "rejections": int(rejections["n"] or 0),
            "no_trigger_windows": int(rejections["no_trigger"] or 0),
            "desk_history": DESK_HISTORY_NOTE,
            "promoted": False,
        }


async def watch_window(challenger, *, slug, condition_id, resolution_source,
                       window_start, up_token_id, down_token_id,
                       fetch_spot, fetch_book, fetch_recheck,
                       now_fn=time.time, sleep_fn=asyncio.sleep,
                       log=lambda message: None):
    """Supervise ONE window, the Desk watcher's flow exactly, with async
    fetchers injected. ``fetch_spot()`` returns Coinbase candle rows;
    ``fetch_book(token_id)`` returns (book dict, midpoint float);
    ``fetch_recheck(token_id)`` returns a fresh midpoint float. Records
    into the challenger's ledger and returns a summary dict."""
    window_end = window_start + WINDOW_SECONDS

    if await asyncio.to_thread(challenger.already_fired, slug):
        log(f"SKIP: window {window_start} already has a call (idempotent).")
        return {"outcome": "already_fired", "polls": 0}

    poll_count = 0
    trigger_hits = 0
    consec_failures = 0
    max_abs_disp = 0.0
    max_disp_direction = None
    min_travelled_mid = None
    fired = False

    while True:
        now = int(now_fn())
        if now >= window_end:
            break
        mono_start = time.monotonic()
        try:
            candles = await fetch_spot()
            reference, spot_now, displacement, direction = \
                spot_displacement(candles, window_start)
            token_id = up_token_id if direction == "Up" else down_token_id
            book, mid = await fetch_book(token_id)
            snap = book_snapshot(book, mid, now_epoch=now)
            consec_failures = 0
        except Exception as exc:  # noqa: BLE001 - the Desk counts poll failures
            consec_failures += 1
            log(f"poll FAILED ({exc}); consecutive failures: {consec_failures}")
            if consec_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                return {"outcome": "error", "polls": poll_count,
                        "error": str(exc)}
            await _sleep_to_cadence(mono_start, sleep_fn)
            continue
        poll_count += 1
        poll = {
            "elapsed_s": now - window_start,
            "remaining_s": window_end - now,
            "displacement": displacement,
            "direction": direction,
            "reference": reference,
            "spot_now": spot_now,
            "token_id": token_id,
            "other_token_id": down_token_id if direction == "Up"
                              else up_token_id,
            **snap,
        }
        if abs(displacement) > max_abs_disp:
            max_abs_disp = abs(displacement)
            max_disp_direction = direction
        if mid is not None and (min_travelled_mid is None
                                or mid < min_travelled_mid):
            min_travelled_mid = mid

        ok, reason = evaluate_trigger(poll)
        log(f"poll {poll_count} t={poll['elapsed_s']}s "
            f"disp {displacement:+.4%} mid {mid} -> {reason}")
        if ok:
            trigger_hits += 1
            try:
                recheck_mid = await fetch_recheck(token_id)
            except Exception:  # noqa: BLE001 - Desk: no drift reading
                recheck_mid = None
            rejection = final_skeptic_check(poll, recheck_mid)
            trigger_meta = {
                "poll_count": poll_count,
                "elapsed_at_trigger_s": poll["elapsed_s"],
                "displacement_pct": displacement * 100.0,
                "mid_at_trigger": mid,
                "book_age_s": poll["book_age_s"],
                "ask_depth": poll["ask_depth"],
                "recheck_mid": recheck_mid,
                "recheck_drift": (abs(recheck_mid - mid)
                                  if recheck_mid is not None else None),
                "feed": "rest-poll",
            }
            if rejection is not None:
                await asyncio.to_thread(
                    challenger.record_rejection,
                    slug=slug, window_start=window_start,
                    recorded_at=datetime.fromtimestamp(now, UTC),
                    direction=direction, reject_reason=rejection,
                    mid_price=mid, trigger_meta=trigger_meta)
                log(f"TRIGGER but SKEPTIC REJECTED: {rejection} — "
                    f"keep watching")
            else:
                other_ask = None
                try:
                    other_book, _other_mid = await fetch_book(
                        poll["other_token_id"])
                    other_ask = book_snapshot(
                        other_book, _other_mid, now_epoch=now)["best_ask"]
                except Exception:  # noqa: BLE001 - context only, as the Desk
                    log("other-side book unavailable at fire; baseline "
                        "ask for that side stays unknown")
                up_ask = poll["best_ask"] if direction == "Up" else other_ask
                down_ask = other_ask if direction == "Up" \
                    else poll["best_ask"]
                inserted = await asyncio.to_thread(
                    challenger.record_call,
                    slug=slug, condition_id=condition_id,
                    resolution_source=resolution_source,
                    window_start=window_start,
                    issued_at=datetime.fromtimestamp(now, UTC),
                    direction=direction, entry_price=poll["best_ask"],
                    mid_price=mid, up_ask=up_ask, down_ask=down_ask,
                    displacement=displacement, reference_price=reference,
                    spot_price=spot_now, trigger_meta=trigger_meta)
                log(f"{'FIRED' if inserted else 'SKIP fire (dedupe)'}: "
                    f"{slug} {direction} @ {poll['best_ask']} "
                    f"(trigger t={poll['elapsed_s']}s)")
                fired = True
                break
        await _sleep_to_cadence(mono_start, sleep_fn)

    if fired:
        return {"outcome": "fired", "polls": poll_count,
                "trigger_hits": trigger_hits}
    if await asyncio.to_thread(challenger.already_fired, slug):
        return {"outcome": "already_fired", "polls": poll_count}
    if trigger_hits > 0:
        return {"outcome": "triggered_but_rejected", "polls": poll_count,
                "trigger_hits": trigger_hits}
    direction = max_disp_direction or "Up"
    await asyncio.to_thread(
        challenger.record_rejection,
        slug=slug, window_start=window_start,
        recorded_at=datetime.fromtimestamp(int(now_fn()), UTC),
        direction=direction,
        reject_reason=(
            f"no_trigger: trigger conditions never met in {poll_count} "
            f"polls (max |displacement| {max_abs_disp:.4%}, closest "
            f"travelled-side mid {min_travelled_mid})"),
        mid_price=None,
        trigger_meta={"polls": poll_count,
                      "max_abs_displacement_pct": max_abs_disp * 100.0,
                      "min_travelled_mid": min_travelled_mid,
                      "trigger_hits": 0, "feed": "rest-poll"})
    return {"outcome": "no_trigger", "polls": poll_count, "trigger_hits": 0,
            "max_abs_displacement_pct": max_abs_disp * 100.0,
            "min_travelled_mid": min_travelled_mid}


async def _sleep_to_cadence(mono_start, sleep_fn):
    """Sleep the remainder of the target poll interval: fetch time counts
    toward the interval (the Desk's cadence discipline, async form)."""
    spent = time.monotonic() - mono_start
    await sleep_fn(max(0.0, POLL_TARGET_S - spent))
