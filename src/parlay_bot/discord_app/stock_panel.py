"""The /stocks panel: today's stock prediction markets, on one screen.

Slice 3 shipped this panel as a one-line-per-market wall (PR #888);
the operator rejected that render on 2026-12-01 in plain words --
"grocery list", "must be easily understandable for all ages and
backgrounds", and "modular, all on one screen". This rewrite is
presentation only: same reads, same data, no gate math, calls or
storage changes.

Shape (owner-set): ONE embed, built from small independent modules,
one embed field per module, each with its own builder function so a
module can change without touching the others:

1. status line (the embed description) -- still learning, not proven
2. Today's score -- calls made, scored, wins/losses
3. Big indexes -- S&P 500 / Nasdaq, plus the price ladders in one line
4. Big stocks -- the single names, a few per line
5. Our calls -- a summary plus the biggest differences from traders
6. Can this be trusted yet? -- plain-words progress toward proven

Plain language rules for every user-facing string here: short words,
"chance" instead of probability-speak, and no jargon (no edge /
Brier / coverage / settled / calibration / superiority / PROVING).
The whole render is capped at roughly one phone screen (~25 lines);
a module with nothing new shows one short line, never a list. Calls
only: no order is ever placed, and scores come only from the venues'
published results.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import discord

_LOG = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

INDEX_UNDERLYINGS = ("SPX", "NDX", "SPY")
NAME_UNDERLYINGS = ("NVDA", "AAPL", "MSFT", "TSLA", "GOOGL", "AMZN", "META")

# Plain names a reader of any background can follow.
PLAIN_NAMES = {
    "SPX": "S&P 500",
    "NDX": "Nasdaq 100",
    "SPY": "S&P 500 fund (SPY)",
    "NVDA": "Nvidia (NVDA)",
    "AAPL": "Apple (AAPL)",
    "MSFT": "Microsoft (MSFT)",
    "TSLA": "Tesla (TSLA)",
    "GOOGL": "Google (GOOGL)",
    "AMZN": "Amazon (AMZN)",
    "META": "Meta (META)",
}
VENUE_NAMES = {"kalshi": "Kalshi", "polymarket": "Polymarket"}

MAX_RENDER_LINES = 25


def _parse_time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return at.astimezone(UTC)


def _pct(value) -> str:
    if value is None:
        return "?"
    return f"{float(value) * 100:.0f}%"


def _plain_name(underlying: str) -> str:
    return PLAIN_NAMES.get(underlying, underlying)


def _venue(venue: str) -> str:
    return VENUE_NAMES.get(str(venue).lower(), str(venue).title())


def _safe_rows(store, sql: str, params: tuple = ()) -> list[dict]:
    """Rows for ``sql``, or [] when the table does not exist yet."""
    try:
        with store.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]
    except Exception:  # noqa: BLE001 - a missing lane table renders empty
        return []


def read_stock_panel(store, now: datetime) -> dict:
    """Assemble today's panel data from the stock lane's tables."""
    from parlay_bot.perpetuals.stock_thresholds import is_trading_day

    local = now.astimezone(ET)
    today = local.date()
    markets = _safe_rows(
        store,
        "SELECT * FROM rival_stock_markets ORDER BY venue, underlying")
    markets = [m for m in markets
               if (close := _parse_time(m.get("close_at"))) is not None
               and close.astimezone(ET).date() == today]
    latest: dict[int, dict] = {}
    if markets:
        snaps = _safe_rows(
            store,
            "SELECT * FROM rival_stock_market_snapshots "
            "ORDER BY snapshot_at")
        for snap in snaps:
            latest[snap["market_key"]] = snap  # ordered: last write wins
    for market in markets:
        snap = latest.get(market["market_key"]) or {}
        bid, ask = snap.get("yes_bid"), snap.get("yes_ask")
        if bid is not None and ask is not None:
            market["price"] = (float(bid) + float(ask)) / 2.0
        else:
            market["price"] = snap.get("last_price")

    calls = _safe_rows(
        store,
        "SELECT c.*, m.venue, m.underlying, m.family "
        "FROM rival_stock_calls c "
        "JOIN rival_stock_markets m ON m.market_key = c.market_key "
        "ORDER BY c.issued_at")
    calls = [c for c in calls
             if (issued := _parse_time(c.get("issued_at"))) is not None
             and issued.astimezone(ET).date() == today]
    grades = {g["call_id"]: g for g in _safe_rows(
        store, "SELECT * FROM rival_stock_grades")}
    for call in calls:
        grade = grades.get(call["call_id"])
        call["outcome"] = grade.get("outcome") if grade else None
        call["edge_vs_market"] = (
            grade.get("edge_vs_market") if grade else None)

    gate: dict = {}
    try:
        from parlay_bot.perpetuals.stock_gate import StockGate

        gate = StockGate(store).summary()
    except Exception:  # noqa: BLE001 - the panel never dies on the gate
        _LOG.exception("stock gate summary unavailable for panel")

    return {
        "today": today,
        "trading_day": is_trading_day(today),
        "markets": markets,
        "calls": calls,
        "gate": gate,
    }


# ---------------------------------------------------------------------------
# Modules -- one builder per block. Each returns the field value text
# (or None to show the module's one-line empty state in the assembler).
# ---------------------------------------------------------------------------

def _plural(count: int, word: str) -> str:
    if count == 1:
        return f"{count} {word}"
    return f"{count} {word}" + ("es" if word.endswith("s") else "s")


def _score_module(data: dict) -> str:
    """Module 2: today's score -- calls made, scored, wins/losses."""
    calls = data["calls"]
    if not calls:
        return ("No calls yet today. On market days we make our calls "
                "at 10 in the morning and 1 in the afternoon.")
    wins = sum(1 for c in calls if c.get("outcome") == "win")
    losses = sum(1 for c in calls if c.get("outcome") == "loss")
    scored = wins + losses
    first = (f"We made {_plural(len(calls), 'call')} today. "
             f"{scored} have a final score so far.")
    lines = [first]
    waiting = len(calls) - scored
    if scored:
        line = (f"Score so far: {_plural(wins, 'win')} · "
                f"{_plural(losses, 'loss')}")
        if waiting:
            line += (f" ({waiting} more waiting for final answers "
                     "after the market closes)")
        lines.append(line)
    elif waiting:
        lines.append(f"Still waiting on {_plural(waiting, 'call')} — "
                     "the final answers come in after the market "
                     "closes.")
    return "\n".join(lines)


