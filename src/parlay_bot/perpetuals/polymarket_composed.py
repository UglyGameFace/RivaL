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

The skip decision (rectification build 2): an ``ok`` read that agrees
with the proposal is still not automatically a call. The engine
prices the agreement with the learner's own probability — edge =
side probability − entry price − the venue's scheduled fee — and
when that edge is at or below ``COMPOSED_SKIP_MIN_EDGE`` (the
zero-edge baseline), the decision is recorded as ``skip`` instead of
``agree``: a first-class row in this ledger, part of the denominator,
carrying the probability, entry, fee, and edge in its evidence, and
paper-graded against settlement exactly like a veto (what the call
would have netted). A skip is a recorded decision, not a suppressed
row; while the callmaker flag is False it suppresses nothing live.
The skip judges only agreements — a disagreement is a veto at any
edge, and an agreement whose edge cannot be computed (missing
probability or entry) stays an ``agree`` with the absence visible in
its evidence, never a fabricated skip.

The entry-price cap (adopted 2026-12-18): an agreement that clears
every rule above is still not automatically a call while the cap is
enabled — when its entry price is above ``COMPOSED_ENTRY_PRICE_CAP``
($0.75) the decision is recorded as ``capped`` instead of ``agree``:
a first-class row in this ledger, part of the denominator, carrying
the entry price and the cap in its evidence, and paper-graded
against settlement exactly like a skip (what the refused call would
have netted). The threshold and the rule were frozen by a
pre-registered shadow test (2026-12-16); its first prospective read
(2026-12-18, 751 settled agrees) passed all four bar legs — the
capped set (entry <= $0.75) netted +0.99¢/call and +$4.67 total
against −0.05¢/call and −$0.36 for all agrees. The cap judges only
agreements that already cleared the skip rule, so a ``capped`` row
is exactly a would-be agree refused on price alone; an agreement
with no recorded entry price is never capped. The cap is governed
by ``RIVAL_COMPOSED_ENTRY_PRICE_CAP_ENABLED``; while it is off,
composition is exactly what it was before the cap existed.

The big-gap fallback (owner-approved 2026-12-23): while the
PolyBolt Chainlink TWAP stream is refused, a fire's primary read
dies as ``missing_features`` /
``no_oracle_reference:stream_not_ready`` and composition records
``unavailable`` — the state that has silenced the engine since
2026-12-21. While ``RIVAL_COMPOSED_BIGGAP_FALLBACK_ENABLED`` is on,
composition consults the composite shadow's recorded recomputation
of the SAME fire (``polymarket_composite_shadow``): in that state
the bot's live path records the shadow first, and the replay sweep
defers a refusal read until its shadow row exists (or the bounded
defer window lapses) — so whichever composer reaches the read, its
shadow row is there to consult (the two-sided guarantee the
2026-12-24 sweep-race miss proved necessary): when the shadow's
decision is ``agree`` and its fired gap —
|distance_pct| of the composite against the strike — exceeds
``BIGGAP_FALLBACK_MIN_GAP_BP`` (25 bp, above the composite's worst
measured deviation from the index, 21.7 bp), the decision is
written ONCE as a live ``agree`` on the shadow's read — its
probability, direction and weights — carrying
``composite_fallback_biggap`` at the head of its state_detail and
the fallback's full provenance in its evidence, so the fallback
set stays separable from primary-fired calls forever. The decision
is written in its final form by composition itself, never upgraded
after the fact, so every downstream reader (Desk, tournament,
grading) sees exactly one decision per fire, exactly as for a
primary fire. The fallback can only trigger on the stream-refusal
state: a primary read that produced any other outcome composes
exactly as before, and with the flag off composition is exactly
what it was before the fallback existed. A declined consult is
not silent: whenever either mode consults and does not promote,
the composed row's evidence carries a ``fallback_consult``
block — the outcome (no shadow row, a non-agree shadow, no
recorded gap, a gap at or below the line, a direction
mismatch, a read failure) and, where known, the shadow's
decision and the fired gap — so an armed fallback that
correctly held is visibly different from one that never ran.
(Added 2026-12-27, after the composite-primary stand-down's
7+ hours of correct below-line declines proved
indistinguishable from a dead fallback.)

The composite-primary mode (owner-ordered 2026-12-24): while
``RIVAL_COMPOSED_COMPOSITE_PRIMARY_ENABLED`` is on, the composite
shadow is the engine's caller of record for exactly as long as
the stream stays refused. In the same stream-refusal state, ANY
shadow agreement for the fire — at any fired gap, no minimum —
is written once as the live ``agree`` on the shadow's read,
carrying ``composite_primary`` at the head of its state_detail
and the same evidence block (its ``min_gap_bp`` is null: no line
applies), so the set stays separable from primary-fired calls
and from big-gap fallback calls forever. The big-gap fallback is
subsumed while this mode is on (its >25 bp agreements are a
subset of any-gap agreements); with this mode off and the
fallback on, composition is exactly the big-gap fallback; with
both off, exactly what it was before the fallback existed. The
mode is structural stand-down: it engages only on a primary read
that died on the refused stream, so a returning stream takes
over automatically and the mode never fires. A shadow decision
other than ``agree`` — skip, veto, capped, unavailable — never
becomes a call under either mode: the composed row stays
``unavailable``. The shadow's ``capped`` is the entry-price
cap's own enforcement (its ``decide`` runs under the same cap
flag), so an over-cap agreement can never reach this consult as
an ``agree``.

The near-tie refusal (owner-ordered 2026-12-24, the same day):
while ``RIVAL_COMPOSED_COMPOSITE_PRIMARY_MIN_GAP_BP`` is above
zero, a composite-primary promotion whose fired gap is under
that line is refused — the composed row is written as the
primary read's own ``unavailable``, carrying
``composite_primary_refused_neartie`` at the head of its
state_detail and the refused agreement's gap and provenance in
its evidence, so every refusal stays countable and the shadow
keeps grading the would-be call. The measured basis: the
free-price record's sub-3 bp calls lost money on every read
(15-for-30 at -7.50c/call first, 48 calls at -2.97c/call
pooled, -2.25c/call on the 2026-12-24 rough day) while calls at
or above 3 bp earned (+7.79c/call pooled). The refusal applies
only to composite-primary promotions: the big-gap fallback
keeps its own 25 bp line, and the primary path — whose own
small-gap calls were its biggest profit band on volume — is
untouched. At zero the mode is exactly the any-gap behaviour
above.

