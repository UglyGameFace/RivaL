"""Opt-in, restart-safe, automatically edited Polymarket tracking DM.

One private message per user changes in place as genuine current/next Gamma
markets, CLOB books and separately sourced RivaL forecasts change.
No order execution, predicted Polymarket strike or fabricated win probability.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import discord

from parlay_bot.discord_app.polymarket_watch import (
    ASSETS,
    HORIZONS,
    READ_TIMEOUT,
    MarketUnavailable,
    PolymarketListedWindow,
    PolymarketReader,
    PolymarketWindowBoard,
    market_slug,
    unavailable_text,
)
from parlay_bot.perpetuals.desk_feed import EARLIEST_FIRE_S, DeskRelayStore
from parlay_bot.perpetuals.model_league import Contest, league, league_text, settlement_schema
from parlay_bot.perpetuals.polymarket_research import ContractCall, PolymarketResearch
from parlay_bot.storage.hot import RelationalHotStore

if TYPE_CHECKING:
    from parlay_bot.perpetuals.market_store import PerpetualMarketStore

_LOG = logging.getLogger(__name__)
MAX_TRACKERS = 100


@dataclass(frozen=True)
class LivePolymarketTracker:
    user_id: str
    asset: str
    horizon: int
    channel_id: str
    message_id: str
    fingerprint: str


class LivePolymarketBoardStore:
    def __init__(self, store: RelationalHotStore) -> None:
        self.store = store

    def initialize(self) -> None:
        with self.store.connect() as conn:
            conn.executescript(
                """CREATE TABLE IF NOT EXISTS rival_polymarket_live_board (
                    user_id TEXT PRIMARY KEY,
                    asset TEXT NOT NULL,
                    horizon INTEGER NOT NULL,
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rival_polymarket_ping_optout (
                    user_id TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL
                );"""
            )

    @staticmethod
    def _record(row) -> LivePolymarketTracker:
        return LivePolymarketTracker(
            user_id=str(row["user_id"]), asset=str(row["asset"]),
            horizon=int(row["horizon"]), channel_id=str(row["channel_id"]),
            message_id=str(row["message_id"]),
            fingerprint=str(row["fingerprint"]),
        )

    def get(self, user_id: str) -> LivePolymarketTracker | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM rival_polymarket_live_board "
                "WHERE user_id=? AND enabled=1", (user_id,),
            ).fetchone()
        return self._record(row) if row else None

    def active(self) -> list[LivePolymarketTracker]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rival_polymarket_live_board "
                "WHERE enabled=1 ORDER BY user_id LIMIT ?", (MAX_TRACKERS,),
            ).fetchall()
        return [self._record(row) for row in rows]

    def save(self, tracker: LivePolymarketTracker) -> None:
        if (
            tracker.asset not in ASSETS or tracker.horizon not in HORIZONS
            or not all(x.isdecimal() and int(x) > 0 for x in (
                tracker.user_id, tracker.channel_id, tracker.message_id,
            ))
        ):
            raise ValueError("Invalid live Polymarket tracker")
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_polymarket_live_board "
                "(user_id,asset,horizon,channel_id,message_id,fingerprint,"
                "enabled,updated_at) VALUES (?,?,?,?,?, ?,1,?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "asset=excluded.asset,horizon=excluded.horizon,"
                "channel_id=excluded.channel_id,message_id=excluded.message_id,"
                "fingerprint=excluded.fingerprint,enabled=1,"
                "updated_at=excluded.updated_at",
                (tracker.user_id, tracker.asset, tracker.horizon,
                 tracker.channel_id, tracker.message_id, tracker.fingerprint,
                 datetime.now(UTC).isoformat()),
            )

    def changed(self, tracker: LivePolymarketTracker, fingerprint: str) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE rival_polymarket_live_board "
                "SET fingerprint=?,updated_at=? "
                "WHERE user_id=? AND channel_id=? AND message_id=? "
                "AND enabled=1",
                (fingerprint, datetime.now(UTC).isoformat(), tracker.user_id,
                 tracker.channel_id, tracker.message_id),
            )

    def pings_on(self, user_id: str) -> bool:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM rival_polymarket_ping_optout WHERE user_id=?", (user_id,),
            ).fetchone()
        return row is None

    def toggle_pings(self, user_id: str) -> bool:
        """Flip the user's call pings; returns whether pings are now on."""
        with self.store.connect() as conn:
            gone = conn.execute(
                "DELETE FROM rival_polymarket_ping_optout WHERE user_id=?", (user_id,),
            )
            if gone.rowcount:
                return True
            conn.execute(
                "INSERT INTO rival_polymarket_ping_optout (user_id,updated_at) VALUES (?,?) "
                "ON CONFLICT(user_id) DO NOTHING",
                (user_id, datetime.now(UTC).isoformat()),
            )
        return False

    def retarget(self, tracker: LivePolymarketTracker, asset: str, horizon: int) -> bool:
        """Change the market of this exact card in place."""
        if asset not in ASSETS or horizon not in HORIZONS:
            raise ValueError("Invalid live Polymarket tracker")
        with self.store.connect() as conn:
            done = conn.execute(
                "UPDATE rival_polymarket_live_board SET asset=?,horizon=?,fingerprint='',"
                "updated_at=? WHERE user_id=? AND channel_id=? AND message_id=? "
                "AND enabled=1",
                (asset, horizon, datetime.now(UTC).isoformat(), tracker.user_id,
                 tracker.channel_id, tracker.message_id),
            )
        return done.rowcount == 1

    def stop(self, user_id: str) -> bool:
        with self.store.connect() as conn:
            done = conn.execute(
                "UPDATE rival_polymarket_live_board SET enabled=0 "
                "WHERE user_id=? AND enabled=1", (user_id,),
            )
        return done.rowcount == 1

    def can_start(self, user_id: str) -> bool:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM rival_polymarket_live_board "
                "WHERE user_id=? AND enabled=1", (user_id,),
            ).fetchone()
            if row:
                return True
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM rival_polymarket_live_board "
                "WHERE enabled=1",
            ).fetchone()
            return int(count["n"]) < MAX_TRACKERS


def value_line(call: ContractCall, quote) -> str:
    """Is the called side's share price below the model's own chance for it?

    Uses Polymarket's crypto taker fee. The model's chance is its own
    estimate, not a proven probability, and the line says so.
    """
    if quote is None or call.probability_up is None or call.direction not in ("UP", "DOWN"):
        return ""
    chance = call.probability_up if call.direction == "UP" else 1 - call.probability_up
    cost = getattr(quote, "up_cost" if call.direction == "UP" else "down_cost", None)
    if cost is None:
        return "Price check unavailable: exact fees or ten-share depth are missing.\n"
    gap = chance - cost
    verdict = ("✅ cheaper than the model's own chance" if gap > 0
               else "⛔ costs more than the model's own chance — skip at this price")
    return (f"Price check: {call.direction} costs {cost * 100:.0f}¢ with fee; model gives "
            f"{call.direction} {chance:.0%} → {verdict} (model estimate, unproven).\n")


