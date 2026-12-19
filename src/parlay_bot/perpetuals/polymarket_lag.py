"""Odds-lag learner: when are Polymarket's odds behind the live price?

The four declared contestants each see one side. The book logistic sees only
Polymarket's order book. The formula, jump and queue-pressure models see
only the live spot price against the contract's strike. None of them sees
both, so none can learn the thing that would beat the market: how often,
and by how much, Polymarket's odds have not yet caught up with where the
price already is.

This learner starts AS the market and learns corrections to it:

    logit(p) = w0 + w1*logit(market) + w2*gap_formula + w3*gap_pressure
               + w4*has_pressure + w5*spread

``gap_formula`` is how far the live-price formula's chance sits from the
market's, in log-odds; ``gap_pressure`` is the same for the order-book
pressure (microprice) version. The weights start at (0, 1, 0, 0, 0, 0), so
before it has learned anything its forecast IS the market price: no
improvement, no trades, no harm. Each update is pulled back toward that
start (L2 toward the prior), so a correction survives only if outcomes keep
supporting it.

House rules it follows:

- Inputs are ONLY what the contest captured at its checkpoint, before the
  outcome: the normalized midpoint and asks, and the formula and pressure
  forecasts frozen in the same receipt. Nothing is recomputed afterwards.
- It learns only from verified contract resolutions (the contest's own
  outcome table), oldest first, each contract once, and only from contracts
  that resolved before the forecast being made.
- One learner per coin, timeframe and settlement source (schema), like the
  contest's scopes.
- It issues nothing until a learner has ``MIN_LABELS`` resolutions.
- It is a new contest identity, so it draws its error budget from the half
  reserved for later identities; the four declared models' tests and their
  budgets are unchanged.
- Any failure here costs only this forecast: the caller drops it.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from datetime import UTC, datetime

from parlay_bot.storage.query_scope import no_parallel_queries

MODEL = "digital-odds-lag-logistic-v1"
MIN_LABELS = 50
LEARNING_RATE = 0.02
PRIOR_PULL = 0.01  # L2 toward the start (the market), per update
LEARN_EVERY_SECONDS = 120
LEARN_BATCH = 500
# Learner keys per chunked state lookup in learn(): each key contributes
# three parameters, so a chunk stays far below either backend's parameter
# limit while the whole state table is never loaded.
STATE_KEY_CHUNK = 200
# Rows per fetchmany chunk when streaming the status read (the
# SCORECARD_FETCH_CHUNK pattern from polymarket_learning).
STATUS_FETCH_CHUNK = 2000
PRIOR = (0.0, 1.0, 0.0, 0.0, 0.0, 0.0)
GAP_LIMIT = 6.0

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS rival_poly_lag_state (
        asset TEXT NOT NULL, horizon INTEGER NOT NULL, schema_key TEXT NOT NULL,
        weights_json TEXT NOT NULL, weights_sha256 TEXT NOT NULL,
        updates INTEGER NOT NULL, trained_at TEXT NOT NULL,
        PRIMARY KEY (asset,horizon,schema_key)
    )""",
    """CREATE TABLE IF NOT EXISTS rival_poly_lag_learned (
        slug TEXT PRIMARY KEY, learned_at TEXT NOT NULL
    )""",
)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(weights) -> str:
    return hashlib.sha256(_canonical(list(weights)).encode()).hexdigest()


def _logit(p: float) -> float:
    p = min(0.99, max(0.01, float(p)))
    return math.log(p / (1 - p))


def _sigmoid(z: float) -> float:
    return 1 / (1 + math.exp(-max(-35.0, min(35.0, z))))


def market_up(up_bid, up_ask, down_bid, down_ask) -> float | None:
    """The contest's normalized midpoint, or None for an unusable book."""
    try:
        ub, ua, db, da = (float(x) for x in (up_bid, up_ask, down_bid, down_ask))
    except (TypeError, ValueError):
        return None
    if not (0 < ub <= ua < 1 and 0 < db <= da < 1):
        return None
    return (ub + ua) / (ub + ua + db + da)


