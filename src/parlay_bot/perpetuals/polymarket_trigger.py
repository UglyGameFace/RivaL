"""Desk trigger rule, ported as-is, as a Polymarket shadow challenger.

Slice 1 of the engine rebuild (owner order 2026-12-01; plan in the
rebuild program folder). The WHEN of the new engine: the Trading Desk's
live trigger lane (``btc-15m-live``), read from the Desk's own code —
``runner/live_trigger.py`` (rule, frozen constants, watcher) and
``runner/lane_engine.py`` (Skeptic constants, spot/book construction) —
as it stood 2026-12-02 ~04:11Z. The Desk's websocket file is a
data-path variant that imports this identical rule; the rule ported
here is the shared one, unchanged, thresholds untuned.

The rule: watch the whole window; fire once, the moment spot has
travelled (|displacement| >= 0.05% vs the window-start reference —
the open of the Coinbase window-start 1m candle) but the travelled
side's book has not finished repricing (midpoint <= 0.90, book <= 10s
old, travelled-side ask depth >= 100 shares), no earlier than 120s in
and never with < 45s left; then pass the frozen Skeptic's final check
at the trigger moment (coin-flip band, re-check midpoint drift > 0.10,
no asks). One call per window, ever. Windows that never trigger are
part of the record (a ``no_trigger`` rejection carrying the closest
approach).

Slice S1b — the pre-registered variant matrix. Tuning lives in RivaL
as challenger variants around the as-is port: each variant changes
exactly ONE setting off the base and keeps its own ledger identity
(the ledger tables carry a ``model`` column; nothing is pooled, no
variant's record is read off another's):

    polymarket-desk-trigger-v1          BASE (120s / 0.05% / mid <= 0.90)
    polymarket-desk-trigger-early30-v1  earliest fire 120s -> 30s
    polymarket-desk-trigger-early60-v1  earliest fire 120s -> 60s
    polymarket-desk-trigger-late180-v1  earliest fire 120s -> 180s
    polymarket-desk-trigger-disp03-v1   displacement floor 0.05% -> 0.03%
    polymarket-desk-trigger-disp08-v1   displacement floor 0.05% -> 0.08%
    polymarket-desk-trigger-cap80-v1    entry cap mid <= 0.90 -> 0.80

Coverage is BTC/ETH/SOL/XRP x 5m/15m/60m: ONE watcher per
(asset, window) scope evaluating every variant on each shared poll.
Variant constants are data (``TriggerVariant``), never code forks,
and are not retuned per window — window length is a scope, not a
knob. Every variant starts at zero, shadow first, same gate.

One interaction is on the record, not smoothed over: the frozen
Skeptic's coin-flip check keeps its own floor (``COINFLIP_MIN_MOVE``
0.05%), so disp03 trigger hits in the 0.03–0.05% band are still
rejected when the mid sits in the coin-flip band — the variant
changes one setting, and this is what that means in practice.

Shadow only: this challenger writes its own tables, is graded on
``rival_polymarket_ai_outcomes`` like every Polymarket challenger, is
scored against the market price at issuance (the Dec 1 baseline), and
is never wired into ``selected()`` or any presented call. ``promoted``
is always False; promotion, if it ever happens, goes through the
unchanged gate on a family's own forward record.

Desk-side history, context only — it counts as ZERO RivaL evidence:
the Desk's frozen 15m lane stands at 12 graded / 6 wins / about -5c
per call average, and the Desk's small 5m lanes are 2-for-2 on tiny
samples. This challenger starts at zero in RivaL's ledger.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-desk-trigger-v1"
# The fire-offset test's +30 s lane model (see VARIANTS below):
# a named constant because the bot's scope loops gate this one
# variant's in-bot evaluation on the test's kill-switch flag.
EARLY30_MODEL = "polymarket-desk-trigger-early30-v1"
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
# WS-path evaluation coalescing (2026-12-15, loop-saturation fix):
# at most one evaluation per scope per interval. 0.25s is 12x faster
# than the designed 3.0s REST cadence, so a trigger is delayed by at
# most a quarter second — immaterial against the 120s minimum-elapsed
# and 10s book-age tolerances — while capping the per-scope rate the
# live WS firehose was driving at ~69 evaluations/second.
WS_EVAL_MIN_INTERVAL_S = 0.25
MIN_ELAPSED_S = 120
MIN_REMAINING_S = 45
TRIGGER_MIN_DISPLACEMENT = 0.0005   # 0.05%
TRIGGER_MAX_MID = 0.90
TRIGGER_MAX_BOOK_AGE_S = 10.0
TRIGGER_MIN_ASK_DEPTH = 100.0
MAX_CONSECUTIVE_POLL_FAILURES = 3
# Candle staleness bar for the trigger's spot read (2026-12-21,
# owner order after the 2026-12-19 halt): the candle series runs
# on a 60s cadence and a live endpoint serves the currently
# forming candle, so a healthy newest candle starts <60s before
# the fetch. The bar is 60s + 30s of endpoint/request lag: past
# it, at least one full candle is missing from a feed the trigger
# polls every ~3s — the data is not live, however healthy the HTTP
# status looks. On 2026-12-19 Coinbase answered 200 for ~35 min
# with candles frozen at the outage start; the frozen tail's age
# was ~102 min when the API "recovered", so this bar rejects that
# shape from the first guarded poll.
SPOT_CANDLE_MAX_AGE_S = 90.0


class StaleSpotData(RuntimeError):
    """The trigger's Coinbase candle read is not live data: the
    newest candle is older than SPOT_CANDLE_MAX_AGE_S, or the
    window-start candle is absent (its open is the displacement
    reference — never substituted). Raised instead of computing a
    displacement from frozen data; the poll loops count it as a
    poll failure, exactly like a failed fetch. Carries the
    observed newest-candle age in seconds when there is one."""

    def __init__(self, message, *, age_s=None):
        super().__init__(message)
        self.age_s = age_s

REST_SHADOW_ENV = "RIVAL_POLY_TRIGGER_REST_SHADOW"


def rest_shadow_enabled() -> bool:
    """Opt-in env flag for the REST parity shadow: only an explicit
    truthy value enables it. The shadow records nothing of its own —
    it exists only to fill one parity row per window — and it polls
    REST on the shared reader client for every scope, so it is OFF
    by default (owner order 2026-12-04, after the live reader
    timeouts). Set ``RIVAL_POLY_TRIGGER_REST_SHADOW=1`` to re-enable
    parity collection."""
    return os.environ.get(REST_SHADOW_ENV, "").strip().lower() in (
        "1", "true", "yes", "on")

# ---- Frozen Skeptic constants (Desk lane_engine) ----
COINFLIP_BAND = (0.47, 0.53)
COINFLIP_MIN_MOVE = 0.0005    # 0.05% — edge must be at least this in the band
RECHECK_DRIFT = 0.10


@dataclass(frozen=True)
class TriggerVariant:
    """One challenger identity in the matrix, carried as data.

    The S1b variants are the base rule with exactly one setting
    changed, evaluated in every scope. The window-fitted variants
    (Dec 3 owner order) change the three rule settings together and
    are scoped: ``windows`` names the window lengths (seconds) the
    variant is evaluated in — empty means every window. A variant's
    ``min_remaining_s`` defaults to the base rule's; only the
    window-fitted variants carry their own."""

    model: str
    min_elapsed_s: int = MIN_ELAPSED_S
    min_displacement: float = TRIGGER_MIN_DISPLACEMENT
    max_mid: float = TRIGGER_MAX_MID
    min_remaining_s: int = MIN_REMAINING_S
    windows: tuple = ()

    def applies_to(self, window_seconds: int) -> bool:
        return not self.windows or window_seconds in self.windows


BASE_VARIANT = TriggerVariant(MODEL)
VARIANTS = (
    BASE_VARIANT,
    TriggerVariant("polymarket-desk-trigger-early60-v1", min_elapsed_s=60),
    TriggerVariant("polymarket-desk-trigger-late180-v1", min_elapsed_s=180),
    TriggerVariant("polymarket-desk-trigger-disp03-v1",
                   min_displacement=0.0003),
    TriggerVariant("polymarket-desk-trigger-disp08-v1",
                   min_displacement=0.0008),
    TriggerVariant("polymarket-desk-trigger-cap80-v1", max_mid=0.80),
    # Fire-offset test (pre-registered 2026-12-24,
    # rival-fire-offset-test-preregistration-20261223): the +30 s
    # lane of the earliest-fire-floor matrix, appended after the
    # S1b six so the frozen matrix's order is untouched. It exists
    # only for that test — the bot evaluates it in-bot only while
    # the test's flag is on (RIVAL_COMPOSED_OFFSET_LANES_ENABLED).
    TriggerVariant(EARLY30_MODEL, min_elapsed_s=30),
    # ---- Window-fitted variants (owner order 2026-12-03): the base
    # constants are the 15-minute numbers, and the S1b matrix carried
    # them unchanged onto the 5m and 60m windows. These two variants
    # fit all three settings per window, from production measurements
    # (full derivation in the slice report,
    # rival-engine-rebuild-20261201/WINDOW-FIT-REPORT.md):
    # * displacement floor — equal poll-moment selectivity: the
    #   floor sits at the same point of each window's own
    #   |displacement| distribution (recorded Polymarket
    #   settlement-index ticks, 401,324 ticks 2026-11-20..12-03).
    #   The base 0.05% sits at CDF 0.3014 of the 15m distribution;
    #   that quantile is 0.024% at 5m and 0.106% at 60m (the rule
    #   returns exactly 0.05% on its 15m anchor).
    # * earliest fire / latest fire — the base constants are 13.3%
    #   and 5.0% of the 900s window; the fractions are held constant
    #   (40s/15s at 5m, 480s/180s at 60m).
    # * entry cap — fitted so the variant's median entry mid matches
    #   the 15m base's measured 0.65: the recorded 5m cap response
    #   (cap 0.80 -> median mid 0.73; cap 0.90 -> 0.79) puts that at
    #   0.67. At 60m the measured median is 0.58 at both recorded
    #   caps — already cheaper than the anchor — so the cap stays
    #   at the base 0.90.
    # The 15m scopes need no fitted variant: the base rule IS the
    # 15-minute fit (the floor rule reproduces 0.05% exactly there).
    TriggerVariant("polymarket-desk-trigger-winfit5-v1",
                   min_elapsed_s=40, min_displacement=0.00024,
                   max_mid=0.67, min_remaining_s=15, windows=(300,)),
    TriggerVariant("polymarket-desk-trigger-winfit60-v1",
                   min_elapsed_s=480, min_displacement=0.00106,
                   max_mid=0.90, min_remaining_s=180, windows=(3600,)),
)
VARIANTS_BY_MODEL = {variant.model: variant for variant in VARIANTS}


def _variant_evidence(variant):
    """The variant's full constant set, recorded in call and
    rejection evidence — the provenance a reader needs to know
    exactly which rule produced the row."""
    return {"min_elapsed_s": variant.min_elapsed_s,
            "min_displacement": variant.min_displacement,
            "max_mid": variant.max_mid,
            "min_remaining_s": variant.min_remaining_s,
            "windows": list(variant.windows)}

# ---- Coverage: scopes are (asset, window). The S1b variants are
# evaluated in every scope with the same constants; the
# window-fitted variants are evaluated only in their fitted window.
# ----
ASSETS = ("BTC", "ETH", "SOL", "XRP")
WINDOW_SCOPES = (300, 900, 3600)
COINBASE_PAIRS = {"BTC": "BTC-USD", "ETH": "ETH-USD",
                  "SOL": "SOL-USD", "XRP": "XRP-USD"}
SCOPES = tuple((asset, window) for asset in ASSETS
               for window in WINDOW_SCOPES)


def evaluate_trigger(poll, variant=BASE_VARIANT):
    """Pure trigger evaluation on one poll dict under one variant's
    constants. Returns (True, 'TRIGGER') or (False, reason). Poll keys:
    elapsed_s, remaining_s, displacement (signed fraction), mid,
    book_age_s, ask_depth. The base variant reproduces the Desk rule
    1:1; variants differ only in the constants they carry."""
    if poll["elapsed_s"] < variant.min_elapsed_s:
        return False, (f"too early: {poll['elapsed_s']}s < "
                       f"{variant.min_elapsed_s}s")
    if poll["remaining_s"] < variant.min_remaining_s:
        return False, (f"too late: {poll['remaining_s']}s remaining < "
                       f"{variant.min_remaining_s}s")
    if abs(poll["displacement"]) < variant.min_displacement:
        return False, (f"move too small: |displacement| "
                       f"{abs(poll['displacement']):.4%} < "
                       f"{variant.min_displacement:.2%}")
    if poll["mid"] is None or poll["mid"] > variant.max_mid:
        return False, (f"already repriced: travelled mid {poll['mid']} > "
                       f"{variant.max_mid}")
    if poll["book_age_s"] > TRIGGER_MAX_BOOK_AGE_S:
        return False, (f"book stale: age {poll['book_age_s']:.1f}s > "
                       f"{TRIGGER_MAX_BOOK_AGE_S:.0f}s")
    if poll["ask_depth"] < TRIGGER_MIN_ASK_DEPTH:
        return False, (f"thin book: ask depth {poll['ask_depth']:.1f} < "
                       f"{TRIGGER_MIN_ASK_DEPTH:.0f}")
    return True, "TRIGGER"


def final_skeptic_check(poll, recheck_mid):
    """The frozen Skeptic filters not subsumed by the trigger, applied
    at the trigger moment. Returns a rejection string or None. Ported 1:1.
    Shared by every variant, unchanged — including its coin-flip floor,
    which disp03 hits in the 0.03–0.05% band still answer to."""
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


def spot_displacement(candles, window_start, *, now_epoch):
    """(reference, spot_now, displacement, direction) from Coinbase 1m
    candles, the Desk's construction: the reference is the open of
    the window-start candle, spot_now is the close of the latest
    candle. Candle rows are [time, low, high, open, close, volume].

    Staleness guard (2026-12-21): the read fails closed with
    StaleSpotData when the newest candle is older than
    SPOT_CANDLE_MAX_AGE_S at ``now_epoch``, or when the
    window-start candle is absent. The Desk's earliest-candle
    substitution is gone: a missing window-start candle means the
    reference would be some other minute's open, and frozen data
    served as live is how the 2026-12-19 halt passed 35 minutes of
    dead candles as a live feed."""
    if not candles:
        raise RuntimeError("Coinbase returned no candles")
    by_time = {int(c[0]): c for c in candles}
    newest_start = max(by_time)
    age_s = float(now_epoch - newest_start)
    if age_s > SPOT_CANDLE_MAX_AGE_S:
        raise StaleSpotData(
            f"Coinbase candle data stale: newest candle {age_s:.0f}s "
            f"old (> {SPOT_CANDLE_MAX_AGE_S:.0f}s)", age_s=age_s)
    ref_candle = by_time.get(window_start)
    if ref_candle is None:
        raise StaleSpotData(
            f"Coinbase returned no window-start candle for "
            f"{window_start}", age_s=age_s)
    reference = float(ref_candle[3])          # open of window-start candle
    latest = by_time[newest_start]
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


_CALLS_DDL = """
    CREATE TABLE IF NOT EXISTS rival_poly_trigger_calls (
        model TEXT NOT NULL, slug TEXT NOT NULL,
        condition_id TEXT NOT NULL,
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
        evidence_json TEXT NOT NULL,
        PRIMARY KEY(model, slug)
    );
