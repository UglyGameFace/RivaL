"""Owner target-line calls: the owner names a line, RivaL calls it.

The owner gives a coin, a target line (a price) and a settle time —
optionally naming the Polymarket or Kalshi market the line belongs
to. RivaL fetches everything else itself: the live exchange-blend
spot (the production SpotReference composite, the same read the live
big-gap caller consults), realized volatility from the composite's
trailing one-minute closes, and the venues' own prices. The fair
price is the reviewed digital-option formula
(``price_formula.chance_up``) with the owner's line in the strike
role — no second price engine, no invented inputs.

Venue follow is automatic (owner order 2026-12-31): every request
looks up BOTH venues for the coin and the settle time — the
Polymarket Up/Down window ending at the settle, and the Kalshi
above/below strike ladder expiring at the settle, closest strike to
the owner's line — whether or not the owner named a market. A named
market keeps precedence for its own venue's identification; a
lookup that fails or finds nothing simply shows no venue for that
side and never blocks the call. Every found venue's price is on the
card, labeled with the venue's own line when that line differs.

The discipline is the live engine's, unchanged:

- a stale or abstaining blend read refuses (no call on old prices);
- a line the fair price cannot separate from a coin flip refuses
  (near-tie: the favored side under ``NEAR_TIE_MIN_SIDE``);
- a call whose favored side is already priced at or beyond
  ``ALREADY_DECIDED_MIN_SIDE`` still counts, still logs and still
  grades — but the card flags it ALREADY DECIDED, because the move
  already happened and there is nothing left in it (a label,
  never a refusal);
- against a venue price on the SAME line, a call must clear the
  venue's own fee — fair minus venue price minus fee at or below
  zero is a no-call, the composed engine's skip rule;
- a venue price is shown only when it was actually fetched, and is
  labeled with the venue's own line when that line differs.

Every request — call or no-call — is logged in its own family
(``rival_owner_line_calls``), separate from the engine's big-gap
record and from every gate. At settle time each row is graded: when
a found venue's line matches the owner's line (within the same
tolerance the fee rule uses), that venue's published result grades
the call — the closer line when both match; a Kalshi market the
owner named by ticker keeps the shipped rule (its published
expiration value answers the owner's line even when its strike is
a different line); otherwise the blend print at the settle moment
grades. The basis is labeled on the row (``kalshi_result`` /
``polymarket_result`` / ``blend_print_at_settle``). Calls only:
this module never places a bet or an order on any venue.

Two doors, one call path (owner order 2026-12-30): the Discord
``/line`` command and the Trading Desk face both run through
``request_call``. Each row carries its door in ``source``
(``discord`` / ``desk``) so the two are distinguishable on the one
record, and a Desk request carries the worker's request id in
``request_key`` — a repeat delivery of the same Desk request
returns the stored card instead of logging a second row, so a
Desk-submitted call can never double-count.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from parlay_bot.discord_app.kalshi_public import _ROOT as KALSHI_ROOT
from parlay_bot.perpetuals.kalshi_updown import kalshi_fee
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.price_formula import chance_up, per_second_sigma
from parlay_bot.perpetuals.stock_outcomes import (
    parse_kalshi_resolution,
    parse_polymarket_resolution,
)

_LOG = logging.getLogger(__name__)
MODEL = "owner-line-v1"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
ET = ZoneInfo("America/New_York")
GAMMA = "https://gamma-api.polymarket.com"

# The Polymarket reader's own "too late" line for a new alert.
MIN_SECONDS_LEFT = 90.0
# A week is the furthest settle time a line call may name; the
# grader gives up a day after settle, so nothing may park longer.
MAX_SECONDS_LEFT = 7 * 24 * 3600.0
# The composite stamps its read with the OLDEST source in the
# quorum (each source already at most 15 s old at combine time);
# a read older than this at consult time is stale, full stop.
STALE_AFTER_SECONDS = 30.0
# Near-tie: the favored side's fair price must reach this before
# RivaL will call a direction. Under it the honest answer is that
# the line is a coin flip for the time left.
NEAR_TIE_MIN_SIDE = 0.60
# Already decided: at or beyond this fair price for the favored
# side, the move has already happened — the call still stands, but
# the card and the record flag it so a 98¢ "win" never presents as
# a live call. A label only; it never refuses anything.
ALREADY_DECIDED_MIN_SIDE = 0.95
# A venue line within this relative distance of the owner's line
# is the same line (the venue's published strike vs the owner's
# rounding of it); beyond it the venue price is context, labeled
# with the venue's own line, and never gap-judged.
LINE_MATCH_REL_TOLERANCE = 0.001
# Auto-follow: the Polymarket windows probed for a settle time, in
# preference order — the longest window ending exactly at the
# settle is the venue's headline market for that moment.
POLYMARKET_AUTO_HORIZONS = (60, 15, 5)
# Auto-follow: the Kalshi above/below series per asset — the
# strike ladder whose markets expire on the hour marks (all four
# verified against the venue's series list 2026-12-31; the series
# carries strike_type "greater" markets with a floor_strike).
KALSHI_ABOVE_SERIES = {
    "BTC": "KXBTCD", "ETH": "KXETHD",
    "SOL": "KXSOLD", "XRP": "KXXRPD",
}
# A Kalshi market belongs to the owner's settle when its close
# time lands within this of it (the venue's closes are exact hour
# marks; the slack only absorbs stamp dust).
KALSHI_CLOSE_TOLERANCE_SECONDS = 1.0
# Grading retries until this long past settle, then the row is
# marked ungradeable rather than retried forever.
GRADE_GIVE_UP_AFTER = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_owner_line_calls (
    call_key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    asset TEXT NOT NULL,
    line DOUBLE PRECISION NOT NULL,
    settle_at TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    side TEXT,
    source TEXT NOT NULL DEFAULT 'discord',
    request_key TEXT,
    spot DOUBLE PRECISION,
    sigma_per_second DOUBLE PRECISION,
    seconds_left DOUBLE PRECISION,
    fair_up DOUBLE PRECISION,
    fair_side DOUBLE PRECISION,
    already_decided INTEGER NOT NULL DEFAULT 0,
    venue TEXT,
    venue_ref TEXT,
    venue_line DOUBLE PRECISION,
    venue_side_price DOUBLE PRECISION,
    venue_fee DOUBLE PRECISION,
    gap DOUBLE PRECISION,
    edge_after_fee DOUBLE PRECISION,
    venues_json TEXT,
    evidence_json TEXT,
    graded_at TEXT,
    grade_basis TEXT,
    reference_at_settle DOUBLE PRECISION,
    outcome_up INTEGER,
    won INTEGER
);
CREATE INDEX IF NOT EXISTS idx_owner_line_calls_pending
    ON rival_owner_line_calls (settle_at, graded_at);
"""