def features(*, market: float, formula: float, pressure: float | None,
             up_ask: float, down_ask: float) -> tuple[float, ...] | None:
    """Bias plus the five inputs, all bounded. None if an input is unusable."""
    values = [market, formula, up_ask, down_ask]
    if pressure is not None:
        values.append(pressure)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
        return None
    if not (0 <= market <= 1 and 0 <= formula <= 1 and 0 < up_ask < 1 and 0 < down_ask < 1):
        return None
    if pressure is not None and not 0 <= pressure <= 1:
        return None
    base = _logit(market)

    def gap(p):
        return max(-GAP_LIMIT, min(GAP_LIMIT, _logit(p) - base))

    spread = max(0.0, min(0.2, up_ask + down_ask - 1)) * 10
    return (1.0, base, gap(formula), 0.0 if pressure is None else gap(pressure),
            0.0 if pressure is None else 1.0, spread)


class OddsLagLearner:
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._learned_at = 0.0

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            for statement in SCHEMA:
                conn.execute(statement)
        self._ready = True

    # -- learning ------------------------------------------------------------

    def learn(self, *, now: datetime | None = None, force: bool = False) -> int:
        # No-parallel scope for every borrow this call makes: the batch
        # read below joins the contest rounds against outcomes and
        # forecasts, Postgres kept choosing parallel plans for it, and
        # each plan's DSM segments live in /dev/shm on the database host
        # (dynamic_shared_memory_type=posix) — the measured source of the
        # recurring DiskFull (53100) saturation episodes recorded against
        # this path. The scope makes each checkout run SET LOCAL
        # max_parallel_workers_per_gather = 0: same rows, same math, no
        # Gather, no DSM. It covers only this learner's borrows and dies
        # with each borrow's transaction (see query_scope).
        with no_parallel_queries():
            return self._learn(now=now, force=force)

    def _learn(self, *, now: datetime | None = None, force: bool = False) -> int:
        """Teach every learner the contracts resolved since it last learned.

        Returns the number of contracts learned. Throttled to once every
        ``LEARN_EVERY_SECONDS`` unless ``force``.

        Fetch-release-compute-write: one short read borrow fetches the batch
        and every learner state it may touch, the connection is released
        while rows are parsed and weights updated in Python, and one short
        write borrow persists the learned markers and states. A slow learn
        used to hold one of eight pool connections across the whole batch
        (per-row parsing, per-row inserts and per-key state reads inside a
        single borrow); it now holds a connection only for the two bounded
        SQL phases. The in-process lock is still held throughout, so two
        learners cannot interleave a batch.
        """
        from parlay_bot.perpetuals.model_league import FORMULA, PRESSURE

        with self._lock:
            if not force and time.monotonic() - self._learned_at < LEARN_EVERY_SECONDS:
                return 0
            self._learned_at = time.monotonic()
        self.initialize()
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        clock = stamp.isoformat()
        with self._lock:
            # Phase 1: one short read borrow. The batch and every learner
            # state it may touch are fetched here, nothing else.
            with self.store.connect() as conn:
                # Candidate selection first, details second. The batch
                # used to be one flat join of rounds x outcomes x both
                # forecast models with the learned anti-join applied last:
                # Postgres joined and sorted the whole contest history
                # (59k rounds, 22k already-learned rows, a ~69 MB sort
                # spill) on every learn call to return at most LEARN_BATCH
                # rows — measured 5.8-7.3s per call in production, the
                # recurring polymarket_lag._learn slow-operation cluster.
                # The MATERIALIZED candidate CTE applies every eligibility
                # predicate (same conditions, same ORDER BY, same LIMIT)
                # to narrow (slug, observed_at) rows only; the detail
                # joins then touch at most LEARN_BATCH slugs. The returned
                # rows are identical in set and order. NOT IN is exact
                # here: slug is the PRIMARY KEY (NOT NULL) on both sides.
                rows = conn.execute(
                    """WITH cand AS MATERIALIZED (
                           SELECT o.slug, o.observed_at
                           FROM rival_polymarket_ai_outcomes o
                           JOIN rival_poly_contest_rounds r
                             ON r.slug=o.slug AND r.condition_id=o.condition_id
                           JOIN rival_poly_contest_forecasts ff
                             ON ff.slug=o.slug AND ff.model=?
                           WHERE o.direction IN ('UP','DOWN')
                             AND o.observed_at<=?
                             AND o.resolved_at>=r.expires_at
                             AND r.issued_at<r.expires_at
                             AND o.slug NOT IN (
                                 SELECT slug FROM rival_poly_lag_learned)
                           ORDER BY o.observed_at, o.slug LIMIT ?
                       )
                       SELECT r.slug, r.asset, r.horizon, r.schema_key, r.market_up,
                              r.evidence_json, o.direction,
                              ff.probability_up AS formula_up,
                              fp.probability_up AS pressure_up
                       FROM cand c
                       JOIN rival_poly_contest_rounds r ON r.slug=c.slug
                       JOIN rival_polymarket_ai_outcomes o
                         ON o.slug=r.slug AND o.condition_id=r.condition_id
                       JOIN rival_poly_contest_forecasts ff
                         ON ff.slug=r.slug AND ff.model=?
                       LEFT JOIN rival_poly_contest_forecasts fp
                         ON fp.slug=r.slug AND fp.model=?
                       ORDER BY c.observed_at, r.slug""",
                    (FORMULA, clock, LEARN_BATCH, FORMULA, PRESSURE),
                ).fetchall()
                # Only the states this batch can touch are read: the
                # distinct learner keys present in the batch, fetched in
                # STATE_KEY_CHUNK-sized keyed lookups. The rows stay raw
                # here; decoding is still lazy per touched key in phase 2,
                # so a corrupt state for an untouched key is never read
                # and never raises, exactly as the full-table read behaved.
                batch_keys = list(dict.fromkeys(
                    (str(row["asset"]), int(row["horizon"]), str(row["schema_key"]))
                    for row in rows))
                raw_states = {}
                for start in range(0, len(batch_keys), STATE_KEY_CHUNK):
                    part = batch_keys[start:start + STATE_KEY_CHUNK]
                    where = " OR ".join(
                        "(asset=? AND horizon=? AND schema_key=?)" for _ in part)
                    params = [value for key in part for value in key]
                    for row in conn.execute(
                            """SELECT asset,horizon,schema_key,weights_json,
                                      weights_sha256,updates
                               FROM rival_poly_lag_state WHERE """ + where,
                            params).fetchall():
                        raw_states[(str(row["asset"]), int(row["horizon"]),
                                    str(row["schema_key"]))] = row
            # Phase 2: compute with no connection held. States are decoded
            # lazily, exactly as _load would decode them, so a corrupt state
            # still raises before anything is written, and a contract with
            # unusable evidence is still recorded as seen, never retried.
            states: dict[tuple[str, int, str], list] = {}
            learned_slugs: list[str] = []
            learned = 0
            for row in rows:
                try:
                    receipt = json.loads(row["evidence_json"])
                    x = features(
                        market=float(row["market_up"]), formula=float(row["formula_up"]),
                        pressure=(None if row["pressure_up"] is None
                                  else float(row["pressure_up"])),
                        up_ask=float(receipt["up_ask"]), down_ask=float(receipt["down_ask"]))
                except (TypeError, ValueError, KeyError):
                    x = None
                learned_slugs.append(row["slug"])
                if x is None:
                    continue  # recorded as seen, never retried, never learned
                key = (str(row["asset"]), int(row["horizon"]), str(row["schema_key"]))
                if key not in states:
                    states[key] = list(self._state_from(raw_states.get(key), *key))
                weights = states[key][0]
                y = 1.0 if row["direction"] == "UP" else 0.0
                error = y - _sigmoid(sum(w * v for w, v in zip(weights, x)))
                for i, value in enumerate(x):
                    weights[i] += LEARNING_RATE * (
                        error * value - PRIOR_PULL * (weights[i] - PRIOR[i]))
                states[key][1] += 1
                learned += 1
            if not learned_slugs:
                return 0
            # Phase 3: one short write borrow. Nothing was written before
            # this point, so a failure above leaves no partial markers.
            with self.store.connect() as conn:
                for slug in learned_slugs:
                    conn.execute(
                        "INSERT INTO rival_poly_lag_learned (slug,learned_at) VALUES (?,?) "
                        "ON CONFLICT DO NOTHING", (slug, clock))
                for (asset, horizon, schema), (weights, updates) in states.items():
                    conn.execute(
                        """INSERT INTO rival_poly_lag_state (asset,horizon,schema_key,
                             weights_json,weights_sha256,updates,trained_at)
                           VALUES (?,?,?,?,?,?,?)
                           ON CONFLICT (asset,horizon,schema_key) DO UPDATE SET
                             weights_json=excluded.weights_json,
                             weights_sha256=excluded.weights_sha256,
                             updates=excluded.updates, trained_at=excluded.trained_at""",
                        (asset, horizon, schema, _canonical(weights), _sha(weights),
                         updates, clock))
        return learned

    @staticmethod
    def _decode(weights_json, weights_sha256, updates):
        """Validate stored weights exactly as _load does, without a connection."""
        weights = [float(w) for w in json.loads(weights_json)]
        if (len(weights) != len(PRIOR) or not all(math.isfinite(w) for w in weights)
                or _sha(weights) != weights_sha256):
            raise ValueError("corrupt odds-lag learner state")
        return weights, int(updates)

    def _state_from(self, row, asset, horizon, schema):
        """A learner's (weights, updates), decoded lazily from a raw state row."""
        if row is None:
            return list(PRIOR), 0
        weights, updates = self._decode(
            row["weights_json"], row["weights_sha256"], row["updates"])
        return weights, updates

    @staticmethod
    def _load(conn, asset, horizon, schema):
        row = conn.execute(
            """SELECT weights_json,weights_sha256,updates FROM rival_poly_lag_state
               WHERE asset=? AND horizon=? AND schema_key=?""",
            (asset, horizon, schema),
        ).fetchone()
        if row is None:
            return list(PRIOR), 0
        return OddsLagLearner._decode(
            row["weights_json"], row["weights_sha256"], row["updates"])

    # -- forecasting ---------------------------------------------------------

    def forecast(self, notice, schema: str, *, formula: float, pressure: float | None,
                 now: datetime | None = None) -> tuple[float, str] | None:
        # Same no-parallel scope as learn(): forecast borrows for its
        # state read (and learn() borrows again inside it), and every one
        # of this learner's borrows stays off parallel plans.
        with no_parallel_queries():
            return self._forecast(notice, schema, formula=formula,
                                  pressure=pressure, now=now)

    def _forecast(self, notice, schema: str, *, formula: float, pressure: float | None,
                  now: datetime | None = None) -> tuple[float, str] | None:
        """(probability_up, weights_sha256) for this checkpoint, or None."""
        self.learn(now=now)
        market = market_up(notice.up_bid, notice.up_ask, notice.down_bid, notice.down_ask)
        if market is None:
            return None
        x = features(market=market, formula=formula, pressure=pressure,
                     up_ask=float(notice.up_ask), down_ask=float(notice.down_ask))
        if x is None:
            return None
        with self.store.connect() as conn:
            weights, updates = self._load(conn, notice.asset, int(notice.horizon), schema)
        if updates < MIN_LABELS:
            return None
        p = min(0.99, max(0.01, _sigmoid(sum(w * v for w, v in zip(weights, x)))))
        return p, _sha(weights)

    def status(self) -> list[dict]:
        self.initialize()
        out = []
        with self.store.connect() as conn:
            cursor = conn.execute(
                """SELECT asset,horizon,schema_key,weights_json,updates,trained_at
                   FROM rival_poly_lag_state ORDER BY asset,horizon,schema_key""",
            )
            # Streamed in STATUS_FETCH_CHUNK chunks: rows are decoded and
            # appended in the query's own order, so the returned list is
            # identical to the fetchall version's without ever holding
            # the whole state table at once.
            while True:
                chunk = cursor.fetchmany(STATUS_FETCH_CHUNK)
                if not chunk:
                    break
                for row in chunk:
                    weights = json.loads(row["weights_json"])
                    out.append({
                        "asset": row["asset"], "horizon": int(row["horizon"]),
                        "schema_key": row["schema_key"],
                        "updates": int(row["updates"]),
                        "issuing": int(row["updates"]) >= MIN_LABELS,
                        "trust_in_market": weights[1],
                        "weight_on_live_price": weights[2],
                        "weight_on_book_pressure": weights[3],
                        "trained_at": row["trained_at"]})
        return out