"""

_CALLS_COLUMNS = (
    "slug", "condition_id", "asset", "horizon", "resolution_source",
    "window_start", "opens_at", "expires_at", "issued_at", "direction",
    "entry_price", "mid_price", "up_ask", "down_ask", "market_baseline",
    "displacement", "reference_price", "spot_price",
    "evidence_sha256", "evidence_json",
)


def _table_columns(conn, backend, table):
    """Column names of an existing table, on either store backend."""
    if backend == "postgres":
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name=?", (table,),
        ).fetchall()
        return {str(row["column_name"]) for row in rows}
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


class PolymarketTriggerChallenger:
    """The ported trigger rule's RivaL ledger: own tables, shadow only.
    One instance serves every variant and scope; the ``model`` column
    is the per-variant ledger identity and nothing is pooled."""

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
            backend = self.store.database.backend
            with self.store.connect() as conn:
                conn.executescript(f"""
                    {_CALLS_DDL}
                    CREATE TABLE IF NOT EXISTS rival_poly_trigger_rejections (
                        id {auto_id}, model TEXT NOT NULL,
                        slug TEXT NOT NULL,
                        window_start INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL, direction TEXT NOT NULL,
                        reject_reason TEXT NOT NULL,
                        mid_price DOUBLE PRECISION,
                        trigger_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_poly_trigger_rejections_slug
                        ON rival_poly_trigger_rejections(slug);
                """)
                self._migrate_s1_tables(conn, backend)
                conn.executescript("""
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_rejections_model
                        ON rival_poly_trigger_rejections(model,slug);
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_calls_expiry_cover
                        ON rival_poly_trigger_calls(expires_at,slug,condition_id);
                """)
            self._initialized = True

    def _migrate_s1_tables(self, conn, backend):
        """Bring the slice-1 tables (keyed by slug alone, no variant
        identity) onto the S1b shape. Existing rows are the base
        variant's record — they are re-keyed under its model id, never
        dropped, never re-attributed. Idempotent: a table already
        carrying ``model`` is left exactly as it is."""
        if "model" not in _table_columns(
                conn, backend, "rival_poly_trigger_calls"):
            conn.execute(
                "ALTER TABLE rival_poly_trigger_calls "
                "RENAME TO rival_poly_trigger_calls_s1_legacy")
            conn.execute(_CALLS_DDL.replace("IF NOT EXISTS ", ""))
            columns = ",".join(_CALLS_COLUMNS)
            conn.execute(
                f"INSERT INTO rival_poly_trigger_calls (model,{columns}) "
                f"SELECT ?,{columns} "
                "FROM rival_poly_trigger_calls_s1_legacy",
                (MODEL,),
            )
            conn.execute("DROP TABLE rival_poly_trigger_calls_s1_legacy")
        if "model" not in _table_columns(
                conn, backend, "rival_poly_trigger_rejections"):
            conn.execute(
                "ALTER TABLE rival_poly_trigger_rejections "
                "ADD COLUMN model TEXT")
            conn.execute(
                "UPDATE rival_poly_trigger_rejections SET model=? "
                "WHERE model IS NULL", (MODEL,))

    def already_fired(self, slug: str, model: str = MODEL) -> bool:
        self.initialize()
        with self.store.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM rival_poly_trigger_calls "
                "WHERE model=? AND slug=?",
                (model, slug),
            ).fetchone() is not None

    def fired_models(self, slug: str) -> set:
        """Every variant identity that already holds this window's call
        (the restart dedupe, evaluated once per window per scope)."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT model FROM rival_poly_trigger_calls WHERE slug=?",
                (slug,),
            ).fetchall()
        return {str(row["model"]) for row in rows}

    def _no_trigger_logged(self, slug: str, model: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM rival_poly_trigger_rejections "
                "WHERE model=? AND slug=? "
                "AND reject_reason LIKE 'no_trigger%'",
                (model, slug),
            ).fetchone() is not None

    def record_call(self, *, slug, condition_id, resolution_source,
                    window_start, issued_at: datetime, direction,
                    entry_price, mid_price, up_ask, down_ask, displacement,
                    reference_price, spot_price, trigger_meta,
                    model: str = MODEL, asset: str = ASSET,
                    window_seconds: int = WINDOW_SECONDS) -> bool:
        """Insert the one call for this window under one variant's
        identity; False when that variant already had one (the Desk's
        restart dedupe, enforced by the (model, slug) primary key)."""
        self.initialize()
        variant = VARIANTS_BY_MODEL.get(model, BASE_VARIANT)
        opens = datetime.fromtimestamp(window_start, UTC)
        expires = datetime.fromtimestamp(window_start + window_seconds, UTC)
        baseline = (up_ask / (up_ask + down_ask)
                    if up_ask is not None and down_ask is not None
                    and up_ask + down_ask > 0 else None)
        evidence = canonical({
            "model": model, "slug": slug, "condition_id": condition_id,
            "window_start": window_start, "direction": direction,
            "entry_price": entry_price, "mid_price": mid_price,
            "up_ask": up_ask, "down_ask": down_ask,
            "displacement": displacement, "reference_price": reference_price,
            "spot_price": spot_price, "trigger": trigger_meta,
            "variant": _variant_evidence(variant),
            "rule_source": "trading-desk live_trigger.py/lane_engine.py "
                           "as read 2026-12-02",
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_trigger_calls
                   (model,slug,condition_id,asset,horizon,resolution_source,
                    window_start,opens_at,expires_at,issued_at,direction,
                    entry_price,mid_price,up_ask,down_ask,market_baseline,
                    displacement,reference_price,spot_price,
                    evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(model,slug) DO NOTHING""",
                (model, slug, condition_id, asset, window_seconds // 60,
                 resolution_source, window_start, opens.isoformat(),
                 expires.isoformat(), issued_at.isoformat(),
                 "UP" if direction == "Up" else "DOWN",
                 entry_price, mid_price, up_ask, down_ask, baseline,
                 displacement, reference_price, spot_price, digest, evidence),
            )
        return cur.rowcount > 0

    def record_rejection(self, *, slug, window_start, recorded_at: datetime,
                         direction, reject_reason, mid_price,
                         trigger_meta, model: str = MODEL) -> bool:
        """Append a rejection row under one variant's identity. A
        ``no_trigger`` row is written at most once per variant per
        window (the Desk's idempotence rule); final-check rejections
        append per failed attempt, as the Desk's ledger does."""
        self.initialize()
        if reject_reason.startswith("no_trigger") \
                and self._no_trigger_logged(slug, model):
            return False
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_trigger_rejections
                   (model,slug,window_start,recorded_at,direction,
                    reject_reason,mid_price,trigger_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (model, slug, window_start, recorded_at.isoformat(),
                 "UP" if direction == "Up" else "DOWN", reject_reason,
                 mid_price, canonical(trigger_meta or {})),
            )
        return True

    def summary(self, model: str = MODEL) -> dict:
        """One variant's own record — never pooled across variants."""
        self.initialize()
        with self.store.connect() as conn:
            calls = conn.execute(
                """SELECT c.*, o.direction AS outcome
                   FROM rival_poly_trigger_calls c
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=c.slug AND o.condition_id=c.condition_id
                   WHERE c.model=?""",
                (model,),
            ).fetchall()
            rejections = conn.execute(
                "SELECT COUNT(*) AS n, "
                "SUM(CASE WHEN reject_reason LIKE 'no_trigger%' "
                "THEN 1 ELSE 0 END) AS no_trigger "
                "FROM rival_poly_trigger_rejections WHERE model=?",
                (model,),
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
            "model": model,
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


SPOT_PARITY_RETENTION_DAYS = 30


def _spot_parity_sample_fields(prefix, sample):
    """Flatten one parity sample into its column values: the two
    sources' displacements, their difference in basis points, the
    direction agreement under the trigger's sign convention
    (displacement >= 0 is Up), and the shadow source's age."""
    if sample is None:
        return {f"{prefix}_cb_disp": None, f"{prefix}_sh_disp": None,
                f"{prefix}_diff_bp": None, f"{prefix}_dir_agree": None,
                f"{prefix}_sh_age_s": None}
    cb_disp = float(sample["cb_disp"])
    sh_disp = float(sample["sh_disp"])
    return {
        f"{prefix}_cb_disp": cb_disp,
        f"{prefix}_sh_disp": sh_disp,
        f"{prefix}_diff_bp": (sh_disp - cb_disp) * 10000.0,
        f"{prefix}_dir_agree": int((sh_disp >= 0) == (cb_disp >= 0)),
        f"{prefix}_sh_age_s": float(sample["sh_age_s"]),
    }


class TriggerSpotParityRecorder:
    """One row per (window, scope): the live Coinbase trigger read
    beside the shadow second source's read — the production
    SpotReference composite (a 3-of-4 median over Coinbase,
    Bitstamp, Gemini, Bitfinex) — at the base variant's decision
    points: the first poll at/after the base earliest-fire time,
    the base trigger moment, and the window's last poll. The
    shadow decides nothing; this table is the measured record a
    later fallback verdict reads.

    Why the composite keeps Coinbase as one quorum member: a
    Coinbase-free quorum cannot form today — measured 2026-12-21,
    Bitfinex's 1m candle history carries gaps deeper than ~173
    minutes back, so its consecutive-bar series never reaches the
    composite's 240-bar requirement and the venue permanently
    abstains, leaving only Bitstamp+Gemini (2 < quorum 3). The
    production composite is therefore the only second source that
    exists; Coinbase is one of up to four inputs to a median, not
    the read itself, and ``shadow_venues`` records which venues
    formed each window's composite so a later verdict can weight
    that. A frozen Coinbase still shows up: combine drops any
    source whose book is over 15s old, so a Coinbase freeze drops
    the composite to 2 usable venues and it abstains — the
    abstention is itself recorded (samples = 0).

    Retention: rows are pruned to SPOT_PARITY_RETENTION_DAYS on
    initialize and at most hourly on record — the measurement
    needs >=14 days, the table stays bounded (~1,600 windows/day
    across all scopes, so ~49k rows at the retention horizon)."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        self._last_prune_mono = 0.0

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
                        rival_poly_trigger_spot_parity (
                        id {auto_id},
                        slug TEXT NOT NULL UNIQUE,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        window_start INTEGER NOT NULL,
                        recorded_at TEXT NOT NULL,
                        feed TEXT NOT NULL,
                        shadow_venues TEXT,
                        base_outcome TEXT NOT NULL, base_fire_at TEXT,
                        samples INTEGER NOT NULL,
                        floor_hits INTEGER NOT NULL,
                        first_hit_elapsed_s DOUBLE PRECISION,
                        early_cb_disp DOUBLE PRECISION,
                        early_sh_disp DOUBLE PRECISION,
                        early_diff_bp DOUBLE PRECISION,
                        early_dir_agree INTEGER,
                        early_sh_age_s DOUBLE PRECISION,
                        fire_cb_disp DOUBLE PRECISION,
                        fire_sh_disp DOUBLE PRECISION,
                        fire_diff_bp DOUBLE PRECISION,
                        fire_dir_agree INTEGER,
                        fire_sh_age_s DOUBLE PRECISION,
                        end_cb_disp DOUBLE PRECISION,
                        end_sh_disp DOUBLE PRECISION,
                        end_diff_bp DOUBLE PRECISION,
                        end_dir_agree INTEGER,
                        end_sh_age_s DOUBLE PRECISION,
                        detail_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_spot_parity_window
                        ON rival_poly_trigger_spot_parity(window_start);
                """)
                # Gap-repair for tables created before the
                # shadow_venues column existed (the first deploy's
                # rows keep an unknown venue set, never a guess).
                if "shadow_venues" not in self.store.database.column_names(
                        conn, "rival_poly_trigger_spot_parity"):
                    conn.execute(
                        "ALTER TABLE rival_poly_trigger_spot_parity"
                        " ADD COLUMN shadow_venues TEXT")
                self._prune(conn, time.time())
            self._last_prune_mono = time.monotonic()
            self._initialized = True

    def _prune(self, conn, now_epoch):
        cutoff = int(now_epoch) - SPOT_PARITY_RETENTION_DAYS * 86400
        conn.execute(
            "DELETE FROM rival_poly_trigger_spot_parity "
            "WHERE window_start < ?", (cutoff,))

    def record(self, *, slug, asset, horizon, window_start, recorded_at,
               feed, base_outcome, base_fire_at, samples, floor_hits,
               first_hit_elapsed_s, early, fire, fire_sample_seen,
               end) -> bool:
        """Insert the window's row; False when the slug already has
        one. ``fire`` is the shadow sample at the base trigger
        moment — None with ``fire_sample_seen`` set means the base
        triggered while the shadow source abstained."""
        self.initialize()
        fields = {}
        for prefix, sample in (("early", early), ("fire", fire),
                               ("end", end)):
            fields.update(_spot_parity_sample_fields(prefix, sample))
        shadow_venues = next(
            (sample["venues"] for sample in (fire, early, end)
             if sample is not None and sample.get("venues")),
            None)
        detail = canonical({
            "early": early, "fire": fire, "end": end,
            "fire_sample_seen": bool(fire_sample_seen),
            "base_floor": BASE_VARIANT.min_displacement,
        })
        with self._lock, self.store.connect() as conn:
            if time.monotonic() - self._last_prune_mono > 3600:
                self._prune(conn, recorded_at.timestamp())
                self._last_prune_mono = time.monotonic()
            cur = conn.execute(
                """INSERT INTO rival_poly_trigger_spot_parity
                   (slug,asset,horizon,window_start,recorded_at,feed,
                    shadow_venues,
                    base_outcome,base_fire_at,samples,floor_hits,
                    first_hit_elapsed_s,
                    early_cb_disp,early_sh_disp,early_diff_bp,
                    early_dir_agree,early_sh_age_s,
                    fire_cb_disp,fire_sh_disp,fire_diff_bp,
                    fire_dir_agree,fire_sh_age_s,
                    end_cb_disp,end_sh_disp,end_diff_bp,
                    end_dir_agree,end_sh_age_s,detail_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                           ?,?,?,?,?,?,?)
                   ON CONFLICT(slug) DO NOTHING""",
                (slug, asset, horizon, window_start,
                 recorded_at.isoformat(), feed, shadow_venues,
                 base_outcome,
                 base_fire_at.isoformat() if base_fire_at else None,
                 int(samples), int(floor_hits), first_hit_elapsed_s,
                 fields["early_cb_disp"], fields["early_sh_disp"],
                 fields["early_diff_bp"], fields["early_dir_agree"],
                 fields["early_sh_age_s"],
                 fields["fire_cb_disp"], fields["fire_sh_disp"],
                 fields["fire_diff_bp"], fields["fire_dir_agree"],
                 fields["fire_sh_age_s"],
                 fields["end_cb_disp"], fields["end_sh_disp"],
                 fields["end_diff_bp"], fields["end_dir_agree"],
                 fields["end_sh_age_s"], detail),
            )
        return cur.rowcount > 0

    def summary(self) -> dict:
        """The accrual read for a later fallback verdict: how many
        windows carry a shadow sample at all, and at the base
        trigger moments, how far the shadow displacement sat from
        Coinbase's and whether the directions agreed."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT samples, floor_hits, base_outcome, "
                "fire_diff_bp, fire_dir_agree, shadow_venues "
                "FROM rival_poly_trigger_spot_parity").fetchall()
        windows = len(rows)
        with_shadow = sum(1 for row in rows if row["samples"] > 0)
        venues_known = [row["shadow_venues"] for row in rows
                        if row["samples"] > 0 and row["shadow_venues"]]
        coinbase_share = (
            sum(1 for venues in venues_known
                if "coinbase" in venues.split(",")) / len(venues_known)
            if venues_known else None)
        fire_diffs = sorted(
            abs(float(row["fire_diff_bp"])) for row in rows
            if row["fire_diff_bp"] is not None)
        fire_agree = [int(row["fire_dir_agree"]) for row in rows
                      if row["fire_dir_agree"] is not None]

        def _p95(values):
            if not values:
                return None
            return values[min(len(values) - 1,
                              int(0.95 * len(values)))]

        return {
            "windows": windows,
            "windows_with_shadow": with_shadow,
            "shadow_availability": (with_shadow / windows
                                    if windows else None),
            "fire_points_compared": len(fire_diffs),
            "fire_abs_diff_bp_mean": (
                sum(fire_diffs) / len(fire_diffs) if fire_diffs else None),
            "fire_abs_diff_bp_p95": _p95(fire_diffs),
            "fire_direction_agreement": (
                sum(fire_agree) / len(fire_agree) if fire_agree else None),
            "coinbase_in_shadow_share": coinbase_share,
        }


async def watch_window(challenger, *, slug, condition_id, resolution_source,
                       window_start, up_token_id, down_token_id,
                       fetch_spot, fetch_book, fetch_recheck,
                       variants=VARIANTS, window_seconds=WINDOW_SECONDS,
                       asset=ASSET, fire_observer=None, feed_factory=None,
                       parity_recorder=None, spot_shadow=None,
                       spot_parity_recorder=None,
                       now_fn=time.time, sleep_fn=asyncio.sleep,
                       mono_fn=time.monotonic,
                       log=lambda message: None):
    """Supervise ONE window for one (asset, window) scope, evaluating
    every applicable variant on each shared poll — the S1b
    shared-poll design: one spot/book read per poll serves all
    variants; each variant fires at most once, under its own
    identity, and keeps its own rejection record. Window-fitted
    variants are applicable only in their fitted window (see
    ``TriggerVariant.windows``). ``fetch_spot()`` returns Coinbase candle rows;
    ``fetch_book(token_id)`` returns (book dict, midpoint float);
    ``fetch_recheck(token_id)`` returns a fresh midpoint float.
    ``fire_observer`` (slice S2) is an optional async callback invoked
    once per recorded call with the fire's context dict; it is pure
    measurement — a failing observer never affects issuance.

    Slice S3 data paths: with ``feed_factory=None`` the watcher is the
    pure REST poller (rows stamped ``rest-poll``). With a factory, the
    watcher runs the websocket path (``polymarket_trigger_ws``):
    evaluations on stream events with a 1s housekeeping backstop —
    coalesced since 2026-12-15: an evaluation runs only when the feed
    version has changed since the last evaluation and at most once
    per ``WS_EVAL_MIN_INTERVAL_S`` per scope; data arriving inside
    the interval is evaluated with the latest state once the interval
    passes (never dropped), and a pending evaluation is flushed at
    window end. The per-poll log line fires only when the base
    outcome classification changes or a variant fires,
    rows stamped ``ws``; a stream down > 15s (or no spot ticker 15s
    into the window) falls back to REST polls FOR THE REST OF THE
    WINDOW, stamped ``rest-fallback``. While the WS path runs, a REST
    shadow evaluation (same rule, records nothing) can feed one parity
    row per variant at window end when ``parity_recorder`` is given —
    but only when the opt-in ``RIVAL_POLY_TRIGGER_REST_SHADOW`` flag
    is on; it is gated OFF by default (see ``rest_shadow_enabled``).

    Spot-source parity (2026-12-21): with ``spot_shadow`` given (an
    async callable returning the second spot source's own
    (reference, spot, source-age) legs for this window, or None when
    that source abstains), every evaluation samples it alongside the
    live Coinbase read, and at window end one row per window is
    written to ``spot_parity_recorder`` comparing the two sources at
    the base variant's decision points. The shadow decides nothing
    and changes no live behaviour; a failing shadow is a missing
    sample, never a failed window.
    Returns a summary dict with a per-variant outcome map."""
    from parlay_bot.perpetuals.polymarket_trigger_ws import (
        DOWN_THRESHOLD_S,
        FeedNotReady,
        StaleSpot,
        build_poll_from_feed,
    )

    # Window-fitted variants are evaluated only in their fitted
    # window; every other variant runs in every scope. The filter
    # lives here so every writer of this watcher (the in-bot scope
    # loops and the Virginia watcher package alike) scopes the
    # matrix identically.
    variants = tuple(variant for variant in variants
                     if variant.applies_to(window_seconds))
    window_end = window_start + window_seconds
    states = {variant.model: {"variant": variant, "fired": False,
                              "already": False, "hits": 0}
              for variant in variants}
    fired_at_start = await asyncio.to_thread(challenger.fired_models, slug)
    for model in fired_at_start:
        if model in states:
            states[model]["fired"] = True
            states[model]["already"] = True
    if all(state["fired"] for state in states.values()):
        log(f"SKIP: window {window_start} already has a call under "
            "every variant (idempotent).")
        return {"outcome": "already_fired", "polls": 0,
                "variants": {model: {"outcome": "already_fired",
                                     "trigger_hits": 0}
                             for model in states}}

    tally = {"polls": 0, "max_abs_disp": 0.0, "max_disp_direction": None,
             "min_travelled_mid": None}
    fire_times = {}
    feed_label = "rest-poll"
    feed_stats = {}

    # Spot-source parity tracking (measurement only): the shadow
    # source's pair sampled at every evaluation, kept at the base
    # variant's decision points — first eligible poll, the trigger
    # moment, and the window's last poll — plus whether the shadow
    # displacement ever crossed the base floor on its own.
    shadow_track = {"samples": 0, "early": None, "fire": None,
                    "fire_seen": False, "last": None, "floor_hits": 0,
                    "first_hit_elapsed_s": None}
    stale_spot_rejections = 0
    stale_spot_warned = False

    def note_feed_not_ready(exc):
        """Account for one WS poll that produced no evaluation. A
        StaleSpot rejection is the spot guard working: count it for
        the window stats and surface the first one per window at
        WARNING (it reaches the problem log) with its age."""
        nonlocal stale_spot_rejections, stale_spot_warned
        if isinstance(exc, StaleSpot):
            stale_spot_rejections += 1
            if not stale_spot_warned:
                stale_spot_warned = True
                _LOG.warning(
                    "RivaL trigger spot guard paused WS evaluations: "
                    "spot ticker %.1fs old", exc.age_s)

    last_poll_log_class = None

    async def evaluate_poll(poll, now, label):
        """One shared evaluation of every pending variant on one poll,
        whatever path produced it. Records calls/rejections under each
        variant's identity, stamped with the producing feed label.
        The per-poll log line is emitted only when the base outcome
        classification changes (fires and skeptic rejections log
        separately, always) — at WS event rates the unconditional
        line was ~650 log lines/second of event-loop work."""
        nonlocal last_poll_log_class
        displacement = poll["displacement"]
        direction = poll["direction"]
        mid = poll["mid"]
        token_id = poll["token_id"]
        if abs(displacement) > tally["max_abs_disp"]:
            tally["max_abs_disp"] = abs(displacement)
            tally["max_disp_direction"] = direction
        if mid is not None and (tally["min_travelled_mid"] is None
                                or mid < tally["min_travelled_mid"]):
            tally["min_travelled_mid"] = mid
        # Spot-source parity sample: the shadow source's own two
        # legs beside this poll's Coinbase legs. Pure measurement —
        # any failure here is a missing sample, never a failed poll.
        shadow_sample = None
        if spot_shadow is not None and spot_parity_recorder is not None:
            try:
                shadow_value = await spot_shadow()
            except Exception:  # noqa: BLE001 - shadow never breaks a poll
                shadow_value = None
            if shadow_value is not None:
                sh_reference, sh_spot, sh_age_s = shadow_value[:3]
                if sh_reference:
                    shadow_sample = {
                        "elapsed_s": poll["elapsed_s"],
                        "cb_reference": poll["reference"],
                        "cb_spot": poll["spot_now"],
                        "cb_disp": displacement,
                        "sh_reference": float(sh_reference),
                        "sh_spot": float(sh_spot),
                        "sh_disp": (float(sh_spot) - float(sh_reference))
                                   / float(sh_reference),
                        "sh_age_s": float(sh_age_s),
                    }
                    if len(shadow_value) > 3 and shadow_value[3]:
                        # Which venues formed the composite for
                        # this sample (interpretability of the gap:
                        # whether Coinbase sat inside it).
                        shadow_sample["venues"] = str(shadow_value[3])
                    shadow_track["samples"] += 1
                    shadow_track["last"] = shadow_sample
                    if shadow_track["early"] is None \
                            and poll["elapsed_s"] \
                            >= BASE_VARIANT.min_elapsed_s:
                        shadow_track["early"] = shadow_sample
                    if abs(shadow_sample["sh_disp"]) \
                            >= BASE_VARIANT.min_displacement:
                        shadow_track["floor_hits"] += 1
                        if shadow_track["first_hit_elapsed_s"] is None:
                            shadow_track["first_hit_elapsed_s"] = \
                                poll["elapsed_s"]
        _base_ok, base_reason = evaluate_trigger(poll, BASE_VARIANT)
        # The classification is the reason's head — the tail carries
        # the live numbers (elapsed, displacement, mid) that change
        # every poll without the outcome class changing.
        reason_class = base_reason.split(":", 1)[0]
        if reason_class != last_poll_log_class:
            last_poll_log_class = reason_class
            log(f"poll {tally['polls']} t={poll['elapsed_s']}s "
                f"disp {displacement:+.4%} mid {mid} -> {base_reason}")
        recheck_mid = ...
        skeptic_rejection = ...
        other_ask = ...
        for model, state in states.items():
            if state["fired"]:
                continue
            variant = state["variant"]
            ok, _reason = evaluate_trigger(poll, variant)
            if not ok:
                continue
            if model == MODEL and not shadow_track["fire_seen"]:
                # The base variant's trigger moment: keep this
                # poll's shadow sample (None when the shadow source
                # abstained at the moment that mattered — that is
                # itself part of the measurement).
                shadow_track["fire_seen"] = True
                shadow_track["fire"] = shadow_sample
            state["hits"] += 1
            if recheck_mid is ...:
                try:
                    recheck_mid = await fetch_recheck(token_id)
                except Exception:  # noqa: BLE001 - Desk: no drift reading
                    recheck_mid = None
                skeptic_rejection = final_skeptic_check(poll, recheck_mid)
            trigger_meta = {
                "poll_count": tally["polls"],
                "elapsed_at_trigger_s": poll["elapsed_s"],
                "displacement_pct": displacement * 100.0,
                "mid_at_trigger": mid,
                "book_age_s": poll["book_age_s"],
                "ask_depth": poll["ask_depth"],
                "recheck_mid": recheck_mid,
                "recheck_drift": (abs(recheck_mid - mid)
                                  if recheck_mid is not None else None),
                "variant": _variant_evidence(variant),
                "feed": label,
            }
            if skeptic_rejection is not None:
                await asyncio.to_thread(
                    challenger.record_rejection,
                    slug=slug, window_start=window_start,
                    recorded_at=datetime.fromtimestamp(now, UTC),
                    direction=direction, reject_reason=skeptic_rejection,
                    mid_price=mid, trigger_meta=trigger_meta, model=model)
                log(f"TRIGGER but SKEPTIC REJECTED [{model}]: "
                    f"{skeptic_rejection} — keep watching")
                continue
            if other_ask is ...:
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
                displacement=displacement,
                reference_price=poll["reference"],
                spot_price=poll["spot_now"], trigger_meta=trigger_meta,
                model=model, asset=asset, window_seconds=window_seconds)
            log(f"{'FIRED' if inserted else 'SKIP fire (dedupe)'} "
                f"[{model}]: {slug} {direction} @ {poll['best_ask']} "
                f"(trigger t={poll['elapsed_s']}s)")
            state["fired"] = True
            fire_times[model] = datetime.fromtimestamp(now, UTC)
            if inserted and fire_observer is not None:
                try:
                    await fire_observer({
                        "trigger_model": model, "slug": slug,
                        "condition_id": condition_id, "asset": asset,
                        "horizon": window_seconds // 60,
                        "resolution_source": resolution_source,
                        "issued_at": datetime.fromtimestamp(now, UTC),
                        "direction": "UP" if direction == "Up" else "DOWN",
                        "entry_price": poll["best_ask"],
                        "mid_price": mid, "displacement": displacement,
                    })
                except Exception:  # noqa: BLE001 - S2 measurement only
                    log(f"fire observer failed [{model}] — "
                        "issuance unaffected")

    async def rest_poll(now):
        """One REST acquisition, the S1/S1b path exactly. Returns a
        poll dict, or None after a counted poll failure (raising the
        window error after MAX_CONSECUTIVE_POLL_FAILURES failures)."""
        candles = await fetch_spot()
        reference, spot_now, displacement, direction = \
            spot_displacement(candles, window_start, now_epoch=now)
        token_id = up_token_id if direction == "Up" else down_token_id
        book, mid = await fetch_book(token_id)
        snap = book_snapshot(book, mid, now_epoch=now)
        return {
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

    async def run_rest_loop(label):
        """Poll REST until the window ends or every variant fired.
        Returns an error dict on sustained failure, else None."""
        consec_failures = 0
        while True:
            now = int(now_fn())
            if now >= window_end:
                return None
            if all(state["fired"] for state in states.values()):
                return None
            mono_start = mono_fn()
            try:
                poll = await rest_poll(now)
                consec_failures = 0
            except Exception as exc:  # noqa: BLE001 - Desk counts failures
                consec_failures += 1
                if isinstance(exc, StaleSpotData) and consec_failures == 1:
                    # First rejection of a streak reaches the problem
                    # log at WARNING with the observed data age; the
                    # streak's later rejections are the same fact.
                    _LOG.warning(
                        "RivaL trigger spot guard rejected Coinbase "
                        "candle data: %s", exc)
                log(f"poll FAILED ({exc}); consecutive failures: "
                    f"{consec_failures}")
                if consec_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    return {"outcome": "error", "polls": tally["polls"],
                            "error": str(exc),
                            "variants": {
                                model: {"outcome": "error",
                                        "trigger_hits": state["hits"]}
                                for model, state in states.items()}}
                await _sleep_to_cadence(mono_start, sleep_fn)
                continue
            tally["polls"] += 1
            await evaluate_poll(poll, now, label)
            await _sleep_to_cadence(mono_start, sleep_fn)

    shadow = None
    shadow_task = None

    async def run_rest_shadow():
        """The parity shadow: the same rule over REST polls, recording
        nothing. Fills ``shadow`` with per-variant would-be outcomes."""
        nonlocal shadow
        shadow = {variant.model: {"outcome": "no_trigger", "hits": 0,
                                  "fire_at": None}
                  for variant in variants}
        consec_failures = 0
        while True:
            # Yield every iteration so the shadow can never starve
            # (or be starved by) the issuing loop it runs beside.
            await asyncio.sleep(0)
            now = int(now_fn())
            if now >= window_end:
                return
            mono_start = mono_fn()
            try:
                poll = await rest_poll(now)
                consec_failures = 0
            except Exception:  # noqa: BLE001 - shadow degrades, never kills
                consec_failures += 1
                if consec_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    for entry in shadow.values():
                        if entry["outcome"] == "no_trigger" \
                                and entry["hits"] == 0:
                            entry["outcome"] = "error"
                    return
                await _sleep_to_cadence(mono_start, sleep_fn)
                continue
            recheck_mid = ...
            skeptic_rejection = ...
            for model, entry in shadow.items():
                if entry["outcome"] == "fired":
                    continue
                variant = VARIANTS_BY_MODEL[model]
                ok, _reason = evaluate_trigger(poll, variant)
                if not ok:
                    continue
                entry["hits"] += 1
                if recheck_mid is ...:
                    try:
                        recheck_mid = await fetch_recheck(poll["token_id"])
                    except Exception:  # noqa: BLE001 - no drift reading
                        recheck_mid = None
                    skeptic_rejection = final_skeptic_check(
                        poll, recheck_mid)
                if skeptic_rejection is not None:
                    entry["outcome"] = "triggered_but_rejected"
                    continue
                entry["outcome"] = "fired"
                entry["fire_at"] = datetime.fromtimestamp(now, UTC)
            await _sleep_to_cadence(mono_start, sleep_fn)

    feed = None
    if feed_factory is not None:
        try:
            feed = await feed_factory()
        except Exception as exc:  # noqa: BLE001 - fall back, never die
            log(f"trigger feed failed to start ({exc}); REST for the "
                f"whole window {window_start}")
            feed = None
            feed_label = "rest-fallback"
            feed_stats = {"fallback_reason": f"feed_start_failed:{exc}"}
    if feed is not None:
        feed_label = "ws"
        if parity_recorder is not None and rest_shadow_enabled():
            shadow_task = asyncio.create_task(run_rest_shadow())
        watch_start_mono = mono_fn()
        reference = None
        consec_failures = 0
        evaluations = 0
        evals_with_new_data = 0
        last_eval_versions = None
        last_eval_mono = None
        pending_eval = False
        fallback_reason = None

        async def flush_pending_eval():
            """Run one deferred evaluation at window end so coalescing
            never drops the window's final poll: the tally and the
            end-of-window record see the latest feed state."""
            nonlocal evaluations, evals_with_new_data
            nonlocal last_eval_versions, last_eval_mono, pending_eval
            if not pending_eval or reference is None:
                return
            flush_now = int(now_fn())
            try:
                poll = build_poll_from_feed(
                    feed, up_token_id=up_token_id,
                    down_token_id=down_token_id, reference=reference,
                    now_epoch=flush_now, now_mono=mono_fn())
            except FeedNotReady as exc:
                note_feed_not_ready(exc)
                return
            poll["elapsed_s"] = flush_now - window_start
            poll["remaining_s"] = window_end - flush_now
            evaluations += 1
            evals_with_new_data += int(
                feed.versions() != last_eval_versions)
            tally["polls"] += 1
            await evaluate_poll(poll, flush_now, "ws")
            last_eval_versions = feed.versions()
            last_eval_mono = mono_fn()
            pending_eval = False
        try:
            while True:
                # Yield every iteration: when wait_for_change returns
                # instantly on buffered changes the loop must not
                # starve the shadow/measurement tasks.
                await asyncio.sleep(0)
                now = int(now_fn())
                if now >= window_end:
                    await flush_pending_eval()
                    break
                now_mono = mono_fn()
                health = feed.health(now_mono)
                down = [f"{name} down {down_for:.0f}s"
                        for name, (is_up, down_for, _age)
                        in health.items()
                        if not is_up and down_for > DOWN_THRESHOLD_S]
                if down:
                    fallback_reason = "; ".join(down)
                    break
                if reference is not None \
                        and now_mono - watch_start_mono > DOWN_THRESHOLD_S \
                        and feed.spot_state.price is None:
                    fallback_reason = ("streams connected but no spot "
                                       "ticker after 15s")
                    break
                tick_age = feed.spot_state.tick_age_s(now_mono)
                if reference is not None and tick_age is not None \
                        and tick_age > DOWN_THRESHOLD_S:
                    # The ticker froze while heartbeats kept the
                    # stream "up": the guarded REST path is the
                    # honest ruler for the rest of this window.
                    fallback_reason = (f"spot ticker stale "
                                       f"{tick_age:.0f}s with "
                                       f"streams up")
                    _LOG.warning(
                        "RivaL trigger spot guard fell back to REST: "
                        "spot ticker %.1fs old with streams up",
                        tick_age)
                    break
                await feed.wait_for_change(min(
                    1.0, max(0.05, window_end - now_fn())))
                now = int(now_fn())
                if now >= window_end:
                    await flush_pending_eval()
                    break
                now_mono = mono_fn()
                versions = feed.versions()
                if reference is None:
                    try:
                        candles = await fetch_spot()
                        reference = spot_displacement(
                            candles, window_start, now_epoch=now)[0]
                        consec_failures = 0
                    except Exception as exc:  # noqa: BLE001 - Desk counts
                        consec_failures += 1
                        if isinstance(exc, StaleSpotData) \
                                and consec_failures == 1:
                            _LOG.warning(
                                "RivaL trigger spot guard rejected "
                                "Coinbase candle data: %s", exc)
                        log(f"reference fetch FAILED ({exc}); "
                            f"consecutive failures: {consec_failures}")
                        if consec_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                            if shadow_task is not None:
                                shadow_task.cancel()
                            return {"outcome": "error",
                                    "polls": tally["polls"],
                                    "error": str(exc), "feed": feed_label,
                                    "variants": {
                                        model: {
                                            "outcome": "error",
                                            "trigger_hits": state["hits"]}
                                        for model, state in
                                        states.items()}}
                        continue
                # Coalescing (2026-12-15): never evaluate the same
                # feed state twice, and at most once per
                # WS_EVAL_MIN_INTERVAL_S. New data inside the interval
                # marks a pending evaluation instead of evaluating
                # now; the next wake (event or 1s housekeeping) runs
                # it with the latest state, and flush_pending_eval
                # covers the window-end case — deferred, never dropped.
                if last_eval_versions is not None \
                        and versions == last_eval_versions \
                        and not pending_eval:
                    continue
                if last_eval_mono is not None \
                        and now_mono - last_eval_mono \
                        < WS_EVAL_MIN_INTERVAL_S:
                    pending_eval = True
                    # Wait out the rest of the coalesce interval
                    # instead of re-entering wait_for_change at once:
                    # on a busy scope the feed event is re-set within
                    # milliseconds, so the old continue spun the
                    # watcher (wait_for + health + version checks) at
                    # message rate — hundreds of wasted loop iterations
                    # per second per scope — while evaluations stayed
                    # capped at 1/WS_EVAL_MIN_INTERVAL_S. Sleeping the
                    # remainder (bounded by the 1s housekeeping tick
                    # and the window end, so the stream-down check
                    # and the window-end flush stay timely) makes the
                    # watcher iterate at evaluation cadence; the
                    # pending evaluation then runs with the latest
                    # feed state, exactly as before.
                    await sleep_fn(min(
                        WS_EVAL_MIN_INTERVAL_S
                        - (now_mono - last_eval_mono),
                        1.0, max(0.05, window_end - now_fn())))
                    continue
                try:
                    poll = build_poll_from_feed(
                        feed, up_token_id=up_token_id,
                        down_token_id=down_token_id, reference=reference,
                        now_epoch=now, now_mono=now_mono)
                except FeedNotReady as exc:
                    note_feed_not_ready(exc)
                    continue
                poll["elapsed_s"] = now - window_start
                poll["remaining_s"] = window_end - now
                evaluations += 1
                evals_with_new_data += int(
                    versions != last_eval_versions)
                tally["polls"] += 1
                await evaluate_poll(poll, now, "ws")
                last_eval_versions = versions
                last_eval_mono = now_mono
                pending_eval = False
        finally:
            feed_stats = {
                "evaluations": evaluations,
                "evals_with_new_data": evals_with_new_data,
                "clob_events": feed.clob_state.events,
                "spot_ticks": feed.spot_state.ticks,
                "spot_stale_rejections": stale_spot_rejections,
                "fallback_reason": fallback_reason,
            }
            await feed.stop()
        if fallback_reason is not None:
            log(f"FEED FALLBACK: {fallback_reason} — using REST polls "
                f"for the rest of window {window_start}")
            feed_label = "rest-fallback"
            error = await run_rest_loop("rest-fallback")
            if error is not None:
                return error
        if shadow_task is not None:
            # The shadow runs to window end so its outcomes cover the
            # whole window the WS path decided over.
            try:
                await asyncio.wait_for(shadow_task, timeout=window_seconds)
            except TimeoutError:
                shadow_task.cancel()
    elif feed_label == "rest-poll":
        error = await run_rest_loop("rest-poll")
        if error is not None:
            return error
    else:  # feed factory failed: REST for the whole window
        error = await run_rest_loop("rest-fallback")
        if error is not None:
            return error

    variant_outcomes = {}
    any_fired = False
    any_rejected = False
    for model, state in states.items():
        if state["already"]:
            variant_outcomes[model] = {"outcome": "already_fired",
                                       "trigger_hits": state["hits"]}
            continue
        if state["fired"]:
            variant_outcomes[model] = {"outcome": "fired",
                                       "trigger_hits": state["hits"]}
            any_fired = True
            continue
        if await asyncio.to_thread(challenger.already_fired, slug, model):
            variant_outcomes[model] = {"outcome": "already_fired",
                                       "trigger_hits": state["hits"]}
            continue
        if state["hits"] > 0:
            variant_outcomes[model] = {
                "outcome": "triggered_but_rejected",
                "trigger_hits": state["hits"]}
            any_rejected = True
            continue
        direction = tally["max_disp_direction"] or "Up"
        await asyncio.to_thread(
            challenger.record_rejection,
            slug=slug, window_start=window_start,
            recorded_at=datetime.fromtimestamp(int(now_fn()), UTC),
            direction=direction,
            reject_reason=(
                f"no_trigger: trigger conditions never met in "
                f"{tally['polls']} polls (max |displacement| "
                f"{tally['max_abs_disp']:.4%}, closest "
                f"travelled-side mid {tally['min_travelled_mid']})"),
            mid_price=None,
            trigger_meta={"polls": tally["polls"],
                          "max_abs_displacement_pct":
                              tally["max_abs_disp"] * 100.0,
                          "min_travelled_mid": tally["min_travelled_mid"],
                          "trigger_hits": 0,
                          "variant": _variant_evidence(state["variant"]),
                          "feed": feed_label,
                          **feed_stats},
            model=model)
        variant_outcomes[model] = {"outcome": "no_trigger",
                                   "trigger_hits": 0}
    if parity_recorder is not None and shadow is not None:
        for model, entry in variant_outcomes.items():
            ws_outcome = "fired" if entry["outcome"] == "already_fired" \
                else entry["outcome"]
            rest = shadow.get(model) or {"outcome": "error",
                                         "fire_at": None}
            try:
                await asyncio.to_thread(
                    parity_recorder.record,
                    slug=slug, model=model, asset=asset,
                    horizon=window_seconds // 60,
                    window_start=window_start,
                    recorded_at=datetime.fromtimestamp(int(now_fn()), UTC),
                    feed=feed_label, ws_outcome=ws_outcome,
                    ws_fire_at=fire_times.get(model),
                    rest_outcome=rest["outcome"],
                    rest_fire_at=rest["fire_at"],
                    stats=feed_stats)
            except Exception:  # noqa: BLE001 - parity never breaks a window
                log(f"parity record failed [{model}] — window record "
                    "unaffected")
    if spot_parity_recorder is not None and spot_shadow is not None:
        base_entry = variant_outcomes.get(MODEL) or {}
        try:
            await asyncio.to_thread(
                spot_parity_recorder.record,
                slug=slug, asset=asset, horizon=window_seconds // 60,
                window_start=window_start,
                recorded_at=datetime.fromtimestamp(int(now_fn()), UTC),
                feed=feed_label,
                base_outcome=base_entry.get("outcome") or "unknown",
                base_fire_at=fire_times.get(MODEL),
                samples=shadow_track["samples"],
                floor_hits=shadow_track["floor_hits"],
                first_hit_elapsed_s=shadow_track["first_hit_elapsed_s"],
                early=shadow_track["early"],
                fire=shadow_track["fire"] if shadow_track["fire_seen"]
                     else None,
                fire_sample_seen=shadow_track["fire_seen"],
                end=shadow_track["last"])
        except Exception:  # noqa: BLE001 - measurement never breaks a window
            log("spot parity record failed — window record unaffected")
    if any_fired:
        outcome = "fired"
    elif all(entry["outcome"] == "already_fired"
             for entry in variant_outcomes.values()):
        outcome = "already_fired"
    elif any_rejected:
        outcome = "triggered_but_rejected"
    else:
        outcome = "no_trigger"
    return {"outcome": outcome, "polls": tally["polls"],
            "trigger_hits": sum(state["hits"] for state in states.values()),
            "max_abs_displacement_pct": tally["max_abs_disp"] * 100.0,
            "min_travelled_mid": tally["min_travelled_mid"],
            "feed": feed_label, "feed_stats": feed_stats,
            "variants": variant_outcomes}


async def _sleep_to_cadence(mono_start, sleep_fn):
    """Sleep the remainder of the target poll interval: fetch time counts
    toward the interval (the Desk's cadence discipline, async form)."""
    spent = time.monotonic() - mono_start
    await sleep_fn(max(0.0, POLL_TARGET_S - spent))
