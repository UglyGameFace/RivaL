"""Self-improvement loop for the composed engine (2026-12-16).

Owner policy (2026-11-30/12-01, restated 2026-12-16: "self
improving is what I need"): promotion is AUTOMATIC when a
challenger passes the existing gate — no per-promotion approval —
and promotions and demotions are logged and reported after the
fact. This module is the machinery under that policy for the
composed engine. It changes no gate threshold or floor.

Before this module the loop was open at three links:

- The calibration shadow layer recorded prospective rows
  continuously, but its prospective evaluation
  (``shadow_summary``) was computed only when a human called it —
  no live loop ever judged the bar.
- Nothing promoted: the calibration layer's own docstring said it
  "promotes nothing," and no consult point in the decision path
  read a calibrated value, so even a passing bar changed nothing.
- Nothing demoted: a promoted calibration that decayed had no
  automatic way back to raw.

The loop as wired here, following the perpetuals promotion pattern
(``promotion.py``: the latest promotion row governs, a stale or
failed evaluation fails safe to the incumbent):

- ``evaluate_once`` runs on the bot's composed sweep (off the event
  loop, guarded, throttled) and judges the calibration layer on
  its PROSPECTIVE settled agrees — the split
  ``shadow_summary`` already reports. The bar is the one the
  calibration layer stated: calibrated Brier beats raw Brier AND
  beats-or-matches the market Brier, over at least
  ``MIN_PROSPECTIVE_SETTLED`` prospective settled agrees (the
  house 150 floor the gate's settled leg already uses).
- On a pass it writes a promotion record: status, the prospective
  evidence, and the exact fit mapping that passed (pinned from
  the fits table, so the consult applies the mapping that earned
  promotion — later refits keep racing in shadow and can earn a
  re-promotion, they never silently swap in).
- The consult point is the composed engine's agreement pricing:
  while a fresh promotion record stands, ``agreement_edge`` is
  priced on the calibrated probability instead of the raw one.
  The decision ledger still stores the RAW probability and the
  read's direction — direction, veto semantics, and grading are
  untouched; only the skip rule's pricing input changes, and the
  decision's evidence names the probability it was priced on.
  No record, a demoted record, or a record whose evaluation has
  gone stale (no fresh evaluation within ``STATE_FRESHNESS``)
  fails safe to the raw probability — byte-identical to the
  pre-loop behaviour.
- Demotion is symmetric: while promoted, the evaluator scores the
  shadow rows decided AFTER promotion (each row's own recorded
  raw vs calibrated values, so the read is fit-agnostic). Once at
  least ``MIN_PROSPECTIVE_SETTLED`` of those have settled, a
  calibrated Brier that no longer beats raw — or no longer
  beats-or-matches the market — demotes the record, and the
  consult falls back to raw on the next decision.
- The learner race is judged by the same evaluator and recorded
  as a verdict state (``learning_confirmed`` / ``learning_decaying``
  / ``mixed`` / ``pending``) on its forward pairs. The live learner
  already IS the decision learner, so its verdict is evidence, not
  a consult: there is no promoted artifact to swap in or out. The
  verdict is what the Dec 22 read and the owner see.

- The revert wire (owner order 2026-12-16: "build the automatic
  revert wire for the learner race" — his explicit authorization
  for the production-model-data write): when the race verdict is
  ``learning_decaying`` under the SAME bar and floor the verdict
  has always used, the evaluator automatically reverts the live
  learner's weights (``rival_poly_fullctx_weights``) to the race
  freeze as their new starting point. Learning continues from
  there — a revert resets to the freeze, it does not freeze
  learning. Safety, by construction: the current live weights are
  snapshotted to an append-only backup table BEFORE any revert
  (restorable, never overwritten or deleted); every freeze row is
  hash-verified before use and an unverifiable freeze fails
  closed (no revert, the failure is logged, live weights
  untouched); a revert cannot repeat on the same evidence — after
  a revert the race is re-judged only on pairs fired after the
  revert (``forward_since``), so the judged window restarts empty
  and must re-earn a verdict over the same floor. Every revert
  and every failed revert appends to the same transitions log as
  the calibration promotion/demotion — the after-the-fact report
  the owner's policy requires.

Every evaluation upserts the subject's state row (so freshness is
real), and every status CHANGE appends to the transitions log —
that log is the after-the-fact report the owner's policy requires.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)

_LOG = logging.getLogger(__name__)

CALIBRATION_SUBJECT = "calibration"
RACE_SUBJECT = "learner_race"

# The house settled floor: the same 150 the composed gate's
# settled leg and the presentation window already use. A bar or a
# decay verdict on fewer prospective rows is noise.
MIN_PROSPECTIVE_SETTLED = 150

# Perpetuals promotion freshness: a state whose last evaluation is
# older than this no longer governs any consult — fail safe to the
# incumbent (raw probability).
STATE_FRESHNESS = timedelta(hours=48)


def bar_passes(*, settled, raw_brier, calibrated_brier,
               market_brier) -> bool:
    """The calibration promotion bar, as stated by the calibration
    layer itself: over a meaningful prospective sample, calibrated
    Brier beats raw Brier AND closes on the market — judged here
    as beats-or-matches the market Brier, the same comparison the
    gate's calibration leg makes. Any unreadable input fails."""
    if settled is None or int(settled) < MIN_PROSPECTIVE_SETTLED:
        return False
    if raw_brier is None or calibrated_brier is None \
            or market_brier is None:
        return False
    return float(calibrated_brier) < float(raw_brier) \
        and float(calibrated_brier) <= float(market_brier)