_COLUMNS = (
    "call_key", "model", "requested_at", "asset", "line", "settle_at",
    "decision", "reason", "side", "source", "request_key",
    "spot", "sigma_per_second",
    "seconds_left", "fair_up", "fair_side", "already_decided",
    "venue", "venue_ref",
    "venue_line", "venue_side_price", "venue_fee", "gap",
    "edge_after_fee", "venues_json", "evidence_json",
)

# The plain reason for each refusal code, for rebuilding a stored
# card whose evidence predates the card context (the consult itself
# always stores its own reason text in the evidence).
_REASON_TEXT = {
    "stale_read": ("The live price read is not fresh enough to "
                   "call from right now."),
    "too_late": "Too close to the settle time to call honestly.",
    "no_fair_price": ("There is not enough price history yet to "
                      "price this line."),
    "near_tie": ("The line is too close to the price for the time "
                 "left — a coin flip, not a call."),
    "no_room_after_fees": ("The venue's price already has this "
                           "covered — no room left after its fee."),
}

_SOURCES = ("discord", "desk")


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.utcoffset() is None:
        return None  # a naive stamp fails closed, never local-time guessing
    return parsed.astimezone(UTC)


# ---------------------------------------------------------------------------
# Owner input parsing (pure)
# ---------------------------------------------------------------------------

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$", re.IGNORECASE)
_CLOCK = re.compile(
    r"^(\d{1,2}):(\d{2})\s*([aApP][mM])?$")
_POLYMARKET_SLUG = re.compile(
    r"^(btc|eth|sol|xrp)-updown-(5m|15m|1h)-(\d+)$", re.IGNORECASE)
_KALSHI_TICKER = re.compile(r"^KX[A-Z0-9]+(?:-[A-Z0-9]+)+$", re.IGNORECASE)


def parse_settle(text: str, *, now: datetime) -> datetime:
    """The owner's settle time as an aware UTC datetime.

    Accepted shapes: a duration from now (``30m``, ``2h``, ``90s``,
    ``1d``, or a bare number of minutes), an Eastern clock time
    (``16:00``, ``4:00 PM`` — today, or tomorrow when today's has
    passed), or a full ISO datetime with an offset. Anything else
    raises ValueError with a plain message for the owner.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Give a settle time — e.g. 30m, 2h, or 4:00 PM.")
    match = _DURATION.match(raw)
    if match:
        amount = float(match.group(1))
        unit = match.group(2).lower()
        seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return now.astimezone(UTC) + timedelta(seconds=seconds)
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return now.astimezone(UTC) + timedelta(minutes=float(raw))
    match = _CLOCK.match(raw)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        meridiem = match.group(3)
        if meridiem:
            if not 1 <= hour <= 12:
                raise ValueError("That clock time does not parse — try 4:00 PM.")
            hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
        elif hour > 23:
            raise ValueError("That clock time does not parse — try 16:00.")
        if minute > 59:
            raise ValueError("That clock time does not parse — try 16:00.")
        local = now.astimezone(ET)
        candidate = local.replace(hour=hour, minute=minute, second=0,
                                  microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
        return candidate.astimezone(UTC)
    parsed = _time(raw)
    if parsed is not None:
        return parsed
    raise ValueError(
        "That settle time does not parse — try 30m, 2h, 4:00 PM, "
        "or a full date and time.")


def parse_market_ref(text: str | None) -> dict | None:
    """A venue market the owner named, or None.

    Accepts a Polymarket event URL or bare Up/Down slug, or a
    Kalshi market ticker. Unreadable text returns a dict with only
    ``unreadable`` set — the call still runs against the line alone
    and the card says the venue price could not be shown.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    slug = raw.rstrip("/").rsplit("/", 1)[-1].strip()
    match = _POLYMARKET_SLUG.match(slug)
    if match:
        horizon = {"5m": 5, "15m": 15, "1h": 60}[match.group(2).lower()]
        return {
            "venue": "polymarket", "ref": slug.lower(),
            "asset": match.group(1).upper(), "horizon": horizon,
            "opened": datetime.fromtimestamp(int(match.group(3)), UTC),
        }
    candidate = raw.strip().upper()
    if _KALSHI_TICKER.match(candidate):
        return {"venue": "kalshi", "ref": candidate}
    return {"unreadable": raw[:120]}


# ---------------------------------------------------------------------------
# The verdict (pure)
# ---------------------------------------------------------------------------

def _line_matches(venue_line: float | None, line: float) -> bool | None:
    """Whether a venue's line IS the owner's line, within tolerance.

    None when the venue published no line to compare — no match is
    claimed either way, so the price is context and never grades.
    """
    if venue_line is None:
        return None
    return abs(venue_line - line) <= LINE_MATCH_REL_TOLERANCE * line


