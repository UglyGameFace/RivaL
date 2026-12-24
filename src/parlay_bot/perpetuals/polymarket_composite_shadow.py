"""Backup-reference shadow for the composed engine (2026-12-23).

The composed engine's fire-moment read stands or falls on one input:
the live Chainlink TWAP-60s index Polymarket settles these markets
on, delivered by the PolyBolt stream. When that stream is refused —
as it has been since 2026-12-21, first ``chainlink_key_required``,
then ``chainlink_not_entitled`` — every read dies at the stream bar
and every composed decision is ``unavailable``: the engine is alive
and deciding on schedule, and the would-be decisions are lost.

This module records those would-be decisions as a SHADOW, from the
one backup source the bot already collects: the SpotReference
composite (median of Coinbase/Bitstamp/Gemini/Bitfinex spot books,
``spot_reference.combine`` — the same composite access the spot-parity
recorder of PR #1082 uses; no second composite client exists here).

What the shadow is, and is not:

- It computes the learner's 20-feature vector with the composite in
  place of the TWAP reference — book 10 from the notice, the oracle
  3 from the composite price and a composite-derived volatility,
  perp estate 7 — under its OWN method label
  (``spot-composite-median-1m``) and its OWN provenance
  (``composite_shadow``), scores it with the learner's current
  weights (``learner_read`` — a pure read; no observation rows, no
  training), and applies the composed engine's own decision rule
  (``decide`` / ``agreement_edge`` from ``polymarket_composed``,
  edge priced on the shadow's raw probability) to record the
  would-be call: agree / veto / skip / capped, or the honest state
  that stopped it.
- It writes ONLY its own table, ``rival_poly_composite_shadow_decisions``.
  No live surface reads it: not the composed ledger, not the Desk,
  not the tournament, not training. The live path is untouched —
  ``oracle_features`` still hard-rejects every non-Chainlink method
  for the 5/15-minute scopes, and this module never calls it. When
  the primary read succeeds, the live decision is exactly what it
  would have been; the shadow merely records alongside, carrying the
  primary's own price / volatility / probability / decision on the
  same row so the overlap proofs below need no other table.
- Its rows grade against the venue's own settlement outcomes
  (``rival_polymarket_ai_outcomes``), exactly like the composed
  ledger: the markets are real and really settle, so the shadow
  accrues a true record of what the backup definition would have
  done — the evidence the 2026-12-23 backup-feed investigation
  (``~/workspace/rival-backup-reference-feed-20261223/REPORT.md``)
  requires before any live fallback could ever be trusted:
  (i) its own per-scope evidence bar, (ii) price deviation vs the
  primary when both exist, (iii) volatility equivalence measured
  side by side, (iv) same-fire direction agreement, (v) segregation,
  proven by query — this module's ``summary()`` computes (i)–(iv)
  from this table alone.

The volatility statistic is the shadow's own, frozen here, and is
NOT the TWAP's: the composite has no sub-minute series, so the
volatility is computed from its trailing one-minute median closes
(log returns between consecutive closes, scaled to the window's
remaining life with the same square-root-of-time form the primary
uses). How differently it runs from the TWAP volatility is exactly
what the shadow record exists to measure; nothing here claims the
two are equivalent.

Bars the shadow read must pass (its own, mirroring the primary's
numeric bars where the composite can honestly meet them): a fresh
notice with a published strike; a formed composite (``combine``
already enforces a 3-of-4 quorum, source books <=15 s old, <=1%
venue divergence, >=120 consecutive 1-minute bars); composite age
<=25 s and quote alignment <=20 s against the notice; window
remaining life in (5 s, 3600 s]; >=4 one-minute log returns for the
volatility; computed volatility in (0, 20]%. A bar that fails is
recorded as the row's state detail — the shadow records its own
failures with the same honesty the primary records its own.
"""
from __future__ import annotations

import hashlib
import itertools
import math
import statistics
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    MODEL as LEARNER_MODEL,
)
from parlay_bot.perpetuals.polymarket_full_context import (
    perp_context_features,
)
from parlay_bot.perpetuals.polymarket_learning import book_features
from parlay_bot.perpetuals.polymarket_trigger import _table_columns

MODEL = "polymarket-composite-shadow-v1"
METHOD = "spot-composite-median-1m"
PROVENANCE = "composite_shadow"
FEATURE_CONTRACT = "book10-oracle3-xvenue4-context3-v1"