def has_decayed(*, settled, raw_brier, calibrated_brier,
                market_brier) -> bool:
    """The demotion read on post-promotion rows: the mirror of the
    bar. Below the sample floor there is no decay verdict — the
    promoted record stands until the evidence can judge it."""
    if settled is None or int(settled) < MIN_PROSPECTIVE_SETTLED:
        return False
    if raw_brier is None or calibrated_brier is None:
        return False
    if float(calibrated_brier) >= float(raw_brier):
        return True
    return market_brier is not None \
        and float(calibrated_brier) > float(market_brier)


def race_verdict(*, settled, live_brier, frozen_brier,
                 live_net_cents, frozen_net_cents) -> str:
    """The learner-race forward verdict: learning is confirmed
    only when the live (still-updating) learner beats its frozen
    copy on BOTH probability accuracy and after-fee net over the
    sample floor; decaying is the mirror; anything else is mixed,
    and below the floor it is still pending."""
    if settled is None or int(settled) < MIN_PROSPECTIVE_SETTLED:
        return "pending"
    if None in (live_brier, frozen_brier, live_net_cents,
                frozen_net_cents):
        return "pending"
    if float(live_brier) < float(frozen_brier) \
            and float(live_net_cents) >= float(frozen_net_cents):
        return "learning_confirmed"
    if float(frozen_brier) < float(live_brier) \
            and float(frozen_net_cents) > float(live_net_cents):
        return "learning_decaying"
    return "mixed"


