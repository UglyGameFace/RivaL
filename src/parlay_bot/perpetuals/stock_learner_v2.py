"""Second-generation stock challenger (shadow only, 2026-12-30).

Built from the Phase 1 measurements over the lane's first 21
trading days (PHASE1-FINDINGS.md in the probe folder), not from
intuition. What the evidence said, and what this module does
about it:

- The market price was the strongest predictor measured. The
  fixed-formula baseline fought it from scratch and lost on
  both venues (edge -0.0202 Polymarket, -0.0170 Kalshi);
  learner v1, which starts from the price, finished far closer
  (-0.0038 / -0.0074) but still behind. So v2 also starts from
  the price: the market logit carries prior weight 1 and every
  adjustment starts at 0 and must be earned from graded
  evidence, exactly as in v1.
- The baseline's fair-value gap DID carry information -- at
  about a quarter of its stated strength. In-sample
  counterfactual on all 401 settled baseline calls: shrinking
  the gap by k=0.25 scored +0.0021 vs the market, vs -0.0196
  at full strength (k=1, the actual baseline) and +0.0001 for
  the pure market (k=0). And the signal lived in the 13:00 ET
  window only (k=0.30 -> +0.0055, n=192); at 10:00 every
  positive k hurt. So v2's only directional feature is the
  baseline gap, SPLIT BY WINDOW (``gap_am`` / ``gap_pm``), each
  with its own learned weight, so the morning weight can stay
  at zero while the afternoon weight earns whatever it earns.
- Prices leaned slightly "yes" all test (mean outcome minus
  price -0.045 over 401 calls, ~2 sigma, mostly Polymarket).
  A learned per-scope ``bias`` term tests that lean live;
  shrinkage holds it at ~0 if it is not real.
- Both models' worst bucket, by far, was their rare >10-point
  disagreements with the market (baseline -0.0340, v1 -0.0471;
  no >10pt bucket in 784 settled model calls ever added
  value). So v2's issued probability is HARD-CAPPED at +/-0.10
  from the market price, after shrinkage blending. The cap is
  not a tunable opinion; it is the autopsy's measured line.
- Everything else measured nothing and is NOT in this model:
  order-book depth imbalance, volume, open interest,
  liquidity, IV premium, intraday path features, vol ratio,
  spread (all |r| <= ~0.12 against market error / model edge,
  terciles non-monotone where checked). Earnings proximity
  was untestable (zero variance all December -- the calendar
  parser bug kept the table empty until 2026-12-18 and no
  tracked name reports in December), so it is excluded until
  a signal measures something; the late-January earnings
  season creates the first real test, for a future version.

Discipline carried over from v1 unchanged: shadow calls only,
into v2's OWN tables (v1 keeps running untouched alongside);
learns only from decisive venue-published grades, exactly once
per call, with a before/after audit row per update; refuses
fallback-reference (session_first_stamp) baseline rows for
issuance and therefore for teaching; refuses issuance at or
after a market's close (the 2026-12-19 guard); shrinkage blend
toward the market by graded-sample count (n / (n + 25)); kill
switch -- if a venue's pooled shadow Brier over its last 30
graded calls trails the market's by more than 0.10, v2
disables itself globally and logs an error (log-only, it
changes nothing else).

Judged under the existing evaluation-only stock gate (150
settled + 21 trading days per venue x family, unchanged) via
``StockGate.learner2_summary()``; its count starts fresh from
its first shadow day. Nothing here promotes anything, changes
a live call, or places an order. Calls-only lane.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import UTC, datetime

_LOG = logging.getLogger(__name__)

MODEL = "stock-learner-v2"
UPDATES_RETENTION_DAYS = 180
KILL_MIN_GRADED = 30
KILL_BRIER_GAP = 0.10
BLEND_PRIOR = 25.0
# Phase 1 autopsy line: no >10pt disagreement bucket in either
# model ever added value. The issued probability never sits
# further than this from the market price.
DEVIATION_CAP = 0.10

FEATURE_NAMES_V2: tuple[str, ...] = (
    "bias", "logit_market", "gap_am", "gap_pm",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_stock_learner2_calls (
    call_id INTEGER PRIMARY KEY,
    baseline_call_id INTEGER NOT NULL UNIQUE,
    market_key INTEGER NOT NULL,
    venue TEXT NOT NULL, underlying TEXT NOT NULL, family TEXT NOT NULL,
    issued_at TEXT NOT NULL, issued_window TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_yes DOUBLE PRECISION NOT NULL,
    raw_probability_yes DOUBLE PRECISION NOT NULL,
    market_yes_at_issue DOUBLE PRECISION NOT NULL,
    baseline_probability_yes DOUBLE PRECISION,
    features_json TEXT, features_sha256 TEXT,
    outcome_value DOUBLE PRECISION, graded_at TEXT,
    brier_learner DOUBLE PRECISION, brier_market DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_stock_learner2_calls_market
    ON rival_stock_learner2_calls (market_key);
CREATE TABLE IF NOT EXISTS rival_stock_learner2_state (
    scope TEXT PRIMARY KEY,
    weights_json TEXT NOT NULL,
    n_updates INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rival_stock_learner2_updates (
    update_id INTEGER PRIMARY KEY,
    at TEXT NOT NULL, scope TEXT NOT NULL,
    learner_call_id INTEGER NOT NULL,
    outcome_value DOUBLE PRECISION NOT NULL,
    learning_rate DOUBLE PRECISION NOT NULL,
    weights_before TEXT NOT NULL, weights_after TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stock_learner2_updates_at
    ON rival_stock_learner2_updates (at);
"""

