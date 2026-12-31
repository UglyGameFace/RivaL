from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta

import discord
import httpx
from discord import app_commands

from parlay_bot.archive.drive import DriveArchiveFolders, GoogleDriveArchiveClient
from parlay_bot.archive.runtime import ColdArchiveRuntime, build_cold_archive_runtime
from parlay_bot.collectors.current import CurrentBoardCollector
from parlay_bot.collectors.oddspapi_current import OddsPapiCurrentCollector
from parlay_bot.collectors.the_odds_api import TheOddsApiCollector
from parlay_bot.config import Settings
from parlay_bot.discord_app import error_log
from parlay_bot.discord_app.alert_control import stop_all_notifications
from parlay_bot.discord_app.auto_hunt import AutoHuntActions, AutoHuntService, AutoHuntStore
from parlay_bot.discord_app.cdna_public import CDNAPersonalReader
from parlay_bot.discord_app.data_dashboard import MarketDataDashboard
from parlay_bot.discord_app.embed_text import fit_embed_field_value
from parlay_bot.discord_app.heartbeat import HealthchecksHeartbeat
from parlay_bot.discord_app.home import (
    GuidedHome,
    build_stale_guided_menu_views,
    install_view_dispatch_logging,
    warm_benefit_cache,
    warm_exchange_cache,
    warm_page_reads,
    warm_polymarket_cache,
)
from parlay_bot.discord_app.interaction_scope import install_interaction_scope
from parlay_bot.discord_app.kalshi_public import KalshiCryptoBrowser
from parlay_bot.discord_app.owner_gate import OwnerGate, install_owner_gate
from parlay_bot.discord_app.pmus_panel import (
    build_pmus_embed,
    read_pmus_panel,
)
from parlay_bot.discord_app.polymarket_live_board import (
    LivePolymarketBoardService,
    LivePolymarketBoardStore,
)
from parlay_bot.discord_app.research_dashboard import ResearchDashboard
from parlay_bot.discord_app.signals import signal_embed
from parlay_bot.discord_app.sports_discovery import sports_discovery_embed
from parlay_bot.discord_app.stale_dashboards import build_stale_dashboard_views
from parlay_bot.discord_app.status_card import StatusFacts, build_embed
from parlay_bot.discord_app.stock_panel import (
    StockPanelView,
    build_stock_embed,
    read_stock_panel,
)
from parlay_bot.discord_app.targeting import DirectionTargetService, DirectionTargetStore
from parlay_bot.http_heal import healing_transport
from parlay_bot.jurisdiction.catalog_us import verified_us_sportsbooks
from parlay_bot.jurisdiction.onboarding import LocationOnboardingService
from parlay_bot.jurisdiction.registry import JurisdictionRegistry
from parlay_bot.jurisdiction.zip_lookup import ZipStateResolver
from parlay_bot.observability import heartbeat
from parlay_bot.parlays.builder import ParlayBuilder
from parlay_bot.perpetuals import host_memory
from parlay_bot.perpetuals.archive_model import (
    ArchiveModelSet,
    FactoryModelSet,
    is_archive_document,
    is_factory_document,
)
from parlay_bot.perpetuals.autonomous import AutonomousResearch
from parlay_bot.perpetuals.binance_history_recovery import BinanceHistoryRecovery
from parlay_bot.perpetuals.bitget_history_recovery import BitgetHistoryRecovery
from parlay_bot.perpetuals.collector import PerpetualMarketCollector
from parlay_bot.perpetuals.deribit_history_recovery import DeribitHistoryRecovery
from parlay_bot.perpetuals.dydx_history_recovery import DydxHistoryRecovery
from parlay_bot.perpetuals.early_stop import EarlyStop
from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.gbm_model import GbmModelSet, is_gbm_document
from parlay_bot.perpetuals.history_quality import SixMonthQualityAudit
from parlay_bot.perpetuals.history_recovery import GateHistoryRecovery
from parlay_bot.perpetuals.hyperliquid_history_recovery import (
    HyperliquidHistoryRecovery,
)
from parlay_bot.perpetuals.kalshi_brti import KalshiBRTI
from parlay_bot.perpetuals.kalshi_forward import KalshiForwardResearch
from parlay_bot.perpetuals.kalshi_thresholds import KalshiThresholdsRecorder
from parlay_bot.perpetuals.kucoin_history_recovery import KucoinHistoryRecovery
from parlay_bot.perpetuals.lighter_history_recovery import LighterHistoryRecovery
from parlay_bot.perpetuals.liquidity_record import LiquidityRecorder, LiquidityStore
from parlay_bot.perpetuals.live_quotes import (
    PublicBestQuoteClient,
    QuoteUnavailable,
    quote_embed,
)
from parlay_bot.perpetuals.okx_history_recovery import OkxHistoryRecovery
from parlay_bot.perpetuals.options_surface import OptionsSurfaceRecorder
from parlay_bot.perpetuals.paper_ledger import PaperLedger
from parlay_bot.perpetuals.phemex_history_recovery import PhemexHistoryRecovery
from parlay_bot.perpetuals.pmus_calls import PmusCalls
from parlay_bot.perpetuals.pmus_catalog import PmusCatalogRecorder
from parlay_bot.perpetuals.pmus_gate import PmusGate
from parlay_bot.perpetuals.pmus_outcomes import PmusOutcomeSettler
from parlay_bot.perpetuals.pmus_target_calls import PmusTargetCalls
from parlay_bot.perpetuals.pmus_target_gate import PmusTargetGate
from parlay_bot.perpetuals.pmus_target_outcomes import (
    PmusTargetOutcomeSettler,
)
from parlay_bot.perpetuals.pmus_targets import (
    ASSETS as PMUS_TARGET_ASSETS,
)
from parlay_bot.perpetuals.pmus_targets import (
    SERIES_SPECS as PMUS_TARGET_SERIES_SPECS,
)
from parlay_bot.perpetuals.pmus_targets import PmusTargetsRecorder
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.perpetuals.pmus_weather import PmusWeatherRecorder
from parlay_bot.perpetuals.pmus_weather_calls import PmusWeatherCalls
from parlay_bot.perpetuals.pmus_weather_gate import PmusWeatherGate
from parlay_bot.perpetuals.pmus_weather_outcomes import (
    PmusWeatherOutcomeSettler,
)
from parlay_bot.perpetuals.polybolt_spot import (
    PolyBoltSpot,
    SpotReferenceRecorder,
)
from parlay_bot.perpetuals.polybolt_twap import PolyBoltTWAP
from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
from parlay_bot.perpetuals.pooled_model import PooledModelSet
from parlay_bot.perpetuals.profit_proof import ProspectiveQuoteProfitMonitor
from parlay_bot.perpetuals.regime2_model import Regime2ModelSet, is_regime2_document
from parlay_bot.perpetuals.runtime_health import RuntimeHealthMonitor
from parlay_bot.perpetuals.settlement_index import (
    IndexTick,
    SettlementIndexRecorder,
)
from parlay_bot.perpetuals.shadow_monitor import ShadowLearningMonitor
from parlay_bot.perpetuals.spike_watch import SpikeWatch
from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_gate import StockGate
from parlay_bot.perpetuals.stock_learner import StockLearner
from parlay_bot.perpetuals.stock_learner_v2 import StockLearnerV2
from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler
from parlay_bot.perpetuals.stock_thresholds import StockThresholdsRecorder
from parlay_bot.perpetuals.stream_quotes import StreamingBookHub
from parlay_bot.perpetuals.stream_shadow import SUPPORTED_VENUES, StreamShadowLedger
from parlay_bot.perpetuals.threshold_markets import ThresholdMarketsRecorder
from parlay_bot.perpetuals.threshold_outcomes import ThresholdOutcomeSettler
from parlay_bot.perpetuals.unattended_acceptance import unattended_acceptance_receipt
from parlay_bot.perpetuals.volcal_model import VolcalModelSet, is_volcal_document
from parlay_bot.perpetuals.xmarket_model import XmarketModelSet, is_xmarket_document
from parlay_bot.providers.errors import QuotaReserveReached
from parlay_bot.providers.oddspapi import OddsPapiClient
from parlay_bot.providers.owner_limits import OwnerLimitStore
from parlay_bot.providers.sportsgameodds import SportsGameOddsClient
from parlay_bot.research.candidate_registry import ResearchCandidateRegistry
from parlay_bot.research.database_integrity import (
    perpetual_evidence_backlog,
    sports_runtime_snapshot,
    sports_settlement_backlog,
    sports_settlement_exclusions,
)
from parlay_bot.research.dkex_reports import DKeXPublicReports
from parlay_bot.research.research_loop_driver import (
    DRIVER_TICK_SECONDS,
    drive_research_loop_tick,
)
from parlay_bot.research.sports_results import (
    ResultIntegrityError,
    SportsResultStore,
)
from parlay_bot.storage.catalog import MarketCatalogStore
from parlay_bot.storage.hot import PostgresHotStore, RelationalHotStore, SQLiteHotStore
from parlay_bot.storage.query_scope import (
    BACKGROUND_STATEMENT_TIMEOUT_MS,
    WATCHDOG_STATEMENT_TIMEOUT_MS,
    mark_background,
    run_background,
    statement_timeout,
)
from parlay_bot.storage.startup import initialize_with_dns_recovery

_LOG = logging.getLogger(__name__)
# Pause between the PMUS price-targets lane's per-series / per-asset
# captures: the gateway rate-limits rapid detail/BBO reads, so the
# targets collection loop paces at this cadence (see its docstring).
_PMUS_TARGETS_PACE_SECONDS = 0.35
# Optional bulk workers start after the post-restart burst (see _after_startup_burst).
STARTUP_QUIET_PERIOD = timedelta(minutes=5)


def _phase_sleep_seconds(
    offset_minutes: int, *, period_seconds: float = 30 * 60,
    now: datetime | None = None,
) -> float:
    """Seconds until the next wall-clock phase tick `offset_minutes` past
    each period boundary.

    Sleep-after-work loops drift by their work time every iteration, so
    two 30-minute loops with the same period wander into each other and
    into the :00/:30 perp cycles (the 2026-11-20 saturation clusters).
    Anchoring the sleep to the wall clock holds a fixed phase instead:
    the benefit warm runs at :07/:37, the Model Lab review at :17/:47.
    """
    instant = (now or datetime.now(UTC)).timestamp()
    offset = offset_minutes * 60
    return period_seconds - ((instant - offset) % period_seconds)

# Per-stage deadlines for the 5-minute perp cycle (_perp_loop). Each DB-heavy
# stage's deadline EXCEEDS the 60 s cycle statement timeout (mark_background):
# a statement parked on a lock aborts first, the thread returns promptly
# with QueryCanceled, and the stage deadline only catches non-DB hangs (a
# wedged thread, a hung compute step). If wait_for fired first on a DB
# stage, the orphan thread would keep running and could hold the collector
# lock or a row lock, so the next iteration's same stage would time out too
# until it clears. A timed-out stage is logged and skipped; the iteration
# still reaches the heartbeat. All values are hang bounds, not performance
# targets: a healthy cycle finishes every stage in seconds.
# Collect: venues run concurrently (semaphore 4), each venue's 4 assets are
# sequential at up to 12 s each, so the slowest all-blocked network phase
# is ~144 s before serial persists.
PERP_COLLECT_TIMEOUT_SECONDS = 180
PERP_ADVANCE_TIMEOUT_SECONDS = 95
PERP_SPIKES_TIMEOUT_SECONDS = 90
# Forecast: the outer cap on autonomous.cycle(); its inner per-stage
# deadlines are in parlay_bot.perpetuals.autonomous.
PERP_FORECAST_TIMEOUT_SECONDS = 240
PERP_INTEGRITY_TIMEOUT_SECONDS = 90
PERP_QUOTES_TIMEOUT_SECONDS = 120
# A healthy receipt sample takes seconds (census + a bounded holders
# walk); 600 s is far above that and well under the 30-minute cadence.
# The bound exists so a sample that never returns cannot park the
# receipt loop for the life of the process: on 2026-12-01 the stored
# receipt stream stopped for ~9 hours with no error anywhere, because
# the loop waited on a sample that never came back and no watchdog
# covered the worker.
MEMORY_RECEIPT_SAMPLE_TIMEOUT_S = 600


def _consume_abandoned_sample(future: asyncio.Future) -> None:
    """Retrieve an abandoned receipt sample's outcome so it is not
    reported as an unretrieved future exception: the timeout that
    abandoned it already left the durable warning."""
    if not future.cancelled():
        future.exception()


def build_hot_store(settings: Settings) -> RelationalHotStore:
    if settings.rival_storage_backend == "sqlite":
        return SQLiteHotStore(settings.rival_db_path)

    if settings.rival_database_url is None:
        raise RuntimeError(
            "RIVAL_DATABASE_URL is required when RIVAL_STORAGE_BACKEND=postgres"
        )
    return PostgresHotStore(settings.rival_database_url.get_secret_value())


