"""Per-scope calibration for the composed engine (Phase 2 of the
per-slot tournament rebuild, 2026-12-19).

The pooled calibration layer (``polymarket_calibration``) and its
self-improvement loop (``polymarket_improvement``, PRs
#1029/#1030/#1031) judged calibration ONCE for the whole engine:
one pooled isotonic fit, one pooled prospective evaluator, one
pooled promote/demote record, and a learner-race revert that reset
every scope's weights on one scope's decay. The registration for
the per-slot tournament (``SPEC.md`` in
``rival-per-slot-tournament-20261218``) names that pooling as the
defect: it hides which of the 12 scopes (BTC/ETH/SOL/XRP x
5m/15m/60m, Polymarket) a calibration earns in and which it drags
in.

This module is the same machinery judged PER SCOPE, and nothing
else changes:

- The fit is isotonic (the pooled layer's own ``fit_isotonic``),
  fitted ONLY from that scope's unified tournament rows
  (``rival_poly_tournament_rows``, the incumbent's fired rows in
  that scope, settled) — never from pooled data, and a scope with
  no rows of its own gets the identity mapping, never another
  scope's fit.
- One shadow row per composed decision is written per scope,
  carrying the raw probability and its scope-calibrated
  counterpart, scored prospectively with the pooled layer's
  per-row-fit split (a row is prospective to the fit that
  calibrated IT, not to the latest fit).
- The prospective evaluator per scope imports the pooled loop's
  own bar functions and floor constants UNCHANGED
  (``bar_passes``, ``has_decayed``, ``race_verdict``,
  ``MIN_PROSPECTIVE_SETTLED = 150``, ``STATE_FRESHNESS = 48h``):
  the same bar, judged per scope. Calibrated beats raw AND
  beats-or-matches the market on probability Brier, over at least
  150 prospective settled agrees IN THAT SCOPE.
- Auto-promote / auto-demote per scope: a scope whose calibration
  passes prices its agreements on its calibrated probability; a
  scope whose calibration fails or decays keeps that scope's raw
  probabilities, while other scopes keep theirs. Every transition
  is logged per scope (scope, subject, from-state, to-state,
  evidence, timestamp).
- The learner race is judged per scope (the race summary's fold
  restricted to that scope's rows), and the PR #1031 revert wire
  operates per scope: a decaying scope reverts ONLY that scope's
  weight rows to the freeze (backup, hash verification, and
  post-write verification all scoped the same way); other scopes'
  weights are untouched.

Challengers stay shadow only — nothing here lets a challenger
call, veto, or alter a live decision. This module changes only
HOW the incumbent's calibration is judged and applied. The pooled
loop's class stays intact as the record of the pooled era; its
pure bar functions are the shared bar. The bot's composed sweep
evaluates THIS loop, and the composed engine's consult point
reads THIS loop's per-scope promotion records.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime

from parlay_bot.perpetuals.polymarket_calibration import (
    brier,
    calibrate_up,
    fit_isotonic,
    side_probability,
)
from parlay_bot.perpetuals.polymarket_improvement import (
    MIN_PROSPECTIVE_SETTLED,
    STATE_FRESHNESS,
    bar_passes,
    has_decayed,
    race_verdict,
)
from parlay_bot.perpetuals.polymarket_tournament import (
    INCUMBENT_ENGINE_ID,
    SCOPES,
    scope_key,
)

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-composed-scope-calibration-v1"

CALIBRATION_SUBJECT = "calibration"
RACE_SUBJECT = "learner_race"

# Refit cadence per scope, mirroring the pooled layer's: the
# graded history moves on settlement cadence, not decision
# cadence.
REFIT_SECONDS = 3600.0


def parse_scope_key(key: str) -> tuple[str, int]:
    """``BTC:15`` -> (``BTC``, 15). The one scope-key shape, from
    the tournament module."""
    asset, _, horizon = str(key).partition(":")
    return asset, int(horizon)


class ScopeCalibrationShadowRecorder:
    """Per-scope shadow ledger: one fit artifact and one shadow
    row per (scope, decision), each scope fitted and scored only
    from its own rows. Writes are additive inserts on this
    module's own tables; a failure here never reaches the
    decision path (the caller guards, and every method that can
    fail on data grounds fails soft to the identity mapping)."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        self._fits: dict[str, dict] = {}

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
                        rival_poly_scope_calibration_fits (
                        id {auto_id},
                        scope_key TEXT NOT NULL,
                        model TEXT NOT NULL,
                        fitted_at TEXT NOT NULL,
                        trained_through TEXT,
                        n INTEGER NOT NULL,
                        mapping_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_scope_calibration_shadow (
                        id {auto_id},
                        scope_key TEXT NOT NULL,
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        decided_at TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        trigger_direction TEXT NOT NULL,
                        raw_probability_up DOUBLE PRECISION,
                        calibrated_probability_up DOUBLE PRECISION,
                        raw_side_probability DOUBLE PRECISION,
                        calibrated_side_probability DOUBLE PRECISION,
                        fit_id INTEGER,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_scope_cal_shadow_scope
                        ON rival_poly_scope_calibration_shadow(scope_key);
                """)
            self._initialized = True

    # ---- fitting (per scope, from that scope's rows only) ---------

    def _graded_pairs(self, key: str):
        """Settled fired incumbent rows IN THIS SCOPE ONLY, as
        (side_probability, won, decided_at): the unified
        tournament rows are the per-scope graded history — the
        same rows Phase 1 reconciled exactly against the composed
        ledger. No other scope's row can enter this fit."""
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT probability_up, direction, decided_at,
                          outcome
                   FROM rival_poly_tournament_rows
                   WHERE engine_id=? AND scope_key=?
                     AND state='fired'
                     AND probability_up IS NOT NULL
                     AND outcome IN ('UP','DOWN')
                     AND direction IN ('UP','DOWN')""",
                (INCUMBENT_ENGINE_ID, key),
            ).fetchall()
        pairs, stamps = [], []
        for row in rows:
            side = side_probability(
                row["probability_up"], row["direction"])
            if side is None:
                continue
            pairs.append((side, row["outcome"] == row["direction"]))
            stamps.append(str(row["decided_at"]))
        return pairs, (max(stamps) if stamps else None)

    def ensure_mapping(self, key: str, *, force: bool = False) -> dict:
        """This scope's current mapping, refitted from this
        scope's graded rows at most every ``REFIT_SECONDS``. Each
        genuine fit is persisted as a per-scope artifact row so
        every shadow row's fit_id names the exact mapping that
        produced it."""
        now = time.monotonic()
        cached = self._fits.get(key)
        if (not force and cached is not None
                and now - cached["_fit_monotonic"] < REFIT_SECONDS):
            return cached["mapping"]
        self.initialize()
        pairs, trained_through = self._graded_pairs(key)
        mapping = dict(fit_isotonic(pairs))
        mapping["fitted_at"] = datetime.now(UTC).isoformat()
        mapping["trained_through"] = trained_through
        with self._lock, self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_poly_scope_calibration_fits
                   (scope_key, model, fitted_at, trained_through, n,
                    mapping_json)
                   VALUES (?,?,?,?,?,?) RETURNING id""",
                (key, MODEL, mapping["fitted_at"], trained_through,
                 int(mapping["n"]), json.dumps(mapping)),
            ).fetchone()
            fit_id = row["id"]
        self._fits[key] = {
            "mapping": mapping, "fit_id": fit_id,
            "_fit_monotonic": now}
        _LOG.info(
            "RivaL scope calibration fit scope=%s kind=%s n=%s "
            "blocks=%d train raw brier=%s calibrated brier=%s",
            key, mapping["kind"], mapping["n"],
            len(mapping["blocks"]), mapping.get("train_raw_brier"),
            mapping.get("train_calibrated_brier"))
        return mapping

    def latest_fit(self, key: str) -> tuple[int | None, dict | None]:
        """The newest persisted fit IN THIS SCOPE (id, mapping) —
        the mapping a promotion in this scope pins."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT id, mapping_json
                   FROM rival_poly_scope_calibration_fits
                   WHERE scope_key=?
                   ORDER BY id DESC LIMIT 1""",
                (key,),
            ).fetchone()
        if row is None:
            return None, None
        try:
            return row["id"], json.loads(row["mapping_json"])
        except (TypeError, ValueError):
            return row["id"], None

    # ---- recording --------------------------------------------------

    def record(self, *, key: str, trigger_model: str, slug: str,
               decision: str, decided_at: str,
               trigger_direction: str, probability_up) -> bool:
        """Write the one per-scope shadow row for a composed
        decision. The calibrated value comes from THIS scope's
        fit. Returns True when a row was written; exactly-once,
        keyed like the decisions ledger."""
        self.initialize()
        mapping = self.ensure_mapping(key)
        fit_id = self._fits[key]["fit_id"]
        calibrated_up = calibrate_up(
            mapping, probability_up, trigger_direction)
        raw_side = side_probability(probability_up, trigger_direction)
        cal_side = side_probability(calibrated_up, trigger_direction) \
            if calibrated_up is not None else None
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_scope_calibration_shadow
                   (scope_key,trigger_model,slug,decision,decided_at,
                    recorded_at,trigger_direction,raw_probability_up,
                    calibrated_probability_up,raw_side_probability,
                    calibrated_side_probability,fit_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (key, trigger_model, slug, decision, str(decided_at),
                 datetime.now(UTC).isoformat(), trigger_direction,
                 probability_up, calibrated_up, raw_side, cal_side,
                 fit_id),
            )
        return cur.rowcount > 0

    # ---- scoring ------------------------------------------------------

    def shadow_summary(self, key: str) -> dict:
        """Raw vs calibrated on THIS SCOPE's settled shadow rows,
        with the per-row-fit prospective split (the pooled layer's
        reading, per scope): a row is prospective only when it was
        decided after ITS OWN fit's training window closed."""
        self.initialize()
        mapping = self.ensure_mapping(key)
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.decision AS decision,
                          s.decided_at AS decided_at,
                          s.raw_probability_up AS raw_up,
                          s.calibrated_probability_up AS cal_up,
                          f.trained_through AS fit_trained_through,
                          o.direction AS outcome,
                          c.market_baseline AS market_baseline
                   FROM rival_poly_scope_calibration_shadow s
                   LEFT JOIN rival_poly_scope_calibration_fits f
                     ON f.id=s.fit_id
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=s.trigger_model AND c.slug=s.slug
                   WHERE s.scope_key=?""",
                (key,),
            ).fetchall()

        def _score(selected):
            settled = [r for r in selected
                       if r["outcome"] in ("UP", "DOWN")]
            return {
                "settled": len(settled),
                "raw_brier": brier(
                    (r["raw_up"], r["outcome"] == "UP")
                    for r in settled),
                "calibrated_brier": brier(
                    (r["cal_up"], r["outcome"] == "UP")
                    for r in settled),
                "market_brier": brier(
                    (r["market_baseline"], r["outcome"] == "UP")
                    for r in settled
                    if r["market_baseline"] is not None),
            }

        agrees = [r for r in rows if r["decision"] == "agree"]
        prospective = [
            r for r in agrees
            if r["fit_trained_through"] is not None
            and str(r["decided_at"]) > str(r["fit_trained_through"])]
        return {
            "model": MODEL,
            "scope": key,
            "shadow_rows": len(rows),
            "fit": {
                "kind": mapping["kind"], "n": mapping["n"],
                "blocks": len(mapping["blocks"]),
                "fitted_at": mapping.get("fitted_at"),
                "trained_through": mapping.get("trained_through"),
                "train_raw_brier": mapping.get("train_raw_brier"),
                "train_calibrated_brier":
                    mapping.get("train_calibrated_brier"),
            },
            "all_settled_agrees": _score(agrees),
            "prospective_settled_agrees": _score(prospective),
            "promoted": False,
        }

    def post_promotion_scores(self, key: str, promoted_at: str) -> dict:
        """Raw vs calibrated Brier on THIS SCOPE's settled shadow
        agrees decided AFTER the promotion stamp — the per-scope
        demotion read, fit-agnostic like the pooled loop's."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.raw_probability_up AS raw_up,
                          s.calibrated_probability_up AS cal_up,
                          o.direction AS outcome,
                          c.market_baseline AS market_baseline
                   FROM rival_poly_scope_calibration_shadow s
                   JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=s.trigger_model AND c.slug=s.slug
                   WHERE s.scope_key=? AND s.decision='agree'
                     AND s.decided_at>?
                     AND o.direction IN ('UP','DOWN')""",
                (key, str(promoted_at)),
            ).fetchall()
        return {
            "settled": len(rows),
            "raw_brier": brier(
                (r["raw_up"], r["outcome"] == "UP") for r in rows),
            "calibrated_brier": brier(
                (r["cal_up"], r["outcome"] == "UP") for r in rows),
            "market_brier": brier(
                (r["market_baseline"], r["outcome"] == "UP")
                for r in rows if r["market_baseline"] is not None),
        }


class ScopeImprovementLoop:
    """Per-scope improvement state: one state row per (scope,
    subject), one append-only log row per status change IN A
    SCOPE. All reads fail safe per scope: no row, a demoted row,
    or a stale row in a scope means that scope prices on the raw
    probability — other scopes are unaffected."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        self._shadow = ScopeCalibrationShadowRecorder(store)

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
                        rival_poly_scope_improvement_state (
                        scope_key TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        PRIMARY KEY(scope_key, subject)
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_scope_improvement_log (
                        id {auto_id},
                        scope_key TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        from_status TEXT,
                        to_status TEXT NOT NULL,
                        at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL
                    );
                """)
            self._initialized = True

    # ---- state reads ---------------------------------------------------

    def state(self, key: str, subject: str) -> dict | None:
        """The (scope, subject) latest state row, or None."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT status, updated_at, evidence_json
                   FROM rival_poly_scope_improvement_state
                   WHERE scope_key=? AND subject=?""",
                (key, subject),
            ).fetchone()
        if row is None:
            return None
        try:
            evidence = json.loads(row["evidence_json"])
        except (TypeError, ValueError):
            evidence = {}
        return {"scope": key, "subject": subject,
                "status": row["status"],
                "updated_at": row["updated_at"], "evidence": evidence}

    def calibration_promotion(self, key: str, *,
                                now: datetime | None = None
                                ) -> dict | None:
        """THIS SCOPE's standing calibration promotion record, or
        None: status ``promoted`` and fresh within
        ``STATE_FRESHNESS`` — a stale or demoted record in this
        scope fails safe to this scope's raw probability and says
        nothing about any other scope."""
        record = self.state(key, CALIBRATION_SUBJECT)
        if record is None or record["status"] != "promoted":
            return None
        try:
            updated = datetime.fromisoformat(str(record["updated_at"]))
        except (TypeError, ValueError):
            return None
        current = now or datetime.now(UTC)
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if current - updated > STATE_FRESHNESS:
            return None
        if not (record["evidence"].get("mapping") or {}).get("blocks"):
            return None
        return record

    # ---- state writes --------------------------------------------------

    def _upsert_state(self, key: str, subject: str, status: str,
                      evidence: dict, *, now: datetime) -> bool:
        """Write the (scope, subject) latest state; append a
        per-scope log row when the status CHANGED in this scope.
        Returns True on a transition."""
        self.initialize()
        stamp = now.isoformat()
        payload = json.dumps(evidence)
        with self._lock, self.store.connect() as conn:
            row = conn.execute(
                """SELECT status FROM
                       rival_poly_scope_improvement_state
                   WHERE scope_key=? AND subject=?""",
                (key, subject),
            ).fetchone()
            previous = row["status"] if row is not None else None
            conn.execute(
                """INSERT INTO rival_poly_scope_improvement_state
                   (scope_key,subject,status,updated_at,evidence_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(scope_key,subject) DO UPDATE SET
                       status=excluded.status,
                       updated_at=excluded.updated_at,
                       evidence_json=excluded.evidence_json""",
                (key, subject, status, stamp, payload),
            )
            if previous != status:
                conn.execute(
                    """INSERT INTO rival_poly_scope_improvement_log
                       (scope_key,subject,from_status,to_status,at,
                        evidence_json)
                       VALUES (?,?,?,?,?,?)""",
                    (key, subject, previous, status, stamp, payload),
                )
        if previous != status:
            _LOG.warning(
                "RivaL scope improvement %s %s: %s -> %s",
                key, subject, previous, status)
        return previous != status

    def _append_log(self, key: str, subject: str,
                    from_status: str | None, to_status: str,
                    evidence: dict, *, now: datetime):
        """Append one event row to THIS SCOPE's transitions log
        without touching its state row (the revert wire's events)."""
        self.initialize()
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_scope_improvement_log
                   (scope_key,subject,from_status,to_status,at,
                    evidence_json)
                   VALUES (?,?,?,?,?,?)""",
                (key, subject, from_status, to_status,
                 now.isoformat(), json.dumps(evidence)),
            )
        _LOG.warning(
            "RivaL scope improvement %s %s: %s -> %s",
            key, subject, from_status, to_status)

    # ---- evaluation ------------------------------------------------------

    def evaluate_once(self, *, now: datetime | None = None) -> dict:
        """One evaluation pass over EVERY scope and both subjects.
        Each scope is judged on its own rows only; a scope whose
        evidence cannot be read keeps its last state (a stale
        state then fails safe at that scope's consult)."""
        self.initialize()
        stamp = now or datetime.now(UTC)
        result = {}
        for asset, horizon in SCOPES:
            key = scope_key(asset, horizon)
            result[key] = {
                CALIBRATION_SUBJECT: self._evaluate_calibration(
                    key, stamp),
                RACE_SUBJECT: self._evaluate_race(key, stamp),
            }
        return result

    def _evaluate_calibration(self, key: str, stamp: datetime) -> dict:
        current = self.state(key, CALIBRATION_SUBJECT)
        status = current["status"] if current else "pending"
        evidence = dict(current["evidence"]) if current else {}
        try:
            shadow = self._shadow.shadow_summary(key)
        except Exception:  # noqa: BLE001 - unreadable evidence holds state
            _LOG.exception(
                "RivaL scope improvement evaluation: scope=%s "
                "calibration shadow summary unreadable; state held",
                key)
            return {"status": status, "held": True}
        prospective = shadow["prospective_settled_agrees"]
        evidence["prospective"] = prospective
        evidence["fit"] = shadow["fit"]
        if status == "promoted":
            promoted_at = evidence.get("promoted_at")
            post = self._shadow.post_promotion_scores(key, promoted_at) \
                if promoted_at else {"settled": 0}
            evidence["post_promotion"] = post
            if has_decayed(
                    settled=post["settled"],
                    raw_brier=post["raw_brier"],
                    calibrated_brier=post["calibrated_brier"],
                    market_brier=post["market_brier"]):
                evidence["demoted_at"] = stamp.isoformat()
                evidence["demotion"] = post
                self._upsert_state(
                    key, CALIBRATION_SUBJECT, "demoted", evidence,
                    now=stamp)
                return {"status": "demoted", "post_promotion": post}
            self._upsert_state(
                key, CALIBRATION_SUBJECT, "promoted", evidence,
                now=stamp)
            return {"status": "promoted", "post_promotion": post}
        if bar_passes(
                settled=prospective["settled"],
                raw_brier=prospective["raw_brier"],
                calibrated_brier=prospective["calibrated_brier"],
                market_brier=prospective["market_brier"]):
            fit_id, mapping = self._shadow.latest_fit(key)
            if mapping and mapping.get("blocks"):
                evidence["promoted_at"] = stamp.isoformat()
                evidence["fit_id"] = fit_id
                evidence["mapping"] = mapping
                self._upsert_state(
                    key, CALIBRATION_SUBJECT, "promoted", evidence,
                    now=stamp)
                return {"status": "promoted",
                        "prospective": prospective}
        self._upsert_state(
            key, CALIBRATION_SUBJECT, "pending", evidence, now=stamp)
        return {"status": "pending", "prospective": prospective}

    def _evaluate_race(self, key: str, stamp: datetime) -> dict:
        from parlay_bot.perpetuals.polymarket_improvement import (
            ImprovementLoop,
        )
        from parlay_bot.perpetuals.polymarket_learner_race import (
            LearnerRaceRecorder,
        )
        asset, horizon = parse_scope_key(key)
        current = self.state(key, RACE_SUBJECT)
        prev_evidence = current["evidence"] if current else {}
        prev_revert = prev_evidence.get("revert") or {}
        window_start = prev_revert.get("at")
        forward_since = None
        if window_start:
            try:
                parsed = datetime.fromisoformat(str(window_start))
                forward_since = (parsed if parsed.tzinfo is not None
                                 else parsed.replace(tzinfo=UTC))
            except (TypeError, ValueError):
                forward_since = None
                window_start = None
        try:
            race = LearnerRaceRecorder(self.store).summary(
                forward_since=forward_since, scope=(asset, horizon))
        except Exception:  # noqa: BLE001 - unreadable evidence holds state
            _LOG.exception(
                "RivaL scope improvement evaluation: scope=%s "
                "learner race summary unreadable; state held", key)
            return {"status": current["status"] if current else "pending",
                    "held": True}
        verdict = race_verdict(
            settled=race["paired_ok_settled"],
            live_brier=race["live_brier"],
            frozen_brier=race["frozen_brier"],
            live_net_cents=race[
                "live_mean_net_cents_per_paired_window"],
            frozen_net_cents=race[
                "frozen_mean_net_cents_per_paired_window"])
        evidence = {
            "forward": {
                "paired_ok_settled": race["paired_ok_settled"],
                "live_brier": race["live_brier"],
                "frozen_brier": race["frozen_brier"],
                "live_mean_net_cents_per_paired_window": race[
                    "live_mean_net_cents_per_paired_window"],
                "frozen_mean_net_cents_per_paired_window": race[
                    "frozen_mean_net_cents_per_paired_window"],
            },
            "freeze": race["freeze"],
            "judgment_window_start": window_start,
        }
        if prev_revert:
            evidence["revert"] = prev_revert
        result = {"status": verdict, "forward": evidence["forward"]}
        if verdict == "learning_decaying":
            result["revert"] = self._maybe_revert(
                key, stamp, evidence, prev_revert=prev_revert,
                window_start=window_start,
                settled=race["paired_ok_settled"],
                pooled_loop=ImprovementLoop(self.store))
        self._upsert_state(key, RACE_SUBJECT, verdict, evidence,
                           now=stamp)
        revert = result.get("revert") or {}
        if revert.get("fired"):
            self._append_log(
                key, RACE_SUBJECT, verdict, "reverted_to_freeze",
                {"revert": revert["record"]}, now=stamp)
        elif revert.get("attempted"):
            self._append_log(
                key, RACE_SUBJECT, verdict, "revert_failed",
                {"revert": revert}, now=stamp)
        return result

    def _maybe_revert(self, key: str, stamp: datetime, evidence: dict,
                      *, prev_revert: dict, window_start: str | None,
                      settled, pooled_loop) -> dict:
        """The per-scope revert hook on a decaying verdict IN THIS
        SCOPE: the pooled wire's action, restricted to this scope's
        weight rows (its ``scope`` parameter) — backup, hash
        verification, write, and post-write verification all cover
        only this scope, and the other eleven scopes' weights are
        untouched. Same no-repeat guard as the pooled wire, kept
        per scope."""
        if prev_revert.get("judged_settled") == settled \
                and prev_revert.get("judgment_window_start") \
                == window_start \
                and prev_revert.get("at"):
            return {"fired": False, "attempted": False,
                    "reason": "already_reverted_on_this_evidence"}
        asset, horizon = parse_scope_key(key)
        try:
            outcome = pooled_loop.revert_live_weights_to_freeze(
                stamp, scope=(asset, horizon))
        except Exception as exc:  # noqa: BLE001 - fail closed, log it
            _LOG.exception(
                "RivaL scope improvement evaluation: scope=%s "
                "learner revert failed", key)
            outcome = {"fired": False,
                       "reason": f"revert_error:{exc}"}
        if not outcome.get("fired"):
            failed = {"at": stamp.isoformat(), **outcome}
            evidence["revert_failed"] = failed
            return {"fired": False, "attempted": True, **outcome}
        record = {
            "at": stamp.isoformat(),
            "backup_id": outcome["backup_id"],
            "freeze_id": outcome["freeze_id"],
            "judged_settled": settled,
            "judgment_window_start": window_start,
            "scopes": outcome["scopes"],
            "untouched_live_scopes": outcome["untouched_live_scopes"],
        }
        evidence["revert"] = record
        evidence.pop("revert_failed", None)
        return {"fired": True, "attempted": True, "record": record}

    # ---- the read ---------------------------------------------------------

    def summary(self) -> dict:
        """Every scope's standing states, for the composed summary.
        ``calibration_promoted`` at the top level is True only when
        at least one scope holds a fresh promotion; the per-scope
        detail is the record — nothing here pools evidence."""
        scopes = {}
        any_promoted = False
        for asset, horizon in SCOPES:
            key = scope_key(asset, horizon)
            promoted = self.calibration_promotion(key) is not None
            any_promoted = any_promoted or promoted
            scopes[key] = {
                "calibration": self.state(key, CALIBRATION_SUBJECT),
                "learner_race": self.state(key, RACE_SUBJECT),
                "calibration_promoted": promoted,
            }
        return {
            "scopes": scopes,
            "calibration_promoted": any_promoted,
            "promotion_bar": (
                "per scope: calibrated Brier beats raw Brier AND "
                "beats-or-matches the market Brier on at least "
                f"{MIN_PROSPECTIVE_SETTLED} prospective settled "
                "agrees IN THAT SCOPE; demotion is the mirror read "
                "on that scope's post-promotion settled agrees"),
        }
