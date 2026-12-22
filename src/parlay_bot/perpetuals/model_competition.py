"""Causal, source-specific shadow competition beside the live RivaL learner.

Gaussian naive Bayes and distance-weighted kNN are established, inexpensive
alternatives to the incumbent logistic model. They train only on labels known
before issuance. Predictions are immutable and settled against the *same*
future market candle as the incumbent. Qualification is research-only:
it neither enables orders nor changes live signal/model promotion.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import logging
import math
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import early_stop, family_exclusion, shadow_score_hours
from parlay_bot.perpetuals.fusion import utc
from parlay_bot.perpetuals.governance import score_paired_forward
from parlay_bot.research.boosted_portable import predict_portable
from parlay_bot.storage import maintenance

_LOG = logging.getLogger(__name__)

FAMILIES = ("gaussian_nb_v1", "knn21_v1")
# Per-artifact challenger families (one name per trained model file).
# flow_ online challengers must be quote-shadowed like every other family:
# without it they could never meet the 80% matched-quote promotion gate, and
# their unquoted forecasts dragged the live quote_coverage check to ~55%.
CHALLENGER_PREFIXES = ("boosted_", "historical_", "pooled_", "flow_", "calib_",
                       "archive_", "liq_", "gbm_", "regime_", "cross_", "lab_",
                       "volcal_", "xmarket_", "factory_")
MIN_TRAIN = 80
MAX_TRAIN = 480
# Owner-approved challenger issuance prune (Bucket C audit P1/P2,
# 2026-11-28): these dYdX cells cannot produce verdict-grade evidence —
# 7-day void shares of 80.4-91.2% for XRP at every horizon and 51.6%
# for SOL 60m — so no challenger/shadow rows are issued for them.
# The incumbent/live model is untouched, existing rows stay, and
# dYdX SOL 5m/15m keep issuing. Keys are (venue, asset); values are
# the pruned horizon minutes. Re-enabling a cell is removing it here.
PRUNED_SHADOW_CELLS = {
    ("dydx", "XRP"): frozenset((5, 15, 60)),
    ("dydx", "SOL"): frozenset((60,)),
}


def shadow_issuance_pruned(venue, asset, horizon) -> bool:
    """True when challenger/shadow issuance is stopped for this cell."""
    horizons = PRUNED_SHADOW_CELLS.get((str(venue).lower(), str(asset).upper()))
    return horizons is not None and int(horizon) in horizons


# Owner-ordered venue retirement (2026-12-21): dYdX is dropped from
# shadow issuance entirely. Its settlement leg never closed the loop --
# at the order its shadow pool measured 6,330 unsettled rows (100% of
# the platform's unsettled shadow backlog, none settled in the prior
# 7 days) plus 2,026 hollow rows that can never be graded. The venue's
# terminal rows are purged from the ledger under the drop runbook
# (snapshot taken first); its graded rows stay as history, and candle
# collection and the forward record are untouched -- this set stops
# only NEW shadow rows, at the one funnel every issuance path enters
# through. Re-admitting the venue is removing it here -- that edit is
# the reversal, done on purpose, never by the code itself.
RETIRED_SHADOW_VENUES = frozenset(("dydx",))


def shadow_venue_retired(venue) -> bool:
    """True when shadow issuance is stopped for this venue entirely."""
    return str(venue).lower() in RETIRED_SHADOW_VENUES


# Owner-ordered retirement (2026-11-29): the four pooled multi-year
# designs were judged by the unchanged promotion gate and failed on
# merit with their floors met (quote coverage ~39% against the 80%
# requirement, after-cost performance negative, the paired superiority
# screens unpassed), so they issue no new shadow rows. This is a
# retirement, not a pause: the designs are named exactly, existing
# rows keep settling and grading, and the retention exemption for
# their stored rows is a separate decision that stays untouched.
RETIRED_SHADOW_FAMILIES = frozenset((
    "pooled_5m_1273de73aa15",
    "pooled_15m_1a10acfb6945",
    "pooled_15m_6adbebe5f234",
    "pooled_60m_af45f2997b70",
))


def shadow_family_retired(family) -> bool:
    """True when this challenger family is retired and issues no rows."""
    return str(family) in RETIRED_SHADOW_FAMILIES


# Owner-ordered retirement (2026-12-12): the perp promotion trial's
# families are retired as a set. Their verdicts are already in -- the
# pooled designs failed the unchanged promotion gate on merit on
# 2026-11-29, the day-21 reads completed 2026-12-11 with every scope
# held, and the live record at the order measured 110 scopes, 0 ever
# promoted, 0 ever selected. A retired family is not re-graded by
# FamilyPromotion and leaves the Models board at render. This is a
# retirement, not a pause: the families are named exactly (the lab /
# pooled / boosted artifact classes by prefix, since their member
# names are per-artifact), the stored rows are untouched, and
# re-admitting a family is removing its name or prefix here -- that
# edit is the reversal, done on purpose, never by the code itself.
# Families outside this set (the offline pins archive_v1 / gbm_v1 /
# regime_v2 / volcal_v1, flow, liq, the factory timing challengers,
# and the separately screened historical-candidate intake) are not
# part of the trial's dead set and are untouched.
#
# Issuance stops by two mechanisms, one per entry shape. The named
# challenger families (calib / cross / regime / xmarket) are prepared
# by the bot cycle under their own ISSUE_* switches in forward_audit,
# and those switches are the stop (xmarket's was already off since
# 2026-11-30; the rest flipped with this retirement) -- their
# machinery calls issue() directly and is not the funnel's business.
# The families that enter predictions with no switch of their own --
# the base competition pair and the lab / pooled / boosted artifact
# classes -- are stopped in the funnel itself, in issue() below,
# under RETIRED_FUNNEL_FAMILIES / RETIRED_PROMOTION_PREFIXES.
RETIRED_PROMOTION_FAMILIES = frozenset((
    "calib_incumbent_v1",
    "cross_all_v1",
    "cross_v1",
    "gaussian_nb_v1",
    "knn21_v1",
    "regime_live_fast_v1",
    "regime_live_v1",
    "regime_v1",
    "regime_wild_v1",
    "xmarket_v1",
))
RETIRED_PROMOTION_PREFIXES = ("boosted_", "lab_", "pooled_")


def promotion_family_retired(family) -> bool:
    """True when this family belongs to the retired promotion trial."""
    name = str(family)
    return (name in RETIRED_PROMOTION_FAMILIES
            or name.startswith(RETIRED_PROMOTION_PREFIXES))


# The funnel-retired subset: families whose issuance issue() itself
# stops (see the retirement note above). The remaining retired
# families are stopped at their own ISSUE_* switches in forward_audit.
RETIRED_FUNNEL_FAMILIES = frozenset(("gaussian_nb_v1", "knn21_v1"))


def funnel_family_retired(family) -> bool:
    """True when issue() must not write this family's shadow rows."""
    name = str(family)
    return (name in RETIRED_FUNNEL_FAMILIES
            or name.startswith(RETIRED_PROMOTION_PREFIXES))