def next_collection_delay(
    now: datetime, interval_seconds: int, *, settle_seconds: int = 15,
) -> float:
    """Schedule collection after the next UTC candle boundary, without drift.

    The existing collector is still read-only, sequential and rate limited.
    Scheduling is anchored to UTC, not to how long 30 venue calls happened
    to take during the previous poll.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("clock must be timezone-aware")
    if interval_seconds < 60 or not 0 <= settle_seconds < interval_seconds:
        raise ValueError("invalid bar schedule")
    timestamp = now.timestamp()
    boundary = (int(timestamp // interval_seconds) + 1) * interval_seconds
    return max(0.01, boundary + settle_seconds - timestamp)


def candidate_import_delay(*, backlog: bool, failed: bool = False) -> int:
    """Bound Drive reads while keeping new trained models discoverable.

    Progress through already verified pagination pages much faster than the
    former fixed six-hour sleep; never redownload in a tight retry loop.
    """
    return 300 if failed else 900 if backlog else 3600


async def _resolve_closed_pm_reference(quotes, reader, notice, *, now: datetime) -> bool:
    """Store one just-closed Polymarket contract's published price-to-beat.

    Gamma publishes ``eventMetadata.priceToBeat`` only after the window
    closes (measured live 2026-11-19: absent at every in-window poll,
    first present ~20-140s after close), so the in-window notices the
    convergence collector records never carry it -- the production
    proof after PR #707 landed Kalshi references 134/134 but
    Polymarket 0/112. One dedicated fetch per contract, bounded by the
    caller to the minutes after close and skipped once a level is
    stored, resolves the venue's own published figure for that exact
    market. Returns True when the contract's reference is stored (by
    this call or an earlier one); False while Gamma has not published
    it yet, so the caller retries on its normal cadence.
    """
    stored = await asyncio.to_thread(
        quotes.reference_level_for, "polymarket", notice.slug)
    if stored is not None:
        return True
    level = await reader.published_price_to_beat(notice.slug)
    if level is None:
        return False
    await asyncio.to_thread(
        quotes.record_reference,
        venue="polymarket", asset=notice.asset, contract_id=notice.slug,
        window_open=notice.issued, window_close=notice.expires,
        reference_level=level, resolved_at=now)
    return True


class RivalDiscordClient(discord.Client):
    def __init__(self, settings: Settings) -> None:
        # Guilds is a non-privileged gateway intent needed for guild state,
        # command sync, and channel context. Members and message content
        # remain disabled: RivaL does not need those permissions.
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.settings = settings
        self._boot_at = datetime.now(UTC)
        # Warning/error digest for the status card (RAM only, redacted).
        self.problem_log = error_log.install()
        self._status_task: asyncio.Task[None] | None = None
        self._benefit_task: asyncio.Task[None] | None = None
        self._loop_watch_task: asyncio.Task[None] | None = None
        self._memory_task: asyncio.Task[None] | None = None
        self._stack_sampler_task: asyncio.Task[None] | None = None
        self._container_census_task: asyncio.Task[None] | None = None
        self._board_receipt_task: asyncio.Task[None] | None = None
        self._context_task: asyncio.Task[None] | None = None
        self._records_task: asyncio.Task[None] | None = None
        self._kalshi_updown_task: asyncio.Task[None] | None = None
        self.kalshi_updown = None
        self._target_line_task: asyncio.Task[None] | None = None
        self._target_line_desk_task: asyncio.Task[None] | None = None
        self.target_line_calls = None
        # Convergence collector: the latest 15m Polymarket notice per
        # contract, kept past its close so the loop can resolve the
        # price-to-beat Gamma publishes only after the window ends.
        self._convergence_pm_windows: dict[str, object] = {}
        self.liquidity_last_bucket: str | None = None
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self._on_app_command_error

        self.store = build_hot_store(settings)
        initialize_with_dns_recovery(self.store)
        self.health_monitor = RuntimeHealthMonitor(self.store)
        memory = host_memory.snapshot()
        self._memory_pressure_last = memory.pressure
        self._last_oom_kills = memory.oom_kills
        _LOG.info("RivaL boot memory %s", memory.detail)
        self._health_task: asyncio.Task[None] | None = None
        self._health_restarts: dict[str, list[datetime]] = {}
        self._health_acceptance_seen = False
        # (computed_at, receipt): the acceptance join is evidence, not an
        # alarm, so one read per 15 minutes is enough for every consumer.
        self._acceptance_cache: tuple[datetime, dict] | None = None
        self._acceptance_task: asyncio.Future[dict] | None = None
        self._acceptance_log_task: asyncio.Future[None] | None = None
        # The 7-day challenger aggregate, run beside the watchdog pass.
        self._regression_task: asyncio.Future[None] | None = None
        self._database_diagnostic_task: asyncio.Future | None = None
        self._database_diagnostic_checked_at: datetime | None = None
        self._database_diagnostic_faults: dict[str, str] = {}
        _LOG.info(
            "RivaL operational storage initialized (backend=%s)",
            self.store.database.backend,
        )
        # Private bot: every command, button and modal is owner-only.
        self.owner_gate = OwnerGate(self, settings.rival_owner_user_ids)
        self.heartbeat: HealthchecksHeartbeat | None = (
            HealthchecksHeartbeat(
                settings.rival_healthchecks_ping_url.get_secret_value(), self.store,
            )
            if settings.rival_healthchecks_ping_url is not None else None
        )
        self._heartbeat_task: asyncio.Task[None] | None = None
        self.registry = JurisdictionRegistry(verified_us_sportsbooks())
        self.zip_resolver = ZipStateResolver()
        self.location_service = LocationOnboardingService(
            store=self.store,
            registry=self.registry,
            zip_resolver=self.zip_resolver,
        )
        self.market_catalog = MarketCatalogStore(self.store)
        self.parlay_builder = ParlayBuilder(
            store=self.store,
            registry=self.registry,
            catalog=self.market_catalog,
        )

        self.sports_refresh_status = 'Not attempted in this process'
        self.sports_refresh_checked_at: datetime | None = None
        self.current_provider: SportsGameOddsClient | None = None
        self.current_collector: CurrentBoardCollector | None = None
        if settings.rival_sports_background_enabled and settings.sportsgameodds_api_key is not None:
            self.current_provider = SportsGameOddsClient(
                settings.sportsgameodds_api_key.get_secret_value(),
                base_url=settings.sportsgameodds_base_url,
                monthly_entity_reserve=settings.sportsgameodds_monthly_entity_reserve,
                owner_limits=OwnerLimitStore(self.store),
            )
            self.current_collector = CurrentBoardCollector(
                client=self.current_provider,
                store=self.store,
                league_ids=self._csv_tuple(settings.rival_current_leagues),
                bookmaker_ids=self._csv_tuple(settings.rival_current_bookmakers),
                refresh_interval=timedelta(seconds=settings.rival_current_refresh_seconds),
                event_limit=settings.rival_current_event_limit,
                max_pages=settings.rival_current_max_pages,
            )

        self.oddspapi_provider: OddsPapiClient | None = None
        self.oddspapi_collector: OddsPapiCurrentCollector | None = None
        if settings.rival_sports_background_enabled and settings.oddspapi_api_key is not None:
            self.oddspapi_provider = OddsPapiClient(
                settings.oddspapi_api_key.get_secret_value(),
                base_url=settings.oddspapi_base_url,
                quota_reserve=settings.oddspapi_quota_reserve,
                account_cache_seconds=settings.oddspapi_account_cache_seconds,
                owner_limits=OwnerLimitStore(self.store),
            )
            self.oddspapi_collector = OddsPapiCurrentCollector(
                client=self.oddspapi_provider, store=self.store,
                refresh_interval=timedelta(seconds=settings.rival_current_refresh_seconds),
            )

        self.the_odds_api_collector: TheOddsApiCollector | None = None
        if settings.rival_sports_background_enabled and settings.the_odds_api_key is not None:
            self.the_odds_api_collector = TheOddsApiCollector(
                api_key=settings.the_odds_api_key.get_secret_value(), store=self.store,
            )

        if not settings.rival_sports_background_enabled:
            _LOG.info(
                "RivaL sports background DISABLED; crypto market collection "
                "and predictions continue independently"
            )

        # Enable archive and perpetual cold copies automatically once the
        # private bot-owned Drive OAuth + boundary IDs are fully configured.
        # Partial/missing credentials never interrupt Discord or imply success.
        has_drive_config = all((
            settings.rival_drive_root_folder_id,
            settings.rival_drive_history_folder_id,
            settings.rival_drive_manifests_folder_id,
            settings.rival_drive_staging_folder_id,
            settings.rival_drive_oauth_client_id,
            settings.rival_drive_oauth_client_secret,
            settings.rival_drive_oauth_refresh_token,
        ))
        archive_settings = settings
        # An operator's explicit RIVAL_ARCHIVE_ENABLED=false is a decision,
        # not a default: autostart only fills in when the value is unset.
        archive_explicit = "rival_archive_enabled" in settings.model_fields_set
        if (
            settings.rival_archive_autostart_when_configured
            and has_drive_config
            and not settings.rival_archive_enabled
            and not archive_explicit
        ):
            archive_settings = settings.model_copy(update={
                "rival_archive_enabled": True,
                "rival_perp_archive_enabled": True,
            })
            _LOG.info("RivaL private Drive archiving auto-configured; "
                      "remote authorization remains subject to actual upload checks")
        elif has_drive_config and not settings.rival_archive_enabled and archive_explicit:
            _LOG.warning("RivaL cold archive OFF: RIVAL_ARCHIVE_ENABLED=false is set "
                         "explicitly, so autostart is not applied")
        self._sports_task: asyncio.Task[None] | None = None
        self.sports_results = (
            SportsResultStore(self.store) if self.current_provider is not None
            else None
        )
        if self.current_collector is not None:
            self.current_collector.results = self.sports_results
        self._sports_results_task: asyncio.Task[None] | None = None
        self.command_synced_at: datetime | None = None
        self.command_sync_count = 0
        self.discord_ready_at: datetime | None = None
        # The archive is optional: a misconfiguration must not stop the bot
        # from starting (it used to raise here, before Discord login, and
        # Discloud restarted straight back into the same crash).
        try:
            self.archive_runtime: ColdArchiveRuntime | None = build_cold_archive_runtime(
                archive_settings,
                store=self.store,
            )
        except RuntimeError as exc:
            # The message names missing setting keys only, never values.
            _LOG.error("RivaL cold archive not started: %s", exc)
            self.archive_runtime = None
        self._archive_task: asyncio.Task[None] | None = None
        # Keep the offline candidate reader separate from the working
        # hourly archive uploader. A blocked models folder MUST NOT stop
        # normal PostgreSQL->Drive cold archive writes.
        self.research_drive: GoogleDriveArchiveClient | None = None
        if (
            self.archive_runtime is not None
            and settings.rival_drive_models_folder_id
        ):
            self.research_drive = GoogleDriveArchiveClient(
                client_id=str(settings.rival_drive_oauth_client_id),
                client_secret=settings.rival_drive_oauth_client_secret.get_secret_value(),
                refresh_token=settings.rival_drive_oauth_refresh_token.get_secret_value(),
                folders=DriveArchiveFolders(
                    root=str(settings.rival_drive_root_folder_id),
                    history=str(settings.rival_drive_history_folder_id),
                    manifests=str(settings.rival_drive_manifests_folder_id),
                    staging=str(settings.rival_drive_staging_folder_id),
                    models=str(settings.rival_drive_models_folder_id),
                    reports=None,
                ),
                chunk_size_bytes=settings.rival_archive_chunk_mib * 1024 * 1024,
            )
        self.offline_registry: ResearchCandidateRegistry | None = (
            ResearchCandidateRegistry(self.store)
            if self.research_drive is not None else None
        )
        self.research_loop_drive: GoogleDriveArchiveClient | None = None
        if self.research_drive is not None and settings.rival_drive_reports_folder_id:
            from parlay_bot.research.publish import _drive

            try:
                self.research_loop_drive = _drive(settings)
            except (RuntimeError, ValueError) as exc:
                _LOG.warning("RivaL research loop Drive configuration is invalid (%s)",
                             type(exc).__name__)
        elif settings.rival_research_loop_enabled:
            _LOG.warning("RivaL research loop needs the private Drive models and reports folders")
        self.candidate_sync_checked_at: datetime | None = None
        self.candidate_sync_status = (
            "pending_first_verified_drive_read"
            if self.offline_registry is not None
            else "not_configured_or_no_models_folder"
        )
        self._candidate_task: asyncio.Task[None] | None = None
        # Resume older verified-model pages across bounded archive cycles.
        # Starting every scan at newest used to starve all but 120 models.
        self._candidate_inventory_cursor: str | None = None

        # No extra account is needed: two public, read-only feeds start
        # automatically with the existing PostgreSQL Discord deployment.
        self.perp_collector: PerpetualMarketCollector | None = None
        if (
            settings.rival_perp_collection_enabled
            and settings.rival_storage_backend == "postgres"
        ):
            self.perp_collector = PerpetualMarketCollector(
                store=self.store,
                assets=self._csv_tuple(settings.rival_perp_collection_assets),
                bars=settings.rival_perp_collection_bars,
            )
        self._perp_task: asyncio.Task[None] | None = None
        self.history_auditor: SixMonthQualityAudit | None = (
            SixMonthQualityAudit(self.perp_collector.market)
            if self.perp_collector is not None and settings.rival_history_audit_enabled
            else None
        )
        self.history_recovery: GateHistoryRecovery | None = (
            GateHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.kucoin_history_recovery: KucoinHistoryRecovery | None = (
            KucoinHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.bitget_history_recovery: BitgetHistoryRecovery | None = (
            BitgetHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.okx_history_recovery: OkxHistoryRecovery | None = (
            OkxHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.hyperliquid_history_recovery: HyperliquidHistoryRecovery | None = (
            HyperliquidHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.deribit_history_recovery: DeribitHistoryRecovery | None = (
            DeribitHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.lighter_history_recovery: LighterHistoryRecovery | None = (
            LighterHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.dydx_history_recovery: DydxHistoryRecovery | None = (
            DydxHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.phemex_history_recovery: PhemexHistoryRecovery | None = (
            PhemexHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self.binance_history_recovery: BinanceHistoryRecovery | None = (
            BinanceHistoryRecovery(
                self.perp_collector.market, assets=self.perp_collector.assets,
            )
            if self.perp_collector is not None
            and settings.rival_history_recovery_enabled else None
        )
        self._history_task: asyncio.Task[None] | None = None
        if self.perp_collector is not None:
            # The AI researcher reads the SAME screened model registry and
            # six-month quality auditor as RivaL's mathematical features.
            # These are metadata readers, not model-promotion permissions.
            self.perp_collector.market.research_candidate_registry = self.offline_registry
            self.perp_collector.market.research_history_auditor = self.history_auditor
        self.shadow_monitor: ShadowLearningMonitor | None = (
            ShadowLearningMonitor(self.store)
            if self.perp_collector is not None and settings.rival_shadow_learning_enabled
            else None
        )
        self.forward_audit: ForwardAccuracyMonitor | None = (
            ForwardAccuracyMonitor(self.perp_collector.market)
            if self.shadow_monitor is not None and self.perp_collector is not None
            else None
        )
        self._shadow_task: asyncio.Task[None] | None = None
        self._live_stream_task: asyncio.Task[None] | None = None
        if self.perp_collector is not None:
            # Read the already-persisted, genuinely future-settled mathematical
            # score; RivaL's model and promotion remain authoritative.
            self.perp_collector.market.research_forward_auditor = self.forward_audit
        # Reuse collected candles for persistent observational spike detection.
        self.spike_watch: SpikeWatch | None = (
            SpikeWatch(self.perp_collector.market)
            if self.perp_collector is not None else None
        )
        if self.perp_collector is not None:
            self.perp_collector.market.research_spike_watcher = self.spike_watch
        self._research_loop_task: asyncio.Task[None] | None = None
        self.autonomous: AutonomousResearch | None = (
            AutonomousResearch(
                self.perp_collector.market,
                venues=tuple(self.perp_collector.providers),
                assets=self.perp_collector.assets,
            )
            if self.forward_audit is not None and self.perp_collector is not None
            else None
        )

        self.public_quotes = PublicBestQuoteClient()
        self.live_stream: StreamingBookHub | None = (
            StreamingBookHub(assets=tuple(
                asset for asset in self.perp_collector.assets
                if asset in ("BTC", "ETH", "SOL", "XRP")
            ))
            if self.perp_collector is not None and settings.rival_stream_enabled
            else None
        )
        self.public_quotes.stream_hub = self.live_stream
        self.stream_shadow: StreamShadowLedger | None = (
            StreamShadowLedger(self.store) if self.live_stream is not None else None
        )
        self._stream_shadow_task: asyncio.Task[None] | None = None
        # Issue #295: 5-minute spread/depth/trade-flow record from the same
        # public streams. Raw ticks stay in RAM; only bucket rows are stored.
        self.liquidity_recorder: LiquidityRecorder | None = None
        self.liquidity_store: LiquidityStore | None = None
        if self.live_stream is not None:
            self.liquidity_recorder = LiquidityRecorder(assets=self.live_stream.assets)
            self.live_stream.recorder = self.liquidity_recorder
            self.liquidity_store = LiquidityStore(self.store)
        self._liquidity_task: asyncio.Task[None] | None = None
        # Redundant momentum-notification delivery was retired; streaming
        # books still feed forward research and quote provenance.
        self.quote_profit = (
            ProspectiveQuoteProfitMonitor(self.store)
            if self.forward_audit is not None else None
        )
        self.paper_ledger = PaperLedger(self.store)
        self.direction_targets = DirectionTargetService(
            bot=self,
            market=self.perp_collector.market if self.perp_collector else None,
            store=DirectionTargetStore(self.store),
        )
        self._target_task: asyncio.Task[None] | None = None
        self.auto_hunt = AutoHuntService(
            bot=self,
            market=self.perp_collector.market if self.perp_collector else None,
            quotes=self.public_quotes, store=AutoHuntStore(self.store),
            stream_shadow=self.stream_shadow,
            # Retired duplicated alert DMs must never promise delivery.
            # Single-card Polymarket and forecast tracking remain available.
            alerts_enabled=False,
        )
        self.polymarket_research = PolymarketResearch(self.store)
        self.auto_hunt.contract_research = self.polymarket_research
        self.auto_hunt.composed_callmaker = bool(
            self.settings.rival_composed_engine_callmaker)
        # Composed-call DM signals (2026-12-24, owner-ordered): the
        # polymarket tier's DMs carry the composed engine's calls.
        # The gate is the dedicated flag ANDed with the callmaker
        # flag — the DMs present the engine's calls only while the
        # engine is the presented call-maker. The retired forecast
        # alerts gate above stays exactly as it is.
        self.auto_hunt.composed_dm_enabled = bool(
            self.settings.rival_composed_call_dm_enabled
            and self.settings.rival_composed_engine_callmaker)
        # Price-target call DM signals (2026-12-24, owner-ordered):
        # the polymarket tier's DMs also carry the PMUS target
        # family's calls. The gate is the dedicated flag ANDed
        # with the targets lane's own enable + issuance flags —
        # the DMs present the family's calls only while the lane
        # is live and issuing. Independent of the composed-call
        # gate above; either path can stop without the other.
        self.auto_hunt.target_dm_enabled = bool(
            self.settings.rival_target_call_dm_enabled
            and self.settings.rival_pmus_targets_enabled
            and self.settings.rival_pmus_targets_issuance_enabled)
        if self.perp_collector is not None:
            from parlay_bot.perpetuals.polymarket_pooled import PolymarketPooledForecaster
            self.polymarket_research.learner.pooled_forecaster = PolymarketPooledForecaster(
                self.perp_collector.market, self._pooled_model_set(),
            )
        def secret_value(value):
            return value.get_secret_value() if value is not None else None
        self.polybolt = PolyBoltTWAP(
            api_key=secret_value(settings.polymarket_clob_api_key),
            secret=secret_value(settings.polymarket_clob_api_secret),
            passphrase=secret_value(settings.polymarket_clob_api_passphrase),
            chainlink_api_key=secret_value(settings.chainlink_api_key),
        )
        self._polybolt_task: asyncio.Task[None] | None = None
        # Settlement-index recording for the fair-value pre-test: persist
        # the TWAP ticks PolyBolt already receives (and, below, Kalshi's
        # BRTI stream) so the settlement series exist when the evaluator
        # runs. Collection only -- each recorder stays inert while its
        # gate is off, and empty while no ticks arrive.
        self.settlement_index = SettlementIndexRecorder(
            self.store,
            throttle_seconds=settings.rival_settlement_index_seconds,
        )
        if settings.rival_polybolt_recorder_enabled:
            def _record_polybolt_tick(tick) -> None:
                self.settlement_index.note(IndexTick(
                    venue="polymarket", asset=tick.asset,
                    source_at=tick.observed_at, received_at=tick.received_at,
                    value=tick.price, avg_60s=None,
                    receipt_sha256=tick.receipt_sha256,
                ))
            self.polybolt.tick_sink = _record_polybolt_tick
        # Shadow spot reference (2026-12-30): a second PolyBolt
        # connection carrying the Pyth spot stream, recorded to its
        # own table for basis measurement. Collection only -- no
        # live path reads it, and it is never a settlement or
        # strike source (see polybolt_spot's module docstring).
        self.polybolt_spot = PolyBoltSpot(
            api_key=secret_value(settings.polymarket_clob_api_key),
            secret=secret_value(settings.polymarket_clob_api_secret),
            passphrase=secret_value(settings.polymarket_clob_api_passphrase),
        )
        self._polybolt_spot_task: asyncio.Task[None] | None = None
        self.spot_ref_recorder = SpotReferenceRecorder(
            self.store,
            throttle_seconds=settings.rival_settlement_index_seconds,
        )
        if settings.rival_polybolt_spot_enabled:
            self.polybolt_spot.tick_sink = self.spot_ref_recorder.note
        self._settlement_index_task: asyncio.Task[None] | None = None
        self.kalshi_brti = KalshiBRTI(
            key_id=secret_value(settings.kalshi_api_key_id),
            private_key_pem=secret_value(settings.kalshi_api_private_key),
            tick_sink=(self.settlement_index.note
                       if settings.rival_kalshi_brti_enabled else None),
        )
        self._kalshi_brti_task: asyncio.Task[None] | None = None
        # Forward collection for the N1 options-implied pre-test
        # (amendment 2026-11-19): hourly Deribit surface + Polymarket
        # threshold-market snapshots from public APIs, so the test's
        # sample accrues live -- the historical surface archive is
        # paid-only. The Kalshi threshold recorder joins them: the
        # exploratory arm's historical-archive fallback has a moving
        # coverage cutoff, so its markets accrue live too. Collection
        # only; each recorder stays inert while its gate is off.
        self.options_surface = OptionsSurfaceRecorder(self.store)
        self.threshold_markets = ThresholdMarketsRecorder(self.store)
        self.kalshi_thresholds = KalshiThresholdsRecorder(self.store)
        # Settled outcomes for the same estate (sweep fix 2026-11-24):
        # the G-C candidates were unmeasurable because nothing
        # recorded how threshold markets settled. Recording only.
        self.threshold_outcomes = ThresholdOutcomeSettler(self.store)
        self._n1_collection_task: asyncio.Task[None] | None = None
        # Stock prediction-markets lane, slice 1 (2026-12-01): shadow
        # collection only -- Kalshi/Polymarket stock daily markets and
        # Yahoo underlying levels on the hybrid session grid. Silent:
        # no issuance, no grading, no Discord output.
        self.stock_thresholds = StockThresholdsRecorder(self.store)
        # Slice 2: baseline issuance (shadow-recorded), venue-result
        # grading, and the evaluation-only stock gate (no promotion
        # effect). Driven inside the stock collection loop below.
        self.stock_calls = StockCalls(self.store)
        self.stock_outcomes = StockOutcomeSettler(self.store)
        self.stock_gate = StockGate(self.store)
        # Self-learning challenger (shadow only): mirrors baseline
        # windows into its own tables and updates itself from the
        # baseline's venue grades. No live behavior or gate effect.
        self.stock_learner = StockLearner(self.store)
        # Second-generation challenger (shadow only, 2026-12-30):
        # shrunk-gap recalibrator built from the Phase 1
        # measurements. Mirrors the same baseline windows into
        # its OWN tables alongside v1 (v1 keeps running
        # untouched) and updates itself from the same grades.
        # No live behavior or gate effect; its gate count starts
        # fresh from its first shadow day.
        self.stock_learner_v2 = StockLearnerV2(self.store)
        # Call-source switch machinery (2026-12-10): per-scope
        # source resolution + automatic fallback for a future
        # learner promotion. Disarmed unless the
        # rival_stock_call_source setting names a learner scope;
        # with the default empty setting it is never consulted by
        # the loop and touches nothing.
        from parlay_bot.perpetuals.stock_source import StockCallSource

        self.stock_source = StockCallSource(
            self.store, self.settings.rival_stock_call_source)
        self._stock_collection_task: asyncio.Task[None] | None = None
        # Polymarket US Up/Down lane, slice 1 (2026-12-01): shadow
        # collection only -- crypto/oil/gas Up/Down markets and
        # Coinbase/Yahoo underlying proxies on rolling windows.
        # Silent: no issuance, no grading, no Discord output.
        self.pmus_updown = PmusUpDownRecorder(self.store)
        self._pmus_collection_task: asyncio.Task[None] | None = None
        # Slice 2: baseline issuance (shadow-recorded), venue-result
        # grading, and the evaluation-only PMUS gate (no promotion
        # effect). Driven inside the PMUS collection loop below.
        self.pmus_calls = PmusCalls(self.store)
        self.pmus_outcomes = PmusOutcomeSettler(self.store)
        self.pmus_gate = PmusGate(self.store)
        # Polymarket US weather lane, slice 4 wiring (2026-12-01):
        # daily high/low collection (gateway + NWS forecasts), baseline
        # issuance (pmus-weather-baseline-v1, 07:00-11:00 ET the day
        # before the market's local date), venue-published grading, and
        # the evaluation-only weather gate (no promotion effect).
        # Driven inside the weather collection loop below.
        self.pmus_weather = PmusWeatherRecorder(self.store)
        self.pmus_weather_calls = PmusWeatherCalls(self.store)
        self.pmus_weather_outcomes = PmusWeatherOutcomeSettler(self.store)
        self.pmus_weather_gate = PmusWeatherGate(self.store)
        self._pmus_weather_collection_task: asyncio.Task[None] | None = None
        # Polymarket US crypto price-targets lane, slice 5 wiring
        # (2026-12-01): one-touch target collection (gateway) plus
        # the Deribit options surface the baseline calibrates from,
        # baseline issuance (pmus-target-baseline-v1), venue-published
        # grading, and the evaluation-only targets gate (no promotion
        # effect). Driven inside the targets collection loop below.
        self.pmus_targets = PmusTargetsRecorder(self.store)
        self.pmus_target_calls = PmusTargetCalls(self.store)
        self.pmus_target_outcomes = PmusTargetOutcomeSettler(self.store)
        self.pmus_target_gate = PmusTargetGate(self.store)
        self._pmus_targets_collection_task: asyncio.Task[None] | None = None
        # Polymarket US full-catalog recorder (record-only warehouse,
        # 2026-12-01): hourly listing sweeps snapshot every open
        # market the lanes above do not already cover, tiered by
        # time to end, plus venue-published outcome read-back. No
        # calls, no issuance, no grading, no gate, no Discord output.
        # Driven inside the catalog collection loop below.
        self.pmus_catalog = PmusCatalogRecorder(self.store)
        self._pmus_catalog_collection_task: asyncio.Task[None] | None = None
        self.kalshi_forward = KalshiForwardResearch(self.store)
        self.kalshi_browser = KalshiCryptoBrowser(forward=self.kalshi_forward)
        # Owner-triggered personal-only reference; never feed to AI,
        # learning, persistence, or automatic prediction collectors.
        self.cdna_personal = CDNAPersonalReader()
        self._kalshi_research_task: asyncio.Task[None] | None = None
        self.polymarket_board = LivePolymarketBoardService(
            bot=self,
            store=LivePolymarketBoardStore(self.store),
            reader=self.auto_hunt.polymarket,
            market=self.perp_collector.market if self.perp_collector else None,
            research=self.polymarket_research,
            callmaker=bool(self.settings.rival_composed_engine_callmaker),
        )
        self._poly_board_task: asyncio.Task[None] | None = None
        # Live model watch posts (Detailed Research -> Watch live).
        from parlay_bot.discord_app.model_watch import ModelWatchService
        self.model_watch = ModelWatchService(self, self.store)
        # Opt-in channel research cards for real exchange/contract forecasts.
        # Separate bounded refresh, never a duplicate alert/DM producer.
        from parlay_bot.discord_app.call_board import CallBoardService
        self.call_board = CallBoardService(
            self, self.store,
            self.perp_collector.market if self.perp_collector is not None else None,
            polymarket=self.polymarket_board, kalshi=self.kalshi_browser,
            kalshi_forward=self.kalshi_forward,
        )
        self._call_board_task: asyncio.Task[None] | None = None
        self._model_watch_task: asyncio.Task[None] | None = None
        self._model_lab_task: asyncio.Task[None] | None = None
        self._retention_task: asyncio.Task[None] | None = None
        self._poly_research_task: asyncio.Task[None] | None = None
        self._poly_trigger_task: asyncio.Task[None] | None = None
        # Locked test of the Up/Down price formula vs Polymarket's price.
        from parlay_bot.perpetuals.polymarket_formula_test import FormulaTest
        from parlay_bot.perpetuals.spot_reference import SpotReference
        self.formula_test = FormulaTest(self.store)
        self.spot_reference = SpotReference()
        self.polymarket_board.formula = self.formula_test
        self._formula_task: asyncio.Task[None] | None = None
        self._convergence_task: asyncio.Task[None] | None = None

        self._register_commands()

    @staticmethod
    def _csv_tuple(value: str) -> tuple[str, ...]:
        return tuple(item.strip() for item in value.split(",") if item.strip())

    def _build_guided_home(self, owner_id: int) -> GuidedHome:
        """One fresh private menu for a user; shared by /rival and the
        stale-menu fallback so a recovered menu is built identically."""
        collector = self.perp_collector

        def research_factory(owner_id: int) -> ResearchDashboard:
            return ResearchDashboard(
                owner_id=owner_id,
                market=collector.market if collector is not None else None,
                venues=tuple(collector.providers) if collector is not None else (),
                shadow_enabled=self.shadow_monitor is not None,
                target_service=self.direction_targets,
            )

        return GuidedHome(
            owner_id=owner_id,
            location=self.location_service,
            builder=self.parlay_builder,
            collector=self.current_collector,
            refresh_sports=self._request_sports_refresh,
            market=collector.market if collector is not None else None,
            targets=self.direction_targets,
            call_board=self.call_board,
            auto_hunt=self.auto_hunt,
            paper=self.paper_ledger,
            quotes=self.public_quotes,
            profit=self.quote_profit,
            research_factory=research_factory,
            stream_shadow=self.stream_shadow,
            multi=self.autonomous.multi if self.autonomous is not None else None,
            venues=tuple(collector.providers) if collector is not None else (),
            training_status=self.training_status,
            polymarket_status=self.polymarket_learning_status,
            contest_models=self.polymarket_board.contest_models,
            dkex_status=DKeXPublicReports(self.store).summary,
            kalshi=self.kalshi_browser,
            kalshi_status=self.kalshi_forward.summary,
            cdna_personal=self.cdna_personal,
        )

    def _build_research_dashboard(self, owner_id: int) -> ResearchDashboard:
        collector = self.perp_collector
        return ResearchDashboard(
            owner_id=owner_id,
            market=collector.market if collector is not None else None,
            venues=tuple(collector.providers) if collector is not None else (),
            shadow_enabled=self.shadow_monitor is not None,
            target_service=self.direction_targets,
            watch_service=self.model_watch if collector is not None else None,
        )

    def _build_data_dashboard(self, owner_id: int) -> MarketDataDashboard:
        collector = self.perp_collector
        return MarketDataDashboard(
            owner_id=owner_id,
            market=collector.market if collector is not None else None,
            venues=tuple(collector.providers) if collector is not None else (),
            assets=collector.assets if collector is not None else (),
            interval_seconds=self.settings.rival_perp_collection_seconds,
            enabled=collector is not None,
        )

    def _register_commands(self) -> None:
        # Three obvious shortcuts plus one optional tools namespace.
        # All legacy operations remain available; ordinary users navigate
        # /rival instead of being shown twenty competing global commands.
        tools_group = app_commands.Group(
            name="rival-tools",
            description="Optional advanced features. Use /rival for the easy menu.",
        )
        @self.tree.command(
            name="rival",
            description="Open RivaL's simple private home: sports, crypto, practice and help.",
        )
        async def rival(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            home = self._build_guided_home(interaction.user.id)
            await interaction.edit_original_response(
                embed=await home.render(), view=home,
            )

        @self.tree.command(
            name="stocks",
            description="Show today's stock prediction markets and the baseline's PROVING record.",
        )
        async def stocks(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            view = None
            try:
                data = await asyncio.wait_for(
                    asyncio.to_thread(
                        read_stock_panel, self.store,
                        datetime.now(UTC)),
                    timeout=10)
                embed = build_stock_embed(data)
                view = StockPanelView(
                    self.store, user_id=interaction.user.id)
            except Exception:  # noqa: BLE001 - never reveal backend details
                _LOG.exception("RivaL stock panel rendering failed")
                embed = discord.Embed(
                    title="⏳ Stock panel temporarily unavailable",
                    description=(
                        "Today's stock prediction-market evidence could "
                        "not be verified. No trade instruction was "
                        "issued."
                    ),
                    color=discord.Color.orange(),
                )
            try:
                await interaction.edit_original_response(
                    embed=embed, view=view)
            except (discord.NotFound, discord.HTTPException):
                _LOG.warning("RivaL stock panel response expired")

        @self.tree.command(
            name="line",
            description="Give RivaL a target line + settle time: get a call or an honest no-call.",
        )
        @app_commands.describe(
            coin="The coin the line is on",
            line="Your target line (a price, e.g. 97500)",
            settle="When it settles: 30m, 2h, 4:00 PM, or a full date + time",
            market="Optional: a Polymarket market link/slug or a Kalshi ticker",
        )
        @app_commands.choices(
            coin=[
                app_commands.Choice(name="Bitcoin (BTC)", value="BTC"),
                app_commands.Choice(name="Ethereum (ETH)", value="ETH"),
                app_commands.Choice(name="Solana (SOL)", value="SOL"),
                app_commands.Choice(name="XRP", value="XRP"),
            ],
        )
        async def line_call(
            interaction: discord.Interaction,
            coin: app_commands.Choice[str],
            line: float,
            settle: str,
            market: str | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not self.settings.rival_target_line_calls_enabled:
                await interaction.edit_original_response(
                    content="Target-line calls are switched off right now.")
                return
            from parlay_bot.perpetuals.target_line_calls import (
                parse_settle,
            )

            try:
                settle_at = parse_settle(
                    settle, now=datetime.now(UTC))
            except ValueError as exc:
                await interaction.edit_original_response(content=str(exc))
                return
            if settle_at <= datetime.now(UTC):
                await interaction.edit_original_response(
                    content="That settle time has already passed — "
                            "give one in the future.")
                return
            try:
                result = await asyncio.wait_for(
                    self._target_line_engine().request_call(
                        asset=coin.value, line=line,
                        settle_at=settle_at, market_text=market),
                    timeout=30)
                embed = discord.Embed(
                    title=f"🎯 Target line — {coin.value}",
                    description="\n".join(result["card"]),
                    color=(discord.Color.green()
                           if result["decision"] == "call"
                           else discord.Color.orange()),
                )
                embed.set_footer(
                    text="Logged and graded at settle time on the "
                         "owner-line record. Calls only — nothing "
                         "is placed.")
            except ValueError as exc:
                await interaction.edit_original_response(content=str(exc))
                return
            except Exception:  # noqa: BLE001 - never reveal backend details
                _LOG.exception("RivaL target-line call failed")
                embed = discord.Embed(
                    title="⏳ Target-line call unavailable",
                    description=(
                        "The live price read could not be completed. "
                        "No call was made and nothing was logged as "
                        "one."
                    ),
                    color=discord.Color.orange(),
                )
            try:
                await interaction.edit_original_response(embed=embed)
            except (discord.NotFound, discord.HTTPException):
                _LOG.warning("RivaL target-line response expired")

        @self.tree.command(
            name="pmus",
            description="Show the Polymarket US Up/Down lane and its PROVING record.",
        )
        async def pmus(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                data = await asyncio.wait_for(
                    asyncio.to_thread(
                        read_pmus_panel, self.store,
                        datetime.now(UTC)),
                    timeout=10)
                embed = build_pmus_embed(data)
            except Exception:  # noqa: BLE001 - never reveal backend details
                _LOG.exception("RivaL PMUS panel rendering failed")
                embed = discord.Embed(
                    title="⏳ PMUS panel temporarily unavailable",
                    description=(
                        "The Polymarket US Up/Down evidence could "
                        "not be verified. No trade instruction was "
                        "issued."
                    ),
                    color=discord.Color.orange(),
                )
            try:
                await interaction.edit_original_response(embed=embed)
            except (discord.NotFound, discord.HTTPException):
                _LOG.warning("RivaL PMUS panel response expired")

        @self.tree.command(
            name="rival-signal",
            description="Show a fresh crypto UP/DOWN watch or explain why no signal qualifies.",
        )
        @app_commands.choices(
            coin=[
                app_commands.Choice(name="Bitcoin (BTC)", value="BTC"),
                app_commands.Choice(name="Ethereum (ETH)", value="ETH"),
                app_commands.Choice(name="Solana (SOL)", value="SOL"),
                app_commands.Choice(name="XRP", value="XRP"),
            ],
            timeframe=[
                app_commands.Choice(name="5 minutes", value=5),
                app_commands.Choice(name="15 minutes", value=15),
                app_commands.Choice(name="60 minutes", value=60),
            ],
        )
        async def rival_signal(
            interaction: discord.Interaction,
            coin: app_commands.Choice[str],
            timeframe: app_commands.Choice[int],
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                market = self.perp_collector.market if self.perp_collector else None
                embed = await asyncio.wait_for(signal_embed(
                    market, self.public_quotes,
                    asset=coin.value, horizon_minutes=timeframe.value,
                    stream_shadow=self.stream_shadow,
                ), timeout=10)
            except Exception:  # noqa: BLE001 - never reveal backend details
                _LOG.exception("RivaL verified signal rendering failed")
                embed = discord.Embed(
                    title="⏳ Signal temporarily unavailable",
                    description=(
                        "The current market and model evidence could not be "
                        "verified. No trade instruction was issued."
                    ),
                    color=discord.Color.orange(),
                )
            try:
                await interaction.edit_original_response(embed=embed)
            except (discord.NotFound, discord.HTTPException):
                _LOG.warning("RivaL signal response expired or unavailable")

        # leagues view of /rival-tools sports (was /rival-tools leagues).
        async def rival_leagues(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.current_provider is None:
                await interaction.edit_original_response(
                    content="⛔ SportsGameOdds API key is not configured. No authorized catalog."
                )
                return
            try:
                leagues = await self.current_provider.get_available_leagues()
                if not leagues:
                    await interaction.edit_original_response(
                        content="No eligible sports leagues confirmed by your provider plan."
                    )
                    return
                sports: dict[str, list[str]] = {}
                for league in leagues:
                    sports.setdefault(league["sport_id"], []).append(league["name"])
                embed = discord.Embed(
                    title="RivaL • Provider-Authorized Leagues",
                    description=(
                        f"**{len(leagues)} leagues / {len(sports)} sports** "
                        "returned by your API key. Access is not the same as "
                        "live odds, availability or a validated predictive model."
                    ),
                    color=discord.Color.blurple(),
                )
                for sport, names in sorted(sports.items())[:15]:
                    embed.add_field(
                        name=fit_embed_field_value(sport, budget=80),
                        value=fit_embed_field_value(", ".join(names), budget=240), inline=False,
                    )
                if len(sports) > 15:
                    embed.set_footer(text="Additional sports omitted from compact phone view")
                await interaction.edit_original_response(embed=embed)
            except Exception:  # noqa: BLE001 - hide provider response and API keys
                _LOG.exception("RivaL provider league catalog unavailable")
                await interaction.edit_original_response(
                    content="⛔ Could not verify entitled leagues. No invented coverage."
                )

        # sport-proof view of /rival-tools sports (was /rival-tools sport-proof).
        async def rival_sport_proof(
            interaction: discord.Interaction,
            sport: app_commands.Choice[str],
            league: str,
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.sports_results is None:
                await interaction.edit_original_response(
                    content="⛔ No authorized sports results provider configured."
                )
                return
            if not 1 <= len(league.strip()) <= 64:
                await interaction.edit_original_response(
                    content="⛔ Enter the provider's exact league ID."
                )
                return
            # Resolve against the leagues actually stored for this
            # sport (case-insensitively) so a picked or typed league
            # reaches the evidence screen with its stored ID intact;
            # unknown leagues keep the old upper-case behaviour and
            # fail closed on the evidence screen itself.
            league_id = league.strip().upper()
            try:
                known = await asyncio.to_thread(
                    self.sports_results.leagues_with_counts, sport=sport.value,
                )
                league_id = next(
                    (lid for _s, lid, _g in known
                     if lid.upper() == league_id),
                    league_id,
                )
            except Exception:  # noqa: BLE001 - resolution is best-effort
                _LOG.exception("RivaL sports league resolution unavailable")
            try:
                result = await asyncio.to_thread(
                    self.sports_results.evaluate,
                    sport=sport.value, league=league_id,
                )
                embed = discord.Embed(
                    title=f"RivaL • {sport.value.title()} • {result.league}",
                    description=(
                        f"**{result.status}**\n{result.reason}\n"
                        "Historical model qualification is not a proven "
                        "real-money edge or an approved wager."
                    ),
                    color=discord.Color.orange(),
                )
                review = await asyncio.to_thread(
                    self.sports_results.promotion_status,
                    sport=sport.value, league=league_id,
                )
                embed.add_field(
                    name="Verified finalized games",
                    value=str(result.train_events),
                )
                embed.add_field(
                    name="Prospective model governance",
                    value=(
                        f"{review['status']} • "
                        f"{review['settled_unique_events']} settled pregame forecasts, "
                        f"{review['utc_days']} UTC days • "
                        "No real-money approval"
                    ), inline=False,
                )
                embed.add_field(
                    name="Chronological model evaluation",
                    value=(
                        f"{result.evaluated} held-out games / "
                        f"{result.evaluated_days} dates\n"
                        f"Brier: {result.model_brier if result.model_brier is not None else 'n/a'}"
                        f" vs baseline "
                        f"{result.baseline_brier if result.baseline_brier is not None else 'n/a'}"
                    ), inline=False,
                )
                embed.set_footer(
                    text="Source: verified provider-final scores • Live odds are not a model input • Not a profitable entry signal"
                )
                await interaction.edit_original_response(embed=embed)
            except Exception:  # noqa: BLE001
                _LOG.exception("RivaL sports model proof unavailable")
                await interaction.edit_original_response(
                    content="⛔ Cannot verify model evidence. NO BET."
                )

        # Runtime diagnostics view of /rival-tools status (was /rival-tools health).
        async def rival_health(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            online = self.is_ready() and self.discord_ready_at is not None
            workers = (
                ("Sports odds", self._sports_task),
                ("Sport results", self._sports_results_task),
                ("Perpetual data", self._perp_task),
                ("Model evaluation", self._shadow_task),
                ("Polymarket oracle", self._polybolt_task),
                ("Polymarket spot reference (Pyth)",
                 self._polybolt_spot_task),
                ("Kalshi learning", self._kalshi_research_task),
                ("Convergence quotes", self._convergence_task),
                ("Settlement index recorder", self._settlement_index_task),
                ("Kalshi BRTI index", self._kalshi_brti_task),
                ("N1 forward collection", self._n1_collection_task),
                ("Personal alerts", self._target_task),
            )
            embed = discord.Embed(
                title="RivaL • Live Runtime Diagnostics",
                description=(
                    "**This response proves Discord is accepting interactions.** "
                    "Workers marked running are not proof that their outside "
                    "data providers are delivering valid prices/results."
                ),
                color=discord.Color.green() if online else discord.Color.orange(),
            )
            embed.add_field(
                name="Discord / command sync",
                value=(
                    f"{'READY' if online else 'NOT READY'} • "
                    f"{self.command_sync_count} command(s) synced"
                    + (f" {discord.utils.format_dt(self.command_synced_at, style='R')}"
                       if self.command_synced_at else " • sync not confirmed")
                ), inline=False,
            )
            embed.add_field(
                name="Background workers",
                value="\n".join(
                    f"{name}: "
                    f"{'disabled' if task is None else 'STOPPED' if task.done() else 'running'}"
                    for name, task in workers
                ), inline=False,
            )
            try:
                snapshot = await asyncio.wait_for(
                    asyncio.to_thread(self.health_monitor.snapshot), timeout=4,
                )
                problems = snapshot["issues"]
                detail = (
                    f"Last host watchdog: {snapshot['checked_at'] or 'never'}\n"
                    + ("Open incidents: " + ", ".join(
                        p["issue_key"] for p in problems[:8])
                       if problems else "No currently persisted incidents")
                )
            except Exception:  # noqa: BLE001
                detail = "Host health database unverified"
            embed.add_field(
                name="Independent host watchdog",
                value=fit_embed_field_value(detail), inline=False,
            )
            if self.autonomous is not None and self.stream_shadow is not None:
                try:
                    receipt = await asyncio.wait_for(
                        self._cached_acceptance_receipt(), timeout=4,
                    )
                    statement = (
                        f"{receipt['status']} • quoted and scored "
                        f"{receipt['source_quoted']}/{receipt['paired_scored']} "
                        "recent paired challenger outcomes. "
                        "Not a restart proof or approval."
                    )
                except Exception:  # noqa: BLE001
                    statement = "Hosted end-to-end evidence could not be verified"
                embed.add_field(
                    name="Unattended acceptance receipt",
                    value=fit_embed_field_value(statement), inline=False,
                )
            try:
                latest = await asyncio.to_thread(
                    self.store.get_runtime_state,
                    "sportsgameodds:last_successful_refresh",
                )
                stamp = datetime.fromisoformat(latest) if latest else None
                description = (
                    "Last successful sportsbook refresh: "
                    + discord.utils.format_dt(stamp, style="R")
                    if stamp is not None and stamp.utcoffset() is not None
                    else "No verified sportsbook refresh recorded"
                )
            except Exception:  # noqa: BLE001
                description = "Sportsbook refresh state unavailable"
            embed.add_field(name="Actual source status", value=description, inline=False)
            try:
                recovery = await asyncio.wait_for(
                    asyncio.to_thread(sports_runtime_snapshot, self.store),
                    timeout=4,
                )
                last = recovery["last_cycle"]
                last_text = (
                    f"{last['at']} UTC • provider={last.get('provider', 'unknown')}"
                    f" • new finals={last.get('new_finals', 0)}"
                    f" • local reconciled={last.get('reconciled', 0)}"
                    if last is not None else
                    "No completed poll/reconciliation cycle recorded"
                )
                exclusions = recovery["exclusions"]
                exclusion_text = ", ".join(
                    f"{reason}: {count}" for reason, count in sorted(exclusions.items())
                ) or "none"
                recovery_text = (
                    f"Saved provider-final results: {recovery['final_events']}"
                    f" • latest {recovery['last_final_at'] or 'none'}\n"
                    f"Scored prospective forecasts: {recovery['scored_forecasts']}"
                    f" • latest {recovery['last_scored_at'] or 'none'}\n"
                    f"Saved finals awaiting score: {recovery['unsettled_finalized']}\n"
                    f"Started fixtures lacking final evidence: "
                    f"{recovery['started_missing_results']}\n"
                    f"Excluded forecasts (not wins): "
                    f"{fit_embed_field_value(exclusion_text, budget=170)}\n"
                    f"Last worker cycle: {last_text}"
                )
            except Exception:  # noqa: BLE001 - preserve command ACK if DB is slow
                _LOG.exception("RivaL hosted sports settlement snapshot unavailable")
                recovery_text = (
                    "Live database settlement proof unavailable. "
                    "A successful Discloud upload is not settlement evidence."
                )
            embed.add_field(
                name="Hosted sports settlement recovery",
                value=fit_embed_field_value(recovery_text), inline=False,
            )
            oracle_status = self.polybolt.status()
            oracle_text = (
                "PolyBolt TWAP: "
                + (
                    "LIVE verified oracle samples" if oracle_status["valid_twap_live"]
                    else "authenticated, awaiting fresh TWAP"
                    if oracle_status["connected"]
                    else "authenticated, awaiting subscription"
                    if oracle_status["authenticated"]
                    else "credentials needed" if not oracle_status["configured"]
                    else "not authenticated"
                )
                + "\nFresh Chainlink assets: "
                + (", ".join(oracle_status["assets_fresh"])
                   if oracle_status["assets_fresh"] else "none verified")
                + "\nSource samples accepted since start: "
                + str(oracle_status["accepted_twap_samples"])
                + "\nLast valid source update: "
                + (oracle_status["last_valid_twap_at"] or "none")
                + "\nConnections attempted: "
                + str(oracle_status["reconnects"])
                + "\nProvider state: "
                + str(oracle_status["last_error"] or "no error reported")
                + "\nOracle-v2 remains research-only"
            )
            embed.add_field(
                name="Polymarket oracle research",
                value=oracle_text, inline=False,
            )
            embed.add_field(name="Latest refresh attempt", value=self.sports_refresh_status, inline=False)
            embed.set_footer(
                text="Use /rival-tools quote and /rival-tools sports view: Model evidence for separate market/model evidence"
            )
            await interaction.edit_original_response(embed=embed)

        # sports view of /rival-tools sports (was /rival-tools sports).
        async def rival_sports(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._refresh_sports_for_pick()
            await interaction.edit_original_response(
                embed=await asyncio.to_thread(
                    sports_discovery_embed, self.store,
                    configured_leagues=(
                        self.current_collector.league_ids
                        if self.current_collector is not None else ()
                    ),
                    collector_enabled=self.current_collector is not None,
                ),
            )

        async def league_id_autocomplete(
            interaction: discord.Interaction, current: str,
        ) -> list[app_commands.Choice[str]]:
            """Offer only leagues with collected results (B1).

            The league option used to be bare free text: the documented
            examples could be rejected by Discord or silently match no
            stored league, so the Model evidence screen was unreachable.
            Choices now come from rival_sport_results itself, with the
            finalized-game count, for the sport already picked.
            """
            if self.sports_results is None:
                return []
            sport = getattr(interaction.namespace, "sport", None)
            sport = getattr(sport, "value", sport)
            try:
                rows = await asyncio.to_thread(
                    self.sports_results.leagues_with_counts,
                    sport=str(sport) if sport else None,
                )
            except Exception:  # noqa: BLE001 - autocomplete must not error
                _LOG.exception("RivaL sports league autocomplete unavailable")
                return []
            needle = current.strip().lower()
            return [
                app_commands.Choice(
                    name=f"{league} · {games} finalized games", value=league,
                )
                for _sport, league, games in rows
                if not needle or needle in league.lower()
            ][:25]

        @tools_group.command(
            name="sports",
            description="Sports feed coverage, provider leagues, or scored model evidence.",
        )
        @app_commands.describe(
            view="What to show (default: sports present in fresh odds feeds)",
            sport="Model evidence only: soccer or basketball",
            league="Model evidence only: pick a league with collected results",
        )
        @app_commands.autocomplete(league=league_id_autocomplete)
        @app_commands.choices(
            view=[
                app_commands.Choice(name="Fresh odds feeds (default)", value="feeds"),
                app_commands.Choice(name="Provider-authorized leagues", value="leagues"),
                app_commands.Choice(name="Model evidence (pick sport + league)", value="proof"),
            ],
            sport=[
                app_commands.Choice(name="Soccer", value="SOCCER"),
                app_commands.Choice(name="Basketball", value="BASKETBALL"),
            ],
        )
        async def rival_sports_tools(
            interaction: discord.Interaction,
            view: app_commands.Choice[str] | None = None,
            sport: app_commands.Choice[str] | None = None,
            league: str | None = None,
        ) -> None:
            choice = view.value if view is not None else "feeds"
            if choice == "leagues":
                await rival_leagues(interaction)
            elif choice == "proof":
                if sport is None or not league:
                    await interaction.response.send_message(
                        "Model evidence needs both `sport` and `league` — "
                        "pick the league from the list of collected leagues.",
                        ephemeral=True,
                    )
                    return
                await rival_sport_proof(interaction, sport, league)
            else:
                await rival_sports(interaction)

        @tools_group.command(
            name="quote",
            description="Current verified perpetual bid/ask, spread and assumed cost (no trade).",
        )
        @app_commands.describe(
            coin="BTC, ETH or SOL futures on Binance USD-M",
            quantity="Optional asset quantity for checking top-of-book liquidity",
        )
        @app_commands.choices(coin=[
            app_commands.Choice(name="Bitcoin (BTC)", value="BTC"),
            app_commands.Choice(name="Ethereum (ETH)", value="ETH"),
            app_commands.Choice(name="Solana (SOL)", value="SOL"),
        ])
        async def rival_quote(
            interaction: discord.Interaction,
            coin: app_commands.Choice[str],
            quantity: float = 0.001,
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                quote = await self.public_quotes.get(coin.value)
                embed = quote_embed(quote, quantity=quantity)
                await interaction.edit_original_response(embed=embed)
            except (QuoteUnavailable, ValueError) as exc:
                await interaction.edit_original_response(
                    content=f"⛔ Live quote unavailable: {exc} No substitute candle price."
                )
            except Exception:  # noqa: BLE001 - no provider/auth internals in Discord
                _LOG.exception("RivaL public best quote unavailable")
                await interaction.edit_original_response(
                    content="⛔ Could not verify a live bid/ask. PASS.",
                )

        @self.tree.command(
            name="rival-stop",
            description="Stop all your personal RivaL notifications and tracking.",
        )
        async def rival_stop(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            message = await stop_all_notifications(
                interaction.user.id,
                auto_hunt=self.auto_hunt,
                targets=self.direction_targets,
                tracker=self.polymarket_board,
                calls=self.call_board,
            )
            await interaction.edit_original_response(content=message)

        # Exchange sources view of /rival-tools status (was /rival-tools source-health).
        async def rival_source_health(
            interaction: discord.Interaction, coin: app_commands.Choice[str],
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.perp_collector is None:
                await interaction.edit_original_response(
                    content="Nine-source collection is disabled, not live.",
                )
                return
            try:
                rows = await asyncio.to_thread(self.perp_collector.market.feed_health)
                health = {(r["venue"],r["asset"]):r for r in rows}
                stamp = datetime.now(UTC)
                description = []
                fresh = 0
                for venue in self.perp_collector.providers:
                    row = health.get((venue,coin.value))
                    if row is None:
                        description.append(f"⏳ **{venue}** • Never observed")
                        continue
                    seen = row.get("last_success_at")
                    candle = row.get("last_candle_close")
                    ok = False
                    if seen and candle:
                        try:
                            age = stamp - datetime.fromisoformat(str(candle))
                            attempted = stamp - datetime.fromisoformat(str(seen))
                            ok = (
                                row["status"] == "ok"
                                and timedelta(0) <= age <= timedelta(minutes=15)
                                and timedelta(0) <= attempted <= timedelta(minutes=15)
                            )
                        except (ValueError, TypeError):
                            pass
                    fresh += int(ok)
                    status = "Fresh candles" if ok else (
                        f"Not fresh • {row['status']}"
                    )
                    description.append(
                        f"{'✅' if ok else '⏳'} **{venue}** • {status}"
                        f" • failures {row['failure_count']}"
                    )
                embed = discord.Embed(
                    title=f"RivaL | {coin.value} nine-source health",
                    description=(
                        f"**{fresh}/{len(self.perp_collector.providers)}** "
                        "venues confirmed recently fresh from actual stored "
                        "candle and collection timestamps.\n"
                        + "\n".join(description)
                    ),
                    color=discord.Color.blurple() if fresh >= 3
                          else discord.Color.orange(),
                )
                embed.set_footer(
                    text="Five-minute candles, not live order books. "
                         "A failed or region-blocked source never counts as fresh.",
                )
                await interaction.edit_original_response(embed=embed)
            except Exception:  # noqa: BLE001
                _LOG.exception("RivaL all-venue source health unavailable")
                await interaction.edit_original_response(
                    content="Source freshness couldn't be verified. NOT FRESH.",
                )

        # Live streams view of /rival-tools status (was /rival-tools stream-status).
        async def rival_stream_status(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.live_stream is None:
                await interaction.edit_original_response(
                    content="Streaming disabled or no PostgreSQL perpetual collector. "
                            "No real-time signal service is claimed.",
                )
                return
            status = self.live_stream.health()
            embed = discord.Embed(
                title="📡 RivaL | Live stream health",
                description=(
                    "Source-specific live best books. Fresh means the last "
                    "verified exchange event was within 10 seconds, not that "
                    "a model has proved profitable."
                ),
                color=discord.Color.blurple(),
            )
            for venue, info in status.items():
                embed.add_field(
                    name=venue.title(),
                    value=(
                        f"Connected: **{'yes' if info['connected'] else 'no'}** • "
                        f"Fresh: **{', '.join(info['fresh_assets']) or 'none'}**\\n"
                        f"Verified updates: {info['updates']} • "
                        f"Reconnects: {info['reconnects']}"
                    ),
                    inline=False,
                )
            await interaction.edit_original_response(embed=embed)

        @tools_group.command(
            name="status",
            description="Live status card now; or runtime diagnostics, exchange sources or streams.",
        )
        @app_commands.choices(
            view=[
                app_commands.Choice(name="Status card (default)", value="card"),
                app_commands.Choice(name="Runtime diagnostics", value="diagnostics"),
                app_commands.Choice(name="Exchange sources (pick a coin)", value="sources"),
                app_commands.Choice(name="Live streams", value="streams"),
            ],
            coin=[
                app_commands.Choice(name="BTC", value="BTC"),
                app_commands.Choice(name="ETH", value="ETH"),
                app_commands.Choice(name="SOL", value="SOL"),
                app_commands.Choice(name="XRP", value="XRP"),
            ],
        )
        async def rival_status(
            interaction: discord.Interaction,
            view: app_commands.Choice[str] | None = None,
            coin: app_commands.Choice[str] | None = None,
        ) -> None:
            """One place for health: the same card the bot posts, built now."""
            choice = view.value if view is not None else "card"
            if choice == "diagnostics":
                await rival_health(interaction)
                return
            if choice == "sources":
                await rival_source_health(
                    interaction, coin or app_commands.Choice(name="BTC", value="BTC"))
                return
            if choice == "streams":
                await rival_stream_status(interaction)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                facts = await asyncio.wait_for(self._status_facts(), timeout=20)
                embed, _, _ = build_embed(facts)
                embed.set_footer(text=(embed.footer.text or "") +
                                 " • on request; other views: diagnostics, sources, streams")
                await interaction.edit_original_response(embed=embed)
            except Exception:  # noqa: BLE001 - never leave the command hanging
                _LOG.exception("RivaL on-demand status card failed")
                await interaction.edit_original_response(
                    content="Status card could not be built right now; try "
                            "`/rival-tools status view: Runtime diagnostics`.")

        @tools_group.command(
            name="data",
            description="Open the private RivaL market data dashboard.",
        )
        async def rival_data(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            dashboard = self._build_data_dashboard(interaction.user.id)
            await interaction.edit_original_response(
                embed=await dashboard.render(), view=dashboard,
            )

        self.tree.add_command(tools_group)

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Last-resort handler: never leave a user on "thinking..." forever."""
        command = interaction.command.qualified_name if interaction.command else "unknown"
        _LOG.error(
            "RivaL slash command failed command=%s error=%s",
            command, type(getattr(error, "original", error)).__name__,
            exc_info=error,
        )
        message = "⚠️ Something went wrong with that command. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    content=message, embed=None, view=None,
                )
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            _LOG.warning("RivaL could not deliver command error notice")

    async def _refresh_sports_for_pick(self) -> None:
        # Use cached quotes for Discord interactions; stale selections fail
        # closed in the parlay builder. Remote collection runs in background.
        return

    def _spawn_worker(self, coro, *, name: str) -> asyncio.Task:
        """Create a background worker task under the 60 s statement bound.

        Every long-lived worker goes through here (setup_hook, the watchdog
        restart path, and the manual sports refresh) so no loop runs with
        unbounded statements: a lock-parked statement aborts with
        QueryCanceled and returns its pooled connection instead of holding
        one of the pool's 8 slots until the lock clears. Tighter scopes
        (interactions, watchdog blocks, performance readers) still override
        inside the task. See storage/query_scope.run_background.
        """
        return asyncio.create_task(run_background(coro), name=name)

    async def _live_stream_start(self) -> None:
        """Evidence Board live relay (LIVE-RELAY-SPEC.md): seed the
        streamer's absolute counts with one bounded read, then run its
        flush loop for the life of the process. Env-gated and dark by
        default — without the operator-provisioned stream secret this
        returns immediately and every stream hook stays a no-op. A
        streamer fault must never reach the bot: everything here is
        contained, and the hooks themselves never raise."""
        from parlay_bot.perpetuals import live_stream

        streamer = live_stream.build_from_env()
        if streamer is None or self.forward_audit is None:
            return
        try:
            await asyncio.to_thread(
                live_stream.seed_counts_from_store,
                streamer, self.forward_audit.store)
        except Exception:  # noqa: BLE001 - counts stay unseeded (the
            # stream still carries calls and promotions; the receipt
            # base layer keeps publishing the totals meanwhile)
            _LOG.exception("RivaL live stream count seed failed")
        live_stream.configure(streamer)
        _LOG.info("RivaL live stream relay started")
        await streamer.run()

    async def setup_hook(self) -> None:
        # Inside the running loop so Sentry's asyncio integration attaches to it.
        from parlay_bot.observability import init_sentry
        init_sentry()
        if self._memory_task is None:
            self._memory_task = self._spawn_worker(
                self._memory_receipt_loop(), name="rival-memory-receipt",
            )
        if (self._stack_sampler_task is None
                and self.settings.rival_stack_sampler_enabled):
            # Env-gated CPU-attribution sampler: bounded window, then
            # it stops on its own. Deliberately NOT in the watchdog's
            # restart list -- a finished sampler must stay finished.
            self._stack_sampler_task = self._spawn_worker(
                self._stack_sampler_loop(), name="rival-stack-sampler",
            )
        if self._container_census_task is None:
            self._container_census_task = self._spawn_worker(
                self._container_census_loop(), name="rival-container-census",
            )
        if self._board_receipt_task is None:
            # The in-bot evidence-board receipt feed lands dark: the
            # loop exists only under its own env flag, and publishes
            # only under the second one (board_receipt).
            from parlay_bot.perpetuals import board_receipt

            if board_receipt.env_flag(board_receipt.ENABLED_ENV):
                self._board_receipt_task = self._spawn_worker(
                    self._board_receipt_loop(), name="rival-board-receipt",
                )
        if self._loop_watch_task is None:
            # First, so a stall during startup is attributed too.
            from parlay_bot.discord_app.loop_watch import LoopStallWatch

            self.loop_watch = LoopStallWatch()
            self._loop_watch_task = self._spawn_worker(
                self.loop_watch.run(), name="rival-event-loop-stall-watch",
            )
        if self._live_stream_task is None and self.forward_audit is not None:
            self._live_stream_task = self._spawn_worker(
                self._live_stream_start(), name="rival-live-stream",
            )
        install_view_dispatch_logging(self)
        # Discord-triggered queries get an 8 s PostgreSQL limit; background
        # workers run under the 60 s background bound via _spawn_worker.
        install_interaction_scope(self.tree)
        # Persistent fallback for guided menus that outlived their live view
        # (15-minute timeout or bot restart). Without this, taps on those
        # menus are silently discarded and the menu looks dead.
        for stale_view in build_stale_guided_menu_views(self._build_guided_home):
            self.add_view(stale_view)
        for stale_view in build_stale_dashboard_views(
            self._build_research_dashboard, self._build_data_dashboard,
        ):
            self.add_view(stale_view)
        self.add_view(AutoHuntActions())
        # DM panel controls must survive process restarts. Dispatch still checks
        # the current user and message ID against the persisted tracker.
        self.add_view(self.polymarket_board.dm_view)
        # Watch posts keep their Refresh / Stop buttons across restarts.
        self.add_view(self.model_watch.view)
        self.add_view(self.call_board.view)
        install_owner_gate(self.tree, self.owner_gate)
        # Resolve the owner now, not inside the first button tap after a
        # restart, where Discord's application lookup counts against the
        # 3-second acknowledgement window.
        try:
            await asyncio.wait_for(self.owner_gate.owner_ids(), timeout=10)
        except Exception:  # noqa: BLE001 - the gate retries on the next tap
            _LOG.warning("RivaL owner lookup at startup failed; will retry on first tap")
        _LOG.info("RivaL guided, research, data and hunt recovery views registered")
        await asyncio.to_thread(self.auto_hunt.store.initialize)
        await asyncio.to_thread(self.call_board.initialize)
        await asyncio.to_thread(self.polymarket_board.store.initialize)
        await asyncio.to_thread(self.polymarket_research.initialize)
        await asyncio.to_thread(self.formula_test.initialize)
        await asyncio.to_thread(self.kalshi_forward.initialize)
        # Install read/forecast schemas before starting any collection,
        # notification or learning workers. Creating indexes while another
        # worker inserts predictions caused live PostgreSQL deadlocks.
        if self.autonomous is not None:
            await asyncio.to_thread(self.autonomous.initialize)
        if self.spike_watch is not None:
            await asyncio.to_thread(self.spike_watch.initialize)
        # Retired duplicated Auto-Hunt alert producers. Live Polymarket
        # tracking and optional verified direction-shift notices continue.
        if self._target_task is None:
            self._target_task = self._spawn_worker(
                self._target_loop(), name="rival-personal-direction-updates",
            )
        if self._call_board_task is None:
            self._call_board_task = self._spawn_worker(
                self._call_board_loop(), name="rival-requested-channel-calls",
            )
        if self._poly_board_task is None:
            self._poly_board_task = self._spawn_worker(
                self._poly_board_loop(), name="rival-auto-polymarket-board",
            )
        if self._model_watch_task is None and self.perp_collector is not None:
            self._model_watch_task = self._spawn_worker(
                self._model_watch_loop(), name="rival-live-model-watch",
            )
        if self._model_lab_task is None and self.perp_collector is not None:
            self._model_lab_task = self._spawn_worker(
                self._model_lab_loop(), name="rival-model-lab",
            )
        if self._retention_task is None:
            self._retention_task = self._spawn_worker(
                self._retention_loop(), name="rival-prediction-cleanup",
            )
        if (
            self.settings.rival_polybolt_enabled
            and self.polybolt.configured
            and self._polybolt_task is None
        ):
            self._polybolt_task = self._spawn_worker(
                self.polybolt.run(), name="rival-read-only-chainlink-twap",
            )
            _LOG.info(
                "RivaL PolyBolt read-only worker started; "
                "CLOB credentials configured; awaiting authenticated price proof"
            )
        elif not self.polybolt.configured:
            _LOG.info(
                "RivaL oracle-v2 waiting for official PolyBolt CLOB API credentials; "
                "book-only Polymarket research remains available"
            )
        if self._poly_research_task is None:
            self._poly_research_task = self._spawn_worker(
                self._poly_research_loop(), name="rival-silent-polymarket-learning",
            )
        if self._poly_trigger_task is None:
            self._poly_trigger_task = self._spawn_worker(
                self._poly_trigger_loop(), name="rival-polymarket-desk-trigger",
            )
        if self._formula_task is None:
            self._formula_task = self._spawn_worker(
                self._formula_loop(), name="rival-polymarket-formula-test",
            )
        if self._kalshi_research_task is None:
            self._kalshi_research_task = self._spawn_worker(
                self._kalshi_research_loop(), name="rival-silent-kalshi-research",
            )
        if self.settings.rival_convergence_quotes_enabled and self._convergence_task is None:
            self._convergence_task = self._spawn_worker(
                self._convergence_quote_loop(), name="rival-convergence-quote-collection",
            )
        if (
            self.settings.rival_polybolt_spot_enabled
            and self.polybolt_spot.configured
            and self._polybolt_spot_task is None
        ):
            self._polybolt_spot_task = self._spawn_worker(
                self.polybolt_spot.run(),
                name="rival-read-only-polybolt-spot-pyth",
            )
            _LOG.info(
                "RivaL PolyBolt spot (Pyth) shadow recorder started; "
                "collection only, no live path reads it"
            )
        if self.settings.rival_polybolt_recorder_enabled and self._settlement_index_task is None:
            self._settlement_index_task = self._spawn_worker(
                self._settlement_index_loop(), name="rival-settlement-index-recorder",
            )
        if self.settings.rival_kalshi_brti_enabled and self._kalshi_brti_task is None:
            if self.kalshi_brti.configured:
                self._kalshi_brti_task = self._spawn_worker(
                    self.kalshi_brti.run(), name="rival-kalshi-brti-index",
                )
            else:
                _LOG.info(
                    "RivaL Kalshi BRTI index waiting for Kalshi API credentials; "
                    "the fair-value Kalshi sample does not accrue until they are set"
                )
        if (self.settings.rival_n1_surface_enabled
                or self.settings.rival_n1_threshold_enabled
                or self.settings.rival_n1_kalshi_threshold_enabled) \
                and self._n1_collection_task is None:
            self._n1_collection_task = self._spawn_worker(
                self._n1_collection_loop(), name="rival-n1-forward-collection",
            )
            if self.settings.rival_n1_surface_enabled:
                _LOG.info(
                    "RivaL N1 Deribit options-surface recorder started "
                    "(hourly public-API snapshots; forward sample accrues "
                    "from today)"
                )
            if self.settings.rival_n1_threshold_enabled:
                _LOG.info(
                    "RivaL N1 Polymarket threshold-market recorder started "
                    "(hourly Gamma snapshots; forward sample accrues "
                    "from today)"
                )
            if self.settings.rival_n1_kalshi_threshold_enabled:
                _LOG.info(
                    "RivaL N1 Kalshi threshold-market recorder started "
                    "(hourly public-API snapshots; forward sample accrues "
                    "from today)"
                )
        if self.settings.rival_stock_lane_enabled \
                and self._stock_collection_task is None:
            self._stock_collection_task = self._spawn_worker(
                self._stock_collection_loop(), name="rival-stock-collection",
            )
            _LOG.info(
                "RivaL stock prediction-market shadow collection started "
                "(public-API snapshots on the session grid; silent)"
            )
        if self.settings.rival_pmus_lane_enabled \
                and self._pmus_collection_task is None:
            self._pmus_collection_task = self._spawn_worker(
                self._pmus_collection_loop(), name="rival-pmus-collection",
            )
            _LOG.info(
                "RivaL Polymarket US Up/Down shadow collection started "
                "(public-API snapshots on rolling windows; silent)"
            )
        if self.settings.rival_pmus_weather_enabled \
                and self._pmus_weather_collection_task is None:
            self._pmus_weather_collection_task = self._spawn_worker(
                self._pmus_weather_collection_loop(),
                name="rival-pmus-weather-collection",
            )
            _LOG.info(
                "RivaL Polymarket US weather shadow collection started "
                "(public-API snapshots + NWS forecasts; silent)"
            )
        if self.settings.rival_pmus_targets_enabled \
                and self._pmus_targets_collection_task is None:
            self._pmus_targets_collection_task = self._spawn_worker(
                self._pmus_targets_collection_loop(),
                name="rival-pmus-targets-collection",
            )
            _LOG.info(
                "RivaL Polymarket US price-targets shadow collection "
                "started (public-API snapshots + Deribit surface; "
                "silent)"
            )
        if self.settings.rival_pmus_catalog_enabled \
                and self._pmus_catalog_collection_task is None:
            self._pmus_catalog_collection_task = self._spawn_worker(
                self._pmus_catalog_collection_loop(),
                name="rival-pmus-catalog-collection",
            )
            _LOG.info(
                "RivaL Polymarket US full-catalog recorder started "
                "(hourly listing sweeps, tiered snapshots, record "
                "only; silent)"
            )
        if (self.current_collector is not None or self.oddspapi_collector is not None or self.the_odds_api_collector is not None) and self._sports_task is None:
            self._sports_task = self._spawn_worker(
                self._sports_loop(), name="rival-sports-current-refresh",
            )
        if self.sports_results is not None and self._sports_results_task is None:
            self._sports_results_task = self._spawn_worker(
                self._sports_results_loop(), name="rival-sports-final-results",
            )
        # A sync failure must not abort the workers below: data collection
        # and DM follows keep working, and the missing commands are visible
        # as sync_count=0 / sync not confirmed instead of a half-started bot.
        try:
            if self.settings.rival_dev_guild_id is not None:
                guild = discord.Object(id=self.settings.rival_dev_guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                _LOG.info(
                    "RivaL synced %d command(s) to development guild %s",
                    len(synced),
                    guild.id,
                )
            else:
                synced = await self.tree.sync()
                _LOG.info("RivaL synced %d global command(s)", len(synced))
        except (discord.HTTPException, TimeoutError):
            _LOG.warning("RivaL command sync failed; workers still starting")
            synced = []
        else:
            self.command_synced_at = datetime.now(UTC)
        self.command_sync_count = len(synced)
        _LOG.info(
            "RivaL actual Discord slash command sync verified count=%d",
            self.command_sync_count,
        )

        if self.live_stream is not None:
            self.live_stream.start()
            if self._stream_shadow_task is None:
                self._stream_shadow_task = self._spawn_worker(
                    self._stream_shadow_loop(), name="rival-stream-forward-cost-audit",
                )
            if self.liquidity_recorder is not None and self._liquidity_task is None:
                self._liquidity_task = self._spawn_worker(
                    self._liquidity_loop(), name="rival-liquidity-5m-record",
                )
            _LOG.info(
                "RivaL websocket market feeds started assets=%s venues=hyperliquid,binance",
                ",".join(self.live_stream.assets),
            )
        if self.perp_collector is not None and self._perp_task is None:
            _LOG.info(
                "RivaL perp automatic collector ENABLED venues=%s "
                "assets=%s interval=%ds backend=postgres",
                ",".join(self.perp_collector.providers),
                ",".join(self.perp_collector.assets),
                self.settings.rival_perp_collection_seconds,
            )
            self._perp_task = self._spawn_worker(
                self._perp_loop(), name="rival-perp-auto-collector"
            )
            if self._benefit_task is None:
                self._benefit_task = self._spawn_worker(
                    self._benefit_loop(), name="rival-performance-refresh",
                )
            if self._context_task is None:
                self._context_task = self._spawn_worker(
                    self._context_loop(), name="rival-binance-context",
                )
            # Kalshi up/down forecasts retired 2026-12-24 (owner
            # kill order, pipes audit): the loop spawns only while
            # RIVAL_KALSHI_UPDOWN_ENABLED is on (default off).
            if self._kalshi_updown_task is None \
                    and self.settings.rival_kalshi_updown_enabled:
                self._kalshi_updown_task = self._spawn_worker(
                    self._kalshi_updown_loop(), name="rival-kalshi-updown",
                )
            # Owner target-line calls (owner order 2026-12-30): the
            # grading sweep for /line. Issuance happens in the
            # command itself; this loop only settles what is due.
            if self._target_line_task is None \
                    and self.settings.rival_target_line_calls_enabled:
                self._target_line_task = self._spawn_worker(
                    self._target_line_loop(), name="rival-target-line",
                )
            # The Desk-face door for the same calls (owner order
            # 2026-12-30): polls the Trading Desk worker for line
            # requests and answers them through the same engine.
            # Lands dark — it spawns only with its enable flag on
            # AND the dedicated line secret provisioned.
            if self._target_line_desk_task is None \
                    and self.settings.rival_target_line_calls_enabled \
                    and self.settings.rival_target_line_desk_enabled \
                    and self.settings.rival_desk_line_secret is not None:
                self._target_line_desk_task = self._spawn_worker(
                    self._target_line_desk_loop(),
                    name="rival-target-line-desk",
                )
            if self._records_task is None and self.research_drive is not None:
                self._records_task = self._spawn_worker(
                    self._records_loop(), name="rival-records-backup",
                )
        if (
            (self.history_auditor is not None
             or self.history_recovery is not None
             or self.kucoin_history_recovery is not None
             or self.bitget_history_recovery is not None
             or self.okx_history_recovery is not None
             or self.hyperliquid_history_recovery is not None
             or self.deribit_history_recovery is not None
             or self.lighter_history_recovery is not None
             or self.dydx_history_recovery is not None
             or self.phemex_history_recovery is not None
             or self.binance_history_recovery is not None)
            and self._history_task is None
        ):
            self._history_task = self._spawn_worker(
                self._history_loop(), name="rival-perp-history-recovery"
            )

        if (self._research_loop_task is None and self.settings.rival_research_loop_enabled
                and self.research_loop_drive is not None):
            self._research_loop_task = self._spawn_worker(
                self._research_loop_driver(), name="rival-research-loop-driver",
            )
        if self.shadow_monitor is not None and self._shadow_task is None:
            _LOG.info(
                "RivaL automatic shadow learning ENABLED interval=%ds "
                "max_streams=%d model=shadow_only",
                self.settings.rival_shadow_eval_seconds, 10,
            )
            self._shadow_task = self._spawn_worker(
                self._shadow_loop(), name="rival-shadow-learning"
            )

        if self.archive_runtime is not None and self._archive_task is None:
            self._archive_task = self._spawn_worker(
                self._archive_loop(),
                name="rival-cold-archive",
            )
        if self.offline_registry is not None and self._candidate_task is None:
            # Do not strand imports for the whole host lifetime when the
            # PostgreSQL pool is temporarily busy during startup. The worker
            # owns retryable initialization, independent of the cold archive.
            self._candidate_task = self._spawn_worker(
                self._candidate_import_loop(),
                name="rival-verified-offline-candidate-import",
            )
        # Independent of Discord commands and data collection. A dead worker
        # cannot rely on its own finally block to report a failure.
        try:
            await asyncio.to_thread(self.health_monitor.initialize)
            if self.stream_shadow is not None:
                await asyncio.to_thread(FamilyQuoteShadow(self.store).initialize)
            self._health_task = self._spawn_worker(
                self._health_loop(), name="rival-process-health-watchdog",
            )
        except Exception:  # noqa: BLE001 - monitoring must not stop trading-free research
            _LOG.exception("RivaL host watchdog could not initialize")
        if self.heartbeat is not None and self._heartbeat_task is None:
            self._heartbeat_task = self._spawn_worker(
                self._heartbeat_loop(), name="rival-healthchecks-heartbeat",
            )
        elif self.heartbeat is None:
            _LOG.info("RivaL Healthchecks.io heartbeat not configured")
        if self.settings.rival_status_channel_id and self._status_task is None:
            self._status_task = self._spawn_worker(
                self._status_loop(), name="rival-status-card",
            )

    def _worker_states(self, now: datetime) -> list[dict]:
        states = []
        for attr in self._WORKER_TASK_ATTRS:
            if attr in ("_health_task", "_sports_manual_task"):
                continue
            task = getattr(self, attr, None)
            name = (task.get_name() if task is not None
                    else attr.strip("_").removesuffix("_task"))
            states.append({
                "name": name,
                "state": ("disabled" if task is None
                          else "stopped" if task.done() else "running"),
                "restarts_last_hour": sum(
                    1 for t in self._health_restarts.get(attr, [])
                    if now - t < timedelta(hours=1)),
            })
        return states

    async def _refresh_regressions(self, now: datetime) -> None:
        """Recompute the 7-day challenger verdict outside the watchdog pass.

        One aggregate over the whole shadow ledger: 11-12 s on production.
        Inside the pass it hit the 12 s statement bound (RIVAL-P), held a
        pooled connection while the pool filled (RIVAL-N) or outlasted the
        15 s wait (RIVAL-M), and each time the pass published nothing. Here
        it has the 60 s background bound, and the pass reads its last verdict.
        """
        try:
            with statement_timeout(BACKGROUND_STATEMENT_TIMEOUT_MS):
                await asyncio.to_thread(self._score_test_models, now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - previous verdict kept; retried next pass
            _LOG.warning(
                "RivaL 7-day challenger score check did not finish; "
                "retrying next watchdog pass", exc_info=True,
            )

    async def _refresh_database_diagnostics(self, now: datetime) -> None:
        from parlay_bot.storage.diagnostics import collect_and_record, recurring_faults

        self._database_diagnostic_checked_at = now
        try:
            report = await asyncio.to_thread(collect_and_record, self.store)
            self._database_diagnostic_faults = recurring_faults(
                report, now=now, boot_at=self._boot_at)
        except Exception as exc:  # noqa: BLE001 - the independent watchdog must still publish
            self._database_diagnostic_faults = {
                'database_diagnostics_unavailable':
                    f'Could not capture diagnostic evidence ({type(exc).__name__}); retry scheduled'}
            _LOG.warning('RivaL database diagnostic collection unavailable (%s)', type(exc).__name__)

    def _score_test_models(self, now: datetime) -> None:
        """One scan, two verdicts: regression alerts, then early stops.

        A test model that is clearly losing on a stream stops issuing there
        (perpetuals/early_stop.py). The stop is written only after the scan
        succeeds, from the same rows the alert used.
        """
        self.health_monitor.refresh_regressions(now=now)
        scores, in_use_since = self.health_monitor.paired_scores()
        stops = EarlyStop(self.store).record(scores, now=now, in_use_since=in_use_since)
        from parlay_bot.storage.diagnostics import record_model_diagnostics

        record_model_diagnostics(self.store, scores, stops, now=now)

    async def _log_acceptance_once(self, now: datetime) -> None:
        try:
            receipt = await self._cached_acceptance_receipt(now)
        except Exception:  # noqa: BLE001 - optional evidence; retried next pass
            _LOG.warning("RivaL acceptance receipt unavailable; retrying next watchdog pass")
            return
        if receipt["status"] == "HOST_EVIDENCE_PRESENT":
            self._health_acceptance_seen = True
            _LOG.info(
                "RivaL hosted unattended model-to-quote receipt "
                "matched_scored=%d source_quoted=%d; "
                "restart and promotion still require separate proof",
                receipt["paired_scored"], receipt["source_quoted"],
            )

    async def _cached_acceptance_receipt(self, now: datetime | None = None) -> dict:
        """One shared acceptance read per 15 minutes.

        A caller's timeout does not stop the worker thread, so every new call
        used to start another multi-second join while the last one still held
        its connection. Callers now share one in-flight read and its result.
        """
        stamp = now or datetime.now(UTC)
        cached = self._acceptance_cache
        if cached is not None and stamp - cached[0] < timedelta(minutes=15):
            return cached[1]
        task = self._acceptance_task
        if task is None or task.done():
            task = asyncio.ensure_future(asyncio.to_thread(
                unattended_acceptance_receipt, self.store, now=stamp,
            ))
            self._acceptance_task = task
        receipt = await asyncio.shield(task)
        self._acceptance_cache = (stamp, receipt)
        return receipt

    async def _status_facts(self) -> StatusFacts:
        """Real runtime state only; a slow source is reported, not guessed."""
        incidents = feeds = None
        watchdog_checked_at = None
        try:
            snapshot = await asyncio.wait_for(
                asyncio.to_thread(self.health_monitor.snapshot), timeout=10)
            incidents = snapshot["issues"]
            watchdog_checked_at = snapshot.get('checked_at')
        except Exception:  # noqa: BLE001 - shown as unreadable on the card
            _LOG.warning("RivaL status card could not read watchdog incidents")
        if self.perp_collector is not None:
            try:
                feeds = await asyncio.wait_for(
                    asyncio.to_thread(self.perp_collector.market.feed_health), timeout=10)
            except Exception:  # noqa: BLE001
                _LOG.warning("RivaL status card could not read feed health")
        heartbeat = None
        if self.heartbeat is not None:
            heartbeat = {
                "last_success_at": self.heartbeat.last_success_at,
                "last_problem_at": self.heartbeat.last_problem_at,
                "last_problem": self.heartbeat.last_problem,
                "consecutive_problems": self.heartbeat.consecutive_problems,
            }
        research = None
        try:
            from parlay_bot.discord_app.research_alerts import research_alerts
            research = await asyncio.wait_for(asyncio.to_thread(
                research_alerts, self.store,
            ), timeout=15)
        except Exception:  # noqa: BLE001
            _LOG.warning("RivaL status card could not check prediction health")
        try:  # real 24 h across restarts; memory only if the database is unreachable
            problems, problem_totals = await asyncio.wait_for(
                asyncio.to_thread(self.problem_log.stored, self.store, limit=40), timeout=10)
        except Exception:  # noqa: BLE001 - the card must never fail on its history
            problems, problem_totals = self.problem_log.recent(), self.problem_log.totals()
        memory = host_memory.snapshot()
        # All awaited reads are complete. Books and workers may have updated
        # during them; evaluate live state against the observation clock.
        now = datetime.now(UTC)
        return StatusFacts(
            now=now, boot_at=self._boot_at,
            ready=self.is_ready() and self.discord_ready_at is not None,
            heartbeat=heartbeat, workers=self._worker_states(now),
            incidents=incidents, feeds=feeds,
            streams=self.live_stream.health(now=now) if self.live_stream else None,
            liquidity_last_bucket=self.liquidity_last_bucket,
            memory={
                "rss_mb": (memory.rss_bytes // (1024 * 1024)
                           if memory.rss_bytes is not None else "?"),
                "limit_mb": memory.limit_bytes // (1024 * 1024),
                "pressure": memory.pressure, "oom_kills": memory.oom_kills,
            },
            problems=problems,
            problem_totals=problem_totals,
            research=research,
            watchdog_checked_at=watchdog_checked_at, watchdog_expected=True,
        )

    async def _context_loop(self) -> None:
        """Keep live Binance context (flow, premium, funding) for the models."""
        from parlay_bot.perpetuals.binance_context import BinanceContextFeed

        feed = BinanceContextFeed()
        self.perp_collector.market.binance_context = feed
        try:
            while not self.is_closed():
                try:
                    await asyncio.wait_for(feed.refresh(), timeout=25)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - optional model inputs only
                    _LOG.warning("Binance context refresh timed out or failed")
                await asyncio.sleep(30)
        finally:
            await feed.aclose()

    def _target_line_engine(self):
        """The owner target-line engine, built once and shared by
        the /line command and its grading sweep. The live read is
        this bot's own composite access path (the SpotReference
        composite the big-gap caller consults) and the venue read
        is the AutoHunt Polymarket reader — no second price engine.
        """
        if self.target_line_calls is None:
            from parlay_bot.perpetuals.target_line_calls import (
                TargetLineCalls,
            )

            async def reference_for(asset: str):
                return await self._composite_snapshot(
                    asset, datetime.now(UTC))

            async def polymarket_market(asset, horizon, *, opened):
                reader = self.auto_hunt.polymarket \
                    if self.auto_hunt is not None else None
                if reader is None:
                    return None
                notice = await reader.market(
                    asset, horizon, opened=opened)
                if notice is not None and notice.price_to_beat is None:
                    # The plain event read behind market() is
                    # CDN-cached and omits the window's strike for
                    # whole windows at a time; the reader's origin
                    # read exists for exactly that gap (see
                    # live_price_to_beat in polymarket_watch). A miss
                    # stays unknown — the venue price then shows
                    # without a line, exactly as before.
                    try:
                        strike = await reader.live_price_to_beat(
                            notice.slug)
                    except Exception:  # noqa: BLE001 - a venue
                        # display aid never breaks the consult
                        strike = None
                    if strike is not None:
                        from dataclasses import replace
                        notice = replace(
                            notice, price_to_beat=strike)
                return notice

            self.target_line_calls = TargetLineCalls(
                self.store, reference_for=reference_for,
                polymarket_market=polymarket_market)
        return self.target_line_calls

    async def _target_line_desk_loop(self) -> None:
        """The Desk-face door: poll the Desk worker, answer through
        the same target-line engine the /line command consults."""
        await self.wait_until_ready()
        from parlay_bot.perpetuals.target_line_desk import (
            TargetLineDeskBridge,
        )

        bridge = TargetLineDeskBridge(
            self._target_line_engine(),
            base_url=self.settings.rival_target_line_desk_url,
            secret=self.settings.rival_desk_line_secret.get_secret_value(),
        )
        _LOG.info("RivaL owner-line Desk door polling %s",
                  self.settings.rival_target_line_desk_url)
        try:
            await bridge.run()
        finally:
            await bridge.aclose()

    async def _target_line_loop(self) -> None:
        """Grading sweep for owner target-line calls (/line), and
        the watch sweep on the same cadence: standing watches are
        evaluated through the same engine consult and fire
        themselves the first time the call is genuinely confident."""
        await self.wait_until_ready()
        engine = self._target_line_engine()
        try:
            while not self.is_closed():
                try:
                    graded = await asyncio.wait_for(
                        engine.settle(), timeout=50)
                    if graded:
                        _LOG.info(
                            "RivaL owner-line calls graded=%d", graded)
                    watches = await asyncio.wait_for(
                        engine.evaluate_watches(), timeout=50)
                    if watches["fired"] or watches["closed"]:
                        _LOG.info(
                            "RivaL owner-line watches fired=%d "
                            "closed=%d", watches["fired"],
                            watches["closed"])
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - grading retries next sweep
                    _LOG.warning(
                        "RivaL owner-line grading cycle failed",
                        exc_info=True)
                await asyncio.sleep(60)
        finally:
            await engine.aclose()

    async def _kalshi_updown_loop(self) -> None:
        """Six-year model vs Kalshi 15-minute Up/Down (also Robinhood, Coinbase)."""
        from parlay_bot.perpetuals.kalshi_updown import KalshiUpDown
        from parlay_bot.perpetuals.polymarket_pooled import PolymarketPooledForecaster

        await self.wait_until_ready()
        tracker = KalshiUpDown(self.store, PolymarketPooledForecaster(
            self.perp_collector.market, self._pooled_model_set()))
        self.kalshi_updown = tracker
        turn = 0
        try:
            while not self.is_closed():
                try:
                    saved = await asyncio.wait_for(tracker.issue(), timeout=50)
                    if turn % 5 == 0:
                        settled = await asyncio.wait_for(tracker.settle(), timeout=50)
                        if saved or settled:
                            _LOG.info("RivaL Kalshi up/down recorded=%d settled=%d",
                                      saved, settled)
                    try:
                        await asyncio.wait_for(tracker.capture_inputs(), timeout=10)
                    except Exception as exc:  # noqa: BLE001 - forecasts and settlement already finished
                        _LOG.info("XMarket Kalshi capture deferred error=%s", type(exc).__name__)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - research only
                    _LOG.warning("RivaL Kalshi up/down cycle failed", exc_info=True)
                turn += 1
                await asyncio.sleep(60)
        finally:
            await tracker.aclose()

    async def _records_loop(self) -> None:
        """Nightly backup of the bot's own live records into the Drive warehouse."""
        import tempfile
        from pathlib import Path

        from parlay_bot.discord_app.memory_receipt import (
            census_start,
            log_job_census,
        )
        from parlay_bot.perpetuals.records_backup import RecordsBackup

        await self.wait_until_ready()
        await asyncio.sleep(600)
        backup = RecordsBackup(self.store, self.research_drive,
                               Path(tempfile.gettempdir()) / "rival-records")
        while not self.is_closed():
            _census_before = await asyncio.to_thread(census_start)
            # XMarket's completed-day proof must NOT depend on a successful
            # full records backup. A slow/failed backup otherwise suppresses
            # the only prospective Drive export before archive training.
            # The model reader deliberately has no reports folder. Use the
            # existing report publisher, independently of the optional loop.
            if self.research_loop_drive is not None:
                try:
                    if host_memory.snapshot().pressure:
                        _LOG.info("XMarket input export deferred: host memory pressure")
                    else:
                        from parlay_bot.perpetuals.xmarket_inputs import XmarketInputs
                        published = await asyncio.wait_for(XmarketInputs(self.store).publish_days(
                            self.research_loop_drive), timeout=180)
                        if published:
                            _LOG.info("XMarket completed-day source exports published=%d", published)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - optional export cannot affect records backup
                    _LOG.warning("XMarket input export deferred error=%s", type(exc).__name__)
            try:
                if not host_memory.snapshot().pressure:
                    await asyncio.wait_for(backup.run_once(), timeout=1800)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - backup must never affect the bot
                _LOG.exception("RivaL records backup failed; retrying next hour")
            await asyncio.to_thread(log_job_census, "records_backup", _census_before,
                                    self.store)
            await asyncio.sleep(3600)

    async def _status_loop(self) -> None:
        """Refresh one restart-safe status snapshot after startup settles."""
        await self.wait_until_ready()
        # Checks made seconds after a restart report startup noise (nothing
        # pinged yet, database busy). Let the bot settle before the first card.
        await asyncio.sleep(360)
        channel_id = self.settings.rival_status_channel_id
        from parlay_bot.discord_app.status_publisher import StatusPublisher

        publisher = StatusPublisher(self.store)
        channel = None
        while not self.is_closed():
            try:
                if channel is None:
                    channel = await self.fetch_channel(channel_id)
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(self.problem_log.flush, self.store), timeout=15)
                except Exception as exc:  # noqa: BLE001 - counts stay in memory and retry
                    _LOG.info("RivaL problem history not saved yet (%s)", type(exc).__name__)
                facts = await self._status_facts()
                embed, _, _ = build_embed(facts)
                await publisher.refresh(channel, embed, now=facts.now)
            except asyncio.CancelledError:
                raise
            except (discord.Forbidden, discord.NotFound) as exc:
                _LOG.warning(
                    "RivaL status channel %s unavailable (%s, Discord code %s): %s",
                    channel_id, type(exc).__name__, getattr(exc, "code", "?"),
                    "the ID is not a text channel the bot can see (copy it from the "
                    "channel itself, in a server the bot has joined)"
                    if isinstance(exc, discord.NotFound) or getattr(exc, "code", 0) == 50001
                    else "the bot needs View Channel, Send Messages and Embed Links there")
                channel = None
                await asyncio.sleep(600)
                continue
            except Exception:  # noqa: BLE001 - the card must never affect the bot
                _LOG.exception("RivaL status card update failed; retrying")
            await asyncio.sleep(120)

    async def _heartbeat_loop(self) -> None:
        """Healthchecks.io pings start only once Discord is actually ready."""
        assert self.heartbeat is not None
        await self.wait_until_ready()
        _LOG.info("RivaL Healthchecks.io heartbeat started")
        try:
            await self.heartbeat.run(self.is_closed)
        finally:
            await self.heartbeat.aclose()

    async def on_ready(self) -> None:
        self.discord_ready_at = datetime.now(UTC)
        _LOG.info(
            "RivaL Discord READY user_id=%s sync_count=%d",
            self.user.id if self.user else "unknown",
            self.command_sync_count,
        )

    async def _sports_results_loop(self) -> None:
        """Bounded, low-priority final-score audits for actual prior fixtures."""
        await self.wait_until_ready()
        await asyncio.sleep(45)
        assert self.sports_results is not None
        assert self.current_provider is not None
        while not self.is_closed():
            cycle_provider = "not_due"
            cycle_new_finals = 0
            cycle_reconciled = 0
            try:
                now = datetime.now(UTC)
                due = await asyncio.to_thread(
                    self.sports_results.due_fixtures, now=now, limit=8,
                )
                if due:
                    events = await asyncio.wait_for(
                        self.current_provider.get_result_events(tuple(due)), timeout=40,
                    )
                    seen = datetime.now(UTC)
                    verified = 0
                    affected: set[tuple[str, str]] = set()
                    for event in events:
                        if event.get("status", {}).get("finalized") is not True:
                            continue
                        try:
                            result = await asyncio.to_thread(
                                self.sports_results.save_finalized,
                                event, observed_at=seen,
                            )
                            verified += int(result == "inserted")
                            if result == "inserted":
                                affected.add((
                                    str(event["sportID"]), str(event["leagueID"]),
                                ))
                        except ResultIntegrityError:
                            _LOG.warning(
                                "RivaL finalized sports result withheld: conflicting "
                                "or incomplete provider evidence"
                            )
                    cycle_provider = "checked"
                    cycle_new_finals = verified
                    await asyncio.to_thread(
                        self.sports_results.mark_checked, due, now=seen,
                    )
                    for sport, league in affected:
                        review = await asyncio.to_thread(
                            self.sports_results.promotion_status,
                            sport=sport, league=league, now=seen,
                        )
                        _LOG.info(
                            "RivaL automatic research model governance "
                            "sport=%s league=%s status=%s settled=%d",
                            sport, league, review["status"],
                            review["settled_unique_events"],
                        )
                    _LOG.info(
                        "RivaL finalized score audit checked=%d newly_verified=%d",
                        len(due), verified,
                    )
            except QuotaReserveReached as exc:
                cycle_provider = "quota_deferred"
                _LOG.info("RivaL sports result audit deferred by quota reserve: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - quota/provider faults never block Discord
                cycle_provider = "unavailable"
                _LOG.exception("RivaL sports result verification unavailable")
            # This is local PostgreSQL work, not another provider request.
            # Run it even when no fixtures were due, the provider is down,
            # or the quota reserve prevented fetching any results.
            try:
                reconciled = await asyncio.to_thread(
                    self.sports_results.reconcile_unsettled, limit=100,
                )
                cycle_reconciled = len(reconciled)
                if reconciled:
                    _LOG.info(
                        "RivaL sports backlog repaired events=%d leagues=%d",
                        len(reconciled), len(set(reconciled)),
                    )
                for sport, league in set(reconciled):
                    review = await asyncio.to_thread(
                        self.sports_results.promotion_status,
                        sport=sport, league=league, now=datetime.now(UTC),
                    )
                    _LOG.info(
                        "RivaL recovered sports governance sport=%s league=%s "
                        "status=%s settled=%d",
                        sport, league, review["status"],
                        review["settled_unique_events"],
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - repair must not block Discord
                _LOG.exception("RivaL sports settlement reconciliation failed")
            try:
                remaining = await asyncio.to_thread(
                    sports_settlement_backlog, self.store,
                )
                excluded = await asyncio.to_thread(sports_settlement_exclusions, self.store)
                _LOG.info(
                    "RivaL sports DB integrity unsettled_finalized=%d exclusions=%s",
                    remaining, excluded,
                )
                await asyncio.to_thread(
                    self.store.set_runtime_state,
                    "rival:sports-results:last-cycle",
                    json.dumps({
                        "at": datetime.now(UTC).isoformat(),
                        "provider": cycle_provider,
                        "new_finals": cycle_new_finals,
                        "reconciled": cycle_reconciled,
                        "unsettled_finalized": remaining,
                        "exclusions": excluded,
                    }, sort_keys=True, separators=(",", ":")),
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - monitoring is best effort
                _LOG.exception("RivaL sports DB integrity check unavailable")
            # Every 30 minutes recheck saved results; provider-specific
            # 6-hour per-fixture retry and shared quota reserves remain intact.
            await asyncio.sleep(1800)

    async def _kalshi_research_loop(self) -> None:
        """Quietly collect real public Kalshi quotes and settled receipts.

        Rotate assets to cap REST load. Provider errors never interrupt
        Discord interaction handling and never create a notification.
        """
        await self.wait_until_ready()
        assets = ("BTC", "ETH", "SOL", "XRP")
        index = 0
        while not self.is_closed():
            started = time.monotonic()
            asset = assets[index % len(assets)]
            index += 1
            try:
                # _study is separate and asynchronous so it can't hold up UI.
                snapshot = await asyncio.wait_for(
                    self.kalshi_browser.browse(asset, refresh=True),
                    timeout=20,
                )
                _LOG.info(
                    "RivaL silent Kalshi research asset=%s series=%d "
                    "markets=%d notifications=0 ai_requests=0",
                    asset, snapshot.matched_series, len(snapshot.markets),
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOG.warning(
                    "RivaL silent Kalshi data unavailable asset=%s", asset,
                    exc_info=True,
                )
            await asyncio.sleep(max(1, 120 - (time.monotonic() - started)))

    async def _formula_loop(self) -> None:
        """Every ~10 s: the price formula's chance for each open contract.

        Reads Polymarket's verified quotes (shared, capped reader) and
        three independent USD spot references. All candidates share one frozen
        checkpoint and cost receipt per contract; never sends a message.
        """
        from parlay_bot.perpetuals.model_league import ASSETS, settlement_schema
        from parlay_bot.perpetuals.spot_reference import combine

        await self.wait_until_ready()
        while not self.is_closed():
            started = time.monotonic()
            try:
                await asyncio.gather(self.spot_reference.prepare(ASSETS),
                                     self.spot_reference.prepare_native(ASSETS))
                notices, sources, native = await asyncio.gather(
                    asyncio.wait_for(self.auto_hunt.polymarket.active(), timeout=12),
                    self.spot_reference.snapshots(ASSETS),
                    self.spot_reference.native_snapshots(ASSETS),
                )
                considered = 0
                for notice in notices:
                    schema = settlement_schema(notice)
                    reference = (native.get(notice.asset) if schema and "binance.com" in schema
                                 else combine(sources.get(notice.asset, {}), opens=notice.issued,
                                              now=datetime.now(UTC)))
                    await asyncio.to_thread(
                        self.formula_test.consider, notice, reference=reference,
                        learner=self.polymarket_research.learner,
                    )
                    considered += 1
                _LOG.debug("RivaL formula test considered=%d", considered)
                # Liveness check-in, not a result signal: the loop completed
                # a pass, so Sentry hears from it even when the listing was
                # empty and nothing was considered.
                heartbeat("rival-formula-test")
                try:
                    await self._capture_xmarket_history(notices)
                except Exception as exc:  # noqa: BLE001 - optional collection cannot fail the formula pass
                    _LOG.warning("XMarket history capture deferred error=%s", type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                _LOG.info("RivaL formula test: Polymarket listing slow; retrying")
            except Exception:  # noqa: BLE001 - research only, never blocks the bot
                _LOG.exception("RivaL formula test cycle failed")
            await asyncio.sleep(max(1, 10 - (time.monotonic() - started)))

    async def _capture_xmarket_history(self, notices) -> None:
        native = [n for n in notices if n.horizon == 15]
        if not native:
            return
        from parlay_bot.perpetuals.xmarket_inputs import XmarketInputs
        inputs = getattr(self, "xmarket_inputs", None)
        if inputs is None:
            inputs = self.xmarket_inputs = XmarketInputs(self.store)
        limiter = asyncio.Semaphore(2)
        async def capture(notice):
            async with limiter:
                try:
                    await asyncio.wait_for(inputs.capture_polymarket(
                        notice, self.auto_hunt.polymarket._http()), timeout=5)
                except Exception as exc:  # noqa: BLE001 - isolate each optional source
                    _LOG.warning("XMarket PM history unavailable asset=%s error=%s",
                                 notice.asset, type(exc).__name__)
        await asyncio.gather(*(capture(n) for n in native))

    async def _settlement_index_loop(self) -> None:
        """Flush recorded settlement-index ticks to the store.

        The venue clients hand ticks to the recorder on their receive
        paths (memory only); this loop persists the thinned series off
        those paths. Collection only, failure-isolated like every other
        research collector: a failed flush is logged and retried next
        cycle, and can never touch the bot's other work.
        """
        await self.wait_until_ready()
        await asyncio.to_thread(self.settlement_index.initialize)
        while not self.is_closed():
            try:
                await asyncio.to_thread(self.settlement_index.flush)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - research collection only
                _LOG.exception("RivaL settlement index flush failed")
            try:
                await asyncio.to_thread(self.spot_ref_recorder.flush)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - research collection only
                _LOG.exception("RivaL spot reference flush failed")
            await asyncio.sleep(self.settings.rival_settlement_index_seconds)

    async def _n1_collection_loop(self) -> None:
        """Hourly forward collection for the N1 options-implied pre-test.

        The design's historical Deribit surface archive is paid-only, so
        under the 2026-11-19 amendment the sample accrues live instead:
        the full Deribit BTC/ETH options surface and the open
        Polymarket threshold/barrier markets, snapshotted hourly from
        public APIs. The Kalshi threshold markets join the same cycle:
        the exploratory arm's venue archive has a moving coverage
        cutoff, so its sample accrues live too. Collection only: no
        wedge is computed, nothing reads these rows yet, and each
        source is failure-isolated -- a Deribit, Gamma or Kalshi
        outage leaves a gap in that hour's record and can never touch
        the bot's other work.
        """
        await self.wait_until_ready()
        if self.settings.rival_n1_surface_enabled:
            await asyncio.to_thread(self.options_surface.initialize)
        if self.settings.rival_n1_threshold_enabled:
            await asyncio.to_thread(self.threshold_markets.initialize)
        if self.settings.rival_n1_kalshi_threshold_enabled:
            await asyncio.to_thread(self.kalshi_thresholds.initialize)
        if self.settings.rival_n1_threshold_enabled \
                or self.settings.rival_n1_kalshi_threshold_enabled:
            await asyncio.to_thread(self.threshold_outcomes.initialize)
        # Every recorder loop's client rides a self-healing
        # transport (this one and the six below): a wedged pool is
        # rebuilt after repeated timeouts, with a WARNING, instead of
        # silently starving the loop's record until a restart — the
        # wedge shape PR #1071 fixed for the Polymarket reader.
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                transport=healing_transport("N1 recorder")) as client:
            while not self.is_closed():
                started = time.monotonic()
                try:
                    await self._capture_n1_collection(client)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - research collection only
                    _LOG.exception("RivaL N1 collection cycle failed")
                await asyncio.sleep(max(
                    1, self.settings.rival_n1_collection_seconds
                    - (time.monotonic() - started)))

    async def _capture_n1_collection(self, client) -> None:
        now = datetime.now(UTC)
        if self.settings.rival_n1_surface_enabled:
            try:
                receipt = await self.options_surface.capture(client, now=now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate the Deribit source
                _LOG.exception("RivaL N1 surface snapshot cycle failed")
            else:
                for currency, result in receipt.items():
                    if "error" in result:
                        _LOG.warning(
                            "RivaL N1 surface snapshot failed currency=%s "
                            "error=%s", currency, result["error"])
                    else:
                        _LOG.info(
                            "RivaL N1 surface snapshot currency=%s rows=%d "
                            "skipped=%d", currency, result["rows"],
                            result["skipped"])
        if self.settings.rival_n1_threshold_enabled:
            try:
                receipt = await self.threshold_markets.capture(client, now=now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate the Gamma source
                _LOG.exception("RivaL N1 threshold snapshot cycle failed")
            else:
                total = 0
                for slug, result in receipt.items():
                    if "error" in result:
                        _LOG.warning(
                            "RivaL N1 threshold snapshot failed series=%s "
                            "error=%s", slug, result["error"])
                    else:
                        total += result["rows"]
                _LOG.info("RivaL N1 threshold snapshot rows=%d", total)
        if self.settings.rival_n1_kalshi_threshold_enabled:
            try:
                receipt = await self.kalshi_thresholds.capture(client, now=now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate the Kalshi source
                _LOG.exception("RivaL N1 Kalshi threshold snapshot cycle failed")
            else:
                total = 0
                for ticker, result in receipt.items():
                    if "error" in result:
                        _LOG.warning(
                            "RivaL N1 Kalshi threshold snapshot failed "
                            "series=%s error=%s", ticker, result["error"])
                    else:
                        total += result["rows"]
                _LOG.info("RivaL N1 Kalshi threshold snapshot rows=%d", total)
        if self.settings.rival_n1_threshold_enabled \
                or self.settings.rival_n1_kalshi_threshold_enabled:
            try:
                receipt = await self.threshold_outcomes.settle(
                    client, now=now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate outcome settling
                _LOG.exception("RivaL threshold outcome settle cycle failed")
            else:
                resolved = sum(v["resolved"] for v in receipt.values())
                if resolved:
                    _LOG.info(
                        "RivaL threshold outcomes resolved=%d", resolved)

    async def _stock_collection_loop(self) -> None:
        """Shadow collection for the stock prediction-markets lane.

        Slice 1 (2026-12-01): on trading days only, snapshot the open
        Kalshi/Polymarket stock daily markets and the Yahoo underlying
        levels on the hybrid session grid (15 min to 15:00 ET, then
        5 min to the close). Collection only and silent -- nothing
        issues, grades or posts from these rows yet, and a failure here
        can never touch the bot's other work.
        """
        from parlay_bot.perpetuals.stock_calls import ISSUE_WINDOWS
        from parlay_bot.perpetuals.stock_thresholds import (
            ET,
            current_stamp,
            is_trading_day,
            session_close,
        )

        await self.wait_until_ready()
        await asyncio.to_thread(self.stock_thresholds.initialize)
        await asyncio.to_thread(self.stock_calls.initialize)
        await asyncio.to_thread(self.stock_outcomes.initialize)
        await asyncio.to_thread(self.stock_gate.initialize)
        await asyncio.to_thread(self.stock_learner.initialize)
        await asyncio.to_thread(self.stock_learner_v2.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                transport=healing_transport("stock recorder")) as client:
            checked_day = None
            last_stamp = None
            issued_windows: set[str] = set()
            while not self.is_closed():
                now = datetime.now(UTC)
                day = now.astimezone(ET).date()
                if checked_day != day:
                    checked_day = day
                    if is_trading_day(day):
                        try:
                            await self.stock_thresholds.cross_check_trading_day(
                                client, day)
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - advisory only
                            _LOG.exception(
                                "RivaL stock trading-day cross-check failed")
                        if self.settings.rival_stock_issuance_enabled:
                            # Earnings-calendar prefetch at the day
                            # roll (hours before the first window):
                            # persist today + the next trading day
                            # so issuance never depends on a live
                            # fetch at window time (2026-12-18 fix).
                            try:
                                preceipt = await \
                                    self.stock_calls.prefetch_earnings(
                                        client, day=day)
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001 - best effort
                                _LOG.exception(
                                    "RivaL stock earnings prefetch failed")
                            else:
                                _LOG.info(
                                    "RivaL stock earnings prefetch "
                                    "receipt=%s", preceipt)
                        if self.settings.rival_stock_learner_enabled:
                            try:
                                rreceipt = await \
                                    self.stock_learner.capture_reference(
                                        client, day=day)
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001 - shadow
                                _LOG.exception(
                                    "RivaL stock learner reference"
                                    " capture failed")
                            else:
                                _LOG.info(
                                    "RivaL stock learner reference"
                                    " receipt=%s", rreceipt)
                stamp = current_stamp(now)
                if stamp is not None and stamp != last_stamp:
                    last_stamp = stamp
                    try:
                        receipt = await self.stock_thresholds.capture(
                            client, now=stamp)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - collection only
                        _LOG.exception("RivaL stock collection cycle failed")
                    else:
                        if receipt.get("trading_day"):
                            _LOG.info(
                                "RivaL stock snapshot cycle receipt=%s",
                                receipt)
                # Slice 2 lane steps, each failure-isolated like the
                # collection step above: baseline issuance once per
                # window (10:00 / 13:00 ET, trading days), then venue
                # settlement after the close (or whenever due exist).
                if self.settings.rival_stock_issuance_enabled \
                        and is_trading_day(day):
                    for window in ISSUE_WINDOWS:
                        label = f"{day.isoformat()}T{window:%H:%M}"
                        if label in issued_windows:
                            continue
                        if now.astimezone(ET).time() < window:
                            continue
                        issued_windows.add(label)
                        try:
                            receipt = await self.stock_calls.issue(
                                client, now=now, window=window)
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - lane-local
                            _LOG.exception(
                                "RivaL stock issuance cycle failed")
                        else:
                            _LOG.info(
                                "RivaL stock issuance receipt=%s", receipt)
                        if self.settings.rival_stock_learner_enabled:
                            try:
                                from parlay_bot.perpetuals.stock_calls import window_label
                                lreceipt = await \
                                    self.stock_learner.issue_shadow(
                                        now=now,
                                        window_label=window_label(
                                            day, window))
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001 - shadow
                                _LOG.exception(
                                    "RivaL stock learner issuance failed")
                            else:
                                if lreceipt.get("issued"):
                                    _LOG.info(
                                        "RivaL stock learner receipt=%s",
                                        lreceipt)
                            # V2 shadow issuance mirrors the same
                            # window into its own tables; v1 above
                            # is untouched. Failure-isolated like
                            # every shadow step.
                            try:
                                from parlay_bot.perpetuals.stock_calls import window_label
                                v2receipt = await \
                                    self.stock_learner_v2.issue_shadow(
                                        now=now,
                                        window_label=window_label(
                                            day, window))
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001 - shadow
                                _LOG.exception(
                                    "RivaL stock learner v2 issuance"
                                    " failed")
                            else:
                                if v2receipt.get("issued"):
                                    _LOG.info(
                                        "RivaL stock learner v2"
                                        " receipt=%s", v2receipt)
                try:
                    after_close = now.astimezone(ET).time() >= \
                        session_close(day)
                    due = 0
                    if not after_close:
                        due = await asyncio.to_thread(
                            self.stock_outcomes.due_count, now)
                    if after_close or due:
                        receipt = await self.stock_outcomes.settle(
                            client, now=now)
                        if receipt.get("graded"):
                            _LOG.info(
                                "RivaL stock outcome receipt=%s", receipt)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - lane-local
                    _LOG.exception("RivaL stock outcome cycle failed")
                # Self-learning step: consume any newly written grades
                # and update the challenger's own weights. Shadow
                # only; a failure here can never touch issuance.
                if self.settings.rival_stock_learner_enabled:
                    try:
                        lreceipt = await asyncio.to_thread(
                            self.stock_learner.learn, now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - shadow only
                        _LOG.exception("RivaL stock learner update failed")
                    else:
                        if lreceipt.get("updated_calls"):
                            _LOG.info(
                                "RivaL stock learner update receipt=%s",
                                lreceipt)
                # V2 self-learning step, same isolation as v1's.
                if self.settings.rival_stock_learner_enabled:
                    try:
                        v2receipt = await asyncio.to_thread(
                            self.stock_learner_v2.learn, now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - shadow only
                        _LOG.exception(
                            "RivaL stock learner v2 update failed")
                    else:
                        if v2receipt.get("updated_calls"):
                            _LOG.info(
                                "RivaL stock learner v2 update"
                                " receipt=%s", v2receipt)
                # Call-source fallback watch: only entered when a
                # scope is armed to the learner (the setting is
                # non-empty). With the default empty setting this
                # block never runs and the switch stays disarmed.
                if self.settings.rival_stock_call_source:
                    try:
                        flipped = await asyncio.to_thread(
                            self.stock_source.evaluate_fallback, now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - switch guard
                        _LOG.exception(
                            "RivaL stock call-source fallback check"
                            " failed")
                    else:
                        if flipped:
                            _LOG.error(
                                "RivaL stock call source flipped back"
                                " to baseline: %s", flipped)
                await asyncio.sleep(
                    self.settings.rival_stock_collection_seconds)

    async def _pmus_collection_loop(self) -> None:
        """Shadow collection for the Polymarket US Up/Down lane.

        Slice 1 (2026-12-01): windows are rolling (5m to 1d), so there
        is no session grid -- every iteration re-discovers the live
        markets, snapshots their top of book, and records the
        Coinbase/Yahoo underlying proxies. Collection only and
        silent; every step is failure-isolated so a lane failure can
        never touch the bot's other work.
        """
        await self.wait_until_ready()
        await asyncio.to_thread(self.pmus_updown.initialize)
        await asyncio.to_thread(self.pmus_calls.initialize)
        await asyncio.to_thread(self.pmus_outcomes.initialize)
        await asyncio.to_thread(self.pmus_gate.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                transport=healing_transport("PMUS recorder")) as client:
            while not self.is_closed():
                now = datetime.now(UTC)
                try:
                    receipt = await self.pmus_updown.capture(
                        client, now=now)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - collection only
                    _LOG.exception("RivaL PMUS collection cycle failed")
                else:
                    _LOG.info(
                        "RivaL PMUS snapshot cycle receipt=%s", receipt)
                # Slice 2 lane steps, each failure-isolated like the
                # collection step above: baseline issuance on every
                # iteration (windows are rolling; eligibility is per
                # market), then venue settlement whenever due exist.
                if self.settings.rival_pmus_issuance_enabled:
                    try:
                        receipt = await self.pmus_calls.issue(now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception("RivaL PMUS issuance cycle failed")
                    else:
                        if receipt.get("issued"):
                            _LOG.info(
                                "RivaL PMUS issuance receipt=%s", receipt)
                    try:
                        due = await asyncio.to_thread(
                            self.pmus_outcomes.due_count, now)
                        if due:
                            receipt = await self.pmus_outcomes.settle(
                                client, now=now)
                            if receipt.get("graded"):
                                _LOG.info(
                                    "RivaL PMUS outcome receipt=%s",
                                    receipt)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception("RivaL PMUS outcome cycle failed")
                await asyncio.sleep(
                    self.settings.rival_pmus_collection_seconds)

    async def _pmus_weather_collection_loop(self) -> None:
        """Shadow collection for the Polymarket US weather lane.

        Slice 4 wiring (2026-12-01): the weather modules shipped
        unwired; this loop drives them. Every iteration re-discovers
        the daily high/low markets, snapshots their top of book, and
        records the NWS station forecasts; baseline issuance runs in
        its own 07:00-11:00 ET day-before window (eligibility is per
        market inside issue()); venue settlement runs whenever due
        markets exist. Collection + shadow issuance only and silent;
        every step is failure-isolated so a lane failure can never
        touch the bot's other work.

        Pacing note: one capture cycle reads ~173 markets; since
        the 2026-12-02 capture fix the recorder paces its gateway
        reads internally at 0.25 s (the Up/Down value) and treats a
        429 as cycle-level (back off, keep fetched rows, skip the
        rest of the cycle). The loop cadence --
        RIVAL_PMUS_WEATHER_COLLECTION_SECONDS defaults to 300 s --
        is the second control, and capture() failure-isolates per
        kind, so a thinned cycle degrades one iteration, not the
        lane.
        """
        await self.wait_until_ready()
        await asyncio.to_thread(self.pmus_weather.initialize)
        await asyncio.to_thread(self.pmus_weather_calls.initialize)
        await asyncio.to_thread(self.pmus_weather_outcomes.initialize)
        await asyncio.to_thread(self.pmus_weather_gate.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                transport=healing_transport("PMUS weather recorder")) as client:
            while not self.is_closed():
                now = datetime.now(UTC)
                try:
                    receipt = await self.pmus_weather.capture(
                        client, now=now)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - collection only
                    _LOG.exception(
                        "RivaL PMUS weather collection cycle failed")
                else:
                    _LOG.info(
                        "RivaL PMUS weather snapshot cycle receipt=%s",
                        receipt)
                # Lane steps, each failure-isolated like the collection
                # step above: baseline issuance, then venue settlement
                # whenever due markets exist.
                if self.settings.rival_pmus_weather_issuance_enabled:
                    try:
                        receipt = await self.pmus_weather_calls.issue(
                            now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception(
                            "RivaL PMUS weather issuance cycle failed")
                    else:
                        if receipt.get("issued"):
                            _LOG.info(
                                "RivaL PMUS weather issuance receipt=%s",
                                receipt)
                    try:
                        due = await asyncio.to_thread(
                            self.pmus_weather_outcomes.due_count, now)
                        if due:
                            receipt = \
                                await self.pmus_weather_outcomes.settle(
                                    client, now=now)
                            if receipt.get("graded"):
                                _LOG.info(
                                    "RivaL PMUS weather outcome "
                                    "receipt=%s", receipt)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception(
                            "RivaL PMUS weather outcome cycle failed")
                await asyncio.sleep(
                    self.settings.rival_pmus_weather_collection_seconds)

    async def _pmus_targets_collection_loop(self) -> None:
        """Shadow collection for the Polymarket US price-targets lane.

        Slice 5 wiring (2026-12-01): the target modules shipped
        unwired; this loop drives them. Every iteration re-discovers
        the one-touch target series, snapshots their top of book, and
        records the Deribit options surface the baseline calibrates
        from; baseline issuance runs inside issue() (at most one
        qualifying call per contract per UTC day); venue settlement
        runs whenever due markets exist. Collection + shadow
        issuance only and silent; every step is failure-isolated so
        a lane failure can never touch the bot's other work.

        Pacing: a full recorder capture() reads ~200 gateway
        detail/BBO reads and the gateway rate-limits rapid reads
        (errors after ~40 rapid reads). Since the 2026-12-02
        capture fix the recorder paces the reads INSIDE
        capture_series() at 0.25 s (the Up/Down value) and treats
        a 429 as series-level (back off, keep fetched rows, skip
        the rest of the series); this loop additionally drives the
        per-series capture_series() and per-asset
        capture_surface_asset() methods directly and sleeps
        _PMUS_TARGETS_PACE_SECONDS (0.35 s) between them. The
        hourly loop cadence (RIVAL_PMUS_TARGETS_COLLECTION_SECONDS
        defaults to 3600 s) is the third burst control, and
        capture_series() failure-isolates per market, so a
        429-thinned series degrades one iteration, not the lane.
        Surface assets are
        captured with payload=None, so SOL and XRP each fetch the
        shared USDC Deribit book themselves (one extra Deribit read
        per cycle, no gateway cost) instead of sharing one fetch.
        """
        await self.wait_until_ready()
        await asyncio.to_thread(self.pmus_targets.initialize)
        await asyncio.to_thread(self.pmus_target_calls.initialize)
        await asyncio.to_thread(self.pmus_target_outcomes.initialize)
        await asyncio.to_thread(self.pmus_target_gate.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                transport=healing_transport("PMUS targets recorder")) as client:
            while not self.is_closed():
                now = datetime.now(UTC)
                receipt: dict = {}
                for spec in PMUS_TARGET_SERIES_SPECS:
                    try:
                        part = await self.pmus_targets.capture_series(
                            client, spec, now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - one series local
                        _LOG.exception(
                            "RivaL PMUS targets capture failed "
                            "series=%s", spec.query)
                        part = {"error": "capture_failed"}
                    prior = receipt.get(spec.asset)
                    if prior and "discovered" in prior \
                            and "discovered" in part:
                        part = {
                            key: prior.get(key, 0) + part.get(key, 0)
                            for key in ("discovered", "rows", "skipped")}
                    receipt[spec.asset] = part
                    await asyncio.sleep(_PMUS_TARGETS_PACE_SECONDS)
                surface: dict = {}
                for asset in PMUS_TARGET_ASSETS:
                    try:
                        surface[asset] = \
                            await self.pmus_targets.capture_surface_asset(
                                client, asset, now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - one asset local
                        _LOG.exception(
                            "RivaL PMUS targets surface capture failed "
                            "asset=%s", asset)
                        surface[asset] = {"error": "capture_failed"}
                    await asyncio.sleep(_PMUS_TARGETS_PACE_SECONDS)
                receipt["surface"] = surface
                _LOG.info(
                    "RivaL PMUS targets snapshot cycle receipt=%s",
                    receipt)
                # Lane steps, each failure-isolated like the collection
                # step above: baseline issuance, then venue settlement
                # whenever due markets exist.
                if self.settings.rival_pmus_targets_issuance_enabled:
                    try:
                        receipt = await self.pmus_target_calls.issue(
                            now=now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception(
                            "RivaL PMUS targets issuance cycle failed")
                    else:
                        if receipt.get("issued"):
                            _LOG.info(
                                "RivaL PMUS targets issuance receipt=%s",
                                receipt)
                    try:
                        due = await asyncio.to_thread(
                            self.pmus_target_outcomes.due_count, now)
                        if due:
                            receipt = \
                                await self.pmus_target_outcomes.settle(
                                    client, now=now)
                            if receipt.get("graded"):
                                _LOG.info(
                                    "RivaL PMUS targets outcome "
                                    "receipt=%s", receipt)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - lane-local
                        _LOG.exception(
                            "RivaL PMUS targets outcome cycle failed")
                await asyncio.sleep(
                    self.settings.rival_pmus_targets_collection_seconds)

    async def _pmus_catalog_collection_loop(self) -> None:
        """Record-only warehouse for the rest of Polymarket US.

        Every iteration sweeps the venue's full open-catalog listing
        (pages of 500, paced) and snapshots the side prices of every
        market the live PMUS lanes do not already cover -- politics,
        macro, culture, tech, geopolitics, sports games and futures
        -- on a cadence tiered by time to that market's end (1h /
        6h / 24h / 48h), then reads back venue-published outcomes
        for recorded markets past their end date (bounded per
        cycle). Projected accrual ~80k rows/day (~10 MB/day) at the
        catalog measured 2026-12-01 (60,894 open markets); snapshot
        rows keep 35 days via retention. Record only and silent:
        no calls, no issuance, no grading, no gate; every step is
        failure-isolated so a warehouse failure can never touch the
        bot's other work.
        """
        await self.wait_until_ready()
        await asyncio.to_thread(self.pmus_catalog.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0),
                transport=healing_transport("PMUS catalog recorder")) as client:
            while not self.is_closed():
                now = datetime.now(UTC)
                try:
                    receipt = await self.pmus_catalog.capture(
                        client, now=now)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - collection only
                    _LOG.exception(
                        "RivaL PMUS catalog collection cycle failed")
                else:
                    _LOG.info(
                        "RivaL PMUS catalog cycle receipt=%s", receipt)
                await asyncio.sleep(
                    self.settings.rival_pmus_catalog_collection_seconds)

    async def _convergence_quote_loop(self) -> None:
        """Read-only executable book snapshots for the PM-lag re-measurement.

        The pre-test's one surviving slice (Polymarket lagging Kalshi) was
        measured at last/mid prices with no depth. This loop stores real
        best bid/ask + depth snapshots for the open 15-minute contracts on
        both venues so the effect can be re-measured at executable prices.
        Collection only: nothing reads these rows to forecast or alert,
        and a failure here can never touch the bot's other work.
        """
        await self.wait_until_ready()
        from parlay_bot.perpetuals.convergence_quotes import ConvergenceQuotes

        quotes = ConvergenceQuotes(self.store)
        await asyncio.to_thread(quotes.initialize)
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0),
                transport=healing_transport("convergence recorder")) as client:
            while not self.is_closed():
                started = time.monotonic()
                try:
                    await self._capture_convergence_quotes(quotes, client)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - research collection only
                    _LOG.exception("RivaL convergence quote cycle failed")
                # Wake on the configured cadence: recordings are throttled
                # to it per contract anyway, and every wake runs a full
                # active() scan -- polling faster would only multiply the
                # public REST bursts without adding a single snapshot.
                await asyncio.sleep(max(
                    1, self.settings.rival_convergence_quotes_seconds
                    - (time.monotonic() - started)))

    async def _capture_convergence_quotes(self, quotes, client) -> None:
        import re as _re

        from parlay_bot.discord_app.kalshi_public import _ROOT as _KALSHI_ROOT
        from parlay_bot.discord_app.polymarket_watch import CLOB as _CLOB
        from parlay_bot.perpetuals.kalshi_updown import SERIES as _KALSHI_SERIES

        cooldown = self.settings.rival_convergence_quotes_seconds
        clock = datetime.now(UTC)
        # Polymarket: the shared reader already enumerates the active
        # contracts; only the Up book is fetched, for the traded side.
        try:
            notices = await asyncio.wait_for(
                self.auto_hunt.polymarket.active(), timeout=16)
        except Exception as exc:  # noqa: BLE001 - isolate the PM source
            _LOG.info("Convergence quotes: PM listing unavailable error=%s",
                      type(exc).__name__)
            notices = []
        http = self.auto_hunt.polymarket._http()
        for notice in notices:
            if notice.horizon != 15:
                continue
            if not quotes.due("polymarket", notice.slug, clock,
                              cooldown_seconds=cooldown):
                continue
            try:
                res = await http.get(f"{_CLOB}/book",
                                     params={"token_id": notice.up_token_id})
                res.raise_for_status()
                book = res.json()
                if (not isinstance(book, dict)
                        or book.get("asset_id") != notice.up_token_id
                        or book.get("market") != notice.condition_id):
                    continue
                await asyncio.to_thread(
                    quotes.record_polymarket,
                    asset=notice.asset, slug=notice.slug,
                    window_open=notice.issued, window_close=notice.expires,
                    fee_rate=notice.fee_rate, book=book,
                    reference_level=notice.price_to_beat,
                    received_at=datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - isolate each contract
                _LOG.info("Convergence quotes: PM book unavailable asset=%s error=%s",
                          notice.asset, type(exc).__name__)
        # Track the open 15m contracts so the pass below can resolve
        # each one's price-to-beat once its window has closed.
        for notice in notices:
            if notice.horizon == 15:
                self._convergence_pm_windows[notice.slug] = notice
        # Polymarket publishes a window's price-to-beat only after the
        # window closes (see _resolve_closed_pm_reference), so no
        # in-window snapshot can carry it. Resolve each tracked
        # just-closed contract once, bounded to the minutes after
        # close; a contract Gamma never publishes for keeps an unknown
        # reference (excluded as strike_unavailable), never a proxy.
        for slug, tracked in list(self._convergence_pm_windows.items()):
            if tracked.expires > clock:
                continue
            if clock - tracked.expires > timedelta(minutes=10):
                self._convergence_pm_windows.pop(slug, None)
                continue
            if not quotes.due("polymarket_reference", slug, clock,
                              cooldown_seconds=cooldown):
                continue
            try:
                resolved = await _resolve_closed_pm_reference(
                    quotes, self.auto_hunt.polymarket, tracked, now=clock)
            except Exception as exc:  # noqa: BLE001 - isolate each contract
                _LOG.info(
                    "Convergence quotes: PM reference unavailable slug=%s error=%s",
                    slug, type(exc).__name__)
                resolved = False
            if resolved:
                self._convergence_pm_windows.pop(slug, None)
        # Kalshi: list each series' open markets and snapshot the book of
        # the contract whose 15-minute window contains now.
        for asset, series in _KALSHI_SERIES.items():
            try:
                rows = (await client.get(
                    _KALSHI_ROOT + "/markets",
                    params={"series_ticker": series, "status": "open",
                            "limit": 5})).json()["markets"]
            except Exception as exc:  # noqa: BLE001 - isolate each series
                _LOG.info("Convergence quotes: Kalshi listing unavailable series=%s error=%s",
                          series, type(exc).__name__)
                continue
            for row in rows:
                try:
                    opens = datetime.fromisoformat(str(row.get("open_time")))
                    closes = datetime.fromisoformat(str(row.get("close_time")))
                    ticker = str(row.get("ticker") or "")
                except (TypeError, ValueError):
                    continue
                if (opens.utcoffset() is None or closes.utcoffset() is None
                        or not opens <= clock < closes
                        or closes - opens != timedelta(minutes=15)
                        or _re.fullmatch(r"[A-Z0-9-]{5,80}", ticker) is None
                        or not ticker.startswith(series + "-")):
                    continue
                if not quotes.due("kalshi", ticker, clock,
                                  cooldown_seconds=cooldown):
                    continue
                try:
                    payload = (await client.get(
                        _KALSHI_ROOT + f"/markets/{ticker}/orderbook")).json()
                    await asyncio.to_thread(
                        quotes.record_kalshi,
                        asset=asset, ticker=ticker, window_open=opens,
                        window_close=closes, payload=payload,
                        reference_level=row.get("floor_strike"),
                        received_at=datetime.now(UTC))
                except Exception as exc:  # noqa: BLE001 - isolate each contract
                    _LOG.info("Convergence quotes: Kalshi book unavailable ticker=%s error=%s",
                              ticker, type(exc).__name__)

    async def _poly_research_loop(self) -> None:
        """Study genuine listed contracts silently, without consuming AI quota.

        The original market snapshot is frozen per exact contract. Only a
        verified binary terminal resolution can become a new training label.
        Never send DMs for price ticks or for incomplete model evidence.
        """
        await self.wait_until_ready()
        while not self.is_closed():
            started = time.monotonic()
            try:
                # One shared capped public read, not one network request per
                # Discord subscriber. Live tracker reuses the same reader.
                notices = await asyncio.wait_for(
                    self.auto_hunt.polymarket.active(), timeout=16,
                )
                budget = asyncio.Semaphore(2)

                async def study(notice, limiter=budget) -> bool:
                    async with limiter:
                        try:
                            from dataclasses import replace
                            # Only an authenticated, nonstale and same-source
                            # PolyBolt reference may feed oracle v2 training.
                            reference = (
                                self.polybolt.reference(notice)
                                if self.settings.rival_polybolt_enabled else None
                            )
                            enriched = (
                                replace(notice, oracle_reference=reference)
                                if reference is not None else notice
                            )
                            task = self.polymarket_research.schedule_study(
                                enriched, limit=2, cache_call=False,
                            )
                            if task is None:
                                return False
                            # The wait budget must not cancel the task that owns
                            # the still-running thread and its database slot.
                            try:
                                return await asyncio.wait_for(asyncio.shield(task), timeout=8)
                            except TimeoutError:
                                _LOG.warning(
                                    "RivaL silent Polymarket study still running after 8s "
                                    "asset=%s horizon=%s", notice.asset, notice.horizon,
                                )
                                return False
                        except Exception:  # noqa: BLE001 - isolate source
                            _LOG.exception(
                                "RivaL silent Polymarket study failed asset=%s horizon=%s",
                                notice.asset, notice.horizon,
                            )
                            return False

                studied = await asyncio.gather(*(study(n) for n in notices))
                if studied:
                    _LOG.info(
                        "RivaL silent Polymarket research observed=%d studied=%d "
                        "notifications=0 ai_requests=0",
                        len(notices), sum(studied),
                    )
                # Liveness check-in, not a result signal: the loop completed
                # a pass, so Sentry hears from it even when every study
                # timed out or was cap-rejected.
                heartbeat("rival-polymarket-learning")
                self.polymarket_research.maybe_settle(self.auto_hunt.polymarket)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                # Polymarket's public listing did not answer within 16 s. A slow
                # third-party read is routine; retry next pass without paging.
                _LOG.warning("RivaL silent Polymarket listing timed out; retrying in 90 s")
            except Exception:  # noqa: BLE001
                _LOG.exception("RivaL silent Polymarket learning temporarily unavailable")
            await asyncio.sleep(max(1, 90 - (time.monotonic() - started)))

    async def _trigger_window_notice(self, window_start: int,
                                       asset: str, horizon: int):
        """The validated notice for one (asset, horizon) window, or None.

        The shared reader enumerates the contract; the trigger watcher
        needs its identity (slug, tokens, condition) before it can poll
        the book itself. Gamma can lag a window open, so retry briefly
        (the Desk watcher retries its market lookup the same way); a
        window whose market never appears is skipped, never invented.

        The lookup asks the reader for THIS scope's market only. The
        earlier shape ran the reader's full 12-market bulk scan
        (``active()``) under a 16 s aggregate cap, once per scope loop
        per window — twelve scans of twelve markets at every window
        boundary. Measured 2026-12-03: from 2026-12-02T18:20Z every
        scan hit the cap (``TimeoutError`` in the bot log, repeating)
        and every scope skipped every window, while the same reader
        answered a single lookup in ~0.1 s. ``market()`` is the very
        call ``active()`` fans out to — same Gamma event read, same
        book identity checks, same usability gate, its own 8 s
        deadline — so the validation is unchanged; only the wasted
        eleven lookups and the unmeetable aggregate cap are gone.
        """
        deadline = window_start + 120
        opened = datetime.fromtimestamp(window_start, UTC)
        while int(time.time()) <= deadline:
            try:
                notice = await self.auto_hunt.polymarket.market(
                    asset, horizon, opened=opened)
            except Exception as exc:  # noqa: BLE001 - isolate the PM source
                _LOG.info("Trigger challenger: PM listing unavailable "
                          "error=%s", type(exc).__name__)
                notice = None
            if (notice is not None
                    and notice.asset == asset
                    and notice.horizon == horizon
                    and int(notice.issued.timestamp()) == window_start
                    and notice.condition_id and notice.up_token_id
                    and notice.down_token_id
                    and notice.up_token_id != notice.down_token_id):
                return notice
            await asyncio.sleep(10)
        return None

    async def _poly_trigger_loop(self) -> None:
        """Shadow-watch every trigger scope with the ported Desk rule.

        Engine rebuild slices 1 + S1b: ONE watcher per (asset, window)
        scope — BTC/ETH/SOL/XRP x 5m/15m/60m — each evaluating every
        pre-registered variant on each shared ~3s poll and recording
        into the challenger's own ledger tables only. It is never
        wired into selected() or any presented call; grading and
        scoring happen in the challenger's per-variant summaries
        against recorded terminal outcomes.
        """
        await self.wait_until_ready()
        from parlay_bot.perpetuals import (
            polymarket_composed as _composed,
        )
        from parlay_bot.perpetuals import (
            polymarket_composite_shadow as _composite_shadow,
        )
        from parlay_bot.perpetuals import (
            polymarket_composite_twap_sampler as _twap_sampler,
        )
        from parlay_bot.perpetuals import (
            polymarket_composite_wide_sampler as _wide_sampler,
        )
        from parlay_bot.perpetuals import (
            polymarket_learner_race as _learner_race,
        )
        from parlay_bot.perpetuals import (
            polymarket_shadow_flow as _shadow_flow,
        )
        from parlay_bot.perpetuals import polymarket_tournament as _tournament
        from parlay_bot.perpetuals import (
            polymarket_tournament_slots as _tournament_slots,
        )
        from parlay_bot.perpetuals import polymarket_trigger as _trigger
        from parlay_bot.perpetuals import (
            polymarket_trigger_measurement as _measurement,
        )
        from parlay_bot.perpetuals import polymarket_trigger_ws as _trigger_ws
        from parlay_bot.perpetuals import (
            polymarket_v2_shadow as _v2_shadow,
        )
        from parlay_bot.perpetuals import (
            polymarket_v3_learner as _v3_learner,
        )

        challenger = _trigger.PolymarketTriggerChallenger(self.store)
        measurement = _measurement.TriggerLearnerMeasurement(self.store)
        tournament = _tournament.PolymarketTournamentRecorder(self.store)
        tournament_slots = _tournament_slots.ScopeTournament(self.store)
        composed = _composed.PolymarketComposedEngine(
            self.store,
            entry_price_cap_enabled=bool(
                self.settings.rival_composed_entry_price_cap_enabled),
            biggap_fallback_enabled=bool(
                self.settings.rival_composed_biggap_fallback_enabled),
            biggap_fallback_shadow_expected=bool(
                self.settings.rival_composed_shadow_enabled),
            composite_primary_enabled=bool(
                self.settings
                .rival_composed_composite_primary_enabled),
            composite_primary_min_gap_bp=float(
                self.settings
                .rival_composed_composite_primary_min_gap_bp))
        composite_shadow = _composite_shadow.CompositeShadowRecorder(
            self.store)
        # Composite-TWAP sampler (2026-12-24): standing 2 s sampling
        # of the production composite into a container-local staging
        # file, for the strike-scored composite-TWAP measurement.
        # Measurement only — segregated file, no live surface reads
        # it; the Settings flag is its kill switch (off: never
        # constructed, never spawned, file never touched).
        twap_sampler = None
        if bool(self.settings.rival_composite_twap_sampler_enabled):
            twap_sampler = _twap_sampler.CompositeTwapSampler(
                self.spot_reference)
        # Trade-flow shadow test (pre-registered 2026-12-24):
        # a segregated tagger over the composite shadow's own
        # rows — signed trade flow before each decision plus the
        # live ask at the decision moment, into its own table
        # only. Measurement only; the Settings flag is its kill
        # switch (off: never constructed, never spawned, no tag
        # row written; the shadow's recording is untouched).
        flow_tagger = None
        if bool(self.settings.rival_shadow_flow_tagger_enabled):
            flow_tagger = _shadow_flow.ShadowFlowTagger(self.store)
        # RivaL v2 caller — SHADOW challenger (pre-registered
        # 2026-12-25): decides off the trailing 60 s average of
        # the composite into its own table only, graded in place.
        # No live calls, no DMs, no live surface reads it; the
        # Settings flag (default OFF) is its kill switch.
        v2_shadow = None
        if bool(self.settings.rival_v2_shadow_enabled):
            v2_shadow = _v2_shadow.V2ShadowCaller(self.store)
        # RivaL v3 learner — SHADOW challenger (pre-registered
        # 2026-12-27): the continuously-learning model; decides
        # off the composite gap + Kalshi's price + the market's
        # own price into its own tables only, graded in place.
        # No live calls, no DMs, no live surface reads it; the
        # Settings flag (default OFF) is its kill switch.
        v3_learner = None
        if bool(self.settings.rival_v3_learner_enabled):
            v3_learner = _v3_learner.V3Learner(self.store)
        # Composite wide-blend sampler (2026-12-24): standing 2 s
        # sampling of the venues the production composite does not
        # use (Kraken, OKX, Binance US, Bitfinex books) into its
        # OWN staging file, for the wide-blend strike measurement.
        # A separate module with its own HTTP client — it shares
        # nothing with the composite-TWAP sampler above, and its
        # flag defaults OFF. Measurement only; kill switch is the
        # flag (off: never constructed, never spawned, its file
        # never touched).
        wide_sampler = None
        if bool(
                self.settings
                .rival_composite_twap_wide_sampler_enabled):
            wide_sampler = _wide_sampler.CompositeWideSampler()
        race = _learner_race.LearnerRaceRecorder(self.store)
        parity = _trigger_ws.TriggerParityRecorder(self.store)
        spot_parity = _trigger.TriggerSpotParityRecorder(self.store)
        # Loop health record (2026-12-15): the durable in-loop
        # heartbeat for this whole chain. note() is memory-only and
        # never raises; the snapshot writer runs off-loop. A health
        # failure must never block or delay this loop's startup.
        from parlay_bot.perpetuals import loop_health as _loop_health
        health = _loop_health.LoopHealthRecorder(self.store)
        self._loop_health = health
        health.note("trigger_loop", "initialize",
                    action="initializing challenger/measurement/"
                           "composed/parity stores")
        try:
            await asyncio.to_thread(challenger.initialize)
            await asyncio.to_thread(measurement.initialize)
            await asyncio.to_thread(tournament.initialize)
            await asyncio.to_thread(tournament_slots.initialize)
            await asyncio.to_thread(composed.initialize)
            await asyncio.to_thread(composite_shadow.initialize)
            await asyncio.to_thread(race.initialize)
            await asyncio.to_thread(parity.initialize)
            await asyncio.to_thread(spot_parity.initialize)
            await asyncio.to_thread(health.initialize)
        except Exception:  # noqa: BLE001 - shadow lane never blocks startup
            _LOG.exception("RivaL trigger challenger initialization failed")
            health.note("trigger_loop", "initialize",
                        error="trigger challenger initialization failed")
            return
        self._spawn_worker(
            self._loop_health_loop(health), name="loop-health-writer")
        health.note("trigger_loop", "initialize",
                    action="stores initialized; health writer live")
        self._composed_engine = composed
        self._composite_shadow = composite_shadow
        self._composite_shadow_enabled = bool(
            self.settings.rival_composed_shadow_enabled)
        self._offset_lanes_enabled = bool(
            self.settings.rival_composed_offset_lanes_enabled)
        # S6: the live panel gates its headline call on this engine
        # while the callmaker flag is on (the service reads the flag
        # itself; with it off the engine reference is never used).
        self.polymarket_board.composed_engine = composed
        self._composed_enabled = bool(
            self.settings.rival_composed_engine_enabled)
        _LOG.info(
            "RivaL composed engine (shadow) enabled=%s callmaker=%s "
            "entry_price_cap=%s biggap_fallback=%s "
            "composite_primary=%s composite_primary_min_gap_bp=%s "
            "model=%s proposer=%s",
            self._composed_enabled,
            bool(self.settings.rival_composed_engine_callmaker),
            bool(self.settings.rival_composed_entry_price_cap_enabled),
            bool(self.settings.rival_composed_biggap_fallback_enabled),
            bool(self.settings
                 .rival_composed_composite_primary_enabled),
            float(self.settings
                  .rival_composed_composite_primary_min_gap_bp),
            _composed.MODEL, _composed.PROPOSER_MODEL)
        _LOG.info(
            "RivaL composite shadow (backup reference) enabled=%s "
            "model=%s method=%s — segregated ledger only, no live "
            "surface reads it",
            self._composite_shadow_enabled, _composite_shadow.MODEL,
            _composite_shadow.METHOD)
        self._composite_twap_sampler = twap_sampler
        if twap_sampler is not None:
            # The sampler initializes under its OWN guard: a
            # staging-file fault must never block or delay the
            # trigger chain's startup — on failure the sampler is
            # simply absent and the chain runs exactly as before.
            try:
                await asyncio.to_thread(twap_sampler.initialize)
            except Exception:  # noqa: BLE001 - measurement only
                _LOG.exception(
                    "RivaL composite TWAP sampler initialization "
                    "failed; sampler absent, chain unaffected")
                twap_sampler = None
                self._composite_twap_sampler = None
        if twap_sampler is not None:
            self._spawn_worker(
                self._composite_twap_sampler_loop(twap_sampler),
                name="composite-twap-sampler")
            _LOG.info(
                "RivaL composite TWAP sampler live model=%s "
                "grid=%.1fs assets=%s — staging file only, no live "
                "surface reads it",
                _twap_sampler.MODEL, _twap_sampler.GRID_S,
                ",".join(_twap_sampler.ASSETS))
        self._shadow_flow_tagger = flow_tagger
        if flow_tagger is not None:
            # The tagger initializes under its OWN guard, exactly
            # like the sampler: a tag-store fault must never block
            # or delay the trigger chain's startup — on failure
            # the tagger is simply absent and the chain runs
            # exactly as before.
            try:
                await asyncio.to_thread(flow_tagger.initialize)
            except Exception:  # noqa: BLE001 - measurement only
                _LOG.exception(
                    "RivaL shadow flow tagger initialization "
                    "failed; tagger absent, chain unaffected")
                flow_tagger = None
                self._shadow_flow_tagger = None
        if flow_tagger is not None:
            self._spawn_worker(
                self._shadow_flow_tagger_loop(flow_tagger),
                name="shadow-flow-tagger")
            _LOG.info(
                "RivaL shadow flow tagger live model=%s — own "
                "table only, no live surface reads it",
                _shadow_flow.MODEL)
        self._v2_shadow = v2_shadow
        if v2_shadow is not None:
            # The v2 shadow initializes under its OWN guard, like
            # the tagger: a v2-store fault must never block or
            # delay the trigger chain's startup.
            try:
                await asyncio.to_thread(v2_shadow.initialize)
            except Exception:  # noqa: BLE001 - shadow only
                _LOG.exception(
                    "RivaL v2 shadow initialization failed; "
                    "caller absent, chain unaffected")
                v2_shadow = None
                self._v2_shadow = None
        if v2_shadow is not None:
            self._spawn_worker(
                self._v2_shadow_loop(v2_shadow),
                name="v2-shadow-caller")
            _LOG.info(
                "RivaL v2 shadow caller live model=%s — own "
                "table only, no live calls, no live surface "
                "reads it", _v2_shadow.MODEL)
        self._v3_learner = v3_learner
        if v3_learner is not None:
            # The v3 learner initializes under its OWN guard,
            # like the v2 shadow: a v3-store fault must never
            # block or delay the trigger chain's startup.
            try:
                await asyncio.to_thread(v3_learner.initialize)
            except Exception:  # noqa: BLE001 - shadow only
                _LOG.exception(
                    "RivaL v3 learner initialization failed; "
                    "learner absent, chain unaffected")
                v3_learner = None
                self._v3_learner = None
        if v3_learner is not None:
            self._spawn_worker(
                self._v3_learner_loop(v3_learner),
                name="v3-learner")
            _LOG.info(
                "RivaL v3 learner live model=%s — own tables "
                "only, no live calls, no live surface reads it",
                _v3_learner.MODEL)
        self._composite_twap_wide_sampler = wide_sampler
        if wide_sampler is not None:
            # The wide sampler initializes under its OWN guard,
            # separately from the composite-TWAP sampler's: a fault
            # in either leaves the other — and the chain — exactly
            # as before.
            try:
                await asyncio.to_thread(wide_sampler.initialize)
            except Exception:  # noqa: BLE001 - measurement only
                _LOG.exception(
                    "RivaL composite wide-blend sampler "
                    "initialization failed; sampler absent, chain "
                    "unaffected")
                wide_sampler = None
                self._composite_twap_wide_sampler = None
        if wide_sampler is not None:
            self._spawn_worker(
                self._composite_twap_wide_sampler_loop(wide_sampler),
                name="composite-twap-wide-sampler")
            _LOG.info(
                "RivaL composite wide-blend sampler live model=%s "
                "grid=%.1fs assets=%s venues=%s — separate staging "
                "file only, no live surface reads it",
                _wide_sampler.MODEL, _wide_sampler.GRID_S,
                ",".join(_wide_sampler.ASSETS),
                ",".join(_wide_sampler.VENUES))
        _LOG.info(
            "RivaL fire-offset test lanes enabled=%s lanes=%s — "
            "pre-registered 2026-12-24, shadow rows only, no live "
            "surface reads them",
            self._offset_lanes_enabled,
            sorted(_composite_shadow.OFFSET_LANES))
        if self._composed_enabled:
            self._spawn_worker(
                self._composed_sweep_loop(composed, race),
                name="composed-engine-sweep")
        if self.auto_hunt.composed_dm_enabled:
            # Spawned with the trigger chain it reads: the loop
            # polls the composed ledger the engine writes here.
            # Its own flag is the kill switch; a delivery fault
            # must never reach the bot (the service loop is fully
            # guarded, this wrapper is the second wall).
            self._spawn_worker(
                self._composed_call_dm_loop(),
                name="composed-call-dm")
            _LOG.info(
                "RivaL composed call DM signals live — polymarket "
                "tier DMs carry the composed engine's calls")
        if self.auto_hunt.target_dm_enabled:
            # Spawned alongside the composed-call loop it shares
            # the delivery lock and daily cap with. Its own flag
            # (ANDed with the targets lane's flags) is the kill
            # switch; the service loop is fully guarded and this
            # wrapper is the second wall.
            self._spawn_worker(
                self._target_call_dm_loop(),
                name="target-call-dm")
            _LOG.info(
                "RivaL target call DM signals live — polymarket "
                "tier DMs also carry the PMUS price-target calls")
        self._spawn_worker(
            self._trigger_read_sweep_loop(
                measurement, tournament, tournament_slots),
            name="trigger-read-sweep")
        _LOG.info(
            "RivaL trigger challenger live (shadow) variants=%s scopes=%d: %s",
            [variant.model for variant in _trigger.VARIANTS],
            len(_trigger.SCOPES), _trigger.DESK_HISTORY_NOTE)
        # S4: the Virginia watcher's signed-issuance endpoint lives
        # on the bot host. It binds only when the shared secret is
        # configured; a bind failure never blocks the trigger loop.
        ingest_secret = os.environ.get("RIVAL_WATCHER_INGEST_SECRET", "")

        def _after_ingest(results):
            # Slice S5b: fires that just landed via the watcher
            # ingest get their as-of learner reads right away (the
            # read sweep covers everything else, including the stdin
            # receiver path and in-bot orphans).
            try:
                counts = measurement.record_missing_reads()
                if counts.get("recorded"):
                    _LOG.info(
                        "RivaL trigger ingest as-of reads recorded=%s "
                        "by_state=%s", counts["recorded"],
                        counts["by_state"])
            except Exception:  # noqa: BLE001 - reads never block ingest
                _LOG.exception("RivaL trigger ingest as-of reads failed")

        if ingest_secret:
            try:
                from parlay_bot.perpetuals import (
                    polymarket_trigger_ingest as _ingest,
                )
                await _ingest.start_http_endpoint(
                    challenger, secret=ingest_secret,
                    port=int(os.environ.get(
                        "RIVAL_WATCHER_INGEST_PORT", "8899")),
                    after_apply=_after_ingest)
            except Exception:  # noqa: BLE001 - endpoint is additive
                _LOG.exception("trigger ingest endpoint failed to bind")
        # No reader client is captured here: since PR #1071 the
        # PolymarketReader rebuilds (and closes) its shared client
        # after repeated timeouts, so a client captured once at
        # startup goes dead under its holders at the first rebuild.
        # The scope loops re-ask the reader for its current client on
        # every fetch instead (see _trigger_scope_loop).
        measure_tasks: set = set()
        health.note("trigger_loop", "watch_scopes",
                    action=f"watching {len(_trigger.SCOPES)} scopes")
        # The scopes' shared Coinbase client rides a self-healing
        # transport: a wedged pool is rebuilt after repeated timeouts
        # (with a WARNING) instead of failing every scope's spot
        # reads until a restart — the wedge shape PR #1071 fixed for
        # the Polymarket reader.
        async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0),
                transport=healing_transport("trigger Coinbase")) as client:
            await asyncio.gather(*(
                self._trigger_scope_loop(
                    challenger, measurement, measure_tasks, parity,
                    client, spot_parity,
                    asset=asset, window_seconds=window_seconds)
                for asset, window_seconds in _trigger.SCOPES))

    def _note_loop_health(self, loop_name: str, step: str, *,
                          action=None, error=None) -> None:
        """Report a loop component's current step to the health
        record. Memory-only and failure-isolated by construction
        (see perpetuals/loop_health.py); safe on the decision path.
        """
        recorder = getattr(self, "_loop_health", None)
        if recorder is not None:
            recorder.note(loop_name, step, action=action, error=error)

    async def _loop_health_loop(self, recorder) -> None:
        """Persist the loop health record on a fixed cadence.

        Runs in its own worker, writes in a worker thread, and
        swallows every failure (record_snapshot already does; this
        loop is the second wall). It touches nothing on the
        decision path."""
        from parlay_bot.perpetuals.loop_health import (
            SNAPSHOT_INTERVAL_SECONDS,
        )
        while not self.is_closed():
            try:
                await asyncio.to_thread(recorder.record_snapshot)
            except Exception:  # noqa: BLE001 - health never fatal
                _LOG.exception("RivaL loop health snapshot loop failed")
            await asyncio.sleep(SNAPSHOT_INTERVAL_SECONDS)

    async def _composite_twap_sampler_loop(self, sampler) -> None:
        """Run the composite-TWAP sampler for the life of the
        process. Measurement only: the sampler writes solely to
        its own staging file and is fully guarded internally; this
        wrapper is the second wall, in the loop-health loop's
        shape. A sampler fault must never reach the bot."""
        try:
            await sampler.run_forever(should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - measurement never fatal
            _LOG.exception("RivaL composite TWAP sampler loop failed")

    async def _v2_shadow_loop(self, caller) -> None:
        """Run the v2 shadow caller for the life of the process.
        Shadow only: the caller writes solely to its own table
        and is fully guarded internally; this wrapper is the
        second wall. A v2 fault must never reach the bot."""
        try:
            await caller.run_forever(should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - shadow never fatal
            _LOG.exception("RivaL v2 shadow caller loop failed")

    async def _v3_learner_loop(self, learner) -> None:
        """Run the v3 learner for the life of the process.
        Shadow only: the learner writes solely to its own
        tables and is fully guarded internally; this wrapper is
        the second wall. A v3 fault must never reach the bot."""
        try:
            await learner.run_forever(should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - shadow never fatal
            _LOG.exception("RivaL v3 learner loop failed")

    async def _shadow_flow_tagger_loop(self, tagger) -> None:
        """Run the trade-flow shadow tagger for the life of the
        process. Measurement only: the tagger writes solely to
        its own table and is fully guarded internally; this
        wrapper is the second wall, in the sampler loop's shape.
        A tagger fault must never reach the bot."""
        try:
            await tagger.run_forever(should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - measurement never fatal
            _LOG.exception("RivaL shadow flow tagger loop failed")
    async def _composite_twap_wide_sampler_loop(self, sampler) -> None:
        """Run the composite wide-blend sampler for the life of
        the process. Measurement only: the sampler writes solely
        to its own staging file and is fully guarded internally;
        this wrapper is the second wall. A wide-sampler fault
        must never reach the bot or the composite-TWAP sampler."""
        try:
            await sampler.run_forever(should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - measurement never fatal
            _LOG.exception(
                "RivaL composite wide-blend sampler loop failed")

    async def _composed_call_dm_loop(self) -> None:
        """Run the Auto-Hunt composed-call DM loop for the life of
        the process (2026-12-24). Delivery only: the loop reads the
        composed ledger and sends opted-in subscribers their call
        DMs; it decides nothing and writes nothing but delivery
        records. Guarded like the TWAP sampler loop — a delivery
        fault must never reach the bot."""
        try:
            await self.auto_hunt.run_composed_call_loop(
                should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - delivery never fatal
            _LOG.exception("RivaL composed call DM loop failed")

    async def _target_call_dm_loop(self) -> None:
        """Run the Auto-Hunt price-target call DM loop for the
        life of the process (2026-12-24). Delivery only: the loop
        reads the target family's issuance ledger and sends
        opted-in subscribers their call DMs; it decides nothing
        and writes nothing but delivery records. Guarded like
        the composed-call loop — a delivery fault must never
        reach the bot."""
        try:
            await self.auto_hunt.run_target_call_loop(
                should_stop=self.is_closed)
        except Exception:  # noqa: BLE001 - delivery never fatal
            _LOG.exception("RivaL target call DM loop failed")

    async def _composed_sweep_loop(self, composed, race=None) -> None:
        """Slice S5 replay sweep: compose any base-variant S2 read
        that has no composed decision yet (the pre-S5 backlog,
        watcher-raced fires, restarts). A decision is a pure function
        of the recorded read + call, so replay writes exactly what
        live composition would have. Runs only while the composed
        engine's enable flag is on; the flag is the kill switch.

        The learner race rides this sweep (owner order 2026-12-15):
        after composition, each new decision is paired with the
        frozen learner's would-be output on the same recorded
        features. Shadow only — the race reads the decisions ledger
        and the one-time freeze, writes only its own tables, and
        never feeds a decision.

        The self-improvement evaluation rides the same sweep
        (2026-12-16), throttled: it judges the calibration layer's
        prospective record and the learner race's forward pairs,
        and writes the promotion / demotion / verdict records the
        decision path consults. It touches no thresholds — it only
        keeps the standing states fresh and logs transitions.

        Per-scope since Phase 2 (2026-12-19): the evaluation is
        the per-scope loop — every scope's calibration and race
        judged on that scope's own rows, transitions logged per
        scope, and the consult reads the per-scope records. The
        pooled loop is no longer the live judge."""
        from parlay_bot.perpetuals import (
            polymarket_scope_calibration as _scope_improvement,
        )
        improvement = _scope_improvement.ScopeImprovementLoop(
            composed.store)
        last_improvement_at = 0.0
        while not self.is_closed():
            try:
                self._note_loop_health(
                    "composed_sweep", "compose_pending",
                    action="composing pending reads")
                counts = await asyncio.to_thread(composed.compose_pending)
                self._note_loop_health(
                    "composed_sweep", "compose_pending",
                    action=f"counts={counts}")
                if counts.get("composed"):
                    _LOG.info(
                        "RivaL composed engine sweep composed=%s "
                        "by_decision=%s", counts["composed"],
                        {key: counts[key] for key in
                         ("agree", "veto", "skip", "cold", "unavailable",
                          "capped")})
            except Exception as exc:  # noqa: BLE001 - shadow only, never fatal
                _LOG.exception("RivaL composed engine sweep failed")
                self._note_loop_health(
                    "composed_sweep", "compose_pending",
                    error=f"{type(exc).__name__}: {exc}")
            if race is not None:
                try:
                    race_counts = await asyncio.to_thread(race.race_pending)
                    freeze = race_counts.get("freeze") or {}
                    if freeze.get("frozen"):
                        _LOG.info(
                            "RivaL learner race FROZEN freeze_id=%s "
                            "frozen_at=%s scopes=%s",
                            freeze.get("freeze_id"),
                            freeze.get("frozen_at"),
                            [(scope["asset"], scope["horizon"],
                              scope["weights_sha256"][:12],
                              scope["weights_updates"])
                             for scope in freeze.get("scopes", [])])
                    if race_counts.get("recorded"):
                        _LOG.info(
                            "RivaL learner race sweep recorded=%s "
                            "by_frozen_state=%s freeze_id=%s",
                            race_counts["recorded"],
                            race_counts["by_frozen_state"],
                            freeze.get("freeze_id"))
                except Exception:  # noqa: BLE001 - shadow only, never fatal
                    _LOG.exception("RivaL learner race sweep failed")
            if time.monotonic() - last_improvement_at >= 600:
                last_improvement_at = time.monotonic()
                try:
                    verdicts = await asyncio.to_thread(
                        improvement.evaluate_once)
                    promoted = sorted(
                        key for key, subjects in verdicts.items()
                        if (subjects.get("calibration") or {}).get(
                            "status") == "promoted")
                    _LOG.info(
                        "RivaL per-scope improvement evaluation "
                        "scopes=%d promoted_scopes=%s",
                        len(verdicts), promoted)
                except Exception:  # noqa: BLE001 - evaluation never fatal
                    _LOG.exception(
                        "RivaL composed improvement evaluation failed")
            await asyncio.sleep(120)

    async def _trigger_read_sweep_loop(self, measurement,
                                       tournament=None,
                                       tournament_slots=None) -> None:
        """Slice S5b read sweep: every trigger call eventually
        carries a learner read. Fires whose fire-moment read never
        landed — Virginia-watcher-origin fires (the S2 observer runs
        only on the in-bot watcher's own fires) and in-bot orphans
        (a lost measurement task, a container death between fire and
        read) — receive an as-of read instead: provenance-labeled
        ``ingest_asof``, computed only from data recorded at or
        before the fire, and never a fabricated fire-moment scoring.
        The composed sweep then composes those reads like any other.
        Measurement is unconditional shadow work, so this sweep is
        not behind the composed engine's flag.

        The per-slot tournament projection rides this sweep
        (Phase 1, 2026-12-19): the registry's unified rows are
        projected from the source ledgers on the same cadence —
        the same class of unconditional shadow recording, and
        sequential within this loop rather than phase-aligned
        with the composed sweep's own anti-joins.

        The LIVE tournament evaluation rides it too (Phase 3,
        2026-12-19), throttled to 600 s like the improvement
        evaluation: after the projection, each scope's slot is
        judged on its paired prospective record — kills,
        promotions, decay — and any holder change is logged with
        its evidence in the slot log. The composed engine's own
        composition and presentation paths are untouched; the
        slot state is the read model for whose calls are live
        in a scope."""
        last_slot_evaluation_at = 0.0
        while not self.is_closed():
            try:
                self._note_loop_health(
                    "read_sweep", "record_missing_reads",
                    action="recording missing learner reads")
                counts = await asyncio.to_thread(
                    measurement.record_missing_reads)
                self._note_loop_health(
                    "read_sweep", "record_missing_reads",
                    action=f"counts={counts}")
                if counts.get("recorded"):
                    _LOG.info(
                        "RivaL trigger read sweep recorded=%s "
                        "by_state=%s errors=%s",
                        counts["recorded"], counts["by_state"],
                        counts["errors"])
            except Exception as exc:  # noqa: BLE001 - shadow only, never fatal
                _LOG.exception("RivaL trigger read sweep failed")
                self._note_loop_health(
                    "read_sweep", "record_missing_reads",
                    error=f"{type(exc).__name__}: {exc}")
            if tournament is not None:
                try:
                    self._note_loop_health(
                        "tournament_sweep", "record_pending",
                        action="projecting tournament rows")
                    t_counts = await asyncio.to_thread(
                        tournament.record_pending)
                    self._note_loop_health(
                        "tournament_sweep", "record_pending",
                        action=f"counts={t_counts}")
                    if t_counts.get("projected") or t_counts.get("graded"):
                        _LOG.info(
                            "RivaL tournament sweep projected=%s "
                            "graded=%s incumbent=%s trigger_fired=%s "
                            "trigger_no_fire=%s learner_direction=%s",
                            t_counts["projected"], t_counts["graded"],
                            t_counts["incumbent"],
                            t_counts["trigger_fired"],
                            t_counts["trigger_no_fire"],
                            t_counts["learner_direction"])
                except Exception as exc:  # noqa: BLE001 - shadow only
                    _LOG.exception("RivaL tournament sweep failed")
                    self._note_loop_health(
                        "tournament_sweep", "record_pending",
                        error=f"{type(exc).__name__}: {exc}")
            if tournament_slots is not None and (
                    time.monotonic() - last_slot_evaluation_at >= 600):
                last_slot_evaluation_at = time.monotonic()
                try:
                    self._note_loop_health(
                        "tournament_slots", "evaluate_once",
                        action="judging per-scope slots")
                    results = await asyncio.to_thread(
                        tournament_slots.evaluate_once)
                    self._note_loop_health(
                        "tournament_slots", "evaluate_once",
                        action=f"scopes={len(results)}")
                    transitions = {
                        scope: result["transition"]
                        for scope, result in results.items()
                        if result.get("transition")}
                    if transitions:
                        _LOG.warning(
                            "RivaL tournament slot transitions: %s",
                            transitions)
                except Exception as exc:  # noqa: BLE001 - never fatal
                    _LOG.exception(
                        "RivaL tournament slot evaluation failed")
                    self._note_loop_health(
                        "tournament_slots", "evaluate_once",
                        error=f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(120)

    async def _measure_trigger_fire(self, measurement, fire) -> None:
        """Slice S2: read the full-context learner at one trigger fire.

        Runs off the watcher's poll loop (scheduled by the fire
        observer) so measurement latency never delays a poll. The
        notice and oracle reference are captured fresh at fire time —
        the same inputs the learner itself studies from — and the read
        is stored even when the learner cannot be evaluated, with the
        state saying why. Issuance is never touched here."""
        self._note_loop_health(
            "measure_trigger_fire", "notice_capture",
            action=f"slug={fire.get('slug')}")
        try:
            from dataclasses import replace

            from parlay_bot.perpetuals.polybolt_twap import (
                BOUNDARY_TICK_MAX_OFFSET_SECONDS,
            )
            from parlay_bot.perpetuals.polymarket_trigger_measurement import (
                REFERENCE_CAPTURE_BUDGET_SECONDS,
                REFERENCE_CAPTURE_EXPIRY_MARGIN_SECONDS,
                REFERENCE_CAPTURE_INTERVAL_SECONDS,
                reference_failure_is_transient,
            )
            # Bounded capture retry (rectification build 1b): the
            # single-shot capture measured 66 of 88 reads failing on
            # ``notice_incomplete`` — Gamma publishes a window's
            # price-to-beat minutes after it opens, so the notice
            # fetched at the fire instant usually lacks a field the
            # reference requires. Attempt 1 is the historical single
            # shot (bulk scan + one diagnostic); retries re-fetch the
            # fire's OWN market with a single-market read and re-run
            # the diagnostic, inside the window's remaining life.
            # Every attempt re-validates against the unchanged
            # reference bars; a capture that never completes records
            # its final reason and its attempt count.
            attempts = 0
            notice = None
            reference = None
            reference_reason = None
            strike_source = None
            boundary_logged = False
            notice_substituted = False
            capture_started = time.monotonic()
            while True:
                attempts += 1
                if attempts == 1:
                    try:
                        notices = await asyncio.wait_for(
                            self.auto_hunt.polymarket.active(), timeout=16,
                        )
                    except Exception:  # noqa: BLE001 - missing inputs
                        notices = []
                    notice = next(
                        (n for n in notices if n.slug == fire["slug"]),
                        None)
                else:
                    try:
                        fresh = await asyncio.wait_for(
                            self.auto_hunt.polymarket.market(
                                fire["asset"], int(fire["horizon"]),
                                opened=fire["issued_at"]),
                            timeout=16)
                    except Exception:  # noqa: BLE001 - keep prior notice
                        fresh = None
                    if fresh is not None:
                        if fresh.slug != fire["slug"]:
                            break  # not this fire's market; stop
                        notice = fresh
                        notice_substituted = False
                reference = None
                reference_reason = None
                if (notice is not None
                        and self.settings.rival_polybolt_enabled):
                    try:
                        reference, reference_reason = (
                            self.polybolt.reference_diagnostic(notice))
                    except Exception:  # noqa: BLE001 - recorded as missing
                        reference, reference_reason = None, None
                    if reference is not None:
                        # The notice carried the venue's own strike:
                        # the Gamma path, unchanged and primary —
                        # unless this notice is one an earlier attempt
                        # substituted the boundary tick into and the
                        # re-fetch never replaced it.
                        strike_source = ("boundary_tick"
                                         if notice_substituted
                                         else "gamma")
                    elif (reference_reason == "notice_incomplete"
                            and notice.price_to_beat is None
                            and notice.resolution_source):
                        # Boundary-tick fallback (2026-12-15, audit
                        # faults #1/#2): Gamma has not published this
                        # window's price-to-beat, and waiting cannot
                        # cure it in-window — the value is
                        # definitionally the Chainlink TWAP-60s at
                        # the window boundary, which this bot's own
                        # stream already observed (measured p90
                        # |err| 0.64 bp against Gamma's published
                        # strike). Substitute the snapshotted
                        # boundary tick as the strike and re-run the
                        # SAME diagnostic: every other bar (rules,
                        # freshness, alignment, volatility) still
                        # has to pass on its own. No tick within the
                        # fail-closed bound = no substitution, and
                        # the capture retries Gamma as before.
                        tick = self.polybolt.boundary_tick(
                            notice.asset, notice.issued)
                        if tick is not None:
                            notice = replace(
                                notice, price_to_beat=tick.price)
                            notice_substituted = True
                            strike_source = "boundary_tick"
                            try:
                                reference, reference_reason = (
                                    self.polybolt.reference_diagnostic(
                                        notice))
                            except Exception:  # noqa: BLE001
                                reference, reference_reason = None, None
                            if reference is not None \
                                    and not boundary_logged:
                                boundary_logged = True
                                _LOG.info(
                                    "RivaL trigger S2 boundary-tick "
                                    "strike slug=%s asset=%s "
                                    "offset_s=%.1f — Gamma notice "
                                    "incomplete, stream boundary tick "
                                    "supplied the strike",
                                    fire["slug"], notice.asset,
                                    abs((tick.observed_at
                                         - notice.issued)
                                        .total_seconds()))
                if reference is not None:
                    break
                if not reference_failure_is_transient(
                        notice_found=notice is not None,
                        reason=reference_reason):
                    break
                if (time.monotonic() - capture_started
                        >= REFERENCE_CAPTURE_BUDGET_SECONDS):
                    break
                if notice is not None and (
                    notice.expires - datetime.now(UTC)
                ).total_seconds() <= REFERENCE_CAPTURE_EXPIRY_MARGIN_SECONDS:
                    break
                await asyncio.sleep(REFERENCE_CAPTURE_INTERVAL_SECONDS)
            if (reference is None
                    and reference_reason == "notice_incomplete"
                    and notice is not None
                    and notice.price_to_beat is None):
                # The fail-closed branch of the boundary-tick
                # fallback: no Gamma strike after the full capture
                # budget AND no stream tick within the bound of the
                # window open — the read records missing_features
                # rather than inventing a strike.
                _LOG.info(
                    "RivaL trigger S2 strike fail-closed slug=%s "
                    "asset=%s attempts=%d — no Gamma price-to-beat "
                    "and no boundary tick within %ss of the window "
                    "open; read records missing_features",
                    fire["slug"], fire["asset"], attempts,
                    BOUNDARY_TICK_MAX_OFFSET_SECONDS)
            self._note_loop_health(
                "measure_trigger_fire", "record_read",
                action=f"slug={fire['slug']} attempts={attempts} "
                       f"reference_reason={reference_reason} "
                       f"strike_source={strike_source}")
            state = await asyncio.to_thread(
                measurement.record_for_fire,
                fire=fire, notice=notice, reference=reference,
                reference_reason=reference_reason,
                reference_attempts=attempts,
                strike_source=strike_source)
            self._note_loop_health(
                "measure_trigger_fire", "record_read",
                action=f"slug={fire['slug']} state={state} "
                       f"attempts={attempts}")
            _LOG.info(
                "RivaL trigger S2 measurement slug=%s variant=%s state=%s",
                fire["slug"], fire["trigger_model"], state)
            async def _compose_step():
                # Slice S5: compose the base variant's fires into
                # the composed engine's shadow ledger, from the read
                # just recorded. Other variants are measured, not
                # composed — the base rule is the proposer. Flag
                # off = no writes.
                composed = getattr(self, "_composed_engine", None)
                if (composed is not None
                        and getattr(self, "_composed_enabled", False)):
                    from parlay_bot.perpetuals.polymarket_trigger import (
                        MODEL as _BASE_MODEL,
                    )
                    if fire["trigger_model"] == _BASE_MODEL:
                        self._note_loop_health(
                            "measure_trigger_fire", "compose_decision",
                            action=f"slug={fire['slug']}")
                        decision = await asyncio.to_thread(
                            composed.compose_for_slug, fire["slug"])
                        self._note_loop_health(
                            "measure_trigger_fire", "compose_decision",
                            action=f"slug={fire['slug']} "
                                   f"decision={decision}")
                        _LOG.info(
                            "RivaL composed engine slug=%s decision=%s",
                            fire["slug"], decision)

            async def _shadow_step():
                # Backup-reference shadow (2026-12-23): the same
                # base fire, scored a second time from the
                # SpotReference composite in place of the TWAP
                # reference, into the shadow's own segregated
                # ledger. It runs whether the primary read succeeded
                # or failed — the failure rows are the outage record,
                # the success rows are the overlap the fallback
                # proofs are measured on — and it is fully guarded:
                # a shadow failure never reaches the read or the
                # decision, which are recorded exactly as they would
                # have been without it.
                shadow = getattr(self, "_composite_shadow", None)
                if (shadow is not None
                        and getattr(self, "_composite_shadow_enabled",
                                    False)):
                    from parlay_bot.perpetuals import (
                        polymarket_composite_shadow as _shadow_mod,
                    )
                    from parlay_bot.perpetuals.polymarket_trigger import (
                        MODEL as _BASE_MODEL,
                    )
                    # Fire-offset test (pre-registered 2026-12-24):
                    # with the test's flag on, the shadow also
                    # records the offset lanes' fires, each under
                    # its own trigger-model identity; the base lane
                    # (the +120 s control) is recorded exactly as
                    # before, and with the flag off the gate is the
                    # original base-only one.
                    _shadow_lane = (
                        fire["trigger_model"] == _BASE_MODEL
                        or (getattr(self, "_offset_lanes_enabled",
                                    False)
                            and fire["trigger_model"]
                            in _shadow_mod.OFFSET_LANES))
                    if _shadow_lane:
                        self._note_loop_health(
                            "measure_trigger_fire", "composite_shadow",
                            action=f"slug={fire['slug']}")
                        shadow_state = \
                            await self._record_composite_shadow(
                                shadow, fire=fire, notice=notice,
                                reference=reference,
                                primary_state=state,
                                strike_source=strike_source)
                        self._note_loop_health(
                            "measure_trigger_fire", "composite_shadow",
                            action=f"slug={fire['slug']} "
                                   f"state={shadow_state}")
                        _LOG.info(
                            "RivaL composite shadow slug=%s state=%s",
                            fire["slug"], shadow_state)

            # Big-gap fallback ordering (2026-12-23): composition
            # consults the shadow's recorded recomputation when the
            # primary read died on the refused TWAP stream, so in
            # exactly that state the shadow records FIRST and its row
            # exists by composition time. In every other state the
            # order is the original one — compose, then shadow — and
            # the fallback cannot trigger. The composite-primary
            # mode (2026-12-24) consults the same row in the same
            # state and rides this same ordering. (In the
            # stream-down state
            # the shadow row's primary_decision context reads None:
            # no composed decision exists yet at its write time. Its
            # own computation, decision and grading are unchanged.)
            # The ordering alone does not close the race, though:
            # this step's shadow can spend minutes in its notice
            # refresh while the 120 s replay sweep reaches the same
            # pending read — the 2026-12-24 eth-updown-1h miss,
            # composed by the sweep 29 s before its shadow row
            # landed. The sweep therefore defers a stream-refusal
            # read until its shadow row exists or the defer window
            # lapses (polymarket_composed's
            # BIGGAP_FALLBACK_SHADOW_DEFER_SECONDS), so no composer
            # can reach the consult before the shadow does.
            if (notice is not None and reference is None
                    and reference_reason == "stream_not_ready"):
                await _shadow_step()
                await _compose_step()
            else:
                await _compose_step()
                await _shadow_step()
        except Exception as exc:  # noqa: BLE001 - measurement only, never fatal
            _LOG.exception("RivaL trigger S2 measurement failed slug=%s",
                           fire.get("slug"))
            self._note_loop_health(
                "measure_trigger_fire", "measure_failed",
                action=f"slug={fire.get('slug')}",
                error=f"{type(exc).__name__}: {exc}")

    async def _composite_snapshot(self, asset: str, opens: datetime):
        """The SpotReference composite for one asset, whole: the
        ``combine`` result (current median price, the trailing
        one-minute median closes, source stamps and venues) or None
        when the composite abstains. This is the production
        composite's own access path — the same snapshots + combine
        the spot-parity recorder's values come from — cached per
        asset at the composite's ~10 s snapshot cadence so the
        measurement rate never becomes venue request rate."""
        from parlay_bot.perpetuals.spot_reference import combine

        cache = getattr(self, "_composite_snapshot_cache", None)
        if cache is None:
            cache = self._composite_snapshot_cache = {}
        now_mono = time.monotonic()
        hit = cache.get(asset)
        if hit is not None and now_mono - hit[0] < 10.0:
            return hit[1]
        value = None
        try:
            sources = await self.spot_reference.snapshots([asset])
            value = combine(
                sources.get(asset, {}), opens=opens,
                now=datetime.now(UTC))
        except Exception:  # noqa: BLE001 - shadow never breaks a fire
            value = None
        cache[asset] = (now_mono, value)
        return value

    async def _shadow_notice_with_strike(self, fire, notice):
        """Shadow-only notice refresh: the fire-moment notice often
        predates Gamma publishing the window's price-to-beat, and
        while the primary stream is down the capture loop exits on
        its first attempt (``stream_not_ready`` is non-transient),
        so the shadow would inherit a strike-less notice and never
        score. Re-fetch the fire's own market on a bounded budget —
        the primary capture loop's own retry shape, at half its
        budget — until a strike appears or the budget / window runs
        out. The refreshed notice feeds ONLY the shadow record; the
        live read keeps the notice it was recorded with, and the
        shadow row's own stamps (composite_at, decided_at) keep the
        refresh delay auditable.

        Latency (measured 2026-12-24, rival-shadow-latency profile):
        the old loop's wait was mostly NOT Gamma's publication. The
        events endpoint is CDN-cached (max-age=300), so plain polls
        kept reading the copy cached before the strike existed —
        the strike was visible at Gamma's origin while this loop
        still saw "not yet", on top of a 15 s first sleep and a 15 s
        poll granularity. The loop therefore polls the ORIGIN state
        directly — the reader's cache-busting probe, a junk query
        parameter the API ignores — every 5 s with no initial sleep,
        and once the strike is visible there, fetches the notice
        itself through the same origin-fresh read so the notice
        actually carries it. The strike value, the notice, the
        120 s budget and the 40 s expiry abort are unchanged; only
        the freshness of the reads differs."""
        current = notice
        started = time.monotonic()
        reader = self.auto_hunt.polymarket
        while current is not None and current.price_to_beat is None:
            if time.monotonic() - started >= 120:
                break
            if (current.expires - datetime.now(UTC)
                    ).total_seconds() <= 40:
                break
            try:
                published = await reader.published_price_to_beat(
                    fire["slug"], cache_bust=True)
            except Exception:  # noqa: BLE001 - a failed probe is a miss
                published = None
            if published is not None:
                try:
                    fresh = await asyncio.wait_for(
                        reader.market(
                            fire["asset"], int(fire["horizon"]),
                            opened=fire["issued_at"], cache_bust=True),
                        timeout=16)
                except Exception:  # noqa: BLE001 - keep the prior notice
                    fresh = None
                if fresh is None or fresh.slug != fire["slug"]:
                    break
                current = fresh
                if current.price_to_beat is not None:
                    break
                # The origin probe saw the strike but this read did
                # not (a shared in-flight plain read supplied it):
                # the strike provably exists, so keep polling rather
                # than abandoning the refresh on a stale read.
            await asyncio.sleep(5)
        return current

    async def _record_composite_shadow(self, shadow, *, fire, notice,
                                       reference, primary_state,
                                       strike_source) -> str:
        """One backup-reference shadow record for a base-variant
        fire: fetch the composite at the fire moment (skipped when
        there is no notice to score against — the row then records
        that absence), then record off the event loop. Fully
        guarded; returns the recorded state or ``error``."""
        try:
            composite = None
            if notice is not None:
                if notice.price_to_beat is None:
                    notice = await self._shadow_notice_with_strike(
                        fire, notice)
                    if notice is not None \
                            and notice.price_to_beat is not None \
                            and strike_source is None:
                        strike_source = "gamma"
                composite = await self._composite_snapshot(
                    fire["asset"], notice.issued)
            return await asyncio.to_thread(
                shadow.record_for_fire,
                fire=fire, notice=notice, composite=composite,
                primary_reference=reference,
                primary_read_state=primary_state,
                strike_source=strike_source,
                entry_price_cap_enabled=bool(
                    self.settings.rival_composed_entry_price_cap_enabled))
        except Exception:  # noqa: BLE001 - shadow only, never fatal
            _LOG.exception(
                "RivaL composite shadow record failed slug=%s",
                fire.get("slug"))
            return "error"

    async def _trigger_spot_shadow(self, asset: str, window_start: int):
        """The shadow spot value for one trigger scope: the
        production SpotReference composite's own two legs —
        (window-start 1m open, current price, source age in
        seconds, venues that formed the composite) — or None when
        the composite abstains (quorum unmet, opening minute
        missing, stale source). The composite is the 3-of-4 median
        over Coinbase/Bitstamp/Gemini/Bitfinex: Coinbase is one
        quorum member, not the read itself (a Coinbase-free quorum
        cannot form today — Bitfinex's gapped candle history keeps
        it permanently abstained, measured 2026-12-21; the parity
        recorder's class docstring carries the full reasoning, and
        the venue set rides along so the record shows when
        Coinbase sat inside the composite). Cached per (asset,
        window) at the composite's own ~10s snapshot cadence so
        the trigger's evaluation rate never becomes venue request
        rate. Measurement only: this value decides nothing and is
        never mixed with the Coinbase legs."""
        from parlay_bot.perpetuals.spot_reference import combine

        cache = getattr(self, "_spot_shadow_cache", None)
        if cache is None:
            cache = self._spot_shadow_cache = {}
        key = (asset, window_start)
        now_mono = time.monotonic()
        hit = cache.get(key)
        if hit is not None and now_mono - hit[0] < 10.0:
            return hit[1]
        value = None
        try:
            sources = await self.spot_reference.snapshots([asset])
            composite = combine(
                sources.get(asset, {}),
                opens=datetime.fromtimestamp(window_start, UTC),
                now=datetime.now(UTC))
            if composite is not None and composite["open"]:
                age = (datetime.now(UTC)
                       - composite["at"]).total_seconds()
                value = (float(composite["open"]),
                         float(composite["price"]), age,
                         ",".join(sorted(composite["sources"])))
        except Exception:  # noqa: BLE001 - shadow never breaks a window
            value = None
        cache[key] = (now_mono, value)
        for stale_key in [k for k in cache
                          if k[1] + 3600 < int(time.time())]:
            cache.pop(stale_key, None)
        return value

    async def _trigger_scope_loop(self, challenger, measurement,
                                  measure_tasks, parity, client,
                                  spot_parity=None, *,
                                  asset: str, window_seconds: int) -> None:
        """One scope's window supervision: resolve each window's market
        identity, then run the shared-poll watcher for all variants."""
        from parlay_bot.discord_app.polymarket_watch import CLOB as _CLOB
        from parlay_bot.perpetuals import polymarket_trigger as _trigger
        from parlay_bot.perpetuals import polymarket_trigger_ws as _trigger_ws

        horizon = window_seconds // 60
        pair = _trigger.COINBASE_PAIRS[asset]
        supervised: int | None = None

        async def fire_observer(fire):
            task = asyncio.create_task(
                self._measure_trigger_fire(measurement, fire))
            measure_tasks.add(task)
            task.add_done_callback(measure_tasks.discard)
        while not self.is_closed():
            try:
                now = int(time.time())
                window_start = (now // window_seconds) * window_seconds
                if supervised == window_start:
                    await asyncio.sleep(min(
                        30.0, window_start + window_seconds - now))
                    continue
                scope_loop = f"trigger_scope:{asset}:{horizon}m"
                self._note_loop_health(
                    scope_loop, "window_notice",
                    action=f"window={window_start}")
                notice = await self._trigger_window_notice(
                    window_start, asset, horizon)
                if notice is None:
                    self._note_loop_health(
                        scope_loop, "window_notice",
                        action=f"window={window_start} no_market")
                    _LOG.info(
                        "RivaL trigger challenger: no %s %dm market "
                        "for window=%d; skipping", asset, horizon,
                        window_start)
                    supervised = window_start
                    continue

                async def fetch_spot(window_start=window_start, pair=pair):
                    start_iso = datetime.fromtimestamp(
                        window_start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    end_iso = datetime.fromtimestamp(
                        int(time.time()) + 60, UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ")
                    res = await client.get(
                        f"{_trigger.COINBASE}/products/{pair}/candles",
                        params={"granularity": 60, "start": start_iso,
                                "end": end_iso})
                    res.raise_for_status()
                    data = res.json()
                    if not data:
                        raise RuntimeError("Coinbase returned no candles")
                    return data

                async def fetch_book(token_id,
                                     _condition_id=notice.condition_id):
                    # The reader's CURRENT client, asked for on every
                    # fetch: the reader rebuilds (and closes) its
                    # shared client after repeated timeouts (PR
                    # #1071), so a captured client silently goes dead
                    # under this loop at the first rebuild.
                    http = self.auto_hunt.polymarket._http()
                    res = await http.get(
                        f"{_CLOB}/book", params={"token_id": token_id})
                    res.raise_for_status()
                    book = res.json()
                    if (not isinstance(book, dict)
                            or book.get("asset_id") != token_id
                            or book.get("market") != _condition_id):
                        raise RuntimeError("book identity")
                    mid_res = await http.get(
                        f"{_CLOB}/midpoint",
                        params={"token_id": token_id})
                    mid_res.raise_for_status()
                    return book, float(mid_res.json()["mid"])

                async def fetch_recheck(token_id):
                    http = self.auto_hunt.polymarket._http()
                    res = await http.get(
                        f"{_CLOB}/midpoint",
                        params={"token_id": token_id})
                    res.raise_for_status()
                    return float(res.json()["mid"])

                async def spot_shadow(window_start=window_start,
                                      asset=asset):
                    return await self._trigger_spot_shadow(
                        asset, window_start)

                async def feed_factory(
                        _up=notice.up_token_id, _down=notice.down_token_id,
                        _pair=pair):
                    feed = _trigger_ws.TriggerFeed(
                        [_up, _down], _pair,
                        log=lambda message: _LOG.info(
                            "RivaL trigger challenger %s %dm %s",
                            asset, horizon, message))
                    await feed.start()
                    return feed

                self._note_loop_health(
                    scope_loop, "watch_window",
                    action=f"slug={notice.slug} window={window_start}")
                # Fire-offset test kill switch (pre-registered
                # 2026-12-24): the test-only +30 s variant is
                # evaluated in-bot only while the test's flag is
                # on; every other variant is evaluated exactly as
                # before, flag or no flag.
                _watch_variants = _trigger.VARIANTS
                if not getattr(self, "_offset_lanes_enabled", False):
                    _watch_variants = tuple(
                        variant for variant in _watch_variants
                        if variant.model != _trigger.EARLY30_MODEL)
                summary = await _trigger.watch_window(
                    challenger,
                    slug=notice.slug, condition_id=notice.condition_id,
                    resolution_source=notice.resolution_source or "",
                    window_start=window_start,
                    up_token_id=notice.up_token_id,
                    down_token_id=notice.down_token_id,
                    variants=_watch_variants,
                    window_seconds=window_seconds, asset=asset,
                    fire_observer=fire_observer,
                    feed_factory=feed_factory, parity_recorder=parity,
                    spot_shadow=spot_shadow,
                    spot_parity_recorder=spot_parity,
                    fetch_spot=fetch_spot, fetch_book=fetch_book,
                    fetch_recheck=fetch_recheck,
                    log=lambda message: _LOG.info(
                        "RivaL trigger challenger %s %dm %s",
                        asset, horizon, message))
                supervised = window_start
                self._note_loop_health(
                    scope_loop, "watch_window",
                    action=f"window={window_start} summary={summary}")
                _LOG.info(
                    "RivaL trigger challenger %s %dm window=%d summary=%s",
                    asset, horizon, window_start, summary)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - shadow lane isolation
                _LOG.exception(
                    "RivaL trigger challenger %s %dm cycle failed",
                    asset, horizon)
                self._note_loop_health(
                    f"trigger_scope:{asset}:{horizon}m", "cycle_failed",
                    error=f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(10)

    async def _poly_board_loop(self) -> None:
        """Automatically roll verified markets and forecasts in existing DMs."""
        await self.wait_until_ready()
        while not self.is_closed():
            started = time.monotonic()
            try:
                changed = await self.polymarket_board.cycle()
                # Receipt settlement is still required for learning even
                # though duplicated Polymarket Auto-Hunt notices are retired.
                # This schedules an asyncio task, and must run on the event
                # loop, not inside a worker thread.
                self.polymarket_research.maybe_settle(self.auto_hunt.polymarket)
                if changed:
                    _LOG.info(
                        "RivaL verified live Polymarket boards updated=%d",
                        changed,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOG.exception("RivaL Polymarket live board cycle failed safely")
            # Distinct from the 1s RAM-only live direction scanner. CLOB
            # requests are rate-bounded and grouped by tracked asset/window.
            # Refresh the single DM panel every ~5s; the first model forecast
            # is immutable and no extra flip-notification DMs are sent.
            await asyncio.sleep(max(0.1, 5 - (time.monotonic() - started)))

    def model_lab(self):
        """The Model Lab the forecast cycle uses (one per market store)."""
        market = self.perp_collector.market
        if getattr(market, "model_lab", None) is None:
            from parlay_bot.perpetuals.model_lab import ModelLab

            market.model_lab = ModelLab(
                self.store,
                refill_enabled=self.settings.rival_lab_refill_enabled,
            )
        return market.model_lab

    async def _model_lab_loop(self) -> None:
        """Score and close the Model Lab's designs every 30 minutes.

        Refill (opening replacement designs) happens only when
        rival_lab_refill_enabled is on; it is on at the shipped default
        since 2026-12-17 (the 2026-12-08 variation freeze was lifted
        when the late-window lane it waited on was retired)."""
        from parlay_bot.discord_app.memory_receipt import (
            census_start,
            log_job_census,
        )
        from parlay_bot.perpetuals.model_lab import REVIEW_EVERY

        await self.wait_until_ready()
        await asyncio.sleep(120)   # let startup work finish first
        while not self.is_closed():
            _census_before = await asyncio.to_thread(census_start)
            try:
                changed = await asyncio.wait_for(
                    asyncio.to_thread(self.model_lab().review), timeout=240)
                if any(changed.values()):
                    _LOG.info("RivaL model lab review opened=%d closed=%d passed=%d",
                              len(changed["opened"]), len(changed["closed"]),
                              len(changed["passed"]))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the lab must never stop the bot
                _LOG.warning("RivaL model lab review failed; retrying next round",
                             exc_info=True)
            await asyncio.to_thread(log_job_census, "model_lab_review", _census_before,
                                    self.store)
            # Fixed :17/:47 phase (see _phase_sleep_seconds): the review
            # must not drift into the benefit warm or the :00/:30 cycles.
            await asyncio.sleep(_phase_sleep_seconds(
                17, period_seconds=REVIEW_EVERY.total_seconds()))

    async def _retention_loop(self) -> None:
        """Owner-approved prediction cleanup (retention.py), once a day."""
        from parlay_bot.perpetuals import retention

        await self.wait_until_ready()
        await asyncio.sleep(600)   # after startup work and the first cycles
        while not self.is_closed():
            try:
                await asyncio.to_thread(retention.run, self.store)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - cleanup must never stop the bot
                _LOG.warning("RivaL prediction cleanup failed; retrying tomorrow",
                             exc_info=True)
            await asyncio.sleep(24 * 3600)

    async def _model_watch_loop(self) -> None:
        """Edit every live model watch post every 5 minutes."""
        from parlay_bot.discord_app.model_watch import REFRESH_SECONDS

        await self.wait_until_ready()
        while not self.is_closed():
            try:
                updated = await self.model_watch.cycle()
                if updated:
                    _LOG.info("RivaL live model watch posts updated=%d", updated)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a watch post must never stop the bot
                _LOG.exception("RivaL live model watch cycle failed safely")
            await asyncio.sleep(REFRESH_SECONDS)

    async def _target_loop(self) -> None:
        """Update opt-in private forecast cards on their original cadence."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                edited = await self.direction_targets.cycle()
                if edited:
                    _LOG.info("RivaL target cards updated=%d", edited)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - Discord uptime independent
                _LOG.exception("RivaL target refresh cycle failed safely")
            await asyncio.sleep(60)

    async def _call_board_loop(self) -> None:
        """Event-woken, bounded review of requested market-specific calls.

        Ten-to-fifteen-second detection is different from re-running model
        scoring: the board only reads immutable forecasts, with a minute
        full refresh and slower, source-specific contract reads.
        """
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                force_exchange = await self.call_board.wait_for_refresh()
                changed = await self.call_board.cycle(
                    force=force_exchange,
                )
                if changed:
                    _LOG.info("RivaL live channel research cards edited=%d", changed)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - cards cannot stop prediction worker
                _LOG.exception("RivaL live channel calls temporarily unavailable")
                await asyncio.sleep(5)

    def _request_sports_refresh(self) -> str:
        if getattr(self, "_sports_manual_task", None) is not None and not self._sports_manual_task.done():
            return "Refresh already running. No new odds confirmed."
        self._sports_manual_task = self._spawn_worker(
            self._refresh_all_sports(), name="rival-manual-sports-refresh",
        )
        return "Checking all three odds providers in background. No new odds confirmed yet."

    async def _refresh_all_sports(self) -> str:
        """Refresh providers independently so one quota/error cannot starve others."""
        sources = (
            ("SportsGameOdds", self.current_collector),
            ("OddsPapi", self.oddspapi_collector),
            ("The Odds API", self.the_odds_api_collector),
        )
        async def check(name, collector):
            if collector is None:
                return f"{name}: disabled"
            try:
                result = await asyncio.wait_for(collector.refresh_if_due(), timeout=45)
                if isinstance(result, str):
                    return f"{name}: {result}"
                if result.refreshed:
                    return f"{name}: {result.events_seen} events, {result.observations_seen} odds"
                return f"{name}: {result.notice or 'not due'}"
            except TimeoutError:
                return f"{name}: timed out (no fresh odds confirmed)"
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("RivaL %s refresh failed: %s", name, type(exc).__name__)
                return f"{name}: unavailable ({type(exc).__name__})"

        statuses = await asyncio.gather(*(check(name, source) for name, source in sources))
        self.sports_refresh_status = "; ".join(statuses)
        self.sports_refresh_checked_at = datetime.now(UTC)
        return self.sports_refresh_status

    async def _sports_loop(self) -> None:
        """Refresh each sportsbook source without blocking Discord interactions."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self._refresh_all_sports()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOG.exception("RivaL sportsbook scheduler unavailable")
            await asyncio.sleep(self.settings.rival_current_refresh_seconds)

    async def _liquidity_loop(self) -> None:
        """Persist finished 5-minute liquidity buckets every 30 seconds."""
        assert self.liquidity_recorder is not None and self.liquidity_store is not None
        await asyncio.to_thread(self.liquidity_store.initialize)
        written_since_log = 0
        last_log = time.monotonic()
        while not self.is_closed():
            try:
                rows = self.liquidity_recorder.drain(now=datetime.now(UTC))
                if rows:
                    written_since_log += await asyncio.to_thread(
                        self.liquidity_store.insert, rows,
                    )
                    self.liquidity_last_bucket = max(r["bucket_start"] for r in rows)
                if time.monotonic() - last_log >= 3600:
                    _LOG.info(
                        "RivaL liquidity record rows_written=%d rejected_frames=%d",
                        written_since_log, self.liquidity_recorder.rejected,
                    )
                    written_since_log, last_log = 0, time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - recording never stops quotes or Discord
                _LOG.exception("RivaL liquidity record flush failed; retrying")
            await asyncio.sleep(30)

    async def _sample_stream_shadow_quote(
        self, venue: str, asset: str, permit: asyncio.Semaphore,
    ) -> None:
        """Observe one source's latest book, isolating its paired ledgers.

        Hold a bounded permit for BOTH source-matched ledger writes. Fetch the
        current book only after acquiring the permit: queued tasks must never
        process an already-stale snapshot. A failure cannot stop other venues.
        """
        async with permit:
            assert self.live_stream is not None
            assert self.stream_shadow is not None
            book = self.live_stream.snapshot(venue, asset)
            if book is None:
                return
            try:
                result = await asyncio.to_thread(self.stream_shadow.observe, book)
                # The first ledger can spend seconds in PostgreSQL. Re-read
                # the live book before the independent fusion ledger.
                fresh = self.live_stream.snapshot(venue, asset)
                if self.autonomous is not None and fresh is not None:
                    multi_result = await asyncio.to_thread(
                        self.autonomous.multi.observe, fresh,
                    )
                    if multi_result["opened"] or multi_result["closed"]:
                        _LOG.info(
                            "RivaL multi-source paired-quote "
                            "venue=%s asset=%s opened=%d closed=%d",
                            venue, asset, multi_result["opened"],
                            multi_result["closed"],
                        )
                if result["opened"] or result["closed"] or result["expired"]:
                    _LOG.info(
                        "RivaL forward quote venue=%s asset=%s "
                        "entered=%d exited=%d missed=%d",
                        venue, asset, result["opened"], result["closed"],
                        result["expired"],
                    )
            except QuoteUnavailable as exc:
                # An unusable/stale book is missing evidence, not a fill.
                _LOG.info(
                    "RivaL streaming forward sample skipped venue=%s "
                    "asset=%s: %s", venue, asset, exc,
                )
            except Exception:  # noqa: BLE001 - isolate each source and asset
                _LOG.exception(
                    "RivaL streaming forward proof failed venue=%s asset=%s",
                    venue, asset,
                )

    async def _stream_shadow_loop(self) -> None:
        """Sample native books fairly for paired forward quote proof.

        No network REST polling, per-book persisted ticks or additional worker
        process. The former nested serial walk always visited Gate, Deribit
        and Lighter last. With 28 source/asset pairs, occasional slow
        PostgreSQL calls could outlive the strict 90-second entry window.
        Interleave venues by asset, rotate the start each pass, and run at
        most three independent source/asset ledger operations concurrently.
        The production connection pool has eight slots shared with training.
        All original source clocks, entry/exit windows and costs stay intact.
        """
        await self.wait_until_ready()
        assert self.stream_shadow is not None
        assert self.live_stream is not None
        _LOG.info("RivaL streaming quote forward shadow RUNNING")
        venue_offset = 0
        while not self.is_closed():
            try:
                await asyncio.to_thread(self.stream_shadow.expire)
                if self.autonomous is not None:
                    await asyncio.to_thread(self.autonomous.multi.expire)
                # Every pass can see all venues; no permanent tail starvation.
                # Round-robin first venue and visit one asset at a time.
                venues = (SUPPORTED_VENUES[venue_offset:]
                          + SUPPORTED_VENUES[:venue_offset])
                venue_offset = (venue_offset + 1) % len(SUPPORTED_VENUES)
                permit = asyncio.Semaphore(3)
                await asyncio.gather(*(
                    self._sample_stream_shadow_quote(venue, asset, permit)
                    for asset in self.live_stream.assets
                    for venue in venues
                ))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never bring Discord down
                _LOG.exception("RivaL streaming forward scoring temporarily unavailable")
            await asyncio.sleep(self.settings.rival_stream_shadow_seconds)

    def _pooled_model_set(self):
        """The same pooled model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "pooled_models", None) is None:
            market.pooled_models = PooledModelSet(self.store)
        return market.pooled_models

    def _archive_model_set(self):
        """The same archive model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "archive_models", None) is None:
            market.archive_models = ArchiveModelSet(self.store)
        return market.archive_models

    def _gbm_model_set(self):
        """The same GBM model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "gbm_models", None) is None:
            market.gbm_models = GbmModelSet(self.store)
        return market.gbm_models

    def _volcal_model_set(self):
        """The same volcal model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "volcal_models", None) is None:
            market.volcal_models = VolcalModelSet(self.store)
        return market.volcal_models

    def _xmarket_model_set(self):
        """The same xmarket model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "xmarket_models", None) is None:
            market.xmarket_models = XmarketModelSet(self.store)
        return market.xmarket_models

    def _regime2_model_set(self):
        """The same regime_v2 model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "regime2_models", None) is None:
            market.regime2_models = Regime2ModelSet(self.store)
        return market.regime2_models

    def _factory_model_set(self):
        """The same factory model set the forecast cycle serves from."""
        if self.perp_collector is None:
            return None
        market = self.perp_collector.market
        if getattr(market, "factory_models", None) is None:
            market.factory_models = FactoryModelSet(self.store)
        return market.factory_models

    async def _benefit_loop(self) -> None:
        """Keep Bot Performance's slow scorecards ready.

        Runs on its own task, mid-slot, so its few minutes of queries never
        delay the 5-minute collection and forecast cycle. Warms the
        improvement check, the exchange scorecard, and the Polymarket
        scorecard on the same 30-minute schedule.
        """
        from parlay_bot.discord_app.memory_receipt import (
            census_start,
            log_job_census,
        )

        await self.wait_until_ready()
        if self.perp_collector is not None:
            from parlay_bot.discord_app import screen_snapshots
            try:  # last good Bot Performance copies survive the restart
                await asyncio.to_thread(screen_snapshots.load, self.perp_collector.market.store)
            except Exception:  # noqa: BLE001 - optional page context
                _LOG.warning("Saved Bot Performance copies not loaded", exc_info=True)
        await asyncio.sleep(150)  # start between forecast cycles
        while not self.is_closed():
            _census_before = await asyncio.to_thread(census_start)
            if self.perp_collector is not None and not host_memory.snapshot().pressure:
                try:
                    await asyncio.to_thread(warm_benefit_cache, self.perp_collector.market)
                except Exception:  # noqa: BLE001 - optional page context
                    _LOG.exception("RivaL improvement-check refresh failed")
                try:
                    await asyncio.to_thread(warm_exchange_cache, self.perp_collector.market)
                except Exception:  # noqa: BLE001 - optional page context
                    _LOG.exception("RivaL exchange-scorecard refresh failed")
                try:
                    await asyncio.to_thread(
                        warm_polymarket_cache, self.polymarket_learning_status,
                    )
                except Exception:  # noqa: BLE001 - optional page context
                    _LOG.exception("RivaL Polymarket-scorecard refresh failed")
                # Test-model rows, AI review grades and lineage, for every
                # coin and timeframe: the 15- and 60-minute pages must not
                # depend on a live read beating the 5-minute cycle.
                try:
                    await asyncio.to_thread(warm_page_reads, self.perp_collector.market)
                except Exception:  # noqa: BLE001 - optional page context
                    _LOG.exception("RivaL Performance page refresh failed")
            await asyncio.to_thread(log_job_census, "snapshot_build", _census_before,
                                    self.store)
            # Fixed :07/:37 phase (see _phase_sleep_seconds): the warm
            # must not drift into the Model Lab review or :00/:30 cycles.
            await asyncio.sleep(_phase_sleep_seconds(7))

    async def _spike_stage(self) -> None:
        """One spike scan/settle pass over the collector's assets.

        Extracted from _perp_loop so the stage can carry its own deadline;
        behavior is unchanged.
        """
        if self.spike_watch is None or host_memory.snapshot().pressure:
            return
        for asset in self.perp_collector.assets:
            if asset not in ("BTC", "ETH", "SOL", "XRP"):
                continue
            try:
                result = await asyncio.to_thread(
                    self.spike_watch.scan, asset=asset,
                    venues=tuple(self.perp_collector.providers),
                )
                scored = await asyncio.to_thread(
                    self.spike_watch.settle, asset=asset,
                )
                if result["event"] or scored:
                    _LOG.info(
                        "RivaL source-verified spike asset=%s event=%s "
                        "future_outcomes=%d (observational, not trading)",
                        asset, result["event"]["kind"] if result["event"] else "none",
                        scored,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - optional research isolation
                _LOG.exception("RivaL spike watcher retrying next cycle asset=%s", asset)

    async def _quote_profit_stage(self) -> None:
        """One quote-profit accounting pass over the collector's assets.

        Extracted from _perp_loop so the stage can carry its own deadline;
        behavior is unchanged.
        """
        await asyncio.to_thread(self.quote_profit.expire_unobserved)
        # The new streaming ledger owns prospective entries/exits.
        # Preserve historical legacy rows, but stop duplicate
        # 5-minute cross-venue quote accounting and REST polling.
        if self.live_stream is None:
            for asset in self.perp_collector.assets:
                if asset not in ("BTC", "ETH", "SOL", "XRP"):
                    continue
                try:
                    quote = await self.public_quotes.get(asset)
                    result = await asyncio.to_thread(
                        self.quote_profit.observe, quote,
                    )
                    if result["opened"] or result["closed"]:
                        _LOG.info(
                            "RivaL paper quote forward asset=%s opened=%d "
                            "closed=%d unverified_expired=%d",
                            asset, result["opened"], result["closed"],
                            result["expired"],
                        )
                except QuoteUnavailable:
                    # Provider/region/geoblock makes observations
                    # unavailable, NEVER profitable by assumption.
                    continue

    async def _perp_loop(self) -> None:
        await self.wait_until_ready()
        assert self.perp_collector is not None
        # Bound every statement on this task: a statement parked on a
        # Postgres lock aborts after 60 s (QueryCanceled) instead of
        # parking the iteration forever and silencing the heartbeat.
        # SET LOCAL is per-transaction, so it cannot leak to other
        # borrowers of the pooled connection, and it rides every
        # to_thread in this task through the context variable.
        mark_background()
        _LOG.info("RivaL perp automatic collector RUNNING")
        last_integrity_hour: int | None = None
        while not self.is_closed():
            # Stage timings: a cycle longer than 5 minutes skips the next
            # boundary and late forecasts expire, so record where time goes.
            stages: dict[str, float] = {}
            cycle_started = mark = time.monotonic()
            # A SIGKILL/OOM has no Python traceback. Leave a low-cost resource
            # trail before long-lived stages, so the last phase is identifiable.
            _LOG.info("RivaL perp memory checkpoint stage=pre_collect %s",
                      host_memory.snapshot().detail)
            try:
                await asyncio.wait_for(
                    self.perp_collector.collect_once(),
                    timeout=PERP_COLLECT_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                _LOG.warning(
                    "RivaL perp collection stage timed out after %ds, skipping",
                    PERP_COLLECT_TIMEOUT_SECONDS,
                )
            except Exception:  # noqa: BLE001 - collector never crashes Discord
                _LOG.exception("RivaL perp automatic collection cycle failed")
            stages["collect"], mark = time.monotonic() - mark, time.monotonic()
            _LOG.info("RivaL perp memory checkpoint stage=post_collect %s",
                      host_memory.snapshot().detail)
            # The separate lead head needs only native completed candles.
            # Issue it BEFORE optional spike analysis and heavyweight research;
            # the incumbent's causal spike-before-forecast ordering stays intact.
            # Advance-forecast issuance retired 2026-12-24 (owner kill
            # order, pipes audit): the stage runs only while
            # RIVAL_ADVANCE_FORECASTS_ENABLED is on (default off).
            if self.autonomous is not None \
                    and self.settings.rival_advance_forecasts_enabled:
                try:
                    advance_issued, advance_settled = await asyncio.wait_for(
                        self.autonomous.advance_cycle(), timeout=PERP_ADVANCE_TIMEOUT_SECONDS,
                    )
                    if advance_issued:
                        self.call_board.request_refresh()
                    _LOG.info("RivaL advance stage issued=%d settled=%d",
                              advance_issued, advance_settled)
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    _LOG.warning("RivaL advance stage timed out; deadline proof unavailable")
                except Exception:  # noqa: BLE001 - preserve existing incumbent research
                    _LOG.exception("RivaL advance stage failed; continuing incumbent research")
            stages["advance"], mark = time.monotonic() - mark, time.monotonic()
            # Bounded spike analytics and future-only self-evaluation: reuse
            # the existing source collector cycle and saved original bars.
            try:
                await asyncio.wait_for(
                    self._spike_stage(), timeout=PERP_SPIKES_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                _LOG.warning(
                    "RivaL perp spike stage timed out after %ds, skipping",
                    PERP_SPIKES_TIMEOUT_SECONDS,
                )
            stages["spikes"], mark = time.monotonic() - mark, time.monotonic()
            # Spike evidence MUST be persisted before the same candle's
            # model challenge issues, otherwise it cannot be a causal input.
            # The normal source collector remains the only network reader.
            # Forward evaluation is on the same UTC 5-minute cadence as
            # market observation. It makes no exchange or external-AI API calls.
            # Failure is isolated from both collection and Discord.
            if self.autonomous is not None:
                _LOG.info("RivaL perp memory checkpoint stage=pre_forecast %s",
                          host_memory.snapshot().detail)
                try:
                    issued, settled, ai_issued = await asyncio.wait_for(
                        self.autonomous.cycle(),
                        timeout=PERP_FORECAST_TIMEOUT_SECONDS,
                    )
                    if issued:
                        # Wake requested research cards immediately after real
                        # issuance, never compute an unissued next target.
                        self.call_board.request_refresh()
                    _LOG.info(
                        "RivaL automatic research math_issued=%s "
                        "math_settled=%s ai_issued=%s",
                        issued, settled, ai_issued,
                    )
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    _LOG.warning(
                        "RivaL autonomous research stage timed out after %ds, skipping",
                        PERP_FORECAST_TIMEOUT_SECONDS,
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("RivaL autonomous research cycle failed safely")
            stages["forecast"], mark = time.monotonic() - mark, time.monotonic()
            _LOG.info("RivaL perp memory checkpoint stage=post_forecast %s",
                      host_memory.snapshot().detail)
            # Once per hour, inspect persisted evidence without adding API
            # requests or disturbing live predictions and market collection.
            # Runs on the :30 cycle, not the first cycle of the hour: the
            # :00 cycle already carries every other hourly extra, and this
            # read-only audit's counts are identical whenever in the hour
            # they are taken (2026-11-20 de-stack).
            if self.autonomous is not None:
                integrity_now = datetime.now(UTC)
                integrity_hour = int(integrity_now.timestamp() // 3600)
                if (integrity_now.minute >= 30
                        and integrity_hour != last_integrity_hour):
                    try:
                        audit = await asyncio.wait_for(
                            asyncio.to_thread(
                                perpetual_evidence_backlog, self.store,
                            ),
                            timeout=PERP_INTEGRITY_TIMEOUT_SECONDS,
                        )
                        last_integrity_hour = integrity_hour
                        _LOG.info(
                            "RivaL perpetual DB integrity overdue=%d "
                            "recoverable=%d quoted=%d neither_traded=%d",
                            audit["overdue_forecasts"],
                            audit["recoverable_overdue"],
                            audit["closed_quote_windows"],
                            audit["neither_traded_quote_windows"],
                        )
                    except asyncio.CancelledError:
                        raise
                    except TimeoutError:
                        _LOG.warning(
                            "RivaL perpetual DB integrity stage timed out after %ds, skipping",
                            PERP_INTEGRITY_TIMEOUT_SECONDS,
                        )
                    except Exception:  # noqa: BLE001 - read-only audit only
                        _LOG.exception("RivaL perpetual DB integrity unavailable")
            # Prospective execution research is strictly read-only and
            # refuses to backfill old candles as executable market quotes.
            # Four assets × one snapshot per shared collector cycle, not
            # a REST request per subscriber or Discord guild.
            if self.quote_profit is not None:
                try:
                    await asyncio.wait_for(
                        self._quote_profit_stage(),
                        timeout=PERP_QUOTES_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    _LOG.warning(
                        "RivaL quote forward stage timed out after %ds, skipping",
                        PERP_QUOTES_TIMEOUT_SECONDS,
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("RivaL quote forward accounting unavailable")
            stages["rest"] = time.monotonic() - mark
            total = time.monotonic() - cycle_started
            (_LOG.warning if total > self.settings.rival_perp_collection_seconds
             else _LOG.info)(
                "RivaL 5-minute cycle took %.0fs (%s)", total,
                " ".join(f"{k}={v:.0f}s" for k, v in stages.items()),
            )
            heartbeat("rival-5m-model-cycle")
            await asyncio.sleep(
                next_collection_delay(
                    datetime.now(UTC),
                    self.settings.rival_perp_collection_seconds,
                )
            )

    async def _history_loop(self) -> None:
        """Low-priority history repair; live feeds and predictions never wait."""
        await self.wait_until_ready()
        await self._after_startup_burst()
        last_audited_hour: int | None = None
        # Backfills are bulk research, not a live signal dependency. The old
        # loop ran nine providers x four assets in one startup burst, holding
        # the shared PostgreSQL pool while users were pressing Get Signal.
        # Rotate at most two providers each cycle; cursors remain durable.
        recovery_jobs = tuple(
            (name, recovery) for name, recovery in (
                ("Gate", self.history_recovery),
                ("KuCoin", self.kucoin_history_recovery),
                ("Bitget", self.bitget_history_recovery),
                ("OKX", self.okx_history_recovery),
                ("Hyperliquid", self.hyperliquid_history_recovery),
                ("Deribit", self.deribit_history_recovery),
                ("Lighter", self.lighter_history_recovery),
                ("dYdX", self.dydx_history_recovery),
                ("Phemex", self.phemex_history_recovery),
                ("Binance", self.binance_history_recovery),
            ) if recovery is not None
        )
        recovery_cursor = 0
        while not self.is_closed():
            # Preserve RAM for Discord and prospective learning; persisted
            # history cursors resume when the host has headroom again.
            if host_memory.snapshot().pressure:
                _LOG.warning("RivaL optional history deferred: high host RSS")
                await asyncio.sleep(min(300, self.settings.rival_history_recovery_seconds))
                continue
            for _ in range(min(2, len(recovery_jobs))):
                name, recovery = recovery_jobs[recovery_cursor % len(recovery_jobs)]
                recovery_cursor += 1
                try:
                    inserted = await recovery.run_once()
                    if inserted:
                        _LOG.info(
                            "RivaL verified historical %s recovery inserted=%d",
                            name, inserted,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - independent recovery providers
                    _LOG.exception("RivaL historical %s recovery failed safely", name)
            if self.history_auditor is not None and self.perp_collector is not None:
                now = datetime.now(UTC)
                hour = int(now.timestamp() // 3600)
                # Half-hour, not the top of the hour: this read-only audit
                # stacked onto the :00 perp cycle (2026-11-20 de-stack);
                # its report is identical whenever in the hour it runs.
                if now.minute >= 30 and hour != last_audited_hour:
                    last_audited_hour = hour
                    asset = self.perp_collector.assets[hour % len(
                        self.perp_collector.assets
                    )]
                    try:
                        report = await asyncio.to_thread(
                            self.history_auditor.audit_asset,
                            asset=asset,
                            venues=tuple(self.perp_collector.providers),
                        )
                        _LOG.info(
                            "RivaL six-month history audit asset=%s streams=%d "
                            "complete=%d incomplete=[%s]",
                            asset, len(report),
                            sum(x["status"] == "complete" for x in report),
                            "; ".join(
                                f"{x['venue']}:missing={x['missing_bars']}/"
                                f"gaps={x['gap_segments']}/"
                                f"invalid={x['invalid_observations']}"
                                for x in report if x["status"] != "complete"
                            ),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001
                        _LOG.exception("RivaL six-month history audit failed safely")
            await asyncio.sleep(self.settings.rival_history_recovery_seconds)

    async def _research_loop_driver(self) -> None:
        """Autonomous loop Phase 1: advance research experiments, unassisted.

        Uses the research-loop setting independently of LFM3. One
        experiment, one stage per 30-minute tick; a tick with
        nothing to advance tries opening the next scheduled variant
        (Phase 3 grid) and otherwise does nothing. The driver holds no
        AI client and spends no LLM calls — it only advances experiments
        the lab already proposed, and opens variants the grid already
        registered, from the numeric output of the existing gates.
        """
        if not self.settings.rival_research_loop_enabled:
            return
        await self.wait_until_ready()
        await asyncio.sleep(60)
        while not self.is_closed():
            try:
                result = await drive_research_loop_tick(
                    self.store, drive=self.research_loop_drive,
                    memory_pressure=host_memory.snapshot().pressure,
                    scheduled_variants_enabled=(
                        self.settings.rival_scheduled_variants_enabled),
                )
                if result.get("status") == "advanced":
                    _LOG.info(
                        "RivaL research loop driver advanced experiment=%s %s->%s",
                        result.get("advanced"), result.get("from"),
                        result.get("to"),
                    )
                elif result.get("status") == "opened":
                    _LOG.info(
                        "RivaL research loop driver opened scheduled variant "
                        "experiment=%s variant=%s",
                        result.get("opened"), result.get("variant_id"),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - optional research only
                _LOG.exception("RivaL research loop driver tick failed safely")
            await asyncio.sleep(DRIVER_TICK_SECONDS)

    async def _shadow_loop(self) -> None:
        await self.wait_until_ready()
        assert self.shadow_monitor is not None
        while not self.is_closed():
            try:
                await asyncio.to_thread(self.shadow_monitor.run_once)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - shadow research cannot kill Discord
                _LOG.exception("RivaL automatic shadow evaluation failed safely")
            await asyncio.sleep(self.settings.rival_shadow_eval_seconds)

    async def _candidate_import_loop(self) -> None:
        """Read bounded checksum-verified offline models from private Drive.

        Matching screened weights become research challengers. Trade promotion
        still needs forward and cost evidence. No credentials in logs.
        """
        await self.wait_until_ready()
        assert self.research_drive is not None
        assert self.offline_registry is not None
        while not self.is_closed():
            try:
                # A startup lock/connection failure is retried here, not
                # abandoned after one three-second readiness check. Keep
                # one worker and await the DB operation to avoid duplicates.
                await asyncio.to_thread(self.offline_registry.initialize)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - optional research isolation
                self.candidate_sync_status = "candidate_registry_unavailable_retrying"
                self.candidate_sync_checked_at = datetime.now(UTC)
                _LOG.exception(
                    "RivaL offline candidate registry initialization failed; "
                    "will retry while live collection continues",
                )
                await asyncio.sleep(60)
                continue
            if host_memory.snapshot().pressure:
                self.candidate_sync_status = "deferred_memory_pressure"
                _LOG.warning("RivaL optional model import deferred: high host RSS")
                await asyncio.sleep(300)
                continue
            failed = False
            try:
                saved = 0
                pages = 0
                cursor = self._candidate_inventory_cursor
                seen_cursors = set()
                # One manifest-name listing per cycle backs the provenance
                # cross-check below. When it is unavailable the imports
                # still run, labelled not_checked -- never silently verified.
                manifest_names = None
                try:
                    from parlay_bot.research.drive_source_census import list_names

                    manifest_names = await asyncio.wait_for(
                        list_names(self.research_drive), timeout=60,
                    )
                except Exception:  # noqa: BLE001 - cross-check is best-effort
                    _LOG.warning(
                        "RivaL source-manifest listing unavailable; candidate "
                        "imports this cycle will be labelled not_checked"
                    )
                # A single latest-ten listing can exclude every older coin,
                # timeframe and trained model when new artifacts are published.
                # Bound the scan, keep all existing candidates immutable, and
                # perform expensive reads off the Discord interaction path.
                # Files already imported are listed and checked but not
                # downloaded again: every restart re-read all of them.
                known = await asyncio.to_thread(self.offline_registry.fully_imported_file_ids)
                pooled_set = self._pooled_model_set()
                if pooled_set is not None:
                    known |= await asyncio.to_thread(pooled_set.imported_file_ids)
                archive_set = self._archive_model_set()
                if archive_set is not None:
                    known |= await asyncio.to_thread(archive_set.imported_file_ids)
                gbm_set = self._gbm_model_set()
                if gbm_set is not None:
                    known |= await asyncio.to_thread(gbm_set.imported_file_ids)
                regime2_set = self._regime2_model_set()
                if regime2_set is not None:
                    known |= await asyncio.to_thread(regime2_set.imported_file_ids)
                xmarket_set = self._xmarket_model_set()
                if xmarket_set is not None:
                    known |= await asyncio.to_thread(xmarket_set.imported_file_ids)
                factory_set = self._factory_model_set()
                if factory_set is not None:
                    known |= await asyncio.to_thread(factory_set.imported_file_ids)
                for _ in range(12):
                    items, next_cursor = await asyncio.wait_for(
                        self.research_drive.read_verified_research_candidates(
                            limit=20, page_token=cursor, return_next_page=True,
                            known_ids=known,
                        ), timeout=90,
                    )
                    pages += 1
                    for file_id, payload in items:
                        if PooledModelSet.is_pooled_document(payload):
                            try:
                                pooled = self._pooled_model_set()
                                if pooled is not None:
                                    added = await asyncio.to_thread(
                                        pooled.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported pooled model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL pooled model failed verification")
                            continue
                        if is_factory_document(payload):
                            # Factory artifacts are verified by
                            # validate_factory_document(): known feature
                            # contract and digest, calibration evaluated,
                            # offline gates passed, family registered and
                            # active, training window clear of the locked
                            # holdout. This branch runs BEFORE the archive
                            # branch on purpose: factory documents carry
                            # the archive schema string, so the archive
                            # probe would claim them first and they would
                            # land in the archive set, whose pin never
                            # serves a factory family. The Drive-manifest
                            # byte cross-check does not apply here (same
                            # known Phase 2 limitation as archive_v1).
                            try:
                                factory = self._factory_model_set()
                                if factory is not None:
                                    added = await asyncio.to_thread(
                                        factory.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported factory model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL factory model failed verification")
                            continue
                        if is_archive_document(payload):
                            # Archive artifacts are verified by
                            # archive_training.validate(): provider hashes
                            # (never normalized hashes), feature contract
                            # and digest, calibration evaluated, offline
                            # gates passed. The Drive-manifest byte
                            # cross-check does not apply here: its
                            # machinery only understands historical-
                            # candidate documents, and the missing byte
                            # check is a known Phase 2 limitation.
                            try:
                                archive = self._archive_model_set()
                                if archive is not None:
                                    added = await asyncio.to_thread(
                                        archive.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported archive model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL archive model failed verification")
                            continue
                        if is_gbm_document(payload):
                            # GBM artifacts are verified by
                            # gbm_training.validate(): provider hashes (never
                            # normalized hashes), feature contract and digest,
                            # calibration evaluated, offline gates passed,
                            # trees valid and matching their weights SHA.
                            # The Drive-manifest byte cross-check does not
                            # apply here: its machinery only understands
                            # historical-candidate documents, and the missing
                            # byte check is a known Phase 2 limitation (same
                            # as archive_v1).
                            try:
                                gbm = self._gbm_model_set()
                                if gbm is not None:
                                    added = await asyncio.to_thread(
                                        gbm.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported GBM model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL GBM model failed verification")
                            continue
                        if is_volcal_document(payload):
                            # VolCal artifacts are verified by
                            # volcal_training.validate(): provider hashes
                            # (never normalized hashes), feature contract
                            # and digest, calibration evaluated, offline
                            # gates passed. The Drive-manifest byte
                            # cross-check does not apply here: its
                            # machinery only understands historical-
                            # candidate documents, and the missing byte
                            # check is a known Phase 2 limitation (same
                            # as archive_v1 / gbm_v1).
                            try:
                                volcal = self._volcal_model_set()
                                if volcal is not None:
                                    added = await asyncio.to_thread(
                                        volcal.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported volcal model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL volcal model failed verification")
                            continue
                        if is_xmarket_document(payload):
                            # XMarket artifacts are verified by
                            # xmarket_training.validate(): provider hashes
                            # (never normalized hashes), feature contract
                            # and digest, calibration evaluated, offline
                            # gates passed. The Drive-manifest byte
                            # cross-check does not apply here: its
                            # machinery only understands historical-
                            # candidate documents, and the missing byte
                            # check is a known Phase 2 limitation (same
                            # as archive_v1 / gbm_v1).
                            try:
                                xmarket = self._xmarket_model_set()
                                if xmarket is not None:
                                    added = await asyncio.to_thread(
                                        xmarket.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported xmarket model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL xmarket model failed verification")
                            continue
                        if is_regime2_document(payload):
                            # regime_v2 artifacts are verified by
                            # regime2_training.validate(): provider hashes
                            # (never normalized hashes), feature contract
                            # and digest (which pins the trending-subset
                            # descriptor), calibration evaluated, offline
                            # gates passed. The Drive-manifest byte
                            # cross-check does not apply here: its
                            # machinery only understands
                            # historical-candidate documents, and the
                            # missing byte check is a known limitation
                            # (same as archive_v1 / gbm_v1).
                            try:
                                regime2 = self._regime2_model_set()
                                if regime2 is not None:
                                    added = await asyncio.to_thread(
                                        regime2.import_document, file_id, payload,
                                    )
                                    if added:
                                        _LOG.info("RivaL imported regime_v2 model %s", file_id)
                            except (ValueError, UnicodeError):
                                _LOG.warning("RivaL regime_v2 model failed verification")
                            continue
                        from parlay_bot.research.free_history import (
                            HistoryImportError,
                        )

                        try:
                            # Cross-check the candidate's claimed source
                            # months against the Drive manifests before
                            # admitting it. A failed check defers this file
                            # to the next cycle; it is never imported as
                            # source-verified on a failed or skipped check.
                            source_manifests = None
                            if manifest_names is not None:
                                from parlay_bot.research.source_manifests import (
                                    fetch_manifests_for_payload,
                                )

                                source_manifests = await asyncio.wait_for(
                                    fetch_manifests_for_payload(
                                        self.research_drive, payload,
                                        names=manifest_names,
                                    ),
                                    timeout=90,
                                )
                            imported = await asyncio.to_thread(
                                self.offline_registry.import_document,
                                file_id, payload,
                                source_manifests=source_manifests,
                            )
                            saved += imported
                        except HistoryImportError:
                            _LOG.warning(
                                "RivaL source-manifest cross-check unavailable "
                                "for %s; deferring import this cycle", file_id,
                            )
                        except ValueError:
                            _LOG.warning(
                                "RivaL offline research candidate failed "
                                "model-contract verification"
                            )
                        except Exception:  # noqa: BLE001 - defer, never admit unchecked
                            _LOG.warning(
                                "RivaL source-manifest cross-check failed for "
                                "%s; deferring import this cycle", file_id,
                            )
                    if not next_cursor:
                        break
                    if next_cursor == cursor or next_cursor in seen_cursors:
                        raise ValueError("repeated verified-model Drive cursor")
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                if next_cursor:
                    # Continue at the next page on the next six-hour scan;
                    # don't perpetually re-import only the newest models.
                    self._candidate_inventory_cursor = next_cursor
                    _LOG.info(
                        "RivaL verified model scan reached %d pages; "
                        "older archive pages resume on next cycle", pages,
                    )
                else:
                    self._candidate_inventory_cursor = None
                inventory = await asyncio.to_thread(
                    self.offline_registry.inventory_receipt,
                )
                # Read-count includes idempotent re-reads. PostgreSQL counts
                # are the actual immutable imports, never a count of approvals.
                self.candidate_sync_status = (
                    f"verified_drive_read_{saved}_db_{inventory['total']}"
                    f"_screened_{inventory['passed']}"
                )
                self.candidate_sync_checked_at = datetime.now(UTC)
                _LOG.info(
                    "RivaL offline candidate import receipt "
                    "verified_reads=%d db_imported=%d compatible=%d "
                    "eligible_retrospective_passed=%d missing_artifacts=%d "
                    "(no live promotion)",
                    saved, inventory["total"], inventory["compatible"],
                    inventory["passed"], inventory["missing_artifacts"],
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                # Drive pagination tokens can expire when new files arrive.
                # On a failed read, recover from newest; never mark an
                # unverified page as a successful model import.
                self._candidate_inventory_cursor = None
                self.candidate_sync_status = "drive_read_unverified"
                self.candidate_sync_checked_at = datetime.now(UTC)
                failed = True
                _LOG.exception("RivaL candidate import from Drive unavailable")
            await asyncio.sleep(candidate_import_delay(
                backlog=self._candidate_inventory_cursor is not None,
                failed=failed,
            ))

    async def _health_loop(self) -> None:
        """Recover exited workers only, never clone a possibly busy worker."""
        await self.wait_until_ready()
        while not self.is_closed():
            faults: dict[str, str] = {}
            now = datetime.now(UTC)
            memory = host_memory.snapshot()
            if memory.pressure:
                faults["host_memory_pressure"] = memory.detail
                if not self._memory_pressure_last:
                    _LOG.warning(
                        "RivaL host memory pressure: %s; optional imports, history "
                        "and archival pause while live collection continues",
                        memory.detail,
                    )
            elif self._memory_pressure_last:
                _LOG.info("RivaL host memory pressure cleared: %s", memory.detail)
            self._memory_pressure_last = memory.pressure
            if (
                memory.oom_kills is not None
                and self._last_oom_kills is not None
                and memory.oom_kills > self._last_oom_kills
            ):
                _LOG.error(
                    "RivaL cgroup OOM-kill counter increased: previous=%d current=%d",
                    self._last_oom_kills, memory.oom_kills,
                )
                faults["host_oom_kill"] = memory.detail
            self._last_oom_kills = memory.oom_kills
            workers = (
                ("_perp_task", self._perp_loop, "rival-perp-auto-collector"),
                ("_shadow_task", self._shadow_loop, "rival-shadow-learning"),
                ("_research_loop_task", self._research_loop_driver,
                 "rival-research-loop-driver"),
                ("_history_task", self._history_loop, "rival-perp-history-recovery"),
                ("_candidate_task", self._candidate_import_loop,
                 "rival-verified-offline-candidate-import"),
                ("_stream_shadow_task", self._stream_shadow_loop,
                 "rival-stream-forward-cost-audit"),
                ("_liquidity_task", self._liquidity_loop,
                 "rival-liquidity-5m-record"),
                ("_archive_task", self._archive_loop, "rival-cold-archive"),
                ("_sports_results_task", self._sports_results_loop,
                 "rival-sports-final-results"),
                ("_sports_task", self._sports_loop, "rival-sports-current-refresh"),
                ("_kalshi_research_task", self._kalshi_research_loop,
                 "rival-silent-kalshi-research"),
                ("_poly_research_task", self._poly_research_loop,
                 "rival-silent-polymarket-learning"),
                ("_poly_trigger_task", self._poly_trigger_loop,
                 "rival-polymarket-desk-trigger"),
                ("_poly_board_task", self._poly_board_loop,
                 "rival-auto-polymarket-board"),
                ("_model_watch_task", self._model_watch_loop, "rival-live-model-watch"),
                ("_model_lab_task", self._model_lab_loop, "rival-model-lab"),
                ("_retention_task", self._retention_loop, "rival-prediction-cleanup"),
                ("_formula_task", self._formula_loop,
                 "rival-polymarket-formula-test"),
                ("_polybolt_task", self.polybolt.run, "rival-read-only-chainlink-twap"),
                ("_settlement_index_task", self._settlement_index_loop,
                 "rival-settlement-index-recorder"),
                ("_kalshi_brti_task", self.kalshi_brti.run, "rival-kalshi-brti-index"),
                ("_n1_collection_task", self._n1_collection_loop,
                 "rival-n1-forward-collection"),
                ("_target_task", self._target_loop, "rival-personal-direction-updates"),
                ("_call_board_task", self._call_board_loop, "rival-requested-channel-calls"),
                # The two memory instruments are workers too: until now
                # neither was listed, so a dead receipt or census loop
                # was never restarted and never faulted -- the receipt
                # stream stopped for ~9 hours on 2026-12-01 unnoticed.
                ("_memory_task", self._memory_receipt_loop, "rival-memory-receipt"),
                ("_container_census_task", self._container_census_loop,
                 "rival-container-census"),
                ("_board_receipt_task", self._board_receipt_loop,
                 "rival-board-receipt"),
            )
            for attr, method, name in workers:
                task = getattr(self, attr)
                if task is None or not task.done():
                    continue
                if attr == "_research_loop_task" and not self.settings.rival_research_loop_enabled:
                    continue
                if attr == "_board_receipt_task":
                    # Inert by design unless its env flag is set; a
                    # flag-off boot never spawns it, so there is
                    # nothing to restart and nothing to fault.
                    from parlay_bot.perpetuals import board_receipt

                    if not board_receipt.env_flag(board_receipt.ENABLED_ENV):
                        continue
                if attr == "_polybolt_task" and self.polybolt.auth_rejected:
                    # Stopped on purpose: Polymarket rejected the credentials.
                    # Re-presenting them 3x an hour cannot help; it needs new
                    # credentials (and a deploy), so report it, don't restart.
                    faults[f"worker:{name}"] = ("stopped: Polymarket rejected the CLOB "
                                                "credentials; update them to resume")
                    continue
                if attr == "_kalshi_brti_task" and not self.kalshi_brti.configured:
                    # Inert by design until Kalshi API credentials exist;
                    # restarting an unconfigured client cannot help.
                    continue
                if attr == "_kalshi_brti_task" and not self.settings.rival_kalshi_brti_enabled:
                    continue
                if (attr == "_settlement_index_task"
                        and not self.settings.rival_polybolt_recorder_enabled):
                    continue
                if (attr == "_n1_collection_task"
                        and not (self.settings.rival_n1_surface_enabled
                                 or self.settings.rival_n1_threshold_enabled
                                 or self.settings.rival_n1_kalshi_threshold_enabled)):
                    continue
                faults[f"worker:{name}"] = "background worker exited unexpectedly"
                # Three restarts per rolling hour, at most one per minute.
                # Cancelling a blocked to_thread DB operation then starting
                # a duplicate worker is unsafe, so pending tasks are never
                # force-restarted. Persistently dead workers remain alerted.
                previous = [
                    t for t in self._health_restarts.get(attr, [])
                    if now-t < timedelta(hours=1)
                ]
                self._health_restarts[attr] = previous
                if len(previous) >= 3 or (
                    previous and now-previous[-1] < timedelta(minutes=1)
                ):
                    faults[f"worker:{name}"] = "restart budget exhausted or cooling down"
                    continue
                self._health_restarts[attr].append(now)
                setattr(self, attr, self._spawn_worker(method(), name=name))
                _LOG.warning("RivaL watchdog restarted exited worker %s", name)
            try:
                feeds = (
                    tuple((venue, asset)
                          for venue in self.perp_collector.providers
                          for asset in self.perp_collector.assets)
                    if self.perp_collector is not None else ()
                )
                # The 7-day challenger aggregate takes 11-12 s, so it runs
                # beside this pass (one at a time, after the startup burst)
                # and inspect only reads its stored verdict. Spawned before
                # the 12 s scope below so it does not inherit that bound.
                if (self.autonomous is not None
                        and now - self._boot_at >= STARTUP_QUIET_PERIOD
                        and self.health_monitor.regressions_due(now)
                        and (self._regression_task is None
                             or self._regression_task.done())):
                    self._regression_task = asyncio.ensure_future(
                        self._refresh_regressions(now))
                diagnostic_at = self._database_diagnostic_checked_at
                if (now - self._boot_at >= timedelta(minutes=10)
                        and (diagnostic_at is None or now - diagnostic_at >= timedelta(minutes=10))
                        and (self._database_diagnostic_task is None
                             or self._database_diagnostic_task.done())):
                    self._database_diagnostic_task = asyncio.ensure_future(
                        self._refresh_database_diagnostics(now))
                faults.update(self._database_diagnostic_faults)
                # The health check runs under 15 s waits, but a wait abandons
                # only the wait: the thread keeps running and holds its pooled
                # connection until a statement timeout fires. The watchdog task
                # never set one (RIVAL-N: inspect held a connection for 11.5 s
                # while the pool filled), so bound its statements to 12 s —
                # under every 15 s wait here. Scoped narrowly, restored before
                # the acceptance task below is spawned: its first post-restart
                # read takes ~20 s and must not inherit this bound.
                with statement_timeout(WATCHDOG_STATEMENT_TIMEOUT_MS):
                    observed = await asyncio.wait_for(
                        asyncio.to_thread(
                            self.health_monitor.inspect, now=now,
                            expected_feeds=feeds,
                            learning_enabled=self.autonomous is not None,
                            streaming_enabled=self.live_stream is not None,
                            import_enabled=self.offline_registry is not None,
                            import_checked_at=self.candidate_sync_checked_at,
                            import_status=self.candidate_sync_status,
                            regressions_inline=False,
                            research_loop_enabled=self.settings.rival_research_loop_enabled,
                        ),
                        timeout=15,
                    )
                    faults.update(observed)
                    # The underlying normal settlement cycle already performs the
                    # same idempotent recovery. Help when it is delayed, but never
                    # manufacture missing target candles or overwrite outcomes.
                    if ("settlement_backlog" in observed and
                            self.forward_audit is not None):
                        recent = await asyncio.wait_for(
                            asyncio.to_thread(self.forward_audit._settle, now), timeout=15,
                        )
                        recovered = await asyncio.wait_for(
                            asyncio.to_thread(
                                self.forward_audit.reconcile_stale_settlements,
                                now, limit=120,
                            ), timeout=15,
                        )
                        recovered += recent
                        if recovered:
                            _LOG.info(
                                "RivaL watchdog repaired %d causally settleable forecasts",
                                recovered,
                            )
                # Only needed until the first hosted receipt is logged; after
                # that, re-running the join every watchdog pass just held a
                # database connection for seconds (status card "database busy").
                # The first read after a restart takes ~20 s; awaiting it here
                # timed out and skipped this whole watchdog pass (incidents
                # unpublished). It only feeds a one-time log line, so it runs
                # beside the watchdog instead of inside it.
                if (self.autonomous is not None and self.stream_shadow is not None
                        and now - self._boot_at >= STARTUP_QUIET_PERIOD
                        and not self._health_acceptance_seen
                        and (self._acceptance_log_task is None
                             or self._acceptance_log_task.done())):
                    self._acceptance_log_task = asyncio.ensure_future(
                        self._log_acceptance_once(now))
                with statement_timeout(WATCHDOG_STATEMENT_TIMEOUT_MS):
                    # SQL inspection/recovery can take seconds while sockets
                    # replace their latest books. Observe at completion, not
                    # the old pass-start clock which makes new books "future".
                    published_at = datetime.now(UTC)
                    quote_streams = (self.live_stream.health(now=published_at)
                                     if self.live_stream else None)
                    events = await asyncio.wait_for(
                        asyncio.to_thread(self.health_monitor.publish, faults, now=published_at,
                                          quote_streams=quote_streams),
                        timeout=15,
                    )
                webhook = os.environ.get("RIVAL_HEALTH_DISCORD_WEBHOOK_URL", "")
                if (events and webhook.startswith((
                    "https://discord.com/api/webhooks/",
                    "https://discordapp.com/api/webhooks/",
                ))):
                    # Dedicated optional owner alert route; no user DMs or
                    # market data secrets. Transition-only messages.
                    async with httpx.AsyncClient(timeout=5) as client:
                        for offset in range(0, len(events), 8):
                            batch = events[offset:offset+8]
                            message = "RivaL host health transitions:\n" + "\n".join(
                                f"{state}: {key} • {detail}"
                                for state, key, detail in batch
                            )
                            try:
                                response = await client.post(
                                    webhook, json={"content": fit_embed_field_value(message, budget=1900)},
                                )
                                response.raise_for_status()
                            except (httpx.HTTPError, TimeoutError):
                                _LOG.exception("RivaL operator health alert delivery failed")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - independent watcher keeps polling
                _LOG.exception(
                    "RivaL watchdog check unavailable; health is unverified"
                )
            await asyncio.sleep(120)

    def polymarket_learning_status(self, asset: str, horizon: int) -> dict:
        """Read Polymarket contract scores without querying exchange/Drive state."""
        self.polymarket_research.initialize()
        learner = self.polymarket_research.learner
        # Slice 1: a fresh worker-materialized row may serve this builder
        # behind the default-off flag; any miss falls back to the shared
        # live assembly the worker and the canary also use, so the three
        # can never drift. The Kalshi additions below are unchanged, and
        # with the flag off the lookup is never attempted.
        from parlay_bot.perpetuals.materialized_scorecards import polymarket_status_payload
        from parlay_bot.storage.materialized_reads import (
            KIND_POLYMARKET_SUMMARY,
            lookup_if_enabled,
            reads_enabled,
        )

        result = None
        if reads_enabled():
            result = lookup_if_enabled(
                self.store, KIND_POLYMARKET_SUMMARY, asset, horizon)
        if result is None:
            result = polymarket_status_payload(
                learner, asset=asset, horizon=horizon)
        if horizon == 15 and self.kalshi_updown is not None:
            try:
                result["kalshi"] = self.kalshi_updown.summary(asset=asset)
                # The order-flow challengers, scored against Kalshi the same way.
                result["kalshi_challengers"] = {
                    family: self.kalshi_updown.challenger_summary(family, asset=asset)
                    for family in ("flow_v1", "flow_v2")}
            except Exception:  # noqa: BLE001 - optional comparison line
                _LOG.warning("Kalshi up/down scorecard unavailable")
        return result

    def training_status(self, asset: str, horizon: int) -> dict:
        """Read-only accuracy and provenance. No retroactive promotion."""
        from parlay_bot.perpetuals.promotion import promoted_engine

        self.polymarket_research.initialize()
        offline = (
            self.offline_registry.summary(
                asset=asset, horizon=horizon,
                live_venues=tuple(self.perp_collector.providers) if self.perp_collector else (),
            )
            if self.offline_registry is not None else
            {"total": 0, "candidate": None, "active_offline_model": False}
        )
        live = (
            self.autonomous.learning_heartbeat()
            if self.autonomous is not None else None
        )
        engine = (
            promoted_engine(self.store, asset=asset, horizon=horizon)
            if self.autonomous is not None else "unavailable"
        )
        return {
            **offline, "live_engine": engine,
            "live_learning": live,
            "drive_checked_at": self.candidate_sync_checked_at,
            "drive_status": self.candidate_sync_status,
            "polymarket_learning": self.polymarket_research.learner.summary(asset=asset, horizon=horizon),
            "model_checkpoints": (
                self.perp_collector.market.live_model_checkpoints.summary()
                if self.perp_collector is not None
                and self.perp_collector.market.live_model_checkpoints is not None else None
            ),
        }

    async def _stack_sampler_loop(self) -> None:
        """One bounded stack-sampling window for CPU attribution.

        Spawned only while RIVAL_STACK_SAMPLER_ENABLED is on. Samples
        for the configured window, records the aggregate under the
        'stack_sampler' diagnostics component, and ends; nothing
        restarts it. Diagnostic only -- it reads stacks and writes one
        diagnostics row, and touches nothing on the decision path.
        """
        from parlay_bot.discord_app.stack_sampler import run_stack_sampler

        try:
            payload = await run_stack_sampler(
                self.store,
                interval_seconds=float(
                    self.settings.rival_stack_sampler_interval_seconds),
                max_samples=int(self.settings.rival_stack_sampler_max_samples),
                is_closed=self.is_closed)
            _LOG.info(
                "RivaL stack sampler window complete: samples=%s "
                "status=%s; aggregate recorded under diagnostics "
                "component 'stack_sampler'",
                payload["samples"], payload["status"])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - diagnostic only, never fatal
            _LOG.warning("RivaL stack sampler unavailable", exc_info=True)

    async def _memory_receipt_loop(self) -> None:
        """Every 30 minutes, record what kinds of objects are accumulating."""
        from parlay_bot.discord_app.memory_receipt import MemoryReceipt

        receipt = MemoryReceipt()
        await asyncio.sleep(10 * 60)  # past the startup burst
        while not self.is_closed():
            try:
                sample_task = asyncio.ensure_future(
                    asyncio.to_thread(receipt.sample))
                done, _pending = await asyncio.wait(
                    {sample_task}, timeout=MEMORY_RECEIPT_SAMPLE_TIMEOUT_S)
                if not done:
                    # The worker thread cannot be killed, but the loop
                    # must not wait on it forever: say so durably and
                    # exit, so the health watchdog restarts the worker
                    # under its restart budget (and faults it if the
                    # stall keeps recurring) instead of the receipt
                    # stream dying silently for the life of the process.
                    _LOG.warning(
                        "RivaL memory receipt sample did not finish within "
                        "%ds; abandoning it for the watchdog to restart",
                        MEMORY_RECEIPT_SAMPLE_TIMEOUT_S,
                    )
                    sample_task.add_done_callback(_consume_abandoned_sample)
                    return
                sample_task.result()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - diagnostic only
                _LOG.warning("RivaL memory receipt unavailable", exc_info=True)
            await asyncio.sleep(30 * 60)

    async def _container_census_loop(self) -> None:
        """Every minute, persist the whole container's memory picture.

        The per-job census sees only this process; the evidence-board
        receipt is a second heavyweight process under the same cap
        (measured ~1,060 MB peak on 2026-12-01, against the bot's
        ~490 MB at the same moment), so the cgroup sum — the number
        the kernel actually kills on — is recorded here from the
        first minute of the boot: even a boot-phase death leaves at
        least one row behind.
        """
        from parlay_bot.discord_app.container_census import ContainerCensus

        census = ContainerCensus(self.store)
        while not self.is_closed():
            try:
                await asyncio.to_thread(census.sample)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - diagnostic only
                _LOG.warning("RivaL container census unavailable", exc_info=True)
            await asyncio.sleep(60)

    async def _board_receipt_loop(self) -> None:
        """The in-bot evidence-board receipt feed (board_receipt).

        Replaces the GitHub Actions publisher whose Discloud console
        injections were convicted of killing the bot (2026-12-02
        death-correlation audit): the receipt payload is computed by
        the bot's own readers and published over the bot's existing
        HMAC stream channel. Spawned only when its env flag is set;
        shadow (validate-only at the collector) unless the push flag
        is set too. Each cycle runs off the event loop and logs its
        own before/after VmRSS/VmHWM so the job's memory cost is a
        measured number, not an assertion.
        """
        from parlay_bot.perpetuals import board_receipt

        feed = board_receipt.BoardReceiptFeed(
            push=board_receipt.env_flag(board_receipt.PUSH_ENV),
        )
        await asyncio.sleep(180)  # past the startup burst
        while not self.is_closed():
            try:
                await asyncio.to_thread(feed.run_cycle)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - contained per cycle
                _LOG.warning("RivaL board receipt cycle unavailable", exc_info=True)
            await asyncio.sleep(board_receipt.cycle_seconds())

    async def _after_startup_burst(self) -> None:
        """Hold optional bulk work until the post-restart burst has passed.

        For ~4 minutes after each restart every worker warms up at once
        (cold forecast fits, model reloads) while the Discord gateway
        resumes. On Nov 5 that burst stalled the event loop 25-46 times
        (>1 s) and once put the gateway 41.9 s behind; a command sent then
        could fail. Archive copies, history repair and the one-time
        acceptance receipt (22 s of SQL) gain nothing from running in it.
        """
        wait = (self._boot_at + STARTUP_QUIET_PERIOD - datetime.now(UTC)).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait)

    async def _archive_loop(self) -> None:
        from parlay_bot.discord_app.memory_receipt import (
            census_start,
            log_job_census,
        )

        await self.wait_until_ready()
        assert self.archive_runtime is not None
        await self._after_startup_burst()

        while not self.is_closed():
            if host_memory.snapshot().pressure:
                _LOG.warning("RivaL optional archival deferred: high host RSS")
                await asyncio.sleep(min(300, self.settings.rival_archive_run_seconds))
                continue
            _census_before = await asyncio.to_thread(census_start)
            try:
                cutoff = datetime.now(UTC) - timedelta(
                    minutes=self.settings.rival_archive_closed_state_minutes
                )
                completed = (
                    await self.archive_runtime.service.archive_ready(
                        cutoff=cutoff,
                        max_rows=self.settings.rival_archive_batch_rows,
                        max_batches=self.settings.rival_archive_max_batches,
                    )
                    if self.settings.rival_sports_archive_enabled else []
                )
                if completed:
                    _LOG.info(
                        "RivaL cold archive completed %d batch(es)",
                        len(completed),
                    )
                # Reuse the existing private archive only. A completed
                # source/month file is retrospective data, never a forecast.
                if self.perp_collector is not None:
                    from parlay_bot.research.source_native import NativeMonthlyPublisher

                    try:
                        published = await NativeMonthlyPublisher(
                            self.perp_collector.market, self.archive_runtime.drive,
                            self.settings.rival_archive_local_dir,
                        ).run_once(now=datetime.now(UTC), max_batches=2)
                        if published:
                            _LOG.info(
                                "RivaL source-exact research archived=%d complete "
                                "venue/month snapshots; live calls unchanged",
                                len(published),
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - preserve the existing archive
                        _LOG.exception(
                            "RivaL optional source-native publication failed safely"
                        )
                if self.archive_runtime.perpetual_service is not None:
                    copied = await self.archive_runtime.perpetual_service.archive_ready(
                        now=datetime.now(UTC),
                        keep_hot_days=self.settings.rival_perp_archive_keep_hot_days,
                        max_rows=self.settings.rival_perp_archive_batch_rows,
                        max_batches=self.settings.rival_perp_archive_max_batches,
                    )
                    if copied:
                        _LOG.info(
                            "RivaL perpetual warehouse copied %d verified batch(es), "
                            "hot rows retained",
                            len(copied),
                        )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - background archive must not kill Discord
                _LOG.exception("RivaL cold archive cycle failed safely")

            await asyncio.to_thread(log_job_census, "archive", _census_before,
                                    self.store)
            await asyncio.sleep(self.settings.rival_archive_run_seconds)

    # Every background worker, so shutdown cancels all of them, not a
    # hand-maintained subset. Order: watchdog first, so it cannot restart
    # a worker that is being stopped.
    _WORKER_TASK_ATTRS = (
        "_health_task", "_polybolt_task", "_kalshi_research_task",
        "_settlement_index_task", "_kalshi_brti_task", "_n1_collection_task",
        "_poly_board_task", "_poly_research_task", "_poly_trigger_task", "_formula_task", "_stream_shadow_task",
        "_liquidity_task",
        "_target_task", "_call_board_task", "_sports_results_task", "_sports_task",
        "_sports_manual_task", "_history_task", "_shadow_task", "_perp_task",
        "_research_loop_task", "_candidate_task",
        "_archive_task", "_context_task",
        "_records_task", "_kalshi_updown_task", "_target_line_task",
        "_target_line_desk_task",
        "_heartbeat_task", "_status_task", "_benefit_task",
        "_loop_watch_task", "_memory_task", "_container_census_task",
        "_board_receipt_task",
    )
    _AUXILIARY_TASK_ATTRS = (
        '_database_diagnostic_task', '_regression_task', '_acceptance_log_task',
        '_stack_sampler_task',
    )

    async def close(self) -> None:
        """Stop every worker, then release every client even if one fails."""
        tasks = []
        for attr in self._WORKER_TASK_ATTRS + self._AUXILIARY_TASK_ATTRS:
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
                tasks.append(task)
            setattr(self, attr, None)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        archive_drive = (
            self.archive_runtime.drive if self.archive_runtime is not None else None
        )
        closeables = (
            ("kalshi_browser", getattr(self, "kalshi_browser", None)),
            ("cdna_personal", getattr(self, "cdna_personal", None)),
            ("live_stream", getattr(self, "live_stream", None)),
            ("polymarket_board", getattr(self, "polymarket_board", None)),
            ("auto_hunt", getattr(self, "auto_hunt", None)),
            ("polymarket_research", getattr(self, "polymarket_research", None)),
            ("spot_reference", getattr(self, "spot_reference", None)),
            ("public_quotes", getattr(self, "public_quotes", None)),
            ("history_recovery", getattr(self, "history_recovery", None)),
            ("kucoin_history_recovery", getattr(self, "kucoin_history_recovery", None)),
            ("bitget_history_recovery", getattr(self, "bitget_history_recovery", None)),
            ("okx_history_recovery", getattr(self, "okx_history_recovery", None)),
            ("binance_history_recovery", getattr(self, "binance_history_recovery", None)),
            ("perp_collector", getattr(self, "perp_collector", None)),
            ("research_drive", getattr(self, "research_drive", None)),
            ("research_loop_drive", getattr(self, "research_loop_drive", None)),
            ("archive_drive", archive_drive),
            ("current_provider", getattr(self, "current_provider", None)),
            ("oddspapi_provider", getattr(self, "oddspapi_provider", None)),
            ("the_odds_api_collector", getattr(self, "the_odds_api_collector", None)),
            ("zip_resolver", getattr(self, "zip_resolver", None)),
        )
        for name, resource in closeables:
            aclose = getattr(resource, "aclose", None)
            if aclose is None:
                continue
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - one failed close must not skip the rest
                _LOG.exception("RivaL shutdown could not close %s", name)
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            _LOG.exception("RivaL shutdown could not close the database pool")
        await super().close()

# Background model work runs in threads. With Python's default 5 ms GIL
# switch interval, the Discord event loop (which gives up the GIL on every
# socket read) waits behind CPU-bound threads again and again: production
# logged a 5.8 s stall on 2026-11-06 with features/pooled-model threads busy,
# long enough to fail a button ("didn't respond in time"). Measured locally
# with three CPU-bound threads, 100 small socket round trips took 931 ms at
# 5 ms and 120 ms at 1 ms, with no measurable loss of thread throughput.
GIL_SWITCH_INTERVAL = 0.001


def run_discord_bot(settings: Settings | None = None) -> None:
    configured = settings or Settings()
    if configured.discord_token is None:
        raise RuntimeError("DISCORD_TOKEN is required to run RivaL")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    sys.setswitchinterval(GIL_SWITCH_INTERVAL)
    client = RivalDiscordClient(configured)
    client.run(configured.discord_token.get_secret_value(), log_handler=None)