_CALL_COLUMNS = (
    "baseline_call_id", "market_key", "venue", "underlying", "family",
    "issued_at", "issued_window", "direction", "probability_yes",
    "raw_probability_yes", "market_yes_at_issue",
    "baseline_probability_yes", "features_json", "features_sha256",
)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _clip(value: float, lo: float = -4.0, hi: float = 4.0) -> float:
    return min(hi, max(lo, value))


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp_v = math.exp(value)
    return exp_v / (1.0 + exp_v)


def _logit(prob: float) -> float:
    prob = min(0.99, max(0.01, prob))
    return math.log(prob / (1.0 - prob))


def initial_weights_v2() -> list[float]:
    """The market-only prior: raw output == market price at n=0."""
    weights = [0.0] * len(FEATURE_NAMES_V2)
    weights[FEATURE_NAMES_V2.index("logit_market")] = 1.0
    return weights


def build_features_v2(*, market_yes: float, baseline_yes: float,
                      window_label: str) -> dict:
    """The whole feature set is the Phase 1 evidence, nothing else.

    ``gap`` is the baseline's probability-space disagreement
    with the market, on v1's x4 scale, split by issuance
    window: the counterfactual signal existed at 13:00 ET and
    not at 10:00, so each window's weight is learned (and can
    stay zero) independently.
    """
    gap = _clip((baseline_yes - market_yes) * 4.0)
    is_am = window_label.endswith("T10:00")
    is_pm = window_label.endswith("T13:00")
    return {
        "bias": 1.0,
        "logit_market": _clip(_logit(market_yes)),
        "gap_am": gap if is_am else 0.0,
        "gap_pm": gap if is_pm else 0.0,
        "_window_known": is_am or is_pm,
    }


def feature_vector_v2(features: dict) -> list[float]:
    return [float(features[name]) for name in FEATURE_NAMES_V2]


