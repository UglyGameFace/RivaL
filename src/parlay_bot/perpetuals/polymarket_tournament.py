"""Per-slot tournament, Phase 1 — the scope/engine registry and the
unified per-(engine, scope) record (registration 2026-12-18,
``rival-per-slot-tournament-20261218/SPEC.md``; registry design from
the 2026-12-05 unification plan, Part 2 / Phase 0+2).

What this module is: naming and recording, nothing else.

- The **registry** names the twelve Polymarket scopes
  (BTC/ETH/SOL/XRP x 5m/15m/60m) and every engine registered in
  each: the incumbent ``polymarket-composed-engine-v1``, the eight
  trigger-variant challengers that already keep their own ledgers
  in ``rival_poly_trigger_calls`` / ``rival_poly_trigger_rejections``,
  and the ``learner-direction`` challenger (direction from the
  scope's own learner read, band applied identically). The Desk
  lanes are closed history and are NOT registered; the plan's
  no-band control is NOT registered either — no no-band record
  exists anywhere in RivaL's own ledgers (verified against the
  live trigger tables 2026-12-19: only the eight variant models
  have ever written), and the registration rule is that the
  control enters only where a record already exists.
- The **unified rows** project every registered engine's existing
  record into one row shape per (engine, scope, window): state
  (fired / vetoed / skipped / capped / no_fire), the called or
  refused direction, entry price, the engine's stated probability
  and the market's where they exist, the terminal outcome, and the
  after-fee net computed with the composed engine's own
  ``summary()`` semantics (payout - entry - scheduled fee, the
  trigger call's issuance stamp setting the fee rate). Refused
  calls (veto / skip / capped) carry their would-have-been net
  under ``grading_basis='would_have_been'``; fired calls grade
  under ``'call'``; no-fire rows are never graded (``'none'``).

Projection is a pure function of the source ledgers, exactly-once
under the rows table's UNIQUE(engine_id, slug), and replay-safe:
``record_pending`` can run any number of times over the same
sources and writes each terminal row once; a grading pass fills
outcome/net when settlement lands. The incumbent's projection is
proven against the Phase 0 split by ``reconcile_incumbent`` —
same settled counts and net sums per scope, recomputed from the
source tables with the Phase 0 method, compared row-side.

Challengers are SHADOW here, exactly as they are in their own
ledgers: this module reads their records and writes only its own
two tables. It never calls, vetoes, promotes, demotes, or alters
any live decision; there is no gate in this phase (Phase 3), no
calibration wiring (Phase 2), and no read in this module pools
across scopes — every summary read takes a scope key and returns
that scope's record only.

The $0.75 entry-price cap (live, PR #1056) and the [0.70, 0.90]
entry band (60m cap-only exception) bind every engine
identically; they are stamped on the learner-direction
registration from the live constants, not re-invented here.
"""
from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    COMPOSED_ENTRY_PRICE_CAP,
)
from parlay_bot.perpetuals.polymarket_composed import (
    MODEL as INCUMBENT_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_TRIGGER_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    VARIANTS,
    _variant_evidence,
)
from parlay_bot.storage.query_scope import no_parallel_queries

VENUE = "polymarket"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS_MINUTES = (5, 15, 60)

# The system entry band (SPEC frozen rules): [0.70, 0.90] on the
# entry ask, cap-only on 60m scopes, and the live $0.75 entry-price
# cap on top of it for every engine. The cap value is imported
# from the composed engine — the constant that is actually live —
# never restated here.
ENTRY_BAND = (0.70, 0.90)
ENTRY_PRICE_CAP = COMPOSED_ENTRY_PRICE_CAP

INCUMBENT_ENGINE_ID = INCUMBENT_MODEL
LEARNER_DIRECTION_ENGINE_ID = "learner-direction"

STATES = ("fired", "vetoed", "skipped", "capped", "no_fire")
GRADING_BASES = ("call", "would_have_been", "none")

# A rejection-only window is projected once the window has been
# closed this long: the watcher writes its terminal rejection at
# window end, and the grace keeps a still-open window's mid-flight
# rejections from being frozen as its terminal record.
NO_FIRE_GRACE_S = 300

# Batched-write chunk sizes. The compatibility connection exposes
# only execute (no executemany), so batching is multi-row VALUES /
# CASE statements through plain execute — the house pattern. Chunk
# sizes keep every statement below SQLite's minimum variable limit
# (999): an insert row carries 20 parameters, an update row 7.
_INSERT_CHUNK = 40
_UPDATE_CHUNK = 100
# Candidate slugs per batched rejection lookup in the no-fire
# projection (2 + n parameters per statement).
_REJECTION_LOOKUP_CHUNK = 200

_TRIGGER_ENGINE_IDS = {
    "polymarket-desk-trigger-v1": "trigger-base",
    # Fire-offset test lane (pre-registered 2026-12-24): a
    # challenger registration like every other variant's — the
    # composed engine's proposer stays the base model regardless
    # of any tournament standing, so this record can never become
    # a live call.
    "polymarket-desk-trigger-early30-v1": "trigger-early30",
    "polymarket-desk-trigger-early60-v1": "trigger-early60",
    "polymarket-desk-trigger-late180-v1": "trigger-late180",
    "polymarket-desk-trigger-disp03-v1": "trigger-disp03",
    "polymarket-desk-trigger-disp08-v1": "trigger-disp08",
    "polymarket-desk-trigger-cap80-v1": "trigger-cap80",
    "polymarket-desk-trigger-winfit5-v1": "trigger-winfit5",
    "polymarket-desk-trigger-winfit60-v1": "trigger-winfit60",
}

_SLUG_RE = re.compile(
    r"^(btc|eth|sol|xrp)-updown-(5m|15m|1h)-(\d+)$", re.IGNORECASE)
_SLUG_HORIZONS = {"5m": 5, "15m": 15, "1h": 60}


def scope_key(asset: str, horizon: int) -> str:
    """The one scope key string, identical to the composed
    summary's ``by_scope`` keys: ``BTC:15``."""
    return f"{asset}:{int(horizon)}"


SCOPES = tuple(
    (asset, horizon) for asset in ASSETS for horizon in HORIZONS_MINUTES)