This module writes its own table, graded on
``rival_polymarket_ai_outcomes`` exactly like the trigger challenger
(market price at issuance is the baseline; RivaL's scheduled fee).
``promoted`` is always False. Three flags govern it (Settings):

- ``RIVAL_COMPOSED_ENGINE_ENABLED`` — the kill switch for shadow
  composition itself (the bot records nothing while it is off).
- ``RIVAL_COMPOSED_ENTRY_PRICE_CAP_ENABLED`` — the entry-price
  cap: while True, agreements priced above $0.75 are recorded as
  ``capped``, never presented as calls.
- ``RIVAL_COMPOSED_ENGINE_CALLMAKER`` — the S6 cutover. While False
  (all of S5) the engine is shadow only: it is never wired into
  ``selected()`` or any presented call and its decisions suppress
  nothing live. While True, the presentation surfaces consult this
  ledger through ``decision_for_window``: only an ``agree`` decision
  is presented as a call, labeled PROVING with the engine's standing
  record (``proving_note``) until the unchanged promotion gate
  passes. Recording is identical either way — the flag changes who
  makes the presented calls, never what is recorded, never the gate.

Correction 2 (owner-adopted 2026-12-08) governs that presentation:
the standing note names the gate leg the engine has not passed, and
presentation carries an automatic off-ramp — ``presentation_state``
reads the running mean net on the last ``PRESENTATION_WINDOW``
settled agreements, and while that mean is negative (or the standing
cannot be read, or fewer than that many outcomes have settled)
presentation is off and both surfaces present nothing. The
off-ramp guards presentation only; recording and the promotion
gate itself are untouched by it.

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
import logging
import math
import threading
import time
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
from parlay_bot.storage.query_scope import no_parallel_queries

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-composed-engine-v1"
DECISIONS = ("agree", "veto", "skip", "cold", "unavailable", "capped")

# Rows per fetchmany chunk when summary() stream-folds the decisions
# ledger (the house chunk size for streamed reads).
SUMMARY_FETCH_CHUNK = 2000

# The label a presented call carries while the engine is the
# call-maker but has not passed the promotion gate (plan S6: before
# the gate passes, its calls are the presented calls labeled PROVING
# with their standing record).
PRESENTED_LABEL = "Composed engine · PROVING"

# Presentation surfaces render far more often than the standing
# record changes; the summary behind proving_note() is cached on the
# engine instance for this long.
_STANDING_TTL_SECONDS = 120.0

# Correction 2's presentation terms, in one number: the presenter of
# record must hold at least this many settled outcomes, and its
# presentation ends automatically when the running mean net on the
# last this-many settled agreements turns negative. The same 150 is
# the promotion gate's settled-outcomes floor.
PRESENTATION_WINDOW = 150


def _unpassed_gate_leg(record: dict) -> str | None:
    """The first promotion-gate leg the composed record has not
    passed, derived from ``summary()``'s own fields in the gate's
    order — settled outcomes, then calibration, then after-cost net.

    Calibration is judged on the summary's own Brier pair: the
    engine's agreed-call probability Brier (its stated probability
    for the called side) must beat the market baseline's on the
    same paired rows, and an unreadable pair has not passed. The
    direction error rate is not a Brier and never judges this leg. ``summary()`` exposes no
    day-count or quote-coverage read for this engine, so when every
    exposed leg passes this returns None and the standing note keeps
    the generic unpassed wording rather than inventing a leg."""
    if int(record["agreed_graded"]) < PRESENTATION_WINDOW:
        return "settled outcomes"
    call_brier = record["agreed_call_brier"]
    market_brier = record["agreed_market_baseline_brier"]
    if (call_brier is None or market_brier is None
            or float(call_brier) >= float(market_brier)):
        return "calibration"
    mean = record["agreed_after_fee_mean_net_cents"]
    if mean is None or float(mean) <= 0:
        return "after-cost net"
    return None


def presents(decision: str | None) -> bool:
    """The S6 presentation gate as a pure function of one decision:
    only an ``agree`` is ever presented as a call. A veto, a skip, a
    cold or unavailable decision — and no decision at all — present
    nothing."""
    return decision == "agree"

# Consecutive unavailable decisions on one stream (asset, horizon)
# that surface a problem-log alert, and every multiple of it after
# (audit faults #1/#2 follow-up, 2026-12-15): the BTC/ETH 5m outage
# ran nine straight windows in silence because nothing counted the
# streak. The alert is a WARNING under this module's logger, which
# the problem log rolls up per stream via the problem_group extra.
UNAVAILABLE_STREAK_ALERT = 3

# The skip threshold: an agreement whose after-fee edge (learner side
# probability − entry − scheduled fee) is at or below this is
# recorded as a skip, not an agree. Zero is the baseline rule — the
# engine does not take calls its own model prices as losers. Any
# value above zero is a selectivity decision for the owner, not for
# this constant to smuggle in.
COMPOSED_SKIP_MIN_EDGE = 0.0

# The entry-price cap: an agreement whose entry price is above this
# is refused — recorded as a ``capped`` decision, never an agree —
# while the cap is enabled. Frozen at $0.75 by the pre-registered
# shadow test (2026-12-16) whose first prospective read passed all
# four bar legs on 2026-12-18; the threshold is the tested rule,
# not a tuning knob.
COMPOSED_ENTRY_PRICE_CAP = 0.75

# The big-gap fallback (owner-approved 2026-12-23): the fired gap a
# composite-shadow agreement must exceed before the fallback may
# write it as a live call while the primary TWAP stream is down.
# 25 bp sits above the composite's worst measured deviation from
# the Chainlink index (21.7 bp; median 3.8, p90 9.4 — the 2026-12-23
# backup-feed investigation), so a fallback call fires only where
# the composite's own error cannot account for the gap. The
# historical band above this line: 514 calls, +8.47¢/call, 85% won.
# Frozen as the approved rule, not a tuning knob.
BIGGAP_FALLBACK_MIN_GAP_BP = 25.0

# The provenance marker at the head of a fallback decision's
# state_detail, followed by the primary read's own detail — anyone
# can split fallback calls from primary calls on this prefix
# forever. And the primary state_detail the fallback keys on: the
# PolyBolt stream refusal in force since 2026-12-21.
BIGGAP_FALLBACK_MARKER = "composite_fallback_biggap"
BIGGAP_FALLBACK_PRIMARY_DETAIL = "no_oracle_reference:stream_not_ready"

# The composite-primary mode (owner-ordered 2026-12-24): the
# marker at the head of a composite-primary decision's
# state_detail, followed by the primary read's own detail — the
# same separable-forever contract as the fallback's marker, on
# its own prefix, so the three call sets (primary-fired,
# big-gap fallback, composite-primary) split on state_detail
# prefixes alone. The mode keys on the same stream-refusal
# primary detail as the fallback (BIGGAP_FALLBACK_PRIMARY_DETAIL
# names the state, not the mode) and applies no gap line: any
# shadow agreement carries the call.
COMPOSITE_PRIMARY_MARKER = "composite_primary"

# The near-tie refusal (owner-ordered 2026-12-24): the marker at
# the head of a refused promotion's state_detail, followed by the
# primary read's own detail — the same separable-forever contract
# as the other markers, on its own prefix, so refused promotions
# count on the prefix alone and never mix with calls actually
# made (composite_primary), fallback calls
# (composite_fallback_biggap), or plain unavailables.
COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER = (
    "composite_primary_refused_neartie")

# How long the replay sweep (``compose_pending``) defers a
# stream-refusal read whose composite-shadow row has not landed
# yet. In that one state the bot's live path records the shadow
# BEFORE composing, but the shadow step can take minutes — its
# notice refresh waits out Gamma's strike publication on a
# hard-bounded 120 s budget, plus a final fetch, the composite
# snapshot and the write (~180 s worst case) — while the sweep
# replays pending reads every 120 s. Without this deferral the
# sweep composes the read first, the fallback's consult finds no
# shadow row, stands down fail-safe, and the one qualifying call
# shape is written as a plain ``unavailable``, final, because
# composition is write-once: the 2026-12-24 miss of
# eth-updown-1h-1798077600 (shadow agree at 31.7 bp; the composed
# row was written 51 s after its read, 29 s before its shadow
# row). 300 s clears the shadow step's bounded worst case with
# headroom. A refusal read whose shadow row never lands (the live
# task died mid-flight; a restart straddled the fire) is released
# by age and composes on the primary read alone, exactly as it
# would have before the fallback existed — deferral can delay a
# refusal decision by minutes, never lose one.
BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS = 300.0


def decide(*, learner_state: str, learner_direction,
           trigger_direction: str, edge: float | None = None,
           entry_price: float | None = None,
           price_cap_enabled: bool = False) -> str:
    """The composition rule as a pure function of one S2 read.

    Only an ``ok`` read decides: same direction as the proposal is an
    agreement, the opposite direction is a veto (never a flip). An
    agreement whose after-fee ``edge`` is at or below
    ``COMPOSED_SKIP_MIN_EDGE`` is a ``skip`` instead — the engine
    declining a call its own model prices as a loser. ``edge=None``
    (not computable from the recorded read/call) leaves the agreement
    standing. An agreement that clears the skip rule is a ``capped``
    decision instead while the entry-price cap is enabled and its
    ``entry_price`` is above ``COMPOSED_ENTRY_PRICE_CAP`` — the
    engine refusing a call on price alone; an entry at exactly the
    cap stands, and a missing entry price is never capped. A ``cold``
    read is recorded as ``cold`` — no agreement, no veto, no skip.
    Every other state is ``unavailable``."""
    if learner_state == "ok":
        if learner_direction != trigger_direction:
            return "veto"
        if edge is not None and edge <= COMPOSED_SKIP_MIN_EDGE:
            return "skip"
        if (price_cap_enabled and entry_price is not None
                and entry_price > COMPOSED_ENTRY_PRICE_CAP):
            return "capped"
        return "agree"
    if learner_state == "cold":
        return "cold"
    return "unavailable"


def agreement_edge(*, probability_up, direction: str, entry_price,
                   asset: str, horizon: int, issued_at) -> tuple:
    """The after-fee edge of one would-be agreement, or (None, None).

    Side probability is the learner's probability for the agreed
    side; the fee is the venue's real scheduled taker fee for the
    contract (``polymarket_learning``). Returns ``(edge, fee)``;
    ``(None, None)`` when the inputs cannot price the agreement
    (missing probability or entry, an unparseable issuance stamp) —
    the caller then records the agreement unjudged rather than
    inventing an edge."""
    try:
        if probability_up is None or entry_price is None:
            return None, None
        probability = float(probability_up)
        entry = float(entry_price)
        side_probability = probability if direction == "UP" \
            else 1.0 - probability
        issued = issued_at if isinstance(issued_at, datetime) \
            else datetime.fromisoformat(str(issued_at))
        rate = polymarket_scheduled_fee_rate(
            asset=asset, horizon=int(horizon), issued_at=issued)
        fee = polymarket_fee(entry, rate)
        edge = side_probability - entry - fee
    except (ValueError, TypeError, OverflowError):
        return None, None
    if not all(math.isfinite(x) for x in (edge, fee)):
        return None, None
    return edge, fee


class PolymarketComposedEngine:
    """The composed engine's own ledger: one decision per base-variant
    trigger fire, derived from that fire's S2 learner read."""

    def __init__(self, store, *, entry_price_cap_enabled: bool = False,
                 biggap_fallback_enabled: bool = False,
                 biggap_fallback_shadow_expected: bool = False,
                 composite_primary_enabled: bool = False,
                 composite_primary_min_gap_bp: float = 0.0):
        self.store = store
        # The entry-price cap's live state for this instance, wired
        # from Settings by the bot; False (the default) composes
        # exactly as the engine did before the cap existed.
        self._entry_price_cap_enabled = bool(entry_price_cap_enabled)
        # The big-gap fallback's live state for this instance, wired
        # from Settings by the bot; False (the default) composes
        # exactly as the engine did before the fallback existed.
        self._biggap_fallback_enabled = bool(biggap_fallback_enabled)
        # The composite-primary mode's live state for this
        # instance, wired from Settings by the bot; False (the
        # default) composes exactly as the engine did without the
        # mode. While on, it subsumes the big-gap fallback: in the
        # stream-refusal state any shadow agreement carries the
        # call, under the composite_primary marker.
        self._composite_primary_enabled = bool(
            composite_primary_enabled)
        # The near-tie refusal line for composite-primary
        # promotions, wired from Settings by the bot; 0.0 (the
        # default) is the refusal off — any-gap composite-primary
        # behaviour exactly, as the mode shipped. A non-finite or
        # negative value is stored as 0.0: a bad setting can only
        # ever disable the refusal, never widen it into refusing
        # calls the owner did not name.
        try:
            _min_gap = float(composite_primary_min_gap_bp)
        except (TypeError, ValueError):
            _min_gap = 0.0
        self._composite_primary_min_gap_bp = (
            _min_gap if math.isfinite(_min_gap) and _min_gap > 0.0
            else 0.0)
        # Whether the composite shadow is recording for this
        # instance (wired from the shadow's own Settings flag by the
        # bot). The replay sweep defers a young stream-refusal read
        # only while a shadow row is genuinely expected for it; with
        # no shadow recording, no row can ever land, so nothing is
        # ever deferred and the sweep behaves exactly as it did
        # before the fallback existed.
        self._biggap_fallback_shadow_expected = bool(
            biggap_fallback_shadow_expected)
        self._lock = threading.RLock()
        self._initialized = False
        self._standing_cache: tuple[float, dict] | None = None
        self._presentation_cache: tuple[float, dict] | None = None
        # The last presentation on/off this instance observed, for
        # transition logging; None until the first state read.
        self._presentation_on: bool | None = None
        # Consecutive unavailable decisions per (asset, horizon)
        # stream, for the streak alert. In-memory by design: a
        # restart restarts the count, and a live outage re-forms the
        # streak within UNAVAILABLE_STREAK_ALERT windows.
        self._unavailable_streaks: dict[tuple[str, int], int] = {}
        # Calibration shadow recorder (2026-12-15): lazily built on
        # first written decision; None until then. Shadow only — no
        # decision, edge, or presentation read ever consults it.
        self._calibration_shadow = None
        # Self-improvement loop (2026-12-16): lazily built consult
        # state. The agreement pricing below consults it for a
        # standing calibration promotion record; with no record
        # (or a demoted/stale one) pricing is on the raw probability
        # exactly as before the loop existed.
        self._improvement = None
        self._improvement_cache: tuple[float, dict | None] | None = None
        # Per-scope calibration (Phase 2, 2026-12-19): the consult
        # state the agreement pricing actually reads — the pooled
        # loop above is kept as the record of the pooled era, but
        # promotion is judged and consulted PER SCOPE now. Lazily
        # built; the standing check is cached per scope.
        self._scope_improvement = None
        self._scope_improvement_cache: dict = {}
        self._scope_calibration_shadow = None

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
                        strike_source TEXT,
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
                if "strike_source" not in _table_columns(
                        conn, backend, "rival_poly_composed_decisions"):
                    # 2026-12-16 additive migration, then backfill
                    # from the joined read's own strike_source column
                    # (promoted out of the read's evidence the same
                    # day): the strike source the decision's read
                    # validated against — gamma or boundary_tick —
                    # so settled decisions group by source with one
                    # query. A read that never named a source leaves
                    # its decisions NULL, which is their truth.
                    conn.execute(
                        "ALTER TABLE rival_poly_composed_decisions "
                        "ADD COLUMN strike_source TEXT")
                    if "strike_source" in _table_columns(
                            conn, backend,
                            "rival_poly_trigger_learner_reads"):
                        conn.execute(
                            """UPDATE rival_poly_composed_decisions
                               SET strike_source=(
                                   SELECT r.strike_source
                                   FROM rival_poly_trigger_learner_reads r
                                   WHERE r.trigger_model=
                                             rival_poly_composed_decisions
                                                 .trigger_model
                                     AND r.slug=
                                             rival_poly_composed_decisions
                                                 .slug)
                               WHERE strike_source IS NULL""")
            self._initialized = True

    # ---- composition -------------------------------------------------

    def _compose_row(self, read, call) -> str | None:
        """Write the one decision for a (read, call) pair. Returns the
        decision, or None when the pair was already composed (the
        exactly-once dedupe). The proposal of record is the trigger
        call row; the direction judge of record is the S2 read row;
        both evidence hashes are chained into the decision's own."""
        # The skip rule judges agreements only: price the would-be
        # agreement with the learner's own probability before the
        # composition rule runs, and let decide() apply the threshold.
        # The entry-price cap rides the same call: decide() sees the
        # proposal's own entry price and this instance's cap state,
        # and refuses a cleared agreement priced above the cap.
        # While a calibration promotion record stands, the pricing
        # probability is the calibrated one (the self-improvement
        # loop's one consult point); the ledger row still stores the
        # RAW probability and the read's direction, and the evidence
        # names the probability the agreement was priced on.
        edge, fee = (None, None)
        edge_probability_up = read["probability_up"]
        calibration_promoted = False
        if (read["learner_state"] == "ok"
                and read["learner_direction"] == call["direction"]):
            calibrated = self._calibrated_probability(
                read["probability_up"], call["direction"],
                asset=read["asset"], horizon=int(read["horizon"]))
            if calibrated is not None:
                edge_probability_up = calibrated
                calibration_promoted = True
            edge, fee = agreement_edge(
                probability_up=edge_probability_up,
                direction=call["direction"],
                entry_price=call["entry_price"],
                asset=read["asset"], horizon=int(read["horizon"]),
                issued_at=call["issued_at"])
        decision = decide(
            learner_state=read["learner_state"],
            learner_direction=read["learner_direction"],
            trigger_direction=call["direction"], edge=edge,
            entry_price=call["entry_price"],
            price_cap_enabled=self._entry_price_cap_enabled)
        # Reads written before provenance existed are fire-moment
        # reads by construction (the observer was the only writer).
        try:
            provenance = read["provenance"] or "fire_moment"
        except (KeyError, IndexError):
            provenance = "fire_moment"
        # The strike source the read validated against, copied from
        # the read's own column; a read recorded before the column
        # existed (or by a path that never had a strike in play)
        # leaves it None — the record says so rather than guessing.
        try:
            strike_source = read["strike_source"]
        except (KeyError, IndexError):
            strike_source = None
        # Big-gap fallback (owner-approved 2026-12-23) and the
        # composite-primary mode (owner-ordered 2026-12-24): the
        # primary read died on the refused TWAP stream and
        # composition is about to record unavailable on that state
        # alone. While either mode is enabled, the composite
        # shadow's recorded recomputation of this same fire may
        # carry the call instead — on its own agree: above the
        # big-gap line under the fallback, at any gap under
        # composite-primary, which subsumes the fallback while it
        # is on. The row below is then written once, in its final
        # form, on the shadow's read: probability, direction and
        # weights are the shadow's, the mode's marker heads the
        # state_detail, and the evidence carries the primary read's
        # state beside the fallback's full provenance. Any other
        # primary outcome — and every outcome while both modes are
        # off — composes exactly as it did before the fallback
        # existed.
        fallback = None
        refusal = None
        consult_info = None
        if (decision == "unavailable"
                and read["state_detail"]
                == BIGGAP_FALLBACK_PRIMARY_DETAIL):
            if self._composite_primary_enabled:
                fallback, consult_info = \
                    self._biggap_fallback_consult(
                        read, call, min_gap_bp=None,
                        marker=COMPOSITE_PRIMARY_MARKER)
                # The near-tie refusal (owner-ordered 2026-12-24):
                # a composite-primary candidate whose fired gap is
                # under the refusal line is not promoted. The
                # candidate's full provenance moves to the refusal
                # record instead, and the row below is written as
                # the primary read's own unavailable under the
                # refusal marker — never as a call.
                if (fallback is not None
                        and self._composite_primary_min_gap_bp > 0.0
                        and fallback["gap_bp"]
                        < self._composite_primary_min_gap_bp):
                    refusal = fallback
                    fallback = None
            elif self._biggap_fallback_enabled:
                fallback, consult_info = \
                    self._biggap_fallback_consult(
                        read, call,
                        min_gap_bp=BIGGAP_FALLBACK_MIN_GAP_BP,
                        marker=BIGGAP_FALLBACK_MARKER)
        eff_learner_state = read["learner_state"]
        eff_state_detail = read["state_detail"]
        eff_probability_up = read["probability_up"]
        eff_learner_direction = read["learner_direction"]
        eff_weights_sha256 = read["weights_sha256"]
        eff_weights_updates = read["weights_updates"]
        eff_strike_source = strike_source
        if fallback is not None:
            decision = "agree"
            edge, fee = fallback["edge"], fallback["fee"]
            edge_probability_up = fallback["probability_up"]
            eff_learner_state = fallback["learner_state"]
            eff_state_detail = (
                f"{fallback['marker']}:{read['state_detail']}")
            eff_probability_up = fallback["probability_up"]
            eff_learner_direction = fallback["learner_direction"]
            eff_weights_sha256 = fallback["weights_sha256"]
            eff_weights_updates = fallback["weights_updates"]
            eff_strike_source = fallback["strike_source"]
        elif refusal is not None:
            # Refused promotion: the row stands on the primary
            # read exactly as composed — decision unavailable, the
            # primary's own learner fields — with only the
            # state_detail headed by the refusal marker, so the
            # refusal is visible wherever the row is read.
            eff_state_detail = (
                f"{COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER}:"
                f"{read['state_detail']}")
        stamp = datetime.now(UTC)
        evidence_fields = {
            "model": MODEL, "trigger_model": read["trigger_model"],
            "slug": read["slug"], "condition_id": read["condition_id"],
            "trigger_direction": call["direction"],
            "entry_price": call["entry_price"],
            "issued_at": str(call["issued_at"]),
            "read_recorded_at": str(read["recorded_at"]),
            "read_provenance": provenance,
            "strike_source": eff_strike_source,
            "read_evidence_sha256": read["evidence_sha256"],
            "call_evidence_sha256": call["evidence_sha256"],
            "learner_model": LEARNER_MODEL,
            "learner_state": eff_learner_state,
            "state_detail": eff_state_detail,
            "probability_up": eff_probability_up,
            "learner_direction": eff_learner_direction,
            "weights_sha256": eff_weights_sha256,
            "weights_updates": eff_weights_updates,
            "decision": decision,
            "skip_edge": edge,
            "skip_fee": fee,
            "skip_min_edge": COMPOSED_SKIP_MIN_EDGE,
            "entry_price_cap": COMPOSED_ENTRY_PRICE_CAP,
            "entry_price_cap_enabled": self._entry_price_cap_enabled,
            "edge_probability_up": edge_probability_up,
            "calibration_promoted": calibration_promoted,
        }
        if fallback is not None:
            evidence_fields["primary_learner_state"] = \
                read["learner_state"]
            evidence_fields["primary_state_detail"] = \
                read["state_detail"]
            evidence_fields["fallback"] = {
                "marker": fallback["marker"],
                "min_gap_bp": fallback["min_gap_bp"],
                "gap_bp": fallback["gap_bp"],
                "distance_pct": fallback["distance_pct"],
                "shadow_model": fallback["shadow_model"],
                "shadow_method": fallback["shadow_method"],
                "shadow_provenance": fallback["shadow_provenance"],
                "shadow_evidence_sha256":
                    fallback["shadow_evidence_sha256"],
                "composite_price": fallback["composite_price"],
                "composite_volatility_pct":
                    fallback["composite_volatility_pct"],
            }
        if refusal is not None:
            evidence_fields["primary_learner_state"] = \
                read["learner_state"]
            evidence_fields["primary_state_detail"] = \
                read["state_detail"]
            evidence_fields["composite_primary_refusal"] = {
                "marker":
                    COMPOSITE_PRIMARY_REFUSED_NEARTIE_MARKER,
                "min_gap_bp": self._composite_primary_min_gap_bp,
                "gap_bp": refusal["gap_bp"],
                "distance_pct": refusal["distance_pct"],
                "shadow_model": refusal["shadow_model"],
                "shadow_method": refusal["shadow_method"],
                "shadow_provenance": refusal["shadow_provenance"],
                "shadow_evidence_sha256":
                    refusal["shadow_evidence_sha256"],
                "composite_price": refusal["composite_price"],
                "composite_volatility_pct":
                    refusal["composite_volatility_pct"],
            }
        if fallback is None and refusal is None \
                and consult_info is not None:
            # A declined consult leaves its outcome in the
            # evidence: an armed fallback that correctly held is
            # visibly different from one that never ran. (Before
            # this, a decline wrote nothing — the 2026-12-27
            # stand-down's 7+ hours of correct below-line declines
            # were indistinguishable from a dead fallback until
            # the shadow table was dug through by hand.)
            evidence_fields["fallback_consult"] = consult_info
        evidence = canonical(evidence_fields)
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_composed_decisions
                   (model,trigger_model,slug,condition_id,asset,horizon,
                    resolution_source,decided_at,read_recorded_at,
                    trigger_direction,entry_price,learner_model,
                    learner_state,state_detail,probability_up,
                    learner_direction,weights_sha256,weights_updates,
                    decision,read_provenance,strike_source,
                    evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (MODEL, read["trigger_model"], read["slug"],
                 read["condition_id"], read["asset"],
                 int(read["horizon"]), read["resolution_source"],
                 stamp.isoformat(), str(read["recorded_at"]),
                 call["direction"], call["entry_price"], LEARNER_MODEL,
                 eff_learner_state, eff_state_detail,
                 eff_probability_up, eff_learner_direction,
                 eff_weights_sha256, eff_weights_updates,
                 decision, provenance, eff_strike_source,
                 digest, evidence),
            )
            written = cur.rowcount > 0
        if written:
            self._note_unavailable_streak(
                asset=read["asset"], horizon=int(read["horizon"]),
                decision=decision, slug=read["slug"])
            self._record_calibration_shadow(
                read=read, call=call, decision=decision, stamp=stamp)
        return decision if written else None

    def _biggap_fallback_read(self, read, call, *,
                              min_gap_bp=BIGGAP_FALLBACK_MIN_GAP_BP,
                              marker=BIGGAP_FALLBACK_MARKER
                              ) -> dict | None:
        """The composite shadow's recomputation of this fire, when
        it carries a live-callable agreement: the shadow row for
        this (trigger_model, slug) whose decision is ``agree`` on a
        fired gap — |distance_pct| x 100 — strictly above
        ``min_gap_bp``. The big-gap fallback consults with the
        default line (``BIGGAP_FALLBACK_MIN_GAP_BP``) and its own
        marker; the composite-primary mode consults with
        ``min_gap_bp=None`` (no line: any gap carries, and the
        returned ``min_gap_bp`` is None so the evidence says so)
        under the composite_primary marker. A gap must still be
        recorded and finite under either mode — the evidence block
        carries the gap value, whatever it is, and an agreement
        whose gap was never recorded cannot be evidenced. Returns
        the field set the fallback decision is written on (the
        shadow's probability, direction, weights and strike
        source, plus the edge priced on that probability by the
        same ``agreement_edge`` the shadow's own composition
        applied), or None: no shadow row, a non-agree shadow
        decision, a gap at or below the line, a direction
        mismatch, or any read failure at all. Fully guarded — a
        fallback failure fails safe to the primary behaviour, the
        decision standing exactly as composed from the primary
        read, because the fallback is an addition to the live
        path, never a new way for it to break."""
        fallback, _info = self._biggap_fallback_consult(
            read, call, min_gap_bp=min_gap_bp, marker=marker)
        return fallback

    def _biggap_fallback_consult(self, read, call, *,
                                 min_gap_bp, marker):
        """The consult behind ``_biggap_fallback_read``, returning
        ``(fallback, info)``: the same field set (or None) plus an
        info dict that ALWAYS describes the consult — its outcome
        (``promoted``, ``no_shadow_table``, ``no_shadow_row``,
        ``shadow_not_agree``, ``no_gap_recorded``, ``below_line``,
        ``direction_mismatch``, ``read_failed``) and, where known,
        the shadow's decision and the fired gap. Composition
        writes the info into a declined decision's evidence as
        ``fallback_consult``, so an armed fallback that correctly
        held is visibly different from one that never ran."""
        info = {"marker": marker, "min_gap_bp": min_gap_bp,
                "outcome": "read_failed"}
        try:
            from parlay_bot.perpetuals.polymarket_composite_shadow import (
                METHOD as SHADOW_METHOD,
            )
            from parlay_bot.perpetuals.polymarket_composite_shadow import (
                MODEL as SHADOW_MODEL,
            )
            from parlay_bot.perpetuals.polymarket_composite_shadow import (
                PROVENANCE as SHADOW_PROVENANCE,
            )
            with self.store.connect() as conn:
                if not _table_columns(
                        conn, self.store.database.backend,
                        "rival_poly_composite_shadow_decisions"):
                    info["outcome"] = "no_shadow_table"
                    return None, info
                row = conn.execute(
                    """SELECT decision, distance_pct, probability_up,
                              learner_direction, learner_state,
                              trigger_direction, weights_sha256,
                              weights_updates, strike_source,
                              composite_price, composite_volatility_pct,
                              evidence_sha256
                       FROM rival_poly_composite_shadow_decisions
                       WHERE trigger_model=? AND slug=?""",
                    (read["trigger_model"], read["slug"]),
                ).fetchone()
            if row is None:
                info["outcome"] = "no_shadow_row"
                return None, info
            info["shadow_decision"] = row["decision"]
            if row["decision"] != "agree":
                info["outcome"] = "shadow_not_agree"
                return None, info
            if row["distance_pct"] is None:
                info["outcome"] = "no_gap_recorded"
                return None, info
            gap_bp = abs(float(row["distance_pct"])) * 100.0
            if not math.isfinite(gap_bp):
                info["outcome"] = "no_gap_recorded"
                return None, info
            info["gap_bp"] = gap_bp
            if min_gap_bp is not None and gap_bp <= min_gap_bp:
                info["outcome"] = "below_line"
                return None, info
            if row["trigger_direction"] != call["direction"] \
                    or row["learner_direction"] != call["direction"]:
                info["outcome"] = "direction_mismatch"
                return None, info
            edge, fee = agreement_edge(
                probability_up=row["probability_up"],
                direction=call["direction"],
                entry_price=call["entry_price"],
                asset=read["asset"], horizon=int(read["horizon"]),
                issued_at=call["issued_at"])
            info["outcome"] = "promoted"
            return {
                "marker": marker,
                "min_gap_bp": min_gap_bp,
                "learner_state": row["learner_state"],
                "probability_up": row["probability_up"],
                "learner_direction": row["learner_direction"],
                "weights_sha256": row["weights_sha256"],
                "weights_updates": row["weights_updates"],
                "strike_source": row["strike_source"],
                "distance_pct": float(row["distance_pct"]),
                "gap_bp": gap_bp,
                "edge": edge, "fee": fee,
                "shadow_model": SHADOW_MODEL,
                "shadow_method": SHADOW_METHOD,
                "shadow_provenance": SHADOW_PROVENANCE,
                "shadow_evidence_sha256": row["evidence_sha256"],
                "composite_price": row["composite_price"],
                "composite_volatility_pct":
                    row["composite_volatility_pct"],
            }, info
        except Exception:  # noqa: BLE001 - fallback never breaks composition
            _LOG.exception(
                "RivaL composed composite fallback read failed "
                "slug=%s; decision stands on the primary read",
                read["slug"])
            info["outcome"] = "read_failed"
            return None, info

    def _record_calibration_shadow(self, *, read, call, decision,
                                   stamp) -> None:
        """Write the calibration shadow row for one decision just
        written: raw learner probability beside its calibrated
        counterpart, on the recorder's own tables. This runs in the
        same off-event-loop thread as composition itself (the bot
        composes under ``asyncio.to_thread``), adds no work to the
        event loop, and is fully guarded — a shadow failure never
        reaches the decision, which is already written and returned
        on the raw probability exactly as before."""
        try:
            if self._calibration_shadow is None:
                from parlay_bot.perpetuals.polymarket_calibration import (
                    CalibrationShadowRecorder,
                )
                self._calibration_shadow = CalibrationShadowRecorder(
                    self.store)
            self._calibration_shadow.record(
                trigger_model=read["trigger_model"], slug=read["slug"],
                decision=decision, decided_at=stamp.isoformat(),
                trigger_direction=call["direction"],
                probability_up=read["probability_up"])
        except Exception:  # noqa: BLE001 - shadow only, never fatal
            _LOG.exception(
                "RivaL calibration shadow record failed slug=%s",
                read["slug"])
        # The per-scope shadow row (Phase 2): the same decision
        # recorded against its own scope's fit, on the per-scope
        # recorder's tables. Separately guarded — a scope-shadow
        # failure never reaches the decision either.
        try:
            if self._scope_calibration_shadow is None:
                from parlay_bot.perpetuals.polymarket_scope_calibration import (
                    ScopeCalibrationShadowRecorder,
                )
                self._scope_calibration_shadow = \
                    ScopeCalibrationShadowRecorder(self.store)
            from parlay_bot.perpetuals.polymarket_tournament import (
                scope_key,
            )
            self._scope_calibration_shadow.record(
                key=scope_key(read["asset"], int(read["horizon"])),
                trigger_model=read["trigger_model"], slug=read["slug"],
                decision=decision, decided_at=stamp.isoformat(),
                trigger_direction=call["direction"],
                probability_up=read["probability_up"])
        except Exception:  # noqa: BLE001 - shadow only, never fatal
            _LOG.exception(
                "RivaL scope calibration shadow record failed slug=%s",
                read["slug"])

    def _calibrated_probability(self, probability_up, direction,
                                *, asset=None, horizon=None):
        """The self-improvement consult, PER SCOPE (Phase 2,
        2026-12-19): the calibrated probability_up for one would-be
        agreement while a fresh calibration promotion record
        stands IN THE DECISION'S OWN SCOPE, else None (price on
        the raw probability). A promotion in another scope never
        prices this decision; a decision whose scope is unknown
        prices raw. The pinned mapping rides in the scope's
        promotion record itself; the standing check is cached per
        scope for ``_STANDING_TTL_SECONDS``, and every failure
        fails safe to None."""
        try:
            if asset is None or horizon is None:
                return None
            from parlay_bot.perpetuals.polymarket_tournament import (
                scope_key,
            )
            key = scope_key(asset, int(horizon))
            now = time.monotonic()
            cached = self._scope_improvement_cache.get(key)
            if cached is None \
                    or now - cached[0] >= _STANDING_TTL_SECONDS:
                mapping = None
                if self._scope_improvement is None:
                    from parlay_bot.perpetuals.polymarket_scope_calibration import (
                        ScopeImprovementLoop,
                    )
                    self._scope_improvement = ScopeImprovementLoop(
                        self.store)
                record = self._scope_improvement.calibration_promotion(
                    key)
                if record is not None:
                    mapping = record["evidence"].get("mapping")
                cached = (now, mapping)
                self._scope_improvement_cache[key] = cached
            if not cached[1]:
                return None
            from parlay_bot.perpetuals.polymarket_calibration import (
                calibrate_up,
            )
            return calibrate_up(cached[1], probability_up, direction)
        except Exception:  # noqa: BLE001 - consult never blocks a decision
            _LOG.exception(
                "RivaL composed scope improvement consult failed; "
                "pricing on the raw probability")
            return None

    def _note_unavailable_streak(self, *, asset: str, horizon: int,
                                 decision: str, slug: str) -> None:
        """Count consecutive unavailable decisions per stream and
        warn into the problem log at every multiple of
        UNAVAILABLE_STREAK_ALERT. Any decided window (agree, veto,
        skip, cold, capped) resets the stream's count. Only decisions this
        instance actually wrote count — a replayed duplicate is not
        a new silent window."""
        key = (asset, int(horizon))
        if decision != "unavailable":
            self._unavailable_streaks.pop(key, None)
            return
        streak = self._unavailable_streaks.get(key, 0) + 1
        self._unavailable_streaks[key] = streak
        if streak % UNAVAILABLE_STREAK_ALERT == 0:
            _LOG.warning(
                "RivaL composed stream unavailable streak=%d "
                "latest_slug=%s — no decision for %d straight windows",
                streak, slug, streak,
                extra={"problem_group": f"{asset}-{horizon}m"})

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
        # No-parallel scope, same reasoning as the trigger measurement
        # sweep (see polymarket_trigger_measurement.record_missing_reads):
        # the pending-decisions anti-join plans as a parallel Gather
        # Merge, its DSM segments live in /dev/shm on the database host,
        # and this loop is phase-aligned with that sweep on the same
        # 120 s cadence — together they exhausted the space in the
        # 2026-12-16 DiskFull (53100) episode. Sequential plans return
        # the same rows; the scope dies with each borrow's transaction.
        with no_parallel_queries():
            return self._compose_pending(limit=limit)

    def _compose_pending(self, *, limit: int = 5000) -> dict:
        """Replay: compose every base-variant S2 read that has no
        decision yet (the S2 backlog, watcher-raced fires, restarts).
        Deterministic — a decision is a pure function of the recorded
        read and call, so replay reproduces exactly what live
        composition would have written. Returns counts by decision.

        One bounded exception, for the composite fallback modes
        (the big-gap fallback, and composite-primary since
        2026-12-24 — the deferral covers both identically): in the
        stream-refusal state a decision is ALSO a function of the
        fire's composite-shadow row, which the live path records
        seconds-to-minutes after the read. While that row is still
        outstanding and the read is younger than
        ``BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS``, this sweep defers
        the read to a later pass instead of composing it — composing
        it now would write the fail-safe ``unavailable`` the live
        path would not have written, final, because composition is
        write-once (the 2026-12-24 eth-updown-1h-1798077600 miss:
        this sweep composed a 31.7 bp qualifying fire 29 s before
        its shadow row landed). Once the shadow row exists the read
        composes with the fallback consult satisfied; once the defer
        window lapses it composes on the primary read alone. The
        deferral is armed only when a fallback mode is enabled AND
        the shadow is recording (both wired from Settings by the
        bot); otherwise this method is byte-for-byte the
        pre-fallback sweep."""
        self.initialize()
        with self.store.connect() as conn:
            pairs = conn.execute(
                """SELECT r.slug AS read_slug,
                          r.state_detail AS read_detail,
                          r.recorded_at AS read_recorded_at
                   FROM rival_poly_trigger_learner_reads r
                   LEFT JOIN rival_poly_composed_decisions d
                     ON d.trigger_model=r.trigger_model AND d.slug=r.slug
                   WHERE r.trigger_model=? AND d.slug IS NULL
                   ORDER BY r.recorded_at LIMIT ?""",
                (PROPOSER_MODEL, int(limit)),
            ).fetchall()
        deferred = self._biggap_shadow_deferred_slugs(pairs)
        counts = {decision: 0 for decision in DECISIONS}
        counts["composed"] = 0
        for row in pairs:
            if row["read_slug"] in deferred:
                continue
            result = self.compose_for_slug(row["read_slug"])
            if result in counts:
                counts[result] += 1
                counts["composed"] += 1
        return counts

    def _biggap_shadow_deferred_slugs(self, pairs) -> set:
        """The pending reads this sweep pass must not compose yet:
        stream-refusal reads (the fallback modes' one trigger
        state) younger than the defer window whose composite-shadow
        row has not landed. Empty unless a fallback mode — the
        big-gap fallback or composite-primary — is enabled and the
        shadow is recording for this instance (the shadow-expected
        wiring is shared: it names whether a shadow row is
        genuinely expected for the read, whichever mode consults
        it). An unparseable recorded_at never defers — the read
        composes as it always has rather than risk sticking on a
        bad stamp."""
        if not ((self._biggap_fallback_enabled
                 or self._composite_primary_enabled)
                and self._biggap_fallback_shadow_expected):
            return set()
        now = datetime.now(UTC)
        candidates = []
        for row in pairs:
            if row["read_detail"] != BIGGAP_FALLBACK_PRIMARY_DETAIL:
                continue
            try:
                recorded = row["read_recorded_at"]
                if not isinstance(recorded, datetime):
                    recorded = datetime.fromisoformat(str(recorded))
            except (TypeError, ValueError):
                continue
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=UTC)
            if (now - recorded).total_seconds() \
                    < BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS:
                candidates.append(row["read_slug"])
        if not candidates:
            return set()
        try:
            with self.store.connect() as conn:
                if not _table_columns(
                        conn, self.store.database.backend,
                        "rival_poly_composite_shadow_decisions"):
                    return set()
                marks = ",".join("?" for _ in candidates)
                present = {
                    row["slug"]
                    for row in conn.execute(
                        """SELECT slug
                           FROM rival_poly_composite_shadow_decisions
                           WHERE trigger_model=? AND slug IN ("""
                        + marks + ")",
                        (PROPOSER_MODEL, *candidates),
                    ).fetchall()
                }
        except Exception:  # noqa: BLE001 - deferral never breaks the sweep
            _LOG.exception(
                "RivaL composed big-gap deferral check failed; "
                "composing without deferral this pass")
            return set()
        deferred = set(candidates) - present
        if deferred:
            _LOG.info(
                "RivaL composed sweep deferred %d stream-refusal "
                "read(s) pending their composite-shadow rows "
                "(composite fallback)", len(deferred))
        return deferred

    # ---- presentation reads (S6 callmaker) ---------------------------

    def decision_for_window(self, *, asset: str, horizon: int,
                            window_start: int) -> dict | None:
        """The composed decision behind one window's base-variant
        fire, or None when that window has no composed decision (no
        fire, no read behind it, or not composed yet).

        Presentation surfaces join the call they would present to the
        engine's decision through the proposer's own call row:
        (asset, horizon, window_start) fixes the fire, and the
        decision table is keyed by that fire's slug. Read-only — the
        ledger is written only by composition."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT d.decision AS decision, d.slug AS slug,
                          d.trigger_direction AS direction,
                          d.entry_price AS entry_price,
                          d.decided_at AS decided_at,
                          c.issued_at AS issued_at
                   FROM rival_poly_trigger_calls c
                   JOIN rival_poly_composed_decisions d
                     ON d.trigger_model=c.model AND d.slug=c.slug
                   WHERE c.model=? AND c.asset=? AND c.horizon=?
                     AND c.window_start=?""",
                (PROPOSER_MODEL, asset, int(horizon),
                 int(window_start)),
            ).fetchone()
        return dict(row) if row is not None else None

    def _improvement_summary(self) -> dict | None:
        """The improvement loops' standing states, for the
        summary and the gate read. Phase 2: the headline is the
        PER-SCOPE loop's summary (per-scope states, nothing
        pooled); the pooled loop's summary rides under ``pooled``
        as the record of the pooled era. Guarded: an unreadable
        loop state reads as None, never as a promotion."""
        try:
            if self._scope_improvement is None:
                from parlay_bot.perpetuals.polymarket_scope_calibration import (
                    ScopeImprovementLoop,
                )
                self._scope_improvement = ScopeImprovementLoop(
                    self.store)
            summary = self._scope_improvement.summary()
            try:
                if self._improvement is None:
                    from parlay_bot.perpetuals.polymarket_improvement import (
                        ImprovementLoop,
                    )
                    self._improvement = ImprovementLoop(self.store)
                summary["pooled"] = self._improvement.summary()
            except Exception:  # noqa: BLE001 - pooled record only
                summary["pooled"] = None
            return summary
        except Exception:  # noqa: BLE001 - a read must not fail the record
            _LOG.exception(
                "RivaL composed improvement summary unreadable")
            return None

    def calibration_shadow_summary(self) -> dict:
        """The calibration shadow layer's own read: fit artifact and
        raw-vs-calibrated Brier on settled shadow rows. Read-only
        over the shadow tables; no live surface consults it."""
        if self._calibration_shadow is None:
            from parlay_bot.perpetuals.polymarket_calibration import (
                CalibrationShadowRecorder,
            )
            self._calibration_shadow = CalibrationShadowRecorder(
                self.store)
        return self._calibration_shadow.shadow_summary()

    def standing(self) -> dict:
        """The engine's standing record, for presentation labels:
        settled (graded) agreements and their after-fee mean net,
        from ``summary()``. Cached briefly on the instance —
        surfaces render far more often than the record changes."""
        now = time.monotonic()
        cached = self._standing_cache
        if cached is not None and now - cached[0] < _STANDING_TTL_SECONDS:
            return cached[1]
        record = self.summary()
        standing = {
            "settled_agrees": int(record["agreed_graded"]),
            "agrees": int(record["agrees"]),
            "agreed_mean_net_cents":
                record["agreed_after_fee_mean_net_cents"],
            "unpassed_leg": _unpassed_gate_leg(record),
        }
        self._standing_cache = (now, standing)
        return standing

    def proving_note(self) -> str:
        """The PROVING standing line presented beside a callmaker
        call: the promotion gate is unpassed — Correction 2 requires
        the note to name the leg it has not passed, when the gate's
        own numbers expose one — and the engine's record so far rides
        with every call it makes."""
        standing = self.standing()
        settled = standing["settled_agrees"]
        if not settled:
            return ("PROVING — the composed engine is the call-maker "
                    "and has no settled calls yet; the promotion gate "
                    "is unpassed.")
        mean = standing["agreed_mean_net_cents"]
        mean_text = f"{mean:+.2f}¢" if mean is not None else "n/a"
        leg = standing["unpassed_leg"]
        if leg is not None:
            gate_text = (f"the promotion gate is unpassed — the {leg} "
                         f"leg has not passed.")
        else:
            gate_text = "the promotion gate is unpassed."
        return (f"PROVING — composed engine record: {settled} settled "
                f"calls, {mean_text} mean net after fees; {gate_text}")

    def presentation_state(self) -> dict:
        """Correction 2's automatic off-ramp, as one standing read
        shared by both presentation surfaces (the live panel headline
        and the Desk-feed subscriber DMs).

        Presentation is ON only while the running mean net on the
        last ``PRESENTATION_WINDOW`` settled agreements is not
        negative. It is OFF — fail-closed — when that mean turns
        negative, when fewer than ``PRESENTATION_WINDOW`` outcomes
        have settled, or when the standing cannot be read at all.
        Cached like ``standing()``; a change of state is logged once,
        at the transition, so a trip is visible in the record."""
        now = time.monotonic()
        cached = self._presentation_cache
        if cached is not None and now - cached[0] < _STANDING_TTL_SECONDS:
            return cached[1]
        state = self._read_presentation_state()
        if (self._presentation_on is not None
                and bool(state["on"]) != self._presentation_on):
            if state["on"]:
                _LOG.info(
                    "RivaL composed engine PROVING presentation "
                    "resumed: settled=%s last-%s mean net %s",
                    state["settled_agrees"], PRESENTATION_WINDOW,
                    state["window_mean_net_cents"])
            else:
                _LOG.warning(
                    "RivaL composed engine PROVING presentation "
                    "ended (Correction 2 off-ramp): reason=%s "
                    "settled=%s last-%s mean net %s",
                    state["reason"], state["settled_agrees"],
                    PRESENTATION_WINDOW,
                    state["window_mean_net_cents"])
        self._presentation_on = bool(state["on"])
        self._presentation_cache = (now, state)
        return state

    def _read_presentation_state(self) -> dict:
        """The off-ramp read itself: the last ``PRESENTATION_WINDOW``
        settled agreements (by settlement time) from this engine's
        own decisions ledger, each netted exactly as ``summary()``
        grades an agreement — payout − entry − the venue's scheduled
        fee. Bounded: the window query never reads more than
        ``PRESENTATION_WINDOW`` rows. Any failure reads as OFF."""
        state = {
            "on": False, "reason": "unavailable",
            "settled_agrees": 0, "window_settled": 0,
            "window_mean_net_cents": None,
        }
        try:
            self.initialize()
            with self.store.connect() as conn:
                settled = int(conn.execute(
                    """SELECT COUNT(*) AS n
                       FROM rival_poly_composed_decisions d
                       JOIN rival_polymarket_ai_outcomes o
                         ON o.slug=d.slug
                        AND o.condition_id=d.condition_id
                       WHERE d.decision='agree'
                         AND o.direction IN ('UP','DOWN')"""
                ).fetchone()["n"])
                rows = conn.execute(
                    """SELECT d.trigger_direction AS direction,
                              d.entry_price AS entry_price,
                              d.asset AS asset,
                              d.horizon AS horizon,
                              o.direction AS outcome,
                              c.issued_at AS call_issued_at
                       FROM rival_poly_composed_decisions d
                       JOIN rival_polymarket_ai_outcomes o
                         ON o.slug=d.slug
                        AND o.condition_id=d.condition_id
                       LEFT JOIN rival_poly_trigger_calls c
                         ON c.model=d.trigger_model AND c.slug=d.slug
                       WHERE d.decision='agree'
                         AND o.direction IN ('UP','DOWN')
                       ORDER BY o.resolved_at DESC, d.slug DESC
                       LIMIT ?""",
                    (PRESENTATION_WINDOW,),
                ).fetchall()
            nets = []
            for row in rows:
                issued = datetime.fromisoformat(
                    str(row["call_issued_at"]))
                rate = polymarket_scheduled_fee_rate(
                    asset=row["asset"], horizon=int(row["horizon"]),
                    issued_at=issued)
                entry = float(row["entry_price"])
                won = row["outcome"] == row["direction"]
                nets.append((1.0 if won else 0.0) - entry
                            - polymarket_fee(entry, rate))
        except Exception:  # noqa: BLE001 - unreadable standing is OFF
            _LOG.exception(
                "RivaL composed engine presentation standing "
                "unreadable; presentation is off")
            return state
        state["settled_agrees"] = settled
        state["window_settled"] = len(nets)
        if nets:
            state["window_mean_net_cents"] = sum(nets) / len(nets) * 100
        if settled < PRESENTATION_WINDOW:
            state["reason"] = "insufficient_settled"
        elif (state["window_mean_net_cents"] is not None
                and state["window_mean_net_cents"] < 0):
            state["reason"] = "negative_window_mean"
        else:
            state["on"] = True
            state["reason"] = "ok"
        return state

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
        would have netted), never as engine calls. Skipped candidates
        grade the same way — the would-be net of the agreement the
        engine declined — so the skip rule accumulates its own proof
        record next to the kept agreements it is compared against.
        Capped candidates grade the same way again — the would-be
        net of the agreement the entry-price cap refused — so the
        cap accumulates its own proof record too.
        ``by_scope`` carries the same breakdown per (asset, horizon):
        skipped count and would-be mean net beside the kept-agree
        mean net, per scope, never pooled."""
        self.initialize()
        # Stream-folded (2026-12-09): the previous body fetchall()ed
        # the whole decisions ledger, evidence_json included (~30 MB
        # per call and growing ~4-5 MB/day — the measured source of
        # the bot's >=50 MB memory steps). Only the columns the fold
        # reads are selected, rows arrive in fetchmany chunks, and
        # every aggregate is a running fold in encounter order, so
        # the sums are the same values the list version computed.
        by_decision = {decision: 0 for decision in DECISIONS}
        by_state: dict = {}
        total = 0

        def _new_fold():
            return {"total": 0, "graded": 0, "wins": 0, "nets_sum": 0.0,
                    "nets_n": 0, "call_brier": 0.0, "market_brier": 0.0,
                    "brier_n": 0, "brier_excluded": 0,
                    "dir_error_sum": 0.0, "dir_error_n": 0}

        def _fold_add(fold, row):
            fold["total"] += 1
            outcome = row["outcome"]
            if outcome not in ("UP", "DOWN"):
                return None
            fold["graded"] += 1
            won = outcome == row["trigger_direction"]
            fold["wins"] += int(won)
            issued = datetime.fromisoformat(str(row["call_issued_at"]))
            rate = polymarket_scheduled_fee_rate(
                asset=row["asset"], horizon=int(row["horizon"]),
                issued_at=issued)
            entry = float(row["entry_price"])
            net = (1.0 if won else 0.0) - entry \
                - polymarket_fee(entry, rate)
            fold["nets_sum"] += net
            fold["nets_n"] += 1
            # The hard direction as a 0/1 score is the direction
            # error rate — kept under its own name as a plain win/loss
            # read, never as a Brier and never read by the gate.
            y = 1.0 if outcome == "UP" else 0.0
            hard = 1.0 if row["trigger_direction"] == "UP" else 0.0
            fold["dir_error_sum"] += (hard - y) ** 2
            fold["dir_error_n"] += 1
            # The Brier pair is probability against probability,
            # paired on identical rows: the learner's stated
            # probability for the called side vs the market
            # baseline's probability for the same side, both against
            # whether that side won. A row missing either input is
            # excluded from BOTH sums and counted, so the pair always
            # covers the same settled rows.
            if row["call_baseline"] is not None \
                    and row["probability_up"] is not None:
                up = row["trigger_direction"] == "UP"
                engine_p = float(row["probability_up"]) if up \
                    else 1.0 - float(row["probability_up"])
                market_p = float(row["call_baseline"]) if up \
                    else 1.0 - float(row["call_baseline"])
                won_f = 1.0 if won else 0.0
                fold["call_brier"] += (engine_p - won_f) ** 2
                fold["market_brier"] += (market_p - won_f) ** 2
                fold["brier_n"] += 1
            else:
                fold["brier_excluded"] += 1
            return net

        def _grade(fold):
            return {
                "graded": fold["graded"], "wins": fold["wins"],
                "pending": fold["total"] - fold["graded"],
                "after_fee_mean_net_cents": (
                    fold["nets_sum"] / fold["nets_n"] * 100
                    if fold["nets_n"] else None),
                "call_brier": (
                    fold["call_brier"] / fold["brier_n"]
                    if fold["brier_n"] else None),
                "market_baseline_brier": (
                    fold["market_brier"] / fold["brier_n"]
                    if fold["brier_n"] else None),
                "brier_paired_n": fold["brier_n"],
                "brier_excluded_n": fold["brier_excluded"],
                "direction_error_rate": (
                    fold["dir_error_sum"] / fold["dir_error_n"]
                    if fold["dir_error_n"] else None),
            }

        folds: dict = {}
        scopes: dict = {}
        # (resolved_at, net) per graded agreement — two floats and
        # a stamp per row, the bounded material the recent-window
        # trend read below needs; the fold itself stays streamed.
        agree_nets: list = []
        with self.store.connect() as conn:
            cursor = conn.execute(
                """SELECT d.decision, d.learner_state, d.asset, d.horizon,
                          d.trigger_direction, d.entry_price,
                          d.probability_up AS probability_up,
                          o.direction AS outcome,
                          o.resolved_at AS outcome_resolved_at,
                          c.issued_at AS call_issued_at,
                          c.market_baseline AS call_baseline
                   FROM rival_poly_composed_decisions d
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=d.slug AND o.condition_id=d.condition_id
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=d.trigger_model AND c.slug=d.slug""")
            while True:
                chunk = cursor.fetchmany(SUMMARY_FETCH_CHUNK)
                if not chunk:
                    break
                for row in chunk:
                    total += 1
                    by_decision[row["decision"]] = \
                        by_decision.get(row["decision"], 0) + 1
                    by_state[row["learner_state"]] = \
                        by_state.get(row["learner_state"], 0) + 1
                    net = _fold_add(folds.setdefault(
                        row["decision"], _new_fold()), row)
                    if row["decision"] == "agree" and net is not None:
                        agree_nets.append(
                            (str(row["outcome_resolved_at"] or ""), net))
                    scope = scopes.setdefault(
                        (row["asset"], int(row["horizon"])),
                        {"total": 0,
                         "counts": {d: 0 for d in DECISIONS},
                         "folds": {}})
                    scope["total"] += 1
                    scope["counts"][row["decision"]] = \
                        scope["counts"].get(row["decision"], 0) + 1
                    _fold_add(scope["folds"].setdefault(
                        row["decision"], _new_fold()), row)

        agreed_grade = _grade(folds.get("agree", _new_fold()))
        vetoed_grade = _grade(folds.get("veto", _new_fold()))
        skipped_grade = _grade(folds.get("skip", _new_fold()))
        capped_grade = _grade(folds.get("capped", _new_fold()))

        def scope_block(scope):
            """One scope's own record: its decisions and, side by
            side, what its kept agreements netted and what its vetoes
            and skips would have netted — per scope, never pooled
            into a decision about any other scope."""
            s_agreed = _grade(scope["folds"].get("agree", _new_fold()))
            s_vetoed = _grade(scope["folds"].get("veto", _new_fold()))
            s_skipped = _grade(scope["folds"].get("skip", _new_fold()))
            s_capped = _grade(scope["folds"].get("capped", _new_fold()))
            return {
                "decisions": scope["total"],
                "by_decision": scope["counts"],
                "agreed_graded": s_agreed["graded"],
                "agreed_after_fee_mean_net_cents":
                    s_agreed["after_fee_mean_net_cents"],
                "vetoed_graded": s_vetoed["graded"],
                "vetoed_would_be_after_fee_mean_net_cents":
                    s_vetoed["after_fee_mean_net_cents"],
                "skipped_graded": s_skipped["graded"],
                "skipped_would_be_after_fee_mean_net_cents":
                    s_skipped["after_fee_mean_net_cents"],
                "capped_graded": s_capped["graded"],
                "capped_would_be_after_fee_mean_net_cents":
                    s_capped["after_fee_mean_net_cents"],
            }

        by_scope = {
            f"{asset}:{horizon}": scope_block(scope)
            for (asset, horizon), scope in sorted(scopes.items())
        }
        # The improvement trend read (2026-12-16): the freshest
        # PRESENTATION_WINDOW settled agreements by settlement time
        # against the all-time mean — "improving" is measured here,
        # never asserted. Direction is only named once a full
        # window has settled beyond the all-time record it is
        # compared against.
        recent = sorted(agree_nets, reverse=True)[:PRESENTATION_WINDOW]
        recent_mean = (sum(net for _, net in recent) / len(recent) * 100
                       if recent else None)
        all_time_mean = agreed_grade["after_fee_mean_net_cents"]
        trend_delta = (recent_mean - all_time_mean
                       if recent_mean is not None
                       and all_time_mean is not None else None)
        trend_direction = None
        if trend_delta is not None and len(agree_nets) > len(recent) \
                and len(recent) == PRESENTATION_WINDOW:
            trend_direction = ("improving" if trend_delta > 0
                               else "declining" if trend_delta < 0
                               else "flat")
        recent_window = {
            "window": PRESENTATION_WINDOW,
            "graded": len(recent),
            "mean_net_cents": recent_mean,
            "all_time_mean_net_cents": all_time_mean,
            "delta_cents": trend_delta,
            "direction": trend_direction,
        }
        return {
            "model": MODEL,
            "proposer_model": PROPOSER_MODEL,
            "learner_model": LEARNER_MODEL,
            "decisions": total,
            "by_decision": by_decision,
            "by_learner_state": by_state,
            "agrees": folds.get("agree", _new_fold())["total"],
            "agreed_graded": agreed_grade["graded"],
            "agreed_wins": agreed_grade["wins"],
            "agreed_pending": agreed_grade["pending"],
            "agreed_after_fee_mean_net_cents":
                agreed_grade["after_fee_mean_net_cents"],
            "agreed_call_brier": agreed_grade["call_brier"],
            "agreed_market_baseline_brier":
                agreed_grade["market_baseline_brier"],
            "agreed_brier_paired_n": agreed_grade["brier_paired_n"],
            "agreed_brier_excluded_n": agreed_grade["brier_excluded_n"],
            "agreed_direction_error_rate":
                agreed_grade["direction_error_rate"],
            "vetoes": folds.get("veto", _new_fold())["total"],
            "vetoed_graded": vetoed_grade["graded"],
            "vetoed_would_be_after_fee_mean_net_cents":
                vetoed_grade["after_fee_mean_net_cents"],
            "skips": folds.get("skip", _new_fold())["total"],
            "skipped_graded": skipped_grade["graded"],
            "skipped_pending": skipped_grade["pending"],
            "skipped_would_be_after_fee_mean_net_cents":
                skipped_grade["after_fee_mean_net_cents"],
            "capped": folds.get("capped", _new_fold())["total"],
            "capped_graded": capped_grade["graded"],
            "capped_pending": capped_grade["pending"],
            "capped_would_be_after_fee_mean_net_cents":
                capped_grade["after_fee_mean_net_cents"],
            "by_scope": by_scope,
            "agreed_recent_window": recent_window,
            "improvement": self._improvement_summary(),
            "coverage": self.coverage(),
            "promoted": False,
            "callmaker": bool(callmaker),
        }