def _ladder_line(markets: list[dict], prefix: str = "") -> str | None:
    """One line for a whole strike ladder: where traders draw the line."""
    priced = [m for m in markets if m.get("price") is not None
              and m.get("strike_low") is not None]
    if not priced:
        return None
    name = ("" if prefix else
            _plain_name(priced[0]["underlying"]).split(" (")[0] + " ")
    likely = [m for m in priced if float(m["price"]) >= 0.5]
    unlikely = [m for m in priced if float(m["price"]) < 0.5]
    if likely and unlikely:
        top = max(float(m["strike_low"]) for m in likely)
        bottom = min(float(m["strike_low"]) for m in unlikely)
        return (f"{prefix}{name}price ladder: traders think it ends "
                f"the day above ${top:,.0f}, but not above "
                f"${bottom:,.0f} ({len(priced)} prices watched).")
    if likely:
        top = max(float(m["strike_low"]) for m in likely)
        return (f"{prefix}{name}price ladder: traders think it ends "
                f"the day above every price on the ladder, even "
                f"${top:,.0f} ({len(priced)} prices watched).")
    bottom = min(float(m["strike_low"]) for m in unlikely)
    return (f"{prefix}{name}price ladder: traders think it ends "
            f"the day below every price on the ladder, even "
            f"${bottom:,.0f} ({len(priced)} prices watched).")


def _indexes_module(data: dict) -> str | None:
    """Module 3: the big indexes in a couple of lines, ladders folded."""
    markets = [m for m in data["markets"]
               if m["underlying"] in INDEX_UNDERLYINGS]
    if not markets:
        return None
    lines = []
    for underlying in INDEX_UNDERLYINGS:
        duds = [m for m in markets if m["underlying"] == underlying
                and m["family"] == "dud"]
        ladders = [m for m in markets if m["underlying"] == underlying
                   and m["family"] == "closes_above"]
        ladder = _ladder_line(ladders) if ladders else None
        if duds and ladder:
            # One line per index: the up-chance rides on the ladder
            # line instead of taking a line of its own.
            chances = "".join(
                f"traders say {_pct(m.get('price'))} chance of going "
                f"up ({_venue(m['venue'])}); " for m in duds)
            prefix = f"{_plain_name(underlying)}: {chances}"
            lines.append(_ladder_line(ladders, prefix=prefix))
        elif duds:
            chances = " · ".join(
                f"{_pct(m.get('price'))} chance of going up "
                f"({_venue(m['venue'])})" for m in duds)
            lines.append(f"{_plain_name(underlying)}: {chances}")
        elif ladder:
            lines.append(ladder)
    ranges = [m for m in markets if m["family"] == "range"]
    if ranges:
        lines.append(f"We are also watching {len(ranges)} index price "
                     "ranges today — just watching, no calls on those.")
    return "\n".join(lines) if lines else None