@dataclass(frozen=True)
class EngineRegistration:
    """One registered engine: a stable ID, its role, the ledger
    model its record projects from, the window lengths (seconds)
    it contests (empty = every window), and its frozen constant
    set as canonical JSON — stamped into the registry and chained
    into its rows' evidence. A constants change is a new engine
    ID, never an edit (the plan's registration rule)."""

    engine_id: str
    role: str  # "incumbent" | "challenger"
    source_model: str
    windows: tuple = ()
    constants_json: str = "{}"

    def applies_to(self, window_seconds: int) -> bool:
        return not self.windows or window_seconds in self.windows


def _build_engines() -> tuple:
    engines = [EngineRegistration(
        engine_id=INCUMBENT_ENGINE_ID,
        role="incumbent",
        source_model=INCUMBENT_MODEL,
        constants_json=canonical({
            "engine": INCUMBENT_MODEL,
            "proposer_model": BASE_TRIGGER_MODEL,
        }),
    )]
    for variant in VARIANTS:
        engines.append(EngineRegistration(
            engine_id=_TRIGGER_ENGINE_IDS[variant.model],
            role="challenger",
            source_model=variant.model,
            windows=tuple(variant.windows),
            constants_json=canonical(_variant_evidence(variant)),
        ))
    engines.append(EngineRegistration(
        engine_id=LEARNER_DIRECTION_ENGINE_ID,
        role="challenger",
        source_model=BASE_TRIGGER_MODEL,
        constants_json=canonical({
            "direction_source": "scope learner read",
            "proposer_model": BASE_TRIGGER_MODEL,
            "entry_band": list(ENTRY_BAND),
            "entry_band_60m": "cap_only",
            "entry_price_cap": ENTRY_PRICE_CAP,
        }),
    ))
    return tuple(engines)


ENGINES = _build_engines()
ENGINES_BY_ID = {engine.engine_id: engine for engine in ENGINES}


def registrations() -> tuple:
    """Every (scope_key, engine) pair the registry holds: an
    engine is registered in exactly the scopes it contests."""
    pairs = []
    for asset, horizon in SCOPES:
        for engine in ENGINES:
            if engine.applies_to(horizon * 60):
                pairs.append((scope_key(asset, horizon), engine))
    return tuple(pairs)


def parse_scope_slug(slug: str):
    """(asset, horizon_minutes, window_start) from a market slug,
    or None when the slug is not one of the twelve scopes' shape.
    Rejection rows carry no asset/horizon columns; the slug is
    their scope identity, cross-checked against the row's own
    window_start by the caller."""
    match = _SLUG_RE.match(str(slug or ""))
    if match is None:
        return None
    asset = match.group(1).upper()
    horizon = _SLUG_HORIZONS[match.group(2).lower()]
    return asset, horizon, int(match.group(3))


def _net_and_fee(*, direction, entry_price, asset, horizon,
                 call_issued_at, outcome):
    """(net, fee) on the composed summary()'s exact semantics:
    net = payout - entry - scheduled fee, payout 1.0 when the
    outcome equals the row's direction, the fee rate set by the
    trigger call's issuance stamp. (None, None) when the inputs
    cannot price the row — the absence is recorded, never a
    fabricated number."""
    try:
        if direction is None or entry_price is None \
                or outcome not in ("UP", "DOWN") \
                or call_issued_at is None:
            return None, None
        entry = float(entry_price)
        issued = call_issued_at \
            if isinstance(call_issued_at, datetime) \
            else datetime.fromisoformat(str(call_issued_at))
        rate = polymarket_scheduled_fee_rate(
            asset=asset, horizon=int(horizon), issued_at=issued)
        fee = polymarket_fee(entry, rate)
        net = (1.0 if outcome == direction else 0.0) - entry - fee
    except (ValueError, TypeError, OverflowError):
        return None, None
    if not all(math.isfinite(x) for x in (net, fee)):
        return None, None
    return net, fee


def _incumbent_state(decision: str):
    """The incumbent's decision vocabulary mapped onto the unified
    states: an agree is the engine's fired call; veto / skip /
    capped are its three refusals, each graded would-have-been;
    cold and unavailable are no-fire windows — the engine made no
    judgment to grade."""
    if decision == "agree":
        return "fired", "call", None
    if decision == "veto":
        return "vetoed", "would_have_been", None
    if decision == "skip":
        return "skipped", "would_have_been", None
    if decision == "capped":
        return "capped", "would_have_been", None
    return "no_fire", "none", decision


def learner_direction_state(*, horizon: int, learner_state,
                            learner_direction, entry_price):
    """The learner-direction challenger's fire rule as a pure
    function of one recorded (call, read) pair. Direction comes
    from the learner read; the entry is that side's recorded ask.
    The system band and cap bind it identically to every engine:
    [0.70, 0.90] on the entry (60m: cap-only, no floor), and an
    entry above the $0.75 cap is a capped refusal, graded
    would-have-been. A non-ok read is a no-fire — the engine had
    no direction to take."""
    if learner_state == "cold":
        return "no_fire", "none", "cold"
    if learner_state != "ok":
        return "no_fire", "none", str(learner_state or "unavailable")
    if learner_direction not in ("UP", "DOWN"):
        return "no_fire", "none", "no_direction"
    if entry_price is None:
        return "no_fire", "none", "no_side_ask"
    entry = float(entry_price)
    if int(horizon) == 60:
        if entry > ENTRY_BAND[1]:
            return "no_fire", "none", "band"
    elif entry < ENTRY_BAND[0] or entry > ENTRY_BAND[1]:
        return "no_fire", "none", "band"
    if entry > ENTRY_PRICE_CAP:
        return "capped", "would_have_been", None
    return "fired", "call", None