# Issuance-context capture (rival_shadow_issuance_context) is OFF since
# the owner-ordered collection cuts of 2026-12-08: the collection audit
# measured the table write-only -- no reader exists anywhere in the
# repo -- at ~22 MB/day and ~29k rows/day. The table and its stock
# stay (retention ages the stock out at 35 days); only the writes stop.
# Turn this back on only with a named reader for the rows.
ISSUANCE_CONTEXT_ENABLED = False
SETTLE_BATCH = 240
# Rows per set-based UPDATE: 6 key columns each, 600 + 8 parameters (SQLite allows 999).
SETTLE_UPDATE_CHUNK = 100


def _probability(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("nonfinite model probability")
    return max(0.02, min(0.98, value))


def shadow_predictions(samples, features, *, as_of: datetime) -> dict[str, float]:
    """Fit two distinct deterministic families on ONLY matured live labels.

    No archive labels, unknown target outcomes, cross-venue samples, or future
    observations are permitted. Missing or invalid data yields no challenger.
    """
    instant = utc(as_of)
    if len(features) != 10 or any(not math.isfinite(x) or abs(x) > 5 for x in features):
        raise ValueError("invalid live feature contract")
    eligible = []
    identity = None
    for sample in samples:
        key = (sample.venue, sample.contract, sample.quote, sample.horizon_minutes)
        if identity is None:
            identity = key
        if key != identity:
            raise ValueError("shadow training cannot mix instruments")
        if (utc(sample.label_known_at) <= instant
                and utc(sample.issued_at) < utc(sample.label_known_at)):
            if (sample.label_up not in (0, 1) or len(sample.features) != 10
                    or any(not math.isfinite(v) or abs(v) > 5 for v in sample.features)):
                raise ValueError("invalid matured training observation")
            eligible.append(sample)
    eligible.sort(key=lambda row: (utc(row.label_known_at), utc(row.issued_at)))
    eligible = eligible[-MAX_TRAIN:]
    if len(eligible) < MIN_TRAIN:
        return {}
    up = sum(s.label_up for s in eligible)
    down = len(eligible) - up
    prior = (up + 5) / (len(eligible) + 10)
    # Diagonal Gaussian Naive Bayes with shrunk class variances and priors.
    by_class = [[s.features for s in eligible if s.label_up == cls] for cls in (0, 1)]
    if min(len(group) for group in by_class) < 10:
        return {}
    params = []
    for group in by_class:
        mean = [sum(row[j] for row in group) / len(group) for j in range(10)]
        var = [
            max(0.15, sum((row[j] - mean[j]) ** 2 for row in group) / len(group))
            for j in range(10)
        ]
        params.append((mean, var))
    log_odds = math.log((up + 5) / (down + 5))
    for j, value in enumerate(features):
        negative_mean, negative_var = params[0][0][j], params[0][1][j]
        positive_mean, positive_var = params[1][0][j], params[1][1][j]
        log_odds += (
            -0.5 * math.log(positive_var / negative_var)
            - (value - positive_mean) ** 2 / (2 * positive_var)
            + (value - negative_mean) ** 2 / (2 * negative_var)
        )
    nb = _probability(1 / (1 + math.exp(-max(-30., min(30., log_odds)))))
    # K-nearest neighbors; deterministic bounded training and feature scales.
    distances = (
        (sum((a - b) ** 2 for a, b in zip(features, s.features)), index, s.label_up)
        for index, s in enumerate(eligible)
    )
    neighbors = heapq.nsmallest(21, distances)
    weights = [1 / (0.25 + math.sqrt(d)) for d, _, _ in neighbors]
    # Pseudo-counts avoid claiming certainty from 21 near-identical candles.
    knn = _probability((sum(w * row[2] for w, row in zip(weights, neighbors))
                        + 5 * prior) / (sum(weights) + 5))
    return dict(zip(FAMILIES, (nb, knn), strict=True))


class ShadowModelCompetition:
    """Persistent immutable multi-model research without production promotion."""

    def __init__(self, store):
        self.store = store

    def initialize(self):
        # Schema DDL once per store per process. settle() and report() run
        # every cycle and on every status render; re-running CREATE ... IF NOT
        # EXISTS took the DDL advisory lock each time.
        # The no-trade withdrawal used to run here: an UPDATE on the shadow
        # ledger on first read in a process, so a display refresh could
        # rewrite history. It now runs only at the start of settle() (the
        # settlement path), mirroring ForwardAccuracyMonitor. initialize()
        # must stay DDL-only; renders must never mutate history.
        if getattr(self.store, "_shadow_competition_ready", False):
            return
        self._create_schema()
        try:
            self.store._shadow_competition_ready = True
        except AttributeError:  # a store that forbids attributes keeps the old behavior
            pass

    def _create_schema(self):
        with self.store.connect() as conn:
            conn.executescript("""CREATE TABLE IF NOT EXISTS rival_model_shadow_forecasts (
                venue TEXT NOT NULL, contract TEXT NOT NULL, quote TEXT NOT NULL,
                asset TEXT NOT NULL, horizon_minutes INTEGER NOT NULL,
                family TEXT NOT NULL, reference_opened_at TEXT NOT NULL,
                issued_at TEXT NOT NULL, target_opened_at TEXT NOT NULL,
                probability_up DOUBLE PRECISION NOT NULL,
                incumbent_up DOUBLE PRECISION NOT NULL,
                baseline_up DOUBLE PRECISION NOT NULL,
                training_count INTEGER NOT NULL, training_sha256 TEXT NOT NULL,
                settled_at TEXT, outcome_up INTEGER,
                model_brier DOUBLE PRECISION, incumbent_brier DOUBLE PRECISION,
                baseline_brier DOUBLE PRECISION,
                market_up DOUBLE PRECISION, market_brier DOUBLE PRECISION,
                PRIMARY KEY (venue,contract,quote,horizon_minutes,family,reference_opened_at)
            );
            CREATE TABLE IF NOT EXISTS rival_xmarket_diagnostics (
                venue TEXT NOT NULL, contract TEXT NOT NULL, quote TEXT NOT NULL,
                horizon_minutes INTEGER NOT NULL, reference_opened_at TEXT NOT NULL,
                model_sha256 TEXT NOT NULL, diagnostics_json TEXT NOT NULL,
                PRIMARY KEY(venue,contract,quote,horizon_minutes,reference_opened_at));
            -- Issuance context snapshot (perp gap fill A1-A6): the market
            -- state that produced one issuance -- vol state, swings, DC
            -- leg state, trend slopes, regime -- computed by the caller
            -- from candles in hand at issuance and stored once per
            -- stream/horizon/reference (the diagnostics-table shape).
            -- New rows only: issuances before this table existed have no
            -- context row, forever -- no retrospective reconstruction.
            CREATE TABLE IF NOT EXISTS rival_shadow_issuance_context (
                venue TEXT NOT NULL, contract TEXT NOT NULL, quote TEXT NOT NULL,
                horizon_minutes INTEGER NOT NULL, reference_opened_at TEXT NOT NULL,
                context_json TEXT NOT NULL,
                PRIMARY KEY(venue,contract,quote,horizon_minutes,reference_opened_at));
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_unsettled
                ON rival_model_shadow_forecasts (settled_at,target_opened_at);
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_score
                ON rival_model_shadow_forecasts (asset,horizon_minutes,family,issued_at);
            -- Pairs a challenger with its incumbent forecast (acceptance
            -- receipt, status card). The primary key puts family before
            -- reference_opened_at, so without this every pair lookup scanned
            -- all of that stream's shadow rows.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_pair
                ON rival_model_shadow_forecasts
                (venue,contract,quote,horizon_minutes,reference_opened_at);
            -- Recent rows of one venue (runtime quote-coverage watchdog, every
            -- 2 minutes): the venue-only bitmap read ~66k rows to keep ~600
            -- (1.0 s on production). This range reads only the 2-hour window.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_venue_issued
                ON rival_model_shadow_forecasts (venue,issued_at);
            -- The board's hit-rate aggregate also filters on venue and
            -- evaluates probability_up/outcome_up per row, none of which
            -- the index above carries: every candidate row cost a heap
            -- fetch, and the grouped 7-day read became the slowest op in
            -- the incident ledger (33.7 s under load, 2026-11-21). This
            -- twin carries those columns after the range columns, so the
            -- same read runs index-only; the numbers are unchanged.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_recent_hit_cover
                ON rival_model_shadow_forecasts
                (asset,horizon_minutes,issued_at,family,venue,probability_up,outcome_up)
                WHERE settled_at IS NOT NULL AND outcome_up IN (0,1)
                  AND probability_up BETWEEN 0 AND 1 AND probability_up<>0.5;
            -- Model Lab's 30-minute review performs two scored-ledger reads:
            -- day/target gain and distinct scored streams. Unlike the live
            -- hit-rate index, both filter on valid settled Brier pairs and
            -- choose four families across assets for one horizon. Restrict
            -- index entries to those scored rows and make the equality
            -- dimensions precede the issued-at range.
            -- The lab review's score read also evaluates target_opened_at,
            -- venue, contract, settled_at and both Brier columns per row,
            -- none of which the index above carries: with ~260k scored
            -- rows in the window (oldest running design sets the start),
            -- every candidate row cost a heap fetch and the read ran
            -- 7-11 s per horizon on production (2026-11-28), tripping the
            -- database slow-operation incident on every review cycle.
            -- This twin carries those columns after the range columns, so
            -- the same read runs index-only; the numbers are unchanged.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_lab_scored_cover
                ON rival_model_shadow_forecasts
                (horizon_minutes,family,asset,issued_at,
                 target_opened_at,venue,contract,settled_at,
                 model_brier,incumbent_brier)
                WHERE settled_at IS NOT NULL AND outcome_up IN (0,1)
                  AND model_brier BETWEEN 0 AND 1
                  AND incumbent_brier BETWEEN 0 AND 1;
            -- Retention's folded rule (DB diet Step 2) selects settled
            -- rows by issued_at range in small batches. Without an
            -- issued_at-led path the planner drove the batch select from
            -- the score-hours side (one stream-history scan per bucket),
            -- ~73 s per 5,000-row batch on production (2026-11-29) —
            -- past the 60 s statement timeout, aborting every cleanup
            -- run before its later parts. The partial predicate matches
            -- the rule's settled condition exactly. On the live database
            -- this index was built CONCURRENTLY ahead of the code deploy
            -- (a plain build inside startup DDL would lock the 3.7M-row
            -- ledger); this declaration keeps fresh installs identical
            -- and is a no-op where the index already exists.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_folded_retention
                ON rival_model_shadow_forecasts (issued_at)
                WHERE settled_at IS NOT NULL;
            -- Retention's retired and gate-exempt rules select by family
            -- (the exempt rule adds an issued_at range). No existing index
            -- leads with family, so each daily cleanup pass seq-scanned
            -- the whole ledger heap to find the day's newly eligible rows
            -- (measured 8.4 s for the retired rule's batch select with
            -- zero rows matching, 2026-12-19). This index leads with
            -- family and carries issued_at for the exempt range. It
            -- changes no statement and no deleted set. On the live
            -- database it was built CONCURRENTLY ahead of the code
            -- deploy, like the folded index above. This declaration
            -- keeps fresh installs identical and is a no-op where the
            -- index already exists.
            CREATE INDEX IF NOT EXISTS idx_rival_model_shadow_retention_family
                ON rival_model_shadow_forecasts (family,issued_at);
            """)
            # Step 4.5 (baseline rework): the market reference captured at
            # issuance on NEW rows only. Existing installs gain the columns
            # here; historical rows keep market_up NULL forever (no
            # backfill — several recorders forbid retrospective proof).
            existing = self.store.database.column_names(
                conn, "rival_model_shadow_forecasts")
            for column in ("market_up", "market_brier"):
                if column not in existing:
                    conn.execute(
                        "ALTER TABLE rival_model_shadow_forecasts "
                        f"ADD COLUMN {column} DOUBLE PRECISION")
            # Stops recorded by early_stop: issue() reads this on every
            # stream, so it must exist wherever the ledger does.
            conn.execute(early_stop.SCHEMA)

    def _withdraw_no_trade_labels(self, now: datetime | None = None) -> None:
        """Match the incumbent ledger's no-trade correction on shadow rows.

        ForwardAccuracyMonitor withdrew incumbent results graded from
        zero-trade candles (outcome_up set to NULL, row kept). Shadow rows
        settled from those results before the fix still carried the old
        NOT UP label, and family promotion graded from them (4,964 rows in
        production on Nov 6, all gaussian_nb_v1 / knn21_v1). Withdraw them
        the same way: keep settled_at, clear the outcome and scores, so every
        reader that already skips NULL outcomes skips them. Idempotent; new
        settlements only copy outcomes in (0,1). A shadow row settles after
        the main-model result it copies, so a recent withdrawal there can
        only affect a recently settled row here: each pass checks those, and
        the whole ledger is swept once a day (storage/maintenance.py).
        """
        try:
            maintenance.initialize(self.store)
            shadow_score_hours.initialize(self.store)
            with self.store.connect() as conn:
                cutoff = maintenance.correction_cutoff(conn, "shadow.no_trade", now)
                result = conn.execute(
                    """UPDATE rival_model_shadow_forecasts
                       SET outcome_up=NULL, model_brier=NULL,
                           incumbent_brier=NULL, baseline_brier=NULL,
                           market_brier=NULL
                       WHERE outcome_up IS NOT NULL AND EXISTS (
                         SELECT 1 FROM perp_forward_audit f
                         WHERE f.venue=rival_model_shadow_forecasts.venue
                           AND f.contract=rival_model_shadow_forecasts.contract
                           AND f.quote=rival_model_shadow_forecasts.quote
                           AND f.horizon_minutes=rival_model_shadow_forecasts.horizon_minutes
                           AND f.model_version='prospective-logistic-persistent-v3'
                           AND f.reference_opened_at=rival_model_shadow_forecasts.reference_opened_at
                           AND f.asset=rival_model_shadow_forecasts.asset
                           AND f.issued_at=rival_model_shadow_forecasts.issued_at
                           AND f.target_opened_at=rival_model_shadow_forecasts.target_opened_at
                           AND f.settled_at IS NOT NULL AND f.outcome_up IS NULL)"""
                    + ("" if cutoff is None else " AND settled_at>=?"),
                    () if cutoff is None else (cutoff,),
                )
                if cutoff is None:
                    maintenance.record_full_sweep(conn, "shadow.no_trade", now)
                if result.rowcount:
                    # The stored hourly score tallies counted these rows:
                    # tally the hours they may sit in again (same transaction).
                    shadow_score_hours.invalidate(conn, since=cutoff)
                    _LOG.warning("RivaL withdrew %d challenger results copied from "
                                 "no-trade candles", result.rowcount)
        except Exception:  # noqa: BLE001 - a correction must never block startup
            _LOG.exception("RivaL challenger no-trade correction unavailable")

    @staticmethod
    def prepare(samples, features, *, now, stopped=frozenset()) -> dict:
        """The CPU part of issue(), safe to run BEFORE opening the transaction.

        Fits NB/kNN and fingerprints the training set from inputs that are
        already fixed at issuance, so the forecast transaction holds its
        PostgreSQL connection only for the inserts. When both pattern
        families are stopped on this stream (early_stop) there is nothing
        to fit or fingerprint, so neither is done.
        """
        if all(family in stopped for family in FAMILIES):
            return {"predictions": {}, "training_count": 0, "fingerprint": "0" * 64}
        eligible = sorted(
            (s for s in samples if utc(s.label_known_at) <= utc(now)),
            key=lambda s: (utc(s.label_known_at), utc(s.issued_at)),
        )[-MAX_TRAIN:]
        fingerprint = hashlib.sha256(json.dumps([
            (utc(s.issued_at).isoformat(), utc(s.label_known_at).isoformat(),
             s.label_up, s.features) for s in eligible
        ], separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        return {"predictions": shadow_predictions(samples, features, as_of=now),
                "training_count": len(eligible), "fingerprint": fingerprint}

    def issue(self, conn, *, samples, features, now, venue, contract, quote,
              asset, horizon, reference_opened_at, target_opened_at, issued_at,
              incumbent_up, baseline_up, boosters=(), historical_candidates=(),
              pooled=(), challengers=(), prepared=None, stopped=None,
              market_up=None, context=None):
        """Call only inside the incumbent forecast's *successful* transaction.

        Pass ``prepared`` (from prepare(), same samples/features/now) to keep
        the model fitting outside the transaction; results are identical.
        Pass ``stopped`` (this stream's early-stopped families, from one
        per-cycle read) to skip the per-call lookup.
        Pass ``market_up`` (Step 4.5) when the caller holds a genuine
        market probability at issuance; it is stored on the new rows only.
        Perp lanes have no traded Up/Down probability at issuance, so the
        default None (NULL) is the honest state there — never fabricate
        one. An invalid value degrades to NULL, never to a lost row.
        Pass ``context`` (issuance_context.issuance_context) when the
        caller computed the market-state snapshot for this issuance; it
        lands once per stream/horizon/reference in
        rival_shadow_issuance_context, inside its own savepoint, so a
        malformed snapshot degrades to no context row — never to a lost
        forecast row.
        """
        try:
            market_value = float(market_up) if market_up is not None else None
            if market_value is not None and not (
                    math.isfinite(market_value) and 0 <= market_value <= 1):
                market_value = None
        except (TypeError, ValueError, OverflowError):
            market_value = None
        # Retired venues (RETIRED_SHADOW_VENUES) issue no shadow rows
        # at all. Same contract as the pruned-cells return below: the
        # incumbent's own insert, in whose transaction this runs, is
        # untouched.
        if shadow_venue_retired(venue):
            return 0
        # Pruned cells (PRUNED_SHADOW_CELLS) issue no challenger rows.
        # This runs inside the incumbent's transaction; returning here
        # leaves the incumbent's own insert untouched.
        if shadow_issuance_pruned(venue, asset, horizon):
            return 0
        if prepared is None:
            prepared = self.prepare(samples, features, now=now)
        predictions = dict(prepared["predictions"])
        # Exact-source historical boosters enter the SAME immutable future
        # comparison as existing live families, never the incumbent weights.
        eligible_boosters = {}
        for item in boosters:
            identity = item.get("identity", {})
            if (tuple(identity.get(key) for key in ("venue", "contract", "quote"))
                    != (venue, contract, quote)
                    or item.get("horizon_minutes") != horizon
                    or utc(datetime.fromisoformat(item["imported_at"])) > utc(issued_at)
                    or utc(datetime.fromisoformat(item["evaluation_completed_through"]))
                       >= utc(issued_at)):
                continue
            family = f"boosted_{item['family']}_{item['model_sha256'][:12]}"
            eligible_boosters[family] = item
            predictions[family] = predict_portable(
                item["portable_model"], features, trusted=True,
            )
        # Only screened, source-exact historical logistic challengers enter
        # real forward shadow scoring. Never retrofit old predictions.
        eligible_history = {}
        for item in historical_candidates:
            try:
                model_sha = item["model_sha256"]
                weight_sha = item["training_sha256"]
                identity = item["identity"]
                probability = float(item["probability_up"])
                if (not isinstance(model_sha, str) or len(model_sha) != 64
                    or not all(c in "0123456789abcdef" for c in model_sha)
                    or not isinstance(weight_sha, str) or len(weight_sha) != 64
                    or not all(c in "0123456789abcdef" for c in weight_sha)
                    or tuple(identity[k] for k in ("venue", "contract", "quote"))
                       != (venue, contract, quote)
                    or item["horizon_minutes"] != horizon
                    or utc(datetime.fromisoformat(item["imported_at"])) > utc(issued_at)
                    or utc(datetime.fromisoformat(item["evaluation_completed_through"]))
                       >= utc(issued_at)
                    or not math.isfinite(probability) or not 0 < probability < 1):
                    continue
                family = f"historical_{model_sha[:48]}"
                if family in predictions:
                    continue
                predictions[family] = probability
                eligible_history[family] = item
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
        # RivaL's pooled multi-year models: one trained model per horizon,
        # graded on the same future outcome as every other family.
        eligible_pooled = {}
        # Online challengers (e.g. flow_v1) share the pooled call shape.
        for item in (*pooled, *challengers):
            try:
                name, probability_up = str(item["family"]), float(item["probability"])
                # Retired designs (RETIRED_SHADOW_FAMILIES) never issue:
                # every pooled/challenger row enters through this loop,
                # so skipping here covers all issuance paths.
                if shadow_family_retired(name):
                    continue
                if (not name.startswith(
                        ("pooled_", "flow_", "calib_", "archive_", "liq_", "gbm_", "regime_",
                         "cross_", "lab_", "volcal_", "xmarket_"))
                        or len(name) > 64
                        or not math.isfinite(probability_up) or not 0 < probability_up < 1):
                    continue
                if name == "xmarket_v1":
                    json.dumps(item.get("diagnostics", {}), allow_nan=False)
                predictions[name] = probability_up
                eligible_pooled[name] = item
            except (KeyError, TypeError, ValueError):
                continue
        # Funnel-retired families (funnel_family_retired) issue no
        # new shadow rows on any entry path: the base competition
        # pair and the booster imports enter ``predictions`` above
        # without passing the pooled loop's own retired-design guard,
        # so the filter sits on the assembled dict, before the
        # early-stop and exclusion lookups. The remaining retired
        # families are stopped at their own ISSUE_* switches in
        # forward_audit and are deliberately not filtered here.
        predictions = {family: value for family, value in predictions.items()
                       if not funnel_family_retired(family)}
        if not predictions:
            return 0
        # A test model that is clearly losing on this stream has been
        # stopped (early_stop): it issues no new rows here. Existing rows
        # keep settling. The lookup fails open inside its own savepoint, so
        # a missing table can never cost the other families their rows.
        if stopped is None:
            conn.execute("SAVEPOINT rival_early_stop_lookup")
            try:
                stopped = early_stop.stopped_families(
                    conn, venue=venue, contract=contract, quote=quote, horizon=horizon)
            except Exception:  # noqa: BLE001 - optional governance read
                conn.execute("ROLLBACK TO SAVEPOINT rival_early_stop_lookup")
                _LOG.warning("RivaL early-stop lookup unavailable; issuing all families",
                             exc_info=True)
                stopped = frozenset()
            finally:
                conn.execute("RELEASE SAVEPOINT rival_early_stop_lookup")
        elif not early_stop.ENABLED:
            stopped = frozenset()
        if stopped:
            predictions = {family: value for family, value in predictions.items()
                           if family not in stopped}
            if not predictions:
                return 0
        # Standing family exclusions (family_exclusion): families the
        # owner-ordered census stopped outright, on every stream -- a
        # deliberate list, not a self-acting rule. Same fail-open
        # savepoint discipline as the early-stop lookup above: a missing
        # table can never cost the other families their rows.
        if family_exclusion.ENABLED:
            conn.execute("SAVEPOINT rival_family_exclusion_lookup")
            try:
                excluded = family_exclusion.excluded_families(conn)
            except Exception:  # noqa: BLE001 - optional governance read
                conn.execute("ROLLBACK TO SAVEPOINT rival_family_exclusion_lookup")
                _LOG.warning("RivaL family-exclusion lookup unavailable; issuing all families",
                             exc_info=True)
                excluded = frozenset()
            finally:
                conn.execute("RELEASE SAVEPOINT rival_family_exclusion_lookup")
            if excluded:
                predictions = {family: value for family, value in predictions.items()
                               if family not in excluded}
                if not predictions:
                    return 0
        # Training provenance is persisted at issuance, never reconstructed
        # from current weights after the future price is known.
        fingerprint = prepared["fingerprint"]
        training_count = prepared["training_count"]
        if (utc(issued_at) >= utc(target_opened_at) + timedelta(minutes=5)
                or not (0 <= incumbent_up <= 1 and 0 <= baseline_up <= 1)):
            return 0
        pending = []
        for family, probability in predictions.items():
            pending.append((
                venue, contract, quote, asset, horizon, family,
                utc(reference_opened_at).isoformat(), utc(issued_at).isoformat(),
                utc(target_opened_at).isoformat(), probability,
                incumbent_up, baseline_up,
                (int(eligible_history[family]["training_count"])
                 if family in eligible_history else
                 int(eligible_pooled[family]["training_rows"])
                 if family in eligible_pooled else
                 training_count if family not in eligible_boosters else 0),
                (eligible_history[family]["training_sha256"]
                 if family in eligible_history else
                 eligible_pooled[family]["model_sha256"]
                 if family in eligible_pooled else
                 eligible_boosters[family]["model_sha256"]
                 if family in eligible_boosters else fingerprint),
                market_value,
            ))
        # Keep shadow issuance in the incumbent's existing transaction, but
        # avoid an individual PostgreSQL network roundtrip per candidate.
        # 50 x 15 fields = 750 parameters (safe for legacy SQLite's 999 limit).
        columns = (
            "venue,contract,quote,asset,horizon_minutes,family,"
            "reference_opened_at,issued_at,target_opened_at,"
            "probability_up,incumbent_up,baseline_up,training_count,"
            "training_sha256,market_up"
        )
        value_group = "(" + ",".join("?" for _ in range(15)) + ")"
        saved = 0
        for offset in range(0, len(pending), 50):
            batch = pending[offset:offset + 50]
            result = conn.execute(
                f"INSERT INTO rival_model_shadow_forecasts ({columns}) VALUES "
                + ",".join(value_group for _ in batch)
                + " ON CONFLICT DO NOTHING",
                tuple(value for row in batch for value in row),
            )
            saved += result.rowcount
        if context is not None and saved and ISSUANCE_CONTEXT_ENABLED:
            # Fail-open, mirroring the early-stop lookup's savepoint
            # discipline: the snapshot is descriptive state, so any
            # failure here (bad payload, missing table on an old store)
            # costs the context row only, never the forecasts above.
            conn.execute("SAVEPOINT rival_issuance_context")
            try:
                payload = json.dumps(context, sort_keys=True, allow_nan=False)
                conn.execute(
                    """INSERT INTO rival_shadow_issuance_context
                       (venue,contract,quote,horizon_minutes,reference_opened_at,context_json)
                       VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (venue, contract, quote, horizon,
                     utc(reference_opened_at).isoformat(), payload),
                )
            except Exception:  # noqa: BLE001 - optional context capture
                conn.execute("ROLLBACK TO SAVEPOINT rival_issuance_context")
                _LOG.warning("RivaL issuance context unavailable; forecasts preserved",
                             exc_info=True)
            finally:
                conn.execute("RELEASE SAVEPOINT rival_issuance_context")
        item = eligible_pooled.get("xmarket_v1")
        if item is not None and "xmarket_v1" in predictions:
            diag = json.dumps(item.get("diagnostics", {}), sort_keys=True, allow_nan=False)
            conn.execute("""INSERT INTO rival_xmarket_diagnostics
                (venue,contract,quote,horizon_minutes,reference_opened_at,model_sha256,diagnostics_json)
                SELECT ?,?,?,?,?,?,? WHERE EXISTS (
                    SELECT 1 FROM rival_model_shadow_forecasts WHERE venue=? AND contract=? AND quote=?
                    AND horizon_minutes=? AND reference_opened_at=? AND family='xmarket_v1'
                    AND training_sha256=?) ON CONFLICT DO NOTHING""",
                (venue, contract, quote, horizon, utc(reference_opened_at).isoformat(),
                 item["model_sha256"], diag, venue, contract, quote, horizon,
                 utc(reference_opened_at).isoformat(), item["model_sha256"]))
        return saved

    def settle(self, *, now: datetime, since: datetime | None = None,
               budget_seconds: float = 20.0) -> int:
        """Only copy genuinely settled incumbent outcomes for the exact target.

        The incumbent settlement has already checked the original source
        candle's first-observation time and prohibited future/backfill labels.
        A shadow forecast may not exist or be scored without that proof.

        Every incumbent forecast issues several shadow rows, more than one
        240-row batch per cycle can grade, so batches repeat until none are
        left or ``budget_seconds`` is spent. ``since`` bounds the fast pass to
        recent targets: shadow rows whose incumbent result was withdrawn
        (no-trade target) can never settle, and an unbounded oldest-first scan
        walked past every one of them each cycle. Run an unbounded pass
        periodically so late-settled old targets are still graded.
        """
        import time

        self.initialize()
        # Settlement path only: withdraw shadow labels copied from no-trade
        # candles before grading this cycle. Never on a render path.
        self._withdraw_no_trade_labels(now)
        deadline = time.monotonic() + budget_seconds
        total = 0
        while True:
            batch, settled_all = self._settle_batch(now=now, since=since)
            total += batch
            # Stop when the queue is drained, when a batch had a row the
            # checks below refused (it would be fetched again: no progress),
            # or when this cycle's time budget is used.
            if not settled_all or batch < SETTLE_BATCH or time.monotonic() >= deadline:
                return total

    def _settle_batch(self, *, now: datetime, since: datetime | None) -> tuple[int, bool]:
        stamp = utc(now).isoformat()
        # A target can only be graded once its candle has closed (validated
        # below), so rows whose target is still open are not looked up at all.
        due = (utc(now) - timedelta(minutes=5)).isoformat()
        window = "" if since is None else " AND s.target_opened_at>=?"
        params = (stamp,) if since is None else (stamp, utc(since).isoformat())
        with self.store.connect() as conn:
            # Cross-exchange rows are issued after the per-stream loop, a few
            # seconds after the incumbent on the same target, so the match is
            # "incumbent issued no later than this row", not the same second.
            # Until Nov 11 it required the same second, and no cross_v1 /
            # cross_all_v1 row was ever graded (all ~20k unsettled).
            # Look each unsettled row's incumbent up by its primary key. As a
            # plain join, PostgreSQL hash-joined against every settled
            # incumbent forecast (a parallel full scan, 0.7-2.2 s per batch);
            # correlated lookups are a few thousand index probes instead.
            match_f = """FROM perp_forward_audit f
                         WHERE f.venue=s.venue AND f.contract=s.contract AND f.quote=s.quote
                           AND f.horizon_minutes=s.horizon_minutes
                           AND f.model_version='prospective-logistic-persistent-v3'
                           AND f.reference_opened_at=s.reference_opened_at
                           AND f.asset=s.asset AND f.issued_at<=s.issued_at
                           AND f.target_opened_at=s.target_opened_at
                           AND f.settled_at IS NOT NULL AND f.settled_at<=?
                           AND f.outcome_up IN (0,1)"""
            rows = conn.execute(
                f"""SELECT * FROM (
                      SELECT s.*,
                             (SELECT f.outcome_up {match_f}) AS verified_outcome_up,
                             (SELECT f.settled_at {match_f}) AS verified_settled_at
                      FROM rival_model_shadow_forecasts s
                      WHERE s.settled_at IS NULL AND s.target_opened_at<?{window}
                    ) x
                    WHERE x.verified_settled_at IS NOT NULL
                    ORDER BY x.target_opened_at LIMIT {SETTLE_BATCH}""",
                (stamp, stamp, due, *params[1:]),
            ).fetchall()
            # Validate per row exactly as before, then write in a few set-based
            # UPDATEs instead of one network round trip per shadow row. Rows
            # graded together share the incumbent's settlement time and outcome;
            # each row's Brier scores are computed from its own stored
            # probabilities, the same arithmetic the per-row update did.
            groups: dict[tuple[str, int], list[tuple]] = {}
            for row in rows:
                # Reject impossible pre-close settlements even when a legacy
                # row incorrectly marks its incumbent as settled.
                try:
                    end = utc(datetime.fromisoformat(str(row["target_opened_at"])))
                    issued = utc(datetime.fromisoformat(str(row["issued_at"])))
                    settled = utc(datetime.fromisoformat(str(row["verified_settled_at"])))
                    if not issued < end + timedelta(minutes=5) < settled <= utc(now):
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                groups.setdefault(
                    (str(row["verified_settled_at"]), int(row["verified_outcome_up"])), [],
                ).append((row["venue"], row["contract"], row["quote"],
                          row["horizon_minutes"], row["family"], row["reference_opened_at"]))
            total = 0
            match = ("(venue=? AND contract=? AND quote=? AND horizon_minutes=? "
                     "AND family=? AND reference_opened_at=?)")
            for (settled_at, y), keys in groups.items():
                for offset in range(0, len(keys), SETTLE_UPDATE_CHUNK):
                    chunk = keys[offset:offset + SETTLE_UPDATE_CHUNK]
                    update = conn.execute(
                        """UPDATE rival_model_shadow_forecasts SET settled_at=?,
                            outcome_up=?,
                            model_brier=(probability_up-?)*(probability_up-?),
                            incumbent_brier=(incumbent_up-?)*(incumbent_up-?),
                            baseline_brier=(baseline_up-?)*(baseline_up-?),
                            market_brier=CASE WHEN market_up IS NULL THEN NULL
                                ELSE (market_up-?)*(market_up-?) END
                           WHERE settled_at IS NULL AND ("""
                        + " OR ".join(match for _ in chunk) + ")",
                        (settled_at, y, y, y, y, y, y, y, y, y,
                         *(value for key in chunk for value in key)),
                    )
                    total += update.rowcount
            return total, total == len(rows)

    def report(self, *, asset, horizon, now=None) -> dict:
        """Research comparisons per *actual* venue, not a pooled fake winner.

        Outcome groups from different venues can describe aggregate behavior,
        but never cross-subsidize the decision that one instrument's family
        has earned prospective research eligibility. Regime attributions are
        derived solely from immutable at-issuance tags.
        """
        stamp = utc(now or datetime.now(UTC))
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.family,s.venue,s.contract,s.quote,s.issued_at,
                          s.target_opened_at,s.settled_at,s.outcome_up,
                          s.probability_up,s.model_brier,s.incumbent_brier,
                          s.baseline_brier,s.market_brier,r.regime
                   FROM rival_model_shadow_forecasts s
                   LEFT JOIN perp_forward_regimes r
                    ON r.venue=s.venue AND r.contract=s.contract
                    AND r.quote=s.quote
                    AND r.horizon_minutes=s.horizon_minutes
                    AND r.reference_opened_at=s.reference_opened_at
                    AND r.issued_at=s.issued_at
                    AND r.model_version='prospective-logistic-persistent-v3'
                   WHERE s.asset=? AND s.horizon_minutes=? AND s.issued_at>=?
                    AND s.issued_at<=? AND s.settled_at IS NOT NULL
                    AND s.settled_at<=?
                   ORDER BY s.family,s.target_opened_at""",
                (asset,horizon,(stamp-timedelta(days=14)).isoformat(),
                 stamp.isoformat(),stamp.isoformat()),
            ).fetchall()
        results = {}
        all_families = list(FAMILIES) + sorted({
            str(row['family']) for row in rows
            if str(row['family']).startswith(CHALLENGER_PREFIXES)
        })
        for family in all_families:
            scoped = {}
            invalid = 0
            for row in rows:
                if row["family"] != family:
                    continue
                try:
                    target = utc(datetime.fromisoformat(str(row["target_opened_at"])))
                    issued = utc(datetime.fromisoformat(str(row["issued_at"])))
                    settled = utc(datetime.fromisoformat(str(row["settled_at"])))
                    scores = tuple(float(row[k]) for k in (
                        "probability_up", "model_brier",
                        "incumbent_brier", "baseline_brier",
                    ))
                    if (row["outcome_up"] not in (0, 1)
                            or not issued < target + timedelta(minutes=5) < settled <= stamp
                            or int(target.timestamp()) % (horizon*60)
                            or not all(math.isfinite(v) and 0 <= v <= 1 for v in scores)):
                        invalid += 1
                        continue
                except (ValueError, TypeError, OverflowError):
                    invalid += 1
                    continue
                key = (str(row["venue"]), str(row["contract"]), str(row["quote"]))
                # A target belongs to one instrument only. Multiple conflicting
                # rows in a scope invalidate that scope's target.
                scoped.setdefault(key, {}).setdefault(target.isoformat(), []).append(row)
            per_venue = {}
            regime_failures = {}
            for key, targets in sorted(scoped.items()):
                evaluated = []
                market_evaluated = []
                for target, group in sorted(targets.items()):
                    if len(group) != 1:
                        invalid += len(group)
                        continue
                    row = group[0]
                    m, i, b = (
                        float(row["model_brier"]), float(row["incumbent_brier"]),
                        float(row["baseline_brier"]),
                    )
                    evaluated.append((target,m,i,b))
                    # Step 4.5: the market pairing covers only rows that
                    # carry a genuine issuance-time market reference; rows
                    # without one (all historical rows, perp lanes today)
                    # never enter it — no fabricated reference.
                    try:
                        market_brier = (None if row["market_brier"] is None
                                        else float(row["market_brier"]))
                    except (TypeError, ValueError, OverflowError):
                        market_brier = None
                    if (market_brier is not None and math.isfinite(market_brier)
                            and 0 <= market_brier <= 1):
                        market_evaluated.append((target, m, market_brier))
                    regime = str(row["regime"] or "unknown")
                    point = regime_failures.setdefault(regime, {
                        "forecasts": 0, "wrong_direction": 0,
                        "high_confidence_misses": 0, "model_error_sum": 0.0,
                        "incumbent_error_sum": 0.0,
                    })
                    miss = int((float(row["probability_up"]) > .5) != bool(row["outcome_up"]))
                    point["forecasts"] += 1
                    point["wrong_direction"] += miss
                    point["high_confidence_misses"] += (
                        miss and abs(float(row["probability_up"]) - .5) >= .10
                    )
                    point["model_error_sum"] += m
                    point["incumbent_error_sum"] += i
                incumbent = score_paired_forward([(t,m,i) for t,m,i,_ in evaluated])
                base = score_paired_forward([(t,m,b) for t,m,_,b in evaluated])
                coin = score_paired_forward([(t,m,.25) for t,m,_,_ in evaluated])
                market = (score_paired_forward(market_evaluated)
                          if market_evaluated else None)
                eligible = all(
                    x.status == "qualified_shadow" for x in (incumbent, base, coin)
                )
                per_venue["/".join(key)] = {
                    "targets": incumbent.targets, "days": incumbent.days,
                    "model_brier": incumbent.model_brier,
                    "incumbent_brier": incumbent.baseline_brier,
                    "base_rate_brier": base.baseline_brier,
                    "market_brier": market.baseline_brier if market else None,
                    "market_targets": market.targets if market else 0,
                    "market_gain": market.paired_gain if market else None,
                    "qualified_research": eligible,
                    "reason": "passed prospective research screen" if eligible
                              else incumbent.reason if incumbent.status != "qualified_shadow"
                              else base.reason if base.status != "qualified_shadow"
                              else coin.reason,
                }
            # Select a single independently proven source for the headline.
            # Conflicting BTC outcomes across venues must never be averaged
            # into a fake source-agnostic record.
            source_winners = [
                key for key, proof in per_venue.items() if proof["qualified_research"]
            ]
            best_source = (
                source_winners[0] if source_winners
                else max(per_venue, key=lambda key: per_venue[key]["targets"])
                if per_venue else None
            )
            headline = per_venue.get(best_source, {})
            regimes = {
                regime: {
                    "forecasts": d["forecasts"],
                    "wrong_direction": d["wrong_direction"],
                    "high_confidence_misses": d["high_confidence_misses"],
                    "model_brier": d["model_error_sum"] / d["forecasts"],
                    "incumbent_brier": d["incumbent_error_sum"] / d["forecasts"],
                }
                for regime,d in sorted(regime_failures.items())
            }
            results[family] = {
                "targets": headline.get("targets", 0),
                "days": headline.get("days", 0),
                "brier": headline.get("model_brier"),
                "incumbent_brier": headline.get("incumbent_brier"),
                "baseline_brier": headline.get("base_rate_brier"),
                "market_brier": headline.get("market_brier"),
                "market_targets": headline.get("market_targets", 0),
                "market_gain": headline.get("market_gain"),
                "selected_source": best_source,
                "qualified_research": bool(source_winners),
                "qualified_sources": source_winners,
                "by_venue": per_venue,
                "by_regime": regimes,
                "invalid_rows": invalid,
                "reason": ("source-specific prospective screen passed"
                           if source_winners else
                           "No source-specific forward superiority proven"),
                "live_approved": False,
            }
        return results


def champion_board(store, *, now=None) -> dict:
    """Champion / challenger / kill-reason roll-up (FACTORY-SPEC step 8, G8).

    One page from live tables: the champion per slot (the current
    rival_family_promotion selections), factory challengers in the
    tournament with their accrual counts from the shadow ledger, and
    every retired family with its kill reason. Read-only; missing
    tables read as empty sections, never as an error.
    """
    stamp = now or datetime.now(UTC)
    champions, challengers, retired = [], [], []
    try:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT asset,venue,contract,quote,horizon_minutes,
                          selected_family,status,evaluated_at
                   FROM rival_family_promotion ORDER BY asset,venue,horizon_minutes"""
            ).fetchall()
        champions = [
            {"asset": r["asset"], "venue": r["venue"], "contract": r["contract"],
             "quote": r["quote"], "horizon_minutes": int(r["horizon_minutes"]),
             "family": r["selected_family"], "status": r["status"],
             "evaluated_at": r["evaluated_at"]}
            for r in rows if r["selected_family"]
        ]
    except Exception:  # noqa: BLE001 - a board section never breaks the board
        champions = []
    try:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT family, COUNT(*) AS issued,
                          SUM(CASE WHEN settled_at IS NOT NULL THEN 1 ELSE 0 END) AS settled
                   FROM rival_model_shadow_forecasts
                   WHERE family LIKE 'factory_%' GROUP BY family ORDER BY family"""
            ).fetchall()
        challengers = [
            {"family": r["family"], "issued": int(r["issued"]),
             "settled": int(r["settled"] or 0)}
            for r in rows
        ]
    except Exception:  # noqa: BLE001
        challengers = []
    for family in sorted(RETIRED_SHADOW_FAMILIES):
        retired.append({"family": family,
                        "reason": "retired by the unchanged promotion gate FAIL "
                                  "(owner-ordered, 2026-11-29)"})
    try:
        from parlay_bot.research.factory import load_registry

        for entry in load_registry().entries:
            if entry.status == "retired":
                retired.append({"family": entry.family,
                                "reason": "retired in the factory registry "
                                          "(automatic retirement, FACTORY-SPEC step 8)"})
    except Exception:  # noqa: BLE001 - registry unreadable: pooled list still reports
        _LOG.warning("champion board: factory registry unreadable", exc_info=True)
    return {"as_of": stamp.isoformat(), "champions": champions,
            "challengers": challengers, "retired": retired}
