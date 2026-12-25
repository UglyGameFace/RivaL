"""Private, guided RivaL home for ordinary users, without losing advanced features."""
from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord

from parlay_bot.discord_app import screen_snapshots
from parlay_bot.discord_app.alert_control import stop_all_notifications
from parlay_bot.discord_app.answer_cards import RESEARCH_FOOTER
from parlay_bot.discord_app.api_limits import OwnerLimitsView
from parlay_bot.discord_app.cdna_public import CDNAPersonalReader
from parlay_bot.discord_app.cdna_ui import (
    CDNAPersonalModal,
    cdna_coin_embed,
    verify_cdna_owner,
)
from parlay_bot.discord_app.data_dashboard import horizon_label
from parlay_bot.discord_app.embed_text import (
    DISCORD_FIELD_LIMIT,  # noqa: F401  (re-exported)
    fit_embed_field_value,
)
from parlay_bot.discord_app.kalshi_public import KalshiCryptoBrowser
from parlay_bot.discord_app.manual_parlay import ManualParlayView
from parlay_bot.discord_app.out_the_gate import below_line_label, lean_short
from parlay_bot.discord_app.patient_render import (
    FIRST_WAIT,
    TOTAL_WAIT,
    patient,
    still_loading,
)
from parlay_bot.discord_app.polymarket_live_board import live_polymarket_embed
from parlay_bot.discord_app.presentation import (
    parlay_embed,
)
from parlay_bot.discord_app.signals import model_strength, signal_embed
from parlay_bot.discord_app.targeting import target_snapshot
from parlay_bot.jurisdiction.zip_lookup import ZipLookupError
from parlay_bot.parlays.models import ParlayBuildError, RiskMode
from parlay_bot.perpetuals.cycle_heartbeats import (
    _latest_forward_cycle,  # noqa: F401  (re-exported)
    _latest_learning_cycle,  # noqa: F401  (re-exported)
    _performance_cycles,
)
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.live_quotes import QuoteUnavailable, quote_embed
from parlay_bot.perpetuals.markets import ASSET_NAMES
from parlay_bot.perpetuals.markets import ASSETS as RESEARCH_ASSETS
from parlay_bot.perpetuals.markets import HORIZONS as RESEARCH_HORIZONS
from parlay_bot.providers.owner_limits import OwnerLimitStore
from parlay_bot.storage.query_scope import (
    PERFORMANCE_STATEMENT_TIMEOUT_MS,
    statement_timeout,
)

if TYPE_CHECKING:
    from parlay_bot.collectors.current import CurrentBoardCollector
    from parlay_bot.discord_app.auto_hunt import AutoHuntService
    from parlay_bot.discord_app.targeting import (
        DirectionTargetService,
        TargetSnapshot,
    )
    from parlay_bot.jurisdiction.onboarding import LocationOnboardingService
    from parlay_bot.parlays.builder import ParlayBuilder
    from parlay_bot.perpetuals.live_quotes import PublicBestQuoteClient
    from parlay_bot.perpetuals.market_store import PerpetualMarketStore
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch
    from parlay_bot.perpetuals.paper_ledger import PaperLedger
    from parlay_bot.perpetuals.profit_proof import ProspectiveQuoteProfitMonitor
    from parlay_bot.perpetuals.stream_shadow import StreamShadowLedger

_LOG = logging.getLogger(__name__)
# The event loop keeps only weak references to tasks. Hold fire-and-forget
# menu work here until it finishes so it cannot be garbage-collected mid-run.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _spawn(coro, *, name: str | None = None) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task
COINS = RESEARCH_ASSETS
MARKET_NAMES = {
    "polymarket": "Polymarket Up/Down",
    "exchange": "Crypto perpetual futures",
    "kalshi": "Kalshi event contracts",
    "draftkings": "DraftKings Predictions • NOT CONNECTED",
}
EXPLAIN = {
    "home": "Crypto and Sports let you look at markets. Bot Performance shows how often RivaL's predictions were right. Practice uses pretend money only.",
    "discover": "Pick Crypto or Practice. Nothing here places a real trade.",
    "crypto-desk": "Pick the app you actually use. Prediction markets (Polymarket, Kalshi, DraftKings Predictions) work differently from crypto exchanges (Binance, Hyperliquid, OKX and others), so each one gets its own predictions and its own score.",
    "live": "Get one private message about a Polymarket market that updates only when something important changes. A market's price is not a guarantee of how it ends.",
    "hunt": "Everything that updates by itself: the live Polymarket panel, a followed exchange forecast, your next-predictions record, model watch posts and the Polymarket call DMs. Stop All turns every personal update off.",
    "hunt-tools": "These old notifications were replaced. Use Notifications.",
    "kalshi": "Kalshi is a separate US prediction market with its own prices and rules, so RivaL scores it separately from Polymarket.",
    "sports": "Sportsbook odds show what a bet could pay, not whether it will win. PASS means RivaL has no pick it trusts. Choose your state to see the sportsbooks you can use.",
    "slip": "A parlay combines several picks, and every one of them has to win. No real bet is placed here.",
    "crypto": "Pick a coin and a timeframe. UP or DOWN is RivaL's guess, not advice to trade. A price target is a price to watch for, not a promise.",
    "forecast": "This is RivaL's guess about where the price goes next, not a proven money-maker. NO SIGNAL means the guess is too weak to show. Its track record and when it expires are listed.",
    "quote": "Ask is about what you'd pay to buy; bid is about what you'd get to sell. Real orders can fill at a different price.",
    "practice": "Practice uses pretend money only. Buy if you think the price will rise, sell if you think it will fall. Pretend wins never count as real profit.",
    "results": "These are your own pretend trades. They never count toward the bot's prediction record.",
    "performance": "One results surface, five views: Overview, Models, Contests, Accuracy and Health.",
    "help": "Crypto covers prediction markets and crypto exchanges. Sports covers sportsbook odds. DraftKings sports futures are sports bets, not crypto.",
    "advanced": "Detailed Research, Sports, Help, how much of each data service is being used, and exact-price alerts.",
    "feeds": "This screen moved: Bot Performance now shows whether price feeds and predictions are running.",
    "trust": "This screen moved to Bot Performance. Note that being busy and getting more accurate are not the same thing.",
}

# Sports & Odds page scope note. The research model reads past final scores
# only; live sportsbook odds are never a model input, so the page must not
# imply a market-aware sports read.
SPORTS_MODEL_SCOPE_TEXT = (
    "Sports & Odds shows sportsbook prices and screens, "
    "not model predictions. The research model covers "
    "soccer and basketball only, once a league has 130 "
    "finalized games. NFL has odds and slips but no model "
    "forecast. The research model reads past final scores "
    "only; it does not use live odds."
)


class _Button(discord.ui.Button["GuidedHome"]):
    def __init__(self, title: str, action: str, row: int,
                 emoji: str | None = None, primary: bool = False) -> None:
        if action == "forecast":
            style = discord.ButtonStyle.success
        elif action in ("stop", "hunt-off", "poly-stop", "stop-all"):
            style = discord.ButtonStyle.danger
        else:
            style = (
                discord.ButtonStyle.primary
                if primary else discord.ButtonStyle.secondary
            )
        super().__init__(
            label=title, custom_id=f"rival:guided:{action}", emoji=emoji,
            row=row, style=style,
        )
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        started = time.monotonic()
        try:
            await self.view.act(interaction, self.action)
        finally:
            _LOG.info("Guided button action=%s total_ms=%.0f acknowledged=%s",
                      self.action, (time.monotonic() - started) * 1000,
                      interaction.response.is_done())


