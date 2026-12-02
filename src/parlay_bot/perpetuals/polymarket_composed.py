"""Slice S5 — the composed engine in shadow.

One call-maker, composed from the two proven parts:

- WHEN: the Desk trigger (base variant ``polymarket-desk-trigger-v1``)
  proposes a candidate — (window, travelled side, entry ask) — exactly
  as it already fires in the S1/S1b challenger ledger.
- WHICH WAY: the full-context learner (``polymarket-fullcontext-
  logistic-v1``) decides direction, from the S2 learner read recorded
  at that same fire (``polymarket_trigger_measurement``).

Composition rule (settled in the rebuild plan): a call issues only in
the learner's direction. When the learner's direction disagrees with
the travelled side, the trigger's cheapness premise does not transfer
to the other side — the candidate is recorded as a **veto**, never a
flipped call. A veto is a first-class row in this ledger, part of the
denominator.

Cold-state honesty: while a scope's learner is under its label floor,
its S2 read is ``cold``. A cold read is NOT agreement and issues NO
veto — the decision is recorded as ``cold``, explicitly, so the
composed record never silently treats an untrained read as a decision.
Reads in any other non-ok state (no_weights / missing_features /
error) record ``unavailable`` decisions the same way. Only ``ok``
reads produce agree/veto decisions.

Shadow only: this module writes its own table, graded on
``rival_polymarket_ai_outcomes`` exactly like the trigger challenger
(market price at issuance is the baseline; RivaL's scheduled fee), and
is never wired into ``selected()`` or any presented call. ``promoted``
is always False. Two flags govern it (Settings):

- ``RIVAL_COMPOSED_ENGINE_ENABLED`` — the kill switch for shadow
  composition itself (the bot records nothing while it is off).
- ``RIVAL_COMPOSED_ENGINE_CALLMAKER`` — stays False through S5; the
  S6 cutover flips it. Flipping it is the cutover, not a deploy.

Exactly-once: one decision per (proposer, slug), enforced by the
table's UNIQUE key and insert-on-conflict-do-nothing, keyed to the
S2 read — a decision row cannot exist without its learner read
behind it, because composition reads the read row (and the trigger
call row it joins) out of the ledger and chains both evidence hashes
into its own.

Slice S5b: each decision also carries its read's ``provenance``
(``read_provenance``). A decision composed from an ``ingest_asof``
read (a watcher-origin or orphaned fire whose fire-moment inputs
were never recorded) is an ``unavailable`` decision whose provenance
says why — never dressed up as a fire-moment judgment.
"""
from __future__ import annotations

import hashlib
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_trigger import MODEL as PROPOSER_MODEL
from parlay_bot.perpetuals.polymarket_trigger import _table_columns

MODEL = "polymarket-composed-engine-v1"
DECISIONS = ("agree", "veto", "cold", "unavailable")


def decide(*, learner_state: str, learner_direction,
           trigger_direction: str) -> str:
    """The composition rule as a pure function of one S2 read.

    Only an ``ok`` read decides: same direction as the proposal is an
    agreement, the opposite direction is a veto (never a flip). A
    ``cold`` read is recorded as ``cold`` — no agreement, no veto.
    Every other state is ``unavailable``."""
    if learner_state == "ok":
        return "agree" if learner_direction == trigger_direction else "veto"
    if learner_state == "cold":
        return "cold"
    return "unavailable"


