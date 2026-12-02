"""Full-context Polymarket shadow challenger: book + oracle + perp estate.

Phase 3 of the self-learning program (AUDIT.md / PLAN.md, 2026-12-01).
Every earlier Polymarket learner is thin: the book learner sees only the
contract's own book (10 features), the oracle challenger adds settlement-
oracle distance/volatility (13). This challenger is the first in the lane
whose feature vector also consumes the perp estate RivaL already collects
into the same database — cross-venue 5-minute candle momentum/dispersion
(11 venues, ``perp_market_candles``) and funding / mark-oracle gap / open
interest from ``perp_market_contexts`` (PR #838) — frozen at issuance.

Learning is the lane's proven pattern: online SGD inside ``observe()``,
trained ONLY on terminal payout receipts already recorded in
``rival_polymarket_ai_outcomes`` (settlement-faithful labels, never candle
labels). Shadow only: it writes its own tables, returns research metadata,
and is never wired into ``selected()`` or any live call. ``promoted`` is
always False; promotion, if it ever happens, goes through the unchanged
gate on this family's own forward record.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_oracle import OracleReference, oracle_features

MODEL = "polymarket-fullcontext-logistic-v1"
FEATURE_CONTRACT = "book10-oracle3-xvenue4-context3-v1"
MIN_LABELS = 100
VENUE_UNIVERSE = 11  # collector wires 11 perp venues (Lane D audit)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _aware(value) -> datetime | None:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def perp_context_features(store, asset: str, *, now: datetime) -> tuple[float, ...]:
    """7 features from the already-collected perp estate, frozen at ``now``.

    Returns zeros (with venue fractions 0) when the estate has no fresh
    rows — absence is itself a recorded feature, never an invented value.
    Only rows observed at or before ``now`` are read (causal, no lookahead):
    candles must already be closed, contexts already observed.
    """
    window_start = now - timedelta(minutes=30)
    try:
        with store.connect() as conn:
            candle_rows, context_rows = _estate_rows(conn, asset)
    except Exception:  # noqa: BLE001 - estate tables may not exist yet in this store: absence = zeros
        return (0., 0., 0., 0., 0., 0., 0.)
    return _estate_features(candle_rows, context_rows, now=now, window_start=window_start)


def _estate_rows(conn, asset: str):
    candle_rows = conn.execute(
        """SELECT venue,open_price,close_price,closed_at
           FROM perp_market_candles
           WHERE interval_minutes=5 AND contract LIKE ?
           ORDER BY closed_at DESC LIMIT 600""",
        (f"{asset}%",),
    ).fetchall()
    context_rows = conn.execute(
        """SELECT venue,mark_price,oracle_price,funding_rate,
                  open_interest_base,observed_at
           FROM perp_market_contexts
           WHERE contract LIKE ?
           ORDER BY observed_at DESC LIMIT 600""",
        (f"{asset}%",),
    ).fetchall()
    return candle_rows, context_rows


def _estate_features(candle_rows, context_rows, *, now: datetime, window_start: datetime):
    returns: dict[str, float] = {}
    fundings: dict[str, float] = {}
    gaps: dict[str, float] = {}
    ois: dict[str, float] = {}
    for row in candle_rows:
        venue = str(row["venue"])
        if venue in returns:
            continue
        closed = _aware(row["closed_at"])
        if closed is None or not (window_start <= closed <= now):
            continue
        open_price, close_price = float(row["open_price"]), float(row["close_price"])
        if open_price > 0 and close_price > 0:
            returns[venue] = 100. * math.log(close_price / open_price)
    for row in context_rows:
        venue = str(row["venue"])
        if venue in fundings:
            continue
        observed = _aware(row["observed_at"])
        if observed is None or not (window_start <= observed <= now):
            continue
        mark, oracle = float(row["mark_price"]), float(row["oracle_price"])
        fundings[venue] = float(row["funding_rate"])
        if oracle > 0:
            gaps[venue] = 100. * (mark - oracle) / oracle
        if float(row["open_interest_base"]) > 0:
            ois[venue] = math.log10(float(row["open_interest_base"]))
    ret_values = list(returns.values())
    funding_values = list(fundings.values())
    return (
        _clamp(statistics.median(ret_values), -5., 5.) if ret_values else 0.,
        _clamp(statistics.pstdev(ret_values), 0., 5.) if len(ret_values) > 1 else 0.,
        _clamp(len(ret_values) / VENUE_UNIVERSE, 0., 1.),
        _clamp(statistics.median(funding_values) * 1000., -10., 10.) if funding_values else 0.,
        _clamp(statistics.pstdev(funding_values) * 1000., 0., 10.) if len(funding_values) > 1 else 0.,
        _clamp(statistics.median(list(gaps.values())), -5., 5.) if gaps else 0.,
        _clamp(statistics.median(list(ois.values())) - 6., -5., 5.) if ois else 0.,
    )


def perp_context_features_asof(store, asset: str, *, as_of: datetime) -> tuple[float, ...]:
    """The 7 estate features as of a past moment, proven from the rows.

    Same aggregation as :func:`perp_context_features` (both delegate
    to ``_estate_features``), but the rows are fetched in the exact
    event band the aggregation reads and then held to the strongest
    bar each table supports:

    * candles — event bar ``closed_at <= as_of`` AND recording bar
      ``first_observed_at <= as_of``. Candle rows are immutable once
      inserted (a conflicting later bar is skipped, never written
      over), so a bar that only reached the store after the moment —
      an archive backfill of an old bar — is excluded even though its
      close predates the moment. The live path cannot apply this bar:
      its recency fetch reads the rows as they stand now.
    * contexts — event bar ``observed_at <= as_of`` only. The table
      carries no separate recording stamp; ``observed_at`` is the
      collector's own batch clock (validated equal to the batch time
      at ingest) and rows are never rewritten (ON CONFLICT DO
      NOTHING), so the event time is the recording time the store
      can prove.

    Returns zeros when the estate has no qualifying rows, exactly
    like the live path. Raises on a naive clock: an as-of claim with
    an ambiguous clock is not a claim worth recording."""
    checked = _aware(as_of)
    if checked is None:
        raise ValueError("as-of clock must be timezone-aware")
    window_start = checked - timedelta(minutes=30)
    try:
        with store.connect() as conn:
            candle_rows = conn.execute(
                """SELECT venue,open_price,close_price,closed_at,
                          first_observed_at
                   FROM perp_market_candles
                   WHERE interval_minutes=5 AND contract LIKE ?
                     AND closed_at>=? AND closed_at<=?
                   ORDER BY closed_at DESC LIMIT 1200""",
                (f"{asset}%", window_start.isoformat(),
                 checked.isoformat()),
            ).fetchall()
            context_rows = conn.execute(
                """SELECT venue,mark_price,oracle_price,funding_rate,
                          open_interest_base,observed_at
                   FROM perp_market_contexts
                   WHERE contract LIKE ?
                     AND observed_at>=? AND observed_at<=?
                   ORDER BY observed_at DESC LIMIT 1200""",
                (f"{asset}%", window_start.isoformat(),
                 checked.isoformat()),
            ).fetchall()
    except Exception:  # noqa: BLE001 - estate tables may not exist yet in this store: absence = zeros
        return (0., 0., 0., 0., 0., 0., 0.)
    candles = []
    for row in candle_rows:
        first_seen = _aware(row["first_observed_at"])
        if first_seen is None or first_seen > checked:
            continue  # recorded after the moment: not knowable then
        candles.append(row)
    return _estate_features(candles, context_rows, now=checked,
                            window_start=window_start)


def full_context_features(store, notice, reference: OracleReference, *, now: datetime) -> tuple[float, ...]:
    """20 features: oracle_features (book 10 + oracle 3) + perp estate 7."""
    return (*oracle_features(notice, reference, now=now),
            *perp_context_features(store, notice.asset, now=now))


class PolymarketFullContextChallenger:
    """Independent persistent forward-only learner, with no auto-promotion."""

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
            with self.store.connect() as conn:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS rival_poly_fullctx_observations (
                        slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL, expires_at TEXT NOT NULL,
                        observed_at TEXT NOT NULL, features_json TEXT NOT NULL,
                        evidence_sha256 TEXT NOT NULL, evidence_json TEXT NOT NULL,
                        learned_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_fullctx_weights (
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL, model_version TEXT NOT NULL,
                        weights_json TEXT NOT NULL, weights_sha256 TEXT NOT NULL,
                        updates INTEGER NOT NULL, trained_at TEXT NOT NULL,
                        PRIMARY KEY(asset,horizon,resolution_source,model_version)
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_fullctx_forward (
                        slug TEXT NOT NULL, model_version TEXT NOT NULL,
                        issued_at TEXT NOT NULL, weights_sha256 TEXT NOT NULL,
                        probability_up DOUBLE PRECISION NOT NULL,
                        market_baseline DOUBLE PRECISION NOT NULL,
                        input_evidence_sha256 TEXT NOT NULL,
                        PRIMARY KEY(slug,model_version)
                    );
                """)
            self._initialized = True

    def observe(self, notice, reference: OracleReference, *, now: datetime | None = None):
        stamp = now or datetime.now(UTC)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("full-context prediction clock must be timezone-aware")
        stamp = stamp.astimezone(UTC)
        features = full_context_features(self.store, notice, reference, now=stamp)
        if (not notice.condition_id or not notice.up_token_id
                or not notice.down_token_id or notice.up_token_id == notice.down_token_id):
            raise ValueError("unverified contract identity")
        self.initialize()
        evidence = canonical({
            "feature_contract": FEATURE_CONTRACT, "slug": notice.slug,
            "condition_id": notice.condition_id, "resolution_source": notice.resolution_source,
            "quote_at": notice.quote_at.isoformat(),
            "reference_at": reference.observed_at.isoformat(),
            "reference_receipt": reference.source_receipt_sha256,
            "price_to_beat": notice.price_to_beat,
            "features": features,
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        scope = (notice.asset, notice.horizon, notice.resolution_source, MODEL)
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_fullctx_observations
                   (slug,condition_id,asset,horizon,resolution_source,expires_at,
                    observed_at,features_json,evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO NOTHING""",
                (notice.slug, notice.condition_id, notice.asset, notice.horizon,
                 notice.resolution_source, notice.expires.isoformat(),
                 stamp.isoformat(), canonical(features), digest, evidence),
            )
            zeros = canonical([0.] * (len(features) + 1))
            conn.execute(
                """INSERT INTO rival_poly_fullctx_weights
                   (asset,horizon,resolution_source,model_version,weights_json,
                    weights_sha256,updates,trained_at) VALUES (?,?,?,?,?,?,0,?)
                   ON CONFLICT DO NOTHING""",
                (*scope, zeros, hashlib.sha256(zeros.encode()).hexdigest(), stamp.isoformat()),
            )
            suffix = " FOR UPDATE" if self.store.database.backend == "postgres" else ""
            state = conn.execute(
                """SELECT weights_json,weights_sha256,updates
                   FROM rival_poly_fullctx_weights WHERE asset=? AND horizon=?
                     AND resolution_source=? AND model_version=?""" + suffix, scope,
            ).fetchone()
            weights = json.loads(state["weights_json"])
            if (len(weights) != len(features) + 1
                    or not all(math.isfinite(x) for x in weights)
                    or hashlib.sha256(canonical(weights).encode()).hexdigest()
                       != state["weights_sha256"]):
                raise ValueError("corrupt full-context challenger weights")
            rows = conn.execute(
                """SELECT v.slug,v.features_json,o.direction
                   FROM rival_poly_fullctx_observations v
                   JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=v.slug AND o.condition_id=v.condition_id
                   WHERE v.asset=? AND v.horizon=? AND v.resolution_source=?
                     AND v.learned_at IS NULL
                     AND v.observed_at<v.expires_at
                     AND o.resolved_at>=v.expires_at AND o.observed_at<=?
                   ORDER BY o.observed_at,v.slug LIMIT 200""",
                (*scope[:3], stamp.isoformat()),
            ).fetchall()
            updates = int(state["updates"])
            for row in rows:
                x = (1., *json.loads(row["features_json"]))
                y = int(row["direction"] == "UP")
                error = y - _sigmoid(sum(w * v for w, v in zip(weights, x)))
                for i, v in enumerate(x):
                    weights[i] += .025 * (error * v - (.001 * weights[i] if i else 0))
                conn.execute(
                    """UPDATE rival_poly_fullctx_observations SET learned_at=?
                       WHERE slug=? AND learned_at IS NULL""",
                    (stamp.isoformat(), row["slug"]),
                )
                updates += 1
            if rows:
                encoded = canonical(weights)
                conn.execute(
                    """UPDATE rival_poly_fullctx_weights
                       SET weights_json=?,weights_sha256=?,updates=?,trained_at=?
                       WHERE asset=? AND horizon=? AND resolution_source=?
                         AND model_version=?""",
                    (encoded, hashlib.sha256(encoded.encode()).hexdigest(),
                     updates, stamp.isoformat(), *scope),
                )
            if updates < MIN_LABELS:
                return None
            if stamp >= notice.expires:
                return None
            p = _sigmoid(sum(w * x for w, x in zip(weights, (1., *features))))
            sha = hashlib.sha256(canonical(weights).encode()).hexdigest()
            conn.execute(
                """INSERT INTO rival_poly_fullctx_forward
                   (slug,model_version,issued_at,weights_sha256,probability_up,
                    market_baseline,input_evidence_sha256)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (notice.slug, MODEL, stamp.isoformat(), sha, p,
                 notice.up_ask / (notice.up_ask + notice.down_ask), digest),
            )
        return {"model": MODEL, "probability_up": p, "training_labels": updates,
                "research_only": True, "verified_trading_edge": False}

    def summary(self) -> dict:
        self.initialize()
        with self.store.connect() as conn:
            counts = conn.execute(
                """SELECT COUNT(*) AS observed,
                   SUM(CASE WHEN learned_at IS NOT NULL THEN 1 ELSE 0 END) AS learned
                   FROM rival_poly_fullctx_observations"""
            ).fetchone()
            forward = conn.execute(
                """SELECT f.probability_up,f.market_baseline,o.direction
                   FROM rival_poly_fullctx_forward f
                   JOIN rival_poly_fullctx_observations v ON v.slug=f.slug
                   JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=v.slug AND o.condition_id=v.condition_id
                   WHERE f.issued_at<o.resolved_at"""
            ).fetchall()
        return {
            "model": MODEL, "feature_contract": FEATURE_CONTRACT,
            "observed_contracts": int(counts["observed"]),
            "learned_contracts": int(counts["learned"] or 0),
            "forward_resolved": len(forward),
            "model_brier": (
                sum((r["probability_up"] - int(r["direction"] == "UP")) ** 2
                    for r in forward) / len(forward) if forward else None
            ),
            "market_baseline_brier": (
                sum((r["market_baseline"] - int(r["direction"] == "UP")) ** 2
                    for r in forward) / len(forward) if forward else None
            ),
            "promoted": False,
        }
