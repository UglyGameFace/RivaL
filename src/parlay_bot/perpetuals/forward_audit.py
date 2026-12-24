"""Immutable, truly-forward, read-only accuracy audit for RivaL.

A forecast must exist in PostgreSQL before the target bar was observed.
Never retroactively turn backfilled candles into prospective predictions.
Uses only model weights trained on outcomes already known at issuance.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import early_stop, live_stream, regime_live_model
from parlay_bot.perpetuals.archive_model import (
    ArchiveModelSet,
    FactoryModelSet,
    archive_calls,
    build_contract_vectors,
    factory_calls_all,
    factory_timing_calls_all,
)
from parlay_bot.perpetuals.calibrated_challenger import CalibratedIncumbent
from parlay_bot.perpetuals.cross_model import CrossModel
from parlay_bot.perpetuals.factory_timing import (
    TIMING_ASSETS,
    TIMING_HORIZON_MINUTES,
    FactoryTimingLedger,
    leg_state_at,
)
from parlay_bot.perpetuals.family_governance import FamilyPromotion
from parlay_bot.perpetuals.features import (
    WindowFeatureMemo,
    feature_vector,
    live_examples,
    persisted_candles,
)
from parlay_bot.perpetuals.flow_challenger import FlowChallenger, FlowChallengerV2
from parlay_bot.perpetuals.flow_challenger_v3 import FlowChallengerV3
from parlay_bot.perpetuals.fusion import utc
from parlay_bot.perpetuals.gbm_model import GbmModelSet, gbm_calls
from parlay_bot.perpetuals.historical_challengers import HistoricalChallengers
from parlay_bot.perpetuals.issuance_context import issuance_context
from parlay_bot.perpetuals.liquidity_challenger_v1 import LiquidityChallengerV1
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.markets import ASSETS, asset_for_contract
from parlay_bot.perpetuals.markets import HORIZONS as RESEARCH_HORIZONS
from parlay_bot.perpetuals.model_checkpoints import LiveModelCheckpoints
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.perpetuals.path_forward import (
    ProspectivePathLedger,
    empirical_paths,
    prune_path_memo,
)
from parlay_bot.perpetuals.pooled_features import model_vector
from parlay_bot.perpetuals.pooled_model import PooledModelSet
from parlay_bot.perpetuals.pooled_model import probability as pooled_probability
from parlay_bot.perpetuals.regime2_model import Regime2ModelSet, regime2_calls
from parlay_bot.perpetuals.regime_evidence import VERSION as REGIME_VERSION
from parlay_bot.perpetuals.regime_evidence import evaluate_regimes, issue_regime
from parlay_bot.perpetuals.regime_gate import trending_gate
from parlay_bot.perpetuals.regime_model import regime_calls
from parlay_bot.perpetuals.shadow_monitor import ShadowLearningMonitor
from parlay_bot.perpetuals.volcal_model import VolcalModelSet, volcal_calls
from parlay_bot.perpetuals.watch_evidence import day_block_watch_evidence
from parlay_bot.perpetuals.wild_model import wild_calls
from parlay_bot.perpetuals.xmarket_inputs import XmarketInputs
from parlay_bot.perpetuals.xmarket_model import XmarketModelSet, xmarket_calls
from parlay_bot.research.archive_features import (
    FEATURE_DIGEST as ARCHIVE_V1_DIGEST,
)
from parlay_bot.research.archive_features import live_vector as archive_live_vector
from parlay_bot.research.volcal_features import live_vector as volcal_live_vector
from parlay_bot.research.xmarket_features import live_vector as xmarket_live_vector
from parlay_bot.storage import maintenance
from parlay_bot.storage.database import database_clock

_LOG = logging.getLogger(__name__)
MODEL = "prospective-logistic-persistent-v3"
# A forecast can settle once its 5-minute target candle has closed; still
# unsettled an hour after that means a missing candle or a stalled settler.
def no_trade_outcome(row) -> bool:
    """True when the target candle recorded zero trades (unknown is -1)."""
    try:
        return int(row["outcome_trades"]) == 0
    except (KeyError, TypeError, ValueError, IndexError):
        return False


SETTLEMENT_DUE_AFTER = timedelta(minutes=5)
# The 7-day scorecard moves one 5-minute cycle at a time; at 60 s its 3-4 s
# aggregate ran ~9 times an hour (224 slow warnings a day, Nov 11).
SUMMARY_TTL_SECONDS = 300
SETTLEMENT_OVERDUE_AFTER = timedelta(minutes=65)
HORIZONS = RESEARCH_HORIZONS
MIN_PREVIOUS_EVALUATED = 20
MAX_STREAMS_PER_CYCLE = 40
MAX_PENDING_SETTLEMENTS = 120
# Trial issuance was stopped 2026-11-19 (price-first pivot, PR #704) and
# RESUMED 2026-11-25 on the owner's direct order: every switch the stop
# turned off is on again below, including the calibrated, pooled and
# competition paths. Settlement and grading of already-issued rows were
# never gated and kept running throughout; the live per-stream logistic
# (MODEL) is not a trial family and was untouched either way. Promotion
# gates are unchanged — resuming issuance only lets evidence accrue
# again. Families retired BEFORE the stop (flow_v1-v3, liq_v1,
# regime_v2, each with its own retirement note below) stay off: they
# were retired on their own graded records, not by the pivot.
# flow_v1/flow_v2 are retired: over 7 days of graded outcomes (to Nov 5, 2026)
# they lost to every venue's up-rate at every horizon (60m: -0.047/-0.054
# Brier) and their ~78%-UP calls came true 33-44% of the time. A calibrated,
# input-standardized successor would be a new family, not these.
ISSUE_FLOW_CHALLENGERS = False
# flow_v3 is retired Nov 7, 2026: it lost its first 53 graded outcomes
# on every stream and promotion stayed gated (same honest retirement as
# v1/v2). Shadow issuance only. Kill switch for its issuance + learning;
# serving was gated separately by promotion. Existing rows keep settling
# either way.
ISSUE_FLOW_V3_CHALLENGERS = False
# archive_v1 shadow issuance (Phase 2, spec §2.8): the offline-trained
# archive model issues shadow forecasts beside the incumbent once an
# artifact is imported; it never serves until Route B promotes it.
# Kill switch for issuance; serving is gated separately by promotion.
# Existing rows keep settling either way.
ISSUE_ARCHIVE_V1_CHALLENGERS = True
# liq_v1 shadow issuance (Phase 3, spec §2.10.2): the live liquidity
# challenger issues shadow forecasts from the buckets being recorded
# right now; it never serves until Route B promotes it (and cannot
# promote before ~21 days + 150 targets). Kill switch for issuance;
# serving is gated separately by promotion. Existing rows keep settling
# either way.
# Retired Nov 11, 2026: paired Brier 0.34-0.36 vs the incumbent's 0.26 on
# 581 and 1,443 graded results (dydx SOL/BTC), the worst family by far;
# early stop had already cut it; its calibration gate failed (ECE
# 0.13-0.14, top-bucket calls 83-100% hit); and its learn step held a
# pooled connection for 130 s per cycle (50 queries, slowest 41.5 s),
# slowing the incumbent and every page. Same honest retirement as
# flow_v1-v3: stored forecasts and weights stay; nothing new is issued
# or learned. A successor would be a new family.
ISSUE_LIQ_V1_CHALLENGERS = False
# gbm_v1 shadow issuance (autonomous loop Phase 2, spec §3.4): the
# offline-trained GBM model issues shadow forecasts beside the incumbent
# once an artifact is imported; it never serves until Route B promotes
# it. Kill switch for issuance; serving is gated separately by
# promotion. Existing rows keep settling either way. It shares the
# archive vector (same 32-feature contract, same restored bytes).
ISSUE_GBM_V1_CHALLENGERS = True
# regime_v1 shadow issuance (spec rival-regime-gated-spec-20261107, D6):
# the regime-gated challenger issues the incumbent's own call as a shadow
# forecast only on trending cycles (ER > 0.30 over 20 closed bars); it
# never serves until Route B promotes it. Kill switch for issuance;
# serving is gated separately by promotion. Existing rows keep settling
# either way.
# RETIRED 2026-12-12 on the owner's dead-family retirement order: the
# switch is off, so no new regime_v1 rows are issued; existing rows
# keep settling. The family is in
# model_competition.RETIRED_PROMOTION_FAMILIES; flip back only with a
# fresh owner decision.
ISSUE_REGIME_V1_CHALLENGERS = False
# regime_wild_v1 shadow issuance (audit Step 5, 2026-11-10): the
# wild-only challenger issues the incumbent's own call as a shadow
# forecast only when the market-condition stamp recorded at issuance
# says wild (issue_regime() "turbulent": 5-minute log-return volatility
# in pct, features[2], >= 0.35); it never serves until Route B promotes
# it. Kill switch for issuance; serving is gated separately by
# promotion. Existing rows keep settling either way. The family starts
# with no track record and proves nothing until 150 targets + 21 days.
# RETIRED 2026-12-12 on the owner's dead-family retirement order: the
# switch is off, so no new regime_wild_v1 rows are issued; existing
# rows keep settling. The family is in
# model_competition.RETIRED_PROMOTION_FAMILIES; flip back only with a
# fresh owner decision.
ISSUE_REGIME_WILD_V1_CHALLENGERS = False
# regime_v2 shadow issuance (spec rival-regime-v2-spec-20261108, D6):
# the trending-subset trained logistic issues shadow forecasts only on
# trending cycles (same frozen gate) AND only when a pinned artifact is
# imported; it never serves until Route B promotes it. Kill switch for
# issuance; serving is gated separately by promotion. Existing rows
# keep settling either way. Regime_v1 keeps issuing as the control.
# RETIRED by the live-learning build (spec
# rival-regime-live-learning-spec-20261108, D10): the switch is off, so
# no new regime_v2 rows are issued; existing rows keep settling.
ISSUE_REGIME_V2_CHALLENGERS = False
# volcal_v1 shadow issuance (2026-11-11): the offline-trained VolCal
# model issues shadow forecasts beside the incumbent once an artifact
# is imported; it never serves until Route B promotes it. Kill switch
# for issuance; serving is gated separately by promotion. Existing rows
# keep settling either way. Per-coin Platt-calibrated logistic on the
# incumbent 10 + vol/compression/volume/DC-leg features, rebuilt
# RivaL-native from Obi-Stoned Kenobi's perp-engine ideas (his DM
# permission, 2026-11-11); no weights or code copied from their engine.
ISSUE_VOLCAL_V1_CHALLENGERS = True
# RETIRED 2026-11-30 on the owner's waste-stop directive (cleanup audit
# A5): the imported fits are frozen on data trained through 2026-11-13
# and 0 of 40 evaluated scopes ever qualified, so new shadow rows grade
# a stale artifact, not a live trial. The switch is off, so no new
# xmarket rows are issued; existing rows keep settling and grading, and
# the fits, code and stored forecasts stay. Flip back only with a
# retrained fit and a fresh owner decision.
ISSUE_XMARKET_V1_CHALLENGERS = False
# factory leg-timing shadow issuance (owner-approved 2026-12-07): the
# registry's leg_end_timing families (M9) issue prospective timing
# forecasts into their own timing ledger (factory_timing), never into
# the directional shadow ledger -- their probability is P(the live DC
# leg ends within the horizon), not a direction. First lane: BTC/ETH
# at 15 minutes, one forecast per stream per 15-minute window. Shadow
# only; no promotion wiring for the timing family in this build.
# Kill switch for issuance; existing rows keep settling either way.
ISSUE_FACTORY_TIMING_CHALLENGERS = True
# regime live-learning shadow issuance (spec
# rival-regime-live-learning-spec-20261108, D8): each live family issues
# its own learner's call as a shadow forecast only on trending cycles
# (same frozen gate); it never serves until Route B promotes it. Kill
# switch per family (default True); serving is gated separately by
# promotion. Existing rows keep settling either way. Regime_v1 keeps
# issuing as the control.
# RETIRED 2026-12-12 on the owner's dead-family retirement order: both
# switches are off, so no new regime_live rows are issued; existing
# rows keep settling. The families are in
# model_competition.RETIRED_PROMOTION_FAMILIES; flip back only with a
# fresh owner decision.
ISSUE_REGIME_LIVE_V1_CHALLENGERS = False
ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS = False
# Cross-exchange shadow issuance (cross_model.py, 2026-11-10): cross_v1 is
# one learner per coin and horizon that reads every exchange at once;
# cross_all_v1 shares one learner per horizon across coins. Both issue the
# same call on every contributing stream after the per-stream loop, only
# once a learner has a day of graded lessons, and never serve until Route B
# promotes them. One kill switch for issuance and learning of both;
# existing rows keep settling either way.
# RETIRED 2026-12-12 on the owner's dead-family retirement order: the
# switch is off, so no new cross_v1 / cross_all_v1 rows are issued;
# existing rows keep settling. The families are in
# model_competition.RETIRED_PROMOTION_FAMILIES; flip back only with a
# fresh owner decision.
ISSUE_CROSS_V1_CHALLENGERS = False
# The Model Lab (model_lab.py, 2026-11-11): RivaL's own search for better
# models. Up to SLOTS_PER_HORIZON live-learning designs per timeframe; a
# closed design is replaced by one the lab has never tried. Test-only like
# every challenger; never serves (selected() has no lab branch).
# The calibrated challenger's hourly refit runs beside the cycle, never in it
# (calibrated_challenger.refit_in_background). Tests turn it off to stay
# deterministic.
CALIBRATED_REFIT_IN_BACKGROUND = True
# RETIRED 2026-12-12 on the owner's dead-family retirement order: the
# lab issuance switch is off (the lab artifact classes are also
# funnel-retired in model_competition), so no new lab rows are issued;
# existing rows keep settling. Flip back only with a fresh owner
# decision.
_NO_TRADE_SETTLE_SQL = """UPDATE perp_forward_audit
       SET settled_at=?, outcome_up=NULL, realized_close=?,
           model_brier=NULL, baseline_brier=NULL
       WHERE venue=? AND contract=? AND quote=?
         AND horizon_minutes=? AND model_version=?
         AND reference_opened_at=? AND settled_at IS NULL"""
_GRADED_SETTLE_SQL = """UPDATE perp_forward_audit
       SET settled_at=?, outcome_up=?, realized_close=?,
           model_brier=?,baseline_brier=?
       WHERE venue=? AND contract=? AND quote=?
         AND horizon_minutes=? AND model_version=?
         AND reference_opened_at=? AND settled_at IS NULL"""
ISSUE_LAB_CHALLENGERS = False
# Calibrated incumbent shadow issuance (calibrated_challenger.py): the
# Platt-refit clone of the incumbent issues beside the live model on its
# own rows. Kill switch for issuance only; the refit keeps running and
# existing rows keep settling either way.
# RETIRED 2026-12-12 on the owner's dead-family retirement order: the
# switch is off, so no new calib_incumbent_v1 rows are issued; existing
# rows keep settling. The family is in
# model_competition.RETIRED_PROMOTION_FAMILIES; flip back only with a
# fresh owner decision.
ISSUE_CALIBRATED_CHALLENGERS = False
# Pooled multi-year ("6-year") shadow issuance: _pooled_calls rows enter
# the same competition ledger as every other challenger family. Kill
# switch for issuance only; existing rows keep settling either way.
# RETIRED 2026-12-24 on the owner's kill order (pipes audit, perp
# programme): the switch is off, so no new pooled rows are issued;
# existing rows keep settling. Flip back only with a fresh owner
# decision.
ISSUE_POOLED_CHALLENGERS = False
# Shadow-model competition issuance (model_competition.py): the NB/kNN
# pattern families plus the imported boosted/historical artifact
# candidates all enter through ShadowModelCompetition.issue(). Kill
# switch for that call (and its prepare()) only; competition settlement
# keeps grading existing rows either way.
# RETIRED 2026-12-24 on the owner's kill order (pipes audit, perp
# programme: ~14,700 held evaluations, 0 promotions ever, every
# scope's conservative mean negative at the 14 bps gate): the switch
# is off, so no new competition rows are issued; existing rows keep
# settling. Flip back only with a fresh owner decision.
ISSUE_COMPETITION_CHALLENGERS = False

# The per-cycle fast pass grades recent targets; the hourly full pass (same
# place) still grades anything older. 3 days made every batch walk ~19k
# shadow rows that can never settle (their incumbent target had no trades)
# with two lookups each: 2-3 s per batch, 167 slow warnings a day (Nov 11).
# A shadow row is graded minutes after its incumbent; 6 hours is ample.
SHADOW_FAST_SETTLE_WINDOW = timedelta(hours=6)


def _features(candles) -> tuple[float, ...]:
    return feature_vector(candles)

def _probability(weights: tuple[float, ...], features: tuple[float, ...]) -> float:
    if len(weights) != len(features) + 1:
        raise ValueError("invalid trained shadow model")
    value = max(-30.0, min(30.0, sum(
        w * x for w, x in zip(weights, (1.0, *features))
    )))
    return 1.0 / (1.0 + math.exp(-value))


def select_live_streams(
    eligible: list[tuple[str, str, str]], *, slot: int,
    limit: int = MAX_STREAMS_PER_CYCLE,
) -> list[tuple[str, str, str]]:
    """Bound each research cycle while including each available coin.

    Venue grouping must not starve ETH/SOL predictions just because
    the venue-ordered SQL result is sliced into fixed 15-minute groups.
    Rotate each coin's venue list between cycles for source fairness.
    """
    if slot < 0 or not 1 <= limit <= MAX_STREAMS_PER_CYCLE:
        raise ValueError("invalid live forecast selection")
    buckets: dict[str, list[tuple[str, str, str]]] = {asset: [] for asset in ASSETS}
    for entry in eligible:
        contract = entry[1]
        asset = asset_for_contract(contract)
        if asset is not None:
            buckets[asset].append(entry)
    for asset, streams in buckets.items():
        if streams:
            offset = slot % len(streams)
            buckets[asset] = streams[offset:] + streams[:offset]
    selected: list[tuple[str, str, str]] = []
    while len(selected) < limit and any(buckets.values()):
        for asset in ASSETS:
            if buckets[asset]:
                selected.append(buckets[asset].pop(0))
                if len(selected) == limit:
                    break
    return selected


def family_proof_review_slot(now: datetime) -> int | None:
    """One bounded review per twenty-minute boundary, on the 5m cycle.

    Seven observable venues x four assets x three horizons take 28 hours,
    inside the unchanged 48-hour evidence limit. A restart derives the same
    slot from UTC rather than starting a second in-memory rotation.
    """
    stamp = utc(now)
    return int(stamp.timestamp()//1200) if stamp.minute % 20 < 5 else None


def select_family_proof_scope(
    eligible: list[tuple[str, str, str]], *, hour_slot: int,
) -> tuple[str, str, str, int] | None:
    """Choose one deterministic source scope per bounded review slot.

    Only original source-matched bid/ask snapshots can satisfy the after-cost
    proof. The old hour % all_streams selection spent most proof evaluations
    on venues without a quote observer, then changed horizon only after a
    complete stream rotation (often >48 hours). Build a stable, deterministic
    source-specific rotation instead. Never invent missing quotes or promote
    a candidate without independent future and cost validation.
    """
    if hour_slot < 0:
        raise ValueError("invalid UTC proof-evaluation slot")
    # Delayed import avoids circular initialization: family_quotes references
    # profit_proof, which itself imports the authoritative forward model.
    from parlay_bot.perpetuals.family_quotes import supports_quote_source
    from parlay_bot.perpetuals.live_quotes import source_contract

    scopes = sorted({
        (venue, contract, currency, horizon)
        for venue, contract, currency in eligible
        if supports_quote_source(venue, currency)
        and contract in {source_contract(venue, asset) for asset in ASSETS}
        for horizon in HORIZONS
    })
    return scopes[hour_slot % len(scopes)] if scopes else None


def _boosted_families(conn, asset: str, now: datetime) -> list[str] | None:
    """Boosted families the hourly promotion check scored for this coin.

    None when that check has not run for the coin yet (fresh install): the
    caller then falls back to the prefix scan, which is correct but slow.
    """
    since = (now - timedelta(hours=48)).isoformat()
    try:
        rows = conn.execute(
            "SELECT evidence_json FROM rival_family_promotion "
            "WHERE asset=? AND evaluated_at>=?", (asset, since)).fetchall()
    except Exception:  # noqa: BLE001 - no table yet: use the prefix scan
        return None
    if not rows:
        return None
    names: set[str] = set()
    for row in rows:
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(evidence, dict):
            names |= {str(k) for k in evidence if str(k).startswith("boosted_")}
    return sorted(names)


def _boosted_families_from_shadow(conn, asset: str, cutoff: str) -> list[str]:
    """Boosted families with actual shadow rows inside the window.

    Fallback for ``_boosted_families``: promotion evidence only covers
    venues with an on-host quote observer, so a boosted family issuing
    anywhere else (dYdX) is invisible to it while its rows fill the
    shadow table — the production history screen then reported "0
    forecasts" for live families. Bounded per horizon so the
    (asset, horizon, family, issued_at) index serves the prefix range
    instead of scanning the coin's whole table.
    """
    names: set[str] = set()
    for horizon in HORIZONS:
        try:
            rows = conn.execute(
                "SELECT DISTINCT family FROM rival_model_shadow_forecasts "
                "WHERE asset=? AND horizon_minutes=? "
                "AND family LIKE 'boosted_%' AND issued_at>=?",
                (asset, horizon, cutoff)).fetchall()
        except Exception:  # noqa: BLE001 - no shadow table yet
            return []
        names |= {str(row["family"]) for row in rows}
    return sorted(names)


def _ensure_lineage_features_column(conn, store) -> None:
    """Idempotently add the decision-time feature vector to lineage rows.

    CREATE TABLE IF NOT EXISTS cannot extend a table created before this
    change, so extend it after the shared DDL runs -- introspect first,
    the same additive pattern as polymarket_learning's fee columns. The
    column stays nullable: forecasts issued before the change keep no
    recorded vector instead of a reconstructed one (the replay
    workbench's design section 4.1 forbids rebuilding decision-time
    inputs from later data). New lineage rows store the exact JSON the
    feature fingerprint already hashes, so a future grading pass can
    read the exchange feature vector the live model decided on.
    """
    present = store.database.column_names(conn, "rival_forward_model_lineage")
    if "features_json" not in present:
        conn.execute(
            "ALTER TABLE rival_forward_model_lineage"
            " ADD COLUMN features_json TEXT"
        )


def _ensure_diagnostics_settled_split_columns(conn, store) -> None:
    """Idempotently add the graded / no-trade split to cycle diagnostics.

    ``settled_forecasts`` counts settlement events, including zero-trade
    targets that settle with no outcome (dYdX thin windows). The split
    (tracking audit 2026-11-30, section 3.4) records how many of a
    cycle's settlements were actually graded so the receipt's
    "outcomes settled" can never silently include outcome-less rows.
    Same additive pattern as the lineage features column: pre-change
    rows keep the DEFAULT 0 split instead of a reconstructed one --
    only cycles recorded after this change carry a measured split,
    and graded + no_trade == settled_forecasts on those rows.
    """
    present = store.database.column_names(
        conn, "perp_forward_cycle_diagnostics")
    for column in ("settled_graded", "settled_no_trade"):
        if column not in present:
            conn.execute(
                "ALTER TABLE perp_forward_cycle_diagnostics"
                f" ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
            )


class ForwardAccuracyMonitor:
    """Issue, settle and score immutable prospective research only."""

    def __init__(self, market: PerpetualMarketStore, *,
                 read_only: bool = False) -> None:
        self.market = market
        self.store = market.store
        self._read_only = read_only
        # (graded, no_trade) split of the most recent _settle pass;
        # _run_once copies it into the cycle diagnostics record.
        self._last_settle_split: tuple[int, int] = (0, 0)

    def initialize(self) -> None:
        if self._read_only:
            # Diagnostics may inspect existing production tables, never run
            # DDL or retrospective label corrections merely to read them.
            return
        # Monitors are constructed for every signal and venue proof. Schema
        # DDL belongs to process startup, not every background scan. Share
        # readiness with all monitors backed by this market instance.
        if self.market._forward_schema_ready:
            return
        with self.market._forward_schema_lock:
            if self.market._forward_schema_ready:
                return
            if self.market.live_model_checkpoints is None:
                self.market.live_model_checkpoints = LiveModelCheckpoints(self.store)
            self.market.live_model_checkpoints.initialize()
            if self.market.regime_live_checkpoints is None:
                self.market.regime_live_checkpoints = {
                    family: LiveModelCheckpoints(
                        self.store,
                        feature_contract=regime_live_model.feature_contract(family),
                        learning_rate=regime_live_model.learning_rate(family),
                    )
                    for family in regime_live_model.FAMILIES
                }
            for checkpoints in self.market.regime_live_checkpoints.values():
                checkpoints.initialize()
            if self.market.historical_challengers is None:
                self.market.historical_challengers = HistoricalChallengers(self.store, self.market.live_model_checkpoints)
            self.market.historical_challengers.initialize()
            self._initialize_schema()
            ShadowModelCompetition(self.store).initialize()
            self.market._forward_schema_ready = True

    def _pooled_models(self):
        """The bot-wide pooled model set (None if its table is unavailable)."""
        current = getattr(self.market, "pooled_models", None)
        if current is None:
            try:
                current = PooledModelSet(self.store)
                current.initialize()
                self.market.pooled_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL pooled model registry unavailable")
                return None
        return current

    def _archive_models(self):
        """The bot-wide archive model set (None if its table is unavailable)."""
        current = getattr(self.market, "archive_models", None)
        if current is None:
            try:
                current = ArchiveModelSet(self.store)
                current.initialize()
                self.market.archive_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL archive model registry unavailable")
                return None
        return current

    def _factory_models(self):
        """The bot-wide factory model set (None if its table is unavailable)."""
        current = getattr(self.market, "factory_models", None)
        if current is None:
            try:
                current = FactoryModelSet(self.store)
                current.initialize()
                self.market.factory_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL factory model registry unavailable")
                return None
        return current

    def _factory_timing_ledger(self):
        """The factory timing ledger (None if its table is unavailable)."""
        current = self.__dict__.get("_factory_timing")
        if current is None:
            try:
                current = FactoryTimingLedger(self.store)
                current.initialize()
                self._factory_timing = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL factory timing ledger unavailable")
                return None
        return current

    def _volcal_models(self):
        """The bot-wide volcal model set (None if its table is unavailable)."""
        current = getattr(self.market, "volcal_models", None)
        if current is None:
            try:
                current = VolcalModelSet(self.store)
                current.initialize()
                self.market.volcal_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL volcal model registry unavailable")
                return None
        return current

    def _xmarket_models(self):
        """The bot-wide xmarket model set (None if its table is unavailable)."""
        current = getattr(self.market, "xmarket_models", None)
        if current is None:
            try:
                current = XmarketModelSet(self.store)
                current.initialize()
                self.market.xmarket_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL xmarket model registry unavailable")
                return None
        return current

    def _gbm_models(self):
        """The bot-wide GBM model set (None if its table is unavailable)."""
        current = getattr(self.market, "gbm_models", None)
        if current is None:
            try:
                current = GbmModelSet(self.store)
                current.initialize()
                self.market.gbm_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL GBM model registry unavailable")
                return None
        return current

    def _regime2_models(self):
        """The bot-wide regime_v2 model set (None if its table is unavailable)."""
        current = getattr(self.market, "regime2_models", None)
        if current is None:
            try:
                current = Regime2ModelSet(self.store)
                current.initialize()
                self.market.regime2_models = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL regime_v2 model registry unavailable")
                return None
        return current

    def _model_lab(self):
        """The shared Model Lab (one per market object), or None."""
        lab = getattr(self.market, "model_lab", None)
        if lab is None:
            from parlay_bot.perpetuals.model_lab import ModelLab

            lab = ModelLab(self.store)
            try:
                self.market.model_lab = lab
            except AttributeError:
                pass
        return lab

    def _regime_live_checkpoints(self):
        """The per-family live learners (None if their table is unavailable)."""
        current = getattr(self.market, "regime_live_checkpoints", None)
        if current is None:
            try:
                current = {
                    family: LiveModelCheckpoints(
                        self.store,
                        feature_contract=regime_live_model.feature_contract(family),
                        learning_rate=regime_live_model.learning_rate(family),
                    )
                    for family in regime_live_model.FAMILIES
                }
                for checkpoints in current.values():
                    checkpoints.initialize()
                self.market.regime_live_checkpoints = current
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL regime live checkpoints unavailable")
                return None
        return current

    @staticmethod
    def _pooled_calls(pooled_set, horizon: int, vectors) -> list[dict]:
        """One shadow call per served pooled model (one per training lineage)."""
        pairs = (vectors or {}).get(horizon) or ()
        if isinstance(pairs, tuple) and len(pairs) == 2 and isinstance(pairs[0], dict):
            pairs = (pairs,)  # a single (doc, vector)
        if pooled_set is None:
            return []
        calls = []
        for doc, vector in pairs:
            if doc is None or vector is None:
                continue
            try:
                calls.append({"family": doc["_family"],
                              "probability": pooled_probability(doc, vector),
                              "model_sha256": doc["_sha256"],
                              "training_rows": int(doc.get("training_rows") or 0)})
            except (ValueError, KeyError, TypeError, OverflowError):
                _LOG.warning("RivaL pooled model prediction failed %s min", horizon)
        return calls

    def _withdraw_no_trade_labels(self, now: datetime | None = None) -> None:
        """Correct outcomes graded from candles that had no trades.

        Earlier settlement scored a zero-trade target candle (the previous
        price repeated) as NOT UP. Those labels are withdrawn: the row stays
        settled with its observed close, but is no longer counted as a
        comparable result. Idempotent; only touches flat, zero-trade targets.
        Settlement now grades no-trade targets correctly itself, so each
        cycle checks only recently settled rows; the whole ledger is swept
        once a day (storage/maintenance.py).
        """
        try:
            maintenance.initialize(self.store)
            with self.store.connect() as conn:
                cutoff = maintenance.correction_cutoff(conn, "forward_audit.no_trade", now)
                result = conn.execute(
                    """UPDATE perp_forward_audit
                       SET outcome_up=NULL, model_brier=NULL, baseline_brier=NULL
                       WHERE settled_at IS NOT NULL AND outcome_up IS NOT NULL
                         AND realized_close=reference_close
                         AND EXISTS (
                           SELECT 1 FROM perp_market_candles AS c
                           WHERE c.venue=perp_forward_audit.venue
                             AND c.contract=perp_forward_audit.contract
                             AND c.quote=perp_forward_audit.quote
                             AND c.interval_minutes=5
                             AND c.opened_at=perp_forward_audit.target_opened_at
                             AND c.trades=0)"""
                    + ("" if cutoff is None else " AND settled_at>=?"),
                    () if cutoff is None else (cutoff,),
                )
                if cutoff is None:
                    maintenance.record_full_sweep(conn, "forward_audit.no_trade", now)
                if result.rowcount:
                    _LOG.warning("RivaL withdrew %d forecast results graded from "
                                 "no-trade candles", result.rowcount)
        except Exception:  # noqa: BLE001 - correction must never block startup
            _LOG.exception("RivaL no-trade outcome correction unavailable")

    def _initialize_schema(self) -> None:
        self.market.initialize()
        ShadowLearningMonitor(self.store).initialize()
        with self.store.connect() as conn:
            # DDL notes, as Python comments on purpose: the Postgres
            # executescript path splits the script on ";" and a
            # semicolon inside a "--" SQL comment breaks the split —
            # that crashed startup after PR #485. No prose comments
            # may live inside the SQL string below.
            # - rival_forward_model_lineage holds per-issuance
            #   evidence, separate from old forecast rows; only new
            #   predictions can claim a known training lineage.
            # - idx_rival_forward_lineage_policy scopes the
            #   current-policy lookup by horizon/model and time.
            # - idx_perp_forward_asset_issued serves recent_watches
            #   exactly: asset + issued range for still-pending
            #   forecasts, ordered newest first.
            # - idx_perp_forward_shadow_observe serves
            #   StreamShadowLedger.observe() exactly: the five equality
            #   filters, then the issued_at range in ORDER BY order
            #   (LIMIT 24). With asset/venue/contract/quote/
            #   model_version fixed, the issued_at range scan returns
            #   rows already ordered, so the query needs no sort and no
            #   scan past the matching rows. The three remaining
            #   selected columns (horizon_minutes, target_opened_at,
            #   probability_up) still come from the heap for the <=24
            #   returned rows. INCLUDE is not used because this DDL
            #   must also run on SQLite in tests, which has no
            #   INCLUDE clause.
            # - idx_perp_forward_skill serves the multi-exchange
            #   issuer's 30-day skill aggregate exactly: model_version
            #   equality plus the issued_at window over settled,
            #   scored rows only, with the grouped columns carried as
            #   trailing key columns (asset, venue, horizon_minutes,
            #   model_brier — the INCLUDE substitute per the note
            #   above), so the aggregate is an index-only scan over
            #   the model's own slice instead of a parallel seq scan
            #   of the whole audit heap (measured ~846k rows and
            #   ~44k heap pages per call, 5.7-6.5 s under load,
            #   2026-12-20). The index changes no statement and no
            #   result; it only changes how the rows are reached.
            #   CONCURRENTLY is not used either: the
            #   shared executescript runs inside a transaction on
            #   Postgres (where CONCURRENTLY is forbidden) and
            #   SQLite has no CONCURRENTLY at all. The build runs
            #   once, at the first cycle after deploy, under the
            #   startup DDL lock; afterwards it is a catalog no-op.
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS perp_forward_cycle_diagnostics (
                    slot_utc TEXT PRIMARY KEY,
                    checked_at TEXT NOT NULL,
                    discovered_streams INTEGER NOT NULL,
                    selected_streams INTEGER NOT NULL,
                    short_history INTEGER NOT NULL,
                    stale_last_candle INTEGER NOT NULL,
                    invalid_data INTEGER NOT NULL,
                    insufficient_causal_labels INTEGER NOT NULL,
                    insufficient_training INTEGER NOT NULL,
                    target_expired INTEGER NOT NULL,
                    duplicate_forecasts INTEGER NOT NULL,
                    issued_forecasts INTEGER NOT NULL,
                    settled_forecasts INTEGER NOT NULL,
                    settled_graded INTEGER NOT NULL DEFAULT 0,
                    settled_no_trade INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS perp_forward_audit (
                    venue TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    reference_opened_at TEXT NOT NULL,
                    reference_close DOUBLE PRECISION NOT NULL,
                    issued_at TEXT NOT NULL,
                    target_opened_at TEXT NOT NULL,
                    probability_up DOUBLE PRECISION NOT NULL,
                    baseline_up DOUBLE PRECISION NOT NULL,
                    training_evaluated INTEGER NOT NULL,
                    settled_at TEXT,
                    outcome_up INTEGER,
                    realized_close DOUBLE PRECISION,
                    model_brier DOUBLE PRECISION,
                    baseline_brier DOUBLE PRECISION,
                    PRIMARY KEY (
                        venue, contract, quote, horizon_minutes,
                        model_version, reference_opened_at
                    )
                );
                CREATE TABLE IF NOT EXISTS perp_forward_regimes (
                    venue TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    reference_opened_at TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    method_version TEXT NOT NULL,
                    regime TEXT NOT NULL,
                    five_min_volatility_pct DOUBLE PRECISION NOT NULL,
                    feature_sha256 TEXT NOT NULL,
                    weights_sha256 TEXT NOT NULL,
                    PRIMARY KEY (
                        venue,contract,quote,horizon_minutes,model_version,
                        reference_opened_at
                    )
                );
                CREATE TABLE IF NOT EXISTS rival_forward_model_lineage (
                    venue TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    reference_opened_at TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    weights_sha256 TEXT NOT NULL,
                    feature_sha256 TEXT NOT NULL,
                    features_json TEXT,
                    training_labels INTEGER NOT NULL,
                    historical_training_labels INTEGER NOT NULL,
                    online_training_updates INTEGER NOT NULL,
                    historical_seed_sha256 TEXT,
                    PRIMARY KEY (
                        venue,contract,quote,horizon_minutes,
                        model_version,reference_opened_at
                    )
                );
                CREATE INDEX IF NOT EXISTS idx_rival_forward_lineage_issued
                    ON rival_forward_model_lineage (issued_at);
                CREATE INDEX IF NOT EXISTS idx_rival_forward_lineage_policy
                    ON rival_forward_model_lineage
                       (model_version,horizon_minutes,issued_at,venue,contract,quote);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_regime_method
                    ON perp_forward_regimes (method_version,regime);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_pending
                    ON perp_forward_audit (settled_at,target_opened_at);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_asset_horizon
                    ON perp_forward_audit (asset,horizon_minutes,issued_at);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_score_recent
                    ON perp_forward_audit (asset,model_version,issued_at,horizon_minutes);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_intel_target
                    ON perp_forward_audit
                       (asset,horizon_minutes,target_opened_at,model_version,issued_at);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_asset_issued
                    ON perp_forward_audit (asset,issued_at)
                    WHERE settled_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_perp_forward_shadow_observe
                    ON perp_forward_audit
                       (asset,venue,contract,quote,model_version,issued_at);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_audit_retention
                    ON perp_forward_audit (issued_at);
                CREATE INDEX IF NOT EXISTS idx_perp_forward_skill
                    ON perp_forward_audit
                       (model_version,issued_at,asset,venue,horizon_minutes,model_brier)
                    WHERE settled_at IS NOT NULL AND model_brier IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_perp_forward_regimes_retention
                    ON perp_forward_regimes (issued_at);
                """
            )
            _ensure_lineage_features_column(conn, self.store)
            _ensure_diagnostics_settled_split_columns(conn, self.store)

    def latest_diagnostics(self) -> dict | None:
        """Actual most recent issuance cycle, uncached and restart-safe."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT * FROM perp_forward_cycle_diagnostics
                   ORDER BY checked_at DESC LIMIT 1"""
            ).fetchone()
        return dict(row) if row is not None else None

    def _record_cycle(self, stamp: datetime, metrics: dict[str, int]) -> None:
        """Bounded per-UTC-slot reason counts, no guesses about missing data."""
        slot = stamp.replace(
            minute=stamp.minute // 5 * 5, second=0, microsecond=0,
        ).isoformat()
        columns = (
            "discovered_streams", "selected_streams", "short_history",
            "stale_last_candle", "invalid_data",
            "insufficient_causal_labels", "insufficient_training",
            "target_expired", "duplicate_forecasts",
            "issued_forecasts", "settled_forecasts",
            "settled_graded", "settled_no_trade",
        )
        # The split keys default to 0 when a caller hands over a
        # metrics dict built before they existed (the recorded split
        # is then "not measured", matching the pre-change rows).
        values = [metrics[x] for x in columns[:11]]
        values += [int(metrics.get("settled_graded", 0)),
                   int(metrics.get("settled_no_trade", 0))]
        with self.store.connect() as conn:
            conn.execute(
                """INSERT INTO perp_forward_cycle_diagnostics
                   (slot_utc,checked_at,discovered_streams,selected_streams,
                    short_history,stale_last_candle,invalid_data,
                    insufficient_causal_labels,insufficient_training,
                    target_expired,duplicate_forecasts,
                    issued_forecasts,settled_forecasts,
                    settled_graded,settled_no_trade)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (slot_utc) DO UPDATE SET
                     checked_at=excluded.checked_at,
                     discovered_streams=excluded.discovered_streams,
                     selected_streams=excluded.selected_streams,
                     short_history=excluded.short_history,
                     stale_last_candle=excluded.stale_last_candle,
                     invalid_data=excluded.invalid_data,
                     insufficient_causal_labels=excluded.insufficient_causal_labels,
                     insufficient_training=excluded.insufficient_training,
                     target_expired=excluded.target_expired,
                     duplicate_forecasts=excluded.duplicate_forecasts,
                     issued_forecasts=excluded.issued_forecasts,
                     settled_forecasts=excluded.settled_forecasts,
                     settled_graded=excluded.settled_graded,
                     settled_no_trade=excluded.settled_no_trade
                   WHERE perp_forward_cycle_diagnostics.checked_at
                         <= excluded.checked_at""",
                (slot, stamp.isoformat(), *values),
            )

    def learning_lineage_summary(
        self, *, asset: str, horizon_minutes: int,
        now: datetime | None = None,
    ) -> dict:
        """Show whether recent REAL forecasts used a verified historical seed.

        Legacy forecasts have no lineage proof. Never interpret missing rows as
        zero historical training, or training counts as unseen forward wins.
        """
        if horizon_minutes not in HORIZONS or asset not in ASSETS:
            raise ValueError("unsupported asset or horizon")
        self.initialize()
        stamp = utc(now or datetime.now(UTC))
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT f.issued_at, f.venue, l.weights_sha256, l.feature_sha256,
                          l.training_labels, l.historical_training_labels,
                          l.online_training_updates, l.historical_seed_sha256
                   FROM perp_forward_audit AS f
                   LEFT JOIN rival_forward_model_lineage AS l
                     ON l.venue=f.venue AND l.contract=f.contract
                    AND l.quote=f.quote AND l.horizon_minutes=f.horizon_minutes
                    AND l.model_version=f.model_version
                    AND l.reference_opened_at=f.reference_opened_at
                   WHERE f.asset=? AND f.horizon_minutes=?
                     AND f.model_version=? AND f.issued_at>=?
                     AND f.issued_at<=?
                   ORDER BY f.issued_at DESC LIMIT 100""",
                (asset, horizon_minutes, MODEL,
                 (stamp - timedelta(days=7)).isoformat(), stamp.isoformat()),
            ).fetchall()
        proven = [r for r in rows if r["weights_sha256"] is not None]
        # Each exchange's model learns separately, so "the latest" count was
        # whichever venue predicted last and jumped up and down between
        # renders. Report each venue's latest count as a range too.
        per_venue: dict[str, int] = {}
        for r in proven:  # newest first
            if r["online_training_updates"] is not None and r["venue"] not in per_venue:
                per_venue[r["venue"]] = int(r["online_training_updates"])
        latest = rows[0] if rows else None
        latest_proven = latest is not None and latest["weights_sha256"] is not None
        return {
            "asset": asset, "horizon_minutes": horizon_minutes,
            "window": "latest 100 forecasts within 7 days",
            "forecasts": len(rows), "lineage_proven": len(proven),
            "lineage_unknown": len(rows) - len(proven),
            "historically_seeded": sum(bool(r["historical_seed_sha256"]) for r in proven),
            "latest_historical_seed_sha256": latest["historical_seed_sha256"] if latest_proven else None,
            "latest_historical_training_labels": latest["historical_training_labels"] if latest_proven else None,
            "latest_online_training_updates": latest["online_training_updates"] if latest_proven else None,
            "online_training_updates_low": min(per_venue.values()) if per_venue else None,
            "online_training_updates_high": max(per_venue.values()) if per_venue else None,
            "online_training_venues": len(per_venue),
            "latest_training_labels": latest["training_labels"] if latest_proven else None,
            "latest_weights_sha256": latest["weights_sha256"] if latest_proven else None,
            "latest_lineage_verified": latest_proven,
            "forward_accuracy_verified_by_lineage": False,
        }

    def active_learning_evidence(self, *, asset, horizon_minutes, now=None):
        from parlay_bot.storage.read_cache import shared_reads

        wall = datetime.now(UTC)
        if now is not None and abs((utc(now) - wall).total_seconds()) > 10:
            return self._active_learning_evidence_uncached(
                asset=asset, horizon_minutes=horizon_minutes, now=now)
        # Slice 1: a fresh worker-materialized row may serve live reads
        # behind the default-off flag; any miss falls back to the exact
        # shared-cache path below. Historical clocks never reach here,
        # and with the flag off the lookup is never attempted.
        from parlay_bot.storage.materialized_reads import (
            KIND_ACTIVE_LEARNING,
            lookup_if_enabled,
            reads_enabled,
        )

        payload = None
        if reads_enabled():
            payload = lookup_if_enabled(
                self.store, KIND_ACTIVE_LEARNING, asset, horizon_minutes,
                now=wall)
        if payload is not None:
            return payload
        return shared_reads(self.store).read(
            ("active_learning", asset, horizon_minutes), SUMMARY_TTL_SECONDS,
            lambda: self._active_learning_evidence_uncached(
                asset=asset, horizon_minutes=horizon_minutes, now=now))

    def _active_learning_evidence_uncached(self, *, asset, horizon_minutes, now=None):
        """Score current adaptive policies, not training counts or older seeds.

        Each venue's latest issued seed identifies its current policy. Weights
        evolve online, so this does not claim a single frozen weight snapshot
        improved. Multiple exchanges on one aligned target count as one event.
        """
        from parlay_bot.perpetuals.governance import score_paired_forward

        if asset not in ASSETS or horizon_minutes not in HORIZONS:
            raise ValueError("unsupported asset or horizon")
        self.initialize()
        stamp = utc(now or datetime.now(UTC))
        with self.store.connect() as conn:
            rows = conn.execute(
                # Start from this coin's settled forecasts (~10k rows) and
                # look each lineage row up by its primary key. Left to the
                # planner, PostgreSQL misestimated these joins as 1 row and
                # probed the forecast table once per lineage row of EVERY
                # coin (40k probes, 2-5 s). MATERIALIZED fixes the order;
                # the rows joined and the scores are unchanged.
                """WITH fx AS MATERIALIZED (
                    SELECT f.venue,f.contract,f.quote,f.reference_opened_at,
                           f.issued_at,f.target_opened_at,f.model_brier,f.baseline_brier
                    FROM perp_forward_audit f
                    WHERE f.asset=? AND f.horizon_minutes=? AND f.model_version=?
                      AND f.issued_at>=? AND f.issued_at<=? AND f.settled_at<=?
                      AND f.settled_at>f.issued_at AND f.outcome_up IN (0,1)
                      AND f.model_brier BETWEEN 0 AND 1
                      AND f.baseline_brier BETWEEN 0 AND 1
                ), fl AS MATERIALIZED (
                    SELECT fx.venue,fx.contract,fx.quote,fx.target_opened_at,
                           fx.model_brier,fx.baseline_brier,
                           COALESCE(l.historical_seed_sha256,'') AS seed
                    FROM fx JOIN rival_forward_model_lineage l ON l.venue=fx.venue
                      AND l.contract=fx.contract AND l.quote=fx.quote
                      AND l.horizon_minutes=? AND l.model_version=?
                      AND l.reference_opened_at=fx.reference_opened_at
                      AND l.issued_at=fx.issued_at
                ), latest_policy AS MATERIALIZED (
                    SELECT venue,contract,quote,MAX(issued_at) AS issued_at
                    FROM rival_forward_model_lineage
                    WHERE model_version=? AND horizon_minutes=?
                      AND issued_at<=? AND issued_at>=?
                    GROUP BY venue,contract,quote
                ), current_policy AS MATERIALIZED (
                    SELECT l.venue,l.contract,l.quote,
                           COALESCE(l.historical_seed_sha256,'') AS seed
                    FROM rival_forward_model_lineage l
                    JOIN latest_policy p ON p.venue=l.venue
                      AND p.contract=l.contract AND p.quote=l.quote
                      AND p.issued_at=l.issued_at
                    WHERE l.model_version=? AND l.horizon_minutes=?
                ), per_venue AS (
                    SELECT fl.target_opened_at, fl.venue,
                           AVG(fl.model_brier) AS model_brier,
                           AVG(fl.baseline_brier) AS baseline_brier
                    FROM fl JOIN current_policy c ON c.venue=fl.venue
                      AND c.contract=fl.contract AND c.quote=fl.quote
                      AND c.seed=fl.seed
                    GROUP BY fl.target_opened_at, fl.venue
                )
                SELECT target_opened_at, AVG(model_brier) AS model_brier,
                       AVG(baseline_brier) AS baseline_brier,
                       COUNT(*) AS independent_venues
                FROM per_venue
                -- Opposite valid venue outcomes are evidence, not a reason
                -- to drop the whole target and select only agreements.
                -- Weight each venue equally so two contracts on one venue
                -- cannot outweigh another venue's worse predictions.
                GROUP BY target_opened_at
                ORDER BY target_opened_at""",
                (asset, horizon_minutes, MODEL, (stamp-timedelta(days=14)).isoformat(),
                 stamp.isoformat(), stamp.isoformat(),
                 horizon_minutes, MODEL,
                 MODEL, horizon_minutes, stamp.isoformat(), (stamp-timedelta(days=14)).isoformat(),
                 MODEL, horizon_minutes),
            ).fetchall()
        aligned = [r for r in rows if
                   int(datetime.fromisoformat(r["target_opened_at"]).timestamp()) %
                   (60*horizon_minutes) == 0]
        base = score_paired_forward([(r["target_opened_at"], r["model_brier"],
                                      r["baseline_brier"]) for r in aligned])
        coin = score_paired_forward([(r["target_opened_at"], r["model_brier"], .25)
                                     for r in aligned])
        qualified = base.status == coin.status == "qualified_shadow"
        return {"status": "supported" if qualified else
                "insufficient" if "insufficient" in (base.status, coin.status) else "not_improving",
                "targets": base.targets, "days": base.days, "brier": base.model_brier,
                "baseline_brier": base.baseline_brier, "coin_flip_brier": .25,
                "base_rate_gain": base.paired_gain, "coin_flip_gain": coin.paired_gain,
                "reason": base.reason if base.status != "qualified_shadow" else coin.reason,
                "scope": "current adaptive policies; 14 days; aligned target groups",
                "frozen_weights_improvement_proven": False}

    def _settle_rows(self, now: datetime, pending) -> tuple[int, int, int]:
        """Apply settlement updates; return (resolved, graded, no_trade).

        The split is counted from the updates that actually landed
        (rowcount 1), so graded + no_trade == resolved by construction.
        """
        updates: list[tuple[str, tuple, bool]] = []
        # Parallel to updates: the live-stream grade for graded rows,
        # None for no-trade rows (they settle without a comparable grade).
        graded_meta: list[tuple[str, int, float] | None] = []
        for pred in pending:
            try:
                observed = utc(datetime.fromisoformat(
                    str(pred["outcome_observed_at"])
                ))
                issued = utc(datetime.fromisoformat(str(pred["issued_at"])))
                close = utc(datetime.fromisoformat(
                    str(pred["outcome_closed_at"])
                ))
                if observed <= issued or observed > now or close >= now or issued >= close:
                    continue
                value = float(pred["outcome_close"])
                previous = float(pred["reference_close"])
                if not math.isfinite(value) or value <= 0:
                    continue
                # UP is a strict price increase. A flat close settles as
                # NOT UP instead of staying pending forever: leaving a
                # known completed target unresolved corrupts the issued
                # versus resolved accounting, and training labels ties
                # the same way so train and serve stay consistent.
                p = float(pred["probability_up"])
                b = float(pred["baseline_up"])
                if no_trade_outcome(pred):
                    # No trade happened in the target candle, so its "close"
                    # is just the previous price repeated (dYdX does this on
                    # thin markets). Grade it as settled but not comparable
                    # instead of counting a fake NOT-UP result.
                    updates.append((_NO_TRADE_SETTLE_SQL, (
                        now.isoformat(), value, pred["venue"], pred["contract"],
                        pred["quote"], pred["horizon_minutes"],
                        pred["model_version"], pred["reference_opened_at"]), True))
                    graded_meta.append(None)
                    continue
                label = int(value > previous)
                updates.append((_GRADED_SETTLE_SQL, (
                    now.isoformat(), label, value, (p - label) ** 2,
                    (b - label) ** 2, pred["venue"], pred["contract"],
                    pred["quote"], pred["horizon_minutes"],
                    pred["model_version"], pred["reference_opened_at"]), False))
                # Live stream relay: remember the grade for this update
                # so the landing loop can emit it if — and only if —
                # the update actually lands (rowcount 1).
                graded_meta.append((
                    (f"{pred['venue']}|{pred['contract']}|{pred['quote']}|"
                     f"{pred['horizon_minutes']}|{pred['reference_opened_at']}"),
                    label, (p - label) ** 2))
            except (ValueError, TypeError, ArithmeticError):
                _LOG.warning("Prospective settlement skipped corrupt market row")
        # All grades on one connection (they each took their own, about 100
        # connections a cycle); each update is still guarded by settled_at.
        resolved = graded = no_trade = 0
        if updates:
            with self.store.connect() as conn:
                for (sql, params, is_no_trade), meta in zip(
                        updates, graded_meta):
                    landed = int(conn.execute(sql, params).rowcount == 1)
                    resolved += landed
                    if is_no_trade:
                        no_trade += landed
                    else:
                        graded += landed
                        if landed and meta is not None:
                            # Emit-only (LIVE-RELAY-SPEC.md): the grade
                            # has landed; patch the streamed call by id.
                            live_stream.note_settled(at=now)
                            live_stream.emit(
                                "call_graded", call_id=meta[0],
                                outcome_up=meta[1],
                                brier=round(meta[2], 6),
                                settled_at=now.isoformat())
        return resolved, graded, no_trade

    def _settle(self, now: datetime) -> int:
        # No-trade label withdrawal lives on the settlement path only: a
        # display read must never mutate the settlement table (out-the-gate
        # display boundary). It runs here, every cycle, before new rows settle.
        self._withdraw_no_trade_labels(now)
        # Recover the OLDEST genuinely settleable outcomes first. The old
        # DESC/LIMIT queue could repeatedly skip valid old forecasts after
        # downtime. Missing target candles and retrospectively imported
        # outcomes must not occupy scarce settlement slots.
        with self.store.connect() as conn:
            pending = conn.execute(
                """SELECT f.venue,f.contract,f.quote,f.asset,f.horizon_minutes,
                          f.model_version,f.reference_opened_at,
                          f.reference_close,f.issued_at,f.target_opened_at,
                          f.probability_up,f.baseline_up,
                          c.close_price AS outcome_close,
                          c.first_observed_at AS outcome_observed_at,
                          c.closed_at AS outcome_closed_at,
                          c.trades AS outcome_trades
                   FROM perp_forward_audit AS f
                   JOIN perp_market_candles AS c
                     ON c.venue=f.venue AND c.contract=f.contract
                    AND c.quote=f.quote AND c.interval_minutes=5
                    AND c.opened_at=f.target_opened_at
                   WHERE f.settled_at IS NULL
                     AND f.target_opened_at<?
                     AND f.target_opened_at>=?
                     AND c.first_observed_at>f.issued_at
                     AND c.first_observed_at<=?
                     AND c.closed_at<?
                   ORDER BY f.target_opened_at ASC,f.venue,f.contract,
                            f.horizon_minutes
                   LIMIT ?""",
                (
                    (now - timedelta(minutes=5)).isoformat(),
                    (now - timedelta(days=2)).isoformat(),
                    now.isoformat(), now.isoformat(),
                    MAX_PENDING_SETTLEMENTS,
                ),
            ).fetchall()
        resolved, graded, no_trade = self._settle_rows(now, pending)
        self._last_settle_split = (graded, no_trade)
        return resolved

    def reconcile_stale_settlements(
        self, now: datetime, *, limit: int = 200,
    ) -> int:
        """Settle forecasts stranded beyond the normal two-day scan.

        An exchange outage or a late historical recovery can leave a
        valid outcome candle available only after the target aged past
        the fast scan's window. This bounded pass revisits those rows,
        oldest first, under the SAME prospective guards as the fast scan:
        the outcome candle must have been first observed after issuance,
        so retrospectively imported outcomes never rewrite the audit as
        information available earlier. Settlement time is the actual
        reconciliation time, never backdated.
        """
        if limit < 1:
            raise ValueError("reconciliation limit must be positive")
        # Same settlement-path-only rule as _settle: the no-trade label
        # withdrawal never runs on a display read.
        self._withdraw_no_trade_labels(now)
        with self.store.connect() as conn:
            pending = conn.execute(
                """SELECT f.venue,f.contract,f.quote,f.asset,f.horizon_minutes,
                          f.model_version,f.reference_opened_at,
                          f.reference_close,f.issued_at,f.target_opened_at,
                          f.probability_up,f.baseline_up,
                          c.close_price AS outcome_close,
                          c.first_observed_at AS outcome_observed_at,
                          c.closed_at AS outcome_closed_at,
                          c.trades AS outcome_trades
                   FROM perp_forward_audit AS f
                   JOIN perp_market_candles AS c
                     ON c.venue=f.venue AND c.contract=f.contract
                    AND c.quote=f.quote AND c.interval_minutes=5
                    AND c.opened_at=f.target_opened_at
                   WHERE f.settled_at IS NULL
                     AND f.target_opened_at<?
                     AND f.target_opened_at<?
                     AND c.first_observed_at>f.issued_at
                     AND c.first_observed_at<=?
                     AND c.closed_at<?
                   ORDER BY f.target_opened_at ASC,f.venue,f.contract,
                            f.horizon_minutes
                   LIMIT ?""",
                (
                    (now - timedelta(minutes=5)).isoformat(),
                    (now - timedelta(days=2)).isoformat(),
                    now.isoformat(), now.isoformat(), limit,
                ),
            ).fetchall()
        resolved, _graded, _no_trade = self._settle_rows(now, pending)
        return resolved

    def _mark(self) -> tuple[float, float, int]:
        clock = getattr(self, "_db_clock", None)
        return (time.perf_counter(), clock.seconds if clock is not None else 0.0,
                clock.checkouts if clock is not None else 0)

    def _lap(self, phase: str, mark: tuple[float, float, int]) -> None:
        """Add wall time since ``mark`` to a phase, and the PostgreSQL share of it."""
        started, db_started, checkouts_started = mark
        self.last_timing[phase] += time.perf_counter() - started
        clock = getattr(self, "_db_clock", None)
        if clock is not None:
            self.last_db_timing[phase] += clock.seconds - db_started
            self.last_checkouts[phase] += clock.checkouts - checkouts_started

    def run_once(self, *, now: datetime | None = None) -> tuple[int, int]:
        """One forecast cycle, with its PostgreSQL time measured per phase."""
        with database_clock() as clock:
            self._db_clock = clock
            try:
                return self._run_once(now=now)
            finally:
                self._db_clock = None

    def _run_once(self, *, now: datetime | None = None) -> tuple[int, int]:
        stamp = utc(now or datetime.now(UTC))
        if stamp > datetime.now(UTC) + timedelta(seconds=5):
            raise ValueError("prospective forecast time cannot be in the future")
        self.initialize()
        # Optional research migrations must never prevent incumbent forecasts
        # from running. Retry at the next background cycle after DB recovery.
        path_ready = bool(getattr(self.market, "_path_schema_ready", False))
        if not path_ready:
            try:
                ProspectivePathLedger(self.store).initialize()
                self.market._path_schema_ready = True
                path_ready = True
            except Exception:  # noqa: BLE001 - optional schema must fail open for incumbent
                _LOG.exception("RivaL optional path research schema unavailable")
        issued = 0
        # Seconds per phase for this cycle, logged once at the end so a slow
        # cycle names its own bottleneck (forecasts expire when it runs long).
        timing = {k: 0.0 for k in ("select", "read", "pooled", "fit", "challengers",
                                   "boosters", "write", "cross", "settle")}
        self.last_timing = timing
        self.last_db_timing = dict.fromkeys(timing, 0.0)
        self.last_checkouts = dict.fromkeys(timing, 0)
        mark = self._mark()
        metrics = {
            "discovered_streams": 0, "selected_streams": 0,
            "short_history": 0, "stale_last_candle": 0,
            "invalid_data": 0, "insufficient_causal_labels": 0,
            "insufficient_training": 0, "target_expired": 0,
            "duplicate_forecasts": 0, "issued_forecasts": 0,
            "settled_forecasts": 0, "settled_graded": 0, "settled_no_trade": 0,
            "regime_issued": 0, "regime_abstained": 0,
            "wild_issued": 0, "wild_abstained": 0,
            "regime2_issued": 0, "regime2_abstained": 0, "regime2_unavailable": 0,
            "regime_live_issued": 0, "regime_live_abstained": 0,
            "regime_live_unavailable": 0,
            "regime_live_fast_issued": 0, "regime_live_fast_abstained": 0,
            "regime_live_fast_unavailable": 0,
            "lab_issued": 0,
        }
        # Reuse the same bounded, freshness-checked stream selection as
        # existing offline evaluation, without external HTTP requests.
        eligible = ShadowLearningMonitor(self.store)._eligible_streams(
            now=stamp, limit=40,
        )
        metrics["discovered_streams"] = len(eligible)
        # Always inspect each available asset every five-minute cycle.
        # Fairly rotate its venues without exhausting the research budget.
        selection = select_live_streams(
            eligible, slot=int(stamp.timestamp() // 300),
        )
        metrics["selected_streams"] = len(selection)
        # Pooled multi-year challenger: needs each venue's BTC stream for its
        # BTC-lead inputs. Read each venue's BTC candles at most once.
        pooled_set = self._pooled_models()
        archive_set = self._archive_models()
        factory_set = self._factory_models()
        # Factory timing settlement runs once per cycle, before any new
        # issuance: replay the DC leg series over each due stream's
        # persisted candles and grade the forecast exactly once. Cheap
        # and bounded (at most 500 due rows, one 1000-bar replay per
        # due stream); a failure here never blocks the cycle.
        if ISSUE_FACTORY_TIMING_CHALLENGERS:
            try:
                timing_ledger = self._factory_timing_ledger()
                if timing_ledger is not None:
                    timing_ledger.settle_due(
                        lambda v, c, q, as_of: persisted_candles(
                            self.market.recent_candles(
                                venue=v, contract=c, quote=q,
                                interval_minutes=5, count=1000, as_of=as_of)),
                        now=stamp)
            except Exception:  # noqa: BLE001 - optional challenger only
                _LOG.exception("RivaL factory timing settlement unavailable")
        gbm_set = self._gbm_models()
        regime2_set = self._regime2_models()
        volcal_set = self._volcal_models()
        xmarket_set = self._xmarket_models() if ISSUE_XMARKET_V1_CHALLENGERS else None
        xmarket_inputs = XmarketInputs(self.store)
        try:
            xmarket_inputs.note_venues(eligible, now=stamp)
        except Exception:  # noqa: BLE001 - source census never affects incumbent issuance
            _LOG.warning("XMarket live venue census unavailable", exc_info=True)
        xmarket_samples = {}
        xmarket_candles = {}
        xmarket_streams = {(v, asset_for_contract(c)): (c, q) for v, c, q in eligible}
        btc_streams = {v: (c, q) for v, c, q in eligible if asset_for_contract(c) == "BTC"}
        btc_cache: dict[str, list] = {}
        # Factory contract dispatch: which feature contracts have an
        # enrolled artifact per asset this cycle (read once per asset).
        factory_digest_cache: dict[str, set[str]] = {}
        # Order-flow challenger inputs: one causal snapshot per asset per cycle.
        # v2 adds OKX/Coinbase flow and spot basis; both are graded side by side.
        # Retired Nov 5, 2026 (ISSUE_FLOW_CHALLENGERS): their stored forecasts
        # and weights stay; nothing new is issued or learned.
        flows = ((FlowChallenger(self.store), FlowChallengerV2(self.store))
                 if ISSUE_FLOW_CHALLENGERS else ())
        # flow_v3 issues beside v1/v2 on its own flag and its own tables;
        # v1/v2 code, rows, and weights are untouched. Binance bundles are
        # read live at issuance (in-memory only, never assumed persisted).
        if ISSUE_FLOW_V3_CHALLENGERS:
            flows = (*flows, FlowChallengerV3(
                self.store,
                binance_context=getattr(self.market, "binance_context", None),
            ))
        # liq_v1 issues beside flow_v3 on its own flag and its own tables;
        # flow_v3 code, rows, and weights are untouched. Binance bundles are
        # read live at issuance (in-memory only, never assumed persisted).
        if ISSUE_LIQ_V1_CHALLENGERS:
            flows = (*flows, LiquidityChallengerV1(
                self.store,
                binance_context=getattr(self.market, "binance_context", None),
            ))
        flow_inputs: dict = {}
        cycle_assets = {a for _, c, _ in selection if (a := asset_for_contract(c)) is not None}
        for flow in flows:
            try:
                flow_inputs[flow.family] = flow.asset_inputs(stamp, cycle_assets)
            except Exception:  # noqa: BLE001 - optional challenger never blocks forecasts
                _LOG.exception("RivaL %s challenger inputs unavailable", flow.family)
        # Calibrated incumbent: refit (causally, from already-graded outcomes)
        # at most every 30 minutes; kept on the monitor across cycles.
        calib = self.__dict__.setdefault("_calibrated", CalibratedIncumbent(self.store))
        if CALIBRATED_REFIT_IN_BACKGROUND:
            calib.refit_in_background(stamp, cycle_assets)
        else:
            try:
                calib.refit(stamp, cycle_assets)
            except Exception:  # noqa: BLE001 - optional challenger never blocks forecasts
                _LOG.exception("RivaL calibrated challenger fit unavailable")
        self._lap("select", mark)
        # Per-stream window inputs from the previous cycle (process memory
        # only; rebuilt from candles after a restart). Bounded to the
        # streams that can be selected, so rotated-out streams are dropped.
        window_memos = getattr(self.market, "_window_feature_memos", None)
        if window_memos is None:
            window_memos = {}
            self.market._window_feature_memos = window_memos
        while len(window_memos) > MAX_STREAMS_PER_CYCLE * 2:
            window_memos.pop(next(iter(window_memos)))
        path_memos = getattr(self.market, "_path_sample_memos", None)
        if path_memos is None:
            path_memos = {}
            self.market._path_sample_memos = path_memos
        while len(path_memos) > MAX_STREAMS_PER_CYCLE * 4:
            path_memos.pop(next(iter(path_memos)))
        # Early-stopped test models, read once for the whole cycle (it was
        # three statements per stream and horizon). Unavailable means each
        # issue() falls back to its own fail-open lookup.
        try:
            stop_map = early_stop.stops_by_stream(self.store)
        except Exception:  # noqa: BLE001 - optional governance read
            _LOG.warning("RivaL early-stop table unavailable this cycle", exc_info=True)
            stop_map = None
        # Streams whose main-model forecast was stored this cycle, for the
        # cross-exchange test models issued after the loop.
        cross_pending: list[dict] = []
        for venue, contract, quote in selection:
            try:
                mark = self._mark()
                rows = self.market.recent_candles(
                    venue=venue, contract=contract, quote=quote,
                    interval_minutes=5, count=1000, as_of=stamp,
                )
                self._lap("read", mark)
                if len(rows) < 65:
                    metrics["short_history"] += 1
                    continue
                candles = persisted_candles(rows)
                last = candles[-1]
                if not timedelta(0) <= stamp - utc(last.observed_at) <= timedelta(
                    minutes=10
                ) or last.trades == 0:
                    # A candle with no trades repeats the previous price; a
                    # forecast "from" it would start from a stale price.
                    metrics["stale_last_candle"] += 1
                    continue
                features = _features(candles)
                pooled_vector = None
                mark = self._mark()
                if pooled_set is not None and any(pooled_set.serving(h) for h in HORIZONS):
                    try:
                        coin = asset_for_contract(contract)
                        btc_rows = None
                        source = btc_streams.get(venue)
                        if coin != "BTC" and source is not None:
                            if venue not in btc_cache:
                                btc_cache[venue] = persisted_candles(self.market.recent_candles(
                                    venue=venue, contract=source[0], quote=source[1],
                                    interval_minutes=5, count=30, as_of=stamp,
                                ))
                            btc_rows = btc_cache[venue]
                        if coin is not None:
                            context = getattr(self.market, "binance_context", None)
                            bundle = context.bundle(coin) if context else None
                            # Per horizon: each active model gets the inputs
                            # its own version was trained on; without live
                            # Binance context the price-only model serves.
                            # Every training lineage gets its own call.
                            pooled_vector = {
                                h: [(doc, model_vector(
                                    doc, candles, asset=coin, btc_candles=btc_rows,
                                    context=bundle))
                                    for doc in pooled_set.serving(
                                        h, context=bundle is not None)]
                                for h in HORIZONS
                            }
                    except Exception:  # noqa: BLE001 - optional challenger only
                        _LOG.exception("RivaL pooled model inputs unavailable")
                self._lap("pooled", mark)
                # Archive-serving model (Phase 2, spec §2.8) and GBM
                # challenger (autonomous loop Phase 2, spec §3.4): one
                # 32-feature vector per stream, shared by both families'
                # three horizons (the artifact differs per horizon; the
                # features do not). The Binance bundle is in-memory only;
                # without it the premium / funding / tape groups flag 0 and
                # the artifact still issues from its candle groups (Track C
                # context-absent gate). Fewer than 420 contiguous bars means
                # no vector that cycle. Each family issues under its own
                # kill switch below.
                archive_vector = None
                factory_vectors = None
                if ((ISSUE_ARCHIVE_V1_CHALLENGERS or ISSUE_GBM_V1_CHALLENGERS
                        or ISSUE_REGIME_V2_CHALLENGERS)
                        and (archive_set is not None or gbm_set is not None
                             or regime2_set is not None)):
                    mark = self._mark()
                    try:
                        coin = asset_for_contract(contract)
                        btc_rows = None
                        if coin is not None and coin != "BTC":
                            source = btc_streams.get(venue)
                            if source is not None:
                                if venue not in btc_cache:
                                    btc_cache[venue] = persisted_candles(
                                        self.market.recent_candles(
                                            venue=venue, contract=source[0],
                                            quote=source[1],
                                            interval_minutes=5, count=30,
                                            as_of=stamp,
                                        ))
                                btc_rows = btc_cache[venue]
                        context = getattr(self.market, "binance_context", None)
                        bundle = (context.bundle(coin)
                                  if context is not None and coin is not None
                                  else None)
                        archive_vector = archive_live_vector(
                            candles, asset=coin, btc_candles=btc_rows,
                            context=bundle,
                        ) if coin is not None else None
                        # Factory families serve per-contract: build the
                        # wider contracts' live vectors only for digests
                        # with an enrolled artifact for this asset, keyed
                        # by feature digest for factory_calls' dispatch.
                        # The v1 entry is the archive vector itself, so
                        # the v1 factory path is byte-identical to before.
                        if archive_vector is not None and factory_set is not None:
                            try:
                                factory_vectors = {
                                    ARCHIVE_V1_DIGEST: archive_vector}
                                needed = factory_digest_cache.get(coin)
                                if needed is None:
                                    needed = factory_set.active_digests(
                                        coin, now=stamp)
                                    factory_digest_cache[coin] = needed
                                extra = needed - {ARCHIVE_V1_DIGEST}
                                if extra:
                                    factory_vectors.update(
                                        build_contract_vectors(
                                            candles, asset=coin,
                                            btc_candles=btc_rows,
                                            context=bundle, digests=extra))
                            except Exception:  # noqa: BLE001 - v1 serving continues
                                _LOG.exception(
                                    "RivaL factory contract vectors unavailable")
                                factory_vectors = None
                    except Exception:  # noqa: BLE001 - optional challenger only
                        _LOG.exception("RivaL archive model inputs unavailable")
                    self._lap("challengers", mark)
                # VolCal shadow calls need only this stream's own candles
                # (no BTC rows, no Binance context). Fewer than 300
                # contiguous bars means no vector that cycle. Each family
                # issues under its own kill switch below.
                volcal_vector = None
                if ISSUE_VOLCAL_V1_CHALLENGERS and volcal_set is not None:
                    mark = self._mark()
                    try:
                        coin = asset_for_contract(contract)
                        volcal_vector = volcal_live_vector(
                            candles, asset=coin,
                        ) if coin is not None else None
                    except Exception:  # noqa: BLE001 - optional challenger only
                        _LOG.exception("RivaL volcal model inputs unavailable")
                    self._lap("challengers", mark)
                # Shared by this stream's three horizons AND carried to the
                # next cycle: only the newest window is computed again.
                stream_key = (venue, contract, quote)
                window_inputs = WindowFeatureMemo(window_memos.pop(stream_key, None))
                for horizon in HORIZONS:
                    mark = self._mark()
                    samples = live_examples(candles, horizon_minutes=horizon,
                                            feature_cache=window_inputs)
                    if len(samples) < MIN_PREVIOUS_EVALUATED + 20:
                        metrics["insufficient_causal_labels"] += 1
                        # Feature work for a skipped horizon is still cycle time.
                        self._lap("fit", mark)
                        continue
                    tested = self.market.live_model_checkpoints.fit(samples, as_of=stamp)
                    self._lap("fit", mark)
                    mark = self._mark()
                    # Regime live-learning families (spec
                    # rival-regime-live-learning-spec-20261108, D2-D4):
                    # each family fits the same samples the incumbent
                    # just fitted, filtered to trending labels only, warm
                    # started once from the incumbent's weights. The fit
                    # runs in the fit phase, before the incumbent's
                    # issuance threshold: the families learn from every
                    # trending label, whether or not the incumbent issues
                    # this cycle. A learner-fit failure never blocks the
                    # incumbent or the other family: issuance below is the
                    # single counting point (a failed fit surfaces there
                    # as unavailable when the gate passes).
                    live_results: dict = {}
                    try:
                        live_samples = regime_live_model.trending_samples(candles, samples)
                    except Exception:  # noqa: BLE001 - a filter failure fits nothing
                        _LOG.exception("RivaL regime live filter unavailable")
                        live_samples = ()
                    for live_family, live_flag in (
                        (regime_live_model.BASE_FAMILY, ISSUE_REGIME_LIVE_V1_CHALLENGERS),
                        (regime_live_model.FAST_FAMILY, ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS),
                    ):
                        if not live_flag:
                            continue
                        try:
                            live_checkpoints = self._regime_live_checkpoints()
                            if live_checkpoints is None:
                                raise RuntimeError("regime live checkpoints unavailable")
                            warm_start = {
                                "weights": tuple(tested.final_weights),
                                "source": "live_model_checkpoints",
                                "source_weights_sha256": hashlib.sha256(json.dumps(
                                    tested.final_weights, separators=(",", ":"),
                                    allow_nan=False,
                                ).encode()).hexdigest(),
                                "copied_at": stamp.isoformat(),
                            }
                            live_results[live_family] = live_checkpoints[live_family].fit(
                                live_samples, as_of=stamp, warm_start=warm_start,
                            )
                        except Exception:  # noqa: BLE001 - a learner failure never blocks the incumbent
                            # No metric here: issuance below is the single
                            # counting point (a failed fit surfaces there
                            # as unavailable when the gate passes).
                            _LOG.exception("RivaL %s live fit unavailable", live_family)
                    # Historical challengers are *shadow research* until a
                    # separate, model-SHA-specific prospective + quote/cost
                    # promotion gate authorizes serving. In particular,
                    # choose()'s shorter research screen must never replace
                    # the incumbent in the authoritative perp_forward_audit
                    # stream that drives fusion and user-facing signals.
                    # Still issue/settle immutable challenger shadow rows.
                    historical_shadows = []
                    self.market.historical_challengers.choose(
                        samples, features, last, horizon=horizon, now=stamp,
                        incumbent=tested, wall_clock=now is None,
                        shadow_candidates=historical_shadows,
                    )
                    self._lap("challengers", mark)
                    if tested.evaluated < MIN_PREVIOUS_EVALUATED:
                        metrics["insufficient_training"] += 1
                        continue
                    usable = [
                        sample for sample in samples
                        if utc(sample.label_known_at) <= stamp
                    ]
                    positive = sum(x.label_up for x in usable)
                    baseline = (positive + 5) / (len(usable) + 10)
                    probability = _probability(tested.final_weights, features)
                    asset = asset_for_contract(contract)
                    if asset is None:
                        continue
                    target_open = utc(last.opened_at) + timedelta(minutes=horizon)
                    # Training can take time. Stamp actual issuance AFTER
                    # fitting, not the timestamp captured at cycle start.
                    # Retain explicit fixture clocks only for deterministic
                    # historical tests; the production path passes no 'now'.
                    issued_at = stamp if now is not None else datetime.now(UTC)
                    if issued_at >= target_open + timedelta(
                        minutes=5, milliseconds=-1,
                    ):
                        metrics["target_expired"] += 1
                        continue
                    # Fetch immutable historical artifacts OUTSIDE the forecast
                    # transaction. A blocked Drive/database read must never
                    # roll back the existing incumbent. Missing source-exact
                    # artifacts simply mean no boosted shadow prediction.
                    boosters = ()
                    mark = self._mark()
                    try:
                        boosters = self.market.historical_challengers.registry.compatible_boosters(
                            venue=venue, contract=contract, quote=quote,
                            horizon=horizon, now=issued_at,
                        )
                    except Exception:  # noqa: BLE001 - optional research inputs
                        _LOG.exception("RivaL boosted artifact lookup unavailable")
                    self._lap("boosters", mark)
                    # Archive shadow calls are CPU work on inputs already
                    # fixed at issuance: compute before the transaction
                    # opens, like boosters. Empty when no artifact is
                    # imported, the vector is unavailable, or every feature
                    # group flagged 0 for this stream. Each family issues
                    # under its own kill switch; the vector is shared.
                    archive_items = ()
                    if archive_vector is not None and ISSUE_ARCHIVE_V1_CHALLENGERS:
                        archive_items = archive_calls(
                            archive_set, asset=asset, horizon=horizon,
                            vector=archive_vector, now=stamp,
                        )
                    # Factory families (FACTORY-SPEC step 6): enrolled
                    # registry artifacts issue beside the ordinary
                    # families, each under its own kill switch.
                    factory_items = ()
                    if archive_vector is not None:
                        factory_items = factory_calls_all(
                            factory_set, asset=asset, horizon=horizon,
                            vector=(factory_vectors
                                    if factory_vectors is not None
                                    else archive_vector),
                            now=stamp,
                        )
                    # Factory leg-timing families (M9): prospective
                    # timing forecasts go to their own ledger, never
                    # into the challenger tuple above (that ledger
                    # grades direction). One forecast per stream per
                    # 15-minute window: issue only when the anchor bar
                    # -- the last closed 5-minute bar -- closes on a
                    # 15-minute boundary; the ledger's primary key is
                    # the backstop against duplicate windows.
                    if (ISSUE_FACTORY_TIMING_CHALLENGERS
                            and archive_vector is not None
                            and horizon == TIMING_HORIZON_MINUTES
                            and asset in TIMING_ASSETS):
                        try:
                            anchor = utc(last.opened_at) + timedelta(
                                minutes=5)
                            if (anchor.minute % 15 == 0 and anchor.second == 0
                                    and anchor.microsecond == 0):
                                timing_items = factory_timing_calls_all(
                                    factory_set, asset=asset, horizon=horizon,
                                    vector=(factory_vectors
                                            if factory_vectors is not None
                                            else archive_vector),
                                    now=stamp,
                                )
                                if timing_items:
                                    timing_ledger = (
                                        self._factory_timing_ledger())
                                    if timing_ledger is not None:
                                        timing_ledger.record_calls(
                                            timing_items, venue=venue,
                                            contract=contract, quote=quote,
                                            asset=asset, horizon=horizon,
                                            anchor_at=anchor,
                                            issued_at=issued_at,
                                            leg_state=leg_state_at(
                                                [c.close_price
                                                 for c in candles]))
                        except Exception:  # noqa: BLE001 - optional challenger only
                            _LOG.exception(
                                "RivaL factory timing issuance unavailable")
                    gbm_items = ()
                    if archive_vector is not None and ISSUE_GBM_V1_CHALLENGERS:
                        gbm_items = gbm_calls(
                            gbm_set, asset=asset, horizon=horizon,
                            vector=archive_vector, now=stamp,
                        )
                    volcal_items = ()
                    if volcal_vector is not None and ISSUE_VOLCAL_V1_CHALLENGERS:
                        volcal_items = volcal_calls(
                            volcal_set, asset=asset, horizon=horizon,
                            vector=volcal_vector, now=stamp,
                        )
                    xmarket_items = ()
                    if ISSUE_XMARKET_V1_CHALLENGERS and xmarket_set is not None:
                        try:
                            doc = xmarket_set.active(asset, horizon, now=stamp)
                            if doc is not None:
                                from parlay_bot.perpetuals.pooled_features import bar_close
                                if asset not in xmarket_samples:
                                    xmarket_samples[asset] = xmarket_inputs.recent(
                                        asset, at=bar_close(candles[-1]), now=stamp)
                                required = tuple(doc["dispersion_venues"])
                                venue_rows = {}
                                for other in required:
                                    source = xmarket_streams.get((other, asset))
                                    if source is not None:
                                        key = (other, asset)
                                        if key not in xmarket_candles:
                                            xmarket_candles[key] = persisted_candles(self.market.recent_candles(
                                                venue=other, contract=source[0], quote=source[1],
                                                interval_minutes=5, count=40, as_of=stamp))
                                        venue_rows[other] = xmarket_candles[key]
                                vector = xmarket_live_vector(candles, asset=asset,
                                    samples=xmarket_samples[asset], venue_candles=venue_rows,
                                    venues=required, now=stamp, pm_fidelity=doc["pm_fidelity_minutes"])
                                xmarket_items = xmarket_calls(xmarket_set, asset=asset,
                                    horizon=horizon, vector=vector, now=stamp)
                        except Exception:  # noqa: BLE001 - optional shadow family only
                            _LOG.warning("XMarket shadow inputs unavailable", exc_info=True)
                    mark = self._mark()
                    # Store regime and model fingerprints BEFORE the target
                    # closes, in the same DB transaction as the forecast.
                    # Existing predictions are never retro-tagged using
                    # future outcomes or rewritten during retraining.
                    regime = issue_regime(features)
                    features_json = json.dumps(
                        features, separators=(",", ":"), allow_nan=False,
                    )
                    feature_hash = hashlib.sha256(
                        features_json.encode()).hexdigest()
                    weight_hash = hashlib.sha256(json.dumps(
                        tested.final_weights, separators=(",", ":"),
                        allow_nan=False,
                    ).encode()).hexdigest()
                    # regime_v1: the incumbent's own call as a shadow
                    # forecast, only when the last 20 closed bars are
                    # trending (spec rival-regime-gated-spec-20261107,
                    # D1/D3). The gate never raises and never blocks the
                    # incumbent: a failure here is an abstention, counted
                    # in the cycle metrics, not a stored row.
                    regime_items = ()
                    if ISSUE_REGIME_V1_CHALLENGERS:
                        try:
                            regime_items = regime_calls(
                                candles=candles, probability=probability,
                                training_rows=tested.evaluated,
                                model_sha256=weight_hash,
                            )
                        except Exception:  # noqa: BLE001 - a gate failure abstains
                            _LOG.exception("RivaL regime gate unavailable")
                            regime_items = ()
                        if regime_items:
                            metrics["regime_issued"] += 1
                        else:
                            metrics["regime_abstained"] += 1
                    # regime_wild_v1: the incumbent's own call as a shadow
                    # forecast, only when the issuance stamp says wild
                    # (audit Step 5, 2026-11-10). The stamp is the
                    # already-computed `regime` above -- no new volatility
                    # measure, no re-derivation. A failure here is an
                    # abstention, counted in the cycle metrics, not a
                    # stored row -- and never blocks the incumbent.
                    wild_items = ()
                    if ISSUE_REGIME_WILD_V1_CHALLENGERS:
                        try:
                            wild_items = wild_calls(
                                regime=regime, probability=probability,
                                training_rows=tested.evaluated,
                                model_sha256=weight_hash,
                            )
                        except Exception:  # noqa: BLE001 - a gate failure abstains
                            _LOG.exception("RivaL wild gate unavailable")
                            wild_items = ()
                        if wild_items:
                            metrics["wild_issued"] += 1
                        else:
                            metrics["wild_abstained"] += 1
                    # regime_v2: the trending-subset trained logistic as a
                    # shadow forecast, only when the gate passes AND a
                    # pinned artifact is imported (spec
                    # rival-regime-v2-spec-20261108, D3/D6/D8). Gate
                    # fails and artifact/vector missing are counted
                    # separately: a missing artifact must never read as
                    # "market not trending". A failure here is an
                    # abstention, counted in the cycle metrics, not a
                    # stored row -- and never blocks the incumbent.
                    regime2_items = ()
                    if ISSUE_REGIME_V2_CHALLENGERS:
                        try:
                            regime2_items = regime2_calls(
                                regime2_set, asset=asset, horizon=horizon,
                                vector=archive_vector, candles=candles,
                                now=stamp,
                            )
                        except Exception:  # noqa: BLE001 - a call failure abstains
                            _LOG.exception("RivaL regime_v2 call unavailable")
                            regime2_items = ()
                        if regime2_items:
                            metrics["regime2_issued"] += 1
                        elif not trending_gate(candles):
                            metrics["regime2_abstained"] += 1
                        else:
                            metrics["regime2_unavailable"] += 1
                    # Regime live-learning families: each family's own
                    # learner's call as a shadow forecast, only when the
                    # gate passes (spec
                    # rival-regime-live-learning-spec-20261108, D1/D11).
                    # A family whose learner has no fitted weights yet
                    # (no trending labels seen) is unavailable, not an
                    # abstention: the gate passed, the model was not
                    # ready. A failure here is an abstention, counted in
                    # the cycle metrics, not a stored row -- and never
                    # blocks the incumbent.
                    live_items: dict = {}
                    for live_family, live_flag in (
                        (regime_live_model.BASE_FAMILY, ISSUE_REGIME_LIVE_V1_CHALLENGERS),
                        (regime_live_model.FAST_FAMILY, ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS),
                    ):
                        live_items[live_family] = ()
                        if not live_flag:
                            continue
                        prefix = regime_live_model.metric_prefix(live_family)
                        try:
                            result = live_results.get(live_family)
                            if result is not None and len(result.final_weights) == 11:
                                live_items[live_family] = regime_live_model.regime_live_calls(
                                    family=live_family, candles=candles,
                                    probability=_probability(result.final_weights, features),
                                    training_rows=result.updates,
                                    model_sha256=hashlib.sha256(json.dumps(
                                        result.final_weights, separators=(",", ":"),
                                        allow_nan=False,
                                    ).encode()).hexdigest(),
                                )
                        except Exception:  # noqa: BLE001 - a call failure abstains
                            _LOG.exception("RivaL %s live call unavailable", live_family)
                            live_items[live_family] = ()
                        if live_items[live_family]:
                            metrics[f"{prefix}_issued"] += 1
                        elif not trending_gate(candles):
                            metrics[f"{prefix}_abstained"] += 1
                        else:
                            metrics[f"{prefix}_unavailable"] += 1
                    regime_live_items = live_items[regime_live_model.BASE_FAMILY]
                    regime_live_fast_items = live_items[regime_live_model.FAST_FAMILY]
                    stream_stops = (None if stop_map is None else stop_map.get(
                        (venue, contract, quote, horizon), frozenset()))
                    # Model Lab designs: each learns from this stream's newly
                    # graded labels, then makes its own call (or abstains).
                    # CPU and a small write, before the transaction opens;
                    # a lab failure never blocks the incumbent.
                    lab_items: tuple = ()
                    if ISSUE_LAB_CHALLENGERS:
                        try:
                            lab_items = tuple(self._model_lab().calls(
                                candles=candles, samples=samples, features=features,
                                incumbent_weights=tuple(tested.final_weights),
                                venue=venue, contract=contract, quote=quote,
                                horizon=horizon, now=stamp,
                                stopped=stream_stops or frozenset()))
                        except Exception:  # noqa: BLE001 - optional challenger
                            _LOG.exception("RivaL model lab calls unavailable")
                            lab_items = ()
                        metrics["lab_issued"] += len(lab_items)
                    # Shadow-model fitting is CPU work on inputs already
                    # fixed at issuance: do it before the transaction opens.
                    # Skipped entirely while competition issuance is off.
                    shadow_prepared = None
                    shadow_context = None
                    if ISSUE_COMPETITION_CHALLENGERS:
                        try:
                            shadow_prepared = ShadowModelCompetition.prepare(
                                samples, features, now=stamp, stopped=stream_stops or frozenset())
                        except Exception:  # noqa: BLE001 - optional challenger
                            shadow_prepared = None  # issue() recomputes and isolates it
                        try:
                            # Market-state snapshot for this issuance,
                            # computed from the candles already read for
                            # the cycle (perp gap fill A1-A6). Pure CPU on
                            # fixed inputs, before the transaction opens.
                            shadow_context = issuance_context(
                                candles, horizon_minutes=horizon)
                        except Exception:  # noqa: BLE001 - optional context
                            shadow_context = None
                    # Path priors likewise: CPU work, before the transaction,
                    # with each reference bar's samples carried across cycles.
                    path_options = None
                    if path_ready and horizon in (5, 15, 60):
                        memo_key = (venue, contract, quote, horizon)
                        path_memo = path_memos.pop(memo_key, None) or {}
                        try:
                            path_options = empirical_paths(
                                candles, horizon=horizon, now=stamp, memo=path_memo)
                        except Exception:  # noqa: BLE001 - issue() recomputes and isolates it
                            path_options = None
                        prune_path_memo(path_memo, candles)
                        path_memos[memo_key] = path_memo
                    with self.store.connect() as conn:
                        record = conn.execute(
                            """INSERT INTO perp_forward_audit (
                                 venue,contract,quote,asset,horizon_minutes,
                                 model_version,reference_opened_at,reference_close,
                                 issued_at,target_opened_at,probability_up,
                                 baseline_up,training_evaluated
                               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT DO NOTHING""",
                            (
                                venue, contract, quote, asset, horizon, MODEL,
                                utc(last.opened_at).isoformat(), last.close_price,
                                issued_at.isoformat(), target_open.isoformat(),
                                probability, baseline, tested.evaluated,
                            ),
                        )
                        if record.rowcount == 1:
                            conn.execute(
                                """INSERT INTO perp_forward_regimes (
                                     venue,contract,quote,horizon_minutes,
                                     model_version,reference_opened_at,issued_at,
                                     method_version,regime,five_min_volatility_pct,
                                     feature_sha256,weights_sha256
                                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (venue, contract, quote, horizon, MODEL,
                                 utc(last.opened_at).isoformat(), issued_at.isoformat(),
                                 REGIME_VERSION, regime, features[2],
                                 feature_hash, weight_hash),
                            )
                            # Immutable, source-matched audit of what the actual
                            # forecast weights had learned at issuance. A six-month
                            # archive does not qualify as a seed by mere existence.
                            conn.execute(
                                """INSERT INTO rival_forward_model_lineage (
                                     venue,contract,quote,horizon_minutes,
                                     model_version,reference_opened_at,issued_at,
                                     weights_sha256,feature_sha256,features_json,
                                     training_labels,
                                     historical_training_labels,online_training_updates,
                                     historical_seed_sha256
                                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (venue, contract, quote, horizon, MODEL,
                                 utc(last.opened_at).isoformat(), issued_at.isoformat(),
                                 weight_hash, feature_hash, features_json,
                                 tested.training_labels,
                                 tested.historical_training_labels,
                                 tested.updates,
                                 tested.historical_seed_sha256),
                            )
                            # New models issue alongside, not in place of,
                            # the existing live model. Same transaction and
                            # immutable target/venue identity as the incumbent.
                            # Isolate optional model failures from the
                            # authoritative incumbent insert on both backends.
                            # PostgreSQL transactions must clear a failed
                            # statement before they can commit incumbent work.
                            conn.execute("SAVEPOINT rival_shadow_prediction")
                            try:
                                flow_calls = tuple(
                                    call for flow in flows
                                    if asset in flow_inputs.get(flow.family, {})
                                    and (call := flow.call(
                                        conn, venue=venue, contract=contract, quote=quote,
                                        asset=asset, horizon=horizon,
                                        reference_opened_at=utc(last.opened_at),
                                        issued_at=issued_at, features=features,
                                        flow=flow_inputs[flow.family][asset])))
                                calib_call = (calib.call(
                                    asset=asset, horizon=horizon,
                                    incumbent_up=probability,
                                    baseline_up=baseline)
                                    if ISSUE_CALIBRATED_CHALLENGERS else None)
                                if calib_call is not None:
                                    flow_calls = (*flow_calls, calib_call)
                                if ISSUE_COMPETITION_CHALLENGERS:
                                    ShadowModelCompetition(self.store).issue(
                                        conn, samples=samples, features=features,
                                        now=stamp, venue=venue, contract=contract, quote=quote,
                                        asset=asset, horizon=horizon,
                                        reference_opened_at=last.opened_at,
                                        target_opened_at=target_open, issued_at=issued_at,
                                        incumbent_up=probability, baseline_up=baseline,
                                        boosters=boosters,
                                        historical_candidates=historical_shadows,
                                        pooled=(self._pooled_calls(pooled_set, horizon, pooled_vector)
                                                if ISSUE_POOLED_CHALLENGERS else ()),
                                        challengers=(*flow_calls, *archive_items, *factory_items, *gbm_items, *volcal_items, *xmarket_items, *regime_items, *wild_items, *regime2_items, *regime_live_items, *regime_live_fast_items, *lab_items),
                                        prepared=shadow_prepared, stopped=stream_stops,
                                        context=shadow_context,
                                    )
                            except Exception:  # noqa: BLE001 - optional challenger
                                conn.execute("ROLLBACK TO SAVEPOINT rival_shadow_prediction")
                                _LOG.exception("RivaL shadow model failed; incumbent preserved")
                            finally:
                                conn.execute("RELEASE SAVEPOINT rival_shadow_prediction")
                            if path_ready and horizon in (5, 15, 60):
                                # These are independent paper outcomes, not
                                # trading signals; a malformed research model
                                # cannot roll back the incumbent transaction.
                                conn.execute("SAVEPOINT rival_path_shadow")
                                try:
                                    ProspectivePathLedger(self.store).issue(
                                        conn, candles=candles, asset=asset,
                                        horizon=horizon, now=stamp, issued_at=issued_at,
                                        options=path_options,
                                    )
                                except Exception:  # noqa: BLE001 - optional path learner
                                    conn.execute("ROLLBACK TO SAVEPOINT rival_path_shadow")
                                    _LOG.exception("RivaL path research issue unavailable")
                                finally:
                                    conn.execute("RELEASE SAVEPOINT rival_path_shadow")
                        issued += int(record.rowcount == 1)
                        metrics["duplicate_forecasts"] += int(record.rowcount == 0)
                    self._lap("write", mark)
                    if record.rowcount == 1:
                        # Live stream relay (LIVE-RELAY-SPEC.md): the
                        # issuance transaction has closed, so the call
                        # is real. Emit-only hooks — a bounded deque
                        # append on the streamer, never I/O, never a
                        # database read; a no-op while the stream is dark.
                        live_stream.note_issued(at=issued_at)
                        live_stream.emit("recent_call", row={
                            "call_id": (
                                f"{venue}|{contract}|{quote}|{horizon}|"
                                f"{utc(last.opened_at).isoformat()}"),
                            "asset": asset, "venue": venue,
                            "contract": contract, "quote": quote,
                            "horizon": horizon,
                            "probability_up": probability,
                            "baseline_up": baseline,
                            "direction": "UP" if probability >= 0.5 else "DOWN",
                            "issued_at": issued_at.isoformat(),
                            "target_opened_at": target_open.isoformat(),
                            "status": "open", "model_version": MODEL,
                        })
                    if record.rowcount == 1 and ISSUE_CROSS_V1_CHALLENGERS:
                        cross_pending.append({
                            "venue": venue, "contract": contract, "quote": quote,
                            "asset": asset, "horizon": horizon,
                            "reference_opened_at": utc(last.opened_at),
                            "target_opened_at": target_open,
                            "incumbent_up": probability, "baseline_up": baseline,
                            "features": features,
                        })
                window_memos[stream_key] = window_inputs.current
            except (ValueError, TypeError, ArithmeticError) as exc:
                metrics["invalid_data"] += 1
                _LOG.warning(
                    "Prospective issue skipped invalid venue=%s contract=%s reason=%s: %s",
                    venue, contract, type(exc).__name__, str(exc)[:240],
                )
                continue
        metrics["issued_forecasts"] = issued
        # Cross-exchange test models: they need every exchange's inputs for a
        # target, so they issue here, after the loop, on the streams whose
        # main-model forecast was just stored. Optional research: a failure
        # costs only these shadow rows.
        if cross_pending:
            mark = self._mark()
            try:
                CrossModel(self.store).issue(
                    cross_pending,
                    issued_at=stamp if now is not None else datetime.now(UTC),
                    stops=stop_map,
                )
            except Exception:  # noqa: BLE001 - optional challenger
                _LOG.exception("RivaL cross-exchange test models unavailable")
            self._lap("cross", mark)
        # One bounded, fair source-specific proof review per twenty minutes, including
        # all three horizons. Other venues remain in immutable forward research
        # but cannot earn after-cost proof without a real matching quote feed.
        proof_slot = family_proof_review_slot(stamp)
        # Slice 2 (2026-11-23): with RIVAL_PROMOTION_WORKER_DRIVEN on, the
        # rival-worker service runs this review on the identical slot
        # schedule and is the only writer of rival_family_promotion, so
        # this cycle skips it. Delayed import avoids an import cycle:
        # promotion_driver imports this module's slot helpers.
        if proof_slot is not None:
            from parlay_bot.perpetuals.promotion_driver import worker_driven

            if worker_driven():
                proof_slot = None
        if proof_slot is not None:
            proof_scope = select_family_proof_scope(
                selection, hour_slot=proof_slot,
            )
            if proof_scope is None:
                _LOG.info(
                    "RivaL after-cost proof deferred: no supported source "
                    "with observable matched bid/ask quotes"
                )
            else:
                venue, contract, currency, horizon = proof_scope
                asset = asset_for_contract(contract)
                if asset is not None:
                    try:
                        family_status = FamilyPromotion(self.store).evaluate(
                            asset=asset, venue=venue, contract=contract,
                            quote=currency, horizon=horizon, now=stamp,
                        )
                        _LOG.info(
                            "RivaL family promotion gate venue=%s asset=%s horizon=%s "
                            "status=%s family=%s",
                            venue, asset, horizon, family_status["status"],
                            family_status["selected_family"] or "none",
                        )
                    except Exception:  # noqa: BLE001 - optional shadow governance
                        _LOG.exception(
                            "RivaL source-specific family gate unavailable"
                        )
        # Grade older forecasts only AFTER issuing this slot's forecasts.
        # Settlement used to run first and pushed issuance a median 85 s
        # (up to 5 min) into the target window, so many forecasts expired.
        # Issuance reads candles, not settlements, so nothing it uses changes.
        mark = self._mark()
        settled = self._settle(stamp)
        if ISSUE_CROSS_V1_CHALLENGERS:
            try:
                lessons = CrossModel(self.store).learn(stamp, model_version=MODEL)
                if lessons:
                    _LOG.info("RivaL cross-exchange test models learned from "
                              "%d graded targets", lessons)
            except Exception:  # noqa: BLE001 - optional challenger
                _LOG.exception("RivaL cross-exchange learning unavailable")
        for flow in flows:
            try:
                learned = flow.learn(stamp)
                if learned:
                    _LOG.info("RivaL %s challenger learned from %d graded outcomes",
                              flow.family, learned)
            except Exception:  # noqa: BLE001 - optional challenger never blocks settlement
                _LOG.exception("RivaL %s challenger learning unavailable", flow.family)
        # Causal shadow forecasts settle only against already-verified matching
        # incumbent outcomes. No new provider calls, Discord messages or fills.
        try:
            # Fast pass over recent targets every cycle; once an hour, also
            # the full history, so targets whose incumbent settled late (stale
            # reconciliation runs in the same hourly slot) are still graded.
            competition = ShadowModelCompetition(self.store)
            competition.settle(now=stamp, since=stamp - SHADOW_FAST_SETTLE_WINDOW)
            if stamp.minute < 5:
                competition.settle(now=stamp)
        except Exception:  # noqa: BLE001 - shadow research never blocks the live learner
            _LOG.exception("RivaL multi-model shadow settlement unavailable")
        if path_ready:
            try:
                path_results = ProspectivePathLedger(self.store).settle(now=stamp)
                if any(path_results.values()):
                    _LOG.info("RivaL path outcomes verified %s", path_results)
            except Exception:  # noqa: BLE001 - research cannot block forecasts
                _LOG.exception("RivaL source-matched path settlement unavailable")
        if stamp.minute < 5:
            try:
                reconciled = self.reconcile_stale_settlements(stamp)
                if reconciled:
                    _LOG.info(
                        "RivaL stale settlement reconciliation settled=%d",
                        reconciled,
                    )
            except Exception:  # noqa: BLE001 - background repair never blocks issuance
                _LOG.exception("RivaL stale settlement reconciliation failed")
        metrics["settled_forecasts"] = settled
        graded, no_trade = self._last_settle_split
        metrics["settled_graded"] = graded
        metrics["settled_no_trade"] = no_trade
        self._lap("settle", mark)
        clock = self._db_clock
        # Wall time per phase, then the PostgreSQL part of each (execute +
        # commit + pool wait); the difference is Python work in that phase.
        _LOG.info("RivaL forward cycle timing %s | db %s | connections %s | statements=%d "
                  "commits=%d checkouts=%d pool_wait=%.1fs",
                  " ".join(f"{k}={v:.1f}s" for k, v in timing.items()),
                  " ".join(f"{k}={v:.1f}s" for k, v in self.last_db_timing.items()),
                  " ".join(f"{k}={v}" for k, v in self.last_checkouts.items()),
                  clock.statements if clock else 0, clock.commits if clock else 0,
                  clock.checkouts if clock else 0, clock.wait_seconds if clock else 0.0)
        if ISSUE_LAB_CHALLENGERS and getattr(self.market, "model_lab", None) is not None:
            # One write for every lab learner that learned this cycle.
            try:
                self.market.model_lab.flush()
            except Exception:  # noqa: BLE001 - kept in memory, saved next cycle
                _LOG.exception("RivaL model lab save failed")
        self._record_cycle(stamp, metrics)
        # The table alone does not explain a bare menu: log the gate
        # breakdown so the next empty-signal report names its cause.
        _LOG.info(
            "RivaL forward cycle discovered=%d selected=%d short=%d "
            "stale=%d insufficient_labels=%d insufficient_training=%d "
            "expired=%d duplicate=%d issued=%d "
            "regime_issued=%d regime_abstained=%d "
            "wild_issued=%d wild_abstained=%d "
            "regime2_issued=%d regime2_abstained=%d regime2_unavailable=%d "
            "regime_live_issued=%d regime_live_abstained=%d regime_live_unavailable=%d "
            "regime_live_fast_issued=%d regime_live_fast_abstained=%d regime_live_fast_unavailable=%d",
            metrics["discovered_streams"], metrics["selected_streams"],
            metrics["short_history"], metrics["stale_last_candle"],
            metrics["insufficient_causal_labels"],
            metrics["insufficient_training"], metrics["target_expired"],
            metrics["duplicate_forecasts"], metrics["issued_forecasts"],
            metrics["regime_issued"], metrics["regime_abstained"],
            metrics["wild_issued"], metrics["wild_abstained"],
            metrics["regime2_issued"], metrics["regime2_abstained"],
            metrics["regime2_unavailable"],
            metrics["regime_live_issued"], metrics["regime_live_abstained"],
            metrics["regime_live_unavailable"],
            metrics["regime_live_fast_issued"], metrics["regime_live_fast_abstained"],
            metrics["regime_live_fast_unavailable"],
        )
        _LOG.info(
            "RivaL prospective shadow audit issued=%s settled=%s",
            issued, settled,
        )
        return issued, settled

    def recent_issued(self, *, asset: str, limit: int = 3) -> list[dict]:
        """Read actual immutable forecast rows; never synthesize predictions.

        Rows are interleaved across venues (newest first within each
        venue): a plain newest-first read lets whichever venue issued
        most recently fill every slot, so other venues' predictions —
        including the settled ones — went unseen (B6).
        """
        if asset not in ASSETS or not 1 <= limit <= 12:
            raise ValueError("invalid recent prediction request")
        self.initialize()
        with self.store.connect() as conn:
            records = conn.execute(
                """SELECT venue,horizon_minutes,model_version,
                          issued_at,target_opened_at,probability_up,
                          settled_at,outcome_up,model_brier,baseline_brier
                   FROM perp_forward_audit
                   WHERE asset=? AND model_version=?
                   ORDER BY issued_at DESC LIMIT ?""",
                (asset, MODEL, limit * 4),
            ).fetchall()
        by_venue: dict[str, list[dict]] = {}
        for row in records:
            by_venue.setdefault(str(row["venue"]), []).append(dict(row))
        interleaved: list[dict] = []
        while len(interleaved) < limit and any(by_venue.values()):
            for rows in by_venue.values():
                if rows and len(interleaved) < limit:
                    interleaved.append(rows.pop(0))
        return interleaved

    def regime_summary(
        self, *, asset: str, horizon_minutes: int,
        family: str | None = None, now: datetime | None = None,
    ) -> dict:
        """Prospective skill sliced by regime known when prediction was saved.

        With family set (e.g. "regime_v1"), the slice covers that shadow
        family's issued subset only -- its model Brier against the
        incumbent Brier on the same targets -- so the dashboard can show
        whether the family won on the targets it chose, not on all of
        them. Without family, the incumbent's own rows (unchanged).
        """
        if asset not in ASSETS or horizon_minutes not in HORIZONS:
            raise ValueError("unsupported regime query")
        stamp = utc(now or datetime.now(UTC))
        self.initialize()
        with self.store.connect() as conn:
            if family is None:
                rows = conn.execute(
                    """SELECT f.target_opened_at,r.regime,
                              MIN(f.issued_at) AS issued_at,
                              MAX(f.settled_at) AS settled_at,
                              AVG(f.model_brier) AS model_brier,
                              AVG(f.baseline_brier) AS baseline_brier
                       FROM perp_forward_audit AS f
                       JOIN perp_forward_regimes AS r
                         ON r.venue=f.venue AND r.contract=f.contract
                        AND r.quote=f.quote AND r.horizon_minutes=f.horizon_minutes
                        AND r.model_version=f.model_version
                        AND r.reference_opened_at=f.reference_opened_at
                       WHERE f.asset=? AND f.horizon_minutes=?
                         AND f.model_version=? AND r.method_version=?
                         AND f.settled_at IS NOT NULL
                         AND f.outcome_up IS NOT NULL
                         AND f.target_opened_at>=?
                         AND f.target_opened_at<=?
                       GROUP BY f.target_opened_at,r.regime
                       ORDER BY f.target_opened_at DESC LIMIT 9000""",
                    (asset, horizon_minutes, MODEL, REGIME_VERSION,
                     (stamp - timedelta(days=35)).isoformat(), stamp.isoformat()),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT s.target_opened_at,r.regime,
                              MIN(s.issued_at) AS issued_at,
                              MAX(s.settled_at) AS settled_at,
                              AVG(s.model_brier) AS model_brier,
                              AVG(s.incumbent_brier) AS baseline_brier
                       FROM rival_model_shadow_forecasts AS s
                       JOIN perp_forward_regimes AS r
                         ON r.venue=s.venue AND r.contract=s.contract
                        AND r.quote=s.quote AND r.horizon_minutes=s.horizon_minutes
                        AND r.model_version=? AND r.reference_opened_at=s.reference_opened_at
                       WHERE s.asset=? AND s.horizon_minutes=? AND s.family=?
                         AND s.settled_at IS NOT NULL AND s.outcome_up IS NOT NULL
                         AND s.target_opened_at>=?
                         AND s.target_opened_at<=?
                       GROUP BY s.target_opened_at,r.regime
                       ORDER BY s.target_opened_at DESC LIMIT 9000""",
                    (MODEL, asset, horizon_minutes, family,
                     (stamp - timedelta(days=35)).isoformat(), stamp.isoformat()),
                ).fetchall()
        return evaluate_regimes([dict(row) for row in rows], as_of=stamp)

    def boosted_production_evidence(self, *, asset: str, now: datetime | None = None) -> dict:
        """Read only ACTUAL imported model, frozen future, and book-quote rows.

        This is a host-DB delivery/forward canary, not a backtest and not a
        profitable-trading claim. Never treat historical research uploads,
        snapshots from other venues, or simulated costs as actual fills.
        """
        if asset not in ASSETS:
            raise ValueError("unsupported model evidence asset")
        stamp = utc(now or datetime.now(UTC))
        cutoff = (stamp - timedelta(days=30)).isoformat()
        from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
        from parlay_bot.research.candidate_registry import ResearchCandidateRegistry

        self.initialize()
        FamilyQuoteShadow(self.store).initialize()
        FamilyPromotion(self.store).initialize()
        ResearchCandidateRegistry(self.store).initialize()
        with self.store.connect() as conn:
            imported = conn.execute(
                """SELECT COUNT(*) AS total,
                    SUM(CASE WHEN c.retrospective_screen='passed'
                         AND a.compatible=1 THEN 1 ELSE 0 END) AS screened
                   FROM rival_offline_candidates c
                   JOIN rival_offline_model_artifacts a
                    ON a.model_sha256=c.model_sha256
                   WHERE c.asset=? AND a.model_spec_json
                    LIKE '%"model":"portable-boosted-binary-v1"%'""",
                (asset,),
            ).fetchone()
            # Exact rejection counts from the imported immutable model
            # registry. Zero screened is not a pipeline error by itself:
            # these candidates must pass six source months, purged validation,
            # holdout advantage and calibration before shadow issuance.
            blockers = conn.execute(
                """SELECT COALESCE(c.admission_reason, 'reason_unrecorded')
                              AS reason, COUNT(*) AS total
                   FROM rival_offline_candidates c
                   JOIN rival_offline_model_artifacts a
                     ON a.model_sha256=c.model_sha256
                   WHERE c.asset=?
                     AND a.model_spec_json
                       LIKE '%"model":"portable-boosted-binary-v1"%'
                     AND (c.retrospective_screen!='passed' OR a.compatible<>1)
                   GROUP BY COALESCE(c.admission_reason, 'reason_unrecorded')
                   ORDER BY total DESC, reason LIMIT 8""",
                (asset,),
            ).fetchall()
            # ``family LIKE 'boosted_%'`` cannot use the (asset, horizon,
            # family, issued_at) index, so it read every row of the coin
            # (8 s and a statement timeout on production, RIVAL-Y, while the
            # owner opened "Is anything better?"). The hourly promotion check
            # already lists every family the ledger saw in the same 30 days;
            # with exact names each timeframe is an index range read.
            families = _boosted_families(conn, asset, stamp)
            if families is not None and not families:
                # Promotion evidence ran but named no boosted family.
                # That evidence never covers venues without an on-host
                # quote observer, so families issuing only there would
                # read as zero forecasts; discover them from their own
                # shadow rows instead.
                families = _boosted_families_from_shadow(conn, asset, cutoff)
            if families is None:
                match, match_params = "s.family LIKE 'boosted_%'", ()
            else:
                match = (f"s.family IN ({','.join('?' * len(families))})"
                         if families else "1=0")
                match_params = tuple(families)
            forecasts = []
            for horizon in (HORIZONS if families is not None else (None,)):
                scope = "" if horizon is None else " AND s.horizon_minutes=?"
                forecasts += conn.execute(
                    f"""SELECT s.venue,s.contract,s.quote,s.horizon_minutes,s.family,
                          COUNT(*) AS issued,
                          SUM(CASE WHEN s.settled_at IS NOT NULL
                                   AND s.outcome_up IN (0,1)
                                   AND s.model_brier IS NOT NULL
                                   THEN 1 ELSE 0 END) AS settled,
                          MAX(s.issued_at) AS last_issued_at,
                          MAX(s.settled_at) AS last_settled_at
                   FROM rival_model_shadow_forecasts s
                   WHERE s.asset=?{scope} AND {match}
                     AND s.issued_at>=? AND s.issued_at<=?
                   GROUP BY s.venue,s.contract,s.quote,s.horizon_minutes,s.family""",
                    (asset, *(() if horizon is None else (horizon,)), *match_params,
                     cutoff, stamp.isoformat()),
                ).fetchall()
            quotes = conn.execute(
                f"""SELECT venue,contract,quote,horizon_minutes,family,
                          COUNT(*) AS observed_entries,
                          SUM(CASE WHEN state='EXIT_QUOTED'
                                   THEN 1 ELSE 0 END) AS observed_exits,
                          SUM(CASE WHEN state='MISSED_EXIT'
                                   THEN 1 ELSE 0 END) AS missing_exits
                   FROM rival_family_quote_shadow s
                   WHERE asset=? AND {match}
                    AND issued_at>=? AND issued_at<=?
                   GROUP BY venue,contract,quote,horizon_minutes,family""",
                (asset, *match_params, cutoff, stamp.isoformat()),
            ).fetchall()
            selections = conn.execute(
                """SELECT venue,contract,quote,horizon_minutes,selected_family,
                          status,evaluated_at FROM rival_family_promotion
                   WHERE asset=? AND selected_family LIKE 'boosted_%'""",
                (asset,),
            ).fetchall()
        keys = ("venue","contract","quote","horizon_minutes","family")
        by_quote = {tuple(q[k] for k in keys): q for q in quotes}
        scopes = []
        for row in forecasts:
            key = tuple(row[k] for k in keys)
            quote = by_quote.get(key)
            scopes.append({
                "venue": str(row["venue"]), "contract": str(row["contract"]),
                "quote": str(row["quote"]), "horizon": int(row["horizon_minutes"]),
                "family": str(row["family"]), "issued": int(row["issued"]),
                "settled": int(row["settled"] or 0),
                "quote_entries": int(quote["observed_entries"]) if quote else 0,
                "quote_exits": int(quote["observed_exits"] or 0) if quote else 0,
                "missing_exits": int(quote["missing_exits"] or 0) if quote else 0,
                "last_issued_at": str(row["last_issued_at"]),
                "last_settled_at": str(row["last_settled_at"])
                                   if row["last_settled_at"] else None,
            })
        scopes.sort(key=lambda x: (x["last_issued_at"], x["issued"]), reverse=True)
        confirmed_paper = []
        for row in selections:
            try:
                checked = utc(datetime.fromisoformat(str(row["evaluated_at"])))
            except (ValueError,TypeError,OverflowError):
                continue
            if (row["status"] == "promoted_paper" and
                timedelta(0) <= stamp-checked <= timedelta(hours=48) and
                any(s["venue"] == row["venue"] and
                    s["contract"] == row["contract"] and
                    s["quote"] == row["quote"] and
                    s["horizon"] == row["horizon_minutes"] and
                    s["family"] == row["selected_family"] for s in scopes)):
                confirmed_paper.append({
                    "venue": str(row["venue"]), "contract": str(row["contract"]),
                    "horizon": int(row["horizon_minutes"]),
                    "family": str(row["selected_family"]),
                    "checked_at": checked.isoformat(),
                })
        issued = sum(x["issued"] for x in scopes)
        settled = sum(x["settled"] for x in scopes)
        exits = sum(x["quote_exits"] for x in scopes)
        qualified = int(imported["screened"] or 0)
        # Note: paper promotion is not authenticated real-money cost proof.
        if not qualified:
            reason = "None of the models built from history has passed screening"
        elif not issued:
            reason = "Imported trees await source-matched genuine future forecasts"
        elif not settled:
            reason = "Immutable boosted forecasts await independently observed future outcomes"
        elif not exits:
            reason = "Boosted forecasts settled; matched entry and exit book quotes missing"
        elif not confirmed_paper:
            reason = "Future and quote data exist; 21-day severe after-cost paper proof not qualified"
        else:
            reason = "Fresh model-family PAPER qualification recorded; actual fills still unverified"
        return {
            "as_of": stamp.isoformat(), "window_days": 30, "asset": asset,
            "portable_imported": int(imported["total"] or 0),
            "portable_screened": qualified,
            "screening_blockers": [
                {"reason": str(row["reason"]), "count": int(row["total"])}
                for row in blockers
            ],
            "issued": issued, "settled": settled,
            "quote_entries": sum(x["quote_entries"] for x in scopes),
            "quote_exits": exits,
            "missing_exits": sum(x["missing_exits"] for x in scopes),
            "scopes": scopes[:8], "scopes_count": len(scopes),
            "fresh_paper_promotions": confirmed_paper,
            "actual_fills_verified": False,
            "actual_fees_funding_slippage_verified": False,
            "status_reason": reason,
        }

    # Confidence bands for the calibration check: how sure the call was
    # (the chance it gave the side it picked) against how often it came true.
    CALIBRATION_BANDS = ((0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 1.00))

    def calibration(self, *, asset: str, horizon: int, now: datetime | None = None) -> dict:
        """Did its 60% calls come true about 60% of the time? And where is it right?

        Same rows as ``summary``'s "decided" count: the main model, issued in
        the last 7 days, graded with a valid outcome and scores, and not a
        50/50 call. One grouped read, by confidence band and by the market
        condition recorded when the call was made (quiet / normal /
        turbulent, from ``perp_forward_regimes``; "unknown" when none was).
        """
        if asset not in ASSETS or horizon not in HORIZONS:
            raise ValueError("invalid asset or horizon")
        from parlay_bot.storage.read_cache import shared_reads

        wall = datetime.now(UTC)
        stamp = utc(now or wall)
        if abs((stamp - wall).total_seconds()) <= 10:
            # Slice 1: fresh worker-materialized row behind the default-off
            # flag; any miss falls back to the exact shared-cache path,
            # and with the flag off the lookup is never attempted.
            from parlay_bot.storage.materialized_reads import (
                KIND_FORWARD_CALIBRATION,
                lookup_if_enabled,
                reads_enabled,
            )

            payload = None
            if reads_enabled():
                payload = lookup_if_enabled(
                    self.store, KIND_FORWARD_CALIBRATION, asset, horizon,
                    now=wall)
            if payload is not None:
                return payload
            return shared_reads(self.store).read(
                ("forward_calibration", asset, horizon), SUMMARY_TTL_SECONDS,
                lambda: self._calibration_uncached(asset=asset, horizon=horizon, now=stamp))
        return self._calibration_uncached(asset=asset, horizon=horizon, now=stamp)

    def _calibration_uncached(self, *, asset: str, horizon: int,
                              now: datetime | None = None) -> dict:
        stamp = utc(now or datetime.now(UTC))
        start = (stamp - timedelta(days=7)).isoformat()
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT CASE WHEN ABS(a.probability_up-0.5)<0.05 THEN 0
                               WHEN ABS(a.probability_up-0.5)<0.10 THEN 1
                               WHEN ABS(a.probability_up-0.5)<0.15 THEN 2
                               ELSE 3 END AS band,
                          COALESCE(r.regime,'unknown') AS regime,
                          COUNT(*) AS n,
                          SUM(CASE WHEN a.probability_up>0.5 THEN a.probability_up
                                   ELSE 1-a.probability_up END) AS said,
                          SUM(CASE WHEN (a.probability_up>0.5 AND a.outcome_up=1)
                                     OR (a.probability_up<0.5 AND a.outcome_up=0)
                                   THEN 1 ELSE 0 END) AS came_true,
                          SUM(a.model_brier) AS model_sum,
                          SUM(a.baseline_brier) AS baseline_sum
                   FROM perp_forward_audit a
                   LEFT JOIN perp_forward_regimes r
                     ON r.venue=a.venue AND r.contract=a.contract AND r.quote=a.quote
                    AND r.horizon_minutes=a.horizon_minutes
                    AND r.model_version=a.model_version
                    AND r.reference_opened_at=a.reference_opened_at
                   WHERE a.asset=? AND a.model_version=? AND a.horizon_minutes=?
                     AND a.issued_at>=? AND a.issued_at<=?
                     AND a.settled_at IS NOT NULL AND a.outcome_up IN (0,1)
                     AND a.probability_up BETWEEN 0 AND 1 AND a.probability_up<>0.5
                     AND a.model_brier BETWEEN 0 AND 1 AND a.baseline_brier BETWEEN 0 AND 1
                   GROUP BY 1, 2""",
                (asset, MODEL, int(horizon), start, stamp.isoformat()),
            ).fetchall()
        bands = [{"low": low, "high": high, "n": 0, "said": 0.0, "came_true": 0}
                 for low, high in self.CALIBRATION_BANDS]
        regimes: dict[str, dict] = {}
        for row in rows:
            band = bands[int(row["band"])]
            n = int(row["n"])
            band["n"] += n
            band["said"] += float(row["said"] or 0)
            band["came_true"] += int(row["came_true"] or 0)
            part = regimes.setdefault(str(row["regime"]), {
                "n": 0, "came_true": 0, "model_sum": 0.0, "baseline_sum": 0.0})
            part["n"] += n
            part["came_true"] += int(row["came_true"] or 0)
            part["model_sum"] += float(row["model_sum"] or 0)
            part["baseline_sum"] += float(row["baseline_sum"] or 0)
        for band in bands:
            band["said"] = band["said"] / band["n"] if band["n"] else None
            band["happened"] = band["came_true"] / band["n"] if band["n"] else None
        for part in regimes.values():
            part["hit_rate"] = part["came_true"] / part["n"]
            part["brier"] = part["model_sum"] / part["n"]
            part["baseline_brier"] = part["baseline_sum"] / part["n"]
        return {"bands": bands, "regimes": regimes, "window_days": 7}

    def summary(self, *, asset: str, now: datetime | None = None) -> dict:
        """The 14-day scorecard, shared for SUMMARY_TTL across live readers.

        Every Research and Performance page read
        this 2-5 s aggregate separately; under load the first Performance
        render hit its 7 s read limit ("Score read unavailable") while the
        same query ran several times at once. A call for "now" reuses a
        result computed in the last minute; an explicit historical clock
        always computes fresh.
        """
        from parlay_bot.storage.read_cache import shared_reads

        wall = datetime.now(UTC)
        stamp = utc(now or wall)
        live = abs((stamp - wall).total_seconds()) <= 10
        if live:
            # Slice 1: fresh worker-materialized row behind the default-off
            # flag; any miss falls back to the exact shared-cache path,
            # and with the flag off the lookup is never attempted.
            from parlay_bot.storage.materialized_reads import (
                KIND_FORWARD_SUMMARY,
                lookup_if_enabled,
                reads_enabled,
            )

            payload = None
            if reads_enabled():
                payload = lookup_if_enabled(
                    self.store, KIND_FORWARD_SUMMARY, asset, 0, now=wall)
            if payload is not None:
                return payload
            return shared_reads(self.store).read(
                ("forward_summary", asset), SUMMARY_TTL_SECONDS,
                lambda: self._summary_uncached(asset=asset, now=stamp))
        return self._summary_uncached(asset=asset, now=stamp)

    def _summary_uncached(self, *, asset: str, now: datetime | None = None) -> dict:
        """Aggregate valid paired future scores without counting missing errors as zero.

        Across nine collecting exchanges, two horizons and two weeks this otherwise
        returns hundreds of thousands of old forecast rows for one click.
        (Binance is quote-only, not a tenth collector.)
        """
        if asset not in ASSETS:
            raise ValueError("invalid asset")
        stamp = utc(now or datetime.now(UTC))
        start = (stamp - timedelta(days=7)).isoformat()
        prior = (stamp - timedelta(days=14)).isoformat()
        due_cut = (stamp - SETTLEMENT_DUE_AFTER).isoformat()
        overdue_cut = (stamp - SETTLEMENT_OVERDUE_AFTER).isoformat()
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT horizon_minutes,
                           CASE WHEN issued_at>=? THEN 'recent' ELSE 'prior' END AS cohort,
                           COUNT(*) AS issued, MIN(issued_at) AS first_issued,
                           SUM(CASE WHEN issued_at>=target_opened_at THEN 1 ELSE 0 END) AS issued_late,
                           SUM(CASE WHEN target_opened_at<=? THEN 1 ELSE 0 END) AS due,
                           SUM(CASE WHEN settled_at IS NULL AND target_opened_at<=? THEN 1 ELSE 0 END) AS overdue,
                           COUNT(DISTINCT CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN target_opened_at END) AS windows,
                           SUM(CASE WHEN settled_at IS NOT NULL THEN 1 ELSE 0 END) AS settled,
                           SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN 1 ELSE 0 END) AS scored,
                           SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 AND probability_up<>0.5 THEN 1 ELSE 0 END) AS decided,
                           SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 AND
                                ((probability_up>0.5 AND outcome_up=1)
                                 OR (probability_up<0.5 AND outcome_up=0))
                                THEN 1 ELSE 0 END) AS correct,
                           SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN model_brier ELSE 0 END) AS model_sum,
                           SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN baseline_brier ELSE 0 END) AS baseline_sum,
                           COUNT(DISTINCT CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN venue END) AS venues
                    FROM perp_forward_audit
                    WHERE asset=? AND model_version=?
                      AND issued_at>=? AND issued_at<=?
                   GROUP BY horizon_minutes, cohort""",
                (start, due_cut, overdue_cut, asset, MODEL, prior, stamp.isoformat()),
            ).fetchall()

        def empty() -> dict:
            return {
                "issued": 0, "first_issued": None, "issued_late": 0,
                "due": 0, "overdue": 0, "windows": 0,
                "settled": 0, "scored": 0, "decided": 0, "correct": 0,
                "hit_rate": None, "brier": None, "baseline_brier": None,
                "venues": 0, "model_beats_baseline": None,
            }

        cohorts = {
            "recent": {h: empty() for h in HORIZONS},
            "prior": {h: empty() for h in HORIZONS},
        }
        for row in rows:
            horizon = int(row["horizon_minutes"])
            cohort = str(row["cohort"])
            if horizon not in HORIZONS or cohort not in cohorts:
                continue
            n = int(row["scored"] or 0)
            settled = int(row["settled"] or 0)
            decided = int(row["decided"] or 0)
            brier = float(row["model_sum"]) / n if n else None
            baseline = float(row["baseline_sum"]) / n if n else None
            cohorts[cohort][horizon] = {
                "issued": int(row["issued"]), "first_issued": row["first_issued"],
                "issued_late": int(row["issued_late"] or 0),
                "due": int(row["due"] or 0),
                "overdue": int(row["overdue"] or 0), "windows": int(row["windows"] or 0),
                "settled": settled,
                "scored": n, "decided": decided, "correct": int(row["correct"] or 0),
                "hit_rate": int(row["correct"] or 0) / decided if decided else None,
                "brier": brier, "baseline_brier": baseline,
                "venues": int(row["venues"] or 0),
                "model_beats_baseline": (
                    # Rows settled without a gradable outcome (no trade in the
                    # result candle) are excluded from n; they no longer
                    # withhold the display comparison. Signal gating still
                    # uses venue_summary's stricter rule.
                    brier < baseline if n >= 50 and brier is not None
                    and baseline is not None else None
                ),
            }
        return {
            "asset": asset, "as_of": stamp, "model": MODEL,
            "last_7d": cohorts["recent"], "prior_7d": cohorts["prior"],
            "threshold": 50, "independent_trials": False,
        }

    def venue_summary(
        self, *, asset: str, venue: str, horizon: int,
        now: datetime | None = None, model_version: str | None = None,
    ) -> dict:
        """Same-venue, same-model seven-day results and conservative WATCH proof.

        A positive mean over 50 rows is a descriptive score, not evidence
        of a repeatable advantage. WATCH additionally requires a positive
        day-block lower bound and observations spanning five valid UTC days.
        Scoring remains read-only; no model promotion is inferred.
        """
        if asset not in ASSETS:
            raise ValueError("invalid asset")
        if horizon not in HORIZONS:
            raise ValueError("invalid horizon")
        if model_version is not None and not model_version.strip():
            raise ValueError("invalid model version")
        # Never mix retired model versions into one venue's hit rate.
        model_version = model_version or MODEL
        stamp = utc(now or datetime.now(UTC))
        start = (stamp - timedelta(days=7)).isoformat()
        version_clause = " AND model_version=?" if model_version is not None else ""
        params = (asset, venue, horizon, start, stamp.isoformat())
        if model_version is not None:
            params += (model_version,)
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS issued,
                          SUM(CASE WHEN settled_at IS NOT NULL THEN 1 ELSE 0 END) AS settled,
                          SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN 1 ELSE 0 END) AS scored,
                          SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 AND probability_up<>0.5 THEN 1 ELSE 0 END) AS decided,
                          SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 AND
                               ((probability_up>0.5 AND outcome_up=1)
                                OR (probability_up<0.5 AND outcome_up=0))
                               THEN 1 ELSE 0 END) AS correct,
                          SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN model_brier ELSE 0 END) AS model_sum,
                          SUM(CASE WHEN settled_at IS NOT NULL AND outcome_up IN (0,1) AND probability_up BETWEEN 0 AND 1 AND model_brier BETWEEN 0 AND 1 AND baseline_brier BETWEEN 0 AND 1 THEN baseline_brier ELSE 0 END) AS baseline_sum
                   FROM perp_forward_audit
                   WHERE asset=? AND venue=? AND horizon_minutes=?
                     AND issued_at>=? AND issued_at<=?"""
                + version_clause,
                params,
            ).fetchone()
            daily = conn.execute(
                """SELECT substr(issued_at,1,10) AS issue_day,
                          COUNT(*) AS n,
                          SUM(model_brier) AS model_sum,
                          SUM(baseline_brier) AS baseline_sum,
                          SUM(CASE WHEN model_brier IS NULL
                                    OR baseline_brier IS NULL
                                    OR outcome_up IS NULL
                                    OR outcome_up NOT IN (0,1)
                                    OR probability_up NOT BETWEEN 0 AND 1
                                    OR model_brier NOT BETWEEN 0 AND 1
                                    OR baseline_brier NOT BETWEEN 0 AND 1
                                   THEN 1 ELSE 0 END) AS invalid_rows
                   FROM perp_forward_audit
                   WHERE asset=? AND venue=? AND horizon_minutes=?
                     AND issued_at>=? AND issued_at<=?
                     AND settled_at IS NOT NULL"""
                + version_clause
                + " GROUP BY substr(issued_at,1,10)",
                params,
            ).fetchall()
        settled = int(row["settled"] or 0)
        n = int(row["scored"] or 0)
        decided = int(row["decided"] or 0)
        brier = (float(row["model_sum"]) / n
                 if n and row["model_sum"] is not None else None)
        baseline = (float(row["baseline_sum"]) / n
                    if n and row["baseline_sum"] is not None else None)
        if brier is not None and not math.isfinite(brier):
            brier = None
        if baseline is not None and not math.isfinite(baseline):
            baseline = None
        block_proof = day_block_watch_evidence(daily)
        return {
            "issued": int(row["issued"]), "settled": settled,
            "scored": n,
            "hit_rate": int(row["correct"] or 0) / decided if decided else None,
            "brier": brier, "baseline_brier": baseline,
            "model_beats_baseline": (
                brier < baseline if n >= 50 and n == settled and brier is not None
                and baseline is not None else None
            ),
            "model_version": model_version,
            **block_proof,
        }