class ImprovementLoop:
    """The composed engine's improvement state: one state row per
    subject (latest evaluation governs), one append-only log row
    per status change. All reads fail safe: no row, a demoted row,
    or a stale row means the incumbent behaviour (raw probability).
    """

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
                        rival_poly_composed_improvement_state (
                        subject TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_composed_improvement_log (
                        id {auto_id},
                        subject TEXT NOT NULL,
                        from_status TEXT,
                        to_status TEXT NOT NULL,
                        at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_fullctx_weight_backups (
                        id {auto_id},
                        backup_id TEXT NOT NULL,
                        backed_up_at TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        freeze_id TEXT,
                        asset TEXT NOT NULL,
                        horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        learner_model TEXT NOT NULL,
                        weights_json TEXT NOT NULL,
                        weights_sha256 TEXT NOT NULL,
                        weights_updates INTEGER NOT NULL,
                        trained_at TEXT NOT NULL
                    );
                """)
            self._initialized = True

    # ---- state reads ---------------------------------------------------

    def state(self, subject: str) -> dict | None:
        """The subject's latest state row, or None. Read-only in
        spirit but the tables are created on first use, like every
        other recorder in this package."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT status, updated_at, evidence_json
                   FROM rival_poly_composed_improvement_state
                   WHERE subject=?""",
                (subject,),
            ).fetchone()
        if row is None:
            return None
        try:
            evidence = json.loads(row["evidence_json"])
        except (TypeError, ValueError):
            evidence = {}
        return {"subject": subject, "status": row["status"],
                "updated_at": row["updated_at"], "evidence": evidence}

    def calibration_promotion(self, *,
                                now: datetime | None = None) -> dict | None:
        """The standing calibration promotion record the consult
        obeys, or None: status must be ``promoted`` and the last
        evaluation fresh within ``STATE_FRESHNESS`` (perpetuals
        pattern — a stale evaluation fails safe to the incumbent).
        The returned evidence carries the pinned mapping."""
        record = self.state(CALIBRATION_SUBJECT)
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

    def _upsert_state(self, subject: str, status: str, evidence: dict,
                      *, now: datetime) -> bool:
        """Write the subject's latest state; append a log row when
        the status CHANGED. Returns True on a transition."""
        self.initialize()
        stamp = now.isoformat()
        payload = json.dumps(evidence)
        with self._lock, self.store.connect() as conn:
            row = conn.execute(
                """SELECT status FROM
                       rival_poly_composed_improvement_state
                   WHERE subject=?""",
                (subject,),
            ).fetchone()
            previous = row["status"] if row is not None else None
            conn.execute(
                """INSERT INTO rival_poly_composed_improvement_state
                   (subject,status,updated_at,evidence_json)
                   VALUES (?,?,?,?)
                   ON CONFLICT(subject) DO UPDATE SET
                       status=excluded.status,
                       updated_at=excluded.updated_at,
                       evidence_json=excluded.evidence_json""",
                (subject, status, stamp, payload),
            )
            if previous != status:
                conn.execute(
                    """INSERT INTO rival_poly_composed_improvement_log
                       (subject,from_status,to_status,at,evidence_json)
                       VALUES (?,?,?,?,?)""",
                    (subject, previous, status, stamp, payload),
                )
        if previous != status:
            _LOG.warning(
                "RivaL composed improvement %s: %s -> %s",
                subject, previous, status)
        return previous != status

    def _append_log(self, subject: str, from_status: str | None,
                    to_status: str, evidence: dict, *, now: datetime):
        """Append one event row to the transitions log without
        touching the subject's state row — the revert wire's
        events (a revert, a failed revert) are log events in
        their own right, distinct from verdict changes."""
        self.initialize()
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_composed_improvement_log
                   (subject,from_status,to_status,at,evidence_json)
                   VALUES (?,?,?,?,?)""",
                (subject, from_status, to_status, now.isoformat(),
                 json.dumps(evidence)),
            )
        _LOG.warning(
            "RivaL composed improvement %s: %s -> %s",
            subject, from_status, to_status)

    # ---- the learner-race revert wire ----------------------------------

    def _verified_freeze(self, *, scope: tuple | None = None
                         ) -> tuple[str | None, list | None, str | None]:
        """Load the race freeze and verify EVERY row the way
        ``frozen_read`` verifies a single row: weights parse, are
        finite, and hash to the fingerprint they were frozen
        under. Returns (freeze_id, rows, None) on success and
        (None, None, reason) on any failure — the caller fails
        closed on a reason.

        ``scope`` (Phase 2, 2026-12-19) restricts the load to one
        (asset, horizon) scope's freeze rows — the per-scope
        revert verifies and uses only its own scope's rows. The
        default (None) is every row, unchanged."""
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT freeze_id, asset, horizon, resolution_source,
                          weights_json, weights_sha256, weights_updates,
                          live_trained_at, frozen_at
                   FROM rival_poly_learner_race_freeze
                   WHERE learner_model=?
                   ORDER BY asset, horizon, resolution_source""",
                (LEARNER_MODEL,),
            ).fetchall()
        if not rows:
            return None, None, "no_freeze"
        if scope is not None:
            rows = [row for row in rows
                    if row["asset"] == scope[0]
                    and int(row["horizon"]) == int(scope[1])]
            if not rows:
                return None, None, "no_freeze_in_scope"
        freeze_ids = {row["freeze_id"] for row in rows}
        if len(freeze_ids) != 1:
            return None, None, "freeze_not_single"
        verified = []
        for row in rows:
            scope = (f"{row['asset']}/{int(row['horizon'])}/"
                     f"{row['resolution_source']}")
            try:
                weights = json.loads(row["weights_json"])
                if (not isinstance(weights, list) or not weights
                        or not all(
                            isinstance(x, (int, float))
                            and math.isfinite(x) for x in weights)
                        or hashlib.sha256(
                            canonical(weights).encode()).hexdigest()
                        != row["weights_sha256"]):
                    raise ValueError("hash mismatch")
            except (ValueError, TypeError) as exc:
                return None, None, f"freeze_unverifiable:{scope}:{exc}"
            verified.append({
                "asset": row["asset"],
                "horizon": int(row["horizon"]),
                "resolution_source": row["resolution_source"],
                "weights_json": row["weights_json"],
                "weights_sha256": row["weights_sha256"],
                "weights_updates": int(row["weights_updates"]),
                "live_trained_at": row["live_trained_at"],
            })
        return rows[0]["freeze_id"], verified, None

    def revert_live_weights_to_freeze(
            self, stamp: datetime, *, scope: tuple | None = None
            ) -> dict:
        """Public entry to the revert action, for the per-scope
        loop (Phase 2): with ``scope`` set, only that (asset,
        horizon) scope's weight rows are backed up, reverted, and
        verified — every other scope's live weights are reported
        under ``untouched_live_scopes`` and never written."""
        return self._revert_live_weights_to_freeze(stamp, scope=scope)

    def _revert_live_weights_to_freeze(
            self, stamp: datetime, *, scope: tuple | None = None
            ) -> dict:
        """The revert action. Verify the freeze, snapshot the
        current live weights to the append-only backup table,
        then write the frozen weights into the live table as the
        learner's new starting point (updates count reverts with
        them; learning continues on new observations from there).
        Post-write verification re-reads every reverted scope; a
        mismatch restores the backup taken seconds earlier and
        reports failure. Any failure before the write leaves the
        live weights untouched."""
        self.initialize()
        freeze_id, frozen, reason = self._verified_freeze(scope=scope)
        if frozen is None:
            return {"fired": False, "reason": reason}
        stamp_iso = stamp.isoformat()
        with self._lock, self.store.connect() as conn:
            live = conn.execute(
                """SELECT asset,horizon,resolution_source,weights_json,
                          weights_sha256,updates,trained_at
                   FROM rival_poly_fullctx_weights
                   WHERE model_version=?
                   ORDER BY asset,horizon,resolution_source""",
                (LEARNER_MODEL,),
            ).fetchall()
            live_by_scope = {
                (row["asset"], int(row["horizon"]),
                 row["resolution_source"]): row for row in live}
            # A scoped revert backs up and (on a failed post-write
            # verification) restores ONLY its scope's rows; the
            # unscoped path covers every live row, as before.
            live_in_scope = [
                row for row in live
                if scope is None or (
                    row["asset"] == scope[0]
                    and int(row["horizon"]) == int(scope[1]))]
            backup_id = hashlib.sha256(canonical({
                "at": stamp_iso, "freeze_id": freeze_id,
                "scopes": sorted(
                    [row["asset"], int(row["horizon"]),
                     row["resolution_source"], row["weights_sha256"]]
                    for row in live_in_scope),
            }).encode()).hexdigest()
            for row in live_in_scope:
                conn.execute(
                    """INSERT INTO rival_poly_fullctx_weight_backups
                       (backup_id,backed_up_at,reason,freeze_id,asset,
                        horizon,resolution_source,learner_model,
                        weights_json,weights_sha256,weights_updates,
                        trained_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (backup_id, stamp_iso, "pre_revert_to_freeze",
                     freeze_id, row["asset"], int(row["horizon"]),
                     row["resolution_source"], LEARNER_MODEL,
                     row["weights_json"], row["weights_sha256"],
                     int(row["updates"]), str(row["trained_at"])),
                )
            scopes = []
            for frow in frozen:
                key = (frow["asset"], frow["horizon"],
                       frow["resolution_source"])
                before = live_by_scope.get(key)
                cur = conn.execute(
                    """UPDATE rival_poly_fullctx_weights
                       SET weights_json=?,weights_sha256=?,updates=?,
                           trained_at=?
                       WHERE asset=? AND horizon=?
                         AND resolution_source=? AND model_version=?""",
                    (frow["weights_json"], frow["weights_sha256"],
                     frow["weights_updates"], stamp_iso,
                     frow["asset"], frow["horizon"],
                     frow["resolution_source"], LEARNER_MODEL),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        """INSERT INTO rival_poly_fullctx_weights
                           (asset,horizon,resolution_source,
                            model_version,weights_json,weights_sha256,
                            updates,trained_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (frow["asset"], frow["horizon"],
                         frow["resolution_source"], LEARNER_MODEL,
                         frow["weights_json"], frow["weights_sha256"],
                         frow["weights_updates"], stamp_iso),
                    )
                scopes.append({
                    "asset": frow["asset"], "horizon": frow["horizon"],
                    "resolution_source": frow["resolution_source"],
                    "before_sha256": (before["weights_sha256"]
                                      if before is not None else None),
                    "after_sha256": frow["weights_sha256"],
                    "updates": frow["weights_updates"],
                })
            bad = []
            for frow in frozen:
                row = conn.execute(
                    """SELECT weights_sha256
                       FROM rival_poly_fullctx_weights
                       WHERE asset=? AND horizon=?
                         AND resolution_source=? AND model_version=?""",
                    (frow["asset"], frow["horizon"],
                     frow["resolution_source"], LEARNER_MODEL),
                ).fetchone()
                if row is None \
                        or row["weights_sha256"] != frow["weights_sha256"]:
                    bad.append(f"{frow['asset']}/{frow['horizon']}/"
                               f"{frow['resolution_source']}")
            if bad:
                # Restore the backup taken above, scope by scope —
                # a half-applied revert must never stand.
                for brow in live_in_scope:
                    conn.execute(
                        """UPDATE rival_poly_fullctx_weights
                           SET weights_json=?,weights_sha256=?,
                               updates=?,trained_at=?
                           WHERE asset=? AND horizon=?
                             AND resolution_source=?
                             AND model_version=?""",
                        (brow["weights_json"], brow["weights_sha256"],
                         int(brow["updates"]), str(brow["trained_at"]),
                         brow["asset"], int(brow["horizon"]),
                         brow["resolution_source"], LEARNER_MODEL),
                    )
                return {"fired": False, "backup_id": backup_id,
                        "reason": "post_revert_verification_failed",
                        "scopes_failed": bad}
        untouched = sorted(
            f"{asset}/{horizon}/{source}"
            for (asset, horizon, source) in live_by_scope
            if (asset, horizon, source) not in {
                (s["asset"], s["horizon"], s["resolution_source"])
                for s in scopes})
        return {"fired": True, "backup_id": backup_id,
                "freeze_id": freeze_id, "scopes": scopes,
                "untouched_live_scopes": untouched}

    # ---- evaluation ----------------------------------------------------

    def _latest_fit(self) -> tuple[int | None, dict | None]:
        """The newest persisted calibration fit (id, mapping), the
        mapping a promotion pins."""
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT id, mapping_json
                   FROM rival_poly_composed_calibration_fits
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()
        if row is None:
            return None, None
        try:
            return row["id"], json.loads(row["mapping_json"])
        except (TypeError, ValueError):
            return row["id"], None

    def _post_promotion_scores(self, promoted_at: str) -> dict:
        """Raw vs calibrated Brier on the settled shadow agrees
        decided AFTER the promotion stamp — each row scored on its
        own recorded values (fit-agnostic), market alongside, the
        demotion read."""
        from parlay_bot.perpetuals.polymarket_calibration import brier
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.raw_probability_up AS raw_up,
                          s.calibrated_probability_up AS cal_up,
                          o.direction AS outcome,
                          c.market_baseline AS market_baseline
                   FROM rival_poly_composed_calibration_shadow s
                   JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=s.trigger_model AND c.slug=s.slug
                   WHERE s.decision='agree' AND s.decided_at>?
                     AND o.direction IN ('UP','DOWN')""",
                (str(promoted_at),),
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

    def evaluate_once(self, *, now: datetime | None = None) -> dict:
        """One full evaluation pass over both subjects. Purely a
        function of the recorded ledgers: it promotes, demotes, or
        records a verdict — it never fabricates a record, and a
        subject whose evidence cannot be read keeps its last state
        (a stale state then fails safe at the consult)."""
        self.initialize()
        stamp = now or datetime.now(UTC)
        result = {}
        result[CALIBRATION_SUBJECT] = self._evaluate_calibration(stamp)
        result[RACE_SUBJECT] = self._evaluate_race(stamp)
        return result

    def _evaluate_calibration(self, stamp: datetime) -> dict:
        from parlay_bot.perpetuals.polymarket_calibration import (
            CalibrationShadowRecorder,
        )
        current = self.state(CALIBRATION_SUBJECT)
        status = current["status"] if current else "pending"
        evidence = dict(current["evidence"]) if current else {}
        try:
            shadow = CalibrationShadowRecorder(
                self.store).shadow_summary()
        except Exception:  # noqa: BLE001 - unreadable evidence holds state
            _LOG.exception(
                "RivaL improvement evaluation: calibration shadow "
                "summary unreadable; state held")
            return {"status": status, "held": True}
        prospective = shadow["prospective_settled_agrees"]
        evidence["prospective"] = prospective
        evidence["fit"] = shadow["fit"]
        if status == "promoted":
            promoted_at = evidence.get("promoted_at")
            post = self._post_promotion_scores(promoted_at) \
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
                    CALIBRATION_SUBJECT, "demoted", evidence, now=stamp)
                return {"status": "demoted", "post_promotion": post}
            self._upsert_state(
                CALIBRATION_SUBJECT, "promoted", evidence, now=stamp)
            return {"status": "promoted", "post_promotion": post}
        if bar_passes(
                settled=prospective["settled"],
                raw_brier=prospective["raw_brier"],
                calibrated_brier=prospective["calibrated_brier"],
                market_brier=prospective["market_brier"]):
            fit_id, mapping = self._latest_fit()
            if mapping and mapping.get("blocks"):
                evidence["promoted_at"] = stamp.isoformat()
                evidence["fit_id"] = fit_id
                evidence["mapping"] = mapping
                self._upsert_state(
                    CALIBRATION_SUBJECT, "promoted", evidence, now=stamp)
                return {"status": "promoted",
                        "prospective": prospective}
        self._upsert_state(
            CALIBRATION_SUBJECT, "pending", evidence, now=stamp)
        return {"status": "pending", "prospective": prospective}

    def _evaluate_race(self, stamp: datetime) -> dict:
        from parlay_bot.perpetuals.polymarket_learner_race import (
            LearnerRaceRecorder,
        )
        current = self.state(RACE_SUBJECT)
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
                forward_since=forward_since)
        except Exception:  # noqa: BLE001 - unreadable evidence holds state
            _LOG.exception(
                "RivaL improvement evaluation: learner race summary "
                "unreadable; state held")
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
                stamp, evidence, prev_revert=prev_revert,
                window_start=window_start,
                settled=race["paired_ok_settled"])
        self._upsert_state(RACE_SUBJECT, verdict, evidence, now=stamp)
        revert = result.get("revert") or {}
        if revert.get("fired"):
            self._append_log(
                RACE_SUBJECT, verdict, "reverted_to_freeze",
                {"revert": revert["record"]}, now=stamp)
        elif revert.get("attempted"):
            self._append_log(
                RACE_SUBJECT, verdict, "revert_failed",
                {"revert": revert}, now=stamp)
        return result

    def _maybe_revert(self, stamp: datetime, evidence: dict, *,
                      prev_revert: dict, window_start: str | None,
                      settled) -> dict:
        """The revert hook on a decaying verdict. A revert that
        already fired on this exact judged window (same window
        start, same settled count) never fires twice — in practice
        a fired revert restarts the window, so the same evidence
        cannot even be re-judged; this marker is the belt to that
        braces. On a fire, the revert record replaces the carried
        one in the state evidence and becomes the new window
        start. On a failure, nothing about the live weights or
        the window changes and the attempt is logged by the
        caller."""
        if prev_revert.get("judged_settled") == settled \
                and prev_revert.get("judgment_window_start") \
                == window_start \
                and prev_revert.get("at"):
            return {"fired": False, "attempted": False,
                    "reason": "already_reverted_on_this_evidence"}
        try:
            outcome = self._revert_live_weights_to_freeze(stamp)
        except Exception as exc:  # noqa: BLE001 - fail closed, log it
            _LOG.exception(
                "RivaL improvement evaluation: learner revert failed")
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

    # ---- the read --------------------------------------------------------

    def summary(self) -> dict:
        """Both subjects' standing states, for the composed
        summary and the gate read. ``promoted`` at the top level is
        the calibration consult state, fresh-checked."""
        return {
            "calibration": self.state(CALIBRATION_SUBJECT),
            "learner_race": self.state(RACE_SUBJECT),
            "calibration_promoted": self.calibration_promotion()
            is not None,
            "promotion_bar": (
                "calibrated Brier beats raw Brier AND beats-or-"
                "matches the market Brier on at least "
                f"{MIN_PROSPECTIVE_SETTLED} prospective settled "
                "agrees; demotion is the mirror read on post-"
                "promotion settled agrees"),
        }