def _stocks_module(data: dict) -> str | None:
    """Module 4: the big stocks, a few names per line, never a list."""
    duds = [m for m in data["markets"]
            if m["underlying"] in NAME_UNDERLYINGS
            and m["family"] == "dud"]
    if not duds:
        return None
    by_name = {}
    for market in duds:
        by_name.setdefault(market["underlying"], market)
    parts = [f"{u}: {_pct(by_name[u].get('price'))} chance of going up"
             for u in NAME_UNDERLYINGS if u in by_name]
    lines = [" · ".join(parts[i:i + 4]) for i in range(0, len(parts), 4)]
    ladders = [m for m in data["markets"]
               if m["underlying"] in NAME_UNDERLYINGS
               and m["family"] == "closes_above"]
    if ladders:
        lines.append(f"Plus {len(ladders)} stock price ladders — "
                     "just watching those, no calls yet.")
    return "\n".join(lines)


def _calls_module(data: dict) -> str | None:
    """Module 5: our calls -- a summary and the biggest differences."""
    calls = data["calls"]
    if not calls:
        return None
    ups = sum(1 for c in calls if str(c["direction"]).lower() == "yes")
    downs = len(calls) - ups
    lines = [f"We said UP on {ups} calls and DOWN on {downs}."]
    ranked_all = sorted(
        calls,
        key=lambda c: abs(float(c["probability_yes"])
                          - float(c["market_yes_at_issue"])),
        reverse=True)
    ranked = []
    seen = set()
    for call in ranked_all:
        # The same market is called at both windows; show each
        # market's biggest difference once, never a duplicate line.
        key = (call["venue"], call["underlying"])
        if key in seen:
            continue
        seen.add(key)
        ranked.append(call)
        if len(ranked) == 3:
            break
    if ranked:
        lines.append("Where we differed most from traders:")
        for call in ranked:
            ours = float(call["probability_yes"])
            theirs = float(call["market_yes_at_issue"])
            line = (f"{_plain_name(call['underlying'])}: we said "
                    f"{_pct(ours)} chance of going up — traders said "
                    f"{_pct(theirs)}")
            if call.get("outcome") == "win":
                line += " → we were right"
            elif call.get("outcome") == "loss":
                line += " → we were wrong"
            lines.append(line)
    return "\n".join(lines)


def _trust_module(data: dict) -> str | None:
    """Module 6: plain-words progress toward 'proven', from the gate."""
    from parlay_bot.perpetuals.stock_gate import (
        MIN_SETTLED,
        MIN_TRADING_DAYS,
    )

    scopes = (data.get("gate") or {}).get("scopes", {})
    dud = [s for s in scopes.values() if s.get("family") == "dud"]
    if not dud:
        return None
    lines = [(f"To be trusted, each site needs {MIN_SETTLED} scored "
              f"calls over {MIN_TRADING_DAYS} market days. "
              "We are not there yet.")]
    for scope in sorted(dud, key=lambda s: s["venue"]):
        lines.append(
            f"{_venue(scope['venue'])}: "
            f"{_plural(scope['settled'], 'scored call')} · day "
            f"{scope['trading_days']} of {MIN_TRADING_DAYS}")
    return "\n".join(lines)


def build_stock_embed(data: dict) -> discord.Embed:
    """Assemble the one-screen panel from its modules."""
    embed = discord.Embed(
        title="RivaL • Stock Prediction Markets",
        description=(
            "**Still learning — not proven yet.** We guess if big "
            "stocks and indexes go up or down today, and we keep "
            "score honestly."
        ),
        color=discord.Color.blurple(),
    )
    if not data["markets"]:
        embed.add_field(
            name="Today",
            value=("The stock market is closed today, so there are "
                   "no stock calls."
                   if not data["trading_day"] else
                   "No stock markets have come in yet today."),
            inline=False)
    else:
        embed.add_field(name="Today's score",
                        value=_score_module(data), inline=False)
        indexes = _indexes_module(data)
        if indexes:
            embed.add_field(name="Big indexes", value=indexes,
                            inline=False)
        stocks = _stocks_module(data)
        if stocks:
            embed.add_field(name="Big stocks", value=stocks,
                            inline=False)
        calls = _calls_module(data)
        if calls:
            embed.add_field(name="Our calls", value=calls, inline=False)
    trust = _trust_module(data)
    if trust:
        embed.add_field(name="Can this be trusted yet?", value=trust,
                        inline=False)
    embed.set_footer(
        text="We only make calls — we never place bets. Scores come "
             "from Kalshi and Polymarket's own final results.")
    return embed


def render_text(embed: discord.Embed) -> str:
    """The embed as plain lines (proof renders, tests, logs)."""
    lines = []
    if embed.title:
        lines.append(embed.title)
    if embed.description:
        lines.extend(embed.description.splitlines())
    for field in embed.fields:
        lines.append(field.name)
        lines.extend(str(field.value).splitlines())
    if embed.footer and embed.footer.text:
        lines.append(embed.footer.text)
    return "\n".join(lines)


__all__ = [
    "INDEX_UNDERLYINGS",
    "MAX_RENDER_LINES",
    "NAME_UNDERLYINGS",
    "build_stock_embed",
    "read_stock_panel",
    "render_text",
]