class PolymarketTournamentRecorder:
    """The tournament registry + unified rows: projection only.

    Written only by ``record_pending`` (the sweep); the registry
    read and ``scope_summary`` / ``reconcile_incumbent`` are
    read-only. One instance serves every engine and scope; the
    (engine_id, scope_key) pair is the row identity and nothing is
    ever pooled across either."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        # Slugs whose rejection-only window could not be scoped
        # (unparseable or self-contradictory): counted once per
        # process so they cannot consume every projection pass.
        self._unscopable: set = set()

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
                        rival_poly_tournament_registry (
                        scope_key TEXT NOT NULL,
                        engine_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        source_model TEXT NOT NULL,
                        constants_json TEXT NOT NULL,
                        registered_at TEXT NOT NULL,
                        PRIMARY KEY(scope_key, engine_id)
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_tournament_rows (
                        id {auto_id},
                        engine_id TEXT NOT NULL,
                        scope_key TEXT NOT NULL,
                        asset TEXT NOT NULL,
                        horizon INTEGER NOT NULL,
                        slug TEXT NOT NULL,
                        condition_id TEXT,
                        window_start INTEGER NOT NULL,
                        decided_at TEXT NOT NULL,
                        state TEXT NOT NULL,
                        state_detail TEXT,
                        direction TEXT,
                        entry_price DOUBLE PRECISION,
                        probability_up DOUBLE PRECISION,
                        market_probability_up DOUBLE PRECISION,
                        call_issued_at TEXT,
                        outcome TEXT,
                        fee DOUBLE PRECISION,
                        net DOUBLE PRECISION,
                        grading_basis TEXT NOT NULL,
                        source_ref TEXT NOT NULL,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        projected_at TEXT NOT NULL,
                        UNIQUE(engine_id, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_tournament_rows_scope
                        ON rival_poly_tournament_rows(scope_key, engine_id);
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_tournament_rows_slug
                        ON rival_poly_tournament_rows(slug);
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_tournament_rows_pending
                        ON rival_poly_tournament_rows(id)
                        WHERE outcome IS NULL;
                    CREATE TABLE IF NOT EXISTS
                        rival_call_record (
                        venue TEXT NOT NULL,
                        asset TEXT NOT NULL,
                        horizon INTEGER NOT NULL,
                        window_start INTEGER NOT NULL,
                        slug TEXT,
                        condition_id TEXT,
                        holder_engine_id TEXT,
                        state TEXT,
                        state_detail TEXT,
                        direction TEXT,
                        entry_price DOUBLE PRECISION,
                        probability_up DOUBLE PRECISION,
                        decided_at TEXT,
                        call_issued_at TEXT,
                        grading_basis TEXT,
                        source_ref TEXT,
                        outcome TEXT,
                        fee DOUBLE PRECISION,
                        net DOUBLE PRECISION,
                        sent_count INTEGER NOT NULL DEFAULT 0,
                        first_sent_at TEXT,
                        blocked_reasons_json TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY(venue, asset, horizon,
                                    window_start)
                    );
                    -- The slot tables are owned semantically by
                    -- polymarket_tournament_slots; the recorder
                    -- reads them for the call record, so it
                    -- ensures they exist (identical DDL, both
                    -- initializers idempotent) rather than
                    -- depending on initialization order.
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_tournament_slots (
                        scope_key TEXT PRIMARY KEY,
                        holder_engine_id TEXT,
                        updated_at TEXT NOT NULL,
                        last_evaluated_at TEXT,
                        evidence_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_tournament_slot_log (
                        id {auto_id},
                        scope_key TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        from_holder TEXT,
                        to_holder TEXT,
                        at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL
                    );
                """)
                stamp = datetime.now(UTC).isoformat()
                for key, engine in registrations():
                    conn.execute(
                        """INSERT INTO rival_poly_tournament_registry
                           (scope_key, engine_id, role, source_model,
                            constants_json, registered_at)
                           VALUES (?,?,?,?,?,?)
                           ON CONFLICT(scope_key, engine_id)
                           DO NOTHING""",
                        (key, engine.engine_id, engine.role,
                         engine.source_model, engine.constants_json,
                         stamp),
                    )
            self._initialized = True

    def registry(self) -> list:
        """The registry as recorded: one dict per (scope, engine)."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT scope_key, engine_id, role, source_model,
                          constants_json, registered_at
                   FROM rival_poly_tournament_registry
                   ORDER BY scope_key, engine_id""",
            ).fetchall()
        return [dict(row) for row in rows]

    # ---- projection --------------------------------------------------

    def record_pending(self, *, limit: int = 2000,
                       now: float | None = None) -> dict:
        # No-parallel scope, the compose_pending reasoning: the
        # anti-joins below plan as parallel gathers whose DSM
        # segments live in /dev/shm on the database host, and this
        # sweep is phase-aligned with the other 120s sweeps.
        # Sequential plans return the same rows.
        with no_parallel_queries():
            return self._record_pending(limit=limit, now=now)

    def _record_pending(self, *, limit: int, now: float | None) -> dict:
        self.initialize()
        now_epoch = time.time() if now is None else float(now)
        projected_at = datetime.now(UTC).isoformat()
        counts = {"projected": 0, "incumbent": 0, "trigger_fired": 0,
                  "trigger_no_fire": 0, "learner_direction": 0,
                  "graded": 0, "unscopable": 0, "call_record": 0}
        self._project_incumbent(counts, limit, projected_at)
        for engine in ENGINES:
            if engine.role != "challenger" \
                    or engine.engine_id == LEARNER_DIRECTION_ENGINE_ID:
                continue
            self._project_trigger_fired(
                counts, engine, limit, projected_at)
            self._project_trigger_no_fire(
                counts, engine, limit, projected_at, now_epoch)
        self._project_learner_direction(counts, limit, projected_at)
        # Grading fills are cheap indexed updates and the settled
        # backlog is deep (every historical window already has an
        # outcome), so grading runs in batches inside one pass
        # until a batch comes back short — projection stays the
        # bounded side of the pass, grading catches up behind it.
        for _ in range(10):
            before = counts["graded"]
            self._grade_pending(counts, 5000)
            if counts["graded"] - before < 5000:
                break
        counts["projected"] = (
            counts["incumbent"] + counts["trigger_fired"]
            + counts["trigger_no_fire"] + counts["learner_direction"])
        self._sync_call_record(counts, now_epoch)
        return counts

    @staticmethod
    def _row_params(*, engine_id, asset, horizon, slug,
                    condition_id, window_start, decided_at, state,
                    state_detail, direction, entry_price,
                    probability_up, market_probability_up,
                    call_issued_at, grading_basis, source_ref,
                    evidence, projected_at) -> tuple:
        digest = hashlib.sha256(canonical(evidence).encode()).hexdigest()
        return (engine_id, scope_key(asset, horizon), asset,
                int(horizon), slug, condition_id, int(window_start),
                decided_at, state, state_detail, direction, entry_price,
                probability_up, market_probability_up, call_issued_at,
                grading_basis, source_ref, digest, canonical(evidence),
                projected_at)

    @staticmethod
    def _insert_rows(conn, rows) -> int:
        """Insert projected rows in bounded multi-row VALUES chunks.

        One statement per chunk replaces one statement per row: the
        sweep no longer holds its connection across thousands of
        single-row round trips (the connection-held warnings of
        2026-12-19). ON CONFLICT DO NOTHING semantics are unchanged;
        the return is the number of rows actually written, exactly
        what the per-row rowcount sum used to report."""
        written = 0
        slots = "(" + ",".join("?" for _ in range(20)) + ")"
        for offset in range(0, len(rows), _INSERT_CHUNK):
            chunk = rows[offset:offset + _INSERT_CHUNK]
            cur = conn.execute(
                """INSERT INTO rival_poly_tournament_rows
                   (engine_id, scope_key, asset, horizon, slug,
                    condition_id, window_start, decided_at, state,
                    state_detail, direction, entry_price, probability_up,
                    market_probability_up, call_issued_at, grading_basis,
                    source_ref, evidence_sha256, evidence_json,
                    projected_at)
                   VALUES """ + ",".join(slots for _ in chunk)
                + " ON CONFLICT(engine_id, slug) DO NOTHING",
                tuple(value for row in chunk for value in row),
            )
            written += cur.rowcount
        return written

    def _project_incumbent(self, counts, limit, projected_at):
        engine = ENGINES_BY_ID[INCUMBENT_ENGINE_ID]
        with self.store.connect() as conn:
            pairs = conn.execute(
                """SELECT d.slug AS slug, d.condition_id AS condition_id,
                          d.asset AS asset, d.horizon AS horizon,
                          d.decided_at AS decided_at,
                          d.trigger_direction AS trigger_direction,
                          d.entry_price AS entry_price,
                          d.probability_up AS probability_up,
                          d.learner_state AS learner_state,
                          d.state_detail AS state_detail,
                          d.decision AS decision,
                          d.evidence_sha256 AS decision_evidence,
                          c.window_start AS window_start,
                          c.issued_at AS call_issued_at,
                          c.market_baseline AS call_baseline,
                          c.evidence_sha256 AS call_evidence
                   FROM rival_poly_composed_decisions d
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=d.trigger_model AND c.slug=d.slug
                   LEFT JOIN rival_poly_tournament_rows t
                     ON t.engine_id=? AND t.slug=d.slug
                   WHERE t.slug IS NULL
                   ORDER BY d.decided_at, d.slug
                   LIMIT ?""",
                (engine.engine_id, int(limit)),
            ).fetchall()
        rows = []
        for row in pairs:
            state, basis, state_detail = _incumbent_state(
                row["decision"])
            if state_detail is None:
                state_detail = row["state_detail"]
            evidence = {
                "engine": engine.engine_id,
                "scope": scope_key(row["asset"], int(row["horizon"])),
                "decision": row["decision"],
                "learner_state": row["learner_state"],
                "decision_evidence_sha256": row["decision_evidence"],
                "call_evidence_sha256": row["call_evidence"],
                "source_ref": "composed_decisions",
            }
            rows.append(self._row_params(
                engine_id=engine.engine_id,
                asset=row["asset"], horizon=int(row["horizon"]),
                slug=row["slug"], condition_id=row["condition_id"],
                window_start=_window_start_of(row),
                decided_at=str(row["decided_at"]), state=state,
                state_detail=state_detail,
                direction=row["trigger_direction"],
                entry_price=row["entry_price"],
                probability_up=row["probability_up"],
                market_probability_up=row["call_baseline"],
                call_issued_at=_as_text(row["call_issued_at"]),
                grading_basis=basis, source_ref="composed_decisions",
                evidence=evidence, projected_at=projected_at))
        with self._lock, self.store.connect() as conn:
            counts["incumbent"] += self._insert_rows(conn, rows)

    def _project_trigger_fired(self, counts, engine, limit, projected_at):
        with self.store.connect() as conn:
            calls = conn.execute(
                """SELECT c.slug AS slug,
                          c.condition_id AS condition_id,
                          c.asset AS asset, c.horizon AS horizon,
                          c.window_start AS window_start,
                          c.issued_at AS issued_at,
                          c.direction AS direction,
                          c.entry_price AS entry_price,
                          c.market_baseline AS market_baseline,
                          c.evidence_sha256 AS call_evidence
                   FROM rival_poly_trigger_calls c
                   LEFT JOIN rival_poly_tournament_rows t
                     ON t.engine_id=? AND t.slug=c.slug
                   WHERE c.model=? AND t.slug IS NULL
                   ORDER BY c.window_start, c.slug
                   LIMIT ?""",
                (engine.engine_id, engine.source_model, int(limit)),
            ).fetchall()
        rows = []
        for row in calls:
            # The live entry cap binds every engine identically
            # (2026-12-30, the outside diagnosis's research-
            # variant item): a trigger call entered above the
            # cap is a capped refusal graded would-have-been —
            # the same projection the incumbent's capped
            # decisions and the learner-direction challenger
            # get — never a fire. A variant's record therefore
            # only ever counts prices a follower could actually
            # have taken under the live rules.
            entry = row["entry_price"]
            over_cap = (entry is not None
                        and float(entry) > ENTRY_PRICE_CAP)
            evidence = {
                "engine": engine.engine_id,
                "scope": scope_key(row["asset"], int(row["horizon"])),
                "model": engine.source_model,
                "variant": engine.constants_json,
                "call_evidence_sha256": row["call_evidence"],
                "source_ref": "trigger_calls",
            }
            rows.append(self._row_params(
                engine_id=engine.engine_id,
                asset=row["asset"], horizon=int(row["horizon"]),
                slug=row["slug"], condition_id=row["condition_id"],
                window_start=int(row["window_start"]),
                decided_at=str(row["issued_at"]),
                state="capped" if over_cap else "fired",
                state_detail=None, direction=row["direction"],
                entry_price=row["entry_price"],
                probability_up=None,
                market_probability_up=row["market_baseline"],
                call_issued_at=_as_text(row["issued_at"]),
                grading_basis=("would_have_been" if over_cap
                               else "call"),
                source_ref="trigger_calls",
                evidence=evidence, projected_at=projected_at))
        with self._lock, self.store.connect() as conn:
            counts["trigger_fired"] += self._insert_rows(conn, rows)

    def _project_trigger_no_fire(self, counts, engine, limit,
                                 projected_at, now_epoch):
        with self.store.connect() as conn:
            candidates = conn.execute(
                """SELECT r.slug AS slug,
                          MIN(r.window_start) AS window_start
                   FROM rival_poly_trigger_rejections r
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=r.model AND c.slug=r.slug
                   LEFT JOIN rival_poly_tournament_rows t
                     ON t.engine_id=? AND t.slug=r.slug
                   WHERE r.model=? AND c.slug IS NULL
                     AND t.slug IS NULL
                   GROUP BY r.slug
                   ORDER BY window_start, r.slug
                   LIMIT ?""",
                (engine.engine_id, engine.source_model, int(limit)),
            ).fetchall()
        eligible = []
        for candidate in candidates:
            slug = candidate["slug"]
            if slug in self._unscopable:
                continue
            parsed = parse_scope_slug(slug)
            if parsed is None \
                    or parsed[2] != int(candidate["window_start"]):
                self._unscopable.add(slug)
                counts["unscopable"] += 1
                continue
            asset, horizon, window_start = parsed
            if window_start + horizon * 60 + NO_FIRE_GRACE_S \
                    > now_epoch:
                continue  # window open; a later pass takes it
            eligible.append((slug, asset, horizon, window_start))
        # One batched lookup per chunk of eligible slugs replaces the
        # per-candidate SELECT that used to run on the write
        # connection inside the insert loop.
        rejections_by_slug: dict = {}
        with self.store.connect() as conn:
            for offset in range(0, len(eligible),
                                _REJECTION_LOOKUP_CHUNK):
                chunk = eligible[offset:offset + _REJECTION_LOOKUP_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                found = conn.execute(
                    f"""SELECT slug, recorded_at, direction,
                              reject_reason, mid_price, trigger_json
                       FROM rival_poly_trigger_rejections
                       WHERE model=? AND slug IN ({placeholders})
                       ORDER BY slug, recorded_at""",
                    (engine.source_model,
                     *(item[0] for item in chunk)),
                ).fetchall()
                for rejection in found:
                    rejections_by_slug.setdefault(
                        rejection["slug"], []).append(rejection)
        rows = []
        for slug, asset, horizon, window_start in eligible:
            rejections = rejections_by_slug.get(slug)
            if not rejections:
                continue
            terminal = None
            for rejection in rejections:
                if str(rejection["reject_reason"]).startswith(
                        "no_trigger"):
                    terminal = rejection  # at most one, by dedupe
            if terminal is not None:
                reason = "no_trigger"
            else:
                terminal = rejections[-1]
                reason = "triggered_but_rejected"
            evidence = {
                "engine": engine.engine_id,
                "scope": scope_key(asset, horizon),
                "model": engine.source_model,
                "reason": reason,
                "reject_reason": terminal["reject_reason"],
                "rejections": len(rejections),
                "mid_price": terminal["mid_price"],
                "source_ref": "trigger_rejections",
            }
            rows.append(self._row_params(
                engine_id=engine.engine_id,
                asset=asset, horizon=horizon, slug=slug,
                condition_id=None, window_start=window_start,
                decided_at=str(terminal["recorded_at"]),
                state="no_fire", state_detail=reason,
                direction=terminal["direction"],
                entry_price=None, probability_up=None,
                market_probability_up=None, call_issued_at=None,
                grading_basis="none",
                source_ref="trigger_rejections",
                evidence=evidence, projected_at=projected_at))
        with self._lock, self.store.connect() as conn:
            counts["trigger_no_fire"] += self._insert_rows(conn, rows)

    def _project_learner_direction(self, counts, limit, projected_at):
        engine = ENGINES_BY_ID[LEARNER_DIRECTION_ENGINE_ID]
        with self.store.connect() as conn:
            pairs = conn.execute(
                """SELECT c.slug AS slug,
                          c.condition_id AS condition_id,
                          c.asset AS asset, c.horizon AS horizon,
                          c.window_start AS window_start,
                          c.issued_at AS call_issued_at,
                          c.market_baseline AS call_baseline,
                          c.up_ask AS up_ask, c.down_ask AS down_ask,
                          c.evidence_sha256 AS call_evidence,
                          r.probability_up AS read_probability_up,
                          r.learner_state AS learner_state,
                          r.learner_direction AS learner_direction,
                          r.state_detail AS read_state_detail,
                          r.recorded_at AS read_recorded_at,
                          r.evidence_sha256 AS read_evidence
                   FROM rival_poly_trigger_calls c
                   JOIN rival_poly_trigger_learner_reads r
                     ON r.trigger_model=c.model AND r.slug=c.slug
                   LEFT JOIN rival_poly_tournament_rows t
                     ON t.engine_id=? AND t.slug=c.slug
                   WHERE c.model=? AND t.slug IS NULL
                   ORDER BY c.window_start, c.slug
                   LIMIT ?""",
                (engine.engine_id, BASE_TRIGGER_MODEL, int(limit)),
            ).fetchall()
        rows = []
        for row in pairs:
            direction = row["learner_direction"]
            entry = None
            if direction == "UP":
                entry = row["up_ask"]
            elif direction == "DOWN":
                entry = row["down_ask"]
            state, basis, detail = learner_direction_state(
                horizon=int(row["horizon"]),
                learner_state=row["learner_state"],
                learner_direction=direction, entry_price=entry)
            evidence = {
                "engine": engine.engine_id,
                "scope": scope_key(row["asset"], int(row["horizon"])),
                "proposer_model": BASE_TRIGGER_MODEL,
                "learner_state": row["learner_state"],
                "side_ask": entry,
                "entry_band": list(ENTRY_BAND),
                "entry_price_cap": ENTRY_PRICE_CAP,
                "read_evidence_sha256": row["read_evidence"],
                "call_evidence_sha256": row["call_evidence"],
                "source_ref": "learner_read",
            }
            rows.append(self._row_params(
                engine_id=engine.engine_id,
                asset=row["asset"], horizon=int(row["horizon"]),
                slug=row["slug"], condition_id=row["condition_id"],
                window_start=int(row["window_start"]),
                decided_at=str(row["read_recorded_at"]),
                state=state, state_detail=detail,
                direction=direction,
                entry_price=entry,
                probability_up=row["read_probability_up"],
                market_probability_up=row["call_baseline"],
                call_issued_at=_as_text(row["call_issued_at"]),
                grading_basis=basis, source_ref="learner_read",
                evidence=evidence, projected_at=projected_at))
        with self._lock, self.store.connect() as conn:
            counts["learner_direction"] += self._insert_rows(conn, rows)

    def _grade_pending(self, counts, limit):
        """Fill outcome (and net, where the row grades) on rows
        whose settlement has landed. Net is computed only for
        'call' and 'would_have_been' rows; 'none' rows take the
        outcome stamp alone so their window's settlement is on
        the record without inventing a grade.

        The pending read only admits rows whose outcome EXISTS
        in the outcomes table (slug match, direction valid,
        condition compatible — the same tests the loop below
        applies as final authority). Rows whose settlement
        never landed used to consume the per-pass limit in id
        order: the 2026-12-30 diagnosis showed a permanent
        unresolvable residue (162 rows in production, the
        oldest from Dec 3) sitting at the head of the queue —
        at 5,000 such rows every newer settled row behind them
        would starve ungraded, silently. Unresolvable rows now
        cost the grading pass nothing; they stay pending and
        are re-admitted the moment an outcome lands."""
        with self.store.connect() as conn:
            pending = conn.execute(
                """SELECT id, slug, condition_id, direction,
                          entry_price, asset, horizon,
                          call_issued_at, grading_basis
                   FROM rival_poly_tournament_rows
                   WHERE outcome IS NULL
                     AND EXISTS (
                         SELECT 1 FROM rival_polymarket_ai_outcomes o
                         WHERE o.slug =
                               rival_poly_tournament_rows.slug
                           AND o.direction IN ('UP', 'DOWN')
                           AND (o.condition_id IS NULL
                                OR rival_poly_tournament_rows.condition_id
                                   IS NULL
                                OR CAST(o.condition_id AS TEXT)
                                   = CAST(
                                       rival_poly_tournament_rows.condition_id
                                       AS TEXT)))
                   ORDER BY id
                   LIMIT ?""",
                (int(limit),),
            ).fetchall()
            if not pending:
                return
            slugs = sorted({row["slug"] for row in pending})
            placeholders = ",".join("?" for _ in slugs)
            outcomes = conn.execute(
                f"""SELECT slug, condition_id, direction
                    FROM rival_polymarket_ai_outcomes
                    WHERE slug IN ({placeholders})""",
                tuple(slugs),
            ).fetchall()
        by_slug = {row["slug"]: row for row in outcomes}
        updates = []
        for row in pending:
            outcome_row = by_slug.get(row["slug"])
            if outcome_row is None:
                continue
            if row["condition_id"] is not None \
                    and outcome_row["condition_id"] is not None \
                    and str(outcome_row["condition_id"]) \
                    != str(row["condition_id"]):
                continue
            outcome = outcome_row["direction"]
            if outcome not in ("UP", "DOWN"):
                continue
            net, fee = (None, None)
            if row["grading_basis"] in ("call", "would_have_been"):
                net, fee = _net_and_fee(
                    direction=row["direction"],
                    entry_price=row["entry_price"],
                    asset=row["asset"], horizon=int(row["horizon"]),
                    call_issued_at=row["call_issued_at"],
                    outcome=outcome)
            updates.append((row["id"], outcome, fee, net))
        # One CASE statement per chunk replaces one UPDATE per row:
        # the grading fill no longer holds its connection across
        # thousands of single-row round trips. The outcome IS NULL
        # guard is unchanged, so the summed rowcount is exactly what
        # the per-row loop used to count.
        #
        # The fee/net arms CAST their THEN parameter: on Postgres an
        # untyped parameter inside CASE resolves the whole CASE to
        # text, and assigning that text expression to a DOUBLE
        # PRECISION column raises DatatypeMismatch -- measured live
        # 2026-12-19, when every tournament sweep after the batched
        # grading deploy failed on exactly this (SQLite's loose
        # typing never raises it, so the local tests could not see
        # it). The CAST is the house pattern for CASE arms
        # (okx_history_recovery.py) and is a no-op on SQLite.
        with self._lock, self.store.connect() as conn:
            for offset in range(0, len(updates), _UPDATE_CHUNK):
                chunk = updates[offset:offset + _UPDATE_CHUNK]
                whens = " ".join("WHEN ? THEN ?" for _ in chunk)
                float_whens = " ".join(
                    "WHEN ? THEN CAST(? AS DOUBLE PRECISION)"
                    for _ in chunk)
                ids = ",".join("?" for _ in chunk)
                params: list = []
                for column in (1, 2, 3):
                    for item in chunk:
                        params.extend((item[0], item[column]))
                params.extend(item[0] for item in chunk)
                cur = conn.execute(
                    f"""UPDATE rival_poly_tournament_rows
                       SET outcome = CASE id {whens} END,
                           fee = CASE id {float_whens} END,
                           net = CASE id {float_whens} END
                       WHERE id IN ({ids}) AND outcome IS NULL""",
                    tuple(params),
                )
                counts["graded"] += cur.rowcount

    # ---- per-scope reads (never pooled) ------------------------------

    def _sync_call_record(self, counts, now_epoch):
        """Mirror the slot holder's projected row for every
        recent window into rival_call_record — the one
        authoritative record of the selected model per venue,
        coin and window that the Desk, Discord and grading
        read (the outside diagnosis's structural item,
        2026-12-30).

        The holder is resolved as of each window's open from
        the slot log, so a later promotion never rewrites who
        held a past window. Windows re-derive over a rolling
        48 hours, so a grade landing after projection reaches
        the record on a later pass; the upsert is idempotent. A window whose slot is empty —
        or whose holder projected nothing — is recorded with
        no decision fields: the absence is itself the record
        (no qualified winner, no qualified alert). Dispatch
        fields (sent_count and friends) belong to the hunt
        store and are never written here."""
        floor = int(now_epoch) - 48 * 3600
        with self.store.connect() as conn:
            holders = {
                row["scope_key"]: row["holder_engine_id"]
                for row in conn.execute(
                    """SELECT scope_key, holder_engine_id
                       FROM rival_poly_tournament_slots""",
                ).fetchall()
            }
            log: dict[str, list] = {}
            for row in conn.execute(
                """SELECT scope_key, from_holder, to_holder, at
                   FROM rival_poly_tournament_slot_log
                   ORDER BY scope_key, at, id""",
            ).fetchall():
                log.setdefault(row["scope_key"], []).append(row)
            rows = conn.execute(
                """SELECT * FROM rival_poly_tournament_rows
                   WHERE window_start >= ?
                   ORDER BY window_start, scope_key""",
                (floor,),
            ).fetchall()

            def holder_at(scope, at_text):
                entries = log.get(scope) or []
                chosen = None
                for entry in entries:
                    if entry["at"] <= at_text:
                        chosen = entry["to_holder"]
                    else:
                        break
                if chosen is not None:
                    return chosen
                if entries:
                    return entries[0]["from_holder"]
                return holders.get(scope)

            windows: dict[tuple, list] = {}
            for row in rows:
                windows.setdefault(
                    (row["scope_key"], int(row["window_start"])),
                    []).append(row)
            # The write side is diff-only (2026-12-31 fix: the
            # first version upserted every window in the 48h
            # range on every sweep — ~3,300 writes per pass held
            # one connection long enough to trip the database's
            # held-connection warnings 45 times in the first
            # hours live). In steady state only new windows and
            # newly graded ones differ, so compare against the
            # records as they stand and write just those.
            _FIELDS = (
                "slug", "condition_id", "holder_engine_id", "state",
                "state_detail", "direction", "entry_price",
                "probability_up", "decided_at", "call_issued_at",
                "grading_basis", "source_ref", "outcome", "fee",
                "net")
            existing: dict[tuple, tuple] = {}
            for row in conn.execute(
                """SELECT asset, horizon, window_start, slug,
                          condition_id, holder_engine_id, state,
                          state_detail, direction, entry_price,
                          probability_up, decided_at, call_issued_at,
                          grading_basis, source_ref, outcome, fee, net
                   FROM rival_call_record
                   WHERE venue='polymarket' AND window_start >= ?""",
                (floor,),
            ).fetchall():
                existing[(row["asset"], int(row["horizon"]),
                          int(row["window_start"]))] = tuple(
                    row[field] for field in _FIELDS)
            stamp = datetime.now(UTC).isoformat()
            pending_writes: list[tuple] = []
            for (scope, window_start), group in windows.items():
                opened = datetime.fromtimestamp(
                    window_start, UTC).isoformat()
                holder = holder_at(scope, opened)
                mine = next(
                    (r for r in group
                     if r["engine_id"] == holder), None)
                first = group[0]
                if mine is None:
                    values = (
                        "polymarket", first["asset"],
                        int(first["horizon"]), window_start,
                        None, None, holder, None, None, None,
                        None, None, None, None, None, None,
                        None, None, None, stamp)
                else:
                    values = (
                        "polymarket", mine["asset"],
                        int(mine["horizon"]), window_start,
                        mine["slug"], mine["condition_id"], holder,
                        mine["state"], mine["state_detail"],
                        mine["direction"], mine["entry_price"],
                        mine["probability_up"], mine["decided_at"],
                        mine["call_issued_at"],
                        mine["grading_basis"], mine["source_ref"],
                        mine["outcome"], mine["fee"], mine["net"],
                        stamp)
                if existing.get(
                        (values[1], values[2], values[3]),
                ) == values[4:19]:
                    continue
                pending_writes.append(values)
            if pending_writes:
                # Multi-row VALUES chunks through plain execute
                # — the house pattern for this connection (see
                # _insert_rows; one statement per row across
                # thousands of windows is what held connections
                # in the first place).
                slots = "(" + ",".join("?" for _ in range(20)) + ")"
                for offset in range(
                        0, len(pending_writes), _INSERT_CHUNK):
                    chunk = pending_writes[
                        offset:offset + _INSERT_CHUNK]
                    conn.execute(
                        """INSERT INTO rival_call_record
                           (venue, asset, horizon, window_start, slug,
                            condition_id, holder_engine_id, state,
                            state_detail, direction, entry_price,
                            probability_up, decided_at, call_issued_at,
                            grading_basis, source_ref, outcome, fee,
                            net, updated_at)
                           VALUES """
                        + ",".join(slots for _ in chunk)
                        + """ ON CONFLICT(venue, asset, horizon,
                                          window_start)
                           DO UPDATE SET
                               slug=excluded.slug,
                               condition_id=excluded.condition_id,
                               holder_engine_id=
                                   excluded.holder_engine_id,
                               state=excluded.state,
                               state_detail=excluded.state_detail,
                               direction=excluded.direction,
                               entry_price=excluded.entry_price,
                               probability_up=excluded.probability_up,
                               decided_at=excluded.decided_at,
                               call_issued_at=excluded.call_issued_at,
                               grading_basis=excluded.grading_basis,
                               source_ref=excluded.source_ref,
                               outcome=excluded.outcome,
                               fee=excluded.fee, net=excluded.net,
                               updated_at=excluded.updated_at""",
                        tuple(value for row in chunk
                              for value in row))
            counts["call_record"] += len(pending_writes)

    def scope_summary(self, scope: str, engine_id: str) -> dict:
        """One engine's record in ONE scope — the only summary
        shape this module offers. There is deliberately no
        cross-scope read: a scope's record is judged on its own
        rows or not at all."""
        self.initialize()
        asset, _, horizon = scope.partition(":")
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT state, direction, entry_price,
                          probability_up, market_probability_up,
                          outcome, net
                   FROM rival_poly_tournament_rows
                   WHERE scope_key=? AND engine_id=?
                   ORDER BY id""",
                (scope, engine_id),
            ).fetchall()
        by_state = {state: 0 for state in STATES}
        folds = {}
        for row in rows:
            by_state[row["state"]] = by_state.get(row["state"], 0) + 1
            fold = folds.setdefault(
                row["state"],
                {"graded": 0, "wins": 0, "net_sum": 0.0, "net_n": 0,
                 "call_brier": 0.0, "market_brier": 0.0, "brier_n": 0})
            if row["outcome"] not in ("UP", "DOWN"):
                continue
            fold["graded"] += 1
            if row["state"] == "fired":
                fold["wins"] += int(row["outcome"] == row["direction"])
            if row["net"] is not None:
                fold["net_sum"] += float(row["net"])
                fold["net_n"] += 1
            if row["state"] == "fired" \
                    and row["probability_up"] is not None \
                    and row["market_probability_up"] is not None:
                up = row["direction"] == "UP"
                engine_p = float(row["probability_up"]) if up \
                    else 1.0 - float(row["probability_up"])
                market_p = float(row["market_probability_up"]) if up \
                    else 1.0 - float(row["market_probability_up"])
                won = 1.0 if row["outcome"] == row["direction"] else 0.0
                fold["call_brier"] += (engine_p - won) ** 2
                fold["market_brier"] += (market_p - won) ** 2
                fold["brier_n"] += 1

        def _block(state):
            fold = folds.get(state)
            if fold is None:
                return {"graded": 0, "mean_net_cents": None}
            return {
                "graded": fold["graded"],
                "mean_net_cents": (
                    fold["net_sum"] / fold["net_n"] * 100
                    if fold["net_n"] else None),
            }

        fired = folds.get("fired", {"graded": 0, "wins": 0,
                                    "net_sum": 0.0, "net_n": 0,
                                    "call_brier": 0.0,
                                    "market_brier": 0.0, "brier_n": 0})
        return {
            "scope": scope, "asset": asset,
            "horizon": int(horizon) if horizon else None,
            "engine": engine_id,
            "rows": len(rows), "by_state": by_state,
            "fired_graded": fired["graded"], "fired_wins": fired["wins"],
            "fired_mean_net_cents": (
                fired["net_sum"] / fired["net_n"] * 100
                if fired["net_n"] else None),
            "fired_call_brier": (
                fired["call_brier"] / fired["brier_n"]
                if fired["brier_n"] else None),
            "fired_market_brier": (
                fired["market_brier"] / fired["brier_n"]
                if fired["brier_n"] else None),
            "fired_brier_paired_n": fired["brier_n"],
            "vetoed": _block("vetoed"),
            "skipped": _block("skipped"),
            "capped": _block("capped"),
        }

    # ---- reconciliation ----------------------------------------------

    def reconcile_incumbent(self) -> dict:
        """Prove the incumbent's unified rows against the Phase 0
        split, recomputed live from the source tables with the
        Phase 0 method (decisions joined to outcomes and trigger
        calls; net = payout - entry - scheduled fee on the call's
        issuance stamp). Per scope: settled agree count and net
        sum, graded veto count and would-be net sum, graded skip
        count and would-be net sum — row side vs source side.
        Counts must match exactly; net sums within 1e-6 (float
        fold order differs)."""
        self.initialize()
        tolerance = 1e-6
        source: dict = {}
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT d.decision AS decision, d.asset AS asset,
                          d.horizon AS horizon,
                          d.trigger_direction AS trigger_direction,
                          d.entry_price AS entry_price,
                          o.direction AS outcome,
                          c.issued_at AS call_issued_at
                   FROM rival_poly_composed_decisions d
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=d.slug
                     AND o.condition_id=d.condition_id
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=d.trigger_model AND c.slug=d.slug
                   WHERE d.decision IN ('agree','veto','skip')""",
            ).fetchall()
            projected = conn.execute(
                """SELECT scope_key, state, COUNT(*) AS n,
                          SUM(net) AS net_sum
                   FROM rival_poly_tournament_rows
                   WHERE engine_id=? AND outcome IS NOT NULL
                     AND state IN ('fired','vetoed','skipped')
                   GROUP BY scope_key, state""",
                (INCUMBENT_ENGINE_ID,),
            ).fetchall()
        for row in rows:
            if row["outcome"] not in ("UP", "DOWN"):
                continue
            net, _fee = _net_and_fee(
                direction=row["trigger_direction"],
                entry_price=row["entry_price"], asset=row["asset"],
                horizon=int(row["horizon"]),
                call_issued_at=row["call_issued_at"],
                outcome=row["outcome"])
            if net is None:
                continue
            key = scope_key(row["asset"], int(row["horizon"]))
            state = {"agree": "fired", "veto": "vetoed",
                     "skip": "skipped"}[row["decision"]]
            block = source.setdefault(key, {}).setdefault(
                state, {"n": 0, "net_sum": 0.0})
            block["n"] += 1
            block["net_sum"] += net
        row_side: dict = {}
        for row in projected:
            row_side.setdefault(row["scope_key"], {})[row["state"]] = {
                "n": int(row["n"]),
                "net_sum": float(row["net_sum"] or 0.0)}
        scopes = {}
        all_match = True
        for asset, horizon in SCOPES:
            key = scope_key(asset, horizon)
            entry = {"match": True}
            for state in ("fired", "vetoed", "skipped"):
                src = source.get(key, {}).get(
                    state, {"n": 0, "net_sum": 0.0})
                got = row_side.get(key, {}).get(
                    state, {"n": 0, "net_sum": 0.0})
                same = src["n"] == got["n"] and abs(
                    src["net_sum"] - got["net_sum"]) <= tolerance
                entry[state] = {
                    "source_n": src["n"], "rows_n": got["n"],
                    "source_net_sum": src["net_sum"],
                    "rows_net_sum": got["net_sum"], "match": same}
                entry["match"] = entry["match"] and same
            scopes[key] = entry
            all_match = all_match and entry["match"]
        return {"engine": INCUMBENT_ENGINE_ID, "all_match": all_match,
                "scopes": scopes,
                "as_of": datetime.now(UTC).isoformat()}


def _window_start_of(decision_row) -> int:
    """The incumbent row's window start: the joined trigger
    call's window_start when the call is on record; the slug's
    own suffix otherwise (a decision cannot exist without its
    call in practice — the fallback keeps the row writable and
    says so in its evidence chain, call hash None)."""
    try:
        value = decision_row["window_start"]
    except (KeyError, IndexError):
        value = None
    if value is not None:
        return int(value)
    parsed = parse_scope_slug(decision_row["slug"])
    return parsed[2] if parsed is not None else 0


def _as_text(value):
    return None if value is None else str(value)