class _Market(discord.ui.Select["GuidedHome"]):
    """Never preselect Polymarket for a new user."""

    def __init__(self, selected: str | None) -> None:
        super().__init__(
            placeholder="1. Which platform are you using?", row=0,
            custom_id="rival:guided:market",
            options=[
                discord.SelectOption(
                    label="Polymarket", description="Crypto Up/Down event contracts",
                    value="polymarket", default=selected == "polymarket",
                ),
                discord.SelectOption(
                    label="Crypto Perpetuals", description="Binance, OKX, Hyperliquid; NOT DraftKings",
                    value="exchange", default=selected == "exchange",
                ),
                discord.SelectOption(
                    label="Kalshi research", description="Contract prices and experimental model; no approved call",
                    value="kalshi", default=selected == "kalshi",
                ),
                discord.SelectOption(
                    label="DraftKings Predictions",
                    description="Crypto event contracts; NOT connected yet",
                    value="draftkings", default=selected == "draftkings",
                ),
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.live_source = self.values[0]
        self.view.note = None
        await interaction.response.defer()
        await self.view.redraw(interaction)


class _Coin(discord.ui.Select["GuidedHome"]):
    def __init__(self, selected: str, *, row: int = 0) -> None:
        names = ASSET_NAMES
        super().__init__(
            placeholder="Choose a coin", row=row, custom_id="rival:guided:coin",
            options=[
                discord.SelectOption(
                    label=f"{names[c]} ({c})", value=c, default=c == selected,
                ) for c in COINS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.coin = self.values[0]
        self.view.note = None
        await interaction.response.defer()
        await self.view.redraw(interaction)


class _Horizon(discord.ui.Select["GuidedHome"]):
    def __init__(self, selected: int, *, row: int = 1) -> None:
        super().__init__(
            placeholder="Choose how far ahead", row=row,
            custom_id="rival:guided:horizon",
            options=[
                discord.SelectOption(
                    label=horizon_label(n), value=str(n), default=n == selected,
                ) for n in RESEARCH_HORIZONS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.horizon = int(self.values[0])
        self.view.note = None
        await interaction.response.defer()
        await self.view.redraw(interaction)


class _PerformanceSection(discord.ui.Select["GuidedHome"]):
    def __init__(self, selected: str) -> None:
        from parlay_bot.discord_app.performance_panels import SECTIONS

        super().__init__(placeholder="Choose performance view", row=2,
            custom_id="rival:guided:performance-section",
            options=[discord.SelectOption(label=label, value=key, default=key == selected)
                     for key, label in SECTIONS.items()])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.performance_section = self.values[0]
        self.view.note = None
        await interaction.response.defer()
        await self.view.redraw(interaction)


class _PolymarketHorizon(discord.ui.Select["GuidedHome"]):
    """Three research horizons; do not imply another venue lists them."""

    def __init__(
        self, selected: int, *, row: int = 1, market: str = "polymarket",
    ) -> None:
        super().__init__(
            placeholder=(
                "Choose an independent research horizon"
                if market != "polymarket" else "Choose a listed market window"
            ), row=row,
            custom_id="rival:guided:horizon",
            options=[
                discord.SelectOption(
                    label=horizon_label(n), value=str(n), default=n == selected,
                ) for n in (5, 15, 60)
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.horizon = int(self.values[0])
        self.view.note = None
        await interaction.response.defer()
        await self.view.redraw(interaction)


class _Entry(discord.ui.Modal):
    def __init__(self, home: GuidedHome, kind: str) -> None:
        settings = {
            "zip": ("Enter ZIP", "Your 5-digit ZIP", "06001", 5, 5),
            "state": ("Choose State", "State name or letters", "CT", 2, 32),
            "target": ("Watch Price", "Exact USDT price", "75000", 1, 28),
            "funds": ("Practice Funds", "Practice starting amount (100 to 100000)", "10000", 1, 24),
        }
        title, label, placeholder, minimum, maximum = settings[kind]
        super().__init__(title=title, timeout=300)
        self.home = home
        self.kind = kind
        self.value_input = discord.ui.TextInput(
            label=label, placeholder=placeholder,
            min_length=minimum, max_length=maximum,
        )
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.home.owner_id:
            await interaction.response.send_message(
                "This is someone else's menu. Use /rival for your own.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        await self.home.submit(interaction, self.kind, str(self.value_input.value))


def _parlay_diagnostics_text(diagnostics: dict[str, int]) -> str:
    """Plain-language summary of why the last slip build returned PASS.

    Only nonzero gates are listed, most informative first. An empty string
    means the counters name no gate, in which case the UI shows no field
    rather than a made-up reason.
    """
    if diagnostics.get("rows_seen", 0) == 0:
        return "No fresh eligible prices were found."
    labels = (
        ("below_advertised_edge", "below the 2% advertised-edge screen"),
        ("insufficient_reference_books", "lacked 2 reference books"),
        ("negative_edge", "negative edge"),
        ("below_minimum_probability", "below the minimum probability"),
        ("books_short_of_legs", "sportsbooks short of enough independent fixtures"),
        ("duplicate_fixture_skips", "duplicate-fixture legs skipped"),
        ("single_outcome_groups", "markets with only one outcome side"),
        ("invalid_probability", "markets with unusable prices"),
        ("duplicate_vectors", "duplicate price sets skipped"),
    )
    parts = [
        f"{diagnostics[key]} {label}"
        for key, label in labels
        if diagnostics.get(key, 0) > 0
    ]
    return " • ".join(parts)




def _performance_exchange(market: object, asset: str) -> dict:
    """Fast seven-day forecast score, independent of deeper research reads."""
    return ForwardAccuracyMonitor(market).summary(asset=asset)


def score_consistency_problems(part: dict) -> list[str]:
    """Return every way a score summary contradicts itself (empty = consistent).

    Each count is a subset of the one before it, so a larger child count
    means a query or settlement bug, never a real result. The page shows a
    warning and logs an ERROR (which reaches the status card) instead of
    silently presenting impossible numbers.
    """
    def count(key: str, default: int = 0) -> int:
        try:
            return int(part.get(key, default) or 0)
        except (TypeError, ValueError):
            return -1

    issued, settled = count("issued"), count("settled")
    scored = count("scored", settled)
    decided, correct = count("decided"), count("correct")
    problems = [f"{name} is negative" for name, value in (
        ("issued", issued), ("settled", settled), ("scored", scored),
        ("decided", decided), ("correct", correct),
    ) if value < 0]
    chain = (("settled", settled, "issued", issued), ("scored", scored, "settled", settled),
             ("decided", decided, "scored", scored), ("correct", correct, "decided", decided))
    problems += [f"{a} {x:,} > {b} {y:,}" for a, x, b, y in chain if x > y >= 0]
    if "due" in part:
        due, overdue = count("due"), count("overdue")
        if due > issued:
            problems.append(f"due {due:,} > issued {issued:,}")
        if overdue > max(0, due - settled):
            problems.append(f"overdue {overdue:,} > unsettled due {max(0, due - settled):,}")
        if settled > due >= 0:
            problems.append(f"settled {settled:,} > due {due:,} (settled before the result existed)")
    hit = part.get("hit_rate")
    if isinstance(hit, (int, float)):
        if not 0 <= hit <= 1:
            problems.append(f"hit rate {hit} outside 0-1")
        elif decided > 0 and abs(hit - correct / decided) > 0.001:
            problems.append(f"hit rate {hit:.3f} != {correct}/{decided}")
    for key in ("brier", "baseline_brier"):
        value = part.get(key)
        if isinstance(value, (int, float)) and not 0 <= value <= 1:
            problems.append(f"{key} {value} outside 0-1")
    return problems


def _performance_benefit(market: object, asset: str, horizon: int) -> dict:
    """Score improvement independently of the faster historical-lineage query.

    The query takes 3-7 s, so the 8 s interactive statement cap killed it
    on a cold cache (RIVAL-18). The bound is set here, inside the worker
    thread, because the page's reader tasks are created by gather() outside
    any block in the render path.
    """
    with statement_timeout(PERFORMANCE_STATEMENT_TIMEOUT_MS):
        return ForwardAccuracyMonitor(market).active_learning_evidence(
            asset=asset, horizon_minutes=horizon,
        )


# The improvement query takes 3-7 s in production, longer than the page's
# 4 s budget, and its answer moves slowly. The bot refreshes every coin and
# timeframe in the background (warm_benefit_cache) so the page reads a ready
# answer; a page request that still misses waits for any run already in
# flight instead of starting a duplicate query.
BENEFIT_CACHE_SECONDS = 90 * 60
# The background loop runs every 30 min but re-runs a check only once it is
# this old: a 14-day verdict barely moves in an hour, and refreshing all 12
# every 30 min was the bot's most frequent slow query (418 a day, Nov 11).
BENEFIT_REFRESH_AFTER = 55 * 60
# The Performance page renders through patient() (_finish_performance): after
# 8 s it shows "still loading" and keeps waiting up to 45 s on the same reads.
# A 7 s per-reader cut made a slow read show "couldn't load, press Refresh"
# even though it finished seconds later (the Nov 11 live audit: the trial
# table failed on every 5-min page twice in a row). 30 s fits inside 45 s.
PERFORMANCE_READ_SECONDS = 30.0
_BENEFIT_CACHE: dict[tuple, tuple[float, object, dict]] = {}
_BENEFIT_INFLIGHT: dict[tuple, threading.Event] = {}
_BENEFIT_LOCK = threading.Lock()


def _cached_benefit(market: object, asset: str, horizon: int, *, refresh: bool = False) -> dict:
    key = (id(market), asset, horizon)
    while True:
        with _BENEFIT_LOCK:
            hit = _BENEFIT_CACHE.get(key)
            if (not refresh and hit is not None and hit[1] is market
                    and time.monotonic() - hit[0] < BENEFIT_CACHE_SECONDS):
                return hit[2]
            running = _BENEFIT_INFLIGHT.get(key)
            if running is None:
                running = _BENEFIT_INFLIGHT[key] = threading.Event()
                break
        running.wait(timeout=30)
        refresh = False  # the other run's result is fresh enough
    try:
        result = _performance_benefit(market, asset, horizon)
        if isinstance(result, dict):
            screen_snapshots.remember("benefit", asset, horizon, result)
            with _BENEFIT_LOCK:
                if len(_BENEFIT_CACHE) > 64:
                    _BENEFIT_CACHE.clear()
                _BENEFIT_CACHE[key] = (time.monotonic(), market, result)
        return result
    finally:
        with _BENEFIT_LOCK:
            _BENEFIT_INFLIGHT.pop(key, None)
        running.set()


def warm_benefit_cache(market: object) -> int:
    """Background refresh of every coin/timeframe improvement check."""
    done = 0
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        for horizon in (5, 15, 60):
            with _BENEFIT_LOCK:
                hit = _BENEFIT_CACHE.get((id(market), asset, horizon))
            if (hit is not None and hit[1] is market
                    and time.monotonic() - hit[0] < BENEFIT_REFRESH_AFTER):
                continue   # still fresh: no 3-7 s query this round
            try:
                _cached_benefit(market, asset, horizon, refresh=True)
                done += 1
            except Exception:  # noqa: BLE001 - optional page context only
                _LOG.warning("Improvement check refresh failed %s %s min", asset, horizon)
    return done


# The exchange scorecard and the Polymarket scorecard are the same shape of
# problem as the improvement check: 7-day aggregates that take 2-7 s in
# production against the page's 7 s per-read budget, and move one 5-minute
# cycle at a time. They get the same treatment: a 45-minute cache (a 7-day
# window barely moves in 45 minutes) refreshed in the background, with
# in-flight dedup so a cold page request waits for the run already going
# instead of starting a duplicate query.
EXCHANGE_CACHE_SECONDS = 45 * 60
POLYMARKET_CACHE_SECONDS = 45 * 60
_EXCHANGE_CACHE: dict[tuple, tuple[float, object, dict]] = {}
_EXCHANGE_INFLIGHT: dict[tuple, threading.Event] = {}
_EXCHANGE_LOCK = threading.Lock()
_POLYMARKET_CACHE: dict[tuple, tuple[float, object, dict]] = {}
_POLYMARKET_INFLIGHT: dict[tuple, threading.Event] = {}
_POLYMARKET_LOCK = threading.Lock()


def _cached_exchange(market: object, asset: str, *, refresh: bool = False) -> dict:
    """Seven-day exchange scorecard, cached like the improvement check.

    The summary covers every horizon, so the key is (market, asset) only.
    """
    key = (id(market), asset)
    while True:
        with _EXCHANGE_LOCK:
            hit = _EXCHANGE_CACHE.get(key)
            if (not refresh and hit is not None and hit[1] is market
                    and time.monotonic() - hit[0] < EXCHANGE_CACHE_SECONDS):
                return hit[2]
            running = _EXCHANGE_INFLIGHT.get(key)
            if running is None:
                running = _EXCHANGE_INFLIGHT[key] = threading.Event()
                break
        running.wait(timeout=30)
        refresh = False  # the other run's result is fresh enough
    try:
        result = _performance_exchange(market, asset)
        if isinstance(result, dict):
            screen_snapshots.remember("exchange", asset, 0, result)
            with _EXCHANGE_LOCK:
                if len(_EXCHANGE_CACHE) > 64:
                    _EXCHANGE_CACHE.clear()
                _EXCHANGE_CACHE[key] = (time.monotonic(), market, result)
        return result
    finally:
        with _EXCHANGE_LOCK:
            _EXCHANGE_INFLIGHT.pop(key, None)
        running.set()


def _polymarket_cache_owner(status_fn: Callable[[str, int], dict]) -> object:
    """Stable cache owner for a scorecard callable: the bound instance.

    A bound method object is recreated on every attribute access, so its
    id() is unstable; the instance it is bound to is the stable identity.
    A plain function has no __self__ and is its own owner.
    """
    return getattr(status_fn, "__self__", status_fn)


def _cached_polymarket_status(
    status_fn: Callable[[str, int], dict], asset: str, horizon: int, *,
    refresh: bool = False,
) -> dict:
    """Polymarket/Kalshi scorecard, cached like the improvement check.

    Caches the whole result dict (it already includes the pooled comparison
    and, at 15 minutes, the Kalshi scorecards).
    """
    owner = _polymarket_cache_owner(status_fn)
    key = (id(owner), asset, horizon)
    while True:
        with _POLYMARKET_LOCK:
            hit = _POLYMARKET_CACHE.get(key)
            if (not refresh and hit is not None and hit[1] is owner
                    and time.monotonic() - hit[0] < POLYMARKET_CACHE_SECONDS):
                return hit[2]
            running = _POLYMARKET_INFLIGHT.get(key)
            if running is None:
                running = _POLYMARKET_INFLIGHT[key] = threading.Event()
                break
        running.wait(timeout=30)
        refresh = False  # the other run's result is fresh enough
    try:
        result = status_fn(asset, horizon)
        if isinstance(result, dict):
            screen_snapshots.remember("polymarket", asset, horizon, result)
            with _POLYMARKET_LOCK:
                if len(_POLYMARKET_CACHE) > 64:
                    _POLYMARKET_CACHE.clear()
                _POLYMARKET_CACHE[key] = (time.monotonic(), owner, result)
        return result
    finally:
        with _POLYMARKET_LOCK:
            _POLYMARKET_INFLIGHT.pop(key, None)
        running.set()


def warm_exchange_cache(market: object) -> int:
    """Background refresh of every coin's exchange scorecard."""
    done = 0
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        try:
            _cached_exchange(market, asset, refresh=True)
            done += 1
        except Exception:  # noqa: BLE001 - optional page context only
            _LOG.warning("Exchange scorecard refresh failed %s", asset)
    return done


def warm_polymarket_cache(status_fn: Callable[[str, int], dict]) -> int:
    """Background refresh of every coin/timeframe Polymarket scorecard."""
    done = 0
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        for horizon in (5, 15, 60):
            try:
                _cached_polymarket_status(status_fn, asset, horizon, refresh=True)
                done += 1
            except Exception:  # noqa: BLE001 - optional page context only
                _LOG.warning("Polymarket scorecard refresh failed %s %s min", asset, horizon)
    return done


# The rest of the page's per-timeframe readers (the test-model rows, the
# history-lineage line) had no cache. They ran live
# on every page load, in parallel with each other and with the 5-minute
# cycle, against an 8-connection pool and a 7 s limit per read. When a read
# lost that race its section was left off the page without a word: the
# 15-minute page in the Nov 10 video showed no test-model rows while the
# 5-minute page, loaded minutes earlier, showed them. They now get the same cache and
# background refresh as the three scorecards above, for every coin and
# timeframe, so no timeframe depends on winning that race.
PAGE_READ_CACHE_SECONDS = 35 * 60  # outlives the 30-minute background refresh
_PAGE_READ_CACHE: dict[tuple, tuple[float, object, object]] = {}
_PAGE_READ_INFLIGHT: dict[tuple, threading.Event] = {}
_PAGE_READ_LOCK = threading.Lock()


def _cached_page_read(reader: Callable, market: object, asset: str, horizon: int, *,
                      refresh: bool = False, max_age_seconds: float = PAGE_READ_CACHE_SECONDS):
    """``reader(market, asset, horizon)``, cached per coin and timeframe.

    Same rules as the scorecard caches: a fresh hit is returned at once, a
    request that misses waits for a read already in flight instead of
    starting a duplicate, and a failed read is never cached (it raises to
    the caller and the next request tries again).
    """
    # Keyed by the reader itself: two readers never share an entry, even
    # when both are anonymous.
    key = (reader, id(market), asset, horizon)
    while True:
        with _PAGE_READ_LOCK:
            hit = _PAGE_READ_CACHE.get(key)
            if (not refresh and hit is not None and hit[1] is market
                    and time.monotonic() - hit[0] < max_age_seconds):
                return hit[2]
            running = _PAGE_READ_INFLIGHT.get(key)
            if running is None:
                running = _PAGE_READ_INFLIGHT[key] = threading.Event()
                break
        running.wait(timeout=30)
        refresh = False  # the other run's result is fresh enough
    try:
        result = reader(market, asset, horizon)
        if isinstance(result, dict) and result.get("partial"):
            return result      # part of it failed: shown once, never cached
        screen_snapshots.remember(getattr(reader, "__name__", "read"), asset, horizon, result)
        with _PAGE_READ_LOCK:
            # Evict only the oldest entries when the shared 256-slot cache
            # fills. Clearing all entries here invalidated a just-fetched
            # XMarket read when concurrent Performance sections crossed the
            # limit, triggering duplicate DB reads in the next render.
            # Preserve refreshed keys and keep the bound under contention.
            while key not in _PAGE_READ_CACHE and len(_PAGE_READ_CACHE) >= 256:
                oldest = min(_PAGE_READ_CACHE, key=lambda k: _PAGE_READ_CACHE[k][0])
                del _PAGE_READ_CACHE[oldest]
            _PAGE_READ_CACHE[key] = (time.monotonic(), market, result)
        return result
    finally:
        with _PAGE_READ_LOCK:
            _PAGE_READ_INFLIGHT.pop(key, None)
        running.set()


def _page_readers() -> tuple[Callable, ...]:
    """Looked up at call time, so a patched reader is the one that runs."""
    return (_trial_board_record, _calibration_record)


def warm_page_reads(market: object) -> int:
    """Background refresh of every per-timeframe reader, every coin."""
    done = 0
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        for horizon in (5, 15, 60):
            for reader in _page_readers():
                try:
                    _cached_page_read(reader, market, asset, horizon, refresh=True)
                    done += 1
                except Exception:  # noqa: BLE001 - optional page context only
                    _LOG.warning("Performance %s refresh failed %s %s min",
                                 getattr(reader, "__name__", "read"), asset, horizon)
    return done


def _pooled_record(market: object, asset: str, horizon: int) -> dict:
    """Live graded record of the pooled multi-year challenger now in use (7 days).

    Only the newest model family counts (older versions are separate tests),
    only gradable results count (a target with no trades has no result), and
    the sample is reported as distinct target windows: the exchanges move
    together, so one window across nine exchanges is about one observation.
    """
    since = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    with market.store.connect() as conn:
        try:
            latest = conn.execute(
                """SELECT family FROM rival_model_shadow_forecasts
                   WHERE asset=? AND horizon_minutes=? AND family LIKE 'pooled_%'
                     AND issued_at>=? ORDER BY issued_at DESC LIMIT 1""",
                (asset, horizon, since),
            ).fetchone()
            if latest is None:
                return {"issued": 0}
            row = conn.execute(
                """SELECT COUNT(*) AS issued,
                          SUM(CASE WHEN outcome_up IN (0,1) THEN 1 ELSE 0 END) AS graded,
                          SUM(CASE WHEN outcome_up IN (0,1) AND probability_up<>0.5 AND
                                ((probability_up>0.5 AND outcome_up=1) OR
                                 (probability_up<0.5 AND outcome_up=0)) THEN 1 ELSE 0 END) AS hits,
                          SUM(CASE WHEN outcome_up IN (0,1) AND probability_up<>0.5
                                   THEN 1 ELSE 0 END) AS decided,
                          COUNT(DISTINCT CASE WHEN outcome_up IN (0,1)
                                THEN target_opened_at END) AS windows,
                          AVG(CASE WHEN outcome_up IN (0,1) THEN model_brier END) AS model_brier,
                          AVG(CASE WHEN outcome_up IN (0,1) THEN incumbent_brier END)
                              AS incumbent_brier,
                          AVG(CASE WHEN outcome_up IN (0,1) THEN baseline_brier END)
                              AS baseline_brier,
                          MIN(issued_at) AS first_issued
                   FROM rival_model_shadow_forecasts
                   WHERE asset=? AND horizon_minutes=? AND family=? AND issued_at>=?""",
                (asset, horizon, latest["family"], since),
            ).fetchone()
        except Exception:  # noqa: BLE001 - table appears after first challenger issue
            return {"issued": 0}
    return {k: row[k] for k in ("issued", "graded", "hits", "decided", "windows",
                                 "model_brier", "incumbent_brier", "baseline_brier",
                                 "first_issued")}










MIN_SAMPLE_FOR_RATE = 20


def rate_or_too_few(n: int, rate: str, *, what: str) -> str:
    """A measured rate, or "too few to judge" on a tiny sample.

    A rate on fewer than 20 results reads as evidence when it is noise —
    0% on 2 sat-out calls is the case that prompted this.
    The count stays; only the rate goes.
    """
    if int(n) >= MIN_SAMPLE_FOR_RATE:
        return rate
    return f"too few to judge — {int(n)} {what}"






def _trial_detail_line(label, record):
    """One family's cut metrics, for Detailed Research only.

    The metrics the Performance-page headline no longer shows: Brier
    vs the base-rate forecast, vs-regime_v1 head-to-head, selection,
    coverage, availability, trending labels learned, weight drift,
    the 7d vs 8-30d gain split. Only the metrics the record carries
    are shown; "too early to judge" is not a metric and is gone (the
    day/targets clock on the headline already says it). Returns ""
    when the family has no decided results to detail.
    """
    if (not isinstance(record, dict) or not int(record.get("decided") or 0)
            or record.get("model_brier") is None
            or record.get("incumbent_brier") is None
            or record.get("baseline_brier") is None):
        return ""
    details = [f"vs guess {float(record['baseline_brier']):.3f}"]
    gain_v1 = record.get("paired_gain_vs_regime_v1")
    if gain_v1 is not None:
        details.append(f"vs regime_v1 {float(gain_v1):+.3f}")
    sel = record.get("selection_effect")
    if sel is not None:
        details.append(
            f"selection {float(sel):+.3f} "
            f"({'harder' if float(sel) > 0 else 'easier'} subset)")
    cov = record.get("coverage")
    if cov is not None:
        details.append(f"coverage {float(cov):.0%}")
    avail = record.get("availability_ratio")
    if avail is not None:
        details.append(f"availability {float(avail):.0%}")
    updates = record.get("updates")
    if updates is not None:
        details.append(f"{int(updates):,} trending labels learned")
    drift = record.get("weight_drift_mean")
    if drift is not None:
        details.append(f"weight drift {float(drift):.3f}")
    gain_7d = record.get("paired_gain_last_7d")
    if gain_7d is not None:
        details.append(f"gain last 7d {float(gain_7d):+.3f}")
    gain_8_30 = record.get("paired_gain_days_8_30")
    if gain_8_30 is not None:
        details.append(f"gain days 8-30 {float(gain_8_30):+.3f}")
    return f"**{label}:** " + " · ".join(details)




def _age_words(age: timedelta) -> str:
    minutes = int(age.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hours"
    return f"{hours // 24} days"


def _trial_board_record(market: object, asset: str, horizon: int) -> dict:
    """Every model on trial here, from the hourly promotion check (2 point reads)."""
    from parlay_bot.discord_app import trial_board

    return trial_board.read(market.store, asset=asset, horizon=horizon,
                            retired=trial_board.retired_families())


def _xmarket_record(market: object, asset: str, _horizon: int) -> dict:
    from parlay_bot.discord_app.xmarket_status import read

    with statement_timeout(PERFORMANCE_STATEMENT_TIMEOUT_MS):
        return read(market.store, asset=asset)


def _best_record(market: object, asset: str, horizon: int) -> dict:
    """Per timeframe: the top model on trial for this coin, plus the Model Lab.

    Reuses the cached trial board of each timeframe (small point reads).
    """
    from parlay_bot.discord_app import trial_board

    out: dict = {"best": {}}
    for h in (5, 15, 60):
        try:
            board = _cached_page_read(_trial_board_record, market, asset, h)
            out["best"][h] = trial_board.best(board.get("rows") or [])
        except Exception:  # noqa: BLE001 - one timeframe failing shows as unknown
            out["best"][h] = "error"
            out["partial"] = True
    lab = getattr(market, "model_lab", None)
    if lab is not None:
        try:
            out["lab"] = lab.summary()
        except Exception:  # noqa: BLE001 - the lab line is optional
            out["lab"] = None
    return out


def _workbench_record(market: object, asset: str, _horizon: int) -> dict:
    """Replay workbench standings (latest recorded result per candidate).

    Read-only against the workbench's own results table; the table is
    written only by the workbench CLI, never by the bot.
    """
    from parlay_bot.perpetuals.replay_generation import read_results_for_board

    with statement_timeout(PERFORMANCE_STATEMENT_TIMEOUT_MS):
        return read_results_for_board(market.store)


def _blocker_short(cand: dict) -> str | None:
    """A candidate's complete short blocker for board lines.

    Prefers the canonical short form resolved at board-read time.
    Records built elsewhere may carry only the full text: a short
    full text is already complete, but a long one is NEVER sliced --
    the line falls back to a complete generic phrase instead.
    """
    short = cand.get("blocker_short")
    if isinstance(short, str) and short.strip():
        return short.strip()
    blocker = cand.get("blocker")
    if isinstance(blocker, str) and blocker.strip():
        blocker = blocker.strip()
        if len(blocker) <= 72:
            return blocker
        return "blocked — full reason in the Replay workbench (Models view)"
    return None


def _closest_candidate(candidates: list[dict]) -> tuple[dict, str] | None:
    """The candidate nearest qualifying, judged on recorded floors.

    Closeness is the bottleneck floor ratio (the scarcest floor is
    what a candidate still needs); ties break on graded rows. Returns
    (candidate, what-it-still-needs) or None when no candidate carries
    floor progress worth calling close.
    """
    best: tuple[float, int, dict, str] | None = None
    for cand in candidates:
        if cand.get("verdict") in ("PASS", "KILL"):
            # Decided candidates are not "closest to qualifying" --
            # a killed candidate whose floors are long since met
            # otherwise tops this ranking on raw volume and the
            # takeaway names a dead model as the nearest hope.
            continue
        floors = cand.get("floors")
        if not isinstance(floors, dict) or not floors:
            continue
        ratios, needs = [], []
        for label, entry in floors.items():
            if not isinstance(entry, dict):
                continue
            try:
                have, need = int(entry.get("have") or 0), int(entry.get("need") or 0)
            except (TypeError, ValueError):
                continue
            if need <= 0:
                continue
            ratios.append(have / need)
            if have < need:
                needs.append(f"{need - have:,} more {label}")
        if not ratios:
            continue
        score = (min(ratios), int(cand.get("graded_rows") or 0))
        if best is None or score > (best[0], best[1]):
            best = (score[0], score[1], cand,
                    "; ".join(needs) if needs else "at its floors, awaiting its legs")
    if best is None:
        return None
    return best[2], best[3]


def _candidate_stats(cand: dict, *, compact: bool = False) -> str:
    """Recorded standing for one candidate: distinct days, net
    cents per call, the recorded grade time and, when a verdict was
    recorded earlier, the decision time. Every value comes from the
    record; a field the record does not carry is omitted, never
    invented. Compact form (per-candidate limbo lines, where the
    field cap is tight) carries only the two times."""
    bits = []
    if not compact:
        days = cand.get("days")
        if isinstance(days, int) and days:
            bits.append(f"{days} days")
        net = cand.get("net_cents_per_call")
        if isinstance(net, (int, float)):
            bits.append(f"{net:+.1f}¢/call")
    stamp = cand.get("decided_at")
    if stamp:
        bits.append(f"decided {str(stamp)[:10]}")
    graded = cand.get("evaluated_at")
    if graded:
        bits.append(f"graded {str(graded)[:10]}")
    return " · ".join(bits)


def workbench_takeaway(record: object) -> str:
    """Plain-words takeaway for the top of the Models board.

    Every number and date is computed from the recorded workbench
    state -- verdict from the recorded verdicts, closest candidate
    from its recorded floors, blocked counts grouped by screen with
    the group's recorded short blocker, and the next step from which
    blockers are actually present. Nothing is hard-coded: change the
    record and the line changes.
    """
    if not isinstance(record, dict):
        return ""
    candidates = record.get("candidates") or []
    if not candidates:
        return ""
    passed = sum(1 for c in candidates if c.get("verdict") == "PASS")
    if passed:
        verdict = (f"No model has qualified yet — {passed} candidate(s) passed "
                   "the screen, and a screen pass is not a qualification.")
    else:
        verdict = "No model has qualified yet."
    lines = [f"**Takeaway:** {verdict}"]
    closest = _closest_candidate(candidates)
    if closest is not None:
        cand, needs = closest
        name = cand.get("display") or cand.get("candidate_id")
        progress = cand.get("progress")
        stats = _candidate_stats(cand)
        lines.append(f"Closest: {name}"
                     + (f" ({progress})" if progress else "")
                     + (f" · {stats}" if stats else "")
                     + f" — still needs {needs}.")
    else:
        lines.append("Nothing is close to qualifying yet.")
    limbo = [c for c in candidates
             if c.get("status") in ("NOT_MEASURABLE", "DATA-BLOCKED")]
    if limbo:
        groups: dict[str, list[dict]] = {}
        for cand in limbo:
            groups.setdefault(str(cand.get("screen") or "?"), []).append(cand)
        bits = []
        for screen in sorted(groups):
            members = groups[screen]
            whys: dict[str, int] = {}
            for cand in members:
                why = _blocker_short(cand)
                if why:
                    whys[why] = whys.get(why, 0) + 1
            why = max(whys, key=whys.get) if whys else None
            bits.append(f"{len(members)} in {screen}"
                        + (f" ({why})" if why else ""))
        lines.append("Blocked: " + " · ".join(bits) + ".")
        nxt = []
        if any(c.get("floors") for c in limbo):
            nxt.append("the next workbench run grades the accrual-blocked pile")
        # Dated next steps ride in the recorded short blockers
        # themselves (e.g. a first-settlements date); surface those
        # verbatim rather than inventing a date here.
        for short in sorted({_blocker_short(c) for c in limbo} - {None}):
            if ("settlements" in short or "scoring starts" in short) \
                    and short not in nxt:
                nxt.append(short)
        if nxt:
            lines.append("Next: " + "; ".join(nxt[:3]) + ".")
    return "\n".join(lines)


def workbench_text(record: object, *, full: bool = False) -> str:
    """Replay workbench standings in plain words.

    What the factory made, what it scored, what died. A candidate PASS
    licenses only a written prospective-test proposal -- it is not a
    qualification and it places no trades (RivaL is indicator-only).
    """
    if not isinstance(record, dict):
        return (
            "⚠️ Couldn't load the replay results right now. Press Refresh; "
            "this is a slow read, not missing results."
        )
    candidates = record.get("candidates") or []
    if not candidates:
        return (
            "No graded candidates yet. The factory grades new designs "
            "offline against the market's own prices; results land here "
            "after each workbench run."
        )

    def _state(cand: dict) -> str:
        if cand.get("verdict") == "PASS":
            return "✅ PASSED the screen"
        if cand.get("verdict") == "KILL":
            return "❌ killed"
        return {
            "NOT_MEASURABLE": "⏳ not measurable yet",
            "DATA-BLOCKED": "⛔ data-blocked",
        }.get(cand.get("status") or "", cand.get("status") or "")

    passed = sum(1 for c in candidates if c.get("verdict") == "PASS")
    killed = sum(1 for c in candidates if c.get("verdict") == "KILL")
    pending = sum(1 for c in candidates if c.get("status") == "NOT_MEASURABLE")
    blocked = sum(1 for c in candidates if c.get("status") == "DATA-BLOCKED")
    summary = (
        f"Graded {len(candidates)} candidates: {passed} passed · "
        f"{killed} killed · {pending} not measurable yet · "
        f"{blocked} data-blocked."
    )
    # The standings are a snapshot: their newest grade date rides on
    # the summary so a weeks-old record never reads as current (M5).
    stamps = [str(c.get("evaluated_at"))[:10] for c in candidates
              if c.get("evaluated_at")]
    if stamps:
        summary += f" Latest graded {max(stamps)}."
    if full:
        def _names(verdict: str | None = None,
                   status: str | None = None) -> list[str]:
            out = []
            for c in candidates:
                if not (c.get("verdict") == verdict if verdict
                        else c.get("status") == status):
                    continue
                name = str(c.get("display") or c.get("candidate_id"))
                if verdict:
                    stats = _candidate_stats(c)
                    if stats:
                        name += f" ({stats})"
                out.append(name)
            return out

        # Menu untangle Phase 1: the takeaway has ONE home — the top
        # of the Models board (workbench_takeaway, rendered by the
        # section view). Neither workbench rendering repeats it; this
        # one carries the per-candidate detail only.
        parts = [summary]
        if passed:
            parts.append("Passed: " + "; ".join(_names(verdict="PASS")) + ".")
        # Every blocked candidate gets its own line with its specific
        # blocker and its progress toward its floors -- never a bare
        # name in an aggregate pile (the owner, 2026-11-24). The field cap
        # is real, so overflow points at the board's Grading page,
        # which lists every candidate without a length limit.
        limbo = [c for c in candidates
                 if c.get("status") in ("NOT_MEASURABLE", "DATA-BLOCKED")]
        # The killed record is built before the limbo lines so the
        # limbo budget below can reserve room for it: appended last
        # with no reservation, the tail trim silently dropped every
        # killed candidate whenever the blocked pile was long (M5).
        killed_line = None
        if killed:
            killed_line = "Killed: " + "; ".join(_names(verdict="KILL")) + "."
            if len(killed_line) > 600:
                # At scale the per-name line crowds out everything
                # else: fall back to a dated count that fits, pointing
                # at the full record.
                killed_stamps = [str(c.get("evaluated_at"))[:10]
                                 for c in candidates
                                 if c.get("verdict") == "KILL"
                                 and c.get("evaluated_at")]
                latest = f" · latest graded {max(killed_stamps)}" \
                    if killed_stamps else ""
                killed_line = (
                    f"Killed: {killed} candidates{latest} — every killed "
                    "candidate, with its full record, is on the evidence "
                    "board's Grading page.")

        def _pointer(unshown: int) -> str:
            return (f"+{unshown} more blocked — every candidate "
                    "with its blocker and progress is on the evidence "
                    "board's Grading page.")

        shown = 0
        for cand in limbo:
            line = (f"• {cand.get('display') or cand.get('candidate_id')}"
                    f" — {_state(cand)}")
            if cand.get("blocker"):
                line += f": {cand['blocker']}"
            if cand.get("progress"):
                line += f" Progress: {cand['progress']}."
            stats = _candidate_stats(cand, compact=True)
            if stats:
                line += f" ({stats})"
            total = len("\n".join(parts + [line]))
            if killed_line:
                total += len(killed_line) + 1
            unshown = len(limbo) - shown - 1
            if unshown > 0:
                total += len(_pointer(unshown)) + 1
            if total > 1024 and shown:
                break
            parts.append(line)
            shown += 1
        if shown < len(limbo):
            parts.append(_pointer(len(limbo) - shown))
        if killed_line:
            parts.append(killed_line)
        # Fit the field by dropping whole lines from the tail, never
        # by cutting a line (and its blocker) mid-sentence.
        while len(parts) > 1 and len("\n".join(parts)) > 1024:
            parts.pop()
        return "\n".join(parts)
    lines = [summary]
    # The active table lists candidates still being decided. Killed
    # candidates are decided, so they leave the table for the stopped
    # record (the full workbench view's Killed line) and are counted
    # here the way the trial board counts its hidden designs (B2).
    active = [c for c in candidates if c.get("verdict") != "KILL"]
    for cand in active[:6]:
        line = f"• {cand.get('display') or cand.get('candidate_id')} — {_state(cand)}"
        if cand.get("graded_rows"):
            line += (f" · {int(cand['graded_rows']):,} graded"
                     f" · {int(cand.get('calls') or 0):,} calls")
        if cand.get("status") in ("NOT_MEASURABLE", "DATA-BLOCKED"):
            if cand.get("progress"):
                line += f" · {cand['progress']}"
            short = _blocker_short(cand)
            if short:
                line += f" — {short}"
        # Every standings row carries its grade date (M5): a row from
        # weeks ago must not read as current.
        stats = _candidate_stats(cand, compact=True)
        if stats:
            line += f" ({stats})"
        lines.append(line)
    if len(active) > 6:
        lines.append(f"+{len(active) - 6} more — the full workbench is on the Models view.")
    if killed:
        lines.append(f"-# {killed} killed candidate(s) hidden from this "
                     "active table — they're listed in the stopped "
                     "record on the full workbench view.")
    return "\n".join(lines)


def _best_sections(reports: dict) -> tuple[str | None, str | None]:
    """(timeframe leaders, Model Lab): each None when it has nothing to say.

    The footnote defining Edge/Proven rides with the Lab when the lab is
    running, else under the leaders, so it is never lost and never doubled.
    """
    from parlay_bot.discord_app import trial_board

    record = reports.get("best")
    if not isinstance(record, dict):
        return None, None
    lab = record.get("lab")
    lab_busy = isinstance(lab, dict) and any(v["tried"] for v in lab.values())
    if not lab_busy and not any(v not in (None, "error") for v in record["best"].values()):
        return None, None   # nothing to name yet: no empty section
    leaders = []
    for h in (5, 15, 60):
        top = record["best"].get(h)
        if top == "error":
            leaders.append(f"**{horizon_label(h, 'compact')}** · couldn't load right now")
        elif top is None:
            leaders.append(f"**{horizon_label(h, 'compact')}** · no test model is ahead yet")
        else:
            proof = ("✅ passed every test" if top.status == "PASSED"
                     else f"{top.results:,} results over {top.days} day"
                          f"{'s' if top.days != 1 else ''}, not proven yet")
            leaders.append(f"**{horizon_label(h, 'compact')}** · **{top.name}** {trial_board._pts(top.gain)} edge · {proof}")
    footnote = ("-# Edge (error pts) = less error than the comparison the trial "
                "table labels — the market price at issuance where a market "
                "reference exists, otherwise the baseline model. "
                "Proven = 21 days, 150 results and a win after fees.")
    lab_text = None
    if lab_busy:
        testing = sum(len(v["active"]) for v in lab.values())
        closed = sum(v["closed"] for v in lab.values())
        tops = [(h, v["best"]) for h, v in lab.items()
                if v["best"] and v["best"]["fitness"] > 0]
        lab_off = trial_board.lab_issuance_off()
        lead = ""
        if tops:
            h, top = max(tops, key=lambda t: t[1]["fitness"])
            label = "Frozen record — leading so far" if lab_off else "Leading so far"
            lead = (f" {label} (all coins): **{trial_board.short_name(top['family'])}** "
                    f"on {h}-min (early, not proven).")
        if lab_off:
            # Lab issuance is off (price-first stop, PR #704): the open
            # designs are frozen mid-trial — nothing accrues and nothing
            # can finish or close on new evidence — so the copy states
            # the freeze instead of implying live testing.
            frozen = (f"its {testing} open designs are frozen"
                      if testing else "no designs are open")
            lab_text = (f"🧬 Model Lab: paused — issuance is off, so {frozen} and no new "
                        f"evidence is accruing; {closed} closed so far.{lead}\n{footnote}")
        else:
            lab_text = (f"🧬 Model Lab: {testing} designs testing, {closed} closed so far, "
                        f"each loser replaced automatically.{lead}\n{footnote}")
        return ("\n".join(leaders) if leaders else None), lab_text
    return ("\n".join(leaders + [footnote]) if leaders else None), None


def _best_text(reports: dict) -> str | None:
    """🏆 Best model per timeframe: one line each, then the lab in one line."""
    leaders, lab = _best_sections(reports)
    if leaders is None and lab is None:
        return None
    return "\n".join(part for part in (leaders, lab) if part is not None)


def _calibration_record(market: object, asset: str, horizon: int) -> dict:
    """Confidence bands and market conditions for the baseline model (one read)."""
    return ForwardAccuracyMonitor(market).calibration(asset=asset, horizon=horizon)


CALIBRATION_MIN_CALLS = 20


def _calibration_sections(reports: dict) -> tuple[str, str]:
    """(confidence bands, market conditions): the second is "" when there is
    nothing to show, so the page can put each in its own field.

    A band is judged only with at least 20 calls, and "off" only when the gap
    is bigger than sampling noise (about two standard errors), so a small
    sample never reads as a verdict.
    """
    record = reports.get("calibration")
    if not isinstance(record, dict):
        return (("Couldn't load this right now. Press Refresh."
                 if "calibration" in reports else "Not available on this server."), "")
    bands = record.get("bands") or []
    judged = [b for b in bands if b["n"] >= CALIBRATION_MIN_CALLS]
    if not judged:
        return ("Too few finished calls in the last 7 days to check its confidence yet.", "")
    lines = [f"{'It said':<8} {'Came true':>9} {'Calls':>6}"]
    for band in bands:
        label = (f"{band['low']:.0%}–{band['high']:.0%}" if band["high"] < 1
                 else f"{band['low']:.0%}+")
        true = (f"{band['happened']:.0%}" if band["n"] >= CALIBRATION_MIN_CALLS
                else "too few")
        lines.append(f"{label:<8} {true:>9} {band['n']:>6,}")
    calls = sum(b["n"] for b in judged)
    said = sum(b["said"] * b["n"] for b in judged) / calls
    happened = sum(b["came_true"] for b in judged) / calls
    noise = 2 * math.sqrt(max(happened * (1 - happened), 1e-9) / calls)
    gap = happened - said
    if abs(gap) <= noise:
        verdict = (f"✅ **Its confidence is honest:** it says {said:.0%} on average "
                   f"and is right {happened:.0%} (within noise).")
    elif gap < 0:
        verdict = (f"⚠️ **Overconfident:** it says {said:.0%} on average but is right "
                   f"only {happened:.0%}. Treat its chances as smaller than shown.")
    else:
        verdict = (f"**Underconfident:** it says {said:.0%} on average and is right "
                   f"{happened:.0%}. Its real chances are a bit better than shown.")
    confidence = verdict + "\n```\n" + "\n".join(lines) + "\n```\n"

    names = {"quiet": "Quiet", "normal": "Normal", "turbulent": "Turbulent"}
    regimes = record.get("regimes") or {}
    rows = [(names[k], regimes[k]) for k in ("quiet", "normal", "turbulent")
            if k in regimes and regimes[k]["n"]]
    if not rows:
        return confidence, ""
    table = [f"{'Market':<9} {'Right':>6} {'Edge':>5} {'Calls':>6}"]
    best = None
    for name, part in rows:
        if part["n"] >= CALIBRATION_MIN_CALLS:
            edge = (part["baseline_brier"] - part["brier"]) * 1000
            right, edge_text = f"{part['hit_rate']:.1%}", f"{edge:+.1f}"
            if best is None or edge > best[1]:
                best = (name, edge)
        else:
            right, edge_text = "few", "—"
        table.append(f"{name:<9} {right:>6} {edge_text:>5} {part['n']:>6,}")
    conditions = "**Where it's right** (market calm vs wild when it called):\n"
    conditions += "```\n" + "\n".join(table) + "\n```\n"
    if best is not None and best[1] > 0:
        conditions += (f"-# Best in **{best[0].lower()}** markets. Edge vs base rate "
                       "(error pts) = less error than the base-rate forecast. "
                       "A lead here is a clue, not proof.")
    else:
        conditions += "-# No market condition where it beats the base-rate forecast yet."
    return confidence, conditions


def _calibration_text(reports: dict) -> str:
    """Does a 60% call come true ~60% of the time, and in which markets is it right?"""
    confidence, conditions = _calibration_sections(reports)
    return confidence + conditions


def _when(age_minutes: int) -> str:
    return "just now" if age_minutes <= 0 else f"{age_minutes} min ago"


def _scoreboard_text(coin: str, horizon: int, reports: dict, now: datetime, *,
                     polymarket_only: bool = False) -> tuple[str, str]:
    """(headline, scoreboard): the verdict, then one line per market it is graded on."""
    def money(cents: float) -> str:
        return f"{cents:+.1f}¢ per $1"

    lines: list[str] = []
    poly = reports.get("polymarket")
    if not isinstance(poly, dict):
        headline = ("**Couldn't load the Polymarket scores right now.** That doesn't mean "
                    "zero accuracy. Press Refresh.")
    else:
        resolved = int(poly.get("settled_forward_contracts") or 0)
        model, market = poly.get("forward_brier"), poly.get("market_baseline_brier")
        if resolved and isinstance(model, (int, float)) and isinstance(market, (int, float)):
            ahead = model < market
            headline = ("**Ahead of Polymarket's odds so far, but not proven yet.**" if ahead
                        else "**No edge yet: Polymarket's odds are still more accurate.**")
            # One fact per line, label first: the verdict on its own line,
            # then the numbers, so a phone never has to parse four facts
            # out of one bullet.
            lines.append(
                f"🎯 **vs Polymarket odds — {'ahead' if ahead else 'behind'}**\n"
                f"Error {model:.3f} vs {market:.3f} · {resolved:,} contracts")
        else:
            headline = "**Too early to compare with Polymarket's odds.**"
            lines.append(f"🎯 **vs Polymarket odds:** {resolved:,} contracts so far, too few")
        learned = int(poly.get("learned_contracts") or 0)
        if learned:
            lines.append(f"-# {learned:,} past contracts studied (history, not live predictions)")
        pooled = poly.get("pooled") or {}
        if pooled.get("contracts"):
            better = pooled["model_brier"] < pooled["market_brier"]
            line = (f"🗄️ **6-year model vs odds — {'ahead' if better else 'behind'}**\n"
                    f"{pooled['model_brier']:.3f} vs {pooled['market_brier']:.3f} · "
                    f"{pooled['contracts']:,} contracts")
            if pooled.get("real_value_bets"):
                line += (f"\nIts bets won {pooled['real_value_bet_wins']}/"
                         f"{pooled['real_value_bets']}, "
                         f"{money(pooled['real_return_per_dollar_after_fees'] * 100)} after fees")
            elif pooled.get("value_bets"):
                line += (f"\nIts bets won {pooled['value_bet_wins']}/{pooled['value_bets']}, "
                         f"{money(pooled['value_bet_avg_return'] * 100)} before fees")
            lines.append(line)
        kalshi = poly.get("kalshi") or {}
        if kalshi.get("contracts") and not polymarket_only:
            better = kalshi["model_brier"] < kalshi["market_brier"]
            line = (f"🟦 **vs Kalshi 15-min odds — {'ahead' if better else 'behind'}**\n"
                    f"{kalshi['model_brier']:.3f} vs {kalshi['market_brier']:.3f} · "
                    f"{kalshi['contracts']:,} contracts")
            if kalshi.get("value_bets"):
                line += (f"\nIts bets won {kalshi['value_bet_wins']}/{kalshi['value_bets']}, "
                         f"{money(kalshi['return_per_dollar_after_fees'] * 100)} after fees")
            lines.append(line)
        if int(poly.get("observed_contracts") or 0) and not int(poly.get("learned_contracts") or 0):
            lines.append(f"⚠️ Saw {int(poly['observed_contracts']):,} contracts but couldn't "
                         "read any of their results yet")

    if polymarket_only:
        return headline, "\n".join(lines)
    lines.extend(_exchange_score_lines(coin, horizon, reports))
    return headline, "\n".join(lines)


def _exchange_score_lines(coin: str, horizon: int, reports: dict) -> list[str]:
    """The scoreboard's exchange segment: up/down calls, the counts
    line, overdue warnings and the consistency alarm.

    Split out of _scoreboard_text in Phase 3 so the Accuracy section
    renders this segment on its own (Full evidence, which carried the
    joined text, is cut) — the lines themselves are unchanged.
    """
    lines: list[str] = []
    exchange = reports.get("exchange")
    part = exchange.get("last_7d", {}).get(horizon) if isinstance(exchange, dict) else None
    if not isinstance(part, dict):
        lines.append("📈 **Up/down calls:** couldn't load right now (not zero wins). "
                     "Press Refresh.")
    else:
        decided, correct = int(part.get("decided") or 0), int(part.get("correct") or 0)
        hit = part.get("hit_rate")
        brier, base = part.get("brier"), part.get("baseline_brier")
        benchmark = "coin flip" if base == .25 else "base-rate forecast"
        guess = (f" · vs a {benchmark}: {'ahead' if brier < base else 'behind'} "
                 f"({brier:.3f} vs {base:.3f})"
                 if isinstance(brier, (int, float)) and isinstance(base, (int, float)) else "")
        if isinstance(hit, (int, float)) and decided:
            right = f"right **{rate_or_too_few(decided, f'{hit:.1%}', what='graded')}**"
            lines.append(f"📈 **Up/down calls** — {right}\n"
                         f"({correct:,} of {decided:,}){guess}")
        else:
            lines.append("📈 **Up/down calls** — no finished results yet")
        venues, settled = int(part.get("venues") or 0), int(part.get("settled") or 0)
        lines.append(
            f"-# {settled:,} of {int(part.get('issued') or 0):,} predictions checked · "
            f"{venues or 'all'} exchange{'s' if venues != 1 else ''} · baseline model only")
        overdue = int(part.get("overdue") or 0) if "due" in part else 0
        if overdue:
            lines.append(f"⚠️ **{overdue:,} should have a result by now but don't** "
                         "(missing candle or checking is behind)")
        problems = score_consistency_problems(part)
        if problems:
            _LOG.error("Performance consistency check failed for %s %s min: %s",
                       coin, horizon, "; ".join(problems))
            lines.append("⚠️ **These numbers don't add up** (" + fit_embed_field_value(
                "; ".join(problems), budget=300)
                         + "). Don't trust them until this is fixed.")
    return lines


def _trials_sections(reports: dict, *, full: bool = False) -> dict:
    """Trial table split for the three-embed page.

    Keys: name (field name), leader (closest-to-passing line), table (the
    grouped code block), missing (the partial-read note, attached to the
    table), how_to_read (definitions + all-markets line), proving (the
    proving tier: live challengers' records as progress toward the
    qualification floors, labeled PROVING — not qualified), count (rows,
    or None when the read itself is unavailable). ``_trials_text`` joins
    them exactly as the single-embed page did.

    The section board (full=False) lists live contenders only and counts
    the retired/early-stopped rows it hides in one summary line; the
    stopped record on the same view lists those rows. (full=True, the
    retired Full-evidence mode, showed every row and hid nothing.)
    """
    from parlay_bot.discord_app import trial_board

    proving_head = ("🔬 **PROVING — not qualified**\n"
                    f"-# To qualify: {trial_board.MIN_RESULTS}+ graded outcomes, "
                    f"{trial_board.MIN_DAYS}+ days, 80%+ quote coverage, and positive "
                    "after-cost performance. Until then a model is proving, "
                    "not qualified.")
    board = reports.get("trials")
    if "trials" not in reports:
        return {"name": "🧪 Test models",
                "leader": "Trial results aren't available on this server.",
                "table": "", "missing": "", "how_to_read": "", "proving": "",
                "count": None}
    if not isinstance(board, dict) or board.get("unavailable"):
        return {"name": "🧪 Test models",
                "leader": ("⚠️ Couldn't load the trial table right now. Press Refresh; "
                           "this is a slow read, not missing results."),
                "table": "", "missing": "", "how_to_read": "",
                "proving": (proving_head + "\n⚠️ Couldn't load the proving "
                            "record right now."),
                "count": None}
    if full:
        rows = board.get("all_rows")
        if rows is None:
            rows = board.get("rows") or []
        trials_n = board.get("trials_all")
        trials_n = int(board.get("trials") or 0) if trials_n is None else int(trials_n)
        passed_n = board.get("passed_all")
        passed_n = int(board.get("passed") or 0) if passed_n is None else int(passed_n)
    else:
        rows = board.get("rows") or []
        trials_n = int(board.get("trials") or 0)
        passed_n = int(board.get("passed") or 0)
    if full and rows and not (board.get("rows") or []):
        # Owner's call (2026-11-25): this market has records on file but no
        # live trial — every family's issuance is switched off, so the
        # records are frozen and the "closest to passing" leader below
        # would promise days that can never accrue ("still needs 5 more
        # days" about a trial stopped on Nov 19). Show the paused state
        # instead of the contender table; the board returns on its own
        # when a trial resumes, and the frozen record stays on file.
        return {"name": "🧪 Test models here (0)",
                "leader": ("⏸ **Test models are paused.** No model is on trial "
                           "right now — every trial is stopped, so these "
                           "records are frozen and nothing is gaining new "
                           "results. The board comes back when trials resume."),
                "table": "", "missing": "",
                "how_to_read": (f"-# All markets: {trials_n} stopped trial "
                                f"comparison(s) on record · {passed_n} qualified · "
                                f"{int(board.get('stops') or 0)} early-stop records"),
                "proving": (proving_head + "\n⏸ Test models are paused — "
                            "nothing is accruing new results, so nothing "
                            "is proving."),
                "count": 0}
    # A stop is recorded per model/exchange/contract, not necessarily one
    # globally retired model. Distinguish live comparisons from those records.
    # The section board hides two kinds of dead rows — families cut on every
    # scope here and families whose issuance switch is off — and counts them
    # in one summary line; the stopped record on this view lists them.
    hidden = (0 if full else int(board.get("cut_here") or 0)
              + int(board.get("stopped_here") or 0))
    # Headline counts cover live comparisons only (audit B6): the
    # early-stop record count rode along in this line even though
    # stopped designs are not active trials. The stopped record on
    # this view still lists them; it just leaves the headline.
    all_markets = (f"-# All markets: {trials_n} active trial comparisons · "
                   f"{passed_n} qualified")
    if not rows:
        inactive = (f" {hidden} retired or early-stopped design(s) hidden from "
                    "active trials — they're listed in the stopped record on this view."
                    if hidden else "")
        return {"name": "🧪 Test models here (0)",
                "leader": "No active scored model comparisons here." + inactive,
                "table": "", "missing": "", "how_to_read": all_markets,
                "proving": (proving_head + "\nNo model is on trial here "
                            "right now, so nothing is proving."),
                "count": 0}
    from parlay_bot.discord_app.data_dashboard import venue_name

    venues = [venue_name(v) for v in board.get("venues") or ()]
    where = (" and ".join(venues) if 0 < len(venues) <= 3
             else f"{len(venues)} exchanges" if venues else "the judged exchange")
    # Every column of a row comes from the same exchange(s), so the
    # numbers can be read together.
    missing = ("\n-# Right % couldn't load this time (not zero); it fills in on "
               "its own." if board.get("partial") else "")
    on_baseline = any(r.gain is not None and r.gain_basis == "baseline" for r in rows)
    edge_words = ("Edge vs the baseline model (error pts) = less error than the "
                  "baseline model" if on_baseline else
                  "Edge vs market (error pts) = less error than the market price "
                  "at issuance")
    # Right % is counted on the judged exchanges only (the same scope
    # as Day/Res/Edge): a model whose recent calls were graded on other
    # exchanges shows "—" there despite a long result record, and the
    # note says so instead of leaving the dash unexplained (M6).
    right_note = ""
    if any(r.results >= trial_board.TOO_FEW and not r.calls for r in rows):
        right_note = ("\n-# Right % counts calls graded on the judged exchanges "
                      "above; a model whose calls were graded on other exchanges "
                      "shows — for Right %.")
    how_to_read = (f"-# Scored on {where} (the hourly check rotates exchanges). Day = days of "
                   f"results, Res = graded results, Right = its up/down calls that came true "
                   f"(last {trial_board.HIT_DAYS} days), {edge_words} "
                   "(+ is better; \"few\" under 20 "
                   "results; the table's group headings name the comparison). To become champion here: "
                   f"{trial_board.MIN_DAYS} days, {trial_board.MIN_RESULTS} results and a win "
                   f"after fees.{right_note}\n-# Lab: vol = volatility; RSI/MACD includes Bollinger. "
                   "Slow/steady/fast/rapid = learning speed, not accuracy.\n"
                   f"{all_markets}"
                   + (f"\n-# {hidden} retired or early-stopped design(s) hidden from "
                      "this active table — they're listed in the stopped record "
                      "on this view."
                      if hidden else ""))
    # The proving tier always reads the LIVE contenders (issuance on, not
    # cut): a frozen record is not proving, however complete the stopped
    # record below it looks.
    live = board.get("rows") or []
    contenders = [r for r in live if not r.passed]
    if contenders:
        proving = proving_head + "\n" + trial_board.proving_table(contenders)
    elif live:
        proving = proving_head + "\nEvery live test model here has qualified."
    else:
        proving = (proving_head + "\n⏸ Nothing is proving right now — no "
                   "live trial is accruing new results.")
    return {"name": f"🧪 Test models here ({len(rows)})",
            "leader": trial_board.leader_line(rows),
            "table": trial_board.table(rows),
            "missing": missing, "how_to_read": how_to_read,
            "proving": proving, "count": len(rows)}


def _trials_text(reports: dict) -> tuple[str, str]:
    """(field name, value) for every test model here."""
    sections = _trials_sections(reports)
    if not sections["table"]:
        body = sections["leader"]
        if sections["how_to_read"]:
            body += "\n" + sections["how_to_read"]
        return sections["name"], body
    body = (sections["table"] + sections["leader"] + sections["missing"] + "\n"
            + sections["how_to_read"])
    if sections.get("proving"):
        body += "\n" + sections["proving"]
    return sections["name"], body


def _contest_verdict(rows: list[dict]) -> str:
    """One plain line on where the contest stands vs Polymarket's own odds."""
    ahead = sum(1 for r in rows if r["status"] in ("ahead", "PASSED"))
    level = sum(1 for r in rows if r["status"] == "level")
    behind = sum(1 for r in rows if r["status"] == "behind")
    early = sum(1 for r in rows if r["status"] == "early")
    total = len(rows)
    if behind == total:
        return f"▼ **All {total} are behind Polymarket's own odds.**"
    if ahead == total:
        return f"▲ **All {total} are ahead of Polymarket's own odds.**"
    parts = []
    if ahead:
        parts.append(f"▲ {ahead} ahead")
    if level:
        parts.append(f"= {level} level")
    if behind:
        parts.append(f"▼ {behind} behind")
    if early:
        parts.append(f"⏳ {early} too early")
    return "**Polymarket contest:** " + " · ".join(parts) + " — vs Polymarket's own odds."


def contest_takeaway(rows: list[dict]) -> str:
    """Plain-words takeaway for the top of the contest view.

    Computed from the rows' recorded fields only: the verdict from
    the recorded pass state, and the leader (rows arrive sorted with
    the best-covered passing/ahead row first) with its recorded
    contracts, edge and after-fees result. The caveat is phrased from
    the leader's own pass state -- ahead is not a statistical pass.
    """
    from parlay_bot.discord_app import trial_board

    if not rows:
        return ""
    passed = [r for r in rows if r.get("status") == "PASSED"]
    if passed:
        verdict = f"{len(passed)} contest model(s) have statistically passed."
    else:
        verdict = "No contest model has qualified yet."
    leader = rows[0]
    name = str(leader.get("label") or leader.get("model") or "")
    name = trial_board.CONTEST_NAMES.get(name, name)
    contracts = int(leader.get("contracts") or 0)
    edge = trial_board._pts(trial_board._finite(leader.get("improvement")))
    net = trial_board._finite(leader.get("net_per_contract"))
    fees = "—" if net is None or not int(leader.get("trades") or 0) \
        else f"{net * 100:+.1f}¢"
    caveat = {
        "PASSED": "statistically passed",
        "ahead": "ahead but NOT statistically passed",
        "level": "level with the odds, not passed",
        "early": "too early to judge, not passed",
        "behind": "behind the odds, not passed",
    }.get(str(leader.get("status") or ""), "not passed")
    return (f"**Takeaway:** {verdict} Closest: {name} — {contracts:,} graded, "
            f"edge {edge}, {fees} after fees — {caveat}.")


def _contest_text(reports: dict) -> str | None:
    """The Polymarket contest table, or None when there is nothing to show."""
    from parlay_bot.discord_app import trial_board

    models = reports.get("contest")
    if not isinstance(models, list) or not models:
        return None
    rows = trial_board.contest_rows(models)
    takeaway = contest_takeaway(rows)
    # The derived verdict line leads the field (a pinned owner-facing
    # contract); the takeaway's closest-candidate detail follows it.
    return (_contest_verdict(rows) + "\n"
            + (takeaway + "\n" if takeaway else "")
            + trial_board.contest_table(rows)
            + "-# Edge vs market (error pts) = less error than Polymarket's own odds. Fees = practice "
            f"result per contract after Polymarket's fee. To qualify: "
            f"{trial_board.CONTEST_CONTRACTS} contracts and a statistical pass.")


def _health_text(coin: str, horizon: int, reports: dict, now: datetime,
                 venues: tuple[str, ...]) -> str:
    """Separate live grading activity from verified adaptive-weight changes."""
    parts: list[str] = []
    cycles = reports.get("cycles")
    heart = cycles.get("learning") if isinstance(cycles, dict) else None
    if heart is None:
        parts.append("⚠️ grading/review: no run recorded yet")
    elif heart.get("status") != "recorded":
        parts.append("grading/review: couldn't check")
    else:
        age = int((now - heart["checked_at"].astimezone(UTC)).total_seconds() // 60)
        if not heart["math_ok"] or not heart["model_review_ok"]:
            parts.append("❌ grading/review: a step failed last run")
        elif not 0 <= age <= 16:
            parts.append(f"⚠️ grading/review: last ran {_when(age)}")
        else:
            parts.append(f"✅ grading/review {_when(age)}")
    cycle = cycles.get("forecast") if isinstance(cycles, dict) else None
    if isinstance(cycle, dict) and cycle.get("status") == "recorded":
        age = int((now - cycle["checked_at"].astimezone(UTC)).total_seconds() // 60)
        parts.append(f"{'✅' if 0 <= age <= 10 else '⚠️'} predictions {_when(age)}")
    elif isinstance(cycles, dict) and cycle is None:
        parts.append("⚠️ predictions: no run recorded yet")
    feeds = reports.get("feeds")
    if isinstance(feeds, (list, tuple)) and venues:
        fresh, listed = set(), set()
        for row in feeds:
            if row.get("asset") != coin or row.get("venue") not in venues:
                continue
            listed.add(row["venue"])
            try:
                success = datetime.fromisoformat(str(row["last_success_at"]))
                candle = datetime.fromisoformat(str(row["last_candle_close"]))
                if (success.tzinfo is not None and candle.tzinfo is not None
                        and row.get("status") == "ok"
                        and timedelta(0) <= now - success.astimezone(UTC) <= timedelta(minutes=15)
                        and timedelta(0) <= now - candle.astimezone(UTC) <= timedelta(minutes=15)):
                    fresh.add(row["venue"])
            except (ValueError, TypeError, OverflowError):
                continue
        expected = listed or set(venues)
        stale = sorted(expected - fresh)
        parts.append(f"{'✅' if not stale else '⚠️'} {len(fresh)}/{len(expected)} exchanges live"
                     + (f" (behind: {fit_embed_field_value(', '.join(stale), budget=120)})" if stale else ""))
    elif "feeds" in reports:
        parts.append("feeds: couldn't check")
    coverage = reports.get("coverage")
    if isinstance(coverage, dict) and coverage.get("cycles"):
        ran, skipped = min(coverage["cycles"], 288), coverage["expired"]
        parts.append(f"{'✅' if ran >= 274 and not skipped else '⚠️'} {ran}/288 cycles in 24h"
                     + (f", {skipped:,} predictions skipped (ran late)" if skipped else ""))
    lines = [" · ".join(parts)]

    benefit = reports.get("benefit")
    if isinstance(benefit, dict):
        reason = {"supported": "beats the base-rate and coin-flip benchmarks so far",
                  "not_improving": "has not passed the base-rate and coin-flip checks",
                  "insufficient": "too early to judge"}.get(benefit.get("status"), "can't confirm")
        days = int(benefit.get("days") or 0)
        counted = int(benefit.get("targets") or 0)
        unit = "results" if horizon == 5 else f"separate {horizon_label(horizon, 'adjective')} windows"
        need = (", needs 7"
                if benefit.get("status") == "insufficient" and days < 7 else "")
        lines.append(f"**Baseline skill:** {reason} ({counted:,} {unit} over "
                     f"{days} day{'s' if days != 1 else ''}{need})")
        lines.append("**Improvement over time:** not measured by this check — it scores "
                     "the current policy over 14 days and does not compare earlier "
                     "against later results.")
    elif isinstance(benefit, TimeoutError):
        lines.append("**Baseline skill:** still calculating (a long check); "
                     "press Refresh in a minute")
    else:
        lines.append("**Baseline skill:** couldn't check right now")

    return "\n".join(lines)


# Screen reader name -> (saved-copy name, timeframe key or None for "this one").
_SAVED_NAMES = {
    "exchange": ("exchange", 0), "benefit": ("benefit", None),
    "polymarket": ("polymarket", None), "calibration": ("_calibration_record", None),
    "trials": ("_trial_board_record", None), "best": ("_best_record", 0),
    "xmarket": ("_xmarket_record", 0),
}


def _last_good(name: str, coin: str, horizon: int):
    """(value, age) of the last good copy of a failed read, or None."""
    spec = _SAVED_NAMES.get(name)
    if spec is None:
        return None
    saved_name, fixed = spec
    return screen_snapshots.last(saved_name, coin, horizon if fixed is None else fixed)


def _add_field(embed: discord.Embed, stale: dict, name: str, value: str,
               sources: tuple[str, ...]) -> None:
    """Add a section, marking it ⏳ OLD COPY when built from a saved copy."""
    ages = [stale[s] for s in sources if s in stale]
    if ages:
        when = _age_words(max(max(ages), timedelta(minutes=1)))
        name = f"{name} · ⏳ OLD COPY"
        value = f"**⏳ Old copy from {when} ago, not live.**\n{value}"
    embed.add_field(name=name, value=fit_embed_field_value(value), inline=False)


def _cycle_coverage(market: object) -> dict | None:
    """How many of the last 24 hours' 5-minute prediction cycles really ran."""
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    try:
        with market.store.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cycles, COALESCE(SUM(target_expired), 0) AS expired, "
                "COALESCE(SUM(issued_forecasts), 0) AS issued "
                "FROM perp_forward_cycle_diagnostics WHERE checked_at>=?",
                (since,),
            ).fetchone()
        return {"cycles": int(row["cycles"] or 0), "expired": int(row["expired"] or 0),
                "issued": int(row["issued"] or 0)}
    except Exception:  # noqa: BLE001 - optional context line, never blocks the page
        _LOG.warning("Performance cycle coverage read unavailable")
        return None




def _crypto_preview_headline(snapshot: TargetSnapshot | None) -> str:
    """One honest line for the crypto page preview.

    The old fallback ("NO CURRENT SIGNAL • Preview pending") made every
    no-forecast state read as a broken bot. target_snapshot already
    distinguishes the states; this maps each one to its own line instead
    of discarding that detail. The preview path deliberately does NOT
    query feed health itself — it must never wait on the contended pool —
    so a stale feed surfaces here as "no current forecast", with the
    per-venue staleness detail staying on the Feeds page, which already
    shows last_success per venue.
    """
    if snapshot is None:
        return "Preview timed out — Get Signal checks live"
    if snapshot.probability is not None:
        # Product pass (2026-11-19): a lean that is not a qualified call
        # never leads with its direction. Below the watch line there is
        # no edge to show; an unproven model has no call to show. The
        # lean itself stays on the full card, labelled — it just is not
        # the headline.
        if snapshot.status == "weak_model":
            return (
                f"NO EDGE — no qualified call (leans {snapshot.direction} "
                f"{snapshot.probability:.1%} raw, below the watch line)"
            )
        if snapshot.status == "unqualified_model":
            return (
                f"NO QUALIFIED CALL — model not proven (leans "
                f"{snapshot.direction} {snapshot.probability:.1%} raw)"
            )
        return (
            f"{snapshot.direction} lean • raw "
            f"{snapshot.probability:.1%} ({model_strength(snapshot.probability)})"
        )
    if snapshot.status == "tied":
        return "No directional call — model tied"
    if snapshot.status == "no_forecast":
        return "No current forecast — markets being collected"
    if snapshot.status == "collector_down":
        return "Collector unavailable — signals paused"
    if snapshot.status == "feed_error":
        return "Feed check failed — Get Signal verifies live"
    return snapshot.detail



def crypto_snapshot_card(
    snapshot: TargetSnapshot | None, *, asset: str, horizon: int,
    checked_at: datetime | None = None,
) -> discord.Embed:
    """Compact four-tile Discord model card without fabricated financial stats.

    Snapshot.price is the MODEL'S REFERENCE CANDLE, not a current order-book
    quote or the Polymarket settlement strike. A complete venue-matched signal
    check is needed for the actual bid/ask and the measured 7-day hit rate.
    """
    stamp = checked_at or datetime.now(UTC)
    # D1(a): a sub-threshold lean (weak_model) or an unqualified model
    # (unqualified_model) is still a displayable prediction. The WATCH
    # verdict is unchanged; only the card's display widens.
    current = (
        snapshot is not None
        and snapshot.status in ("ok", "weak_model", "unqualified_model")
        and snapshot.asset == asset and snapshot.horizon_minutes == horizon
        and snapshot.ends_at is not None and snapshot.ends_at > stamp
        and snapshot.issued_at is not None and snapshot.issued_at <= stamp
        and snapshot.direction in ("UP", "DOWN")
    )
    # Product pass (2026-11-19): the title leads with the direction only
    # for an evidence-qualified snapshot. A sub-threshold lean is NO EDGE
    # and an unproven model's lean is NO QUALIFIED CALL; both leans stay
    # visible in the Strength tile with their not-a-call labels.
    if not current:
        status = "WAIT • NO SIGNAL"
    elif snapshot.status == "weak_model":
        status = "NO EDGE • NO CALL"
    elif snapshot.status == "unqualified_model":
        status = "NO QUALIFIED CALL"
    else:
        status = f"{snapshot.direction} LEAN • RESEARCH ONLY"
    embed = discord.Embed(
        title=f"{ASSET_NAMES.get(asset, asset)} • {horizon} min | {status}",
        description=(
            "Exchange-candle model issued "
            + discord.utils.format_dt(snapshot.issued_at, style="R")
            + ". This is not a Polymarket win prediction."
            if current else
            "**No verified current direction.** "
            + (
                "The previous forecast has expired; checking for a new window."
                if snapshot is not None and snapshot.status == "ok"
                else _crypto_preview_headline(snapshot)
            )
        ),
        color=discord.Color.orange(),
    )
    digits = 4 if asset == "XRP" else 2
    price = (
        f"${snapshot.price:,.{digits}f}\n"
        f"Reference candle • {snapshot.venue}"
        if current and snapshot.price is not None else "Unavailable"
    )
    expiry = (
        discord.utils.format_dt(snapshot.ends_at, style="R")
        if current else "No live window"
    )
    strength = "Unverified"
    if current and snapshot.probability is not None:
        strength = (
            f"{snapshot.probability:.1%} raw score\n"
            f"{model_strength(snapshot.probability)}"
            + (
                f" • {snapshot.training_evaluated} walk-forward examples"
                if snapshot.training_evaluated else ""
            )
        )
        if snapshot.status == "weak_model":
            below = below_line_label({
                "direction": snapshot.direction,
                "probability": snapshot.probability,
                "confidence_pct": round(snapshot.probability * 100),
            })
            if below is not None:
                strength += f"\n{below}"
        elif snapshot.status == "unqualified_model":
            strength += "\nNot a qualified call: not enough proof yet"
        lean = (
            {"probability": snapshot.live_lean_probability,
             "as_of": snapshot.live_lean_as_of}
            if snapshot.live_lean_probability is not None else None
        )
        lean_text = lean_short(lean)
        strength += (
            f"\nLive lean: {lean_text}"
            if lean_text is not None
            else "\nLive lean unavailable — data stale"
        )
    fields = (
        ("💰 Reference price", price),
        ("⏱️ Expires", expiry),
        ("⚡ Strength", strength),
        ("📊 Accuracy", ("Refresh Signal checks the same-venue 7-day "
         "graded record and its sample size")),
    )
    for index, (heading, value) in enumerate(fields):
        embed.add_field(name=heading, value=value, inline=True)
        # Match the supplied rival_ui.py: three Discord inline fields per
        # row, with a blank third tile creating two visible columns.
        if index in (1, 3):
            embed.add_field(name="\u200b", value="\u200b", inline=True)
    embed.set_footer(
        text="Research only. No real trades. · Reference candle ≠ live bid/ask · "
             "Raw model score ≠ measured accuracy",
    )
    return embed


def _kalshi_series_lines(by_series) -> list[str]:
    """Per-series Kalshi gate progress, most outcomes first.

    Approval is per series (count, days, error gain, calibration, daily
    lower bound, no legacy settlements — kalshi_forward's own gate), so
    this is the lead Kalshi evidence; the pooled cross-series number can
    never qualify anything and stays a footnote. Reads the summary's
    saved per-series evidence only — no leg is recomputed here.
    """
    if not isinstance(by_series, dict) or not by_series:
        return []
    from parlay_bot.perpetuals.kalshi_forward import MIN_DAYS as _K_DAYS
    from parlay_bot.perpetuals.kalshi_forward import MIN_PROSPECTIVE as _K_MIN

    ordered = sorted(by_series.items(),
                     key=lambda kv: -int(kv[1].get("count") or 0))
    lines = []
    for series, data in ordered[:6]:
        gain = data.get("brier_gain")
        gain_text = (f"error gain {gain:+.3f}" if isinstance(gain, (int, float))
                     else "error gain —")
        state = ("✅ research gate passed" if data.get("research_gate_passed")
                 else "gate not passed yet")
        lines.append(f"**{series}**: {int(data.get('count') or 0)}/{_K_MIN} outcomes · "
                     f"{int(data.get('days') or 0)}/{_K_DAYS} days · {gain_text} · {state}")
    if len(ordered) > 6:
        lines.append(f"+{len(ordered) - 6} more series")
    return lines


class GuidedHome(discord.ui.View):
    """One private menu; real actions are wired to existing authoritative services."""

    def __init__(
        self, *, owner_id: int, location: LocationOnboardingService,
        builder: ParlayBuilder, collector: CurrentBoardCollector | None,
        refresh_sports: Callable[[], str] | None = None,
        market: PerpetualMarketStore | None, targets: DirectionTargetService,
        paper: PaperLedger, quotes: PublicBestQuoteClient,
        profit: ProspectiveQuoteProfitMonitor | None,
        research_factory: Callable[[int], discord.ui.View] | None = None,
        stream_shadow: StreamShadowLedger | None = None,
        multi: MultiExchangeResearch | None = None,
        venues: tuple[str, ...] = (),
        auto_hunt: AutoHuntService | None = None,
        call_board: object | None = None,
        training_status: Callable[[str, int], dict] | None = None,
        polymarket_status: Callable[[str, int], dict] | None = None,
        contest_models: Callable[[str, int], list[dict] | None] | None = None,
        dkex_status: Callable[[], dict] | None = None,
        kalshi: KalshiCryptoBrowser | None = None,
        kalshi_status: Callable[..., dict] | None = None,
        cdna_personal: CDNAPersonalReader | None = None,
    ) -> None:
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.location = location
        self.builder = builder
        self.collector = collector
        self.refresh_sports = refresh_sports
        self.market = market
        self.targets = targets
        self.auto_hunt = auto_hunt
        self.call_board = call_board
        self.paper = paper
        self.quotes = quotes
        self.profit = profit
        self.stream_shadow = stream_shadow
        self.multi = multi
        self.venues = venues
        self.research_factory = research_factory
        self.training_status = training_status
        self.polymarket_status = polymarket_status
        self.contest_models = contest_models
        self.dkex_status = dkex_status
        self.kalshi = kalshi
        self.kalshi_status = kalshi_status
        self.cdna_personal = cdna_personal
        self._kalshi_refresh = False
        self.live_source: str | None = None
        self.page = "home"
        self.back_stack: list[str] = []
        self.coin = "BTC"
        self.horizon = 5
        self.performance_section = "overview"
        self._performance_refresh = False
        self.risk = RiskMode.BALANCED
        self.slip = None
        self.note: str | None = None
        self._redraw_lock = asyncio.Lock()
        # Shared across rendered generations to prevent a slow old forecast
        # from overwriting a newer coin selection or Home navigation.
        self._render_revision = {"value": 0}
        self._live_completion = {"task": None}
        self._buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "That is a private menu. Use /rival to start your own.", ephemeral=True,
        )
        return False

    def _add(self, title: str, action: str, row: int, emoji: str | None = None,
             primary: bool = False) -> None:
        self.add_item(_Button(title, action, row, emoji, primary))

    def _buttons(self) -> None:
        self.clear_items()
        p = self.page
        if p == "home":
            # Cleanup (Nov 11): five tiles, one per job. Sports and Help
            # moved to More; the live panel lives in Markets and Tracking.
            for title, action, row, emoji in (
                ("Markets", "crypto-desk", 0, "📈"),
                ("Bot Performance", "performance", 0, "📊"),
                ("Tracking", "hunt", 1, "🔔"),
                ("Practice", "practice", 1, "💵"),
                ("More", "advanced", 2, "⚙️"),
            ):
                self._add(title, action, row, emoji, action == "crypto-desk")
        elif p == "discover":
            self._add("Crypto", "crypto-desk", 0, "📈", True)
            self._add("Practice", "practice", 0, "💵")
        elif p == "crypto-desk":
            self.add_item(_Market(self.live_source))
            self.add_item(_Coin(self.coin, row=1))
            if self.live_source != "kalshi":
                self.add_item(_PolymarketHorizon(
                    self.horizon, row=2, market=self.live_source or "polymarket",
                ))
            if self.live_source == "polymarket":
                self._add("Contract Call", "desk-call", 3, "🎯", True)
                self._add("Track Market", "desk-track", 3, "🔔")
                self._add("Live Panel", "live-poly", 4, "📡")
                self._add("Post Live Calls", "call-board", 4, "📣")
            elif self.live_source == "exchange":
                self._add("Exchange Call", "desk-call", 3, "🎯", True)
                self._add("Follow Forecast", "desk-track", 3, "🔔")
                self._add("Post Live Calls", "call-board", 4, "📡")
            elif self.live_source == "kalshi":
                self._add("Check Kalshi Contracts", "desk-call", 3, "🔎", True)
                self._add("Post Live Calls", "call-board", 4, "📡")
            elif self.live_source == "draftkings":
                self._add("Find My Coin", "cdna-auto", 3, "🔎", True)
                self._add("Check CDNA Quote", "cdna-quote", 3, "💱")
                self.add_item(discord.ui.Button(
                    label="DraftKings",
                    url="https://predictions.draftkings.com/en",
                    row=4,
                ))
        elif p == "sports":
            self._add("Choose State", "state", 0, "🗺️")
            self._add("Enter ZIP", "zip", 0, "📍")
            self._add("Refresh Odds", "refresh", 0, "🔄")
            self._add("Choose My Picks", "manual", 1, "🎟️", True)
            self._add("Auto-Suggest 3", "slip", 1, "🎲")
        elif p == "slip":
            self._add("Lower Risk", "lower", 0, "🛡️")
            self._add("Balanced", "balanced", 0, "⚖️")
            self._add("Higher Payout", "aggressive", 0, "🎯")
            self._add("Try Again", "slip", 1, "🔄")
        elif p in ("crypto", "forecast", "quote"):
            self.add_item(_Coin(self.coin))
            self.add_item(_Horizon(self.horizon))
            self._add("Refresh Forecast" if p == "forecast" else "Get Signal",
                      "forecast", 2, "🔄" if p == "forecast" else "🎯", True)
            self._add("Watch Forecast", "follow", 2, "🔔")
            self._add("Market/Accuracy", "crypto-desk", 3, "📊")
        elif p == "live":
            self.add_item(_Coin(self.coin))
            if self.live_source == "polymarket":
                self.add_item(_PolymarketHorizon(self.horizon))
                self._add("Show DM Panel", "poly-start", 2, "📡", True)
                self._add("Stop Tracking", "poly-stop", 2, "🔕")
                self._add("Refresh", "live", 2, "🔄")
            elif self.live_source == "kalshi":
                self._add("Refresh Kalshi", "kalshi-refresh", 2, "🔄", True)
            self._add("Analysis & Markets", "crypto-desk", 3, "📊")
        elif p == "hunt":
            # Opt-in channel calls keep raw model directions visible without
            # reviving retired DM alert spam or creating unproven trade calls.
            self._add("Live Panel", "live-poly", 0, "📡", True)
            self._add("Follow Forecast", "crypto", 0, "🎯")
            if self.research_factory is not None:
                self._add("Track Next", "track-forward", 1, "🗒️")
                self._add("Watch Models", "watch-models", 1, "🧪")
            self._add("Toggle Call DMs", "hunt-poly", 1, "📲")
            self._add("Customize Call DMs", "hunt-customize", 1, "⚙️")
            if self.call_board is not None:
                self._add("Post Live Calls", "call-board", 2, "📣", True)
                self.add_item(_Coin(self.coin, row=3))
            self._add("Stop All", "stop-all", 2, "🛑")
        elif p == "kalshi":
            self._add("Analysis & Markets", "crypto-desk", 0, "📊", True)
        elif p == "hunt-tools":
            self._add("Notifications", "hunt", 0, "🔔", True)
        elif p == "practice":
            self.add_item(_Coin(self.coin))
            self._add("Practice Buy $25", "buy", 1, "📈", True)
            self._add("Practice Sell $25", "sell", 1, "📉")
            self._add("Close Trade", "close", 2, "✅")
            self._add("Set Balance", "funds", 2, "💵")
            self._add("My Practice Results", "results", 3, "📊")
        elif p == "results":
            self._add("Back to Practice", "practice", 0, "💵", True)
        elif p == "performance":
            self.add_item(_Coin(self.coin, row=0))
            self.add_item(_Horizon(self.horizon, row=1))
            self.add_item(_PerformanceSection(self.performance_section))
            self._add("Refresh", "performance", 3, "🔄", True)
            if self.research_factory is not None:
                self._add("Research", "research", 3, "🔬")
                self._add("Track Next", "track-forward", 3, "🎯")
            # Menu untangle Phase 3: the After-Cost Check and Full
            # evidence buttons are cut — the after-cost verdict is a
            # permanent line on the Models view and every Full-evidence
            # fact has its one home on a section now.
        elif p == "help":
            self._add("Markets", "crypto-desk", 0, "📈", True)
            self._add("Bot Performance", "performance", 0, "📊")
            self._add("Tracking", "hunt", 1, "🔔")
            self._add("Practice", "practice", 1, "💵")
            self._add("More", "advanced", 2, "⚙️")
        elif p == "advanced":
            # More: everything that isn't one of the five Home jobs.
            if self.research_factory is not None:
                self._add("Research", "research", 0, "🔬", True)
            self._add("Sports", "sports", 0, "🏆")
            self._add("Help", "help", 1, "❓")
            self._add("API Limits", "api-limits", 1, "🔒")
            self._add("Manual Price Target", "target", 2, "🎯")
        if p != "home":
            self._add("Home", "home", 4, "🏠")
            self._add("Back", "back", 4, "↩️")

    def navigate(self, page: str) -> None:
        if page in ("feeds", "trust"):
            self.performance_section = "health"
            page = "performance"  # Legacy diagnostic buttons open the matching panel.
        if page == self.page:
            return
        if page == "home":
            self.back_stack.clear()
        else:
            self.back_stack.append(self.page)
            self.back_stack = self.back_stack[-12:]
        self.page = page
        if page in ("live", "crypto-desk") and self.horizon not in (5, 15, 60):
            self.horizon = 5
        self.note = None

    async def _refresh_odds(self) -> str:
        if self.refresh_sports is not None:
            return self.refresh_sports()
        return "Automatic sportsbook refresh unavailable. No new odds confirmed."

    async def render(self) -> discord.Embed:
        p = self.page
        if p == "home":
            embed = discord.Embed(
                title="RivaL | Betting Genie",
                description=(
                    "Look at crypto and sports markets, see how often the bot's "
                    "predictions were right, or practice with pretend money.\n"
                    "Only you can see this. No real bets or trades are ever placed."
                ), color=discord.Color.blurple(),
            )
        elif p == "crypto-desk":
            market = self.live_source
            selected = MARKET_NAMES.get(market, "Not selected")
            embed = discord.Embed(
                title=f"📊 RivaL | Crypto Analysis • {self.coin}",
                description=(
                    "**Choose the platform you actually use.**\n"
                    "Event contracts and leveraged futures have different "
                    "rules, prices, and prediction results.\n"
                    f"**Selected market:** {selected}"
                ),
                color=discord.Color.blurple(),
            )
            if market is None:
                embed.add_field(
                    name="Start here",
                    value=fit_embed_field_value(
                        "**Polymarket:** Crypto UP/DOWN event contracts.\n"
                        "**Crypto Perpetuals:** Long/short BTC, ETH, SOL, etc. "
                        "on exchanges like Hyperliquid, Binance Futures and OKX. "
                        "**Not DraftKings.**\n"
                        "**Kalshi:** Separate YES/NO event contracts; browse only.\n"
                        "**DraftKings Predictions:** NOT connected. Owner-only "
                        "CDNA public quote reference, and independent RivaL AI "
                        "on exchange data; no confirmed contract match.\n"
                        "**DraftKings Sportsbook:** Sports odds and championship "
                        "futures belong under **Sports**, not Crypto Perpetuals."
                    ), inline=False,
                )
            elif market == "kalshi":
                progress = (
                    "No validated Kalshi-specific RivaL model yet. "
                    "Real market outcomes are being collected where supported."
                )
                if self.kalshi_status is not None:
                    try:
                        evidence = await asyncio.wait_for(
                            asyncio.to_thread(
                                self.kalshi_status, asset=self.coin,
                            ), timeout=1.1,
                        )
                        count = evidence["candidate_forward_resolved"]
                        candidate = evidence["candidate_brier"]
                        market_baseline = evidence["kalshi_quote_baseline_brier"]
                        # The pooled cross-series number is demoted to a
                        # footnote: pooling can never qualify anything
                        # (approval is per series), so it must not sit in
                        # the progress list as if it were a gate measure.
                        comparison = (
                            f"-# Cross-series pooled Brier (display only — pooled "
                            f"numbers can never qualify a model; approval is per "
                            f"series): {candidate:.4f}; pooled quote baseline: "
                            f"{market_baseline:.4f}"
                            if candidate is not None and market_baseline is not None
                            else "No independent model-vs-Kalshi outcome comparison yet."
                        )
                        series_lines = _kalshi_series_lines(evidence.get("by_series"))
                        series_block = (
                            "\n**Per-series gate progress** (the only numbers "
                            "that can qualify a series):\n" + "\n".join(series_lines)
                            if series_lines else "")
                        progress = (
                            "No validated Kalshi-specific RivaL model yet.\n"
                            f"Recorded Kalshi markets: **{evidence['observed']}**\n"
                            f"Book-verified market records: **{evidence['book_verified_observed']}**\n"
                            f"Shadow weight updates (legacy may be included): **{evidence['trained_labels']}**\n"
                            f"Legacy summary-price settlements excluded: "
                            f"**{evidence['legacy_unverified_settlements']}**\n"
                            f"Book-backed forward outcomes: **{count}**"
                            f"{series_block}\n"
                            "Research only. Model approval requires prospective "
                            "evidence and verified after-fee advantage.\n"
                            f"{comparison}"
                        )
                    except Exception:  # noqa: BLE001
                        _LOG.exception("Kalshi forward evidence unavailable")
                        progress = (
                            "Could not read Kalshi model evidence. "
                            "This is not proof the Kalshi public feed is offline."
                        )
                embed.add_field(
                    name=f"🎯 Kalshi model validation • {self.coin}",
                    value=fit_embed_field_value(progress), inline=False,
                )
                embed.add_field(
                    name="Next action",
                    value="**Check Kalshi Contracts** to see matched live quotes, "
                          "and published settlement rules. Research only.",
                    inline=False,
                )
            elif market == "draftkings":
                embed.add_field(
                    name="DraftKings Predictions • NOT CONNECTED (references only)",
                    value=fit_embed_field_value(
                        f"**Coin:** {self.coin} • **Exchange research window only (not contract expiry):** "
                        f"{self.horizon}m\n"
                        "**Find My Coin:** Automatically find public CDNA candidates; "
                        "CDNA and DraftKings contracts are NOT automatically the same.\n"
                        "**Check CDNA Quote:** One owner-only personal reference; "
                        "no automatic feed, saved provider data, or orders.\n"
                        "**No verified DraftKings live price feed, contract-specific "
                        "trained model, or settled prediction statistics yet.** "
                        "Use DraftKings' own listed strike, settlement terms, "
                        "fees, and executable quote before a decision."
                    ), inline=False,
                )
                if self.dkex_status is not None:
                    try:
                        records = await asyncio.wait_for(
                            asyncio.to_thread(self.dkex_status), timeout=1.2,
                        )
                        count = int(records.get("daily_reports") or 0)
                        observed = int(records.get("settled_contract_rows") or 0)
                        evidence = (
                            f"**{count}** locally imported DKeX daily files; "
                            f"**{observed}** settlement rows. "
                            "Source identity still needs independent verification. These are delayed reports, not live contract odds "
                            "or verified forward model wins."
                            if count else
                            "No DKeX daily files have been "
                            "imported by RivaL yet. Public daily market and "
                            "settlement reports exist; real-time actionable "
                            "contract data is still not connected."
                        )
                    except Exception:  # noqa: BLE001
                        _LOG.exception("DKeX research evidence read failed")
                        evidence = (
                            "Could not read local DKeX public report records. "
                            "No live DraftKings model or odds are being assumed."
                        )
                    embed.add_field(
                        name="DKeX public research evidence",
                        value=evidence, inline=False,
                    )
                embed.add_field(
                    name="Two different DraftKings products",
                    value=(
                        "**Sportsbook/Casino app:** Sports wagers and "
                        "long-term sports futures.\n"
                        "**DraftKings Predictions:** A separate event-contract "
                        "trading product with its own wallet. Neither is "
                        "a Binance/Hyperliquid-style crypto perpetual."
                    ), inline=False,
                )
            elif market == "exchange":
                embed.add_field(
                    name="Crypto perpetual futures",
                    value=(
                        "These are exchange-price forecasts for leveraged futures, "
                        "**not** matched Polymarket, Kalshi, or DraftKings contracts.\n"
                        "**Exchange Call** requests a live research signal; "
                        "**Follow Forecast** tracks one forecast.\n"
                        "Use **Home → Bot Performance → Crypto Perpetuals** "
                        "for the actual forward score, denominator, and learning record."
                    ),
                    inline=False,
                )
            elif market == "polymarket":
                embed.add_field(
                    name="Exact Polymarket contracts",
                    value=(
                        "**Contract Call** checks the currently listed "
                        "Up/Down contract and its genuine quote.\n"
                        "**Track Market** updates one DM when meaningful changes happen.\n"
                        "Use **Home → Bot Performance → Polymarket** for "
                        "settled contract forecasts, model scores, and "
                        "how many outcomes the model has learned from."
                    ),
                    inline=False,
                )
        elif p == "discover":
            embed = discord.Embed(
                title="RivaL | Start Here",
                description="Open Crypto for verified markets or Practice for pretend trades.",
                color=discord.Color.blurple(),
            )
        elif p in ("live", "kalshi"):
            source = self.live_source if p == "live" else "kalshi"
            if source == "polymarket":
                service = getattr(
                    getattr(self.auto_hunt, "bot", None),
                    "polymarket_board", None,
                )
                tracker = None
                if service is not None:
                    try:
                        tracker = await asyncio.wait_for(
                            asyncio.to_thread(service.store.get, str(self.owner_id)),
                            timeout=0.7,
                        )
                    except Exception:  # noqa: BLE001
                        _LOG.info("Tracker status unavailable")
                if tracker is not None:
                    tracking = (
                        "ON • A single live DM panel updates this market"
                        if tracker.asset == self.coin and tracker.horizon == self.horizon
                        else f"ON • Tracking {tracker.asset} {tracker.horizon}m instead"
                    )
                    channel_id = str(getattr(tracker, "channel_id", ""))
                    message_id = str(getattr(tracker, "message_id", ""))
                    if channel_id.isdecimal() and message_id.isdecimal():
                        tracking += (
                            "\n[Open your live DM panel]"
                            f"(https://discord.com/channels/@me/{channel_id}/{message_id})"
                        )
                    tracking += "\nUse Show DM Panel to bring it to the bottom of your chat."
                else:
                    tracking = "OFF • Use Show DM Panel to create your updating card."
                cached = None
                if service is not None and callable(getattr(service, "preview", None)):
                    try:
                        cached = await service.preview(self.coin, self.horizon)
                    except Exception:  # noqa: BLE001
                        _LOG.info("Exact Polymarket preview unavailable")
                board, call = cached if cached is not None else (None, None)
                lookup = getattr(service, "_league_entry", None)
                entry = (lookup(self.coin, self.horizon, board.current_quote if board else None)
                         if callable(lookup) else None)
                formula = getattr(service, "formula", None)
                reading = (formula.latest.get(board.current.slug)
                           if formula is not None and board is not None and board.current is not None
                           else None)
                desk_cache = getattr(service, "_desk_cache", None)
                desk_call = (desk_cache.get((self.coin, self.horizon))
                             if isinstance(desk_cache, dict) else None)
                state_cache = getattr(service, "_desk_state_cache", None)
                desk_state = (state_cache.get((self.coin, self.horizon))
                              if isinstance(state_cache, dict) else None)
                embed = live_polymarket_embed(
                    board, call, asset=self.coin, horizon=self.horizon,
                    league=entry, formula=reading, desk_call=desk_call,
                    desk_state=desk_state,
                )
                embed.add_field(name="🔔 Your tracking", value=tracking, inline=False)
            elif source == "kalshi":
                embed = discord.Embed(
                    title=f"🔎 Kalshi | {self.coin}",
                    description=(
                        "**Live Kalshi contract analysis.** Only matched Kalshi "
                        "prices and frozen research are shown. No approved "
                        "Kalshi model or executable trade recommendation."
                    ),
                    color=discord.Color.orange(),
                )
                if self.kalshi is None:
                    embed.add_field(name="Verified markets", value="Kalshi browser unavailable.")
                else:
                    try:
                        found = await asyncio.wait_for(
                            self.kalshi.browse(
                                self.coin, refresh=self._kalshi_refresh,
                            ), timeout=3.5,
                        )
                        self._kalshi_refresh = False
                        if not found.markets:
                            embed.add_field(
                                name="Verified markets",
                                value="No matching open contract. No Polymarket substitution.",
                                inline=False,
                            )
                        for item in found.markets[:2]:
                            yes = f"USD {item.yes_ask:.2f}" if item.yes_ask is not None else "unverified"
                            no = f"USD {item.no_ask:.2f}" if item.no_ask is not None else "unverified"
                            quote_context = (
                                "Executable depth not verified. No entry-price "
                                "or prediction evidence may be inferred."
                            )
                            if (
                                item.quote_source == "orderbook"
                                and item.yes_ask is not None
                                and item.no_ask is not None
                            ):
                                both = item.yes_ask + item.no_ask
                                quote_context = (
                                    f"For a standard $1 payout, YES needs >{item.yes_ask:.0%} wins; "
                                    f"NO needs >{item.no_ask:.0%} wins to break "
                                    f"even before fees. Both asks total ${both:.2f}. "
                                    "These are price thresholds, NOT forecasts. "
                                    f"Top available contracts: YES {item.yes_ask_size:g}; "
                                    f"NO {item.no_ask_size:g}. "
                                    "Quotes can change before an actual fill."
                                )
                            research_context = (
                                "No independently validated Kalshi forecast for "
                                "this contract. Historical summary quotes are "
                                "not accepted as executable book evidence."
                            )
                            try:
                                shadow = await asyncio.wait_for(
                                    self.kalshi.contract_research(
                                        asset=self.coin, market=item,
                                        observed_at=found.checked_at,
                                    ),
                                    timeout=0.9,
                                )
                                if shadow and shadow["candidate_yes"] is not None:
                                    research_context = (
                                        "EXPERIMENTAL shadow P(YES): "
                                        f"{shadow['candidate_yes']:.1%} "
                                        f"(based on {shadow['candidate_training_labels']} "
                                        "previous settled labels in this exact "
                                        "series). NOT validated or approved; "
                                        "not a trading call."
                                    )
                                if shadow:
                                    proof = shadow.get("execution_evidence") or {}
                                    state = proof.get("status")
                                    if state == "fee_metadata_verified_paper_estimate":
                                        yes_fee = (proof.get("yes_paper_fee") or {}).get(
                                            "estimated_model_fee_usd")
                                        no_fee = (proof.get("no_paper_fee") or {}).get(
                                            "estimated_model_fee_usd")
                                        fees = (f"YES fee ~${yes_fee:.4f}; NO fee ~${no_fee:.4f} "
                                                "per 10 shares. "
                                                if yes_fee is not None and no_fee is not None
                                                else "")
                                        research_context += (
                                            "\nExact event fee schedule captured. "
                                            + fees + "Still paper only; no filled trade."
                                        )
                                    elif state == "fee_schedule_unverified":
                                        research_context += (
                                            "\nBook timing/depth recorded; exact "
                                            "contract fees still unverified."
                                        )
                                    elif state == "insufficient_top_book_depth":
                                        research_context += (
                                            "\nInsufficient quoted depth for "
                                            "10 contracts; no executable edge."
                                        )
                                    elif state:
                                        research_context += (
                                            "\nExecution proof incomplete; "
                                            "no after-fee edge verified."
                                        )
                            except (TimeoutError, ValueError, TypeError, RuntimeError):
                                research_context = (
                                    "Kalshi research ledger unavailable; "
                                    "no forecast was substituted."
                                )
                            embed.add_field(
                                name=fit_embed_field_value(item.title, budget=140),
                                value=fit_embed_field_value(
                                    f"{item.ticker} • closes "
                                    f"{discord.utils.format_dt(item.close_time, style='R')}\n"
                                    f"YES ask: {yes} • NO ask: {no}\n"
                                    f"{quote_context}\n"
                                    f"{research_context}\n"
                                    f"Rule: {fit_embed_field_value(item.rules, budget=140)}"
                                ), inline=False,
                            )
                    except (TimeoutError, ValueError, TypeError):
                        embed.add_field(
                            name="Verified markets", value="Kalshi feed unavailable.",
                            inline=False,
                        )
            else:
                embed = discord.Embed(
                    title="Choose Your Market",
                    description="Select a market in Crypto Analysis before requesting a call.",
                    color=discord.Color.orange(),
                )
        elif p in ("hunt", "hunt-tools"):
            tracker = getattr(getattr(self.auto_hunt, "bot", None),
                              "polymarket_board", None)

            async def current(read):
                if read is None:
                    return None
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(read, str(self.owner_id)), timeout=0.9,
                    )
                except Exception:  # noqa: BLE001
                    return "unknown"

            market = await current(tracker.store.get if tracker else None)
            exchange = await current(self.targets.store.get if self.targets else None)
            prefs = await current(
                self.auto_hunt.store.preferences if self.auto_hunt else None
            )
            hunt_store = self.auto_hunt.store if self.auto_hunt else None
            hunt_enabled = await current(
                getattr(hunt_store, "enabled", None) if hunt_store else None
            )
            hunt_tiers = await current(
                getattr(hunt_store, "tiers", None) if hunt_store else None
            )
            if hunt_enabled == "unknown" or hunt_tiers == "unknown":
                call_dm_line = "Checking…"
            elif (
                hunt_enabled and isinstance(hunt_tiers, dict)
                and hunt_tiers.get("polymarket")
            ):
                call_dm_line = (
                    "ON — the engine's window calls and the price-target "
                    "calls, filtered by your Customize picks"
                )
            else:
                call_dm_line = "OFF — Toggle Call DMs turns them on"
            # Nov 11 audit: "Old alert preferences unavailable" confused new
            # users; the retired price-shift alerts are only worth a line for
            # someone who had them.
            legacy = ("Legacy price-shift alerts have been retired."
                      if prefs is not None else "")

            def status(value):
                if value == "unknown":
                    return "Checking…"
                return "ON" if value is not None else "OFF"

            watcher = getattr(getattr(self.auto_hunt, "bot", None), "model_watch", None)
            watches = await current(
                (lambda owner: len(watcher._rows(owner))) if watcher is not None else None)
            watch_line = ("Checking…" if watches == "unknown"
                          else f"{watches} post{'s' if watches != 1 else ''}"
                          if isinstance(watches, int) else "OFF")
            embed = discord.Embed(
                title="🔔 Tracking",
                description=(
                    "Everything that updates by itself, in one place.\n\n"
                    f"📡 **Live Polymarket panel:** {status(market)}\n"
                    f"🎯 **Followed exchange forecast:** {status(exchange)}\n"
                    f"🧪 **Model watch posts:** {watch_line}\n"
                    f"📲 **Call DMs:** {call_dm_line}\n"
                    + (f"-# {legacy}\n" if legacy else "") + "\n"
                    + "Each one updates a single message; no notification spam. "
                    "**Toggle Call DMs** switches the Polymarket call DMs; "
                    "**Customize Call DMs** picks the coins, windows, side "
                    "and price cap they follow. "
                    "**Track Next** records RivaL's next calls for your "
                    "own scorecard. **Watch Models** opens the model picker: compare "
                    "them, then **Watch live**. **Stop All** cancels your personal "
                    "updates (model watch posts have their own Stop button)."
                ),
                color=discord.Color.blurple(),
            )
        elif p == "sports":
            # Browsing the sports menu is not a bet recommendation. In
            # particular, do not run the expensive positive-edge builder here.
            embed = discord.Embed(
                title="🏆 Sports & Odds",
                description=(
                    "**Browse games and compare sportsbook prices.**\n"
                    "Choose My Picks to browse available selections.\n"
                    "Auto-Suggest 3 checks for qualifying recommendations; "
                    "it may return PASS when no positive edge is verified.\n\n"
                    "Odds refresh in the background. No bet is placed."
                ),
                color=discord.Color.blurple(),
            )
            try:
                saved = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.location.get_saved, platform="discord",
                        user_id=str(self.owner_id),
                    ),
                    timeout=2,
                )
                embed.add_field(
                    name="Your State",
                    value=saved.state_name if saved is not None else
                          "Not set • Choose State or Enter ZIP",
                    inline=False,
                )
            except TimeoutError:
                embed.add_field(
                    name="Your State",
                    value="Checking saved state • Choose State if needed",
                    inline=False,
                )
            embed.add_field(
                name="Model research scope",
                value=SPORTS_MODEL_SCOPE_TEXT,
                inline=False,
            )
            if self.collector is not None:
                try:
                    last = await asyncio.wait_for(
                        asyncio.to_thread(self.collector._last_refresh),
                        timeout=2,
                    )
                    updating = self.collector._lock.locked()
                    if last is None:
                        status = ("Updating odds in background" if updating
                                  else "No completed odds refresh yet")
                    else:
                        age = max(0, int((datetime.now(UTC) - last).total_seconds() // 60))
                        status = f"Last checked {age} min ago"
                        if updating:
                            status += " • Updating in background"
                        elif age >= int(self.collector.refresh_interval.total_seconds() // 60):
                            status += " • Update due"
                    embed.add_field(name="Odds status", value=status, inline=False)
                except TimeoutError:
                    embed.add_field(
                        name="Odds status",
                        value="Checking update status in background",
                        inline=False,
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Sports refresh status unavailable")
                    embed.add_field(
                        name="Odds status", value="Refresh status unavailable",
                        inline=False,
                    )
                notice_getter = getattr(self.collector, "_last_notice", None)
                if callable(notice_getter):
                    try:
                        notice = await asyncio.wait_for(
                            asyncio.to_thread(notice_getter),
                            timeout=2,
                        )
                    except TimeoutError:
                        notice = None
                    except Exception:  # noqa: BLE001
                        _LOG.exception("Sports pause notice unavailable")
                        notice = None
                    if notice:
                        embed.add_field(
                            name="Sports collection paused",
                            value=fit_embed_field_value(str(notice), budget=200),
                            inline=False,
                        )
        elif p == "slip":
            if self.slip is None:
                embed = discord.Embed(
                    title="🎟️ Sports Slip",
                    description="PASS: No qualifying available prices. No wager made.",
                    color=discord.Color.orange(),
                )
                diagnostics = (
                    getattr(self.builder, "last_diagnostics", None)
                    if self.builder is not None else None
                )
                if diagnostics:
                    reason = _parlay_diagnostics_text(diagnostics)
                    if reason:
                        embed.add_field(
                            name="Why PASS", value=reason, inline=False,
                        )
            else:
                embed = parlay_embed(self.slip)
                embed.title = "🎟️ Your Sports Slip"
                embed.description = (
                    (embed.description or "")
                    + "\n\n**No wager was placed. All legs must win.**"
                )
        elif p == "crypto":
            # Loading the crypto menu must never wait for a contended
            # PostgreSQL pool or a full research query. Get Signal performs
            # the authoritative refresh separately, on demand.
            try:
                snapshot = await asyncio.wait_for(
                    asyncio.to_thread(
                        target_snapshot, self.market,
                        asset=self.coin, horizon_minutes=self.horizon,
                    ),
                    timeout=1.5,
                )
            except (TimeoutError, Exception):  # noqa: BLE001 - keep navigation alive
                _LOG.warning("RivaL crypto menu preview unavailable (non-blocking)")
                snapshot = None
            embed = crypto_snapshot_card(
                snapshot, asset=self.coin, horizon=self.horizon,
            )
        elif p == "forecast":
            try:
                # The render itself is capped at 12s; leave headroom so a
                # slow-but-successful signal still delivers instead of
                # timing out into SIGNAL DELAYED.
                embed = await asyncio.wait_for(
                    signal_embed(
                        self.market, self.quotes,
                        asset=self.coin, horizon_minutes=self.horizon,
                        stream_shadow=self.stream_shadow,
                    ),
                    timeout=10,
                )
            except TimeoutError:
                embed = discord.Embed(
                    title=f"⏳ {self.coin} | {self.horizon}m • SIGNAL DELAYED",
                    description=(
                        "The market check is taking too long. No fresh signal "
                        "was verified, and the previous forecast is not a new trade. "
                        "Try again shortly."
                    ),
                    color=discord.Color.orange(),
                )
        elif p == "quote":
            try:
                price = await self.quotes.get(self.coin)
            except QuoteUnavailable:
                try:
                    reference = await self.quotes.get_reference(self.coin)
                except QuoteUnavailable:
                    embed = discord.Embed(
                        title=f"💱 {self.coin} | Quote unavailable",
                        description=(
                            "Neither the Binance-USDT executable top of book nor "
                            "the separate Hyperliquid USD-perp reference could be "
                            "verified right now. No current price or executable "
                            "trade is confirmed. Try Refresh after the feeds recover."
                        ),
                        color=discord.Color.orange(),
                    )
                else:
                    embed = discord.Embed(
                        title=f"💱 {self.coin} | Live Perpetual Reference",
                        description=(
                            "Binance-USDT executable quotes are unavailable. "
                            "The independently verified Hyperliquid USD-perp "
                            "reference below is a DIFFERENT market. It cannot "
                            "authorize a Binance practice trade or profit proof."
                        ),
                        color=discord.Color.orange(),
                    )
                    embed.add_field(
                        name="Hyperliquid USD-perp top of book",
                        value=(
                            f"Bid **${reference.bid:,.2f}** • "
                            f"Ask **${reference.ask:,.2f}** · "
                            f"Exchange update "
                            f"{discord.utils.format_dt(reference.exchange_at, style='R')} "
                            "· Reference only, no trade"
                        ),
                        inline=False,
                    )
            else:
                embed = quote_embed(price, quantity=0.001)
        elif p in ("practice", "results"):
            # B5: cap this read like its neighbours (0.9-1.5s); it was
            # the one uncapped read on the page, so a slow store hung
            # the whole Practice screen past Discord's window.
            try:
                stats = await asyncio.wait_for(
                    asyncio.to_thread(self.paper.summary, str(self.owner_id)),
                    timeout=1.5,
                )
            except Exception:  # noqa: BLE001 - render a retry note instead
                stats = None
            if stats is None:
                embed = discord.Embed(
                    title=("💵 My Practice Money" if p == "practice"
                           else "💵 My Practice Results"),
                    description=(
                        "Your practice summary is taking too long to load. "
                        "Nothing is wrong with your practice account — "
                        "tap Practice again in a moment."
                    ),
                    color=discord.Color.orange(),
                )
            else:
                money = stats["practice"]
                embed = discord.Embed(
                    title=("💵 My Practice Money" if p == "practice" else "💵 My Practice Results"),
                    description=(
                        "**100% imaginary funds.** Practice Buy expects prices to "
                        "rise; Practice Sell expects a drop. Neither submits an order."
                        if p == "practice" else
                        "Only your personal imaginary trades appear here. "
                        "See Bot Performance for the bot's actual predictions."
                    ),
                    color=discord.Color.blurple(),
                )
                embed.add_field(
                    name="My Practice Balance",
                    value=f"**{money['equity']:,.2f} practice USDT**",
                    inline=False,
                )
                embed.add_field(
                    name="Available / Reserved",
                    value=f"{money['available']:,.2f} / {money['committed']:,.2f} USDT",
                    inline=False,
                )
                embed.add_field(
                    name="My Practice Results",
                    value=(
                        f"{stats['open']} open, {money['completed']} finished\n"
                        f"{money['wins']} wins, {money['losses']} losses\n"
                        f"Estimated net: {money['realized']:+,.2f} USDT"
                    ), inline=False,
                )
                if p == "practice":
                    embed.add_field(
                        name="Daily Safety Limit",
                        value=(
                            f"{money['day_loss']:,.2f} of "
                            f"{money['daily_loss_cap']:,.2f} practice USDT used"
                        ), inline=False,
                    )
                else:
                    embed.add_field(
                        name="Practice is not performance",
                        value="These are fictional balances and trades, not RivaL's forecast "
                              "accuracy or actual profit. Open **Bot Performance** from Home "
                              "to inspect scored predictions.",
                        inline=False,
                    )
        elif p == "performance":
            return (await self.render_embeds())[0]
        elif p == "help":
            embed = discord.Embed(
                title="❓ Getting Started",
                description=(
                    "1. **Markets:** pick a coin and timeframe; RivaL's up/down call, "
                    "the Polymarket odds and the live panel.\n"
                    "2. **Bot Performance:** how often it's right, whether its "
                    "confidence is honest, and every model on trial.\n"
                    "3. **Tracking:** everything that updates by itself: the live "
                    "panel, a followed forecast, your next-predictions record and "
                    "model watch posts. Stop All turns your updates off.\n"
                    "4. **Practice:** trade pretend money and track your results.\n"
                    "5. **More:** Detailed Research, Sports, data limits and exact-price "
                    "alerts.\n\n"
                    "**WAIT** means RivaL isn't confident enough to make a call. "
                    "No real bets are placed."
                ), color=discord.Color.blurple(),
            )
        else:
            embed = discord.Embed(
                title="⚙️ More",
                description=("**Detailed Research:** deep dives behind Bot Performance "
                             "(each model's own page, compare models, the money check).\n"
                             "**Sports:** compare sportsbook odds.\n"
                             "**Help**, **API Usage & Limits** and **Manual Price Target** "
                             "(an alert at an exact price)."),
                color=discord.Color.blurple(),
            )
        if self.note:
            embed.add_field(name="What Happened",
                            value=fit_embed_field_value(self.note, budget=1000),
                            inline=False)
        if p != "performance":  # Performance sets its own footer above
            embed.set_footer(text=f"{RESEARCH_FOOTER} · Predictions can be wrong")
        return embed

    async def _performance_reports(self) -> dict:
        """Read only the selected panel's evidence; failed reads stay explicit."""
        required = {
            "overview": {"exchange", "polymarket", "xmarket", "trials", "cycles"},
            "models": {"trials", "best", "xmarket", "workbench", "exchange", "shadow"},
            "accuracy": {"exchange", "calibration"},
            "polymarket": {"polymarket", "contest"},
            "contests": {"polymarket", "contest"},
            "health": {"benefit", "cycles", "coverage", "feeds", "xmarket"},
        }.get(self.performance_section)
        refresh = {"refresh": True} if self._performance_refresh else {}
        self._performance_refresh = False
        specs = {}
        if self.market is not None:
            specs = {
                "exchange": (_cached_exchange, (self.market, self.coin), refresh),
                "benefit": (_cached_benefit, (self.market, self.coin, self.horizon), refresh),
                "calibration": (_cached_page_read,
                    (_calibration_record, self.market, self.coin, self.horizon), refresh),
                "trials": (_cached_page_read,
                    (_trial_board_record, self.market, self.coin, self.horizon), refresh),
                "best": (_cached_page_read, (_best_record, self.market, self.coin, 0), refresh),
                "workbench": (_cached_page_read,
                    (_workbench_record, self.market, self.coin, 0), refresh),
                "xmarket": (_cached_page_read, (_xmarket_record, self.market, self.coin, 0),
                    {**refresh, "max_age_seconds": 60}),
                "coverage": (_cycle_coverage, (self.market,), {}),
                "cycles": (_performance_cycles, (self.market,), {}),
            }
            if callable(getattr(self.market, "feed_health", None)):
                specs["feeds"] = (self.market.feed_health, (), {})
        if self.polymarket_status is not None:
            specs["polymarket"] = (_cached_polymarket_status,
                (self.polymarket_status, self.coin, self.horizon), refresh)
        if self.stream_shadow is not None:
            # The baseline model's after-cost verdict for the Models
            # scoreboard header (Phase 3): the strict ledger's own
            # report, read like every other panel source.
            specs["shadow"] = (self.stream_shadow.report, (),
                               {"asset": self.coin, "horizon_minutes": self.horizon})
        readers = {name: asyncio.wait_for(
            asyncio.to_thread(fn, *args, **kwargs), timeout=PERFORMANCE_READ_SECONDS)
            for name, (fn, args, kwargs) in specs.items()
            if required is None or name in required}
        reports = dict(zip(
            readers, await asyncio.gather(*readers.values(), return_exceptions=True)))
        stale = {}
        for name, result in list(reports.items()):
            if isinstance(result, Exception):
                _LOG.warning("Performance %s read failed: %s", name, type(result).__name__)
                saved = _last_good(name, self.coin, self.horizon)
                if saved is not None:
                    reports[name], stale[name] = saved
        if stale:
            reports["_stale"] = stale
        if self.contest_models is not None and (required is None or "contest" in required):
            try:
                reports["contest"] = self.contest_models(self.coin, self.horizon)
            except Exception as exc:  # noqa: BLE001 - one source cannot hide the panel
                reports["contest"] = exc
        return reports

    async def render_embeds(self) -> list[discord.Embed]:
        """The Performance page renders its one selected section."""
        if self.page != "performance":
            return [await self.render()]
        reports = await self._performance_reports()
        from parlay_bot.discord_app.performance_panels import build

        embeds = build(self.coin, self.horizon, reports, section=self.performance_section,
                       now=datetime.now(UTC), venues=self.venues)
        if self.note:
            embeds[0].add_field(name="What Happened",
                                value=fit_embed_field_value(self.note, budget=1000),
                                inline=False)
        return embeds

    def _display_generation(self) -> GuidedHome:
        """Create the replacement buttons without detaching the displayed ones.

        The old generation stays dispatchable throughout slow renders and
        until Discord successfully registers the newly edited message.
        """
        view = GuidedHome(
            owner_id=self.owner_id, location=self.location, builder=self.builder,
            collector=self.collector, refresh_sports=self.refresh_sports,
            market=self.market, targets=self.targets, paper=self.paper,
            quotes=self.quotes, profit=self.profit,
            research_factory=self.research_factory,
            stream_shadow=self.stream_shadow, multi=self.multi,
            venues=self.venues, auto_hunt=self.auto_hunt,
            call_board=self.call_board, training_status=self.training_status,
            polymarket_status=self.polymarket_status,
            contest_models=self.contest_models,
            dkex_status=self.dkex_status,
            kalshi=self.kalshi,
            kalshi_status=self.kalshi_status,
            cdna_personal=self.cdna_personal,
        )
        view.page = self.page
        view.back_stack = list(self.back_stack)
        view.coin = self.coin
        view.horizon = self.horizon
        view.performance_section = self.performance_section
        view._performance_refresh = self._performance_refresh
        view.risk = self.risk
        view.slip = self.slip
        view.note = self.note
        view._kalshi_refresh = self._kalshi_refresh
        view.live_source = self.live_source
        view._redraw_lock = self._redraw_lock
        view._render_revision = self._render_revision
        view._live_completion = self._live_completion
        view._buttons()  # only the new, never-registered view is cleared
        return view

    async def redraw(self, interaction: discord.Interaction) -> None:
        old_completion = self._live_completion["task"]
        if old_completion is not None and not old_completion.done():
            old_completion.cancel()
        async with self._redraw_lock:
            self._render_revision["value"] += 1
            revision = self._render_revision["value"]
            # A newer press replaces a screen still finishing in the
            # background: stop the older render (as its old time limit did).
            pending = self._render_revision.get("slow")
            if pending is not None and not pending.done():
                pending.cancel()
            # Acknowledge a real Discord request quickly with a truthful
            # loading view. Slow market checks never hold the button handler
            # or block navigation; only the last generation can replace it.
            if self.page in ("forecast", "performance") and isinstance(
                interaction, discord.Interaction,
            ):
                if self.page == "forecast":
                    title = f"🔄 Checking {self.coin} {self.horizon}m"
                    description = (
                        "Checking newly issued model forecasts, matching live "
                        "quotes, and real forward evidence. The previous "
                        "forecast is not automatically a new trade."
                    )
                else:
                    title = f"🔄 Loading {self.coin} performance"
                    description = (
                        "Checking saved prediction results, learning progress "
                        "and live feed health. No verified trading edge."
                    )
                loading = discord.Embed(
                    title=title, description=description,
                    color=discord.Color.blurple(),
                )
                try:
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            embed=loading, view=self._display_generation(),
                        ), timeout=4,
                    )
                except (TimeoutError, discord.HTTPException):
                    _LOG.warning("Fast forecast loading edit failed")
                    return
                _spawn(
                    self._finish_forecast(interaction, revision)
                    if self.page == "forecast" else
                    self._finish_performance(interaction, revision),
                    name="rival-forecast-details" if self.page == "forecast"
                    else "rival-performance-details",
                )
                return
            await self._redraw_locked(interaction)
            if self.page == "live" and self.live_source == "polymarket":
                service = getattr(getattr(self.auto_hunt, "bot", None), "polymarket_board", None)
                if callable(getattr(service, "wait_ready", None)):
                    self._live_completion["task"] = asyncio.create_task(
                        self._finish_live_preview(interaction, revision, service),
                        name="rival-live-market-details",
                    )

    async def _finish_live_preview(self, interaction, revision: int, service) -> None:
        end = time.monotonic() + 14 * 60  # Discord interaction tokens last 15 min
        previous = None
        try:
            while time.monotonic() < end:
                await service.wait_ready(self.coin, self.horizon)
                async with self._redraw_lock:
                    if self._render_revision["value"] != revision:
                        return
                    try:
                        embed = await asyncio.wait_for(self.render(), timeout=6)
                    except TimeoutError:
                        # One slow read skips this beat; it must not end
                        # the live card's updates for good.
                        embed = None
                    if embed is None:
                        await asyncio.sleep(15)
                        continue
                    fingerprint = str(embed.to_dict())
                    if fingerprint != previous:
                        await asyncio.wait_for(interaction.edit_original_response(
                            embed=embed, view=self._display_generation(),
                        ), timeout=5)
                        previous = fingerprint
                await asyncio.sleep(15)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a closed menu cannot stop source collection
            _LOG.info("Live market completion unavailable; shared tracking continues")

    async def _finish_performance(
        self, interaction: discord.Interaction, revision: int,
    ) -> None:
        """Complete slow scorecard reads after the user can already navigate."""
        try:
            embeds = await patient(self.render_embeds, on_slow=self._slow_note(interaction, revision))
        except TimeoutError:
            _LOG.warning("Performance background render timed out")
            embed = discord.Embed(
                title="⏳ Performance read delayed",
                description=(
                    "Saved prediction results are taking too long to load. "
                    "Refresh to retry; no result was estimated."
                ),
                color=discord.Color.orange(),
            )
            embeds = [embed]
        except Exception:  # noqa: BLE001
            _LOG.exception("Performance background render failed")
            embed = discord.Embed(
                title="Performance temporarily unavailable",
                description="The evidence could not be read. No accuracy was inferred.",
                color=discord.Color.orange(),
            )
            embeds = [embed]
        async with self._redraw_lock:
            if self._render_revision["value"] != revision:
                return
            try:
                await asyncio.wait_for(
                    interaction.edit_original_response(
                        embeds=embeds, view=self._display_generation(),
                    ), timeout=4,
                )
            except (discord.HTTPException, TimeoutError):
                _LOG.warning("Performance background display update failed")

    async def _finish_forecast(
        self, interaction: discord.Interaction, revision: int,
    ) -> None:
        try:
            embed = await patient(self.render, on_slow=self._slow_note(interaction, revision))
        except TimeoutError:
            embed = discord.Embed(
                title="⏳ Market research still unavailable",
                description=(
                    "The baseline model and venue-matched book did not finish "
                    "checking in time. No new verified signal. "
                    "Press Refresh Prediction to try again."
                ), color=discord.Color.orange(),
            )
        except Exception:  # noqa: BLE001
            _LOG.exception("Background forecast render failed")
            embed = discord.Embed(
                title="⏳ Prediction unavailable",
                description="Couldn't verify live evidence. No trade inferred.",
                color=discord.Color.orange(),
            )
        async with self._redraw_lock:
            if self._render_revision["value"] != revision:
                return
            try:
                await asyncio.wait_for(
                    interaction.edit_original_response(
                        embed=embed, view=self._display_generation(),
                    ), timeout=4,
                )
            except (discord.HTTPException, TimeoutError):
                _LOG.warning("Background forecast display update failed")

    async def _redraw_locked(
        self, interaction: discord.Interaction, *,
        _background_retry: bool = False,
    ) -> None:
        started = time.monotonic()
        # Do not clear live components before the next embed is ready.
        render_timed_out = False
        # Performance sends three embeds; every other page sends one.
        task = asyncio.ensure_future(
            self.render_embeds() if self.page == "performance" else self.render())
        try:
            embed = await asyncio.wait_for(asyncio.shield(task), timeout=FIRST_WAIT)
        except TimeoutError:
            if not _background_retry and isinstance(interaction, discord.Interaction):
                # Keep the SAME render going and fill the screen in when it
                # lands, instead of "try again" (which made the owner press
                # two or three times while the first read finished unseen).
                revision = self._render_revision["value"]
                try:
                    await asyncio.wait_for(interaction.edit_original_response(
                        content=None, embed=still_loading(),
                        view=self._display_generation()), timeout=5)
                except (TimeoutError, discord.HTTPException):
                    _LOG.warning("Guided still-loading note failed page=%s", self.page)
                self._render_revision["slow"] = task
                _spawn(self._finish_slow_render(interaction, task, revision),
                       name="rival-guided-slow-render")
                return
            try:
                embed = await asyncio.wait_for(asyncio.shield(task), timeout=12 - FIRST_WAIT)
            except TimeoutError:
                task.cancel()
                _LOG.warning("Guided render timed out page=%s elapsed_ms=%.0f",
                             self.page, (time.monotonic() - started) * 1000)
                render_timed_out = True
                embed = discord.Embed(
                    title="⏳ Still Loading",
                    description="This screen is taking longer than expected. Try again shortly.",
                    color=discord.Color.orange(),
                )
        except (QuoteUnavailable, ValueError, ParlayBuildError) as exc:
            embed = discord.Embed(
                title="⏳ Not Available Right Now",
                description=f"{exc}\nNo invented prices or bets.",
                color=discord.Color.orange(),
            )
        except Exception:  # noqa: BLE001
            _LOG.exception("Guided home render failed")
            embed = discord.Embed(
                title="⏳ This Screen Is Unavailable",
                description="We couldn't verify these details. Try Home or Back.",
                color=discord.Color.orange(),
            )
        _LOG.info("Guided render page=%s elapsed_ms=%.0f",
                  self.page, (time.monotonic() - started) * 1000)
        edit_failed = False
        send = ({"embeds": embed} if isinstance(embed, list) else {"embed": embed})
        try:
            await asyncio.wait_for(
                interaction.edit_original_response(
                    content=None, view=self._display_generation(), **send,
                ),
                timeout=8,
            )
        except (TimeoutError, discord.HTTPException) as exc:
            edit_failed = True
            _LOG.warning("Guided menu edit failed page=%s error=%s", self.page, type(exc).__name__)
            # A failed edit leaves the previous generation intact.
            if _background_retry:
                # A background retry must never spam the user: the
                # loading embed is still there, and the next tap retries.
                return
            # The interaction was already acknowledged. Keep the user informed
            # without turning an edit failure into a silent dead menu.
            try:
                await interaction.followup.send(
                    "The menu could not update. Open /rival for a fresh menu.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                _LOG.warning("Guided menu fallback message unavailable")
        if (render_timed_out or edit_failed) and not _background_retry:
            # One self-healing attempt: a timed-out render left a "Still
            # Loading" embed with no recovery, and a failed edit left the
            # store pointing at detached items. Re-render once after a
            # short pause; the redraw lock serializes it against the
            # user's next tap, and the retry itself never retries again.
            _spawn(
                self._retry_failed_render(interaction),
                name="rival-guided-render-retry",
            )

    def _slow_note(self, interaction, revision: int):
        """The "still loading" edit for a background finisher (newest press only)."""
        async def note() -> None:
            async with self._redraw_lock:
                if self._render_revision["value"] != revision:
                    return
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=still_loading(), view=self._display_generation()), timeout=4)
        return note

    async def _finish_slow_render(self, interaction, task, revision: int) -> None:
        """Wait for a render that outlived the first wait; show it if still current."""
        try:
            embed = await asyncio.wait_for(asyncio.shield(task), timeout=TOTAL_WAIT - FIRST_WAIT)
        except TimeoutError:
            task.cancel()
            _LOG.warning("Guided render did not finish in %ds page=%s",
                         int(TOTAL_WAIT), self.page)
            embed = discord.Embed(
                title="⏳ Still unavailable",
                description="This check didn't finish in 45 seconds. Press it again "
                            "in a minute; nothing was guessed.",
                color=discord.Color.orange())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - same fallbacks as the direct path
            _LOG.exception("Guided home render failed")
            embed = discord.Embed(
                title="⏳ This Screen Is Unavailable",
                description="We couldn't verify these details. Try Home or Back.",
                color=discord.Color.orange())
        async with self._redraw_lock:
            if self._render_revision["value"] != revision:
                return
            send = ({"embeds": embed} if isinstance(embed, list) else {"embed": embed})
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    content=None, view=self._display_generation(), **send), timeout=8)
            except (TimeoutError, discord.HTTPException):
                _LOG.warning("Guided slow render display failed page=%s", self.page)

    async def _retry_failed_render(
        self, interaction: discord.Interaction,
    ) -> None:
        try:
            await asyncio.sleep(2)
            async with self._redraw_lock:
                await self._redraw_locked(
                    interaction, _background_retry=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a retry must never break the loop
            _LOG.exception("Guided background render retry failed")

    async def act(self, interaction: discord.Interaction, action: str) -> None:
        if action == "hunt-tools":
            # Old navigation controls can open the one notification center
            # without touching PostgreSQL or the shared redraw lock.
            fresh = self._display_generation()
            fresh.navigate("hunt")
            fresh._buttons()
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="🔔 Notifications",
                    description="Track Crypto, watch an exchange forecast, or Stop All.",
                    color=discord.Color.blurple(),
                ), view=fresh, ephemeral=True,
            )
            return
        if action == "explain":
            await interaction.response.send_message(
                EXPLAIN[self.page], ephemeral=True,
            )
            return
        if action in ("zip", "state", "target", "funds"):
            await interaction.response.send_modal(_Entry(self, action))
            return
        if action == "cdna-auto":
            if self.page != "crypto-desk" or self.live_source != "draftkings":
                await interaction.response.send_message(
                    "Choose DraftKings (not connected) for independent references.", ephemeral=True,
                )
                return
            if self.cdna_personal is None:
                await interaction.response.send_message(
                    "CDNA personal research isn't configured.", ephemeral=True,
                )
                return
            # A remote Discord application ownership check can consume the
            # full interaction ACK window; defer BEFORE performing it.
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not await verify_cdna_owner(interaction, self.owner_id):
                await interaction.followup.send(
                    "Only the verified application owner may use personal CDNA data.",
                    ephemeral=True,
                )
                return
            try:
                results = await asyncio.wait_for(
                    self.cdna_personal.discover_coin(self.coin), timeout=11,
                )
                await interaction.edit_original_response(
                    embed=cdna_coin_embed(self.coin, results),
                )
            except (TimeoutError, Exception):  # noqa: BLE001
                _LOG.exception("CDNA owner-requested coin discovery unavailable")
                await interaction.edit_original_response(
                    content=(
                        "CDNA lookup unavailable. NO BET. "
                        "Independent exchange AI is still separate."
                    ),
                )
            return
        if action in ("cdna-search", "cdna-quote"):
            if self.page != "crypto-desk" or self.live_source != "draftkings":
                await interaction.response.send_message(
                    "Choose DraftKings Assisted research first.", ephemeral=True,
                )
            elif self.cdna_personal is None:
                await interaction.response.send_message(
                    "Personal CDNA lookup is not configured.", ephemeral=True,
                )
            else:
                await interaction.response.send_modal(
                    CDNAPersonalModal(
                        owner_id=self.owner_id, reader=self.cdna_personal,
                        search=action == "cdna-search",
                    ),
                )
            return
        if action == "hunt-config":
            # Acknowledge old settings-button interactions before any read.
            await interaction.response.defer(ephemeral=True, thinking=True)
            self.navigate("hunt")
            await self.redraw(interaction)
            return
        if action == "api-limits":
            # Use RivaL's authoritative private owner gate, not an extra
            # application.owner lookup. Discord team members and explicitly
            # configured RIVAL_OWNER_USER_IDS are legitimate private owners;
            # application.owner may be a different user or absent for teams.
            # Acknowledge before the lookup/database access, fail closed when
            # the gate is unavailable, and scope the modal to the tapper.
            await interaction.response.defer(ephemeral=True, thinking=True)
            gate = getattr(interaction.client, "owner_gate", None)
            if gate is None or not await gate.allows(interaction):
                await interaction.followup.send(
                    "API limits require an account authorized by RivaL's private owner gate.",
                    ephemeral=True,
                )
                return
            limits = OwnerLimitStore(interaction.client.store)
            view = OwnerLimitsView(
                store=limits, owner_id=interaction.user.id,
                odds_provider=getattr(interaction.client, "oddspapi_provider", None),
                sports_provider=getattr(interaction.client, "current_provider", None),
            )
            await interaction.followup.send(
                "API Usage & Limits: review your saved limits, change a ceiling "
                "with confirmation, or check current provider usage. "
                "Provider allowances still take precedence.",
                view=view, ephemeral=True,
            )
            return
        if action == "manual":
            await interaction.response.defer(ephemeral=True, thinking=True)
            saved = await asyncio.wait_for(
                asyncio.to_thread(
                    self.location.get_saved, platform="discord",
                    user_id=str(self.owner_id),
                ), timeout=3,
            )
            if saved is None:
                await interaction.followup.send(
                    "Choose your betting state first.", ephemeral=True,
                )
                return
            books = set(saved.eligible_books)
            picker = await asyncio.to_thread(
                ManualParlayView, owner_id=self.owner_id,
                store=self.builder.store, eligible_books=books,
            )
            await interaction.followup.send(
                embed=picker.render(), view=picker, ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=False)
        _LOG.info("Guided interaction acknowledged action=%s", action)
        if action == "desk-call":
            if self.live_source is None:
                self.note = "Choose a market first. No call was requested."
            elif self.live_source == "exchange":
                self.navigate("forecast")
            elif self.live_source == "polymarket" or self.live_source == "kalshi":
                self.navigate("live")
            else:
                self.note = (
                    "DraftKings Predictions is not connected. "
                    "No market call was generated or substituted."
                )
        elif action == "desk-track":
            if self.live_source == "polymarket":
                tracker = getattr(
                    getattr(self.auto_hunt, "bot", None),
                    "polymarket_board", None,
                )
                if tracker is None:
                    self.note = "Polymarket tracking is unavailable."
                else:
                    try:
                        ok, message = await asyncio.wait_for(
                            tracker.start(
                                interaction.user, asset=self.coin,
                                horizon=self.horizon,
                            ), timeout=12,
                        )
                        self.note = ("✅ " if ok else "⏳ ") + message
                    except Exception:  # noqa: BLE001
                        _LOG.exception("Starting selected Polymarket tracker failed")
                        self.note = "Tracking could not be confirmed."
            elif self.live_source == "exchange":
                try:
                    ok, message = await self.targets.follow(
                        interaction.user, asset=self.coin,
                        horizon_minutes=self.horizon,
                    )
                    self.note = ("✅ " if ok else "⏳ ") + message
                except Exception:  # noqa: BLE001
                    _LOG.exception("Following selected exchange forecast failed")
                    self.note = "Forecast follow could not be confirmed."
            else:
                self.note = (
                    "Choose a supported tracking market first. "
                    "Kalshi is browse-only; DraftKings Predictions isn't connected."
                )
        elif action == "live" and self.live_source is None:
            # Legacy Live Mode buttons must not silently choose Polymarket.
            self.navigate("crypto-desk")
        elif action == "live":
            # Refresh on the live page: re-read the current (and next) contract.
            self.navigate("live")
            self.note = None
        elif action == "back":
            self.page = self.back_stack.pop() if self.back_stack else "home"
            self.note = None
        elif action in ("live-poly", "live-kalshi", "live-dk", "kalshi"):
            # Old unsupported DraftKings shortcut no longer presents fake calls.
            self.live_source = {
                "live-poly": "polymarket", "live-kalshi": "kalshi",
                "kalshi": "kalshi", "live-dk": None,
            }[action]
            self.navigate("live" if self.live_source is not None else "crypto-desk")
        elif action == "full-evidence":
            # Menu untangle Phase 3: Full evidence is cut — a stale
            # menu's button lands on Models, where its facts live now.
            self.performance_section = "models"
            self.navigate("performance")
        elif action in ("home", "discover", "sports", "crypto", "crypto-desk", "hunt", "live", "practice",
                        "results", "performance", "help", "advanced", "feeds", "trust"):
            if action == "performance" and self.page == "performance":
                self._performance_refresh = True
            self.navigate(action)
            if action == "sports":
                await self._refresh_odds()
        elif action == "kalshi-refresh":
            self.live_source = "kalshi"
            self.navigate("live")
            self._kalshi_refresh = True
        elif action == "refresh":
            self.note = await self._refresh_odds()
        elif action in ("slip", "lower", "balanced", "aggressive"):
            self.risk = {
                "lower": RiskMode.LOWER, "balanced": RiskMode.BALANCED,
                "aggressive": RiskMode.AGGRESSIVE,
            }.get(action, self.risk)
            await self._refresh_odds()
            try:
                self.slip = await asyncio.to_thread(
                    self.builder.build_for_user,
                    platform="discord", user_id=str(self.owner_id),
                    leg_count=3, risk=self.risk,
                )
                self.navigate("slip")
            except ParlayBuildError as exc:
                self.slip = None
                self.note = f"PASS: {exc}. Nothing was placed."
        elif action in ("forecast", "quote"):
            self.navigate(action)
        elif action == "stop-all":
            tracker = getattr(getattr(self.auto_hunt, "bot", None),
                              "polymarket_board", None)
            result = await stop_all_notifications(
                self.owner_id, auto_hunt=self.auto_hunt,
                targets=self.targets, tracker=tracker, calls=self.call_board,
            )
            self.navigate("hunt")
            self.note = result
        elif action == "call-board":
            if self.call_board is None:
                self.note = "Live Calls aren't configured."
            else:
                try:
                    self.note = await asyncio.wait_for(
                        self.call_board.start(
                            interaction, self.coin,
                            kind=self.live_source or "exchange",
                            horizon=self.horizon,
                        ), timeout=25,
                    )
                except Exception:  # noqa: BLE001 - no false posting claim
                    _LOG.exception("Creating requested Live Calls card failed")
                    self.note = "Live Calls could not be posted or saved."
            self.navigate("hunt")
        elif action in ("poly-start", "poly-stop"):
            self.live_source = "polymarket"
            self.navigate("live")
            service = (
                getattr(self.auto_hunt.bot, "polymarket_board", None)
                if self.auto_hunt is not None else None
            )
            if service is None:
                self.note = "Automatic Polymarket tracking is unavailable."
            elif action == "poly-start":
                try:
                    ok, message = await asyncio.wait_for(
                        service.start(
                            interaction.user, asset=self.coin,
                            horizon=self.horizon,
                        ), timeout=12,
                    )
                    self.note = ("✅ " if ok else "⏳ ") + message
                except Exception:  # noqa: BLE001
                    _LOG.exception("Starting live Polymarket DM failed safely")
                    self.note = "Live DM tracking could not be confirmed."
            else:
                try:
                    ended = await asyncio.wait_for(
                        service.stop(self.owner_id), timeout=6,
                    )
                    self.note = (
                        "Automatic live market DM stopped."
                        if ended else "No automatic live market DM was active."
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Stopping live Polymarket DM failed safely")
                    self.note = "Could not confirm stopping the live tracker."
        elif action in ("live-on", "live-off"):
            self.navigate("hunt")
            self.note = (
                "Legacy price-shift DMs were retired because they are not "
                "predictions. Tracking and background learning are unaffected."
            )
        elif action in ("hunt-research", "hunt-qualified"):
            self.navigate("hunt")
            self.note = (
                "Those forecast alert tiers are retired. The Polymarket "
                "call DMs carry the live calls now — Toggle Call DMs "
                "turns them on."
            )
        elif action == "hunt-customize":
            if self.auto_hunt is None:
                await interaction.response.send_message(
                    "Call DM settings are unavailable in this build.",
                    ephemeral=True,
                )
                return
            try:
                prefs = await asyncio.to_thread(
                    self.auto_hunt.store.preferences, str(self.owner_id))
            except Exception:  # noqa: BLE001
                _LOG.exception("Guided hunt customize read failed")
                await interaction.response.send_message(
                    "Call DM settings unavailable right now.", ephemeral=True,
                )
                return
            from parlay_bot.discord_app.hunt_settings import (
                HuntSettingsView,
            )
            settings_view = HuntSettingsView(
                self.owner_id, self.auto_hunt, prefs)
            await interaction.response.send_message(
                content=settings_view.render(), view=settings_view,
                ephemeral=True,
            )
            return
        elif action in ("hunt-on", "hunt-poly", "hunt-off", "hunt-status"):
            self.navigate("hunt")
            if self.auto_hunt is None:
                self.note = "Call DMs are unavailable in this build."
            elif action == "hunt-off":
                try:
                    stopped = await self.auto_hunt.stop(self.owner_id)
                    self.note = (
                        "All Auto-Hunt alerts are off, call DMs included."
                        if stopped else
                        "Auto-Hunt alerts were already off."
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Guided hunt stop failed")
                    self.note = "Could not confirm alerts are off."
            elif action == "hunt-status":
                try:
                    self.note = await self.auto_hunt.status(self.owner_id)
                except Exception:  # noqa: BLE001
                    _LOG.exception("Guided hunt status failed")
                    self.note = "Alert status unavailable."
            else:
                try:
                    if action == "hunt-on":
                        ok, message = await self.auto_hunt.subscribe(
                            interaction.user, source="polymarket")
                        self.note = ("✅ " if ok else "⏳ ") + message
                    else:
                        state, message = await self.auto_hunt.toggle_tier(
                            self.owner_id, "polymarket")
                        self.note = ("✅ " if state else "⏸️ ") + message
                except Exception:  # noqa: BLE001
                    _LOG.exception("Guided hunt toggle failed")
                    self.note = "Could not change Call DMs. No change confirmed."
        elif action in ("follow", "stop"):
            try:
                if action == "stop":
                    tracker = getattr(
                        getattr(self.auto_hunt, "bot", None),
                        "polymarket_board", None,
                    )
                    result = await stop_all_notifications(
                        self.owner_id, auto_hunt=self.auto_hunt,
                        targets=self.targets, tracker=tracker,
                    )
                    self.navigate("hunt")
                    self.note = result
                else:
                    ok, message = await self.targets.follow(
                        interaction.user, asset=self.coin,
                        horizon_minutes=self.horizon,
                    )
                    self.note = ("✅ " if ok else "⏳ ") + message
            except (ValueError, discord.HTTPException) as exc:
                self.note = f"Could not update your watch: {exc}"
            except Exception:  # noqa: BLE001
                _LOG.exception("Guided target failed")
                self.note = "Alert status unavailable. No new alert confirmed."
        elif action in ("buy", "sell", "close"):
            try:
                quote = await self.quotes.get(self.coin)
                if action == "close":
                    trade = await asyncio.to_thread(
                        self.paper.close, user_id=str(self.owner_id),
                        asset=self.coin, quote=quote,
                    )
                    self.note = (
                        f"Practice trade closed. Estimated after-cost result: "
                        f"{trade.assumed_net_usdt:+,.2f} fake USDT."
                    )
                else:
                    side = "long" if action == "buy" else "short"
                    self.note = await asyncio.to_thread(
                        self.paper.open, user_id=str(self.owner_id),
                        position_id=str(interaction.id), side=side,
                        notional_usdt=25.0, quote=quote,
                    )
            except (ValueError, QuoteUnavailable) as exc:
                self.note = f"No practice trade placed: {exc}"
            except Exception:  # noqa: BLE001
                _LOG.exception("Guided practice trade failed")
                self.note = "Couldn't verify this practice trade. No order confirmed."
        elif action == "proof":
            if self.stream_shadow is not None:
                try:
                    result = await asyncio.to_thread(
                        self.stream_shadow.report,
                        asset=self.coin, horizon_minutes=self.horizon,
                    )
                    severe = result["costs"]["severe"]["mean_net_bps"]
                    self.note = (
                        f"{result['status']} • "
                        f"{result['closed']}/{result['eligible_windows']} "
                        "exchange-matched forward windows with quoted exits"
                        f" • {result['days']} UTC days"
                        + (f" • Severe-cost mean {severe:+.1f} bps"
                           if severe is not None else
                           " • No complete after-cost evidence yet")
                        + ". Real-money profit NOT PROVEN."
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Guided strict quote proof unavailable")
                    self.note = "Source-matched forward profitability unavailable. NOT PROVEN."
            elif self.profit is None:
                self.note = "Live profit verification unavailable. NOT PROVEN."
            else:
                try:
                    result = await asyncio.to_thread(
                        self.profit.proof,
                        asset=self.coin, horizon_minutes=self.horizon,
                    )
                    self.note = (
                        f"{result.verified_quote_exits} of "
                        f"{result.eligible_forecast_windows} legacy forecast windows "
                        "have observed entry/exit quotes. "
                        "Unmatched markets may exist. Profit NOT PROVEN."
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Guided legacy profitability unavailable")
                    self.note = "Cannot verify profitability. NOT PROVEN."
        elif action in ("research", "track-forward", "watch-models"):
            if self.research_factory is None:
                self.note = "Advanced research is not configured."
            else:
                try:
                    panel = self.research_factory(self.owner_id)
                    # Bot Performance's drill-down must open its own evidence,
                    # not send users through an unrelated Opportunities tab.
                    if ((self.page in ("performance", "hunt") or action == "watch-models")
                            and hasattr(panel, "screen")
                            and hasattr(panel, "_rebuild")):
                        panel.asset = self.coin
                        panel.screen = "accuracy"
                        # Audit Step 3: the drill-down opens the same
                        # evidence as its detail topic inside Models on
                        # trial, not a standalone section. Watch Models opens
                        # that card itself: its picker compares and watches.
                        panel.section = "better"
                        panel.detail = {"track-forward": "tracker",
                                        "watch-models": None}.get(action, "lineage")
                        panel._rebuild()
                    await interaction.followup.send(
                        embed=await panel.render(), view=panel,
                        ephemeral=True,
                    )
                    self.note = (
                        "Opened tracking or technical research in a private message. "
                        "This Home menu is still here."
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("Advanced panel failed")
                    self.note = "Technical research unavailable."
        await self.redraw(interaction)

    async def submit(
        self, interaction: discord.Interaction, kind: str, value: str,
    ) -> None:
        try:
            if kind == "state":
                location = await asyncio.to_thread(
                    self.location.choose_state, platform="discord",
                    user_id=str(self.owner_id), state=value,
                )
                self.page = "sports"
                self.note = f"Saved {location.state_name}."
                await self._refresh_odds()
            elif kind == "zip":
                location = await self.location.choose_zip(
                    platform="discord", user_id=str(self.owner_id),
                    zip_code=value,
                )
                self.page = "sports"
                self.note = f"Saved {location.state_name}; ZIP was not saved."
                await self._refresh_odds()
            elif kind == "target":
                from parlay_bot.discord_app.price_targets import parse_price

                price = parse_price(value)
                ok, message = await self.targets.follow(
                    interaction.user, asset=self.coin,
                    horizon_minutes=self.horizon, target_price=price,
                )
                self.note = ("✅ " if ok else "⏳ ") + message
            elif kind == "funds":
                summary = await asyncio.to_thread(
                    self.paper.fund, str(self.owner_id),
                    starting_usdt=float(value),
                )
                self.note = (
                    f"Starting imaginary funds: "
                    f"{summary['practice']['funded']:,.2f} USDT. "
                    "Existing records cannot be erased."
                )
        except (ValueError, ZipLookupError) as exc:
            self.note = f"Could not save: {exc}"
        except Exception:  # noqa: BLE001
            _LOG.exception("Guided input failed kind=%s", kind)
            self.note = "Couldn't verify the change. Please retry."
        await self.redraw(interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception,
        item: discord.ui.Item,
    ) -> None:
        _LOG.error(
            "Guided home interaction failed",
            exc_info=(type(error), error, error.__traceback__),
        )
        # A failed component must still leave a working button, instead of
        # the generic "Something went wrong" dead-end seen on production.
        # B5: recovery keeps the user's place — _display_generation
        # already carries page, back stack and selections forward, so
        # don't reset them to home/defaults here. Only if the current
        # page itself fails to render again do we fall back to home.
        fresh = self._display_generation()
        fresh.note = (
            "That action couldn't be verified. No change was confirmed. "
            "Your place and choices are kept below; saved records have "
            "not been erased."
        )
        fresh._buttons()
        try:
            content = await fresh.render()
        except Exception:  # noqa: BLE001 - the failing page must not dead-end
            _LOG.exception("Guided recovery render failed; falling back home")
            fresh.page = "home"
            fresh.back_stack = []
            fresh._buttons()
            content = await fresh.render()
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    embed=content, view=fresh, ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    embed=content, view=fresh, ephemeral=True,
                )
        except discord.HTTPException:
            _LOG.warning("RivaL guided recovery message could not be delivered")


# ---------------------------------------------------------------------------
# Stale-menu recovery: persistent fallback views for guided menus.
#
# A live GuidedHome view dies two ways: its 15-minute timeout lapses, or the
# bot restarts (every Discloud deploy) and the in-memory view is gone. Either
# way Discord still delivers the tap, discord.py finds no view for it, and the
# tap is silently discarded -- the user sees "This interaction failed" and
# the menu looks dead. These persistent views (timeout=None, registered with
# bot.add_view at startup) carry the SAME custom_ids as the live menu, so
# discord.py falls back to them when the live view is gone. They never
# execute a stateful action from stale state: navigation and read-only pages
# reopen on a fresh menu, and anything that would place, change, or stop
# something (trades, alerts, slips, location, limits) just reopens a fresh
# home menu with an honest note. A view has five rows. A fallback with two full-width selects must use at
# most 15 buttons; we split these custom_ids across three views;
# discord.py matches by custom_id across every registered persistent view.
# ---------------------------------------------------------------------------

# Pages a stale tap may safely reopen on a fresh menu. Everything else is a
# stateful action and is never run from stale state.
_STALE_SAFE_PAGES = {
    "home": "home",
    "discover": "crypto-desk",
    "sports": "sports",
    "crypto": "crypto",
    "hunt": "hunt",
    "hunt-tools": "hunt",
    "live": "crypto-desk",
    "crypto-desk": "crypto-desk",
    "practice": "practice",
    "results": "results",
    "performance": "performance",
    "help": "help",
    "advanced": "advanced",
    "feeds": "feeds",
    "trust": "trust",
    "back": "home",
    "forecast": "forecast",
    "quote": "quote",
    # Both open research from Bot Performance; a stale tap reopens that page
    # (read-only) instead of silently failing or dropping to Home.
    "track-forward": "performance",
    "research": "performance",
    "watch-models": "hunt",
}

_STALE_NOTE = (
    "This menu expired, so it was refreshed. Your last tap did not place, "
    "change, or stop anything. Use this fresh menu."
)

# Button actions split across two views to stay under the 25-component limit.
_STALE_BUTTONS_A = (
    "sports", "crypto", "hunt", "practice", "results", "performance", "help", "advanced",
    "state", "zip", "refresh", "manual", "slip", "lower", "balanced",
    "aggressive", "forecast", "follow", "target", "home", "back",
    "hunt-poly", "hunt-research", "hunt-qualified", "track-forward",
)
_STALE_BUTTONS_B = (
    "quote", "stop", "buy", "sell", "close", "funds", "proof", "trust",
    "feeds", "research", "api-limits", "hunt-on",
    "hunt-off", "hunt-status", "explain",
)


_STALE_BUTTONS_C = (
    "live", "live-on", "live-off", "poly-start", "poly-stop",
    "hunt-tools", "kalshi", "kalshi-refresh",
    "live-poly", "live-kalshi", "live-dk", "stop-all",
    "crypto-desk", "desk-call", "desk-track",
    "discover", "hunt-config", "cdna-auto", "cdna-quote",
    "dk-independent-ai",
)
# Views A-C are full (Discord's five rows). New buttons go here.
_STALE_BUTTONS_D = (
    "watch-models", "call-board", "full-evidence",
    "hunt-customize",
)


class _StaleButton(discord.ui.Button["_StaleGuidedMenuBase"]):
    """Dispatch-only button: never rendered, only matched by custom_id."""

    def __init__(self, action: str) -> None:
        super().__init__(
            label=action, custom_id=f"rival:guided:{action}",
            style=discord.ButtonStyle.secondary,
        )
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.recover(interaction, action=self.action)


class _StaleMarket(discord.ui.Select["_StaleGuidedMenuBase"]):
    """Recover an explicit market selection after a bot restart."""

    def __init__(self) -> None:
        super().__init__(
            placeholder="Choose a market",
            custom_id="rival:guided:market",
            options=[
                discord.SelectOption(label=MARKET_NAMES[value], value=value)
                for value in MARKET_NAMES
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.recover(interaction, market=self.values[0])


class _StaleCoin(discord.ui.Select["_StaleGuidedMenuBase"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Choose a coin", custom_id="rival:guided:coin",
            options=[
                discord.SelectOption(label=f"{name} ({code})", value=code)
                for code, name in (
                    ("BTC", "Bitcoin"), ("ETH", "Ethereum"), ("SOL", "Solana"),
                    ("XRP", "XRP"),
                )
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.recover(interaction, coin=self.values[0])


class _StaleHorizon(discord.ui.Select["_StaleGuidedMenuBase"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Choose how far ahead", custom_id="rival:guided:horizon",
            options=[
                discord.SelectOption(label=horizon_label(n), value=str(n))
                for n in RESEARCH_HORIZONS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.recover(
            interaction, horizon=int(self.values[0]),
        )


class _StalePerformanceSection(discord.ui.Select["_StaleGuidedMenuBase"]):
    def __init__(self) -> None:
        from parlay_bot.discord_app.performance_panels import SECTIONS

        super().__init__(placeholder="Choose performance view",
            custom_id="rival:guided:performance-section",
            options=[discord.SelectOption(label=label, value=key)
                     for key, label in SECTIONS.items()])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.recover(interaction, performance_section=self.values[0])


class _StaleGuidedMenuBase(discord.ui.View):
    """Persistent fallback for one slice of the guided menu's custom_ids."""

    def __init__(self, home_factory: Callable[[int], GuidedHome]) -> None:
        super().__init__(timeout=None)
        self.home_factory = home_factory

    async def recover(
        self, interaction: discord.Interaction, *, action: str | None = None,
        coin: str | None = None, horizon: int | None = None,
        market: str | None = None, performance_section: str | None = None,
    ) -> None:
        await interaction.response.defer()
        home = self.home_factory(interaction.user.id)
        if coin is not None and coin in COINS:
            home.coin = coin
        if horizon is not None and horizon in RESEARCH_HORIZONS:
            home.horizon = horizon
        from parlay_bot.discord_app.performance_panels import resolve_section

        # Product pass PR-5: legacy section keys from an old menu
        # ("exchanges", "details") resolve to their consolidated home.
        resolved_section = (
            resolve_section(performance_section)
            if performance_section is not None else None
        )
        if resolved_section is not None:
            home.performance_section = resolved_section
            home.navigate("performance")
        elif market in MARKET_NAMES:
            home.live_source = market
            home.navigate("crypto-desk")
        elif action == "full-evidence":
            home.performance_section = "models"
            home.navigate("performance")
        elif action in _STALE_SAFE_PAGES:
            home.navigate(_STALE_SAFE_PAGES[action])
        elif coin is not None or horizon is not None:
            home.navigate("crypto-desk")
        home.note = _STALE_NOTE
        _LOG.info(
            "Stale guided menu recovered action=%s user_id=%s",
            action or f"select coin={coin} horizon={horizon}",
            interaction.user.id,
        )
        await home.redraw(interaction)


class StaleGuidedMenuViewA(_StaleGuidedMenuBase):
    """First slice of the stale-menu fallback (24 buttons; no selects)."""

    def __init__(self, home_factory: Callable[[int], GuidedHome]) -> None:
        super().__init__(home_factory)
        for action in _STALE_BUTTONS_A:
            self.add_item(_StaleButton(action))


class StaleGuidedMenuViewB(_StaleGuidedMenuBase):
    """Second slice (15 buttons + two full-row selects)."""

    def __init__(self, home_factory: Callable[[int], GuidedHome]) -> None:
        super().__init__(home_factory)
        for action in _STALE_BUTTONS_B:
            self.add_item(_StaleButton(action))
        self.add_item(_StaleCoin())
        self.add_item(_StaleHorizon())


class StaleGuidedMenuViewC(_StaleGuidedMenuBase):
    """Third slice for Live Mode, within Discord's five-row component limit."""

    def __init__(self, home_factory: Callable[[int], GuidedHome]) -> None:
        super().__init__(home_factory)
        for action in _STALE_BUTTONS_C:
            self.add_item(_StaleButton(action))
        self.add_item(_StaleMarket())


class StaleGuidedMenuViewD(_StaleGuidedMenuBase):
    """Fourth slice: room for buttons added after A-C filled up."""

    def __init__(self, home_factory: Callable[[int], GuidedHome]) -> None:
        super().__init__(home_factory)
        for action in _STALE_BUTTONS_D:
            self.add_item(_StaleButton(action))
        self.add_item(_StalePerformanceSection())


def build_stale_guided_menu_views(
    home_factory: Callable[[int], GuidedHome],
) -> tuple[_StaleGuidedMenuBase, ...]:
    """Persistent fallbacks for every guided-menu custom_id.

    The select-bearing B view is capped at 15 buttons plus two selects.
    Extra Live Mode controls reside in a third independent persistent view,
    preserving restart recovery without exceeding Discord's five rows.
    """
    return (
        StaleGuidedMenuViewA(home_factory),
        StaleGuidedMenuViewB(home_factory),
        StaleGuidedMenuViewC(home_factory),
        StaleGuidedMenuViewD(home_factory),
    )

def install_view_dispatch_logging(client: object) -> None:
    """Log-only wrapper around discord.py's ViewStore.dispatch_view.

    A tap that discord.py discards ("View interaction referencing unknown
    view") never reaches bot code, so its trigger could never be proven:
    the warning carries no message_id. This wrapper re-reads the same
    lookup before delegating and logs the message_id, custom_id, and
    whether the found item was detached (view is None) or unknown. It
    never changes dispatch behavior: any failure inside the logging
    leaves the original dispatch untouched, and double-install is a no-op.
    """
    try:
        store = client._connection._view_store  # type: ignore[attr-defined]
    except AttributeError:
        _LOG.warning("RivaL view dispatch logging unavailable: no view store")
        return
    if getattr(store, "_rival_dispatch_logging", False):
        return
    original = store.dispatch_view
    if not callable(original) or not hasattr(store, "_views"):
        _LOG.warning("RivaL view dispatch logging unavailable: unexpected store")
        return

    def _logged_dispatch(component_type: int, custom_id: str, interaction) -> None:
        try:
            message = getattr(interaction, "message", None)
            message_id = message.id if message is not None else None
            key = (component_type, custom_id)
            views = store._views
            item = None
            found_under = None
            if message_id is not None:
                item = views.get(message_id, {}).get(key)
                if item is not None:
                    found_under = "message"
            if item is None:
                item = views.get(None, {}).get(key)
                if item is not None:
                    found_under = "persistent"
            if item is None:
                _LOG.info(
                    "RivaL view dispatch unknown message_id=%s custom_id=%s",
                    message_id, custom_id,
                )
            elif item.view is None:
                # discord.py looks up the message-specific item BEFORE the
                # registered persistent view. A rebuild/timeout can leave a
                # detached item in that slot and shadow the healthy fallback.
                # Drop ONLY that unusable message-specific recoverable entry; then
                # let the original dispatcher find the normal safe fallback.
                # The prefix list is the census of every persistent view
                # registered in setup_hook: the guided/research/data
                # recovery views (which only reopen a fresh, safe page) and
                # the poly/watch/live-calls/hunt views, whose handlers
                # re-validate the tap against persisted state (message id
                # and owner) before acting. rival:poly: was missing from
                # this list, so a detached item on a live DM panel silently
                # discarded every tap on it — including Switch coin &
                # timeframe — while the healthy persistent view sat unused.
                fallback = views.get(None, {}).get(key)
                if (
                    found_under == "message"
                    and custom_id.startswith((
                        "rival:guided:", "rival:research:", "rival:data:",
                        "rival:poly:", "rival:watch:", "rival:live-calls:",
                        "rival:hunt:",
                    ))
                    and fallback is not None
                    and fallback.view is not None
                    and views.get(message_id, {}).get(key) is item
                ):
                    del views[message_id][key]
                    _LOG.warning(
                        "RivaL repaired detached recoverable component "
                        "message_id=%s custom_id=%s; persistent fallback ready",
                        message_id, custom_id,
                    )
                else:
                    _LOG.warning(
                        "RivaL view dispatch DISCARDED detached item "
                        "message_id=%s custom_id=%s found_under=%s item=%r",
                        message_id, custom_id, found_under, item,
                    )
        except Exception:  # noqa: BLE001 - logging must never break dispatch
            _LOG.exception("RivaL view dispatch logging failed")
        return original(component_type, custom_id, interaction)

    try:
        store.dispatch_view = _logged_dispatch
        store._rival_dispatch_logging = True
    except (AttributeError, TypeError):
        _LOG.warning("RivaL view dispatch logging could not be installed")