# Fire-offset test lanes (pre-registered 2026-12-24,
# rival-fire-offset-test-preregistration-20261223): the trigger
# models whose fires this recorder also shadows when the test's
# flag is on, mapped to their earliest-fire floor in seconds. Each
# lane is the base trigger rule with exactly that one setting
# changed; the base model is the +120 s CONTROL lane. Rows stay
# keyed by trigger model — the ledger separation every RivaL
# challenger uses — and no live surface reads any lane's rows:
# the big-gap fallback consults the base model's rows only, by
# its own key, exactly as before.
OFFSET_LANES = {
    "polymarket-desk-trigger-early30-v1": 30,
    "polymarket-desk-trigger-early60-v1": 60,
    "polymarket-desk-trigger-v1": 120,
    "polymarket-desk-trigger-late180-v1": 180,
}
OFFSET_CONTROL_MODEL = "polymarket-desk-trigger-v1"

# The shadow volatility's frozen shape: log returns between the
# trailing one-minute median closes (at most VOL_MAX_CLOSES closes =
# VOL_MAX_CLOSES-1 returns), scaled to the window's remaining life.
VOL_MAX_CLOSES = 11
VOL_MIN_RETURNS = 4
# Freshness bars, mirroring the primary read's own numbers
# (oracle_features: reference observed <=25 s ago, quote-to-reference
# alignment <=20 s).
COMPOSITE_MAX_AGE_SECONDS = 25.0
QUOTE_ALIGNMENT_SECONDS = 20.0

DECISIONS = ("agree", "veto", "skip", "cold", "unavailable", "capped")


def composite_volatility_pct(candles, *, remaining_seconds: float):
    """The shadow volatility from the composite's 1-minute closes.

    ``candles`` is ``combine``'s candle list — (epoch, open, close)
    triples of consecutive one-minute bars. The estimator takes the
    trailing consecutive run ending at the newest bar (at most
    VOL_MAX_CLOSES closes), forms log returns between consecutive
    closes, and scales their root-mean-square to the window's
    remaining life: ``100 * sqrt(mean(r^2) * remaining / 60)`` — the
    primary's square-root-of-time form, with a 60-second step because
    one minute is the finest step this source has.

    Returns ``(volatility_pct, returns_used, span_seconds,
    closes_used)`` where ``closes_used`` is the [(epoch, close)]
    tail the estimate came from, or None when the tail cannot carry
    an estimate (fewer than VOL_MIN_RETURNS returns, a non-positive
    or non-finite close, or a non-positive remaining life)."""
    if not candles or not math.isfinite(remaining_seconds) \
            or remaining_seconds <= 0:
        return None
    rows = sorted((int(t), float(c)) for t, _o, c in candles)
    if any(not math.isfinite(c) or c <= 0 for _t, c in rows):
        return None
    # The trailing consecutive run: walk back from the newest bar
    # while steps are exactly one minute; a gap truncates the run
    # rather than being bridged.
    run = [rows[-1]]
    for prev in reversed(rows[:-1]):
        if run[0][0] - prev[0] != 60:
            break
        run.insert(0, prev)
        if len(run) >= VOL_MAX_CLOSES:
            break
    if len(run) - 1 < VOL_MIN_RETURNS:
        return None
    squared = [math.log(b[1] / a[1]) ** 2
               for a, b in itertools.pairwise(run)
               if b[0] - a[0] == 60]
    if len(squared) < VOL_MIN_RETURNS:
        return None
    volatility = 100.0 * math.sqrt(
        (sum(squared) / len(squared)) * remaining_seconds / 60.0)
    if not math.isfinite(volatility):
        return None
    return volatility, len(squared), float(run[-1][0] - run[0][0]), run


