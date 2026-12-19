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

Slice S5b — the watcher-read seam. Every read row carries a
``provenance``: ``fire_moment`` for the reads above (scored from the
live notice + oracle reference at the fire), and ``ingest_asof`` for
reads recorded after the fact for fires the fire-moment path never
reached — Virginia-watcher-origin fires (the observer above runs
only on the in-bot watcher's own fires) and in-bot orphans (a lost
measurement task, a container death between fire and read). An
as-of read is NOT a reconstructed fire-moment scoring: the notice
and the verified oracle reference a fire-moment read scores are
recorded nowhere the bot can reach after the fact (the reference
lives in an in-memory tick stream with a 25-second freshness
window), so no probability is ever fabricated for one. What CAN be
proven as of the fire — the perp-estate features under their
recording-time bars, and whether the learner's weights as of the
fire are knowable at all — is computed under those bars and carried
in the read's evidence, and the read itself lands in the honest
state that vocabulary already has for unformable inputs:
``missing_features``. Coverage becomes total (every fire has a
read; the S5 composition composes every read) without a single
invented number.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MIN_LABELS,
    full_context_features,
    perp_context_features_asof,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_trigger import _table_columns
from parlay_bot.storage.query_scope import no_parallel_queries

STATES = ("ok", "cold", "no_weights", "missing_features", "error")

PROVENANCE_FIRE_MOMENT = "fire_moment"
PROVENANCE_INGEST_ASOF = "ingest_asof"
# The state detail every ingest-asof read carries: the inputs a
# fire-moment read scores (a fresh listing notice and a verified
# oracle reference at the fire) were never recorded, so the read
# records that fact instead of a probability.
ASOF_STATE_DETAIL = "no_recorded_fire_moment_inputs"
# A fire younger than this may still get its fire-moment read from
# the in-bot observer (its notice fetch alone can take ~16 s); the
# as-of sweep only touches fires older than the grace window, so a
# late fire-moment read always wins its own row.
ASOF_GRACE_SECONDS = 180

# Fire-moment capture retry (rectification build 1b). The single-shot
# capture measured 2026-12-03 failed 66 of 88 reads, every one of
# them ``notice_incomplete``: Gamma publishes a window's
# price-to-beat minutes after the window opens (the reader's own
# ``_event_price_to_beat`` documents the lag), so the notice fetched
# at the fire instant usually lacks a field the reference requires.
# The fix is a bounded retry of the whole capture — re-fetch the
# fire's own market notice, re-run the reference diagnostic — inside
# the window's remaining life, the same retry shape the learner's
# study loop gets from its passes. No reference bar moves: every
# attempt re-validates against the unchanged 8-second freshness and
# 20-second alignment bars, and a capture that never completes is
# recorded with its final reason and its attempt count, exactly as
# the single shot was recorded before.
TRANSIENT_REFERENCE_REASONS = frozenset({
    # Gamma has not published the window's price-to-beat yet.
    "notice_incomplete",
    # Stream-timing bars a few seconds can cure: the next tick lands,
    # the buffer refills after a gap clear, the quote re-aligns.
    "tick_stale", "tick_ahead", "too_few_ticks", "span_insufficient",
    "quote_misaligned",
})
REFERENCE_CAPTURE_INTERVAL_SECONDS = 10
REFERENCE_CAPTURE_BUDGET_SECONDS = 240
REFERENCE_CAPTURE_EXPIRY_MARGIN_SECONDS = 20


def reference_failure_is_transient(*, notice_found: bool,
                                   reason: str | None) -> bool:
    """Whether one failed capture attempt is worth a bounded retry.

    A missing notice (the listing scan did not return the fire's
    market) and the transient reference bars above can clear within
    the window's remaining life. Everything else — a down stream, a
    market that is not a Chainlink-TWAP market, a window with no
    life left, an invalid computed volatility — is final for this
    fire and is recorded at once, not retried into a different label."""
    if not notice_found:
        return True
    return reason in TRANSIENT_REFERENCE_REASONS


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