def sgd_update_v2(weights: list[float], vector: list[float], *,
                  raw_prob: float, outcome: float,
                  n_updates: int) -> tuple[list[float], float]:
    """One online logistic step with shrinkage to the market prior."""
    lr = 0.05 / (1.0 + n_updates / 100.0)
    prior = initial_weights_v2()
    updated = []
    for i, (w, x) in enumerate(zip(weights, vector, strict=True)):
        grad = (raw_prob - outcome) * x
        if i != 0:  # bias is not shrunk
            grad += 0.01 * (w - prior[i])
        updated.append(_clip(w - lr * grad, -6.0, 6.0))
    return updated, lr


def apply_deviation_cap(prob: float, market_yes: float) -> float:
    """Blend output -> capped, bounded issued probability."""
    capped = min(market_yes + DEVIATION_CAP,
                 max(market_yes - DEVIATION_CAP, prob))
    return min(0.99, max(0.01, capped))


class StockLearnerV2:
    """Shadow shrunk-gap recalibrator over the baseline's markets."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(self._schema())
            self._ready = True

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return (_SCHEMA
                .replace("call_id INTEGER PRIMARY KEY",
                         f"call_id {auto_id}")
                .replace("update_id INTEGER PRIMARY KEY",
                         f"update_id {auto_id}"))

    # -- state ---------------------------------------------------------------

    def _state(self, conn, scope: str) -> dict:
        row = conn.execute(
            "SELECT * FROM rival_stock_learner2_state WHERE scope=?",
            (scope,)).fetchone()
        if row is not None:
            item = dict(row)
            item["weights"] = json.loads(item["weights_json"])
            return item
        weights = initial_weights_v2()
        conn.execute(
            "INSERT INTO rival_stock_learner2_state (scope, weights_json,"
            " n_updates, disabled, updated_at) VALUES (?, ?, 0, 0, ?)",
            (scope, json.dumps(weights), _iso(datetime.now(UTC))))
        return {"scope": scope, "weights": weights, "n_updates": 0,
                "disabled": 0}

    def _globally_disabled(self, conn) -> bool:
        row = conn.execute(
            "SELECT disabled FROM rival_stock_learner2_state"
            " WHERE scope='GLOBAL'").fetchone()
        return bool(row is not None and dict(row)["disabled"])

    # -- stored-data reads ---------------------------------------------------

    def _baseline_calls(self, window_label: str) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT c.*, m.venue, m.underlying, m.family, m.close_at"
                " FROM rival_stock_calls c"
                " JOIN rival_stock_markets m"
                "   ON m.market_key = c.market_key"
                " WHERE c.model='stock-baseline-v1' AND c.issued_window=?"
                " ORDER BY c.call_id", (window_label,)).fetchall()
        return [dict(r) for r in rows]

    # -- shadow issuance -------------------------------------------------------

    async def issue_shadow(self, *, now: datetime,
                           window_label: str) -> dict:
        """Async entry: all store work runs on a worker thread."""
        import asyncio

        return await asyncio.to_thread(
            self._issue_shadow_sync, now, window_label)

    def _issue_shadow_sync(self, now: datetime,
                           window_label: str) -> dict:
        """Issue v2 shadow calls mirroring one baseline window."""
        self.initialize()
        receipt: dict = {"issued": 0, "skipped": {}}
        with self.store.connect() as conn:
            if self._globally_disabled(conn):
                receipt["disabled"] = True
                return receipt
        for base in self._baseline_calls(window_label):
            market_key = base["market_key"]

            def skip(reason: str, _k=market_key) -> None:
                receipt["skipped"][_k] = reason

            # Issuance guard (2026-12-19, carried from v1): never
            # mirror a call once its market has closed.
            try:
                close_at = datetime.fromisoformat(str(base["close_at"]))
            except (KeyError, TypeError, ValueError):
                close_at = None
            if close_at is not None and close_at.utcoffset() is not None \
                    and now >= close_at.astimezone(UTC):
                _LOG.info(
                    "stock learner v2 issuance refused: market already"
                    " closed market_key=%s close_at=%s now=%s window=%s",
                    market_key, base["close_at"], _iso(now), window_label)
                skip("market_closed")
                continue
            try:
                base_features = json.loads(base["features_json"] or "{}")
            except (TypeError, ValueError):
                skip("baseline_features_unreadable")
                continue
            if base_features.get("reference_kind") == "session_first_stamp":
                skip("fallback_reference_excluded")
                continue
            market_yes = float(base["market_yes_at_issue"])
            baseline_yes = float(base["probability_yes"])
            features = build_features_v2(
                market_yes=market_yes, baseline_yes=baseline_yes,
                window_label=window_label)
            if not features["_window_known"]:
                skip("unknown_window")
                continue
            scopes = (f"{base['venue']}:{base['underlying']}",
                      f"{base['venue']}:ALL")
            vector = feature_vector_v2(features)
            raw_by_scope = {}
            final_by_scope = {}
            with self.store.connect() as conn:
                for scope in scopes:
                    state = self._state(conn, scope)
                    raw = _sigmoid(sum(
                        w * x for w, x in zip(
                            state["weights"], vector, strict=True)))
                    alpha = state["n_updates"] / (
                        state["n_updates"] + BLEND_PRIOR)
                    blended = (alpha * raw + (1.0 - alpha) * market_yes)
                    raw_by_scope[scope] = raw
                    final_by_scope[scope] = apply_deviation_cap(
                        blended, market_yes)
            # The recorded call carries the per-underlying scope's
            # probability (the pooled scope learns from the same
            # call but the underlying scope is the primary read).
            primary = scopes[0]
            prob_yes = final_by_scope[primary]
            features_out = dict(features)
            features_out["scopes"] = {
                s: {"raw": raw_by_scope[s], "final": final_by_scope[s]}
                for s in scopes}
            features_json = json.dumps(features_out, sort_keys=True)
            values = (
                base["call_id"], market_key, base["venue"],
                base["underlying"], base["family"], _iso(now),
                window_label, "yes" if prob_yes >= 0.5 else "no",
                prob_yes, raw_by_scope[primary],
                market_yes, baseline_yes, features_json,
                hashlib.sha256(features_json.encode()).hexdigest())
            with self._lock, self.store.connect() as conn:
                landed = conn.execute(
                    "INSERT INTO rival_stock_learner2_calls ("
                    + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _CALL_COLUMNS)
                    + ") ON CONFLICT DO NOTHING RETURNING call_id",
                    values).fetchall()
            if landed:
                receipt["issued"] += 1
            else:
                skip("already_issued")
        return receipt

    # -- learning ----------------------------------------------------------------

    def learn(self, *, now: datetime | None = None) -> dict:
        """Consume newly graded baseline outcomes and update weights.

        A v2 call is consumed exactly once (its outcome columns
        are the consumption mark). Pushes (outcome 0.5),
        fallback references (never issued), and calls with
        unreadable features are skipped by construction.
        """
        self.initialize()
        now = now or datetime.now(UTC)
        receipt: dict = {"updated_calls": 0, "scope_updates": 0,
                         "killed": False}
        with self.store.connect() as conn:
            pending = [dict(r) for r in conn.execute(
                "SELECT lc.*, g.outcome_value AS grade_outcome FROM"
                " rival_stock_learner2_calls lc"
                " JOIN rival_stock_grades g"
                "   ON g.call_id = lc.baseline_call_id"
                " WHERE lc.outcome_value IS NULL"
                "   AND g.outcome_value IN (0.0, 1.0)"
                " ORDER BY lc.call_id")]
        for call in pending:
            try:
                features = json.loads(call["features_json"] or "{}")
                vector = feature_vector_v2(features)
            except (TypeError, ValueError, KeyError):
                continue
            outcome = float(call["grade_outcome"])
            scopes = (f"{call['venue']}:{call['underlying']}",
                      f"{call['venue']}:ALL")
            with self._lock, self.store.connect() as conn:
                for scope in scopes:
                    state = self._state(conn, scope)
                    raw = _sigmoid(sum(
                        w * x for w, x in zip(
                            state["weights"], vector, strict=True)))
                    before = state["weights"]
                    after, lr = sgd_update_v2(
                        before, vector, raw_prob=raw, outcome=outcome,
                        n_updates=int(state["n_updates"]))
                    conn.execute(
                        "INSERT INTO rival_stock_learner2_updates (at,"
                        " scope, learner_call_id, outcome_value,"
                        " learning_rate, weights_before, weights_after)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (_iso(now), scope, call["call_id"], outcome, lr,
                         json.dumps(before), json.dumps(after)))
                    conn.execute(
                        "UPDATE rival_stock_learner2_state SET"
                        " weights_json=?, n_updates=n_updates+1,"
                        " updated_at=? WHERE scope=?",
                        (json.dumps(after), _iso(now), scope))
                    receipt["scope_updates"] += 1
                brier_learner = (float(call["probability_yes"])
                                 - outcome) ** 2
                brier_market = (float(call["market_yes_at_issue"])
                                - outcome) ** 2
                conn.execute(
                    "UPDATE rival_stock_learner2_calls SET"
                    " outcome_value=?, graded_at=?, brier_learner=?,"
                    " brier_market=? WHERE call_id=?",
                    (outcome, _iso(now), brier_learner, brier_market,
                     call["call_id"]))
            receipt["updated_calls"] += 1
        receipt["killed"] = self._kill_switch_check(now)
        self._prune_updates(now)
        return receipt

    def _kill_switch_check(self, now: datetime) -> bool:
        with self.store.connect() as conn:
            if self._globally_disabled(conn):
                return True
            venues = [dict(r)["venue"] for r in conn.execute(
                "SELECT DISTINCT venue FROM rival_stock_learner2_calls")]
            tripped = False
            for venue in venues:
                rows = [dict(r) for r in conn.execute(
                    "SELECT brier_learner, brier_market FROM"
                    " rival_stock_learner2_calls WHERE venue=?"
                    " AND outcome_value IS NOT NULL"
                    " ORDER BY call_id DESC LIMIT ?",
                    (venue, KILL_MIN_GRADED))]
                if len(rows) < KILL_MIN_GRADED:
                    continue
                gap = (sum(r["brier_learner"] for r in rows)
                       - sum(r["brier_market"] for r in rows)) / len(rows)
                if gap > KILL_BRIER_GAP:
                    conn.execute(
                        "INSERT INTO rival_stock_learner2_state (scope,"
                        " weights_json, n_updates, disabled, updated_at)"
                        " VALUES ('GLOBAL', ?, 0, 1, ?)"
                        " ON CONFLICT(scope) DO UPDATE SET disabled=1,"
                        " updated_at=excluded.updated_at",
                        (json.dumps(initial_weights_v2()), _iso(now)))
                    _LOG.error(
                        "stock learner v2 kill switch tripped venue=%s"
                        " brier_gap=%.4f over last %d graded calls",
                        venue, gap, len(rows))
                    tripped = True
            return tripped

    def _prune_updates(self, now: datetime) -> None:
        cutoff = _iso(datetime.fromtimestamp(
            now.timestamp() - UPDATES_RETENTION_DAYS * 86400, UTC))
        with self._lock, self.store.connect() as conn:
            conn.execute(
                "DELETE FROM rival_stock_learner2_updates WHERE at<?",
                (cutoff,))

    # -- reads -------------------------------------------------------------------

    def calls(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_learner2_calls"
                " ORDER BY call_id")]

    def states(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_learner2_state"
                " ORDER BY scope")]


__all__ = [
    "DEVIATION_CAP",
    "FEATURE_NAMES_V2",
    "MODEL",
    "StockLearnerV2",
    "apply_deviation_cap",
    "build_features_v2",
    "feature_vector_v2",
    "initial_weights_v2",
    "sgd_update_v2",
]
