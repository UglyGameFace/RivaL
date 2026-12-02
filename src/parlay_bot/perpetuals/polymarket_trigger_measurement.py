"""Slice S2 — learner-at-trigger measurement (shadow, no issuance change).

At every Desk-trigger fire (engine rebuild S1/S1b), record what the
full-context learner (``polymarket-fullcontext-logistic-v1``, PR #906)
would have said at that same moment: its full-context features, its
current P(up), and its would-be direction, stored next to the trigger
call in this module's own table. Issuance is NOT touched — the trigger
fires exactly as it did before; this module only observes. The record
is the evidence the S5 composition stands on: the agreement rate
between trigger and learner, the would-be veto rate (learner direction
against the trigger's travelled side), and the learner's Brier on
trigger-fired windows against the trigger's own record on the same
windows.

The learner is read, never run: its weights row is loaded and scored
directly. ``observe()`` is deliberately not used — it would write the
learner's own observation/forward rows and train on the back of a
trigger fire, which is a data change, not a measurement. A fire whose
learner cannot be evaluated is still recorded, with the state saying
why, never skipped silently:

    ok               weights live for the scope (>= MIN_LABELS updates)
    cold             weights exist but the scope is still training
    no_weights       no weights row for the scope (learner never ran it)
    missing_features no fresh notice / no oracle reference / the
                     learner's own feature validation rejected the
                     inputs (stale or mismatched oracle evidence)
    error            anything else (corrupt weights, store failure)

Probabilities are recorded whenever valid weights exist (ok and cold
alike, the state tells them apart); agreement/veto/Brier in the
summary are computed over ``ok`` reads only — the state the S5
composition would actually gate on.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MIN_LABELS,
    full_context_features,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)

STATES = ("ok", "cold", "no_weights", "missing_features", "error")


def learner_read(store, *, asset: str, horizon: int,
                 resolution_source: str, features) -> dict:
    """Score the learner's CURRENT weights on one feature vector.

    Pure read: no writes, no training, no observation rows. Returns a
    dict with ``state`` plus ``probability_up`` / ``direction`` /
    ``weights_sha256`` / ``weights_updates`` (None where undefined)."""
    result = {"state": "no_weights", "probability_up": None,
              "direction": None, "weights_sha256": None,
              "weights_updates": None, "detail": None}
    try:
        with store.connect() as conn:
            row = conn.execute(
                """SELECT weights_json,weights_sha256,updates
                   FROM rival_poly_fullctx_weights
                   WHERE asset=? AND horizon=? AND resolution_source=?
                     AND model_version=?""",
                (asset, horizon, resolution_source, LEARNER_MODEL),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - a missing table is a state
        result.update(state="error", detail=f"weights_read:{type(exc).__name__}")
        return result
    if row is None:
        return result
    result["weights_sha256"] = row["weights_sha256"]
    result["weights_updates"] = int(row["updates"])
    try:
        weights = json.loads(row["weights_json"])
        if (len(weights) != len(features) + 1
                or not all(math.isfinite(x) for x in weights)
                or hashlib.sha256(canonical(weights).encode()).hexdigest()
                != row["weights_sha256"]):
            raise ValueError("corrupt full-context challenger weights")
    except (ValueError, TypeError) as exc:
        result.update(state="error", detail=f"weights:{exc}")
        return result
    probability = _sigmoid(
        sum(w * x for w, x in zip(weights, (1., *features))))
    result.update(
        state="ok" if result["weights_updates"] >= MIN_LABELS else "cold",
        probability_up=probability,
        direction="UP" if probability >= 0.5 else "DOWN",
    )
    return result


class TriggerLearnerMeasurement:
    """The S2 ledger: one learner read per trigger fire, keyed by
    (trigger variant, slug) so every variant's fires are measured."""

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
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_trigger_learner_reads (
                        id {auto_id},
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        trigger_direction TEXT NOT NULL,
                        entry_price DOUBLE PRECISION,
                        learner_model TEXT NOT NULL,
                        learner_state TEXT NOT NULL,
                        state_detail TEXT,
                        probability_up DOUBLE PRECISION,
                        learner_direction TEXT,
                        weights_sha256 TEXT, weights_updates INTEGER,
                        features_json TEXT,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_learner_reads_slug
                        ON rival_poly_trigger_learner_reads(slug);
                """)
            self._initialized = True

    def record_for_fire(self, *, fire: dict, notice=None,
                        reference=None) -> str:
        """Evaluate the learner for one trigger fire and store the read.

        ``fire`` carries the trigger's own record (trigger_model, slug,
        condition_id, asset, horizon, resolution_source, issued_at,
        direction, entry_price). ``notice`` is a FRESH listing notice
        for the same market and ``reference`` its verified oracle
        reference, both captured at fire time by the caller. Returns
        the recorded learner state; never raises — a measurement
        failure is itself recorded (best effort) and reported as the
        state, because issuance must never depend on this module."""
        stamp = datetime.now(UTC)
        state = "missing_features"
        detail = None
        features = None
        read = {"probability_up": None, "direction": None,
                "weights_sha256": None, "weights_updates": None}
        try:
            if notice is None:
                detail = "no_fresh_notice"
            elif reference is None:
                detail = "no_oracle_reference"
            else:
                try:
                    features = full_context_features(
                        self.store, notice, reference, now=stamp)
                except (ValueError, TypeError) as exc:
                    detail = f"features_rejected:{exc}"[:300]
                else:
                    if not all(math.isfinite(x) for x in features):
                        detail = "nonfinite_features"
                        features = None
                    else:
                        read = learner_read(
                            self.store, asset=fire["asset"],
                            horizon=int(fire["horizon"]),
                            resolution_source=fire["resolution_source"],
                            features=features)
                        state = read["state"]
                        detail = read.get("detail")
        except Exception as exc:  # noqa: BLE001 - measurement never breaks
            state, detail = "error", f"{type(exc).__name__}:{exc}"[:300]
        evidence = canonical({
            "trigger_model": fire["trigger_model"], "slug": fire["slug"],
            "condition_id": fire["condition_id"],
            "trigger_direction": fire["direction"],
            "entry_price": fire.get("entry_price"),
            "issued_at": fire["issued_at"].isoformat()
            if isinstance(fire.get("issued_at"), datetime) else None,
            "learner_model": LEARNER_MODEL, "learner_state": state,
            "state_detail": detail,
            "probability_up": read["probability_up"],
            "learner_direction": read["direction"],
            "weights_sha256": read["weights_sha256"],
            "weights_updates": read["weights_updates"],
            "features": features,
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        try:
            self.initialize()
            with self._lock, self.store.connect() as conn:
                conn.execute(
                    """INSERT INTO rival_poly_trigger_learner_reads
                       (trigger_model,slug,condition_id,asset,horizon,
                        resolution_source,recorded_at,trigger_direction,
                        entry_price,learner_model,learner_state,
                        state_detail,probability_up,learner_direction,
                        weights_sha256,weights_updates,features_json,
                        evidence_sha256,evidence_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(trigger_model,slug) DO NOTHING""",
                    (fire["trigger_model"], fire["slug"],
                     fire["condition_id"], fire["asset"],
                     int(fire["horizon"]), fire["resolution_source"],
                     stamp.isoformat(), fire["direction"],
                     fire.get("entry_price"), LEARNER_MODEL, state, detail,
                     read["probability_up"], read["direction"],
                     read["weights_sha256"], read["weights_updates"],
                     canonical(features) if features is not None else None,
                     digest, evidence),
                )
        except Exception:  # noqa: BLE001 - the read is lost, never fatal
            return "error"
        return state

    def summary(self) -> dict:
        """The S2 evidence: agreement / veto / Brier over ``ok`` reads,
        with the trigger's own record on the same graded windows."""
        self.initialize()
        with self.store.connect() as conn:
            reads = conn.execute(
                """SELECT r.*, o.direction AS outcome,
                          c.direction AS call_direction,
                          c.entry_price AS call_entry,
                          c.issued_at AS call_issued_at
                   FROM rival_poly_trigger_learner_reads r
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=r.slug AND o.condition_id=r.condition_id
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=r.trigger_model AND c.slug=r.slug"""
            ).fetchall()
        by_state = {state: 0 for state in STATES}
        ok_reads = []
        for row in reads:
            by_state[row["learner_state"]] = \
                by_state.get(row["learner_state"], 0) + 1
            if row["learner_state"] == "ok":
                ok_reads.append(row)
        agree = sum(1 for row in ok_reads
                    if row["learner_direction"] == row["trigger_direction"])
        graded = [row for row in ok_reads
                  if row["outcome"] in ("UP", "DOWN")]
        learner_brier = (
            sum((float(row["probability_up"])
                 - (1.0 if row["outcome"] == "UP" else 0.0)) ** 2
                for row in graded) / len(graded) if graded else None)
        trigger_brier = None
        trigger_nets = []
        if graded:
            squares = 0.0
            for row in graded:
                y = 1.0 if row["outcome"] == "UP" else 0.0
                p = 1.0 if row["call_direction"] == "UP" else 0.0
                squares += (p - y) ** 2
                if row["call_entry"] is not None:
                    won = row["outcome"] == row["call_direction"]
                    issued = datetime.fromisoformat(str(row["call_issued_at"]))
                    rate = polymarket_scheduled_fee_rate(
                        asset=row["asset"], horizon=int(row["horizon"]),
                        issued_at=issued)
                    entry = float(row["call_entry"])
                    trigger_nets.append((1.0 if won else 0.0) - entry
                                        - polymarket_fee(entry, rate))
            trigger_brier = squares / len(graded)
        return {
            "learner_model": LEARNER_MODEL,
            "reads": len(reads),
            "by_state": by_state,
            "ok_reads": len(ok_reads),
            "agreement_rate": agree / len(ok_reads) if ok_reads else None,
            "veto_rate": (1.0 - agree / len(ok_reads)) if ok_reads else None,
            "graded_ok_reads": len(graded),
            "learner_brier_on_trigger_windows": learner_brier,
            "trigger_brier_same_windows": trigger_brier,
            "trigger_after_fee_mean_net_cents_same_windows": (
                sum(trigger_nets) / len(trigger_nets) * 100
                if trigger_nets else None),
            "promoted": False,
        }