@dataclass(frozen=True)
class DeskCall:
    """One Trading Desk Live 2 call from the relay store, as the
    panel shows it. The Desk fired it; the bot only relays it."""

    call_id: str
    lane: str
    label: str
    asset: str
    horizon: int
    direction: str
    entry_price: float
    window_start: int
    window_end: int
    elapsed_s: float | None = None
    received_at: datetime | None = None
    replay: bool = False
    # S6 callmaker only: the composed engine's PROVING standing line
    # and the moment it decided. Both stay None with the flag off,
    # and every render below is then exactly the pre-cutover one.
    proving_note: str | None = None
    decided_at: datetime | None = None

    @classmethod
    def from_panel_row(cls, row: dict) -> DeskCall:
        received = row.get("received_at")
        return cls(
            call_id=str(row["call_id"]), lane=str(row["lane"]),
            label=str(row["label"]), asset=str(row["asset"]),
            horizon=int(row["horizon"]), direction=str(row["direction"]),
            entry_price=float(row["entry_price"]),
            window_start=int(row["window_start"]),
            window_end=int(row["window_end"]),
            elapsed_s=(float(row["elapsed_s"])
                       if isinstance(row.get("elapsed_s"), (int, float))
                       else None),
            received_at=(datetime.fromisoformat(received)
                         if isinstance(received, str) else None),
            replay=bool(row.get("replay")),
        )


def _elapsed_text(elapsed_s: float | None) -> str:
    if elapsed_s is None:
        return ""
    seconds = int(elapsed_s)
    if seconds < 60:
        return f"fired {seconds}s in"
    return f"fired {seconds // 60}m {seconds % 60:02d}s in"


def desk_ping_text(call: DeskCall) -> str:
    """The call ping: one short line, nothing else — coin and
    timeframe, direction, entry price, close time (ET)."""
    close = datetime.fromtimestamp(call.window_end, UTC).astimezone(
        ZoneInfo("America/New_York"))
    clock = (f"{close.strftime('%I').lstrip('0') or '12'}"
             f":{close.strftime('%M %p')}")
    return (f"{call.asset} {call.horizon}m — {call.direction.upper()} "
            f"@ ${call.entry_price:.2f} · closes {clock}")


def matching_call(board, call, *, asset: str, horizon: int) -> bool:
    return (
        isinstance(call, ContractCall) and board is not None and board.current is not None
        and call.slug == board.current.slug and call.asset == asset and call.horizon == horizon
        and call.expires == board.current.closes
        and call.issued_at <= datetime.now(UTC) < call.expires
    )


# S6 callmaker: what the card says when the composed engine has
# already decided this window and the decision was not an agree —
# the window is decided, not pending, and the card must not keep
# promising a call that can no longer fire.
_DESK_STATE_LINES = {
    "veto": "No call this contract — RivaL's composed engine "
            "vetoed the trigger's call for this window.",
    "skip": "No call this contract — the composed engine reviewed "
            "the trigger's move and did not take it.",
    "capped": "No call this contract — the composed engine refused "
              "the entry: its price was above the $0.75 cap.",
    "cold": "No call this contract — the composed engine is still "
            "warming up on this stream.",
    "unavailable": "No call this contract — the composed engine's "
                   "read was unavailable for this window.",
}


def live_polymarket_embed(
    board: PolymarketWindowBoard | None, snapshot: ContractCall | None, *,
    asset: str, horizon: int, ai_status: str | None = None,
    formula: dict | None = None, league: dict | None = None,
    desk_call: DeskCall | None = None,
    desk_state: str | None = None,
) -> discord.Embed:
    """The live Polymarket panel, in plain words (Nov 11 rewrite).

    The headline call is the Trading Desk's Live 2 call for this
    contract, relayed from the desk-feed store (owner correction
    2026-12-05: Live 2 is the winner). The bot's own research /
    contest forecast never headlines this card — it is not the call
    anyone acts on. Live prices update on their own, and nothing is
    ever guessed or traded.
    """
    current = board.current if board is not None else None
    now = datetime.now(UTC)
    desk_valid = (
        desk_call is not None and current is not None
        and desk_call.asset == asset and desk_call.horizon == horizon
        and desk_call.window_start == int(current.opens.timestamp())
        and desk_call.window_end == int(current.closes.timestamp())
        and desk_call.direction in ("Up", "Down")
        and now < current.closes
    )
    status = (f"Call {desk_call.direction.upper()} @ ${desk_call.entry_price:.2f}"
              if desk_valid else "No call yet")
    embed = discord.Embed(
        title=f"📡 Polymarket • {asset} • {horizon} min | {status}",
        description=(
            "The Trading Desk's call for this contract fired early and is "
            "locked in; the share prices below keep updating on their own."
            if desk_valid else "**No call for this contract yet.** "
            + (ai_status or "The Desk's Live 2 trigger makes one early in "
                            "the contract, if the move qualifies.")
        ), color=discord.Color.blurple() if desk_valid else discord.Color.orange(),
    )
    quote = board.current_quote if board is not None else None
    embed.add_field(
        name="💰 Share prices now",
        value=(f"UP ${quote.up_ask:.2f} • DOWN ${quote.down_ask:.2f} · updated "
               f"<t:{int(quote.quote_at.timestamp())}:R>"
               if quote is not None else unavailable_text(
                   board.quote_unavailable_reason if board else None)),
        inline=False,
    )
    # Menu untangle Phase 3: the Contract Call card has a FIXED field
    # skeleton in a fixed order — Share prices · This contract ·
    # RivaL's call · Limits · proven-here · price-formula · Next
    # contract. A missing fact renders as an explicit not-yet line,
    # never a vanished field, so the card's shape never changes.
    if current is not None:
        source = (quote.resolution_source or "").lower() if quote is not None else ""
        settles = ("Chainlink's price" if "chain.link" in source
                   else "Binance's spot price (not a futures candle)" if "binance.com" in source
                   else "the source in the contract's rules (not verified here)")
        beat = (f"${current.price_to_beat:,.4f}" if current.price_to_beat is not None
                else "not published yet (never estimated from another exchange)")
        embed.add_field(
            name="🎯 This contract",
            value=(f"[Open on Polymarket]({current.url}) • closes "
                   f"<t:{int(current.closes.timestamp())}:R>\n"
                   f"Price to beat: {beat}\nSettles on {settles}."),
            inline=False,
        )
    else:
        embed.add_field(name="🎯 This contract",
                        value="Contract not loaded yet — press Refresh.",
                        inline=False)
    if desk_valid:
        elapsed = _elapsed_text(desk_call.elapsed_s)
        embed.add_field(name=f"🧠 RivaL's call — {desk_call.label}", value=(
            f"**{desk_call.direction.upper()} @ ${desk_call.entry_price:.2f}**"
            + (f" · {elapsed}" if elapsed else "")
            + f" · closes <t:{desk_call.window_end}:R>"
            + (f"\n{desk_call.proving_note}"
               if desk_call.proving_note else "")
        ), inline=False)
        embed.add_field(name="⚠️ Limits", value=(
            "Paper call only — RivaL never trades. The Desk's trigger "
            "proposed this call and RivaL's composed engine agreed "
            "with it; the engine is the call-maker while it proves "
            "itself, and it is scored on this call when the contract "
            "closes."
            if desk_call.proving_note else
            "Paper call only — RivaL never trades. This is the Desk's "
            "call, relayed exactly as it fired; it is scored on this "
            "call when the contract closes."), inline=False)
    else:
        if current is not None and now >= current.closes:
            call_value = "No call this contract — no qualifying move."
        elif current is not None and desk_state in _DESK_STATE_LINES:
            call_value = _DESK_STATE_LINES[desk_state]
        elif current is not None:
            earliest = EARLIEST_FIRE_S.get(horizon, 120)
            opens = int(current.opens.timestamp())
            call_value = (
                f"No call yet — the Desk call can fire from {earliest}s "
                f"in (<t:{opens + earliest}:R>) if the move qualifies.")
        else:
            call_value = "No call yet — the contract hasn't loaded."
        embed.add_field(name="🧠 RivaL's call", value=call_value, inline=False)
        embed.add_field(name="⚠️ Limits", value=(
            "No call, so nothing to act on. RivaL never trades — every "
            "call here is research only."), inline=False)
    embed.add_field(name="🏆 Is any model proven here?",
                    value=league_text(league, asset=asset, horizon=horizon), inline=False)
    if formula is not None and current is not None and formula.get("slug") == current.slug:
        chance = formula["chance_up"]
        embed.add_field(name="📐 Price-formula check (locked)", value=(
            f"**{chance:.0%} UP / {1 - chance:.0%} DOWN**, from "
            f"{formula.get('reference_label', 'the matching spot price')} vs the price to "
            f"beat, the time left and recent price swings "
            f"(<t:{int(formula['at'].timestamp())}:R>). Prices then: UP "
            f"${formula['up_ask']:.2f} • DOWN ${formula['down_ask']:.2f}. "
            f"{formula.get('payoff', 'An approximation')}; price to beat from "
            f"{formula.get('strike_source', 'an unverified source')}. Testing only, not proven."
        ), inline=False)
    else:
        embed.add_field(name="📐 Price-formula check (locked)", value=(
            "No locked price-formula reading for this contract yet."),
            inline=False)
    if board is not None and board.next_window is not None:
        next_window = board.next_window
        pending = (
            "NEXT NOT ISSUED · Awaiting the next contract's published price to beat "
            "and its own contract-native forecast."
            if next_window.price_to_beat is None else
            "NEXT NOT ISSUED · No frozen forecast for this exact next contract."
        )
        embed.add_field(name="⏭️ Next contract", value=(
            f"[Next event]({next_window.url}) • opens "
            f"<t:{int(next_window.opens.timestamp())}:R>\n"
            + pending + " This contract's current call is never reused."
        ), inline=False)
    else:
        embed.add_field(name="⏭️ Next contract",
                        value="Next contract not loaded yet.", inline=False)
    embed.set_footer(text="Research only. No real trades. · Live prices · The Desk's first call is locked")
    return embed