class PolymarketComposedEngine:
    """The composed engine's own ledger: one decision per base-variant
    trigger fire, derived from that fire's S2 learner read."""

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
                        rival_poly_composed_decisions (
                        id {auto_id},
                        model TEXT NOT NULL,
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        decided_at TEXT NOT NULL,
                        read_recorded_at TEXT NOT NULL,
                        trigger_direction TEXT NOT NULL,
                        entry_price DOUBLE PRECISION,
                        learner_model TEXT NOT NULL,
                        learner_state TEXT NOT NULL,
                        state_detail TEXT,
                        probability_up DOUBLE PRECISION,
                        learner_direction TEXT,
                        weights_sha256 TEXT, weights_updates INTEGER,
                        decision TEXT NOT NULL,
                        read_provenance TEXT,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_composed_decisions_slug
                        ON rival_poly_composed_decisions(slug);
                """)
                if "read_provenance" not in _table_columns(
                        conn, backend, "rival_poly_composed_decisions"):
                    # S5b additive migration, then backfill from the
                    # joined read: every pre-S5b read is fire_moment,
                    # and the join states each row's own truth.
                    conn.execute(
                        "ALTER TABLE rival_poly_composed_decisions "
                        "ADD COLUMN read_provenance TEXT")
                    if "provenance" in _table_columns(
                            conn, backend,
                            "rival_poly_trigger_learner_reads"):
                        conn.execute(
                            """UPDATE rival_poly_composed_decisions
                               SET read_provenance=(
                                   SELECT r.provenance
                                   FROM rival_poly_trigger_learner_reads r
                                   WHERE r.trigger_model=
                                             rival_poly_composed_decisions
                                                 .trigger_model
                                     AND r.slug=
                                             rival_poly_composed_decisions
                                                 .slug)
                               WHERE read_provenance IS NULL""")
            self._initialized = True

    # ---- composition -------------------------------------------------

    def _compose_row(self, read, call) -> str | None:
        """Write the one decision for a (read, call) pair. Returns the
        decision, or None when the pair was already composed (the
        exactly-once dedupe). The proposal of record is the trigger
        call row; the direction judge of record is the S2 read row;
        both evidence hashes are chained into the decision's own."""
        decision = decide(
            learner_state=read["learner_state"],
            learner_direction=read["learner_direction"],
            trigger_direction=call["direction"])
        # Reads written before provenance existed are fire-moment
        # reads by construction (the observer was the only writer).
        try:
            provenance = read["provenance"] or "fire_moment"
        except (KeyError, IndexError):
            provenance = "fire_moment"
        stamp = datetime.now(UTC)
        evidence = canonical({
            "model": MODEL, "trigger_model": read["trigger_model"],
            "slug": read["slug"], "condition_id": read["condition_id"],
            "trigger_direction": call["direction"],
            "entry_price": call["entry_price"],
            "issued_at": str(call["issued_at"]),
            "read_recorded_at": str(read["recorded_at"]),
            "read_provenance": provenance,
            "read_evidence_sha256": read["evidence_sha256"],
            "call_evidence_sha256": call["evidence_sha256"],
            "learner_model": LEARNER_MODEL,
            "learner_state": read["learner_state"],
            "state_detail": read["state_detail"],
            "probability_up": read["probability_up"],
            "learner_direction": read["learner_direction"],
            "weights_sha256": read["weights_sha256"],
            "weights_updates": read["weights_updates"],
            "decision": decision,
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_composed_decisions
                   (model,trigger_model,slug,condition_id,asset,horizon,
                    resolution_source,decided_at,read_recorded_at,
                    trigger_direction,entry_price,learner_model,
                    learner_state,state_detail,probability_up,
                    learner_direction,weights_sha256,weights_updates,
                    decision,read_provenance,evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (MODEL, read["trigger_model"], read["slug"],
                 read["condition_id"], read["asset"],
                 int(read["horizon"]), read["resolution_source"],
                 stamp.isoformat(), str(read["recorded_at"]),
                 call["direction"], call["entry_price"], LEARNER_MODEL,
                 read["learner_state"], read["state_detail"],
                 read["probability_up"], read["learner_direction"],
                 read["weights_sha256"], read["weights_updates"],
                 decision, provenance, digest, evidence),
            )
        return decision if cur.rowcount > 0 else None

    def _pair_for_slug(self, slug: str):
        with self.store.connect() as conn:
            read = conn.execute(
                """SELECT * FROM rival_poly_trigger_learner_reads
                   WHERE trigger_model=? AND slug=?""",
                (PROPOSER_MODEL, slug),
            ).fetchone()
            if read is None:
                return None, None
            call = conn.execute(
                """SELECT * FROM rival_poly_trigger_calls
                   WHERE model=? AND slug=?""",
                (PROPOSER_MODEL, slug),
            ).fetchone()
        return read, call

    def compose_for_slug(self, slug: str) -> str | None:
        """Compose the decision for one base-variant fire, from its
        recorded S2 read. Returns the decision; ``no_read`` when the
        fire has no learner read behind it (nothing is written — a
        composed row may not exist without its read); None when the
        decision already exists."""
        self.initialize()
        read, call = self._pair_for_slug(slug)
        if read is None:
            return "no_read"
        if call is None:
            return "no_call"
        return self._compose_row(read, call)

    def compose_pending(self, *, limit: int = 5000) -> dict:
        """Replay: compose every base-variant S2 read that has no
        decision yet (the S2 backlog, watcher-raced fires, restarts).
        Deterministic — a decision is a pure function of the recorded
        read and call, so replay reproduces exactly what live
        composition would have written. Returns counts by decision."""
        self.initialize()
        with self.store.connect() as conn:
            pairs = conn.execute(
                """SELECT r.slug AS read_slug
                   FROM rival_poly_trigger_learner_reads r
                   LEFT JOIN rival_poly_composed_decisions d
                     ON d.trigger_model=r.trigger_model AND d.slug=r.slug
                   WHERE r.trigger_model=? AND d.slug IS NULL
                   ORDER BY r.recorded_at LIMIT ?""",
                (PROPOSER_MODEL, int(limit)),
            ).fetchall()
        counts = {decision: 0 for decision in DECISIONS}
        counts["composed"] = 0
        for row in pairs:
            result = self.compose_for_slug(row["read_slug"])
            if result in counts:
                counts[result] += 1
                counts["composed"] += 1
        return counts

    # ---- proof + record ----------------------------------------------

    def coverage(self) -> dict:
        """The join proof, counted on the ledger itself: base-variant
        trigger calls, their S2 learner reads, and this engine's
        decisions, with every gap named."""
        self.initialize()
        with self.store.connect() as conn:
            def count(sql, params=(PROPOSER_MODEL,)):
                return int(conn.execute(sql, params).fetchone()["n"])
            base_calls = count(
                "SELECT COUNT(*) AS n FROM rival_poly_trigger_calls "
                "WHERE model=?")
            base_reads = count(
                "SELECT COUNT(*) AS n FROM "
                "rival_poly_trigger_learner_reads WHERE trigger_model=?")
            decisions = count(
                "SELECT COUNT(*) AS n FROM rival_poly_composed_decisions "
                "WHERE trigger_model=?")
            calls_without_read = count(
                """SELECT COUNT(*) AS n FROM rival_poly_trigger_calls c
                   LEFT JOIN rival_poly_trigger_learner_reads r
                     ON r.trigger_model=c.model AND r.slug=c.slug
                   WHERE c.model=? AND r.slug IS NULL""")
            reads_without_decision = count(
                """SELECT COUNT(*) AS n FROM
                     rival_poly_trigger_learner_reads r
                   LEFT JOIN rival_poly_composed_decisions d
                     ON d.trigger_model=r.trigger_model AND d.slug=r.slug
                   WHERE r.trigger_model=? AND d.slug IS NULL""")
            reads_without_call = count(
                """SELECT COUNT(*) AS n FROM
                     rival_poly_trigger_learner_reads r
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=r.trigger_model AND c.slug=r.slug
                   WHERE r.trigger_model=? AND c.slug IS NULL""")
            decisions_without_read = count(
                """SELECT COUNT(*) AS n FROM rival_poly_composed_decisions d
                   LEFT JOIN rival_poly_trigger_learner_reads r
                     ON r.trigger_model=d.trigger_model
                    AND r.slug=d.slug
                   WHERE d.trigger_model=? AND r.slug IS NULL""")
            reads_by_provenance = {}
            if "provenance" in _table_columns(
                    conn, self.store.database.backend,
                    "rival_poly_trigger_learner_reads"):
                for row in conn.execute(
                        """SELECT provenance, COUNT(*) AS n
                           FROM rival_poly_trigger_learner_reads
                           WHERE trigger_model=?
                           GROUP BY provenance""",
                        (PROPOSER_MODEL,)).fetchall():
                    reads_by_provenance[str(row["provenance"])] = \
                        int(row["n"])
        return {
            "proposer_model": PROPOSER_MODEL,
            "base_trigger_calls": base_calls,
            "base_learner_reads": base_reads,
            "composed_decisions": decisions,
            "calls_without_read": calls_without_read,
            "reads_without_decision": reads_without_decision,
            "reads_without_call": reads_without_call,
            "decisions_without_read": decisions_without_read,
            "reads_by_provenance": reads_by_provenance,
        }

    def summary(self, *, callmaker: bool = False) -> dict:
        """The composed engine's own record — never pooled with the
        challenger variants or v3. Agreed decisions grade as the
        engine's calls through the trigger challenger's own path:
        terminal outcome from ``rival_polymarket_ai_outcomes``, net =
        payout − entry − RivaL's scheduled fee, baseline = the market
        price at issuance carried on the trigger call row. Vetoed
        candidates grade as evidence only (what the trigger alone
        would have netted), never as engine calls."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT d.*, o.direction AS outcome,
                          c.issued_at AS call_issued_at,
                          c.market_baseline AS call_baseline
                   FROM rival_poly_composed_decisions d
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=d.slug AND o.condition_id=d.condition_id
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=d.trigger_model AND c.slug=d.slug"""
            ).fetchall()
        by_decision = {decision: 0 for decision in DECISIONS}
        by_state: dict = {}
        for row in rows:
            by_decision[row["decision"]] = \
                by_decision.get(row["decision"], 0) + 1
            by_state[row["learner_state"]] = \
                by_state.get(row["learner_state"], 0) + 1

        def grade(selected):
            graded = wins = 0
            nets = []
            call_brier = market_brier = 0.0
            brier_n = 0
            for row in selected:
                outcome = row["outcome"]
                if outcome not in ("UP", "DOWN"):
                    continue
                graded += 1
                won = outcome == row["trigger_direction"]
                wins += int(won)
                issued = datetime.fromisoformat(str(row["call_issued_at"]))
                rate = polymarket_scheduled_fee_rate(
                    asset=row["asset"], horizon=int(row["horizon"]),
                    issued_at=issued)
                entry = float(row["entry_price"])
                nets.append((1.0 if won else 0.0) - entry
                            - polymarket_fee(entry, rate))
                if row["call_baseline"] is not None:
                    y = 1.0 if outcome == "UP" else 0.0
                    p = 1.0 if row["trigger_direction"] == "UP" else 0.0
                    call_brier += (p - y) ** 2
                    market_brier += (float(row["call_baseline"]) - y) ** 2
                    brier_n += 1
            return {
                "graded": graded, "wins": wins,
                "pending": len(selected) - graded,
                "after_fee_mean_net_cents": (
                    sum(nets) / len(nets) * 100 if nets else None),
                "call_brier": call_brier / brier_n if brier_n else None,
                "market_baseline_brier": (
                    market_brier / brier_n if brier_n else None),
            }

        agrees = [row for row in rows if row["decision"] == "agree"]
        vetoes = [row for row in rows if row["decision"] == "veto"]
        agreed_grade = grade(agrees)
        vetoed_grade = grade(vetoes)
        return {
            "model": MODEL,
            "proposer_model": PROPOSER_MODEL,
            "learner_model": LEARNER_MODEL,
            "decisions": len(rows),
            "by_decision": by_decision,
            "by_learner_state": by_state,
            "agrees": len(agrees),
            "agreed_graded": agreed_grade["graded"],
            "agreed_wins": agreed_grade["wins"],
            "agreed_pending": agreed_grade["pending"],
            "agreed_after_fee_mean_net_cents":
                agreed_grade["after_fee_mean_net_cents"],
            "agreed_call_brier": agreed_grade["call_brier"],
            "agreed_market_baseline_brier":
                agreed_grade["market_baseline_brier"],
            "vetoes": len(vetoes),
            "vetoed_graded": vetoed_grade["graded"],
            "vetoed_would_be_after_fee_mean_net_cents":
                vetoed_grade["after_fee_mean_net_cents"],
            "coverage": self.coverage(),
            "promoted": False,
            "callmaker": bool(callmaker),
        }