def _pick_verdict_venue(candidates: list[dict],
                        line: float) -> dict | None:
    """The one venue the verdict is judged against (and that grades).

    The closest matching line wins — the same pick the grader
    makes, so the fee rule and the grade always answer to the same
    venue. Ties break toward the market the owner named (their own
    identification), then toward Kalshi (its published expiration
    value is the plainest grade). With no matching line, the named
    venue still rides along as labeled context, exactly as a named
    market always has; auto-found non-matching venues never judge.
    """
    matching = [c for c in candidates if c.get("matches")]
    if matching:
        def rank(candidate: dict) -> tuple:
            distance = (abs(candidate["line"] - line) / line
                        if candidate.get("line") is not None
                        else math.inf)
            return (distance, 0 if candidate.get("named") else 1,
                    0 if candidate["venue"] == "kalshi" else 1)

        return min(matching, key=rank)
    named = [c for c in candidates if c.get("named")]
    return named[0] if named else None


def decide(*, fair_up: float | None, spot: float | None,
           line: float, seconds_left: float,
           reference_age_seconds: float | None,
           venue: dict | None, asset: str,
           issued_at: datetime) -> dict:
    """One target-line verdict from measured inputs only.

    ``venue`` when present: {venue, line, up_price, down_price,
    horizon} — prices actually fetched, the venue's own line beside
    them. Returns the decision, the side, and every number the card
    and the ledger row carry. A refusal always names its one plain
    reason; nothing here invents a price.
    """
    out: dict = {
        "decision": "no_call", "reason": None, "side": None,
        "fair_up": fair_up,
        "fair_side": None, "already_decided": False,
        "venue_side_price": None,
        "venue_fee": None, "gap": None, "edge_after_fee": None,
        "venue_line_matches": None,
    }
    if reference_age_seconds is None or reference_age_seconds > STALE_AFTER_SECONDS:
        out["reason"] = (
            "stale_read",
            "The live price read is not fresh enough to call from right now.")
        return out
    if seconds_left < MIN_SECONDS_LEFT:
        out["reason"] = (
            "too_late",
            "Too close to the settle time to call honestly.")
        return out
    if fair_up is None or spot is None:
        out["reason"] = (
            "no_fair_price",
            "There is not enough price history yet to price this line.")
        return out
    side = "above" if fair_up >= 0.5 else "below"
    fair_side = fair_up if side == "above" else 1.0 - fair_up
    out["side"] = side
    out["fair_side"] = fair_side
    if venue is not None and venue.get("line") is not None:
        out["venue_line_matches"] = bool(
            _line_matches(venue["line"], line))
    if fair_side < NEAR_TIE_MIN_SIDE:
        out["reason"] = (
            "near_tie",
            ("The line is too close to the price for the time left — "
             "a coin flip, not a call."))
        return out
    if venue is not None and out["venue_line_matches"]:
        side_price = (venue["up_price"] if side == "above"
                      else venue["down_price"])
        if side_price is not None:
            out["venue_side_price"] = side_price
            fee = None
            if venue["venue"] == "polymarket":
                rate = polymarket_scheduled_fee_rate(
                    asset=asset, horizon=int(venue["horizon"]),
                    issued_at=issued_at)
                fee = polymarket_fee(side_price, rate)
            elif venue["venue"] == "kalshi":
                fee = kalshi_fee(side_price)
            out["venue_fee"] = fee
            out["gap"] = fair_side - side_price
            if fee is not None:
                out["edge_after_fee"] = fair_side - side_price - fee
                if out["edge_after_fee"] <= 0:
                    out["reason"] = (
                        "no_room_after_fees",
                        ("The venue's price already has this covered — "
                         "no room left after its fee."))
                    return out
    out["decision"] = "call"
    # The flag rides along with a standing call only: at this
    # price the move already happened. It changes nothing about
    # the verdict — the card and the record carry the label.
    out["already_decided"] = fair_side >= ALREADY_DECIDED_MIN_SIDE
    return out


def _money(value: float) -> str:
    if value >= 1000:
        return f"${value:,.2f}"
    if value >= 100:
        return f"${value:,.2f}"
    return f"${value:,.4f}".rstrip("0").rstrip(".") \
        if value < 10 else f"${value:,.2f}"


def _cents(value: float | None) -> str | None:
    if value is None:
        return None
    return f"{round(value * 100):.0f}¢"