def _receipt_ms(interaction) -> int | None:
    """Milliseconds between the user's tap (Discord's clock) and now."""
    created = getattr(interaction, "created_at", None)
    if not isinstance(created, datetime):
        return None
    return int((datetime.now(UTC) - created).total_seconds() * 1000)


class _DMMarketSelect(discord.ui.Select["LivePolymarketDMView"]):
    """Switch this card to another coin/timeframe without opening /rival."""

    def __init__(self) -> None:
        super().__init__(
            placeholder="Switch coin & timeframe",
            custom_id="rival:poly:dm:market", row=1,
            options=[
                discord.SelectOption(
                    label=f"{asset} • {'1 hour' if horizon == 60 else f'{horizon} min'}",
                    value=f"{asset}:{horizon}",
                )
                for asset in ASSETS for horizon in HORIZONS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.service.handle_dm_action(interaction, "market:" + self.values[0])


class LivePolymarketDMView(discord.ui.View):
    """Restart-persistent DM controls; authorize against the active tracker."""

    def __init__(self, service: LivePolymarketBoardService) -> None:
        super().__init__(timeout=None)
        self.service = service
        self.add_item(_DMMarketSelect())

    @discord.ui.button(
        label="Refresh now", emoji="🔄",
        style=discord.ButtonStyle.secondary, custom_id="rival:poly:dm:refresh",
    )
    async def refresh_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button,
    ) -> None:
        await self.service.handle_dm_action(interaction, "refresh")

    @discord.ui.button(
        label="Stop tracking", emoji="🔕",
        style=discord.ButtonStyle.danger, custom_id="rival:poly:dm:stop",
    )
    async def stop_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button,
    ) -> None:
        await self.service.handle_dm_action(interaction, "stop")

    @discord.ui.button(
        label="Pings on/off", emoji="🔔",
        style=discord.ButtonStyle.secondary, custom_id="rival:poly:dm:pings",
    )
    async def pings_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button,
    ) -> None:
        await self.service.handle_dm_action(interaction, "pings")

    @discord.ui.button(
        label="Track record", emoji="📊",
        style=discord.ButtonStyle.secondary, custom_id="rival:poly:dm:record",
    )
    async def record_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button,
    ) -> None:
        await self.service.handle_dm_action(interaction, "record")


