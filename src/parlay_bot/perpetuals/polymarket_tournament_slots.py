"""Per-slot tournament, Phase 3 — the LIVE tournament per scope
(registration 2026-12-18, ``rival-per-slot-tournament-20261218/SPEC.md``;
the frozen gate is the 2026-12-05 unification plan §2.6, restated in
the SPEC's frozen rules together with the house money bar).

What this module is: the slot layer over Phase 1's registry and
unified rows, judged with Phase 2's per-scope discipline.

- **One slot per scope.** Each of the twelve Polymarket scopes
  (BTC/ETH/SOL/XRP x 5m/15m/60m) has exactly one slot holder — the
  engine whose calls are that scope's live calls — or the slot is
  EMPTY (holder NULL), the honest no-call state: no pooled
  fallback, no borrowed engine. At first initialization the
  composed incumbent holds every scope. The member face is
  untouched by this layer: one engine, one call stream; the slot
  state is the read model (``slot_states`` / ``live_call``) the
  panel and the Desk export read per scope.
- **Prospective only.** Judgement counts unified rows from
  windows that opened at or after the tournament epoch — the
  moment this layer first initialized, persisted in
  ``rival_poly_tournament_meta``. Phase 1's backfilled history is
  the record the scopes were read from in Phase 0; it is not
  prospective evidence, and no engine takes or loses a slot on it.
- **The bar, per scope, judged on the paired record.** A
  challenger takes a scope from the current holder only when, on
  the windows where BOTH engines fired and settled since the
  epoch (the §2.6 pairing discipline, in net cents after fees on
  the rows' own summary()-semantics net), ALL of these hold:
  >= 150 paired settled (the house settled floor,
  ``MIN_PROSPECTIVE_SETTLED`` — stricter than §2.6's 100, so the
  §2.6 count floor is met by construction); >= 7 distinct UTC
  days (§2.6); the challenger's mean net is positive (the
  money leg as reconciled 2026-12-30 with the owner's
  2026-12-24 earning-bar amendment: positive money is the
  gate, judged with the interval and halves legs; +5c/call
  is reported on the leg as a 'strong' label, never a gate);
  the challenger's total net
  beats the holder's total on the same windows (§2.6's
  beat-the-incumbent leg, and the brief's same-set total-money
  leg — one comparison on a paired set); the challenger ALSO
  beats the holder's full-period total over the epoch, its
  own record with intentional skips at $0 (the
  full_period_money leg, added 2026-12-30 — paired-only
  ranking could promote a challenger whose solo calls lost
  money the pairing never sees); both chronological
  halves of the challenger's paired record are positive (§2.6);
  the day-clustered 95% interval of the paired difference
  (challenger net - holder net, clustered by UTC day, the
  live_grading day-cluster construction) lies entirely above
  zero (§2.6); and the calibration leg — the challenger's
  probability Brier on the paired rows that carry both its
  stated probability and the market's must beat-or-match the
  market's (Phase 2's ruler, judged per scope). An engine that
  states no probability on its rows (the eight trigger variants:
  their claim is timing, graded by the money legs) has no
  probability to trail the market with — the leg is recorded
  ``not_applicable`` and does not block; where an engine states
  probabilities on some paired rows but fewer than the settled
  floor, the leg is ``unproven`` and DOES block — a probability
  claim is judged on evidence or not at all.
- **Killed for a scope.** A challenger whose own prospective
  settled fired record in a scope reaches the settled floor with
  a negative mean net is killed for that scope (house bar:
  negative on a large sample): it stops being judged there, its
  record kept, no un-kill path — a changed engine is a new
  registration. The composed incumbent is never killed; its
  decay is the empty-slot rule's business. A holder that is
  killed loses the slot in the same evaluation.
- **Decay, on the same floors in reverse (§2.6).** A challenger
  holder whose trailing 100 graded calls in the scope run below
  break-even is demoted; the slot returns to the composed
  incumbent. The incumbent itself, decayed below break-even on
  its trailing 100 graded calls with no challenger able to take
  the scope, leaves the slot EMPTY; it reclaims the slot when
  its trailing 100 are back at or above break-even. A former
  holder is an ordinary challenger in its scope and wins the
  slot back by the same bar — the tournament never stops.
- **Freshness.** The evaluator runs on the bot's sweep cadence
  (throttled to 600 s in bot.py); every scope's
  ``last_evaluated_at`` is stamped every cycle, so no promotion
  or standing ever rests on an evaluation older than §2.6's 48h
  freshness line.
- **One transition per scope per cycle**, promotion judged
  before decay, so the append-only slot log
  (``rival_poly_tournament_slot_log``) reads as a clean sequence
  of holder changes with their evidence. Kills are recorded in
  ``rival_poly_tournament_engine_state``, not the slot log.

The $0.75 entry-price cap (live, PR #1056) and the [0.70, 0.90]
entry band (60m cap-only exception) bind whoever holds the slot
identically — they are properties of the engines' recorded rows
(Phase 1 stamped them from the live constants), not of this
layer, and this layer changes neither. Nothing here pools across
scopes: every judgement, state, and read takes one scope.
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import UTC, datetime

from parlay_bot.perpetuals.polymarket_improvement import (
    MIN_PROSPECTIVE_SETTLED,
)
from parlay_bot.perpetuals.polymarket_tournament import (
    INCUMBENT_ENGINE_ID,
    SCOPES,
    scope_key,
)
from parlay_bot.storage.query_scope import no_parallel_queries

# The house settled floor, imported from the improvement layer —
# the same 150 the calibration bar and the composed gate use.
MIN_PAIRED_SETTLED = MIN_PROSPECTIVE_SETTLED

# §2.6's distinct-days floor for a paired record.
MIN_DISTINCT_DAYS = 7

# The money labels (owner amendment 2026-12-24, reconciled
# into the takeover test 2026-12-30 on the owner's order to
# follow the outside diagnosis): the earning bar's money
# content is POSITIVE money judged with the day-clustered
# interval and both-halves legs — +5c/call is a 'strong'
# LABEL on a record, never a gate. Row nets are dollars
# (payout - entry - fee), so the label line is 0.05 dollars
# per call. Before this reconciliation the money_bar leg
# demanded > +5c as a takeover condition, which contradicted
# the amendment: a +2.80c challenger beating a +0.81c holder
# over 350 shared windows failed on this leg alone.
STRONG_LABEL_MEAN_NET = 0.05

# §2.6's decay ruler: break-even judged on the trailing this-many
# graded calls.
TRAILING_CALLS = 100

EPOCH_KEY = "epoch_window_start"

SLOT_KINDS = (
    "promotion", "demotion_killed", "demotion_decay",
    "slot_emptied", "slot_restored",
)


def _round(value, digits=6):
    return None if value is None else round(float(value), digits)


def _day_of(window_start: int) -> str:
    return datetime.fromtimestamp(int(window_start), UTC).date().isoformat()


def day_cluster_ci(day_diffs: dict) -> dict | None:
    """Day-clustered 95% interval for a paired mean difference:
    per-day means of the paired differences, the centre the mean
    of the day means, the half-width 1.96 standard errors of the
    day means — the same construction as
    ``live_grading._day_cluster_ci``, from raw differences.
    None when fewer than two days carry differences (no interval
    exists to judge)."""
    days = sorted(day_diffs)
    if len(days) < 2:
        return None
    means = [sum(day_diffs[day]) / len(day_diffs[day]) for day in days]
    centre = sum(means) / len(means)
    var = sum((mean - centre) ** 2 for mean in means) / (len(means) - 1)
    half = 1.96 * math.sqrt(var / len(means))
    return {"lower": _round(centre - half), "upper": _round(centre + half),
            "centre": _round(centre), "days": len(means)}


def judge_pairing(paired: list, full: dict | None = None) -> dict:
    """The frozen bar judged on ONE challenger's paired record
    against the current holder in ONE scope. ``paired`` is the
    chronological list of windows where both engines fired and
    settled: dicts with ``window_start``, ``challenger_net``,
    ``holder_net``, ``direction``, ``outcome`` and the
    challenger's ``probability_up`` / ``market_probability_up``
    (either may be None). Pure: the same rows always judge the
    same verdict, and every leg reports its own value so a failed
    promotion names the leg that failed.

    ``full`` carries each engine's FULL-period record over the
    same epoch — its own settled total with intentional skips
    counting $0 — and adds the ``full_period_money`` leg: a
    challenger whose solo calls lose money the paired record
    never sees must not take the slot on the paired record
    alone (2026-12-30 outside diagnosis, reproduced in code:
    paired-only ranking promoted a challenger at +$0.87 full
    over an incumbent at +$20.33 full). The live evaluator
    always supplies ``full``; it is optional only so pure
    callers can still judge the paired legs on their own."""
    n = len(paired)
    challenger_total = sum(float(row["challenger_net"]) for row in paired)
    holder_total = sum(float(row["holder_net"]) for row in paired)
    challenger_mean = challenger_total / n if n else None
    days = {_day_of(row["window_start"]) for row in paired}
    split = n // 2
    first_half = sum(
        float(row["challenger_net"]) for row in paired[:split])
    second_half = sum(
        float(row["challenger_net"]) for row in paired[split:])
    diffs_by_day: dict = {}
    for row in paired:
        diffs_by_day.setdefault(_day_of(row["window_start"]), []).append(
            float(row["challenger_net"]) - float(row["holder_net"]))
    ci = day_cluster_ci(diffs_by_day)
    brier_n = 0
    challenger_brier_sum = 0.0
    market_brier_sum = 0.0
    for row in paired:
        probability = row.get("probability_up")
        market = row.get("market_probability_up")
        if probability is None or market is None:
            continue
        up = row["direction"] == "UP"
        engine_p = float(probability) if up else 1.0 - float(probability)
        market_p = float(market) if up else 1.0 - float(market)
        won = 1.0 if row["outcome"] == row["direction"] else 0.0
        challenger_brier_sum += (engine_p - won) ** 2
        market_brier_sum += (market_p - won) ** 2
        brier_n += 1
    challenger_brier = challenger_brier_sum / brier_n if brier_n else None
    market_brier = market_brier_sum / brier_n if brier_n else None
    if brier_n == 0:
        calibration_status = "not_applicable"
        calibration_pass = True
    elif brier_n < MIN_PAIRED_SETTLED:
        calibration_status = "unproven"
        calibration_pass = False
    else:
        calibration_status = "judged"
        calibration_pass = challenger_brier <= market_brier
    legs = {
        "paired_settled": {
            "value": n, "floor": MIN_PAIRED_SETTLED,
            "pass": n >= MIN_PAIRED_SETTLED},
        "distinct_days": {
            "value": len(days), "floor": MIN_DISTINCT_DAYS,
            "pass": len(days) >= MIN_DISTINCT_DAYS},
        "money_bar": {
            "value_cents": _round(
                challenger_mean * 100 if challenger_mean is not None
                else None, 4),
            "floor_cents": 0.0,
            "pass": challenger_mean is not None
            and challenger_mean > 0,
            "strong_floor_cents": STRONG_LABEL_MEAN_NET * 100,
            "strong": challenger_mean is not None
            and challenger_mean > STRONG_LABEL_MEAN_NET},
        "beats_holder": {
            "challenger_total_cents": _round(challenger_total * 100, 4),
            "holder_total_cents": _round(holder_total * 100, 4),
            "pass": n > 0 and challenger_total > holder_total},
        "both_halves_positive": {
            "first_half_cents": _round(first_half * 100, 4),
            "second_half_cents": _round(second_half * 100, 4),
            "pass": n >= 2 and first_half > 0 and second_half > 0},
        "paired_difference_ci": {
            "ci": ci,
            "pass": ci is not None and ci["lower"] > 0},
        "calibration_not_trailing": {
            "status": calibration_status, "brier_n": brier_n,
            "challenger_brier": _round(challenger_brier),
            "market_brier": _round(market_brier),
            "pass": calibration_pass},
    }
    if full is None:
        legs["full_period_money"] = {
            "status": "not_applicable", "pass": True}
    else:
        legs["full_period_money"] = {
            "status": "judged",
            "challenger_total_cents": _round(
                float(full["challenger_total"]) * 100, 4),
            "holder_total_cents": _round(
                float(full["holder_total"]) * 100, 4),
            "challenger_settled": int(full["challenger_settled"]),
            "holder_settled": int(full["holder_settled"]),
            "pass": float(full["challenger_total"])
            > float(full["holder_total"])}
    return {
        "paired_settled": n,
        "distinct_days": len(days),
        "challenger_total_net": challenger_total,
        "holder_total_net": holder_total,
        "full_challenger_total_net": (
            None if full is None else float(full["challenger_total"])),
        "full_holder_total_net": (
            None if full is None else float(full["holder_total"])),
        "challenger_mean_net_cents": (
            challenger_mean * 100 if challenger_mean is not None else None),
        "legs": legs,
        "passes": all(leg["pass"] for leg in legs.values()),
    }


class ScopeTournament:
    """The live per-scope tournament: slot state, the promotion /
    demotion / kill evaluator, and the per-scope live-call read
    model. Written only by ``evaluate_once`` (the sweep); every
    other method is a read. One instance serves every scope; the
    scope key is the identity of every judgement — nothing is
    ever pooled across scopes."""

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
                        rival_poly_tournament_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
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
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_tournament_engine_state (
                        scope_key TEXT NOT NULL,
                        engine_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        PRIMARY KEY(scope_key, engine_id)
                    );
                """)
                row = conn.execute(
                    """SELECT value FROM rival_poly_tournament_meta
                       WHERE key=?""",
                    (EPOCH_KEY,),
                ).fetchone()
                if row is None:
                    # The tournament epoch: windows opening before
                    # this moment are Phase 1's backfilled record,
                    # never prospective evidence.
                    conn.execute(
                        """INSERT INTO rival_poly_tournament_meta
                           (key, value) VALUES (?,?)""",
                        (EPOCH_KEY, str(int(time.time()))),
                    )
                stamp = datetime.now(UTC).isoformat()
                for asset, horizon in SCOPES:
                    key = scope_key(asset, horizon)
                    conn.execute(
                        """INSERT INTO rival_poly_tournament_slots
                           (scope_key, holder_engine_id, updated_at,
                            last_evaluated_at, evidence_json)
                           VALUES (?,?,?,NULL,?)
                           ON CONFLICT(scope_key) DO NOTHING""",
                        (key, INCUMBENT_ENGINE_ID, stamp,
                         json.dumps({"seeded": "incumbent_holds_at_open"})),
                    )
                registrations = conn.execute(
                    """SELECT scope_key, engine_id
                       FROM rival_poly_tournament_registry""",
                ).fetchall()
                for registration in registrations:
                    conn.execute(
                        """INSERT INTO
                           rival_poly_tournament_engine_state
                           (scope_key, engine_id, status, updated_at,
                            evidence_json)
                           VALUES (?,?,?,?,'{}')
                           ON CONFLICT(scope_key, engine_id)
                           DO NOTHING""",
                        (registration["scope_key"],
                         registration["engine_id"], "active", stamp),
                    )
            self._initialized = True

    def epoch_window_start(self) -> int:
        """The persisted tournament epoch: only windows opening
        at or after it are prospective evidence."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT value FROM rival_poly_tournament_meta
                   WHERE key=?""",
                (EPOCH_KEY,),
            ).fetchone()
        return int(row["value"])

    # ---- reads ---------------------------------------------------------

    def slot_state(self, scope: str) -> dict | None:
        """One scope's slot state: the holder's engine ID, or
        ``holder=None`` with ``empty=True`` — the honest no-call
        state for that scope."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT holder_engine_id, updated_at,
                          last_evaluated_at, evidence_json
                   FROM rival_poly_tournament_slots
                   WHERE scope_key=?""",
                (scope,),
            ).fetchone()
        if row is None:
            return None
        try:
            evidence = json.loads(row["evidence_json"])
        except (TypeError, ValueError):
            evidence = {}
        holder = row["holder_engine_id"]
        return {
            "scope": scope, "holder": holder,
            "empty": holder is None,
            "updated_at": row["updated_at"],
            "last_evaluated_at": row["last_evaluated_at"],
            "evidence": evidence,
        }

    def slot_states(self) -> dict:
        """Every scope's slot state, keyed by scope — twelve
        per-scope reads, never a pooled summary."""
        return {scope_key(asset, horizon): self.slot_state(
            scope_key(asset, horizon)) for asset, horizon in SCOPES}

    def current_holder(self, scope: str) -> str | None:
        """The scope's current slot holder engine ID, or None
        when the slot is empty (or the scope unknown)."""
        state = self.slot_state(scope)
        return None if state is None else state["holder"]

    def engine_status(self, scope: str, engine_id: str) -> str | None:
        """One engine's judging status in one scope: ``active``
        or ``killed`` (None when the pair is not registered)."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT status FROM
                       rival_poly_tournament_engine_state
                   WHERE scope_key=? AND engine_id=?""",
                (scope, engine_id),
            ).fetchone()
        return None if row is None else row["status"]

    def live_call(self, scope: str, window_start: int) -> dict:
        """The scope's live call for one window, from the slot
        holder's own unified record — the read model the panel
        and the Desk export consume per scope. An empty slot
        answers ``empty_slot`` (the one-line no-call state); a
        holder that did not fire answers ``no_call`` naming the
        holder; a holder that fired answers its call. No other
        engine's row is ever substituted."""
        self.initialize()
        holder = self.current_holder(scope)
        if holder is None:
            return {"scope": scope, "window_start": int(window_start),
                    "state": "empty_slot", "engine": None, "call": None}
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT slug, direction, entry_price,
                          probability_up, market_probability_up,
                          decided_at, outcome, net
                   FROM rival_poly_tournament_rows
                   WHERE scope_key=? AND engine_id=?
                     AND window_start=? AND state='fired'""",
                (scope, holder, int(window_start)),
            ).fetchone()
        if row is None:
            return {"scope": scope, "window_start": int(window_start),
                    "state": "no_call", "engine": holder, "call": None}
        return {"scope": scope, "window_start": int(window_start),
                "state": "call", "engine": holder,
                "call": dict(row)}

    def summary(self) -> dict:
        """The tournament standing, per scope: holder (or empty),
        last evaluation, and the scope's killed engines. Keyed by
        scope; there is no pooled read."""
        self.initialize()
        epoch = self.epoch_window_start()
        with self.store.connect() as conn:
            killed = conn.execute(
                """SELECT scope_key, engine_id
                   FROM rival_poly_tournament_engine_state
                   WHERE status='killed'
                   ORDER BY scope_key, engine_id""",
            ).fetchall()
        killed_by_scope: dict = {}
        for row in killed:
            killed_by_scope.setdefault(row["scope_key"], []).append(
                row["engine_id"])
        scopes = {}
        for asset, horizon in SCOPES:
            key = scope_key(asset, horizon)
            state = self.slot_state(key)
            scopes[key] = {
                "holder": None if state is None else state["holder"],
                "empty": True if state is None else state["empty"],
                "last_evaluated_at": (
                    None if state is None
                    else state["last_evaluated_at"]),
                "killed": killed_by_scope.get(key, []),
            }
        return {"epoch_window_start": epoch, "scopes": scopes}

    # ---- evaluation ------------------------------------------------------

    def evaluate_once(self, *, now: datetime | None = None) -> dict:
        """One tournament evaluation over every scope: kills,
        then promotion, then decay — at most one holder transition
        per scope, each logged with its evidence. Returns the
        per-scope verdicts. The pair joins run inside the
        no-parallel scope, the record_pending reasoning: parallel
        gathers' DSM segments live in /dev/shm on the database
        host, and this evaluation is phase-aligned with the other
        sweeps."""
        self.initialize()
        stamp = now or datetime.now(UTC)
        if stamp.utcoffset() is None:
            raise ValueError("tournament clock requires timezone")
        stamp = stamp.astimezone(UTC)
        epoch = self.epoch_window_start()
        with no_parallel_queries():
            return {
                scope_key(asset, horizon): self._evaluate_scope(
                    scope_key(asset, horizon), epoch, stamp)
                for asset, horizon in SCOPES
            }

    def _evaluate_scope(self, scope: str, epoch: int,
                        stamp: datetime) -> dict:
        with self.store.connect() as conn:
            registered = conn.execute(
                """SELECT engine_id FROM
                       rival_poly_tournament_registry
                   WHERE scope_key=? ORDER BY engine_id""",
                (scope,),
            ).fetchall()
            engine_ids = [row["engine_id"] for row in registered]
            states = conn.execute(
                """SELECT engine_id, status FROM
                       rival_poly_tournament_engine_state
                   WHERE scope_key=?""",
                (scope,),
            ).fetchall()
            status = {row["engine_id"]: row["status"] for row in states}
            slot = conn.execute(
                """SELECT holder_engine_id FROM
                       rival_poly_tournament_slots
                   WHERE scope_key=?""",
                (scope,),
            ).fetchone()
            holder = None if slot is None else slot["holder_engine_id"]
            own = {engine_id: self._own_stats(conn, scope, engine_id,
                                              epoch)
                   for engine_id in engine_ids}
        holder_before = holder
        transition = None
        verdicts: dict = {}

        # 1. Kill pass: a challenger negative on a judgeable
        # sample stops being judged in this scope; a killed
        # holder loses the slot in the same evaluation.
        for engine_id in engine_ids:
            if engine_id == INCUMBENT_ENGINE_ID \
                    or status.get(engine_id) == "killed":
                continue
            stats = own[engine_id]
            if stats["settled"] >= MIN_PAIRED_SETTLED \
                    and stats["mean_net"] is not None \
                    and stats["mean_net"] < 0:
                self._mark_killed(scope, engine_id, stats, stamp)
                status[engine_id] = "killed"
                if holder == engine_id and transition is None:
                    transition = {
                        "kind": "demotion_killed",
                        "from_holder": holder,
                        "to_holder": INCUMBENT_ENGINE_ID,
                        "evidence": {
                            "killed_engine": engine_id,
                            "own_record": stats},
                    }
                    holder = INCUMBENT_ENGINE_ID

        # 2. Promotion pass: every surviving engine but the
        # holder is judged against the holder (against the
        # incumbent as reference when the slot is empty) on the
        # paired record; the best passer takes the scope.
        if transition is None:
            reference = holder if holder is not None \
                else INCUMBENT_ENGINE_ID
            best = None
            with self.store.connect() as conn:
                for engine_id in engine_ids:
                    if engine_id == reference \
                            or status.get(engine_id) == "killed":
                        continue
                    if own[engine_id]["settled"] < MIN_PAIRED_SETTLED:
                        continue  # paired_n <= own settled count
                    paired = self._paired_rows(
                        conn, scope, engine_id, reference, epoch)
                    verdict = judge_pairing(paired, full={
                        "challenger_total":
                            own[engine_id]["total_net"],
                        "holder_total":
                            own[reference]["total_net"],
                        "challenger_settled":
                            own[engine_id]["settled"],
                        "holder_settled":
                            own[reference]["settled"],
                    })
                    verdict["engine"] = engine_id
                    verdict["reference"] = reference
                    verdicts[engine_id] = verdict
                    if not verdict["passes"]:
                        continue
                    if best is None \
                            or verdict["challenger_total_net"] \
                            > best["challenger_total_net"] \
                            or (verdict["challenger_total_net"]
                                == best["challenger_total_net"]
                                and engine_id < best["engine"]):
                        best = verdict
            if best is not None:
                transition = {
                    "kind": "promotion",
                    "from_holder": holder,
                    "to_holder": best["engine"],
                    "evidence": best,
                }
                holder = best["engine"]

        # 3. Decay pass (§2.6, the same floors in reverse): a
        # holder running below break-even on its trailing 100
        # graded calls loses the slot — a challenger holder to
        # the incumbent, the incumbent to the empty state. An
        # empty slot returns to the incumbent when its trailing
        # 100 are back at or above break-even.
        if transition is None:
            if holder is None:
                stats = own[INCUMBENT_ENGINE_ID]
                if stats["trailing_n"] >= TRAILING_CALLS \
                        and stats["trailing_mean_net"] is not None \
                        and stats["trailing_mean_net"] >= 0:
                    transition = {
                        "kind": "slot_restored",
                        "from_holder": None,
                        "to_holder": INCUMBENT_ENGINE_ID,
                        "evidence": {"own_record": stats},
                    }
                    holder = INCUMBENT_ENGINE_ID
            elif holder == INCUMBENT_ENGINE_ID:
                stats = own[INCUMBENT_ENGINE_ID]
                if stats["trailing_n"] >= TRAILING_CALLS \
                        and stats["trailing_mean_net"] is not None \
                        and stats["trailing_mean_net"] < 0:
                    transition = {
                        "kind": "slot_emptied",
                        "from_holder": holder,
                        "to_holder": None,
                        "evidence": {"own_record": stats},
                    }
                    holder = None
            else:
                stats = own[holder]
                if stats["trailing_n"] >= TRAILING_CALLS \
                        and stats["trailing_mean_net"] is not None \
                        and stats["trailing_mean_net"] < 0:
                    transition = {
                        "kind": "demotion_decay",
                        "from_holder": holder,
                        "to_holder": INCUMBENT_ENGINE_ID,
                        "evidence": {"own_record": stats},
                    }
                    holder = INCUMBENT_ENGINE_ID

        evidence = {
            "holder_before": holder_before, "holder_after": holder,
            "transition": None if transition is None
            else transition["kind"],
            "verdicts": {
                engine_id: {
                    "passes": verdict["passes"],
                    "paired_settled": verdict["paired_settled"],
                    "challenger_mean_net_cents": _round(
                        verdict["challenger_mean_net_cents"], 4),
                    "legs": {
                        name: leg["pass"]
                        for name, leg in verdict["legs"].items()},
                }
                for engine_id, verdict in verdicts.items()},
        }
        self._record_evaluation(scope, holder, transition, evidence,
                                stamp)
        return {"scope": scope, **evidence}

    def _own_stats(self, conn, scope: str, engine_id: str,
                   epoch: int) -> dict:
        """One engine's own prospective record in one scope:
        settled fired count and mean net over the whole record,
        and the trailing-100 break-even read for the decay rule.
        Settled = outcome stamped and net graded (the rows'
        summary()-semantics net)."""
        row = conn.execute(
            """SELECT COUNT(*) AS n, SUM(net) AS net_sum
               FROM rival_poly_tournament_rows
               WHERE scope_key=? AND engine_id=?
                 AND window_start>=? AND state='fired'
                 AND outcome IN ('UP','DOWN') AND net IS NOT NULL""",
            (scope, engine_id, int(epoch)),
        ).fetchone()
        settled = int(row["n"])
        net_sum = float(row["net_sum"] or 0.0)
        trailing = conn.execute(
            """SELECT net FROM rival_poly_tournament_rows
               WHERE scope_key=? AND engine_id=?
                 AND window_start>=? AND state='fired'
                 AND outcome IN ('UP','DOWN') AND net IS NOT NULL
               ORDER BY window_start DESC, slug DESC
               LIMIT ?""",
            (scope, engine_id, int(epoch), TRAILING_CALLS),
        ).fetchall()
        trailing_n = len(trailing)
        trailing_sum = sum(float(item["net"]) for item in trailing)
        return {
            "settled": settled,
            "total_net": net_sum,
            "total_net_cents": _round(net_sum * 100, 4),
            "mean_net": net_sum / settled if settled else None,
            "mean_net_cents": (
                _round(net_sum / settled * 100, 4) if settled else None),
            "trailing_n": trailing_n,
            "trailing_mean_net": (
                trailing_sum / trailing_n if trailing_n else None),
            "trailing_mean_net_cents": (
                _round(trailing_sum / trailing_n * 100, 4)
                if trailing_n else None),
        }

    def _paired_rows(self, conn, scope: str, challenger_id: str,
                     holder_id: str, epoch: int) -> list:
        """The paired record: windows where BOTH engines fired
        and settled since the epoch, chronological — the only
        windows either engine's claim is judged on (§2.6)."""
        rows = conn.execute(
            """SELECT c.slug AS slug, c.window_start AS window_start,
                      c.net AS challenger_net, h.net AS holder_net,
                      c.direction AS direction,
                      c.outcome AS outcome,
                      c.probability_up AS probability_up,
                      c.market_probability_up AS market_probability_up
               FROM rival_poly_tournament_rows c
               JOIN rival_poly_tournament_rows h
                 ON h.engine_id=? AND h.slug=c.slug
               WHERE c.engine_id=? AND c.scope_key=?
                 AND h.scope_key=?
                 AND c.window_start>=?
                 AND c.state='fired' AND h.state='fired'
                 AND c.outcome IN ('UP','DOWN')
                 AND h.outcome IN ('UP','DOWN')
                 AND c.net IS NOT NULL AND h.net IS NOT NULL
               ORDER BY c.window_start, c.slug""",
            (holder_id, challenger_id, scope, scope, int(epoch)),
        ).fetchall()
        return [dict(row) for row in rows]

    def _mark_killed(self, scope: str, engine_id: str, stats: dict,
                     stamp: datetime):
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_tournament_engine_state
                   (scope_key, engine_id, status, updated_at,
                    evidence_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(scope_key, engine_id) DO UPDATE SET
                       status=excluded.status,
                       updated_at=excluded.updated_at,
                       evidence_json=excluded.evidence_json""",
                (scope, engine_id, "killed", stamp.isoformat(),
                 json.dumps({"own_record": stats})),
            )

    def _record_evaluation(self, scope: str, holder, transition,
                           evidence: dict, stamp: datetime):
        """Stamp the scope's evaluation (freshness), move the
        slot on a transition, and append the transition to the
        slot log with its evidence — one write set per scope per
        cycle."""
        payload = json.dumps(evidence)
        with self._lock, self.store.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_tournament_slots
                   (scope_key, holder_engine_id, updated_at,
                    last_evaluated_at, evidence_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(scope_key) DO UPDATE SET
                       holder_engine_id=excluded.holder_engine_id,
                       updated_at=excluded.updated_at,
                       last_evaluated_at=excluded.last_evaluated_at,
                       evidence_json=excluded.evidence_json""",
                (scope, holder,
                 stamp.isoformat() if transition is not None
                 else self._slot_updated_at(conn, scope, stamp),
                 stamp.isoformat(), payload),
            )
            if transition is not None:
                conn.execute(
                    """INSERT INTO rival_poly_tournament_slot_log
                       (scope_key, kind, from_holder, to_holder, at,
                        evidence_json)
                       VALUES (?,?,?,?,?,?)""",
                    (scope, transition["kind"],
                     transition["from_holder"], transition["to_holder"],
                     stamp.isoformat(),
                     json.dumps(transition["evidence"])),
                )

    def _slot_updated_at(self, conn, scope: str,
                         stamp: datetime) -> str:
        """The slot row's standing updated_at when this cycle
        changed no holder: the row's existing stamp (transitions
        own updated_at; evaluations own last_evaluated_at)."""
        row = conn.execute(
            """SELECT updated_at FROM rival_poly_tournament_slots
               WHERE scope_key=?""",
            (scope,),
        ).fetchone()
        return stamp.isoformat() if row is None else row["updated_at"]