def weights_asof_status(store, *, asset: str, horizon: int,
                        resolution_source: str, as_of: datetime) -> dict:
    """Whether the learner's weights AS OF a past moment are knowable
    from the current weights row — a verdict about the row's clock,
    never a scoring.

    The weights row is rewritten in place on every training update
    and every rewrite stamps ``trained_at``; rows are never deleted.
    So: no row now means no row then (``absent``); ``trained_at`` at
    or before the moment means the current row IS the moment's row
    (``asof`` — with the ok/cold state its update count would carry);
    a later ``trained_at`` means the row moved after the moment and
    the moment's weights are unrecoverable (``advanced``)."""
    result = {"status": "absent", "would_be_state": None,
              "weights_sha256": None, "weights_updates": None,
              "trained_at": None}
    try:
        with store.connect() as conn:
            row = conn.execute(
                """SELECT weights_sha256,updates,trained_at
                   FROM rival_poly_fullctx_weights
                   WHERE asset=? AND horizon=? AND resolution_source=?
                     AND model_version=?""",
                (asset, horizon, resolution_source, LEARNER_MODEL),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - a missing table is a state
        result.update(status="error",
                      detail=f"weights_read:{type(exc).__name__}")
        return result
    if row is None:
        return result
    result["trained_at"] = str(row["trained_at"])
    try:
        trained = datetime.fromisoformat(str(row["trained_at"]))
        if trained.tzinfo is None or trained.utcoffset() is None:
            raise ValueError("naive trained_at")
    except (TypeError, ValueError):
        result.update(status="error", detail="trained_at_unparseable")
        return result
    if trained > as_of:
        result["status"] = "advanced"
        return result
    result.update(
        status="asof",
        would_be_state=("ok" if int(row["updates"]) >= MIN_LABELS
                        else "cold"),
        weights_sha256=row["weights_sha256"],
        weights_updates=int(row["updates"]),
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
            backend = self.store.database.backend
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
                        provenance TEXT NOT NULL DEFAULT 'fire_moment',
                        strike_source TEXT,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_learner_reads_slug
                        ON rival_poly_trigger_learner_reads(slug);
                    -- The covering index for the two history scans
                    -- over this ledger: the composed sweep's pending
                    -- anti-join (filter trigger_model, order by
                    -- recorded_at, read slug) and the composed
                    -- coverage read's provenance group-by (filter
                    -- trigger_model, read provenance). Without it
                    -- each call bitmap-heap-scans the model's whole
                    -- accumulated history of wide rows to answer
                    -- from three narrow columns (measured 14.5k heap
                    -- pages per call, slow-operation clusters
                    -- 2026-12-19). With it both are index-only
                    -- scans over the model's own slice.
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_trigger_learner_reads_cover
                        ON rival_poly_trigger_learner_reads
                           (trigger_model, recorded_at, provenance,
                            slug);
                """)
                if "provenance" not in _table_columns(
                        conn, backend, "rival_poly_trigger_learner_reads"):
                    # S5b additive migration: every read written before
                    # provenance existed came from the fire-moment
                    # observer — the column default says exactly that.
                    conn.execute(
                        "ALTER TABLE rival_poly_trigger_learner_reads "
                        "ADD COLUMN provenance TEXT NOT NULL "
                        "DEFAULT 'fire_moment'")
                if "strike_source" not in _table_columns(
                        conn, backend, "rival_poly_trigger_learner_reads"):
                    # 2026-12-16 additive migration: strike_source has
                    # ridden inside the evidence since the boundary-
                    # tick fallback landed (PR #1014); promote it to a
                    # column so settled reads group by strike source
                    # with one query (the 2026-12-16 loss analysis
                    # could not isolate rescued windows without it).
                    # Backfilled from each row's own evidence; a row
                    # whose evidence never named a source keeps NULL,
                    # which is its truth.
                    conn.execute(
                        "ALTER TABLE rival_poly_trigger_learner_reads "
                        "ADD COLUMN strike_source TEXT")
                    for row in conn.execute(
                            "SELECT id, evidence_json "
                            "FROM rival_poly_trigger_learner_reads "
                            "WHERE strike_source IS NULL "
                            "AND evidence_json LIKE '%strike_source%'"
                            ).fetchall():
                        try:
                            value = json.loads(
                                row["evidence_json"] or "{}").get(
                                    "strike_source")
                        except (TypeError, ValueError):
                            value = None
                        if value is not None:
                            conn.execute(
                                "UPDATE rival_poly_trigger_learner_reads "
                                "SET strike_source=? WHERE id=?",
                                (value, row["id"]))
            self._initialized = True

    def record_for_fire(self, *, fire: dict, notice=None,
                        reference=None, reference_reason: str | None = None,
                        reference_attempts: int | None = None,
                        strike_source: str | None = None
                        ) -> str:
        """Evaluate the learner for one trigger fire and store the read.

        ``fire`` carries the trigger's own record (trigger_model, slug,
        condition_id, asset, horizon, resolution_source, issued_at,
        direction, entry_price). ``notice`` is a FRESH listing notice
        for the same market and ``reference`` its verified oracle
        reference, both captured at fire time by the caller.
        ``reference_reason`` is the diagnostic bar a failed reference
        hit (from ``PolyBoltTWAP.reference_diagnostic``); when present
        it refines the recorded ``no_oracle_reference`` detail to
        ``no_oracle_reference:<reason>`` so the failure split is
        measured per condition instead of pooled under one label.
        ``reference_attempts`` is how many capture attempts the caller
        made before this record (the bounded-retry count); it is
        carried in the evidence so a read's capture history is
        auditable, never silently single-shot again.
        ``strike_source`` names where the strike carried into the
        reference validation came from: ``gamma`` when the notice
        carried the venue's own published price-to-beat,
        ``boundary_tick`` when the caller substituted the stream's
        boundary tick for a notice Gamma had not completed (the
        2026-12-15 fallback), and None when no strike was ever in
        play (no notice, or a capture that failed before any strike
        was validated). Carried in the evidence like the attempt
        count AND in the row's own ``strike_source`` column (promoted
        out of the evidence 2026-12-16), so every rescued read is
        auditable as one and groupable with one query.
        Returns the recorded learner state; never raises — a
        measurement failure is itself recorded (best effort) and
        reported as the state, because issuance must never depend on
        this module."""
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
                if reference_reason:
                    detail = f"no_oracle_reference:{reference_reason}"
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
            "reference_reason": reference_reason if reference is None
            else None,
            "reference_attempts": reference_attempts,
            "strike_source": strike_source,
            "probability_up": read["probability_up"],
            "learner_direction": read["direction"],
            "weights_sha256": read["weights_sha256"],
            "weights_updates": read["weights_updates"],
            "features": features,
            "provenance": PROVENANCE_FIRE_MOMENT,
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
                        provenance,strike_source,evidence_sha256,
                        evidence_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(trigger_model,slug) DO NOTHING""",
                    (fire["trigger_model"], fire["slug"],
                     fire["condition_id"], fire["asset"],
                     int(fire["horizon"]), fire["resolution_source"],
                     stamp.isoformat(), fire["direction"],
                     fire.get("entry_price"), LEARNER_MODEL, state, detail,
                     read["probability_up"], read["direction"],
                     read["weights_sha256"], read["weights_updates"],
                     canonical(features) if features is not None else None,
                     PROVENANCE_FIRE_MOMENT, strike_source, digest,
                     evidence),
                )
        except Exception:  # noqa: BLE001 - the read is lost, never fatal
            return "error"
        return state

    def record_asof_for_call(self, call) -> str:
        """Record the read for a fire the fire-moment path never
        reached (slice S5b). ``call`` is the trigger call row (a
        mapping with the calls table's columns).

        The read is provenance ``ingest_asof`` and state
        ``missing_features``: the fresh notice and verified oracle
        reference a fire-moment read scores were never recorded, so
        no probability, direction, or feature vector is claimed.
        What the bot's recorded history CAN prove as of the fire —
        the perp-estate features under their recording-time bars and
        the knowability of the learner's weights at the fire — is
        computed under those bars and carried in the evidence, so
        the record shows exactly what was and was not knowable.
        Returns the recorded state; ``duplicate`` when a read already
        exists for the fire (nothing written); ``error`` (nothing
        written) when the fire's own timestamp cannot be parsed."""
        try:
            issued = call["issued_at"]
            fire_at = (issued if isinstance(issued, datetime)
                       else datetime.fromisoformat(str(issued)))
            if fire_at.tzinfo is None or fire_at.utcoffset() is None:
                raise ValueError("fire timestamp must be timezone-aware")
            fire_at = fire_at.astimezone(UTC)
        except (TypeError, ValueError, KeyError):
            return "error"
        stamp = datetime.now(UTC)
        estate = perp_context_features_asof(
            self.store, str(call["asset"]), as_of=fire_at)
        weights = weights_asof_status(
            self.store, asset=str(call["asset"]),
            horizon=int(call["horizon"]),
            resolution_source=str(call["resolution_source"]),
            as_of=fire_at)
        origin = None
        try:
            origin = (json.loads(call["evidence_json"] or "{}")
                      .get("trigger") or {}).get("origin")
        except (TypeError, ValueError):
            origin = None
        evidence = canonical({
            "trigger_model": call["model"], "slug": call["slug"],
            "condition_id": call["condition_id"],
            "trigger_direction": call["direction"],
            "entry_price": call["entry_price"],
            "issued_at": fire_at.isoformat(),
            "learner_model": LEARNER_MODEL,
            "learner_state": "missing_features",
            "state_detail": ASOF_STATE_DETAIL,
            "probability_up": None, "learner_direction": None,
            "weights_sha256": None, "weights_updates": None,
            "features": None,
            "provenance": PROVENANCE_INGEST_ASOF,
            "strike_source": None,
            "origin": origin,
            "asof_proof": {
                "estate_features": estate,
                "estate_bars": {
                    "candles": "closed_at<=fire AND "
                               "first_observed_at<=fire "
                               "(recording-time bar)",
                    "contexts": "observed_at<=fire (no recording "
                                "stamp exists; observed_at is the "
                                "collector batch clock and rows are "
                                "never rewritten)",
                },
                "weights": weights,
                "missing_inputs": ["fresh_notice", "oracle_reference"],
            },
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        try:
            self.initialize()
            with self._lock, self.store.connect() as conn:
                cur = conn.execute(
                    """INSERT INTO rival_poly_trigger_learner_reads
                       (trigger_model,slug,condition_id,asset,horizon,
                        resolution_source,recorded_at,trigger_direction,
                        entry_price,learner_model,learner_state,
                        state_detail,probability_up,learner_direction,
                        weights_sha256,weights_updates,features_json,
                        provenance,strike_source,evidence_sha256,
                        evidence_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(trigger_model,slug) DO NOTHING""",
                    (call["model"], call["slug"], call["condition_id"],
                     call["asset"], int(call["horizon"]),
                     call["resolution_source"], stamp.isoformat(),
                     call["direction"], call["entry_price"],
                     LEARNER_MODEL, "missing_features", ASOF_STATE_DETAIL,
                     None, None, None, None, None,
                     PROVENANCE_INGEST_ASOF, None, digest, evidence),
                )
        except Exception:  # noqa: BLE001 - a lost read is retried by the sweep
            return "error"
        return "missing_features" if cur.rowcount > 0 else "duplicate"

    def record_missing_reads(self, *, limit: int = 500,
                             grace_seconds: int = ASOF_GRACE_SECONDS
                             ) -> dict:
        # No-parallel scope for every borrow this sweep makes: the
        # missing-reads anti-join below plans as a parallel hash join,
        # and each parallel plan's DSM segments live in /dev/shm on the
        # database host (dynamic_shared_memory_type=posix). Phase-aligned
        # with the composed sweep on the same 120 s cadence, its plans
        # exhausted that space — the DiskFull (53100) failures recorded
        # against this sweep on 2026-12-16 (25 in one hour, measured
        # reproduction: 5 of 8 concurrent parallel runs failed, 16 of 16
        # sequential runs passed). The scope makes each checkout run
        # SET LOCAL max_parallel_workers_per_gather = 0: same rows, same
        # math, no Gather, no DSM. It covers both entry points — the
        # periodic sweep and the ingest after_apply callback call this
        # one method — and dies with each borrow's transaction (see
        # query_scope; same mechanism as polymarket_lag, PR #994).
        with no_parallel_queries():
            return self._record_missing_reads(
                limit=limit, grace_seconds=grace_seconds)

    def _record_missing_reads(self, *, limit: int = 500,
                              grace_seconds: int = ASOF_GRACE_SECONDS
                              ) -> dict:
        """As-of reads for every trigger call that has none yet —
        watcher-origin fires and in-bot orphans alike, any variant.
        Fires younger than the grace window are left for the
        fire-moment observer. Exactly-once is the reads table's
        UNIQUE key plus insert-on-conflict-do-nothing, so this sweep,
        the ingest receivers, and the fire-moment observer can race
        freely; whichever read lands first is the fire's read, and
        its provenance says which kind it is."""
        self.initialize()
        cutoff = (datetime.now(UTC)
                  - timedelta(seconds=int(grace_seconds))).isoformat()
        with self.store.connect() as conn:
            calls = conn.execute(
                """SELECT c.* FROM rival_poly_trigger_calls c
                   LEFT JOIN rival_poly_trigger_learner_reads r
                     ON r.trigger_model=c.model AND r.slug=c.slug
                   WHERE r.slug IS NULL AND c.issued_at<=?
                   ORDER BY c.issued_at LIMIT ?""",
                (cutoff, int(limit)),
            ).fetchall()
        counts = {"recorded": 0, "by_state": {}, "errors": 0,
                  "duplicates": 0}
        for call in calls:
            state = self.record_asof_for_call(call)
            if state == "error":
                counts["errors"] += 1
                continue
            if state == "duplicate":
                counts["duplicates"] += 1
                continue
            counts["recorded"] += 1
            counts["by_state"][state] = counts["by_state"].get(state, 0) + 1
        return counts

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
