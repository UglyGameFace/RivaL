"""Trade-flow shadow test (pre-registered 2026-12-24).

The order-book recheck
(``~/workspace/rival-orderbook-recheck-20261224/REPORT.md``) closed
the book-imbalance question — top level, full depth, at the
decision or near the close, the stacked sizes have nothing to
sell us — and found the one positive association in that family:
**signed dollar trade flow**. In the 60 s before a composite
shadow decision, the side money actually moved toward was the
eventual winner 60.0% of the time (105/175, Wilson [52.6, 67.0])
on the venue's REST trade tape (93% coverage of calls) and 65.4%
on the independent websocket stream, accuracy rising across
strength terciles, no asset carrying it. Two things kept that
from being a method: whether it *pays* flipped with the price
believed executable (+12.18¢/call at recorded snapshot asks,
n≈50, vs +0.40¢/call at last-trade prices, n=175), and flow
agrees with the model 70% of the time while being the weaker
signal standalone (model 68.6% on the same windows; the model
won 64.2% of disagreements).

This module is the preregistered shadow test of that finding
(``~/workspace/your_files/rival-trade-flow-test-preregistration-20261224.md``,
registered 2026-12-25T02:54:03Z, epoch 1798167243 — before this
code existed; graded start amended by owner approval 2026-12-25
to the corrected deploy, epoch 1798179681). It tags every new
composite shadow decision with:

- the **flow** that preceded it — signed dollar imbalance over
  the trailing 60 s before ``decided_at``, computed from the
  Polymarket data API v2 trade tape (the recheck's primary
  source, the tape recorder's ``market_trades`` design ported
  in-bot: completed pulls backfill the whole window, which is
  why its coverage was 93% where book snapshots covered 29%).
  The bot's own CLOB websocket path is NOT a flow source: it
  maintains books and treats ``last_trade_price`` as liveness
  only — it retains no signed trade history, so it cannot
  supply this feature;
- the **executable ask captured live** at the decision moment —
  the CLOB best ask for BOTH tokens, read seconds after the
  decision lands on the tagger's poll cadence, with the capture
  lag recorded on the row. This is the piece the recheck
  lacked: no price is ever reconstructed after the fact, and a
  row whose ask could not be captured is marked ``priced = 0``,
  never silently dropped.

Segregation, by construction and by the preregistration's kill
criteria: the tagger writes ONLY its own table
(``rival_poly_shadow_flow_tags``); it never writes to the shadow
table or any decision row; its shadow reads are an id-watermark
poll in its own loop, off the call path entirely; no live
surface reads tag rows — not the composed ledger, not the
big-gap fallback or composite-primary promotion, not the Desk,
not the tournament, not training. Grading (``summary()``) joins
the venue's own settlement outcomes and reads flow strictly as
a second opinion on the model's calls — agreement and veto
views — with the standalone-at-live-asks view reported as
context, never as a verdict leg. ``promoted`` is always False:
a HELPS verdict licenses only a written proposal to the owner.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
from datetime import UTC, datetime

import httpx

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-shadow-flow-v1"
PROVENANCE = "shadow_flow_tag"
BASE_TRIGGER_MODEL = "polymarket-desk-trigger-v1"
REGISTRATION_EPOCH = 1798179681  # graded start, as amended
# 2026-12-25: owner-approved amendment — the graded population
# starts at the corrected tagger deploy, 2026-12-25T06:21:21Z.
# The original registration epoch was 1798167243
# (2026-12-25T02:54:03Z); tags written before the amendment's
# start carry defective no_trades reads (see the preregistration's
# amendment section) and are kept as history, never graded.

GAMMA = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

FLOW_WINDOW_SECONDS = 60
POLL_SECONDS = 10.0
POLL_BATCH = 40
MAX_TAG_ATTEMPTS = 3
# Tape settle rule (live-proof fixes, 2026-12-24): a tape pull
# can only contain trades the data API had indexed when the
# pull ran, and that indexing lags the market by MINUTES, not
# seconds. Measured live, twice: the first hour read 41 of 44
# tags no_trades while the tape, read later, held in-window
# trades (7 for sol-updown-15m-1798173900's base window); after
# a 60 s settle bound, settled pulls still missed windows the
# tape later showed 47–578 trades for, and a watched XRP window
# was empty at +130 s but complete and stable at +290 s. So a
# pull settles a row's flow only when it STARTED at least
# TAPE_SETTLE_SECONDS after the row's window closed; a younger
# read — ok or no_trades, both are partial before indexing
# catches up — retries on later cycles until the write
# deadline, when the freshest pull is written as-is. The flow
# definition itself is unchanged (the recheck that motivated
# this test read the same tape retrospectively); this only
# makes the live read cover the window the definition names.
# Asks are captured on the first attempt and carried across
# retries, so ask lag keeps measuring the decision moment, and
# row selection never lets a retrying row block the rows
# behind it (see poll_once).
TAPE_SETTLE_SECONDS = 360.0
TAPE_WRITE_DEADLINE_SECONDS = 900.0
TAPE_PULL_THROTTLE_SECONDS = 30.0
ASK_LAG_HEADLINE_SECONDS = 60.0
HTTP_TIMEOUT_S = 8.0

FLOW_STATES = ("ok", "no_trades", "tape_unavailable",
               "market_unresolved")


def flow_from_trades(trades, outcomes, decided_epoch: float) -> dict:
    """The frozen flow computation (preregistration §1).

    ``trades`` are raw data API v2 tape rows (dicts with
    ``timestamp``, ``price``, ``size``, ``side``,
    ``outcome_index``); ``outcomes`` is the market's Gamma
    outcome list. The window is the 60 s before the decision:
    integer-second timestamps in
    ``[floor(decided_epoch) - 60, floor(decided_epoch))``.

    A trade is on the UP token iff its ``outcome_index`` selects
    an outcome that, trimmed and case-folded, is ``"up"``. It
    counts toward UP iff ``(side == "BUY") == is_up`` — a taker
    BUY of UP, or a taker SELL of DOWN. Dollar size is
    ``price * size``. Trades with a missing or out-of-range
    ``outcome_index``, or unusable price/size/timestamp, are
    excluded from both sums. Returns the flow dict: ``state``
    (``ok`` when at least one usable trade fell in the window,
    else ``no_trades``), ``side`` (UP / DOWN / FLAT — FLAT when
    net is exactly 0 with gross > 0; None when no_trades),
    ``strength`` (net / gross in [-1, 1], None when no_trades),
    the raw sums and the used-trade count."""
    hi = math.floor(float(decided_epoch))
    lo = hi - FLOW_WINDOW_SECONDS
    net = 0.0
    gross = 0.0
    used = 0
    for trade in trades or ():
        try:
            ts = int(trade.get("timestamp"))
            price = float(trade.get("price"))
            size = float(trade.get("size"))
            oi = trade.get("outcome_index")
            if oi is None:
                continue
            oi = int(oi)
            if not 0 <= oi < len(outcomes):
                continue
            if not lo <= ts < hi:
                continue
            if not (math.isfinite(price) and math.isfinite(size)) \
                    or price < 0 or size <= 0:
                continue
        except (TypeError, ValueError, AttributeError):
            continue
        is_up = str(outcomes[oi]).strip().lower() == "up"
        amount = price * size
        toward_up = (str(trade.get("side")) == "BUY") == is_up
        net += amount if toward_up else -amount
        gross += amount
        used += 1
    if used == 0 or gross <= 0:
        return {"state": "no_trades", "side": None, "strength": None,
                "net_usd": 0.0, "gross_usd": 0.0, "n_trades": 0}
    side = "UP" if net > 0 else "DOWN" if net < 0 else "FLAT"
    return {"state": "ok", "side": side, "strength": net / gross,
            "net_usd": net, "gross_usd": gross, "n_trades": used}


def _decode_array(value):
    """Gamma array fields arrive as lists or JSON strings."""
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


def _http_get_json(url, params=None):
    with httpx.Client(timeout=httpx.Timeout(HTTP_TIMEOUT_S),
                      follow_redirects=False) as client:
        res = client.get(url, params=params or {})
        res.raise_for_status()
        return res.json()


def gamma_market(slug: str) -> dict | None:
    """The market for one event slug from Gamma: its outcomes,
    its two token ids (parallel to outcomes) and its condition
    id. None when Gamma has no such event/market — the caller
    treats that as unresolved, never as an empty market."""
    data = _http_get_json(f"{GAMMA}/events", params={"slug": slug})
    if not isinstance(data, list) or not data:
        return None
    event = data[0]
    markets = event.get("markets") if isinstance(event, dict) else None
    if not markets:
        return None
    market = markets[0]
    outcomes = _decode_array(market.get("outcomes"))
    tokens = _decode_array(market.get("clobTokenIds"))
    if len(outcomes) != 2 or len(tokens) != 2:
        return None
    return {"outcomes": outcomes, "tokens": tokens,
            "condition_id": market.get("conditionId")}


def tape_trades(condition_id: str, t_lo: float) -> list | None:
    """The v2 tape for one market back to ``t_lo`` (epoch
    seconds): pages newest-first, stopping when a page's oldest
    row predates ``t_lo`` — the tape recorder's ``market_trades``
    design. Returns the raw row dicts, or None when the tape
    could not be fetched (the caller records
    ``tape_unavailable`` after bounded retries, never a partial
    read presented as complete)."""
    rows: list = []
    cursor = None
    pages = 0
    while pages < 200:
        params = {"condition": condition_id, "limit": 500}
        if cursor:
            params["cursor"] = cursor
        try:
            data = _http_get_json(f"{DATA_API}/v2/trades",
                                  params=params)
        except Exception:  # noqa: BLE001 - unavailable is a state
            return None
        page = data.get("data", []) if isinstance(data, dict) else []
        if not page:
            break
        rows.extend(page)
        pages += 1
        try:
            oldest = min(int(x["timestamp"]) for x in page)
        except (TypeError, ValueError, KeyError):
            break
        pagination = data.get("pagination", {}) \
            if isinstance(data, dict) else {}
        if not pagination.get("has_more") or oldest <= t_lo:
            break
        cursor = pagination.get("next_cursor")
        if not cursor:
            break
    return rows


def best_ask(token_id: str) -> float | None:
    """The CLOB best (lowest) ask for one token, or None when
    the book is unreachable or carries no asks."""
    try:
        book = _http_get_json(f"{CLOB}/book",
                              params={"token_id": token_id})
    except Exception:  # noqa: BLE001 - an absent ask is a state
        return None
    if not isinstance(book, dict):
        return None
    asks = book.get("asks") or []
    prices = []
    for level in asks:
        try:
            prices.append(float(level["price"]))
        except (TypeError, ValueError, KeyError):
            continue
    return min(prices) if prices else None


class ShadowFlowTagger:
    """The tagger: one tag row per new composite shadow
    decision, in its own table, graded on the venue's own
    settlement outcomes. Writes nothing anywhere else, ever.

    The HTTP sources are injectable (``gamma_market``,
    ``tape_trades``, ``best_ask``) so tests drive the tagger
    with fixtures; production uses the module-level functions.
    """

    def __init__(self, store, *, gamma_market_fn=None,
                 tape_trades_fn=None, best_ask_fn=None, now_fn=None):
        self.store = store
        self._gamma_market = gamma_market_fn or gamma_market
        self._tape_trades = tape_trades_fn or tape_trades
        self._best_ask = best_ask_fn or best_ask
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._initialized = False
        self._watermark: int | None = None
        self._attempts: dict[int, int] = {}
        self._pending_asks: dict[int, tuple] = {}
        self._market_cache: dict[str, dict | None] = {}
        self._tape_cache: dict[str, dict] = {}
        self.stats = {"tagged": 0, "ok": 0, "no_trades": 0,
                      "tape_unavailable": 0, "market_unresolved": 0,
                      "priced": 0, "cycles": 0, "cycle_errors": 0}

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
                        rival_poly_shadow_flow_tags (
                        id {auto_id},
                        shadow_id INTEGER NOT NULL,
                        trigger_model TEXT NOT NULL,
                        slug TEXT NOT NULL,
                        condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL,
                        horizon INTEGER NOT NULL,
                        decided_at TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        trigger_direction TEXT,
                        learner_direction TEXT,
                        entry_price DOUBLE PRECISION,
                        flow_state TEXT NOT NULL,
                        flow_side TEXT,
                        flow_strength DOUBLE PRECISION,
                        flow_net_usd DOUBLE PRECISION,
                        flow_gross_usd DOUBLE PRECISION,
                        flow_trades INTEGER NOT NULL,
                        ask_up DOUBLE PRECISION,
                        ask_down DOUBLE PRECISION,
                        ask_captured_at TEXT,
                        ask_lag_seconds DOUBLE PRECISION,
                        priced INTEGER NOT NULL,
                        tagged_at TEXT NOT NULL,
                        tag_model TEXT NOT NULL,
                        provenance TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_shadow_flow_tags_shadow
                        ON rival_poly_shadow_flow_tags(shadow_id);
                """)
            self._initialized = True

    # ---- tagging -------------------------------------------------

    def _resolve_market(self, slug: str, condition_id: str):
        """The market's outcomes + tokens, cached per condition
        on success (the four lanes of one window share one
        resolution). Failures are not cached — see below."""
        cached = self._market_cache.get(condition_id)
        if cached is not None:
            return cached
        try:
            market = self._gamma_market(slug)
        except Exception:  # noqa: BLE001 - unresolved is a state
            market = None
        if market is not None and market.get("condition_id") \
                and str(market["condition_id"]).lower() \
                != str(condition_id).lower():
            market = None
        # Only a successful resolution is cached. Gamma lags at
        # window open (the #1100 lesson), so a failed resolution
        # must be re-asked on the row's next attempt, not frozen
        # as unresolved for the life of the process.
        if market is not None:
            self._market_cache[condition_id] = market
        return market

    def _tape_for(self, condition_id: str, lo: float, hi: float,
                  *, force: bool = False):
        """The condition's tape covering [``lo``, ``hi``), plus
        the epoch the serving pull STARTED (a pull's newest page
        is read first, so its content is as of its start). A
        cached pull serves as settled only when it reaches back
        to ``lo`` AND started at least TAPE_SETTLE_SECONDS
        after ``hi``; a younger cached pull is returned as-is
        when it is fresher than the pull throttle (the caller
        retries the row on a later cycle rather than hammering
        the tape), and anything else is re-pulled. ``force``
        (the write deadline) always pulls fresh. Returns
        (None, None) when the tape is unavailable."""
        now = self._now().timestamp()
        cached = self._tape_cache.get(condition_id)
        if cached is not None and not force:
            if cached["covered_lo"] <= lo \
                    and cached["fetched_at"] >= hi \
                    + TAPE_SETTLE_SECONDS:
                return cached["rows"], cached["fetched_at"]
            if now - cached["fetched_at"] \
                    < TAPE_PULL_THROTTLE_SECONDS:
                return cached["rows"], cached["fetched_at"]
        started_at = now
        try:
            rows = self._tape_trades(condition_id, lo)
        except Exception:  # noqa: BLE001 - unavailable is a state
            return None, None
        if rows is None:
            return None, None
        self._tape_cache[condition_id] = {
            "covered_lo": lo, "rows": rows, "fetched_at": started_at}
        return rows, started_at

    def _evict_caches(self, decided_epoch: float):
        """Bound the caches: a condition whose window's trades
        can no longer be needed (every lane fires within ~4
        minutes of its window's decision band; 15 minutes of
        slack is generous) leaves both caches."""
        stale = [cid for cid, entry in self._tape_cache.items()
                 if entry["covered_lo"] < decided_epoch - 900]
        for cid in stale:
            self._tape_cache.pop(cid, None)
            self._market_cache.pop(cid, None)

    def _tag_row(self, row) -> str:
        """Tag one shadow row. Returns ``written`` when the tag
        row landed (whatever state it carries), or ``retry``
        when the row should be re-attempted on a later cycle:
        a transient failure (bounded by MAX_TAG_ATTEMPTS, after
        which the failure state is written instead) or a flow
        read still inside its settle window (bounded by
        TAPE_WRITE_DEADLINE_SECONDS). A row is never skipped
        silently — every path ends in a written state."""
        decided_at = str(row["decided_at"])
        decided_epoch = datetime.fromisoformat(
            decided_at).timestamp()
        market = self._resolve_market(str(row["slug"]),
                                      str(row["condition_id"]))
        flow = {"state": "market_unresolved", "side": None,
                "strength": None, "net_usd": 0.0, "gross_usd": 0.0,
                "n_trades": 0}
        ask_up = ask_down = None
        captured_at = None
        tape_fetched_at = None
        if market is not None:
            hi = math.floor(decided_epoch)
            lo = hi - FLOW_WINDOW_SECONDS
            force = self._now().timestamp() >= hi \
                + TAPE_WRITE_DEADLINE_SECONDS
            tape, tape_fetched_at = self._tape_for(
                str(row["condition_id"]), lo, hi, force=force)
            if tape is None:
                flow = {"state": "tape_unavailable", "side": None,
                        "strength": None, "net_usd": 0.0,
                        "gross_usd": 0.0, "n_trades": 0}
            else:
                flow = flow_from_trades(tape, market["outcomes"],
                                        decided_epoch)
            # Asks are captured on the FIRST attempt that resolves
            # the market and carried across any retry (the settle
            # rule below may defer the write; the asks must keep
            # measuring the decision moment, not the write moment).
            pending = self._pending_asks.get(int(row["id"]))
            if pending is not None:
                ask_up, ask_down, captured_at = pending
            else:
                outcomes = market["outcomes"]
                tokens = market["tokens"]
                up_idx = next(
                    (i for i, o in enumerate(outcomes)
                     if str(o).strip().lower() == "up"), None)
                down_idx = next(
                    (i for i, o in enumerate(outcomes)
                     if str(o).strip().lower() == "down"), None)
                captured_at = self._now()
                if up_idx is not None:
                    ask_up = self._best_ask(tokens[up_idx])
                if down_idx is not None:
                    ask_down = self._best_ask(tokens[down_idx])
                self._pending_asks[int(row["id"])] = (
                    ask_up, ask_down, captured_at)
        if flow["state"] in ("tape_unavailable",
                             "market_unresolved"):
            attempts = self._attempts.get(int(row["id"]), 0) + 1
            self._attempts[int(row["id"])] = attempts
            if attempts < MAX_TAG_ATTEMPTS:
                return "retry"
        elif tape_fetched_at is not None \
                and tape_fetched_at < math.floor(decided_epoch) \
                + TAPE_SETTLE_SECONDS \
                and self._now().timestamp() < math.floor(
                    decided_epoch) + TAPE_WRITE_DEADLINE_SECONDS:
            # Settle rule: ANY read off a pull younger than the
            # settle bound is provisional — the tape had not
            # finished indexing this window (measured lag: up to
            # ~5 minutes). Retry on later cycles; at the write
            # deadline the freshest pull is written as-is. The
            # asks were already captured and stashed above, so
            # the delay costs the flow nothing and the asks
            # nothing.
            return "retry"
        if captured_at is None:
            # A later attempt lost the market after an earlier
            # one had already captured the asks — the first
            # capture is the honest one; use it.
            pending = self._pending_asks.get(int(row["id"]))
            if pending is not None:
                ask_up, ask_down, captured_at = pending
        priced = 1 if (ask_up is not None and ask_down is not None
                       and 0 < ask_up <= 1 and 0 < ask_down <= 1) \
            else 0
        lag = (captured_at.timestamp() - decided_epoch) \
            if captured_at is not None else None
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_shadow_flow_tags
                   (shadow_id,trigger_model,slug,condition_id,asset,
                    horizon,decided_at,decision,trigger_direction,
                    learner_direction,entry_price,flow_state,
                    flow_side,flow_strength,flow_net_usd,
                    flow_gross_usd,flow_trades,ask_up,ask_down,
                    ask_captured_at,ask_lag_seconds,priced,
                    tagged_at,tag_model,provenance)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                           ?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (int(row["id"]), str(row["trigger_model"]),
                 str(row["slug"]), str(row["condition_id"]),
                 str(row["asset"]), int(row["horizon"]), decided_at,
                 str(row["decision"]), row["trigger_direction"],
                 row["learner_direction"], row["entry_price"],
                 flow["state"], flow["side"], flow["strength"],
                 flow["net_usd"], flow["gross_usd"],
                 int(flow["n_trades"]), ask_up, ask_down,
                 (captured_at.isoformat()
                  if captured_at is not None else None),
                 lag, priced, self._now().isoformat(),
                 MODEL, PROVENANCE),
            )
        self._attempts.pop(int(row["id"]), None)
        self._pending_asks.pop(int(row["id"]), None)
        self.stats["tagged"] += 1
        self.stats[flow["state"]] = \
            self.stats.get(flow["state"], 0) + 1
        if priced:
            self.stats["priced"] += 1
        self._evict_caches(decided_epoch)
        return "written"

    def poll_once(self, *, limit: int = POLL_BATCH) -> dict:
        """One tagging cycle: prime at the shadow table's tip on
        the first cycle (prospective only — no history blast),
        then attempt the oldest still-untagged rows past the
        prime, at most ``limit`` of them. Selection is an
        anti-join against the tag table, NOT a watermark walk:
        a row in ``retry`` (a failure state's bounded retries,
        or a flow read still inside its settle window) simply
        stays untagged and is re-attempted on later cycles,
        while the rows behind it are attempted in the SAME
        cycle — a retrying row must never delay the first
        attempts (and live ask captures) of the rows behind
        it, which the original break-on-retry walk did
        (measured: first-attempt ask lags of ~55 s)."""
        self.initialize()
        with self.store.connect() as conn:
            if self._watermark is None:
                tip = conn.execute(
                    """SELECT COALESCE(MAX(id),0) AS tip
                       FROM rival_poly_composite_shadow_decisions"""
                ).fetchone()
                self._watermark = int(tip["tip"])
                return {"primed": self._watermark, "tagged": 0}
            rows = conn.execute(
                """SELECT d.* FROM
                       rival_poly_composite_shadow_decisions d
                   WHERE d.id>? AND NOT EXISTS (
                       SELECT 1 FROM rival_poly_shadow_flow_tags t
                       WHERE t.shadow_id=d.id)
                   ORDER BY d.id ASC LIMIT ?""",
                (self._watermark, int(limit))).fetchall()
        tagged = 0
        for row in rows:
            if self._tag_row(row) == "written":
                tagged += 1
        self.stats["cycles"] += 1
        return {"primed": None, "tagged": tagged,
                "watermark": self._watermark}

    async def run_forever(self, *, should_stop) -> None:
        """The standing loop: poll on POLL_SECONDS for the life
        of the process. Fully guarded — a cycle fault is logged
        and counted, never raised into the bot."""
        while not should_stop():
            try:
                await asyncio.to_thread(self.poll_once)
            except Exception:  # noqa: BLE001 - tagging never fatal
                self.stats["cycle_errors"] += 1
                _LOG.exception("shadow flow tagger cycle failed")
            await asyncio.sleep(POLL_SECONDS)

    # ---- grading ---------------------------------------------------

    def summary(self, *, since: str | None = None) -> dict:
        """The preregistered grader (preregistration §§2–5):
        the three views and both contrasts over the base lane's
        settled tagged agrees, ACCRUAL below the floors, verdict
        legs above them. ``since`` defaults to the registration
        stamp; the sample is base-lane tags whose shadow row was
        decided at or after it. ``promoted`` is always False."""
        from parlay_bot.perpetuals.polymarket_composite_shadow import _day_clustered_ci
        from parlay_bot.perpetuals.polymarket_learning import (
            polymarket_fee,
            polymarket_scheduled_fee_rate,
        )

        if since is None:
            since = datetime.fromtimestamp(
                REGISTRATION_EPOCH, UTC).isoformat()
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT t.*, o.direction AS outcome
                   FROM rival_poly_shadow_flow_tags t
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=t.slug
                    AND o.condition_id=t.condition_id
                   WHERE t.trigger_model=? AND t.decided_at>=?""",
                (BASE_TRIGGER_MODEL, str(since))).fetchall()
            total_tags = conn.execute(
                """SELECT COUNT(*) AS n
                   FROM rival_poly_shadow_flow_tags"""
            ).fetchone()["n"]
        graded = []
        for row in rows:
            if row["outcome"] not in ("UP", "DOWN"):
                continue
            if str(row["decision"]) != "agree" \
                    or row["entry_price"] is None:
                continue
            try:
                rate = polymarket_scheduled_fee_rate(
                    asset=row["asset"], horizon=int(row["horizon"]),
                    issued_at=datetime.fromisoformat(
                        str(row["decided_at"])))
                entry = float(row["entry_price"])
                won = row["outcome"] == row["trigger_direction"]
                net = (1.0 if won else 0.0) - entry \
                    - polymarket_fee(entry, rate)
            except (ValueError, TypeError, OverflowError):
                continue
            graded.append({
                "day": str(row["decided_at"])[:10],
                "won": won, "net": net,
                "flow_state": row["flow_state"],
                "flow_side": row["flow_side"],
                "strength": row["flow_strength"],
                "model_side": row["trigger_direction"],
                "outcome": row["outcome"],
                "priced": int(row["priced"] or 0),
                "ask_up": row["ask_up"], "ask_down": row["ask_down"],
                "ask_lag_seconds": row["ask_lag_seconds"],
                "asset": row["asset"],
                "horizon": int(row["horizon"]),
                "decided_at": str(row["decided_at"]),
            })
        tagged = [g for g in graded if g["flow_state"] == "ok"]
        agree = [g for g in tagged
                 if g["flow_side"] in ("UP", "DOWN")
                 and g["flow_side"] == g["model_side"]]
        disagree = [g for g in tagged
                    if g["flow_side"] in ("UP", "DOWN")
                    and g["flow_side"] != g["model_side"]]
        flat = [g for g in tagged if g["flow_side"] == "FLAT"]

        def _view(calls):
            nets = [c["net"] for c in calls]
            return {
                "settled": len(calls),
                "accuracy": (sum(1 for c in calls if c["won"])
                             / len(calls) if calls else None),
                "mean_net_cents": (sum(nets) / len(nets) * 100
                                   if nets else None),
                "total_dollars": sum(nets),
            }

        def _contrast(a_calls, b_calls):
            """The §3 difference of subset mean nets and its
            day-clustered 95% interval, via the per-call contrast
            series over the whole graded sample."""
            if not tagged or not a_calls or not b_calls:
                return {"difference_cents": None,
                        "ci95": None}
            share_a = len(a_calls) / len(tagged)
            share_b = len(b_calls) / len(tagged)
            in_a = {id(c) for c in a_calls}
            in_b = {id(c) for c in b_calls}
            series = []
            for call in tagged:
                weight = 0.0
                if id(call) in in_a:
                    weight = 1.0 / share_a
                elif id(call) in in_b:
                    weight = -1.0 / share_b
                series.append((call["day"], call["net"] * weight))
            ci = _day_clustered_ci(series)
            diff = (sum(c["net"] for c in a_calls) / len(a_calls)
                    - sum(c["net"] for c in b_calls)
                    / len(b_calls)) * 100
            return {"difference_cents": diff, "ci95": ci}

        def _halves(calls):
            days = sorted({c["day"] for c in calls})
            if not days:
                return [None, None]
            mid = days[len(days) // 2]
            halves = []
            for part in ([c for c in calls if c["day"] <= mid],
                         [c for c in calls if c["day"] > mid]):
                halves.append(
                    sum(c["net"] for c in part) / len(part) * 100
                    if part else None)
            return halves

        def _both_halves_positive(calls):
            halves = _halves(calls)
            return all(h is not None and h > 0 for h in halves)

        # View (b): terciles of the disagree |strength| split.
        disagree_sorted = sorted(
            disagree, key=lambda c: abs(float(c["strength"])))
        n_dis = len(disagree_sorted)
        terciles = []
        removed = []
        for t in range(3):
            part = disagree_sorted[
                t * n_dis // 3:(t + 1) * n_dis // 3] \
                if n_dis else []
            terciles.append(_view(part))
            if t == 2:
                removed = part
        kept = [c for c in tagged if id(c) not in
                {id(r) for r in removed}]
        # View (c): flow standalone at live asks, lag-gated.
        standalone_pool = [g for g in tagged
                           if g["flow_side"] in ("UP", "DOWN")
                           and g["priced"] == 1]
        standalone = []
        lagged_out = 0
        for call in standalone_pool:
            lag = call["ask_lag_seconds"]
            if lag is None or lag > ASK_LAG_HEADLINE_SECONDS:
                lagged_out += 1
                continue
            ask = call["ask_up"] if call["flow_side"] == "UP" \
                else call["ask_down"]
            if ask is None:
                continue
            try:
                rate = polymarket_scheduled_fee_rate(
                    asset=call["asset"], horizon=call["horizon"],
                    issued_at=datetime.fromisoformat(
                        call["decided_at"]))
                ask = float(ask)
                won = call["outcome"] == call["flow_side"]
                net = (1.0 if won else 0.0) - ask \
                    - polymarket_fee(ask, rate)
            except (ValueError, TypeError, OverflowError):
                continue
            standalone.append({**call, "net": net, "won": won})
        lags = sorted(
            float(g["ask_lag_seconds"]) for g in graded
            if g["priced"] == 1 and g["ask_lag_seconds"] is not None)

        def _pct(values, fraction):
            if not values:
                return None
            return values[min(len(values) - 1,
                              int(fraction * len(values)))]

        days = sorted({c["day"] for c in tagged})
        floors = {
            "settled_tagged_agrees": len(tagged),
            "settled_tagged_floor": 150,
            "distinct_days": len(days),
            "days_floor": 7,
        }
        floors_met = len(tagged) >= 150 and len(days) >= 7
        agreement_contrast = _contrast(agree, disagree)
        veto_contrast = _contrast(kept, removed) if removed \
            else {"difference_cents": None, "ci95": None}

        def _claim(contrast, helped_calls, *, point_ok):
            if not floors_met:
                return "ACCRUAL"
            ci = contrast["ci95"]
            if ci is None:
                return "NOT_DECIDED"
            if point_ok and ci[0] > 0 \
                    and _both_halves_positive(helped_calls):
                return "HELPS"
            if ci[1] <= 0:
                return "NO_HELP"
            return "NOT_DECIDED"

        agreement_claim = _claim(
            agreement_contrast, agree,
            point_ok=bool(agree and disagree)
            and _view(agree)["mean_net_cents"] is not None
            and _view(disagree)["mean_net_cents"] is not None
            and _view(agree)["mean_net_cents"]
            > _view(disagree)["mean_net_cents"])
        removed_view = _view(removed)
        veto_claim = _claim(
            veto_contrast, kept,
            point_ok=bool(removed)
            and removed_view["mean_net_cents"] is not None
            and removed_view["mean_net_cents"] < 0)
        return {
            "tag_model": MODEL, "provenance": PROVENANCE,
            "test": "trade-flow-v1",
            "since": since,
            "base_trigger_model": BASE_TRIGGER_MODEL,
            "tags_total_all_lanes": int(total_tags),
            "accrual": {
                **floors,
                "floors_met": floors_met,
                "flow_coverage_of_settled_agrees": (
                    len(tagged) / len(graded) if graded else None),
                "settled_agrees_all_flow_states": len(graded),
                "priced_share_of_settled_agrees": (
                    sum(1 for g in graded if g["priced"] == 1)
                    / len(graded) if graded else None),
                "ask_lag_seconds": {
                    "n": len(lags),
                    "median": (lags[len(lags) // 2] if lags
                               else None),
                    "p90": _pct(lags, 0.90),
                },
            },
            "view_a_agreement": {
                "all_tagged": _view(tagged),
                "flow_agree": _view(agree),
                "flow_disagree": _view(disagree),
                "flow_flat": _view(flat),
                "contrast_agree_minus_disagree": agreement_contrast,
                "claim": agreement_claim,
            },
            "view_b_veto": {
                "disagree_terciles_by_abs_strength": terciles,
                "removed_strongest_tercile": removed_view,
                "kept": _view(kept),
                "contrast_kept_minus_removed": veto_contrast,
                "claim": veto_claim,
            },
            "view_c_flow_standalone_at_live_asks": {
                **_view(standalone),
                "priced_rows_excluded_by_lag": lagged_out,
                "lag_headline_seconds": ASK_LAG_HEADLINE_SECONDS,
            },
            "promoted": False,
        }