def composite_shadow_features(store, notice, *, composite_price: float,
                              composite_volatility_pct: float,
                              composite_at: datetime, now: datetime
                              ) -> tuple[float, ...]:
    """The learner's 20 features with the composite as the reference.

    Same layout and same transforms as ``oracle_features`` + the
    perp estate (book 10, then distance / distance-over-volatility /
    volatility with the primary's own clamps, then estate 7) — the
    vector the current weights were trained to read — but validated
    under the SHADOW's bars, not the oracle contract's: no method
    check, no rules check (the market's rules name Chainlink; that
    is precisely the definition this shadow departs from, under its
    own label). Raises ValueError with a stable reason token when a
    bar fails: ``composite_stale``, ``quote_misaligned``,
    ``window_remaining``, ``volatility_invalid``, ``no_strike``."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("clock_unaware")
    checked = now.astimezone(UTC)
    if composite_at.tzinfo is None or composite_at.utcoffset() is None:
        raise ValueError("composite_stale")
    observed = composite_at.astimezone(UTC)
    if not notice.price_to_beat \
            or not math.isfinite(float(notice.price_to_beat)) \
            or float(notice.price_to_beat) <= 0:
        raise ValueError("no_strike")
    if not math.isfinite(composite_price) or composite_price <= 0:
        raise ValueError("composite_stale")
    age = (checked - observed).total_seconds()
    if not 0 <= age <= COMPOSITE_MAX_AGE_SECONDS:
        raise ValueError("composite_stale")
    quoted = notice.quote_at
    if quoted.tzinfo is None or quoted.utcoffset() is None \
            or abs((quoted - observed).total_seconds()) \
            > QUOTE_ALIGNMENT_SECONDS:
        raise ValueError("quote_misaligned")
    remaining = (notice.expires - checked).total_seconds()
    if not 5 < remaining <= 3600:
        raise ValueError("window_remaining")
    if not math.isfinite(composite_volatility_pct) \
            or not 0 < composite_volatility_pct <= 20:
        raise ValueError("volatility_invalid")
    base = book_features(notice)
    distance_pct = 100.0 * math.log(
        composite_price / float(notice.price_to_beat))
    return (*base,
            max(-5.0, min(5.0, distance_pct)),
            max(-5.0, min(5.0,
                          distance_pct / composite_volatility_pct)),
            min(5.0, composite_volatility_pct),
            *perp_context_features(store, notice.asset, now=checked))


class CompositeShadowRecorder:
    """The backup-reference shadow ledger: one row per base-variant
    trigger fire, in its own table, graded on the venue's own
    settlement outcomes. Writes nothing anywhere else, ever."""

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
                        rival_poly_composite_shadow_decisions (
                        id {auto_id},
                        shadow_model TEXT NOT NULL,
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        resolution_source TEXT NOT NULL,
                        decided_at TEXT NOT NULL,
                        fire_recorded_at TEXT,
                        provenance TEXT NOT NULL,
                        method TEXT NOT NULL,
                        primary_read_state TEXT,
                        primary_state_detail TEXT,
                        primary_decision TEXT,
                        trigger_direction TEXT NOT NULL,
                        entry_price DOUBLE PRECISION,
                        strike_price DOUBLE PRECISION,
                        strike_source TEXT,
                        composite_price DOUBLE PRECISION,
                        composite_at TEXT,
                        composite_age_seconds DOUBLE PRECISION,
                        composite_sources TEXT,
                        composite_volatility_pct DOUBLE PRECISION,
                        vol_returns INTEGER,
                        vol_span_seconds DOUBLE PRECISION,
                        primary_price DOUBLE PRECISION,
                        primary_volatility_pct DOUBLE PRECISION,
                        primary_probability_up DOUBLE PRECISION,
                        primary_direction TEXT,
                        deviation_bp DOUBLE PRECISION,
                        distance_pct DOUBLE PRECISION,
                        features_json TEXT,
                        learner_model TEXT NOT NULL,
                        learner_state TEXT NOT NULL,
                        state_detail TEXT,
                        probability_up DOUBLE PRECISION,
                        learner_direction TEXT,
                        weights_sha256 TEXT, weights_updates INTEGER,
                        decision TEXT NOT NULL,
                        evidence_sha256 TEXT NOT NULL,
                        evidence_json TEXT NOT NULL,
                        UNIQUE(trigger_model, slug)
                    );
                    CREATE INDEX IF NOT EXISTS
                        idx_poly_composite_shadow_slug
                        ON rival_poly_composite_shadow_decisions(slug);
                """)
            self._initialized = True

    # ---- recording ---------------------------------------------------

    def _primary_context(self, *, trigger_model: str, slug: str):
        """The primary's own record for this fire, read after the
        fact from its own tables: the S2 read's state / probability /
        direction, and the composed decision when one exists. Best
        effort — an absent read leaves the fields None, which is
        the row's truth (the fire-moment observer records the read
        before the shadow runs; the sweep's as-of reads are not
        shadowed at all)."""
        context = {"read_state": None, "read_detail": None,
                   "read_recorded_at": None, "probability_up": None,
                   "direction": None, "decision": None}
        try:
            with self.store.connect() as conn:
                if "provenance" in _table_columns(
                        conn, self.store.database.backend,
                        "rival_poly_trigger_learner_reads"):
                    read = conn.execute(
                        """SELECT learner_state, state_detail,
                                  recorded_at, probability_up,
                                  learner_direction
                           FROM rival_poly_trigger_learner_reads
                           WHERE trigger_model=? AND slug=?""",
                        (trigger_model, slug)).fetchone()
                    if read is not None:
                        context.update(
                            read_state=read["learner_state"],
                            read_detail=read["state_detail"],
                            read_recorded_at=str(read["recorded_at"]),
                            probability_up=read["probability_up"],
                            direction=read["learner_direction"])
                decision = conn.execute(
                    """SELECT decision
                       FROM rival_poly_composed_decisions
                       WHERE trigger_model=? AND slug=?""",
                    (trigger_model, slug)).fetchone()
                if decision is not None:
                    context["decision"] = decision["decision"]
        except Exception:  # noqa: BLE001 - context is evidence, not a gate
            return context
        return context

    def record_for_fire(self, *, fire: dict, notice=None, composite=None,
                        primary_reference=None,
                        primary_read_state: str | None = None,
                        strike_source: str | None = None,
                        entry_price_cap_enabled: bool = False,
                        now: datetime | None = None) -> str:
        """Record the shadow decision for one base-variant fire.

        ``fire`` is the trigger's own record (as in
        ``TriggerLearnerMeasurement.record_for_fire``); ``notice``
        the fresh listing notice captured at the fire; ``composite``
        the SpotReference ``combine`` result for the fire's asset at
        the fire moment (or None when the composite abstained);
        ``primary_reference`` the verified TWAP reference when the
        primary read produced one (its price/volatility ride along
        for the overlap proofs). Returns the recorded learner state,
        or ``duplicate`` when this fire already has its row.
        Never raises — a shadow failure is recorded as the state,
        because nothing live may ever depend on this module."""
        from parlay_bot.perpetuals.polymarket_composed import (
            agreement_edge,
            decide,
        )
        from parlay_bot.perpetuals.polymarket_trigger_measurement import (
            learner_read,
        )

        stamp = now or datetime.now(UTC)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            stamp = stamp.replace(tzinfo=UTC)
        stamp = stamp.astimezone(UTC)
        state = "missing_features"
        detail = None
        features = None
        read = {"probability_up": None, "direction": None,
                "weights_sha256": None, "weights_updates": None}
        composite_price = None
        composite_at = None
        composite_age = None
        composite_sources = None
        volatility = None
        vol_returns = None
        vol_span = None
        vol_closes = None
        distance_pct = None
        try:
            if notice is None:
                detail = "no_notice"
            elif composite is None:
                detail = "no_composite"
            else:
                composite_price = float(composite["price"])
                composite_at = composite["at"]
                if isinstance(composite_at, str):
                    composite_at = datetime.fromisoformat(composite_at)
                composite_age = (stamp - composite_at).total_seconds()
                sources = composite.get("sources") or {}
                composite_sources = ",".join(sorted(sources))
                remaining = (notice.expires - stamp).total_seconds()
                estimate = composite_volatility_pct(
                    composite.get("candles") or [],
                    remaining_seconds=remaining)
                if estimate is None:
                    detail = "vol_insufficient"
                else:
                    volatility, vol_returns, vol_span, vol_closes = \
                        estimate
                    try:
                        features = composite_shadow_features(
                            self.store, notice,
                            composite_price=composite_price,
                            composite_volatility_pct=volatility,
                            composite_at=composite_at, now=stamp)
                    except (ValueError, TypeError) as exc:
                        detail = f"features_rejected:{exc}"[:300]
                        features = None
                    else:
                        if notice.price_to_beat:
                            distance_pct = 100.0 * math.log(
                                composite_price
                                / float(notice.price_to_beat))
                        if not all(math.isfinite(x) for x in features):
                            detail = "nonfinite_features"
                            features = None
                        else:
                            read = learner_read(
                                self.store, asset=fire["asset"],
                                horizon=int(fire["horizon"]),
                                resolution_source=fire[
                                    "resolution_source"],
                                features=features)
                            state = read["state"]
                            detail = read.get("detail")
        except Exception as exc:  # noqa: BLE001 - shadow never breaks
            state, detail = "error", f"{type(exc).__name__}:{exc}"[:300]
        # The composition rule, applied to the shadow's own read:
        # exactly the composed engine's rule (decide + agreement_edge
        # on the recorded probability), so agree/veto/skip/capped
        # mean the same thing here as there. The edge is priced on
        # the shadow's raw probability — the composed engine's
        # calibration-promotion consult is a live-path refinement
        # the shadow does not borrow; the evidence names the
        # probability the agreement was priced on, as there.
        decision = "unavailable"
        edge = fee = None
        if state == "ok":
            if read["direction"] == fire["direction"]:
                edge, fee = agreement_edge(
                    probability_up=read["probability_up"],
                    direction=fire["direction"],
                    entry_price=fire.get("entry_price"),
                    asset=fire["asset"], horizon=int(fire["horizon"]),
                    issued_at=fire["issued_at"])
            decision = decide(
                learner_state=state, learner_direction=read["direction"],
                trigger_direction=fire["direction"], edge=edge,
                entry_price=fire.get("entry_price"),
                price_cap_enabled=entry_price_cap_enabled)
        elif state == "cold":
            decision = "cold"
        primary = self._primary_context(
            trigger_model=fire["trigger_model"], slug=fire["slug"])
        if primary_read_state is None:
            primary_read_state = primary["read_state"]
        primary_price = None
        primary_volatility = None
        deviation_bp = None
        if primary_reference is not None:
            primary_price = float(primary_reference.price)
            primary_volatility = float(
                primary_reference.horizon_volatility_pct)
            if composite_price is not None and primary_price > 0 \
                    and composite_price > 0:
                deviation_bp = 10000.0 * math.log(
                    composite_price / primary_price)
        evidence = canonical({
            "shadow_model": MODEL, "method": METHOD,
            "provenance": PROVENANCE, "feature_contract": FEATURE_CONTRACT,
            "trigger_model": fire["trigger_model"], "slug": fire["slug"],
            "condition_id": fire["condition_id"],
            "trigger_direction": fire["direction"],
            "entry_price": fire.get("entry_price"),
            "issued_at": fire["issued_at"].isoformat()
            if isinstance(fire.get("issued_at"), datetime) else None,
            "strike_price": (float(notice.price_to_beat)
                             if notice is not None
                             and notice.price_to_beat else None),
            "strike_source": strike_source,
            "composite_price": composite_price,
            "composite_at": (composite_at.isoformat()
                             if composite_at is not None else None),
            "composite_age_seconds": composite_age,
            "composite_sources": composite_sources,
            "composite_volatility_pct": volatility,
            "vol_returns": vol_returns, "vol_span_seconds": vol_span,
            "vol_closes": vol_closes,
            "primary_read_state": primary_read_state,
            "primary_state_detail": primary["read_detail"],
            "primary_decision": primary["decision"],
            "primary_price": primary_price,
            "primary_volatility_pct": primary_volatility,
            "primary_probability_up": primary["probability_up"],
            "primary_direction": primary["direction"],
            "deviation_bp": deviation_bp,
            "distance_pct": distance_pct,
            "features": features,
            "learner_model": LEARNER_MODEL, "learner_state": state,
            "state_detail": detail,
            "probability_up": read["probability_up"],
            "learner_direction": read["direction"],
            "weights_sha256": read["weights_sha256"],
            "weights_updates": read["weights_updates"],
            "decision": decision,
            "skip_edge": edge, "skip_fee": fee,
            "edge_probability_up": read["probability_up"],
        })
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        try:
            self.initialize()
            with self._lock, self.store.connect() as conn:
                cur = conn.execute(
                    """INSERT INTO rival_poly_composite_shadow_decisions
                       (shadow_model,trigger_model,slug,condition_id,asset,
                        horizon,resolution_source,decided_at,
                        fire_recorded_at,provenance,method,
                        primary_read_state,primary_state_detail,
                        primary_decision,trigger_direction,entry_price,
                        strike_price,strike_source,composite_price,
                        composite_at,composite_age_seconds,
                        composite_sources,composite_volatility_pct,
                        vol_returns,vol_span_seconds,primary_price,
                        primary_volatility_pct,primary_probability_up,
                        primary_direction,deviation_bp,distance_pct,
                        features_json,learner_model,learner_state,
                        state_detail,probability_up,learner_direction,
                        weights_sha256,weights_updates,decision,
                        evidence_sha256,evidence_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                               ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(trigger_model,slug) DO NOTHING""",
                    (MODEL, fire["trigger_model"], fire["slug"],
                     fire["condition_id"], fire["asset"],
                     int(fire["horizon"]), fire["resolution_source"],
                     stamp.isoformat(), primary["read_recorded_at"],
                     PROVENANCE, METHOD, primary_read_state,
                     primary["read_detail"], primary["decision"],
                     fire["direction"], fire.get("entry_price"),
                     (float(notice.price_to_beat)
                      if notice is not None and notice.price_to_beat
                      else None),
                     strike_source, composite_price,
                     (composite_at.isoformat()
                      if composite_at is not None else None),
                     composite_age, composite_sources, volatility,
                     vol_returns, vol_span, primary_price,
                     primary_volatility, primary["probability_up"],
                     primary["direction"], deviation_bp, distance_pct,
                     canonical(features) if features is not None else None,
                     LEARNER_MODEL, state, detail,
                     read["probability_up"], read["direction"],
                     read["weights_sha256"], read["weights_updates"],
                     decision, digest, evidence),
                )
        except Exception:  # noqa: BLE001 - a lost row is a lost shadow
            return "error"
        return state if cur.rowcount > 0 else "duplicate"

    # ---- proof + record ----------------------------------------------

    def summary(self) -> dict:
        """The shadow's own record, graded on the venue's own
        settlement outcomes — the proof battery of the 2026-12-23
        investigation, computed from this table alone:

        - per scope (asset x horizon): shadow decisions by kind,
          settled count, distinct settled days, both-halves settled
          counts, mean net on settled ``agree`` decisions (payout -
          entry - the venue's scheduled fee, exactly as the composed
          ledger grades an agreement), and the day-clustered 95%
          lower bound on that mean — proof (i)'s evidence bar, in
          the open;
        - proof (ii): |deviation| of the composite price from the
          primary TWAP price on rows where both exist (median /
          p90 / max, basis points);
        - proof (iii): the shadow-to-primary volatility ratio on
          the same overlap rows (median / p90);
        - proof (iv): same-fire direction agreement between the
          shadow's ok reads and the primary's ok reads.

        ``promoted`` is always False: nothing here promotes the
        shadow; promotion is the owner's call on this evidence."""
        from parlay_bot.perpetuals.polymarket_learning import (
            polymarket_fee,
            polymarket_scheduled_fee_rate,
        )

        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.*, o.direction AS outcome,
                          o.resolved_at AS outcome_resolved_at
                   FROM rival_poly_composite_shadow_decisions s
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug AND o.condition_id=s.condition_id"""
            ).fetchall()
        by_state: dict[str, int] = {}
        by_decision: dict[str, int] = {d: 0 for d in DECISIONS}
        scopes: dict[tuple[str, int], dict] = {}
        deviations: list[float] = []
        vol_ratios: list[float] = []
        both_ok = 0
        direction_agree = 0
        for row in rows:
            by_state[row["learner_state"]] = \
                by_state.get(row["learner_state"], 0) + 1
            by_decision[row["decision"]] = \
                by_decision.get(row["decision"], 0) + 1
            if row["deviation_bp"] is not None:
                deviations.append(abs(float(row["deviation_bp"])))
            if row["composite_volatility_pct"] is not None \
                    and row["primary_volatility_pct"] is not None \
                    and float(row["primary_volatility_pct"]) > 0:
                vol_ratios.append(
                    float(row["composite_volatility_pct"])
                    / float(row["primary_volatility_pct"]))
            if row["learner_state"] == "ok" \
                    and row["primary_read_state"] == "ok" \
                    and row["learner_direction"] is not None \
                    and row["primary_direction"] is not None:
                both_ok += 1
                if row["learner_direction"] == row["primary_direction"]:
                    direction_agree += 1
            scope = scopes.setdefault(
                (row["asset"], int(row["horizon"])),
                {"decisions": 0, "agrees": 0, "settled_agrees": 0,
                 "nets": [], "days": set(), "brier": []})
            scope["decisions"] += 1
            if row["decision"] == "agree":
                scope["agrees"] += 1
            if row["outcome"] not in ("UP", "DOWN"):
                continue
            if row["learner_state"] == "ok" \
                    and row["probability_up"] is not None:
                scope["brier"].append(
                    (float(row["probability_up"])
                     - (1.0 if row["outcome"] == "UP" else 0.0)) ** 2)
            if row["decision"] != "agree" \
                    or row["entry_price"] is None:
                continue
            try:
                # The fee schedule is era-based (asset/horizon/date),
                # so the shadow's own record stamp prices the fee
                # exactly as the composed ledger's issuance stamp
                # does, except across an era boundary mid-window.
                rate = polymarket_scheduled_fee_rate(
                    asset=row["asset"], horizon=int(row["horizon"]),
                    issued_at=datetime.fromisoformat(
                        str(row["decided_at"])))
                entry = float(row["entry_price"])
                won = row["outcome"] == row["trigger_direction"]
                net = (1.0 if won else 0.0) - entry \
                    - polymarket_fee(entry, rate)
            except (ValueError, TypeError, OverflowError):
                continue
            scope["settled_agrees"] += 1
            scope["nets"].append(
                (str(row["decided_at"])[:10], net))
            scope["days"].add(str(row["decided_at"])[:10])
        scope_report = {}
        for (asset, horizon), scope in sorted(scopes.items()):
            nets = [net for _day, net in scope["nets"]]
            ordered_days = sorted(scope["days"])
            halves = (0, 0)
            if ordered_days:
                mid = ordered_days[len(ordered_days) // 2]
                halves = (
                    sum(1 for day, _n in scope["nets"] if day <= mid),
                    sum(1 for day, _n in scope["nets"] if day > mid))
            scope_report[f"{asset}-{horizon}m"] = {
                "decisions": scope["decisions"],
                "agrees": scope["agrees"],
                "settled_agrees": scope["settled_agrees"],
                "settled_days": len(scope["days"]),
                "halves_settled": list(halves),
                "mean_net_cents": (
                    sum(nets) / len(nets) * 100 if nets else None),
                "day_clustered_ci95_low_cents": _day_clustered_ci_low(
                    scope["nets"]),
                "brier": (sum(scope["brier"]) / len(scope["brier"])
                          if scope["brier"] else None),
            }

        def _pct(values, fraction):
            if not values:
                return None
            ordered = sorted(values)
            return ordered[min(len(ordered) - 1,
                               int(fraction * len(ordered)))]

        return {
            "shadow_model": MODEL, "method": METHOD,
            "provenance": PROVENANCE,
            "rows": len(rows),
            "by_state": by_state, "by_decision": by_decision,
            "scopes": scope_report,
            "deviation_bp": {
                "n": len(deviations),
                "median_abs": (statistics.median(deviations)
                               if deviations else None),
                "p90_abs": _pct(deviations, 0.90),
                "max_abs": max(deviations) if deviations else None,
            },
            "volatility_ratio": {
                "n": len(vol_ratios),
                "median": (statistics.median(vol_ratios)
                           if vol_ratios else None),
                "p90": _pct(vol_ratios, 0.90),
            },
            "direction_agreement": {
                "both_ok": both_ok,
                "agree": direction_agree,
                "rate": (direction_agree / both_ok if both_ok else None),
            },
            "promoted": False,
        }

    def lane_summary(self, *, since: str | None = None) -> dict:
        """The fire-offset test's grader (pre-registered
        2026-12-24): the per-scope evidence fields of ``summary()``
        computed per offset lane (``OFFSET_LANES``), plus the
        paired same-window comparison against the +120 s control
        lane the preregistration's verdict leg reads.

        ``since`` (an ISO stamp) restricts the sample to rows
        decided at or after it — the preregistration's prospective
        sample starts at its registration epoch, which excludes
        the control lane's pre-registration tape by construction.
        The paired set for a scope is the slugs where BOTH the
        lane and the control recorded a settled agree in the
        sample; the comparison reports each side's mean net on
        that set, the mean difference, and its day-clustered 95%
        interval. ``promoted`` is always False: a lane verdict
        licenses a written proposal, never a change."""
        self.initialize()
        models = sorted(OFFSET_LANES)
        marks = ",".join("?" for _ in models)
        query = f"""SELECT s.*, o.direction AS outcome,
                          o.resolved_at AS outcome_resolved_at
                   FROM rival_poly_composite_shadow_decisions s
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug AND o.condition_id=s.condition_id
                   WHERE s.trigger_model IN ({marks})"""
        params: list = list(models)
        if since is not None:
            query += " AND s.decided_at>=?"
            params.append(str(since))
        with self.store.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        by_lane: dict[str, list] = {model: [] for model in models}
        for row in rows:
            by_lane[str(row["trigger_model"])].append(row)
        stats = {model: _lane_scope_stats(lane_rows)
                 for model, lane_rows in by_lane.items()}
        control_stats = stats.get(OFFSET_CONTROL_MODEL, {})

        def _scope_report(scope: dict) -> dict:
            nets = [net for _day, net in scope["nets"]]
            return {
                "decisions": scope["decisions"],
                "agrees": scope["agrees"],
                "settled_agrees": scope["settled_agrees"],
                "settled_days": len(scope["days"]),
                "halves_settled": _halves(
                    scope["nets"], scope["days"])["counts"],
                "halves_mean_net_cents": _halves(
                    scope["nets"], scope["days"])["mean_net_cents"],
                "mean_net_cents": (
                    sum(nets) / len(nets) * 100 if nets else None),
                "day_clustered_ci95_low_cents": _day_clustered_ci_low(
                    scope["nets"]),
                "brier": (sum(scope["brier"]) / len(scope["brier"])
                          if scope["brier"] else None),
            }

        lanes: dict[str, dict] = {}
        for model in models:
            lane_scopes: dict[str, dict] = {}
            for (asset, horizon), scope in sorted(
                    stats[model].items()):
                report = _scope_report(scope)
                if model != OFFSET_CONTROL_MODEL:
                    control_scope = control_stats.get(
                        (asset, horizon))
                    paired = None
                    if control_scope is not None:
                        shared = sorted(
                            set(scope["slug_nets"])
                            & set(control_scope["slug_nets"]))
                        if shared:
                            lane_nets = [scope["slug_nets"][slug][1]
                                         for slug in shared]
                            control_nets = [
                                control_scope["slug_nets"][slug][1]
                                for slug in shared]
                            diffs = [
                                (scope["slug_nets"][slug][0],
                                 scope["slug_nets"][slug][1]
                                 - control_scope["slug_nets"][slug][1])
                                for slug in shared]
                            paired = {
                                "paired_settled_agrees": len(shared),
                                "lane_mean_net_cents": (
                                    sum(lane_nets) / len(lane_nets)
                                    * 100),
                                "control_mean_net_cents": (
                                    sum(control_nets)
                                    / len(control_nets) * 100),
                                "difference_cents": (
                                    sum(lane_nets) / len(lane_nets)
                                    - sum(control_nets)
                                    / len(control_nets)) * 100,
                                "difference_ci95": _day_clustered_ci(
                                    diffs),
                            }
                    report["paired_vs_control"] = paired
                lane_scopes[f"{asset}-{horizon}m"] = report
            lanes[model] = {
                "offset_seconds": OFFSET_LANES[model],
                "control": model == OFFSET_CONTROL_MODEL,
                "rows": len(by_lane[model]),
                "scopes": lane_scopes,
            }
        return {
            "shadow_model": MODEL, "method": METHOD,
            "provenance": PROVENANCE,
            "test": "fire-offset-v1",
            "since": since,
            "control_model": OFFSET_CONTROL_MODEL,
            "lanes": lanes,
            "promoted": False,
        }


def _lane_scope_stats(rows) -> dict:
    """Per-scope grading for one lane's rows: the settled-agree
    nets (per slug and as (day, net) pairs), the day set, and the
    Brier inputs — computed with exactly the conditions and the
    fee formula ``summary()`` grades by (an equivalence test pins
    the two to each other on the control lane). Rows are the
    outcome-joined shadow rows ``summary()`` reads."""
    from parlay_bot.perpetuals.polymarket_learning import (
        polymarket_fee,
        polymarket_scheduled_fee_rate,
    )

    scopes: dict[tuple[str, int], dict] = {}
    for row in rows:
        scope = scopes.setdefault(
            (row["asset"], int(row["horizon"])),
            {"decisions": 0, "agrees": 0, "settled_agrees": 0,
             "nets": [], "slug_nets": {}, "days": set(), "brier": []})
        scope["decisions"] += 1
        if row["decision"] == "agree":
            scope["agrees"] += 1
        if row["outcome"] not in ("UP", "DOWN"):
            continue
        if row["learner_state"] == "ok" \
                and row["probability_up"] is not None:
            scope["brier"].append(
                (float(row["probability_up"])
                 - (1.0 if row["outcome"] == "UP" else 0.0)) ** 2)
        if row["decision"] != "agree" \
                or row["entry_price"] is None:
            continue
        try:
            rate = polymarket_scheduled_fee_rate(
                asset=row["asset"], horizon=int(row["horizon"]),
                issued_at=datetime.fromisoformat(
                    str(row["decided_at"])))
            entry = float(row["entry_price"])
            won = row["outcome"] == row["trigger_direction"]
            net = (1.0 if won else 0.0) - entry \
                - polymarket_fee(entry, rate)
        except (ValueError, TypeError, OverflowError):
            continue
        day = str(row["decided_at"])[:10]
        scope["settled_agrees"] += 1
        scope["nets"].append((day, net))
        scope["slug_nets"][str(row["slug"])] = (day, net)
        scope["days"].add(day)
    return scopes


def _halves(nets: list, days: set) -> dict:
    """The chronological-halves split ``summary()`` reports —
    ordered distinct days, mid = days[count // 2], first half is
    day <= mid — with each half's settled-agree count and mean
    net (the fire-offset preregistration's 'both halves positive'
    leg reads the means; ``summary()`` reports the counts)."""
    if not days:
        return {"counts": [0, 0], "mean_net_cents": [None, None]}
    ordered_days = sorted(days)
    mid = ordered_days[len(ordered_days) // 2]
    first = [net for day, net in nets if day <= mid]
    second = [net for day, net in nets if day > mid]
    return {
        "counts": [len(first), len(second)],
        "mean_net_cents": [
            (sum(first) / len(first) * 100 if first else None),
            (sum(second) / len(second) * 100 if second else None),
        ],
    }


def _day_clustered_ci(nets_by_day: list) -> list | None:
    """[low, high] day-clustered 95% interval on the mean, from
    ``_day_clustered_ci_low`` applied to the values and their
    negations. None when the low bound is undefined (< 2 day
    clusters)."""
    low = _day_clustered_ci_low(nets_by_day)
    if low is None:
        return None
    neg_low = _day_clustered_ci_low(
        [(day, -net) for day, net in nets_by_day])
    if neg_low is None:
        return None
    return [low, -neg_low]


def _day_clustered_ci_low(nets_by_day: list) -> float | None:
    """The day-clustered 95% lower bound on the mean of (day, net)
    pairs, in cents: cluster-robust standard error with days as
    clusters (the evidence bar's own clustering), mean - 1.96 * SE.
    None when there are no nets or a single cluster (a one-day
    record has no clustered bound worth the name)."""
    if not nets_by_day:
        return None
    clusters: dict[str, list[float]] = {}
    for day, net in nets_by_day:
        clusters.setdefault(day, []).append(net)
    groups = len(clusters)
    total = sum(len(values) for values in clusters.values())
    if groups < 2 or total == 0:
        return None
    mean = sum(net for _day, net in nets_by_day) / total
    score = sum(
        (sum(values) - len(values) * mean) ** 2
        for values in clusters.values())
    variance = (groups / (groups - 1.0)) * score / (total * total)
    return (mean - 1.96 * math.sqrt(variance)) * 100
