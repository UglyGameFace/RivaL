"""Learner race — proof-of-improvement for the composed engine's learner.

Owner order 2026-12-15. The full-context learner
(``polymarket-fullcontext-logistic-v1``) updates its weights hundreds
of times a day, and every composed decision carries the learner's
probability and weights fingerprint — but nothing proved the updates
improve anything: the engine's daily per-call net is noisy and there
is no per-update log to replay against.

The race answers it with a controlled comparison:

- FREEZE: the first sweep copies the learner's CURRENT weights rows
  (``rival_poly_fullctx_weights``, one per scope) into this module's
  own freeze table, stamped with the freeze time and a fingerprint
  over every scope's weights hash. The copy happens exactly once —
  the freeze table is insert-on-conflict-do-nothing and no code path
  ever updates or deletes a freeze row. The live learner writes only
  its own weights table and can never write into the freeze; the
  frozen copy is read-only scoring state.

- RACE: for every composed decision, one ledger row pairs the live
  decision of record (probability, direction, decision, and the live
  weights fingerprint it was made under) with the frozen copy's
  output on the SAME features — the exact feature vector the S2 read
  recorded for that fire (``rival_poly_trigger_learner_reads``.
  features_json). The frozen probability is a pure function of the
  frozen weights and those features; the frozen would-be decision
  runs through the composed engine's own ``decide()`` /
  ``agreement_edge()`` so the frozen copy is judged by the identical
  composition rule, skip threshold included. Same windows only —
  a window enters the comparison only as a pair, never pooled
  across different windows.

- GRADE: ``summary()`` grades both sides of each pair on the same
  settlement (``rival_polymarket_ai_outcomes``), under the composed
  record's own after-fee model (payout − entry − the venue's
  scheduled fee, from ``polymarket_learning``): per-call net per
  paired window (a side that did not agree nets 0 on that window —
  declining is a position) and Brier on each side's probability.
  The comparison is restricted to pairs where BOTH sides were
  ``ok`` (live read ok, frozen scope at/above its label floor at
  freeze time): those are the windows where both learners actually
  decided.

  FORWARD vs BACKLOG: the first sweep pairs the whole composed
  backlog, including windows fired BEFORE the freeze. Those pairs
  are a drift read only — the frozen weights were trained on
  outcomes from that era, so the frozen side is partly in-sample
  there and the pair cannot judge whether learning helps from here.
  The headline read in ``summary()`` is therefore FORWARD ONLY:
  pairs whose fire moment (the trigger call's ``issued_at``) is at
  or after the freeze stamp — windows neither side had seen when
  the freeze was taken, where the live side is the learner as it
  kept updating past the freeze. The all-windows paired figures
  ride along under ``all_windows`` for the drift read, labeled as
  such, never as the verdict.

Hard lines, by construction: the frozen copy is never consulted by
any decision path (this module is written only by its own sweep,
which runs after composition, off the event loop via
``asyncio.to_thread`` exactly like the composition sweep it rides
with), and the live learner never writes here. ``promoted`` is
always False; the race is evidence, not a gate change. The one
action that reads this freeze is the improvement loop's revert
wire (owner order 2026-12-16, in ``polymarket_improvement``): on a
``learning_decaying`` verdict it copies these frozen weights back
into the LIVE weights table — this freeze table itself stays
read-only, and the copy is the improvement loop's write, not this
module's.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    MODEL as COMPOSED_MODEL,
)
from parlay_bot.perpetuals.polymarket_composed import (
    agreement_edge,
    decide,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MIN_LABELS,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_trigger import MODEL as PROPOSER_MODEL
from parlay_bot.storage.query_scope import no_parallel_queries

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-learner-race-v1"
FROZEN_STATES = ("ok", "cold", "no_weights", "no_features", "error")

# Rows per fetchmany chunk when summary() stream-folds the race
# ledger (the house chunk size for streamed reads).
SUMMARY_FETCH_CHUNK = 2000


def freeze_fingerprint(scopes) -> str:
    """The freeze's audit fingerprint: sha256 over the canonical
    sorted (scope, weights fingerprint) list. Two freezes with the
    same fingerprint froze byte-identical weights in every scope."""
    listing = sorted(
        [scope["asset"], int(scope["horizon"]),
         scope["resolution_source"], scope["weights_sha256"]]
        for scope in scopes)
    return hashlib.sha256(canonical(listing).encode()).hexdigest()


def frozen_read(frozen_row, features) -> dict:
    """Score the FROZEN weights on one recorded feature vector.

    Pure: reads only the freeze row handed in, writes nothing,
    touches no live state. Mirrors ``learner_read``'s integrity bar
    — the weights must hash to the fingerprint they were frozen
    under, or the read is an ``error``, never a quiet score."""
    result = {"state": "no_weights", "probability_up": None,
              "direction": None, "weights_sha256": None,
              "weights_updates": None, "detail": None}
    if frozen_row is None:
        return result
    result["weights_sha256"] = frozen_row["weights_sha256"]
    result["weights_updates"] = int(frozen_row["weights_updates"])
    try:
        weights = json.loads(frozen_row["weights_json"])
        if (len(weights) != len(features) + 1
                or not all(math.isfinite(x) for x in weights)
                or hashlib.sha256(canonical(weights).encode()).hexdigest()
                != frozen_row["weights_sha256"]):
            raise ValueError("corrupt frozen weights")
    except (ValueError, TypeError) as exc:
        result.update(state="error", detail=f"frozen_weights:{exc}")
        return result
    probability = _sigmoid(
        sum(w * x for w, x in zip(weights, (1., *features))))
    result.update(
        state="ok" if result["weights_updates"] >= MIN_LABELS else "cold",
        probability_up=probability,
        direction="UP" if probability >= 0.5 else "DOWN",
    )
    return result


class LearnerRaceRecorder:
    """The race ledger: one freeze, one paired row per composed
    decision. Written only by ``race_pending`` (the sweep); the
    summary is read-only."""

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
                        rival_poly_learner_race_freeze (
                        freeze_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        learner_model TEXT NOT NULL,
                        weights_json TEXT NOT NULL,
                        weights_sha256 TEXT NOT NULL,
                        weights_updates INTEGER NOT NULL,
                        live_trained_at TEXT,
                        frozen_at TEXT NOT NULL,
                        PRIMARY KEY(asset,horizon,resolution_source,
                                    learner_model)
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_learner_race_rows (
                        id {auto_id},
                        freeze_id TEXT NOT NULL,
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        trigger_direction TEXT NOT NULL,
                        entry_price DOUBLE PRECISION,
                        call_issued_at TEXT,
                        live_state TEXT NOT NULL,
                        live_probability_up DOUBLE PRECISION,
                        live_direction TEXT,
                        live_decision TEXT NOT NULL,
                        live_weights_sha256 TEXT,
                        live_weights_updates INTEGER,
                        frozen_state TEXT NOT NULL,
                        frozen_probability_up DOUBLE PRECISION,
                        frozen_direction TEXT,
                        frozen_decision TEXT,
                        frozen_weights_sha256 TEXT,
                        frozen_weights_updates INTEGER,
                        features_sha256 TEXT,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_learner_race_rows_slug
                        ON rival_poly_learner_race_rows(slug);
                """)
            self._initialized = True

    # ---- freeze ------------------------------------------------------

    def freeze_status(self) -> dict | None:
        """The standing freeze, or None when no freeze exists yet."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT freeze_id, frozen_at, asset, horizon,
                          resolution_source, weights_sha256,
                          weights_updates
                   FROM rival_poly_learner_race_freeze
                   WHERE learner_model=?
                   ORDER BY asset, horizon, resolution_source""",
                (LEARNER_MODEL,),
            ).fetchall()
        if not rows:
            return None
        return {
            "freeze_id": rows[0]["freeze_id"],
            "frozen_at": rows[0]["frozen_at"],
            "scopes": [{
                "asset": row["asset"], "horizon": int(row["horizon"]),
                "resolution_source": row["resolution_source"],
                "weights_sha256": row["weights_sha256"],
                "weights_updates": int(row["weights_updates"]),
            } for row in rows],
        }

    def freeze_once(self, *, now: datetime | None = None) -> dict:
        """Take the freeze if none exists; otherwise report the
        standing one and write nothing. The copy is verbatim from
        the live weights table at this moment — weights_json,
        fingerprint, update count, and the live row's own trained_at
        stamp — one row per scope, all under one freeze fingerprint.
        Insert-on-conflict-do-nothing plus the existence check make
        a second freeze impossible from this code path."""
        standing = self.freeze_status()
        if standing is not None:
            return {"frozen": False, "already": True, **standing}
        with self.store.connect() as conn:
            live = conn.execute(
                """SELECT asset,horizon,resolution_source,weights_json,
                          weights_sha256,updates,trained_at
                   FROM rival_poly_fullctx_weights
                   WHERE model_version=?
                   ORDER BY asset,horizon,resolution_source""",
                (LEARNER_MODEL,),
            ).fetchall()
        if not live:
            return {"frozen": False, "already": False,
                    "reason": "no_live_weights"}
        scopes = [{
            "asset": row["asset"], "horizon": int(row["horizon"]),
            "resolution_source": row["resolution_source"],
            "weights_sha256": row["weights_sha256"],
        } for row in live]
        freeze_id = freeze_fingerprint(scopes)
        stamp = now or datetime.now(UTC)
        with self._lock, self.store.connect() as conn:
            for row in live:
                conn.execute(
                    """INSERT INTO rival_poly_learner_race_freeze
                       (freeze_id,asset,horizon,resolution_source,
                        learner_model,weights_json,weights_sha256,
                        weights_updates,live_trained_at,frozen_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT DO NOTHING""",
                    (freeze_id, row["asset"], int(row["horizon"]),
                     row["resolution_source"], LEARNER_MODEL,
                     row["weights_json"], row["weights_sha256"],
                     int(row["updates"]), str(row["trained_at"]),
                     stamp.isoformat()),
                )
        standing = self.freeze_status()
        if standing is None:  # pragma: no cover - insert raced a wipe
            return {"frozen": False, "already": False,
                    "reason": "freeze_insert_lost"}
        return {"frozen": True, "already": False, **standing}

    def _frozen_row(self, conn, *, asset, horizon, resolution_source):
        return conn.execute(
            """SELECT weights_json,weights_sha256,weights_updates
               FROM rival_poly_learner_race_freeze
               WHERE asset=? AND horizon=? AND resolution_source=?
                 AND learner_model=?""",
            (asset, int(horizon), resolution_source, LEARNER_MODEL),
        ).fetchone()

    # ---- race recording ----------------------------------------------

    def _race_row(self, decision_row, freeze_id, frozen_row_of) -> str | None:
        """Write the one paired row for a composed decision. The
        live side is copied from the decision of record (never
        recomputed); the frozen side is scored from the freeze on
        the read's recorded features. Returns the frozen state, or
        None when the pair already exists."""
        features = None
        features_sha = None
        raw_features = decision_row["features_json"]
        if raw_features:
            try:
                parsed = json.loads(raw_features)
                if (isinstance(parsed, list) and parsed
                        and all(isinstance(v, (int, float))
                                and math.isfinite(v) for v in parsed)):
                    features = [float(v) for v in parsed]
                    features_sha = hashlib.sha256(
                        canonical(features).encode()).hexdigest()
            except (ValueError, TypeError):
                features = None
        frozen = {"state": "no_features", "probability_up": None,
                  "direction": None, "weights_sha256": None,
                  "weights_updates": None, "detail": None}
        frozen_decision = None
        if features is not None:
            frozen = frozen_read(frozen_row_of(
                decision_row["asset"], int(decision_row["horizon"]),
                decision_row["resolution_source"]), features)
            if frozen["state"] in ("ok", "cold"):
                # The frozen would-be decision runs the identical
                # composition rule, skip pricing included — priced
                # only on a would-be agreement, exactly as live
                # composition prices it.
                edge = None
                if (frozen["state"] == "ok"
                        and frozen["direction"]
                        == decision_row["trigger_direction"]):
                    edge, _fee = agreement_edge(
                        probability_up=frozen["probability_up"],
                        direction=decision_row["trigger_direction"],
                        entry_price=decision_row["entry_price"],
                        asset=decision_row["asset"],
                        horizon=int(decision_row["horizon"]),
                        issued_at=decision_row["call_issued_at"])
                frozen_decision = decide(
                    learner_state=frozen["state"],
                    learner_direction=frozen["direction"],
                    trigger_direction=decision_row["trigger_direction"],
                    edge=edge)
        stamp = datetime.now(UTC)
        evidence = canonical({
            "model": MODEL, "composed_model": COMPOSED_MODEL,
            "trigger_model": decision_row["trigger_model"],
            "slug": decision_row["slug"],
            "freeze_id": freeze_id,
            "live_state": decision_row["learner_state"],
            "live_probability_up": decision_row["probability_up"],
            "live_direction": decision_row["learner_direction"],
            "live_decision": decision_row["decision"],
            "live_weights_sha256": decision_row["weights_sha256"],
            "live_weights_updates": decision_row["weights_updates"],
            "frozen_state": frozen["state"],
            "frozen_state_detail": frozen["detail"],
            "frozen_probability_up": frozen["probability_up"],
            "frozen_direction": frozen["direction"],
            "frozen_decision": frozen_decision,
            "frozen_weights_sha256": frozen["weights_sha256"],
            "frozen_weights_updates": frozen["weights_updates"],
            "features_sha256": features_sha,
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_learner_race_rows
                   (freeze_id,trigger_model,slug,condition_id,asset,
                    horizon,resolution_source,recorded_at,
                    trigger_direction,entry_price,call_issued_at,
                    live_state,live_probability_up,live_direction,
                    live_decision,live_weights_sha256,
                    live_weights_updates,frozen_state,
                    frozen_probability_up,frozen_direction,
                    frozen_decision,frozen_weights_sha256,
                    frozen_weights_updates,features_sha256,
                    evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                           ?,?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (freeze_id, decision_row["trigger_model"],
                 decision_row["slug"], decision_row["condition_id"],
                 decision_row["asset"], int(decision_row["horizon"]),
                 decision_row["resolution_source"], stamp.isoformat(),
                 decision_row["trigger_direction"],
                 decision_row["entry_price"],
                 str(decision_row["call_issued_at"])
                 if decision_row["call_issued_at"] is not None else None,
                 decision_row["learner_state"],
                 decision_row["probability_up"],
                 decision_row["learner_direction"],
                 decision_row["decision"],
                 decision_row["weights_sha256"],
                 decision_row["weights_updates"],
                 frozen["state"], frozen["probability_up"],
                 frozen["direction"], frozen_decision,
                 frozen["weights_sha256"], frozen["weights_updates"],
                 features_sha, digest, evidence),
            )
        return frozen["state"] if cur.rowcount > 0 else None

    def race_pending(self, *, limit: int = 5000) -> dict:
        # No-parallel scope, same reasoning as the trigger measurement
        # sweep (see polymarket_trigger_measurement.record_missing_reads):
        # this sweep runs inside the composed loop in the same minute
        # as the two parallel sweeps whose DSM segments exhausted
        # /dev/shm on the database host in the 2026-12-16 DiskFull
        # (53100) episode — its one recorded failure that hour was
        # collateral, its own plan sequential at probe time. The scope
        # keeps it DSM-free by construction as the tables grow (the
        # planner can flip this anti-join parallel) and covers its
        # freeze/status borrows too.
        with no_parallel_queries():
            return self._race_pending(limit=limit)

    def _race_pending(self, *, limit: int = 5000) -> dict:
        """Sweep: freeze once if needed, then pair every composed
        decision that has no race row yet. Deterministic in the
        frozen side — the frozen weights never move, so a replayed
        pairing reproduces the identical frozen output. Returns
        counts, plus the freeze block when this call took it."""
        self.initialize()
        freeze = self.freeze_once()
        result = {"recorded": 0, "by_frozen_state": {},
                  "freeze": freeze}
        if freeze.get("reason") == "no_live_weights":
            return result
        freeze_id = freeze["freeze_id"]
        with self.store.connect() as conn:
            frozen_rows = {
                (row["asset"], int(row["horizon"]),
                 row["resolution_source"]): row
                for row in conn.execute(
                    """SELECT asset,horizon,resolution_source,
                              weights_json,weights_sha256,weights_updates
                       FROM rival_poly_learner_race_freeze
                       WHERE learner_model=?""",
                    (LEARNER_MODEL,)).fetchall()
            }
            pending = conn.execute(
                """SELECT d.trigger_model AS trigger_model,
                          d.slug AS slug,
                          d.condition_id AS condition_id,
                          d.asset AS asset, d.horizon AS horizon,
                          d.resolution_source AS resolution_source,
                          d.trigger_direction AS trigger_direction,
                          d.entry_price AS entry_price,
                          d.learner_state AS learner_state,
                          d.probability_up AS probability_up,
                          d.learner_direction AS learner_direction,
                          d.weights_sha256 AS weights_sha256,
                          d.weights_updates AS weights_updates,
                          d.decision AS decision,
                          r.features_json AS features_json,
                          c.issued_at AS call_issued_at
                   FROM rival_poly_composed_decisions d
                   JOIN rival_poly_trigger_learner_reads r
                     ON r.trigger_model=d.trigger_model
                    AND r.slug=d.slug
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=d.trigger_model AND c.slug=d.slug
                   LEFT JOIN rival_poly_learner_race_rows x
                     ON x.trigger_model=d.trigger_model
                    AND x.slug=d.slug
                   WHERE d.trigger_model=? AND x.slug IS NULL
                   ORDER BY d.decided_at LIMIT ?""",
                (PROPOSER_MODEL, int(limit)),
            ).fetchall()

        def frozen_row_of(asset, horizon, resolution_source):
            return frozen_rows.get((asset, horizon, resolution_source))

        for row in pending:
            state = self._race_row(row, freeze_id, frozen_row_of)
            if state is not None:
                result["recorded"] += 1
                result["by_frozen_state"][state] = \
                    result["by_frozen_state"].get(state, 0) + 1
        return result

    # ---- the comparison read ------------------------------------------

    def summary(self, *, forward_since: datetime | None = None,
                scope: tuple | None = None) -> dict:
        """The race read. Pairs only: every figure is computed over
        race rows — one window, both sides — over the subset where
        both sides were ``ok`` AND the window has settled. Per-call
        net is the composed record's own after-fee model on the
        agreed side (payout − entry − scheduled fee); a side that
        did not agree on a window nets 0 there, so both means share
        the identical denominator of paired settled windows. Brier
        is each side's probability against the settlement, same
        windows.

        The headline block is FORWARD ONLY (fires at or after the
        freeze — see the module docstring); the same figures over
        every paired window, backlog included, ride under
        ``all_windows`` as the drift read.

        ``forward_since`` narrows the forward block further to
        pairs fired at or after that stamp — the improvement loop
        passes the last revert stamp so a reverted learner is
        re-judged only on its own post-revert decisions, never on
        the evidence that already triggered a revert. The verdict
        bar itself is untouched; only the judged window moves.

        ``scope`` (Phase 2 per-scope calibration, 2026-12-19)
        restricts every fold to one (asset, horizon) scope's rows:
        the per-scope loop judges the race scope by scope, and a
        scope's verdict never reads another scope's pairs. The
        default (None) is the pooled read, unchanged."""
        self.initialize()
        freeze = self.freeze_status()
        frozen_at = None
        if freeze is not None:
            try:
                parsed = datetime.fromisoformat(freeze["frozen_at"])
                if parsed.tzinfo is not None:
                    frozen_at = parsed
            except (TypeError, ValueError):
                frozen_at = None
        by_frozen_state = {state: 0 for state in FROZEN_STATES}
        total = 0

        def _new_fold():
            return {"n": 0, "settled": 0,
                    "live_brier": 0.0, "frozen_brier": 0.0,
                    "abs_dp": 0.0, "same_decision": 0,
                    "live_net": 0.0, "frozen_net": 0.0,
                    "live_agrees": 0, "frozen_agrees": 0,
                    "live_agree_net": 0.0, "frozen_agree_net": 0.0}

        def _fold_add(fold, row):
            fold["n"] += 1
            outcome = row["outcome"]
            if outcome not in ("UP", "DOWN"):
                return
            fold["settled"] += 1
            y = 1.0 if outcome == "UP" else 0.0
            live_p = float(row["live_probability_up"])
            frozen_p = float(row["frozen_probability_up"])
            fold["live_brier"] += (live_p - y) ** 2
            fold["frozen_brier"] += (frozen_p - y) ** 2
            fold["abs_dp"] += abs(live_p - frozen_p)
            if row["live_decision"] == row["frozen_decision"]:
                fold["same_decision"] += 1
            issued = datetime.fromisoformat(str(row["call_issued_at"]))
            rate = polymarket_scheduled_fee_rate(
                asset=row["asset"], horizon=int(row["horizon"]),
                issued_at=issued)
            entry = float(row["entry_price"])
            agree_net = (1.0 if outcome == row["trigger_direction"]
                         else 0.0) - entry - polymarket_fee(entry, rate)
            if row["live_decision"] == "agree":
                fold["live_net"] += agree_net
                fold["live_agree_net"] += agree_net
                fold["live_agrees"] += 1
            if row["frozen_decision"] == "agree":
                fold["frozen_net"] += agree_net
                fold["frozen_agree_net"] += agree_net
                fold["frozen_agrees"] += 1

        def _block(fold):
            settled = fold["settled"]
            return {
                "paired_ok_rows": fold["n"],
                "paired_ok_settled": settled,
                "paired_ok_pending": fold["n"] - settled,
                "live_brier": (fold["live_brier"] / settled
                               if settled else None),
                "frozen_brier": (fold["frozen_brier"] / settled
                                 if settled else None),
                "mean_abs_probability_gap": (fold["abs_dp"] / settled
                                             if settled else None),
                "decision_agreement_rate": (
                    fold["same_decision"] / settled if settled else None),
                "live_mean_net_cents_per_paired_window": (
                    fold["live_net"] / settled * 100 if settled else None),
                "frozen_mean_net_cents_per_paired_window": (
                    fold["frozen_net"] / settled * 100
                    if settled else None),
                "live_agrees": fold["live_agrees"],
                "frozen_agrees": fold["frozen_agrees"],
                "live_mean_net_cents_per_agree": (
                    fold["live_agree_net"] / fold["live_agrees"] * 100
                    if fold["live_agrees"] else None),
                "frozen_mean_net_cents_per_agree": (
                    fold["frozen_agree_net"] / fold["frozen_agrees"] * 100
                    if fold["frozen_agrees"] else None),
            }

        all_fold = _new_fold()
        forward_fold = _new_fold()
        with self.store.connect() as conn:
            cursor = conn.execute(
                """SELECT x.live_state, x.frozen_state,
                          x.live_probability_up, x.frozen_probability_up,
                          x.live_decision, x.frozen_decision,
                          x.trigger_direction, x.entry_price,
                          x.asset, x.horizon, x.call_issued_at,
                          o.direction AS outcome
                   FROM rival_poly_learner_race_rows x
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=x.slug AND o.condition_id=x.condition_id""")
            while True:
                chunk = cursor.fetchmany(SUMMARY_FETCH_CHUNK)
                if not chunk:
                    break
                for row in chunk:
                    if scope is not None and (
                            row["asset"] != scope[0]
                            or int(row["horizon"]) != int(scope[1])):
                        continue
                    total += 1
                    by_frozen_state[row["frozen_state"]] = \
                        by_frozen_state.get(row["frozen_state"], 0) + 1
                    if (row["live_state"] != "ok"
                            or row["frozen_state"] != "ok"):
                        continue
                    _fold_add(all_fold, row)
                    if frozen_at is not None \
                            and row["call_issued_at"] is not None:
                        try:
                            fired = datetime.fromisoformat(
                                str(row["call_issued_at"]))
                        except (TypeError, ValueError):
                            fired = None
                        if fired is not None and fired >= frozen_at \
                                and (forward_since is None
                                     or fired >= forward_since):
                            _fold_add(forward_fold, row)
        return {
            "model": MODEL,
            "learner_model": LEARNER_MODEL,
            "composed_model": COMPOSED_MODEL,
            "freeze": freeze,
            "forward_since": (forward_since.isoformat()
                              if forward_since is not None else None),
            "scope": ({"asset": scope[0], "horizon": int(scope[1])}
                      if scope is not None else None),
            "rows": total,
            "by_frozen_state": by_frozen_state,
            **_block(forward_fold),
            "all_windows": _block(all_fold),
            "promoted": False,
        }