class LivePolymarketBoardService:
    def __init__(
        self, *, bot: discord.Client, store: LivePolymarketBoardStore,
        reader: PolymarketReader, market: PerpetualMarketStore | None,
        research: PolymarketResearch | None = None,
        desk_relay: DeskRelayStore | None = None,
        callmaker: bool = False,
    ) -> None:
        self.bot = bot
        self.store = store
        self.reader = reader
        self.market = market
        self.research = research
        # S6 cutover: while callmaker is on, a relayed call headlines
        # (and pings) only when the composed engine's decision for
        # its window is an agree, and it carries the engine's
        # PROVING label. The bot sets composed_engine when the
        # trigger loop builds it; with the flag off neither is read.
        self.callmaker = bool(callmaker)
        self.composed_engine = None
        # The headline call source: the Desk relay store on the same
        # hot store (its own labeled tables, never the bot's ledgers).
        self.desk_relay = desk_relay or DeskRelayStore(store.store)
        # (asset, horizon) -> the DeskCall behind the latest render,
        # kept for the cycle's ping step.
        self._desk_cache: dict[tuple[str, int], DeskCall | None] = {}
        # The composed engine's decision for the cached window when
        # it was not an agree (veto/skip/cold/unavailable), so the
        # card can say the window was decided. None otherwise.
        self._desk_state_cache: dict[tuple[str, int], str | None] = {}
        self._closed = False
        self.dm_view = LivePolymarketDMView(self)
        self._lock = asyncio.Lock()
        self._cycle_lock = asyncio.Lock()
        self._user_locks: dict[str, asyncio.Lock] = {}
        # In-memory verified source/evidence snapshots. The guided menu
        # renders these without another network or PostgreSQL request.
        self._live_cache: dict[
            tuple[str, int], tuple[datetime, PolymarketWindowBoard, ContractCall | None]
        ] = {}
        self._prime_pending: dict[tuple[str, int], asyncio.Task] = {}
        # user_id -> slug already pinged, so each contract pings once.
        self._pinged: dict[str, str] = {}
        # Decision-time ping loop (see _ping_loop): the task, and the
        # (asset, horizon, window_start) -> decided_at timestamp of
        # every decision the loop has already accounted for, so a
        # restart never replays an old decision as a fresh ping.
        self._ping_task: asyncio.Task | None = None
        self._ping_handled: dict[tuple[str, int, int], float] = {}
        # Optional: the price-formula test (set by the bot) for the card line.
        self.formula = None
        # (computed_at, model_league result): which model, if any, beats the price.
        self._league: tuple[datetime, dict] | None = None

    def peek(self, asset: str, horizon: int) -> tuple[PolymarketWindowBoard, ContractCall | None] | None:
        saved = self._live_cache.get((asset, horizon))
        now = datetime.now(UTC)
        if saved is None or now - saved[0] > timedelta(seconds=20):
            return None
        board = saved[1]
        if board.current is not None and board.current.closes <= now:
            return None
        if board.current_quote is not None and (
            now - board.current_quote.quote_at > timedelta(seconds=25)
            or board.current_quote.expires <= now
        ):
            return board.__class__(
                checked_at=board.checked_at, current=board.current,
                next_window=board.next_window, current_quote=None,
                quote_unavailable_reason="book_stale",
            ), saved[2]
        return board, saved[2]

    async def preview(self, asset: str, horizon: int) -> tuple[PolymarketWindowBoard, ContractCall | None] | None:
        """One short warmup read; never block menu on the model DB pool."""
        if self._closed:
            return None
        cached = self.peek(asset, horizon)
        if cached is not None:
            return cached
        key = (asset, horizon)
        task = self._prime_pending.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._observation(asset, horizon))
            self._prime_pending[key] = task
            def finished(completed, k=key):
                if self._prime_pending.get(k) is completed:
                    self._prime_pending.pop(k, None)
                if not completed.cancelled():
                    completed.exception()
            task.add_done_callback(finished)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=1.2)
        except (TimeoutError, Exception):  # noqa: BLE001 - warmup best effort
            return None
        return self.peek(asset, horizon)

    async def wait_ready(self, asset: str, horizon: int):
        if self._closed:
            return None

        async def finish_market():
            pending = self._prime_pending.get((asset, horizon))
            if pending is not None:
                await asyncio.wait_for(asyncio.shield(pending), timeout=READ_TIMEOUT + 2)
            if self.peek(asset, horizon) is None:
                await self.preview(asset, horizon)
                pending = self._prime_pending.get((asset, horizon))
                if pending is not None:
                    await asyncio.wait_for(asyncio.shield(pending), timeout=READ_TIMEOUT + 2)

        await finish_market()
        cached = self.peek(asset, horizon)
        if cached is not None and self.research is not None and cached[0].current is not None:
            await self.research.wait(cached[0].current.slug)
        # A slow model reply does not make the input order book fresh again.
        await finish_market()
        return self.peek(asset, horizon)

    async def aclose(self):
        self._closed = True
        pending = list(self._prime_pending.values())
        if self._ping_task is not None:
            pending.append(self._ping_task)
            self._ping_task = None
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._prime_pending.clear()

    async def _desk_call(
        self, current, asset: str, horizon: int,
    ) -> DeskCall | None:
        """The panel's call for this exact contract. Any failure
        reads as no call, never as a guessed one.

        Flag off: the Desk Live 2 call from the relay store, exactly
        as before the cutover.

        S6 callmaker: while the flag is on, the panel's call is the
        composed engine's agree for this window, carrying the
        engine's PROVING label and standing note — the relayed call
        when a relay row exists for the window, otherwise the
        decision itself (the relay has been silent since the Desk
        lanes closed on 2026-12-12, so a relay-only source would
        headline nothing forever while the engine keeps deciding).
        A veto, skip, cold, unavailable or capped decision, no
        decision yet, or an unreadable engine all read as no call;
        a non-agree decision is remembered in _desk_state_cache so the card can
        say the window was decided instead of looking undecided.
        Correction 2's off-ramp rides in front of the per-window
        gate: while the engine's presentation state is off, no call
        headlines at all. The relay record itself is never gated."""
        window_start = int(current.opens.timestamp())
        self._desk_state_cache[(asset, horizon)] = None
        row = None
        try:
            row = await asyncio.wait_for(
                asyncio.to_thread(
                    self.desk_relay.panel_call, asset, horizon,
                    window_start),
                timeout=3)
        except Exception:  # noqa: BLE001 - unavailable relay is no row
            row = None
        call = DeskCall.from_panel_row(row) if row is not None else None
        if not self.callmaker:
            return call
        engine = self.composed_engine
        if engine is None:
            return None

        def _gate():
            presentation_state = getattr(
                engine, "presentation_state", None)
            if callable(presentation_state) and not \
                    presentation_state().get("on"):
                return None, None, None
            found = engine.decision_for_window(
                asset=asset, horizon=horizon,
                window_start=window_start)
            if found is None:
                return None, None, None
            decision = str(found.get("decision") or "")
            if decision != "agree":
                return None, None, decision
            return found, engine.proving_note(), "agree"

        try:
            gated = await asyncio.wait_for(
                asyncio.to_thread(_gate), timeout=3)
        except Exception:  # noqa: BLE001 - no decision read, no call
            return None
        if gated is None:
            return None
        found, note, state = gated
        if state not in (None, "agree"):
            self._desk_state_cache[(asset, horizon)] = state
        if found is None:
            return None
        from parlay_bot.perpetuals.polymarket_composed import (
            PRESENTED_LABEL,
        )
        decided = found.get("decided_at")
        decided_at = (datetime.fromisoformat(str(decided))
                      if decided else None)
        if call is not None:
            from dataclasses import replace

            return replace(
                call,
                label=PRESENTED_LABEL,
                proving_note=note,
                decided_at=decided_at,
            )
        # No relay row for this window: the decision itself is the
        # call — direction, entry and timing all come from the
        # engine's own ledger row, never reconstructed.
        direction = str(found.get("direction") or "").upper()
        if direction not in ("UP", "DOWN") \
                or found.get("entry_price") is None:
            return None
        elapsed = None
        issued = found.get("issued_at")
        if issued:
            try:
                elapsed = max(
                    0.0,
                    (datetime.fromisoformat(str(issued))
                     - datetime.fromtimestamp(
                         window_start, UTC)).total_seconds())
            except (ValueError, TypeError):
                elapsed = None
        return DeskCall(
            call_id=str(found.get("slug")
                        or f"{asset}-{horizon}m-{window_start}"),
            lane="composed-engine",
            label=PRESENTED_LABEL,
            asset=asset,
            horizon=int(horizon),
            direction="Up" if direction == "UP" else "Down",
            entry_price=float(found["entry_price"]),
            window_start=window_start,
            window_end=int(current.closes.timestamp()),
            elapsed_s=elapsed,
            received_at=None,
            replay=False,
            proving_note=note,
            decided_at=decided_at,
        )

    async def _observation(
        self, asset: str, horizon: int,
    ) -> tuple[discord.Embed, str]:
        async def load_board():
            try:
                return await asyncio.wait_for(
                    self.reader.window_board(asset, horizon), timeout=READ_TIMEOUT + 1,
                )
            except Exception as exc:  # noqa: BLE001
                # Name the failure: a timeout, a refused book (MarketUnavailable
                # carries its reason, e.g. no_liquidity) and an HTTP error are
                # different problems. Type and reason code only, no payloads.
                # Only MarketUnavailable's fixed codes are logged as a reason;
                # other exception text may echo a remote payload.
                reason = str(exc)[:40] if isinstance(exc, MarketUnavailable) else "-"
                _LOG.warning(
                    "Live Polymarket verified window unavailable asset=%s "
                    "horizon=%dm error=%s reason=%s", asset, horizon,
                    type(exc).__name__, reason,
                )
                return None

        board = await load_board()
        snapshot = None
        desk_call = None
        if board is not None:
            if self.research is not None and board.current_quote is not None:
                snapshot = self.research.observe(board.current_quote)
            elif self.research is not None and board.current is not None:
                # The frozen call does not depend on the live quote. Near the
                # close one side of the book often empties (no_liquidity) and
                # the quote drops out for seconds at a time; the card must keep
                # showing the stored call instead of falling back to WAIT.
                snapshot = self.research.peek(board.current.slug)
            snapshot = await self._qualified_call(board, snapshot, asset, horizon)
            self._live_cache[(asset, horizon)] = (datetime.now(UTC), board, snapshot)
            if board.current is not None:
                desk_call = await self._desk_call(board.current, asset, horizon)
            self._desk_cache[(asset, horizon)] = desk_call
            if board.current_quote is not None and (
                datetime.now(UTC) - board.current_quote.quote_at
                > timedelta(seconds=8)
            ):
                # The research/desk reads above can take seconds under
                # load, so a quote that was fresh when the board loaded
                # can be old by the time the card is built (the owner's
                # panel showed a 27 s-old quote as "now" prices on
                # 2026-12-24). Reload the board once; the desk call is
                # keyed to the contract and stands, only the quote and
                # its snapshot are re-derived, and only for the same
                # contract -- a rolled window keeps the board it has.
                fresh_board = await load_board()
                if fresh_board is not None and fresh_board.current is not None \
                        and board.current is not None \
                        and fresh_board.current.slug == board.current.slug:
                    board = fresh_board
                    if self.research is not None and board.current_quote is not None:
                        snapshot = self.research.observe(board.current_quote)
                    elif self.research is not None and board.current is not None:
                        snapshot = self.research.peek(board.current.slug)
                    snapshot = await self._qualified_call(
                        board, snapshot, asset, horizon)
                    self._live_cache[(asset, horizon)] = (
                        datetime.now(UTC), board, snapshot)
        reading = None
        if self.formula is not None and board is not None and board.current is not None:
            latest = self.formula.latest.get(board.current.slug)
            if latest is not None and latest["slug"] == board.current.slug:
                reading = latest
        embed = live_polymarket_embed(
            board, snapshot, asset=asset, horizon=horizon, formula=reading,
            desk_call=desk_call,
            desk_state=self._desk_state_cache.get((asset, horizon)),
            league=self._league_entry(asset, horizon, board.current_quote if board else None),
            ai_status=(self.research.refresh_note(board.current.slug) if snapshot is not None
                       else self.research.status(board.current.slug)
                       if self.research is not None and board is not None and board.current is not None else None),
        )
        # No live clock in the fingerprint: unchanged markets never spam edits.
        digest = hashlib.sha256(
            ("dm-controls-v1|" + str(embed.to_dict())).encode("utf-8"),
        ).hexdigest()
        return embed, digest

    async def handle_dm_action(
        self, interaction: discord.Interaction, action: str,
    ) -> None:
        """Acknowledge quickly and authorize by user, channel, and current card."""
        started = time.monotonic()
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.HTTPException as exc:
            # Discord already gave up (10062): record how late the tap arrived.
            _LOG.warning("RivaL DM control not acknowledged action=%s receipt_ms=%s reason=%s",
                         action, _receipt_ms(interaction), type(exc).__name__)
            return
        receipt, ack = _receipt_ms(interaction), int((time.monotonic() - started) * 1000)
        (_LOG.warning if (receipt or 0) + ack > 2000 else _LOG.info)(
            "RivaL DM control action=%s receipt_ms=%s ack_ms=%d", action, receipt, ack)
        message = interaction.message
        message_id = str(message.id) if message is not None else ""
        channel_id = str(interaction.channel_id)
        user_id = str(interaction.user.id)
        try:
            if action == "stop":
                stopped = await asyncio.wait_for(
                    self.stop(int(user_id), expected_message_id=message_id,
                              expected_channel_id=channel_id), timeout=8,
                )
                notice = ("Tracking stopped. Your DM card is now inactive."
                          if stopped else "This is an older panel. Open /rival → Live Panel.")
            elif action == "refresh":
                updated = await self._patient_refresh(interaction, user_id, channel_id,
                                                      message_id)
                notice = ("Live panel refreshed." if updated
                          else "This is an older or inactive panel. Use /rival → Live Panel.")
            elif action in ("pings", "record") or action.startswith("market:"):
                tracker = await asyncio.to_thread(self.store.get, user_id)
                if (tracker is None or tracker.channel_id != channel_id
                        or tracker.message_id != message_id):
                    notice = "This is an older or inactive panel. Use /rival → Live Panel."
                elif action == "pings":
                    on = await asyncio.to_thread(self.store.toggle_pings, user_id)
                    notice = ("🔔 Pings ON: one short message when the Desk's "
                              "call fires for this contract." if on else
                              "🔕 Pings OFF: the card still updates, but no new messages.")
                elif action == "record":
                    notice = (f"**{tracker.asset} {tracker.horizon}m on Polymarket**\n"
                              + league_text(self._league_entry(tracker.asset, tracker.horizon),
                                                   asset=tracker.asset, horizon=tracker.horizon)
                              + "\nFor your own next-calls scorecard: /rival → Bot Performance "
                              "→ Track Next Predictions.")
                else:
                    asset, _, horizon_text = action.removeprefix("market:").partition(":")
                    horizon = int(horizon_text) if horizon_text.isdecimal() else 0
                    if asset not in ASSETS or horizon not in HORIZONS:
                        notice = "Unsupported market."
                    else:
                        async with self._user_locks.setdefault(user_id, asyncio.Lock()):
                            moved = await asyncio.to_thread(
                                self.store.retarget, tracker, asset, horizon)
                        updated = moved and await self._patient_refresh(
                            interaction, user_id, channel_id, message_id)
                        notice = (f"This card now tracks {asset} "
                                  f"{'1h' if horizon == 60 else f'{horizon}m'}."
                                  if updated else "Could not switch this card. Try again.")
            else:
                notice = "Unsupported panel action."
        except (TimeoutError, discord.HTTPException):
            _LOG.warning("RivaL live DM control failed action=%s user=%s",
                         action, user_id)
            notice = "Live panel action unavailable. The next automatic update will retry."
        await interaction.followup.send(notice, ephemeral=True)

    async def _patient_refresh(self, interaction, user_id: str, channel_id: str,
                               message_id: str) -> bool:
        """Refresh the card; if slow, say so and keep the SAME refresh going.

        A 13 s give-up left the card stale and asked for another press while
        the first refresh's reads were still finishing.
        """
        task = asyncio.ensure_future(self.refresh_dm(user_id, channel_id, message_id))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=13)
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            task.cancel()
            raise
        try:
            await interaction.followup.send(
                "⏳ Still updating: the card will change by itself when the check "
                "finishes. No need to press again.", ephemeral=True)
        except discord.HTTPException:
            pass
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=32)
        except TimeoutError:
            task.cancel()
            raise

    async def refresh_dm(
        self, user_id: str, channel_id: str, message_id: str,
    ) -> bool:
        async with self._user_locks.setdefault(user_id, asyncio.Lock()):
            tracker = await asyncio.to_thread(self.store.get, user_id)
            if (tracker is None or tracker.channel_id != channel_id
                    or tracker.message_id != message_id):
                return False
            embed, fingerprint = await self._observation(tracker.asset, tracker.horizon)
            channel = self.bot.get_partial_messageable(int(channel_id))
            await asyncio.wait_for(
                channel.get_partial_message(int(message_id)).edit(
                    embed=embed, view=self.dm_view,
                ), timeout=5,
            )
            await asyncio.to_thread(self.store.changed, tracker, fingerprint)
            return True

    async def start(self, user: discord.abc.User, *,
                    asset: str, horizon: int) -> tuple[bool, str]:
        if asset not in ASSETS or horizon not in HORIZONS:
            return False, "Select BTC, ETH, SOL or XRP and 5m/15m/1h."
        async with self._lock, self._user_locks.setdefault(str(user.id), asyncio.Lock()):
            previous = await asyncio.to_thread(self.store.get, str(user.id))
            if not await asyncio.to_thread(self.store.can_start, str(user.id)):
                return False, "The automatic live tracker is at capacity."
            embed, fingerprint = await self._observation(asset, horizon)
            if horizon == 60:
                observed = self.peek(asset, horizon)
                if observed is None or (
                    observed[0].current is None and observed[0].next_window is None
                ):
                    return False, "No verified hourly Polymarket contract is listed right now."
            try:
                channel = user.dm_channel or await asyncio.wait_for(
                    user.create_dm(), timeout=5,
                )
                # One automatically edited panel per user. Reopening moves
                # the panel to the bottom of the DM without retaining stale
                # panels or sending mid-contract flip notifications.
                sent = await asyncio.wait_for(
                    channel.send(embed=embed, view=self.dm_view), timeout=5,
                )
                message_id = str(sent.id)
                if previous is not None and previous.message_id != message_id:
                    try:
                        old = self.bot.get_partial_messageable(int(previous.channel_id))
                        await asyncio.wait_for(
                            old.get_partial_message(int(previous.message_id)).edit(
                                embed=discord.Embed(
                                    description="This card moved to a newer message below.",
                                    color=discord.Color.dark_grey(),
                                ), view=None), timeout=5,
                        )
                    except (TimeoutError, discord.HTTPException):
                        _LOG.info("Old Polymarket tracker card could not be retired")
            except (TimeoutError, discord.HTTPException) as exc:
                _LOG.warning(
                    "Live Polymarket tracker DM unavailable user=%s reason=%s",
                    user.id, type(exc).__name__,
                )
                return False, "DM unavailable. No active tracker confirmed."
            await asyncio.to_thread(
                self.store.save, LivePolymarketTracker(
                    user_id=str(user.id), asset=asset, horizon=horizon,
                    channel_id=str(channel.id), message_id=message_id,
                    fingerprint=fingerprint,
                ),
            )
            return True, (
                f"Auto-tracking {asset} {horizon}m: live panel moved to the bottom of your DMs. "
                "The same panel keeps updating live market prices and the Desk's "
                "call for each contract. You get one short ping when it fires."
            )

    async def stop(
        self, user_id: int, *, expected_message_id: str | None = None,
        expected_channel_id: str | None = None,
    ) -> bool:
        async with self._user_locks.setdefault(str(user_id), asyncio.Lock()):
            previous = await asyncio.to_thread(self.store.get, str(user_id))
            if (expected_message_id is not None and
                    (previous is None or previous.message_id != expected_message_id
                     or previous.channel_id != expected_channel_id)):
                return False
            ended = await asyncio.to_thread(self.store.stop, str(user_id))
            if previous is not None and ended:
                try:
                    channel = self.bot.get_partial_messageable(
                        int(previous.channel_id),
                    )
                    await asyncio.wait_for(
                        channel.get_partial_message(
                            int(previous.message_id)
                        ).edit(embed=discord.Embed(
                            title="Live Polymarket tracking stopped",
                            description="This card is no longer updating. "
                                        "Use /rival → Live Mode to restart.",
                            color=discord.Color.orange(),
                        ), view=None), timeout=5,
                    )
                except (TimeoutError, discord.HTTPException):
                    _LOG.info("Stopped tracker; original DM could not be edited")
            return ended

    def contest_models(self, asset: str, horizon: int) -> list[dict] | None:
        """Every contest model's latest score here, from memory; None if stale.

        Reads the league the board already refreshes every 10 minutes, so
        the Performance page never recomputes it.
        """
        if self._league is None or datetime.now(UTC)-self._league[0] > timedelta(minutes=20):
            return None
        entry = self._league[1].get("markets", {}).get((asset, horizon))
        return list(entry.get("models", [])) if entry else []

    def _league_entry(self, asset: str, horizon: int, quote=None) -> dict:
        empty = {"models": [], "champion": None}
        if self._league is None or datetime.now(UTC)-self._league[0] > timedelta(minutes=20):
            return empty
        result = self._league[1]
        valid_until = result.get("valid_until")
        if valid_until is not None and datetime.now(UTC) >= valid_until:
            return empty
        entry = result["markets"].get((asset, horizon), empty)
        if quote is None:
            saved = self._live_cache.get((asset, horizon))
            quote = saved[1].current_quote if saved else None
        schema = settlement_schema(quote) if quote is not None else None
        if schema is None:
            saved = self._live_cache.get((asset, horizon))
            schema = getattr(saved[2], "settlement_schema", None) if saved else None
        return entry.get("scopes", {}).get(schema, empty)

    async def _qualified_call(self, board, snapshot, asset, horizon):
        quote = board.current_quote
        entry = self._league_entry(asset, horizon, quote)
        model = entry.get("champion")
        store = getattr(getattr(self.research, "learner", None), "store", None)
        if store is None or board.current is None:
            return snapshot if model is None else None
        try:
            contest = self.formula.contest if self.formula is not None else Contest(store)
            row = await asyncio.wait_for(asyncio.to_thread(
                contest.display_call, board.current.slug, model), timeout=3)
        except Exception:  # noqa: BLE001 - unavailable champion cannot create a call
            return None
        if row is None or (quote is not None and (
                row["schema_key"] != settlement_schema(quote) or row["condition_id"] != quote.condition_id)):
            return None
        research = not row["qualified_at_issue"]
        p = float(row["probability_up"])
        direction = ("UP" if p > .5 else "DOWN" if p < .5 else "WAIT") if research else row["direction"]
        return ContractCall(
            slug=row["slug"], asset=asset, horizon=horizon,
            issued_at=datetime.fromisoformat(row["issued_at"]),
            expires=datetime.fromisoformat(row["expires_at"]), direction=direction,
            model=row["model"], thesis=(
                f"{p:.1%} UP / {1-p:.1%} DOWN. Frozen research forecast; no verified edge."
                if research else "Contest-qualified model; first checkpoint call is frozen."),
            risk="Prospective paper evidence; executable fills and future profit are unverified.",
            evidence_sha256=row["evidence_sha256"], kind="model",
            probability_up=p, settlement_schema=row["schema_key"],
            condition_id=row["condition_id"],
            qualified_at_issue=row["qualified_at_issue"],
        )

    async def _refresh_league(self) -> None:
        """Recompute the per-market contest at most every 10 minutes."""
        now = datetime.now(UTC)
        if self._league is not None and now - self._league[0] < timedelta(minutes=10):
            return
        store = getattr(getattr(self.research, "learner", None), "store", None)
        if store is None:
            return
        try:
            result = await asyncio.wait_for(asyncio.to_thread(league, store), timeout=20)
        except Exception:  # noqa: BLE001 - keep the last result; never guess a champion
            _LOG.info("Model league refresh unavailable")
            return
        self._league = (now, result)

    async def cycle(self) -> int:
        """Deliver each shared market when ready; slow peers cannot delay it."""
        self._ensure_ping_loop()
        await self._refresh_league()
        async with self._cycle_lock:
            trackers = await asyncio.to_thread(self.store.active)
            by_key: dict[tuple[str, int], list[LivePolymarketTracker]] = {}
            for tracker in trackers:
                by_key.setdefault((tracker.asset, tracker.horizon), []).append(tracker)
            budget = asyncio.Semaphore(8)
            # Quote/event reads are limited separately from message edits.
            # Without this budget twelve tracked asset/timeframe boards can
            # launch twelve simultaneous Gamma + dual-CLOB lookups on top of
            # the independent background bulk scanner, exhausting host HTTP
            # connections and creating synchronized request timeouts.
            observation_budget = asyncio.Semaphore(4)

            async def update(tracker, embed, fingerprint) -> int:
                async with budget, self._user_locks.setdefault(tracker.user_id, asyncio.Lock()):
                    # A Stop or retarget during this shared read takes effect
                    # before editing. Never restore the previous target's card.
                    current = await asyncio.to_thread(self.store.get, tracker.user_id)
                    if current != tracker or tracker.fingerprint == fingerprint:
                        return 0
                    try:
                        channel = self.bot.get_partial_messageable(int(tracker.channel_id))
                        await asyncio.wait_for(
                            channel.get_partial_message(int(tracker.message_id)).edit(
                                embed=embed, view=self.dm_view,
                            ), timeout=5,
                        )
                    except discord.NotFound as exc:
                        if exc.code != 10008:
                            # Unknown channel, not an erased message: do not
                            # send into an unverified destination or opt out.
                            _LOG.warning("Live Polymarket DM destination missing user=%s code=%s",
                                         tracker.user_id, exc.code)
                            return 0
                        try:
                            # A deleted card should not silently disable tracking.
                            # This user lock also prevents Stop/re-target races.
                            sent = await asyncio.wait_for(
                                channel.send(embed=embed, view=self.dm_view), timeout=5,
                            )
                            await asyncio.to_thread(
                                self.store.save,
                                LivePolymarketTracker(
                                    user_id=tracker.user_id, asset=tracker.asset,
                                    horizon=tracker.horizon, channel_id=tracker.channel_id,
                                    message_id=str(sent.id), fingerprint=fingerprint,
                                ),
                            )
                            _LOG.info("Recovered deleted live Polymarket DM panel user=%s",
                                      tracker.user_id)
                            return 1
                        except (TimeoutError, discord.HTTPException):
                            _LOG.warning("Could not restore deleted Polymarket DM user=%s",
                                         tracker.user_id)
                            return 0
                    except (discord.HTTPException, TimeoutError) as exc:
                        _LOG.warning(
                            "Live Polymarket DM update failed user=%s reason=%s",
                            tracker.user_id, type(exc).__name__,
                        )
                    else:
                        await asyncio.to_thread(self.store.changed, tracker, fingerprint)
                        return 1
                    return 0

            async def observe(key, members) -> int:
                try:
                    async with observation_budget:
                        embed, fingerprint = await self._observation(*key)
                    # Release the quote-read budget before Discord edits.
                    # One slow DM must not block another verified book.
                    changed = sum(await asyncio.gather(*(
                        update(tracker, embed, fingerprint) for tracker in members
                    )))
                    saved = self._live_cache.get(key)
                    desk_call = self._desk_cache.get(key)
                    if saved is not None and desk_call is not None:
                        await asyncio.gather(*(
                            self._ping(tracker, saved[1], desk_call)
                            for tracker in members
                        ))
                    return changed
                except Exception:  # noqa: BLE001 - independent markets stay live
                    _LOG.exception("Live Polymarket board update failed asset=%s horizon=%s", *key)
                    return 0

            return sum(await asyncio.gather(*(
                observe(key, members) for key, members in by_key.items()
            )))

    async def _ping(self, tracker: LivePolymarketTracker, board,
                    call: DeskCall, *, decision_fresh: bool = False) -> bool:
        """One new DM (which notifies) when the Desk's Live 2 call for
        the tracked contract lands in the relay store.

        Freshness is measured on when the call became presentable
        (within the last minute) with more than a minute of the
        window left, so a restart never pings an old call and nothing
        pings in a contract's final minute. Replay rows never ping.
        Once per contract per user. Edits to the live card do not
        notify on Discord, so this is a separate one-line message.

        ``decision_fresh`` is the decision-time loop's path
        (_ping_loop): its own watermark is the freshness guard (it
        accounts for each decision the moment it first sees it and
        never replays one that predates its prime grace), so the
        60-second freshness conjunct below -- the render cycle's
        guard -- does not apply. Every other rule is identical.
        Returns whether the ping was sent.
        """
        now = datetime.now(UTC)
        # Freshness is measured on when the call became presentable:
        # the relay receipt normally, but under the S6 callmaker the
        # composed decision is what makes the call presentable, and
        # it can land minutes after the receipt — so a callmaker
        # call's freshness runs from its decision time. decided_at
        # is None whenever the flag is off, which leaves the receipt
        # rule exactly as it was.
        stamp = (call.decided_at if call.decided_at is not None
                 else call.received_at)
        if (call.direction not in ("Up", "Down")
                or call.replay
                or board is None or board.current is None
                or call.asset != tracker.asset
                or call.horizon != tracker.horizon
                or call.window_start != int(board.current.opens.timestamp())
                or call.window_end != int(board.current.closes.timestamp())
                or stamp is None
                or (not decision_fresh
                    and not timedelta(0) <= now - stamp <= timedelta(seconds=60))
                or call.window_end - now.timestamp() <= 60
                or self._pinged.get(tracker.user_id) == call.call_id):
            return False
        self._pinged[tracker.user_id] = call.call_id
        if len(self._pinged) > 2 * MAX_TRACKERS:
            self._pinged = {tracker.user_id: call.call_id}
        current = await asyncio.to_thread(self.store.get, tracker.user_id)
        if current is None or (current.asset, current.horizon) != (tracker.asset, tracker.horizon):
            return False
        if not await asyncio.to_thread(self.store.pings_on, tracker.user_id):
            return False
        try:
            channel = self.bot.get_partial_messageable(int(tracker.channel_id))
            await asyncio.wait_for(
                channel.send(content=desk_ping_text(call)), timeout=5)
        except (discord.HTTPException, TimeoutError) as exc:
            _LOG.warning("Live Polymarket call ping failed user=%s reason=%s",
                         tracker.user_id, type(exc).__name__)
            return False
        if call.decided_at is not None:
            _LOG.info(
                "Live Polymarket call ping sent user=%s slug=%s "
                "decided_at=%s lag_s=%.1f",
                tracker.user_id, call.call_id,
                call.decided_at.isoformat(),
                (datetime.now(UTC) - call.decided_at).total_seconds())
        return True

    # -- Decision-time ping loop ------------------------------------
    # The render cycle above only notices a decision when it next
    # runs, and under load its ping trailed the decision by up to a
    # minute (measured 2026-12-24: pings followed decisions by
    # 0-60 s, mean ~30 s). The owner asked for the ping "as soon as
    # RivaL can determine it" (2026-12-24): this loop polls the
    # composed engine's decision for each tracked scope every
    # _PING_POLL_S seconds and fires the ping the moment an agree
    # exists, so the decided->ping lag is the poll interval plus one
    # Discord send, not the render cycle. It changes nothing about
    # when decisions are made -- that timing is the caller's design.

    _PING_POLL_S = 3.0
    # A decision already older than this when the loop first sees
    # its window counts as pre-existing (e.g. it landed before a bot
    # restart) and is accounted for without pinging; anything
    # younger is still actionable and pings on first sight.
    _PING_PRIME_GRACE_S = 120.0

    def _ensure_ping_loop(self) -> None:
        if self._ping_task is not None or not self.callmaker:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._ping_task = loop.create_task(self._ping_loop())

    async def _ping_loop(self) -> None:
        trackers: list[LivePolymarketTracker] = []
        trackers_at = 0.0
        while not self._closed:
            try:
                if time.monotonic() - trackers_at > 15:
                    trackers = await asyncio.to_thread(self.store.active)
                    trackers_at = time.monotonic()
                await self._ping_tick(trackers)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad tick never kills the loop
                _LOG.exception("Live Polymarket ping loop tick failed")
            await asyncio.sleep(self._PING_POLL_S)

    async def _ping_tick(self, trackers: list[LivePolymarketTracker]) -> None:
        if self.composed_engine is None:
            return
        now = datetime.now(UTC)
        by_key: dict[tuple[str, int], list[LivePolymarketTracker]] = {}
        for tracker in trackers:
            by_key.setdefault((tracker.asset, tracker.horizon), []).append(tracker)
        for (asset, horizon), members in by_key.items():
            await self._ping_scope(asset, horizon, members, now)

    async def _ping_scope(self, asset: str, horizon: int,
                          members: list[LivePolymarketTracker],
                          now: datetime) -> None:
        period = horizon * 60
        start_ts = int(now.timestamp()) // period * period
        opens = datetime.fromtimestamp(start_ts, UTC)
        # Window identity is arithmetic for these aligned markets;
        # _desk_call needs only the bounds, and every fact it
        # presents still comes from the relay/decision rows.
        current = PolymarketListedWindow(
            asset=asset, horizon=horizon,
            slug=market_slug(asset, horizon, opens),
            opens=opens, closes=opens + timedelta(seconds=period),
            accepting_orders=True, price_to_beat=None,
        )
        # _desk_call records non-agree states for the render cycle;
        # preserve whatever the cycle last recorded so this poll
        # never clears the card's decided-state line mid-render.
        prior_state = self._desk_state_cache.get((asset, horizon))
        call = await self._desk_call(current, asset, horizon)
        self._desk_state_cache[(asset, horizon)] = prior_state
        if call is None or call.decided_at is None:
            return
        decided_ts = call.decided_at.timestamp()
        key = (asset, horizon, start_ts)
        if self._ping_handled.get(key) == decided_ts:
            return
        first_sight = key not in self._ping_handled
        self._ping_handled[key] = decided_ts
        for old in [k for k in self._ping_handled
                    if k[2] < start_ts - 2 * period]:
            self._ping_handled.pop(old, None)
        if first_sight and now.timestamp() - decided_ts > self._PING_PRIME_GRACE_S:
            return  # pre-existing decision; a restart never replays it
        if call.window_end - now.timestamp() <= 60:
            return  # final minute: nothing actionable left to ping
        board = PolymarketWindowBoard(
            checked_at=now, current=current, next_window=None,
            current_quote=None)
        for tracker in members:
            await self._ping(tracker, board, call, decision_fresh=True)