def card_lines(result: dict) -> list[str]:
    """The compact plain-words card for one request, as text lines."""
    asset = result["asset"]
    line = result["line"]
    settle = _time(result["settle_at"])
    when = (settle.astimezone(ET).strftime("%-I:%M %p ET")
            if settle is not None else result["settle_at"])
    lines = [f"{asset} vs your line {_money(line)} — settles {when}"]
    spot = result.get("spot")
    if spot is not None:
        lines.append(f"Price now: {_money(spot)} "
                     f"({result['reference_label']})")
    fair = result.get("fair_side")
    if result["decision"] == "call":
        side_word = "ABOVE" if result["side"] == "above" else "BELOW"
        lines.append(
            f"**CALL: {side_word} the line** — RivaL's fair price "
            f"{_cents(fair)} for that side")
        if result.get("already_decided"):
            lines.append(
                "**ALREADY DECIDED** — the move already happened; "
                "there's nothing left in this one.")
    else:
        lines.append(f"**NO CALL** — {result['reason_text']}")
        if fair is not None and result.get("side") is not None:
            side_word = "above" if result["side"] == "above" else "below"
            lines.append(
                f"(The lean was {side_word} at {_cents(fair)}, "
                "not strong enough to call.)")
    infos = result.get("venue_infos")
    if infos is None:
        legacy = result.get("venue_info")
        infos = [legacy] if legacy is not None else []
    for venue in infos:
        venue_name = "Polymarket" if venue["venue"] == "polymarket" \
            else "Kalshi"
        shown = venue.get("display_side_price", venue.get("side_price"))
        if shown is not None and result.get("side") is not None:
            label = ""
            if venue.get("line") is not None and not venue.get("matches"):
                label = f" for its own line {_money(venue['line'])}"
            lines.append(
                f"{venue_name}: {_cents(shown)} for the "
                f"{result['side']} side{label}")
            if venue.get("gap") is not None:
                lines.append(
                    f"Gap: {venue['gap'] * 100:+.1f}¢ before the venue's fee")
    if result.get("venue_unreadable"):
        lines.append(
            "(That market reference could not be used for this "
            "call, so no venue price is shown for it.)")
    left = result.get("seconds_left")
    if left is not None and left >= 0:
        minutes = int(left // 60)
        if minutes >= 60:
            lines.append(f"Time left when called: "
                         f"{minutes // 60}h {minutes % 60}m")
        else:
            lines.append(f"Time left when called: {minutes}m "
                         f"{int(left % 60)}s")
    return lines


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class TargetLineCalls:
    """Owner target-line calls over an injected live read.

    ``reference_for(asset)`` is the bot's own composite access path
    (SpotReference snapshots + combine): an async callable returning
    the combined read dict (price, closes, at, sources,
    reference_label) or None when the composite abstains.
    ``polymarket_market(asset, horizon, opened)`` returns the
    reader's notice for one Up/Down window or None.
    ``kalshi_series_markets(series_ticker)`` returns one Kalshi
    series' open-market payloads; the default reads the venue's
    public API, and tests inject fixtures. All are the production
    paths, injected so the consult logic is testable without a
    network; the Kalshi reads use this module's own read-only
    client against the same public root the Kalshi lanes use.
    Nothing here places an order.
    """

    def __init__(self, store, *, reference_for=None,
                 polymarket_market=None, kalshi_series_markets=None,
                 client: httpx.AsyncClient | None = None) -> None:
        self.store = store
        self._reference_for = reference_for
        self._polymarket_market = polymarket_market
        self._kalshi_series_markets = kalshi_series_markets
        self._client = client
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.executescript(_SCHEMA)
            self._ensure_door_columns(conn)
        self._ready = True

    def _ensure_door_columns(self, conn) -> None:
        """Add the later columns to a table created before them.

        CREATE TABLE IF NOT EXISTS cannot extend a table created
        before the Desk entry shipped, so extend it after the DDL
        runs — introspect first, the same additive pattern as the
        convergence gap-repair columns. Rows logged before the door
        keep source='discord' (they all came through the command)
        and a NULL request key; rows logged before the
        already-decided guard keep already_decided=0 (none of them
        were flagged — the flag did not exist); rows logged before
        auto-follow keep venues_json NULL (the one venue they knew
        is on the row's own venue columns and in their evidence).
        """
        added = ("source", "request_key", "already_decided",
                 "venues_json")
        database = getattr(self.store, "database", None)
        if database is not None:
            present = set(database.column_names(
                conn, "rival_owner_line_calls"))
        else:  # a bare store in tests: probe each column by selecting
            present = set()
            for name in added:
                try:
                    conn.execute(
                        f"SELECT {name} FROM "
                        "rival_owner_line_calls LIMIT 0")
                    present.add(name)
                except Exception:  # noqa: BLE001, S110 - column absent
                    pass
        if "source" not in present:
            conn.execute(
                "ALTER TABLE rival_owner_line_calls ADD COLUMN "
                "source TEXT NOT NULL DEFAULT 'discord'")
        if "request_key" not in present:
            conn.execute(
                "ALTER TABLE rival_owner_line_calls ADD COLUMN "
                "request_key TEXT")
        if "already_decided" not in present:
            conn.execute(
                "ALTER TABLE rival_owner_line_calls ADD COLUMN "
                "already_decided INTEGER NOT NULL DEFAULT 0")
        if "venues_json" not in present:
            conn.execute(
                "ALTER TABLE rival_owner_line_calls ADD COLUMN "
                "venues_json TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_owner_line_calls_request_key ON "
            "rival_owner_line_calls (request_key) "
            "WHERE request_key IS NOT NULL")

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(8.0))
        return self._client

    # -- venue reads ---------------------------------------------------

    async def _kalshi_market(self, ticker: str) -> dict | None:
        try:
            response = await self._http().get(
                f"{KALSHI_ROOT}/markets/{ticker}")
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            _LOG.info("owner-line Kalshi read failed ticker=%s error=%s",
                      ticker, type(exc).__name__)
            return None
        market = payload.get("market") if isinstance(payload, dict) \
            else None
        return market if isinstance(market, dict) else None

    @staticmethod
    def _kalshi_venue(market: dict) -> dict | None:
        def dollars(value) -> float | None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return None
            return parsed if math.isfinite(parsed) and 0 < parsed < 1 \
                else None

        def strike(value) -> float | None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return None
            return parsed if math.isfinite(parsed) and parsed > 0 \
                else None

        yes = dollars(market.get("yes_ask_dollars"))
        no = dollars(market.get("no_ask_dollars"))
        if yes is None and no is None:
            return None
        return {"venue": "kalshi", "line": strike(market.get("floor_strike")),
                "up_price": yes, "down_price": no, "horizon": None}

    async def _venue_for(self, ref: dict | None, *, asset: str,
                         now: datetime) -> dict | None:
        """The named venue's own prices, fetched — never invented."""
        if ref is None or "venue" not in ref:
            return None
        if ref["venue"] == "polymarket":
            if self._polymarket_market is None:
                return None
            if ref["asset"] != asset:
                return None  # the named market is for another coin
            try:
                notice = await self._polymarket_market(
                    ref["asset"], ref["horizon"], opened=ref["opened"])
            except Exception:  # noqa: BLE001 - a failed fetch shows nothing
                _LOG.info("owner-line Polymarket read failed ref=%s",
                          ref["ref"], exc_info=True)
                return None
            if notice is None:
                return None
            return {"venue": "polymarket", "ref": ref["ref"],
                    "line": notice.price_to_beat,
                    "up_price": notice.up_ask,
                    "down_price": notice.down_ask,
                    "horizon": ref["horizon"], "named": True}
        if ref["venue"] == "kalshi":
            market = await self._kalshi_market(ref["ref"])
            if market is None:
                return None
            venue = self._kalshi_venue(market)
            if venue is None:
                return None
            return {**venue, "ref": ref["ref"], "named": True}
        return None

    # -- auto-follow: both venues, found on their own -------------------

    async def _polymarket_auto(self, *, asset: str,
                               settle_at: datetime) -> dict | None:
        """The Up/Down window ending at the settle time, unfetched
        by name: every horizon whose window ends exactly at the
        settle is probed (longest first — the headline window for
        that moment), and the first the reader answers for is the
        venue's market. A failed probe is simply no market."""
        if self._polymarket_market is None:
            return None
        settle_ts = int(settle_at.timestamp())
        probes = []
        for horizon in POLYMARKET_AUTO_HORIZONS:
            period = horizon * 60
            if settle_ts % period:
                continue
            opened = datetime.fromtimestamp(settle_ts - period, UTC)
            probes.append((horizon, opened))
        if not probes:
            return None

        async def probe(horizon: int, opened: datetime):
            try:
                return await self._polymarket_market(
                    asset, horizon, opened=opened)
            except Exception:  # noqa: BLE001 - a failed read finds nothing
                _LOG.info("owner-line Polymarket auto-follow failed "
                          "asset=%s horizon=%s", asset, horizon,
                          exc_info=True)
                return None

        notices = await asyncio.gather(
            *(probe(horizon, opened) for horizon, opened in probes))
        for (horizon, opened), notice in zip(probes, notices):
            if notice is None:
                continue
            if notice.price_to_beat is None and notice.up_ask is None \
                    and notice.down_ask is None:
                continue  # an empty shell of a market shows nothing
            label = {5: "5m", 15: "15m", 60: "1h"}[horizon]
            return {"venue": "polymarket",
                    "ref": (f"{asset.lower()}-updown-{label}-"
                            f"{int(opened.timestamp())}"),
                    "line": notice.price_to_beat,
                    "up_price": notice.up_ask,
                    "down_price": notice.down_ask,
                    "horizon": horizon, "named": False}
        return None

    async def _kalshi_series(self, series: str) -> list[dict]:
        """One series' open markets, from the injected source or
        the venue's public list (bounded paging)."""
        if self._kalshi_series_markets is not None:
            return await self._kalshi_series_markets(series)
        markets: list[dict] = []
        cursor: str | None = None
        for _page in range(3):
            params = {"series_ticker": series, "status": "open",
                      "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            response = await self._http().get(
                f"{KALSHI_ROOT}/markets", params=params)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                break
            page = payload.get("markets")
            if not isinstance(page, list):
                break
            markets.extend(m for m in page if isinstance(m, dict))
            cursor = payload.get("cursor")
            if not cursor or not page:
                break
        return markets

    async def _kalshi_auto(self, *, asset: str, line: float,
                           settle_at: datetime) -> dict | None:
        """The above/below ladder expiring at the settle time: the
        strike closest to the owner's line, with its prices. The
        venue lists an hour's ladder only once it opens it, so a
        settle the ladder does not cover yet finds nothing — the
        blend path answers as always."""
        series = KALSHI_ABOVE_SERIES.get(asset)
        if series is None:
            return None
        try:
            markets = await asyncio.wait_for(
                self._kalshi_series(series), timeout=12.0)
        except Exception:  # noqa: BLE001 - a failed read finds nothing
            _LOG.info("owner-line Kalshi auto-follow failed asset=%s",
                      asset, exc_info=True)
            return None
        best: tuple[float, str, dict] | None = None
        for market in markets:
            if market.get("strike_type") != "greater":
                continue
            close = _time(market.get("close_time"))
            if close is None or abs(
                    (close - settle_at).total_seconds()) \
                    > KALSHI_CLOSE_TOLERANCE_SECONDS:
                continue
            venue = self._kalshi_venue(market)
            if venue is None or venue.get("line") is None:
                continue
            distance = abs(venue["line"] - line)
            if best is None or distance < best[0]:
                best = (distance, str(market.get("ticker") or ""),
                        venue)
        if best is None or not best[1]:
            return None
        _, ticker, venue = best
        return {"venue": "kalshi", "ref": ticker,
                "line": venue["line"], "up_price": venue["up_price"],
                "down_price": venue["down_price"], "horizon": None,
                "named": False}

    async def _found_venues(self, ref: dict | None, *, asset: str,
                            line: float, settle_at: datetime,
                            now: datetime) -> tuple[list[dict], bool]:
        """Every venue found for this request, named first.

        The owner's own market (when named and fetchable) plus
        auto-follow for each venue the owner did not name, all
        failure-isolated: a venue that cannot be read contributes
        nothing and never delays the answer into a refusal.
        Returns (candidates, venue_asset_mismatch) — the mismatch
        flag keeps the named-for-another-coin note the card has
        always carried.
        """
        mismatch = bool(
            ref is not None and ref.get("venue") == "polymarket"
            and ref.get("asset") != asset)
        candidates: list[dict] = []
        if not mismatch:
            named = await self._venue_for(ref, asset=asset, now=now)
            if named is not None:
                candidates.append(named)
        named_venues = {ref["venue"]} if ref is not None \
            and "venue" in ref else set()
        jobs = []
        if "polymarket" not in named_venues:
            jobs.append(self._polymarket_auto(
                asset=asset, settle_at=settle_at))
        if "kalshi" not in named_venues:
            jobs.append(self._kalshi_auto(
                asset=asset, line=line, settle_at=settle_at))
        if jobs:
            found = await asyncio.gather(*jobs, return_exceptions=True)
            for item in found:
                if isinstance(item, dict):
                    candidates.append(item)
        for candidate in candidates:
            candidate["matches"] = _line_matches(
                candidate.get("line"), line)
        return candidates, mismatch

    # -- the consult ----------------------------------------------------

    async def request_call(self, *, asset: str, line: float,
                           settle_at: datetime,
                           market_text: str | None = None,
                           now: datetime | None = None,
                           source: str = "discord",
                           request_key: str | None = None) -> dict:
        """One owner request end to end: read, decide, log, answer.

        Returns the card dict (also what the ledger row carries).
        Raises ValueError only for inputs that cannot be a request
        at all (unknown coin, a line that is not a positive price, a
        settle time outside the allowed span) — those are never
        logged, because no consult happened.

        ``source`` names the door the request came through
        (``discord`` / ``desk``) and is recorded on the row.
        ``request_key`` is the Desk worker's request id when the
        request came through the Desk: a repeat delivery of the
        same key returns the stored card and logs nothing, so one
        Desk submission can never land twice.
        """
        self.initialize()
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        asset = (asset or "").strip().upper()
        if asset not in ASSETS:
            raise ValueError(
                f"RivaL can call lines on {', '.join(ASSETS)}.")
        if not math.isfinite(line) or line <= 0:
            raise ValueError("The line has to be a positive price.")
        if source not in _SOURCES:
            raise ValueError(f"Unknown target-line door: {source}.")
        if request_key is not None:
            existing = await asyncio.to_thread(
                self._row_for_request_key, request_key)
            if existing is not None:
                return self._result_from_row(existing)
        settle_at = settle_at.astimezone(UTC)
        seconds_left = (settle_at - stamp).total_seconds()
        if seconds_left > MAX_SECONDS_LEFT:
            raise ValueError(
                "That settle time is more than a week out — too far "
                "for a line call.")
        ref = parse_market_ref(market_text)
        reference = None
        if self._reference_for is not None:
            try:
                reference = await self._reference_for(asset)
            except Exception:  # noqa: BLE001 - an abstaining read, logged as such
                _LOG.info("owner-line composite read failed asset=%s",
                          asset, exc_info=True)
                reference = None
        spot = sigma = fair_up = None
        reference_age = None
        reference_label = None
        if reference is not None:
            spot = reference.get("price")
            at = reference.get("at")
            if isinstance(at, datetime):
                reference_age = (stamp - at.astimezone(UTC)).total_seconds()
            reference_label = reference.get("reference_label")
            closes = reference.get("closes") or []
            sigma = per_second_sigma(list(closes)) if closes else None
            if spot is not None and sigma is not None \
                    and seconds_left >= MIN_SECONDS_LEFT:
                fair_up = chance_up(float(spot), float(line), sigma,
                                    seconds_left)
        candidates, venue_mismatch = await self._found_venues(
            ref, asset=asset, line=float(line), settle_at=settle_at,
            now=stamp)
        venue = _pick_verdict_venue(candidates, float(line))
        verdict = decide(
            fair_up=fair_up, spot=spot, line=float(line),
            seconds_left=seconds_left,
            reference_age_seconds=reference_age,
            venue=venue, asset=asset, issued_at=stamp)
        reason_code = reason_text = None
        if verdict["reason"] is not None:
            reason_code, reason_text = verdict["reason"]
        venue_unreadable = bool(
            (ref is not None and "unreadable" in ref) or venue_mismatch)

        def info_for(candidate: dict) -> dict:
            is_verdict = candidate is venue
            display_price = None
            if is_verdict:
                display_price = verdict["venue_side_price"]
            if display_price is None and verdict["side"] is not None:
                # A price for a line that is not the owner's line —
                # or any non-verdict venue's price — is shown as
                # context, labeled with its own line, and never
                # recorded as this call's venue price.
                display_price = (candidate["up_price"]
                                 if verdict["side"] == "above"
                                 else candidate["down_price"])
            return {
                "venue": candidate["venue"],
                "ref": candidate.get("ref"),
                "line": candidate.get("line"),
                "side_price": (verdict["venue_side_price"]
                               if is_verdict else None),
                "display_side_price": display_price,
                "gap": verdict["gap"] if is_verdict else None,
                "matches": (verdict["venue_line_matches"] if is_verdict
                            else candidate.get("matches")),
                "named": bool(candidate.get("named")),
            }

        # The card shows the verdict venue first, then the other
        # found venue — one block per venue, each with its own line.
        ordered = sorted(
            candidates,
            key=lambda c: (0 if c is venue else 1,
                           0 if c["venue"] == "polymarket" else 1))
        venue_infos = [info_for(candidate) for candidate in ordered]
        venue_info = next(
            (info for info, candidate in zip(venue_infos, ordered)
             if candidate is venue), None)
        venues_record = [{
            "venue": candidate["venue"],
            "ref": candidate.get("ref"),
            "line": candidate.get("line"),
            "up_price": candidate.get("up_price"),
            "down_price": candidate.get("down_price"),
            "matches": candidate.get("matches"),
            "named": bool(candidate.get("named")),
        } for candidate in candidates]
        evidence = {
            "model": MODEL,
            "reference_label": reference_label,
            "reference_at": (reference.get("at").isoformat()
                             if reference is not None
                             and isinstance(reference.get("at"), datetime)
                             else None),
            "reference_sources": (sorted(reference["sources"])
                                  if reference is not None
                                  and reference.get("sources") else None),
            "venue_ref": (venue.get("ref") if venue is not None
                          else (ref.get("ref") if ref and "ref" in ref
                                else None)),
            "venue_line_matches": verdict["venue_line_matches"],
            "venues": venues_record,
            "venue_asset_mismatch": venue_mismatch,
            # Everything the card renders beyond the row's own
            # columns, so a stored row can rebuild its exact card
            # (the Desk door's repeat-delivery path depends on it).
            "card_context": {
                "reason_text": reason_text,
                "venue_unreadable": venue_unreadable,
                "venue_info": venue_info,
                "venue_infos": venue_infos,
            },
        }
        call_key = uuid.uuid4().hex
        row = {
            "call_key": call_key, "model": MODEL,
            "requested_at": _iso(stamp), "asset": asset,
            "line": float(line), "settle_at": _iso(settle_at),
            "decision": verdict["decision"], "reason": reason_code,
            "side": verdict["side"], "source": source,
            "request_key": request_key, "spot": spot,
            "sigma_per_second": sigma, "seconds_left": seconds_left,
            "fair_up": fair_up, "fair_side": verdict["fair_side"],
            "already_decided": 1 if verdict["already_decided"] else 0,
            "venue": (venue["venue"] if venue is not None
                      else (ref.get("venue") if ref and "venue" in ref
                            else None)),
            "venue_ref": evidence["venue_ref"],
            "venue_line": (venue.get("line") if venue is not None
                           else None),
            "venue_side_price": verdict["venue_side_price"],
            "venue_fee": verdict["venue_fee"], "gap": verdict["gap"],
            "edge_after_fee": verdict["edge_after_fee"],
            "venues_json": json.dumps(venues_record, sort_keys=True),
            "evidence_json": json.dumps(evidence, sort_keys=True),
        }
        def record() -> None:
            # Off the event loop: a store round trip never blocks it.
            with self.store.connect() as conn:
                marks = ",".join("?" for _ in _COLUMNS)
                conn.execute(
                    f"INSERT INTO rival_owner_line_calls "
                    f"({','.join(_COLUMNS)}) VALUES ({marks})",
                    tuple(row[name] for name in _COLUMNS))

        try:
            await asyncio.to_thread(record)
        except Exception:
            # The request-key unique index is the last word: if a
            # twin delivery of this Desk request landed first, its
            # stored card is the answer, not a second row.
            if request_key is not None:
                existing = await asyncio.to_thread(
                    self._row_for_request_key, request_key)
                if existing is not None:
                    return self._result_from_row(existing)
            raise
        result = dict(row)
        result["reason_text"] = reason_text
        result["reference_label"] = reference_label or "live price read"
        result["venue_unreadable"] = venue_unreadable
        result["venue_info"] = venue_info
        result["venue_infos"] = venue_infos
        result["card"] = card_lines(result)
        return result

    # -- stored rows back into cards (the Desk door's repeat path) ------

    def _row_for_request_key(self, request_key: str) -> dict | None:
        with self.store.connect() as conn:
            found = conn.execute(
                "SELECT * FROM rival_owner_line_calls "
                "WHERE request_key = ?", (request_key,)).fetchone()
        return dict(found) if found is not None else None

    @staticmethod
    def _result_from_row(row: dict) -> dict:
        """The card dict for an already-logged row, rebuilt exactly.

        The consult stores its card context in the evidence, so a
        repeat Desk delivery answers with the identical card and no
        second row. Rows logged before the card context existed
        fall back to the reason-code text and no venue block.
        """
        evidence = {}
        try:
            evidence = json.loads(row.get("evidence_json") or "{}")
        except ValueError:
            evidence = {}
        context = evidence.get("card_context") or {}
        result = dict(row)
        result["reason_text"] = context.get("reason_text") or \
            _REASON_TEXT.get(row.get("reason") or "")
        result["reference_label"] = evidence.get("reference_label") \
            or "live price read"
        result["venue_unreadable"] = bool(
            context.get("venue_unreadable"))
        result["venue_info"] = context.get("venue_info")
        infos = context.get("venue_infos")
        if infos is None and result["venue_info"] is not None:
            # Rows logged before auto-follow carried the one venue
            # they knew in the singular key; the card loop takes
            # the list, so wrap it rather than lose the venue.
            infos = [result["venue_info"]]
        result["venue_infos"] = infos
        result["card"] = card_lines(result)
        return result

    def recent_calls(self, *, limit: int = 20) -> list[dict]:
        """The family's newest rows, for the Desk-face record.

        Plain dicts with the grade fields beside the call fields —
        the Desk renders the owner's own line calls and their
        grades from exactly this, nothing recomputed.
        """
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT call_key, requested_at, asset, line, "
                "settle_at, decision, reason, side, source, spot, "
                "fair_side, already_decided, venue, venue_line, "
                "venue_side_price, venues_json, "
                "gap, graded_at, "
                "grade_basis, reference_at_settle, outcome_up, won "
                "FROM rival_owner_line_calls "
                "ORDER BY requested_at DESC LIMIT ?",
                (int(limit),)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            raw = item.pop("venues_json", None)
            venues = None
            if raw:
                try:
                    venues = json.loads(raw)
                except ValueError:
                    venues = None
            item["venues"] = venues if isinstance(venues, list) \
                else []
            out.append(item)
        return out

    # -- grading ---------------------------------------------------------

    def _pending(self, *, now: datetime) -> list[dict]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rival_owner_line_calls "
                "WHERE graded_at IS NULL AND settle_at <= ? "
                "ORDER BY settle_at LIMIT 50",
                (_iso(now),)).fetchall()
        return [dict(row) for row in rows]

    def _grade(self, row: dict, *, basis: str,
               reference: float | None, outcome_up: int | None,
               graded_at: datetime) -> None:
        won = None
        if row["decision"] == "call" and outcome_up is not None:
            called_up = row["side"] == "above"
            won = 1 if called_up == bool(outcome_up) else 0
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE rival_owner_line_calls SET graded_at=?, "
                "grade_basis=?, reference_at_settle=?, outcome_up=?, "
                "won=? WHERE call_key=?",
                (_iso(graded_at), basis, reference, outcome_up, won,
                 row["call_key"]))

    async def _polymarket_resolution(self, slug: str) -> dict | None:
        try:
            response = await self._http().get(
                f"{GAMMA}/events/slug/{slug}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            event = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            _LOG.info("owner-line Gamma resolution failed slug=%s "
                      "error=%s", slug, type(exc).__name__)
            return None
        if not isinstance(event, dict):
            return None
        markets = event.get("markets")
        if not isinstance(markets, list) or not markets \
                or not isinstance(markets[0], dict):
            return None
        return parse_polymarket_resolution(markets[0])

    async def _grade_via_kalshi(self, ref: str, line: float):
        """A Kalshi market's published expiration value against the
        owner's line, or None while the venue has not published it."""
        market = await self._kalshi_market(ref)
        resolution = (parse_kalshi_resolution(market)
                      if market is not None else None)
        if resolution is None \
                or resolution.get("expiration_value") is None:
            return None
        reference = float(resolution["expiration_value"])
        outcome_up = None if reference == line else \
            (1 if reference > line else 0)
        return "kalshi_result", reference, outcome_up

    async def _grade_via_polymarket(self, ref: str):
        """A Polymarket market's published result, or None while
        the venue has not published a decisive one."""
        resolution = await self._polymarket_resolution(ref)
        if resolution is None:
            return None
        outcome_up = (1 if resolution["venue_result"] == "yes" else 0)
        return "polymarket_result", None, outcome_up

    async def settle(self, *, now: datetime | None = None) -> int:
        """Grade every due row once. Returns the number graded.

        Basis, in order: the published result of the found venue
        whose line matches the owner's line (the closer line when
        both match — Kalshi on its published expiration value,
        Polymarket on its published result); a Kalshi market the
        owner named by ticker, whose expiration value answers the
        owner's line even on a different strike (the shipped rule);
        otherwise the blend print at the settle moment — the first
        composite read at or after settle, its stamp recorded in
        graded_at. A row a venue is supposed to grade waits for
        that venue's published result — it never falls back to
        the blend just because the venue has not published yet;
        a row whose reference cannot be read yet stays pending,
        and a day past settle it is marked ungradeable instead
        of retried forever.
        """
        self.initialize()
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        graded = 0
        pending = await asyncio.to_thread(self._pending, now=stamp)
        for row in pending:
            settle_at = _time(row["settle_at"])
            basis = reference = outcome_up = None
            venue_expected = False
            evidence = {}
            try:
                evidence = json.loads(row["evidence_json"] or "{}")
            except ValueError:
                evidence = {}
            venues = evidence.get("venues")
            if isinstance(venues, list) and venues:
                matching = [v for v in venues
                            if v.get("matches") and v.get("ref")]
                grader = None
                if matching:
                    grader = min(
                        matching,
                        key=lambda v: (
                            abs(v["line"] - row["line"]) / row["line"]
                            if v.get("line") is not None else math.inf,
                            0 if v["venue"] == "kalshi" else 1))
                if grader is not None and grader["venue"] == "kalshi":
                    graded_via = await self._grade_via_kalshi(
                        grader["ref"], row["line"])
                    if graded_via is not None:
                        basis, reference, outcome_up = graded_via
                if basis is None and grader is not None \
                        and grader["venue"] == "polymarket":
                    graded_via = await self._grade_via_polymarket(
                        grader["ref"])
                    if graded_via is not None:
                        basis, reference, outcome_up = graded_via
                # The shipped named-Kalshi rule: a market the
                # owner named by ticker grades on its published
                # expiration value even when its strike is not
                # this line — the value answers the line itself.
                named_kalshi = next(
                    (v for v in venues
                     if v.get("named") and v["venue"] == "kalshi"
                     and v.get("ref")), None)
                if basis is None and named_kalshi is not None:
                    graded_via = await self._grade_via_kalshi(
                        named_kalshi["ref"], row["line"])
                    if graded_via is not None:
                        basis, reference, outcome_up = graded_via
                # A row a venue is supposed to grade never falls
                # back to the blend just because the venue has not
                # published yet — it stays pending (the give-up
                # horizon below still bounds the wait).
                venue_expected = grader is not None \
                    or named_kalshi is not None
            else:
                # Rows logged before auto-follow: the original
                # named-venue paths, on the row's own venue columns.
                venue_expected = bool(
                    (row["venue"] == "kalshi" and row["venue_ref"])
                    or (row["venue"] == "polymarket"
                        and row["venue_ref"]
                        and evidence.get("venue_line_matches")))
                if row["venue"] == "kalshi" and row["venue_ref"]:
                    graded_via = await self._grade_via_kalshi(
                        row["venue_ref"], row["line"])
                    if graded_via is not None:
                        basis, reference, outcome_up = graded_via
                if basis is None and row["venue"] == "polymarket" \
                        and row["venue_ref"] \
                        and evidence.get("venue_line_matches"):
                    graded_via = await self._grade_via_polymarket(
                        row["venue_ref"])
                    if graded_via is not None:
                        basis, reference, outcome_up = graded_via
            if basis is None and not venue_expected \
                    and self._reference_for is not None:
                try:
                    current = await self._reference_for(row["asset"])
                except Exception:  # noqa: BLE001 - retry next sweep
                    current = None
                if current is not None \
                        and current.get("price") is not None:
                    reference = float(current["price"])
                    basis = "blend_print_at_settle"
                    outcome_up = None if reference == row["line"] else \
                        (1 if reference > row["line"] else 0)
            if basis is None:
                if settle_at is not None \
                        and stamp - settle_at > GRADE_GIVE_UP_AFTER:
                    await asyncio.to_thread(
                        self._grade, row, basis="unavailable",
                        reference=None, outcome_up=None,
                        graded_at=stamp)
                    graded += 1
                continue
            await asyncio.to_thread(
                self._grade, row, basis=basis, reference=reference,
                outcome_up=outcome_up, graded_at=stamp)
            graded += 1
        return graded

    # -- the family's own record -----------------------------------------

    def summary(self) -> dict:
        """The owner-line family's own standing, nobody else's."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT decision, won FROM rival_owner_line_calls"
            ).fetchall()
        calls = [r for r in rows if r["decision"] == "call"]
        graded_calls = [r for r in calls if r["won"] is not None]
        return {
            "requests": len(rows),
            "calls": len(calls),
            "no_calls": len(rows) - len(calls),
            "graded_calls": len(graded_calls),
            "calls_won": sum(int(r["won"]) for r in graded_calls),
            "calls_lost": sum(1 - int(r["won"]) for r in graded_calls),
        }
