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
The whole render is capped at one phone screen (18 lines); a module
with nothing new shows one short line, never a list. Calls only: no
order is ever placed, and scores come only from the venues'
published results.

Final-state honesty (2026-12-01 fix-forward): a decided market is
never dressed as a live chance. Once a market's close has passed,
the boxes show the RESULT ("ended UP today (final)") -- taken from
the venue's own published result on the lane's graded calls when one
exists (the strongest signal the lane stores; the markets and
snapshot tables carry no status of their own), else from a price
pinned at/near 0 or 100. Calls priced off the backup starting price
(``reference_kind='session_first_stamp'``) are kept out of the
biggest-difference box, and the score box says plainly when they
exist -- the learning helper does not learn from those rows either.
"""
from __future__ import annotations

import asyncio
import json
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

MAX_RENDER_LINES = 18

# A latest price this close to 0 or 1, once the close has passed,
# is a result wearing a price tag -- not a live chance.
FINAL_PIN = 0.99

# The backup starting price: the first level seen that morning
# instead of yesterday's close. Rows priced off it are not clean.
FALLBACK_REFERENCE = "session_first_stamp"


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
        call["venue_result"] = (
            grade.get("venue_result") if grade else None)
        call["reference_kind"] = _features(call).get("reference_kind")
    # The venue's own published answer, per market, when any of
    # today's calls on it has been graded -- the final-state signal.
    results: dict[int, str] = {}
    for call in calls:
        if call.get("venue_result"):
            results.setdefault(call["market_key"],
                               str(call["venue_result"]))
    for market in markets:
        market["venue_result"] = results.get(market["market_key"])
    duds = [m for m in markets if m["family"] == "dud"]
    day_done = bool(duds) and all(
        (close := _parse_time(m.get("close_at"))) is not None
        and close <= now for m in duds)

    gate: dict = {}
    try:
        from parlay_bot.perpetuals.stock_gate import StockGate

        gate = StockGate(store).summary()
    except Exception:  # noqa: BLE001 - the panel never dies on the gate
        _LOG.exception("stock gate summary unavailable for panel")

    return {
        "today": today,
        "now": now,
        "trading_day": is_trading_day(today),
        "day_done": day_done,
        "markets": markets,
        "calls": calls,
        "fallback_calls": sum(
            1 for c in calls
            if c.get("reference_kind") == FALLBACK_REFERENCE),
        "gate": gate,
        "learner": read_stock_learner(store),
    }


def _final_state(market: dict, now: datetime) -> str | None:
    """'up' / 'down' / 'tie' once a market's day is final, else None.

    Final means the close has passed AND the day is decided: the
    venue's published result on a graded call first (strongest),
    else a latest price pinned at/near 0 or 100.
    """
    close = _parse_time(market.get("close_at"))
    if close is None or close > now:
        return None
    result = market.get("venue_result")
    if result == "yes":
        return "up"
    if result == "no":
        return "down"
    if result == "50-50":
        return "tie"
    price = market.get("price")
    if price is not None:
        value = float(price)
        if value >= FINAL_PIN:
            return "up"
        if value <= 1.0 - FINAL_PIN:
            return "down"
    return None


def _final_words(state: str) -> str:
    if state == "up":
        return "ended UP today (final)"
    if state == "down":
        return "ended DOWN today (final)"
    return "ended in a tie today (final)"


def _short_name(underlying: str) -> str:
    """The plain name without the ticker: 'S&P 500', 'Nvidia'."""
    return _plain_name(underlying).split(" (")[0]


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
    ties = sum(1 for c in calls
               if str(c.get("outcome") or "").startswith("push"))
    graded = wins + losses + ties
    waiting = len(calls) - graded
    score = (f"{_plural(wins, 'win')} · {_plural(losses, 'loss')}"
             + (f" · {_plural(ties, 'tie')}" if ties else ""))
    if not waiting:
        lines = [(f"We made {_plural(len(calls), 'call')} today — "
                  f"all scored: {score}.")]
    elif graded:
        lines = [
            (f"We made {_plural(len(calls), 'call')} today. "
             f"{graded} have a final score so far."),
            (f"Score so far: {score} "
             f"({waiting} still waiting for final answers)."),
        ]
    else:
        lines = [
            f"We made {_plural(len(calls), 'call')} today.",
            (f"Still waiting on {_plural(waiting, 'call')} — the "
             "final answers come in after the market closes."),
        ]
    fallback = data.get("fallback_calls") or 0
    if fallback:
        lines.append(
            f"{fallback} of today's calls used a backup starting "
            "price — the learning helper does not learn from those.")
    return "\n".join(lines)


def _ladder_final(markets: list[dict], now: datetime) -> bool:
    """True when every priced rung is past its close and pinned."""
    priced = [m for m in markets if m.get("price") is not None
              and m.get("strike_low") is not None]
    if not priced:
        return False
    for market in priced:
        close = _parse_time(market.get("close_at"))
        if close is None or close > now:
            return False
        value = float(market["price"])
        if not (value >= FINAL_PIN or value <= 1.0 - FINAL_PIN):
            return False
    return True


def _ladder_sentence(markets: list[dict], now: datetime) -> str | None:
    """One short sentence for a whole strike ladder."""
    priced = [m for m in markets if m.get("price") is not None
              and m.get("strike_low") is not None]
    if not priced:
        return None
    final = _ladder_final(markets, now)
    likely = [m for m in priced if float(m["price"]) >= 0.5]
    unlikely = [m for m in priced if float(m["price"]) < 0.5]
    if likely and unlikely:
        top = max(float(m["strike_low"]) for m in likely)
        bottom = min(float(m["strike_low"]) for m in unlikely)
        if final:
            return (f"price ladder: it ended the day above "
                    f"${top:,.0f}, but not above ${bottom:,.0f} "
                    "(final)")
        return (f"price ladder: traders think it ends the day above "
                f"${top:,.0f}, but not above ${bottom:,.0f}")
    if likely:
        top = max(float(m["strike_low"]) for m in likely)
        if final:
            return (f"price ladder: it ended the day above every "
                    f"price on the ladder, even ${top:,.0f} (final)")
        return (f"price ladder: traders think it ends the day above "
                f"every price on the ladder, even ${top:,.0f}")
    bottom = min(float(m["strike_low"]) for m in unlikely)
    if final:
        return (f"price ladder: it ended the day below every price "
                f"on the ladder, even ${bottom:,.0f} (final)")
    return (f"price ladder: traders think it ends the day below "
            f"every price on the ladder, even ${bottom:,.0f}")


def _indexes_module(data: dict) -> str | None:
    """Module 3: one line per index, both venues on the same line."""
    markets = [m for m in data["markets"]
               if m["underlying"] in INDEX_UNDERLYINGS]
    if not markets:
        return None
    now = data["now"]
    lines = []
    for underlying in INDEX_UNDERLYINGS:
        duds = [m for m in markets if m["underlying"] == underlying
                and m["family"] == "dud"]
        ladders = [m for m in markets if m["underlying"] == underlying
                   and m["family"] == "closes_above"]
        parts = []
        for market in duds:
            state = _final_state(market, now)
            if state:
                parts.append(
                    f"{_venue(market['venue'])} {_final_words(state)}")
            else:
                parts.append(
                    f"{_venue(market['venue'])} "
                    f"{_pct(market.get('price'))} chance of going up")
        ladder = _ladder_sentence(ladders, now) if ladders else None
        if ladder:
            parts.append(ladder)
        if parts:
            lines.append(
                f"{_short_name(underlying)}: " + "; ".join(parts))
    ranges = [m for m in markets if m["family"] == "range"]
    if ranges and lines:
        lines[-1] += (f" · Also {len(ranges)} index ranges, "
                      "no calls on those.")
    return "\n".join(lines) if lines else None


def _stocks_module(data: dict) -> str | None:
    """Module 4: the big stocks, grouped by direction, never a list."""
    duds = [m for m in data["markets"]
            if m["underlying"] in NAME_UNDERLYINGS
            and m["family"] == "dud"]
    if not duds:
        return None
    now = data["now"]
    by_name = {}
    for market in duds:
        by_name.setdefault(market["underlying"], market)
    ended_up, ended_down, ended_tie, live_up, live_down = [], [], [], [], []
    for underlying in NAME_UNDERLYINGS:
        market = by_name.get(underlying)
        if market is None:
            continue
        state = _final_state(market, now)
        name = _short_name(underlying)
        if state == "up":
            ended_up.append(name)
        elif state == "down":
            ended_down.append(name)
        elif state == "tie":
            ended_tie.append(name)
        elif float(market.get("price") or 0) >= 0.5:
            live_up.append(f"{name} {_pct(market.get('price'))}")
        else:
            live_down.append(f"{name} {_pct(market.get('price'))}")
    lines = []
    if ended_up or ended_down or ended_tie:
        groups = []
        if ended_up:
            groups.append("Ended UP: " + " · ".join(ended_up))
        if ended_down:
            groups.append("Ended DOWN: " + " · ".join(ended_down))
        if ended_tie:
            groups.append("Ended in a tie: " + " · ".join(ended_tie))
        lines.append(" — ".join(groups))
    if live_up or live_down:
        groups = []
        if live_up:
            groups.append("UP: " + " · ".join(live_up))
        if live_down:
            groups.append("DOWN: " + " · ".join(live_down))
        lines.append("Traders say — " + " — ".join(groups))
    ladders = [m for m in data["markets"]
               if m["underlying"] in NAME_UNDERLYINGS
               and m["family"] == "closes_above"]
    if ladders and lines:
        lines[-1] += f" · Plus {len(ladders)} stock ladders, no calls."
    return "\n".join(lines)


def _calls_module(data: dict, max_examples: int = 3) -> str | None:
    """Module 5: our calls -- a summary and the biggest differences.

    The difference examples come only from clean calls (priced off
    yesterday's close or the site's own line). Backup-price calls
    disagree wildly for a known, boring reason, so showcasing them
    would mislead; when there are no clean calls, the box says so.
    """
    calls = data["calls"]
    if not calls:
        return None
    ups = sum(1 for c in calls if str(c["direction"]).lower() == "yes")
    downs = len(calls) - ups
    lines = [f"We said UP on {ups} calls and DOWN on {downs}."]
    clean = [c for c in calls
             if c.get("reference_kind") != FALLBACK_REFERENCE]
    if not clean:
        lines.append(
            "No clean calls to compare today — today's Polymarket "
            "calls used a backup starting price, so we don't count "
            "them here.")
        return "\n".join(lines)
    ranked_all = sorted(
        clean,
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
        if len(ranked) == max_examples:
            break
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
    progress = " · ".join(
        f"{_venue(scope['venue'])}: "
        f"{_plural(scope['settled'], 'scored call')} · day "
        f"{scope['trading_days']} of {MIN_TRADING_DAYS}"
        for scope in sorted(dud, key=lambda s: s["venue"]))
    return (f"To be trusted, each site needs {MIN_SETTLED} scored "
            f"calls over {MIN_TRADING_DAYS} market days — we are "
            f"not there yet. {progress}")


def _learner_status_line(learner: dict | None) -> str:
    """One compact line about the learning helper, or "".

    Folded into the status line so the main panel keeps its
    one-screen shape -- no new module, no extra lines.
    """
    if not learner or not learner.get("issued"):
        return ""
    scored = learner["scored"]
    if scored:
        return (f" Our learning helper has {_plural(scored, 'scored call')} "
                "so far and learns from every one.")
    return (" Our learning helper made its first practice calls and "
            "is waiting for final scores.")


def _status_description(data: dict) -> str:
    """The status line; after the close it says the day is final."""
    if data.get("day_done"):
        return (
            "**Still learning — not proven yet.**\n"
            "Markets are closed — these are today's final results. "
            "Next calls come on the next market day."
            + _learner_status_line(data.get("learner"))
        )
    return (
        "**Still learning — not proven yet.** We guess if big "
        "stocks and indexes go up or down today, and we keep "
        "score honestly."
        + _learner_status_line(data.get("learner"))
    )


def build_stock_embed(data: dict, _max_examples: int = 3) -> discord.Embed:
    """Assemble the one-screen panel from its modules.

    If a full day's render would pass the line cap, the biggest-
    difference examples are trimmed first (fewest kept that fit) --
    the summary always stays, and every call is still one tap away
    in Pick a stock.
    """
    embed = discord.Embed(
        title="RivaL • Stock Prediction Markets",
        description=_status_description(data),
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
        calls = _calls_module(data, max_examples=_max_examples)
        if calls:
            embed.add_field(name="Our calls", value=calls, inline=False)
    trust = _trust_module(data)
    if trust:
        embed.add_field(name="Can this be trusted yet?", value=trust,
                        inline=False)
    embed.set_footer(
        text="We only make calls — we never place bets. Scores come "
             "from Kalshi and Polymarket's own final results.")
    if _max_examples > 0 and \
            len(render_text(embed).splitlines()) > MAX_RENDER_LINES:
        return build_stock_embed(data, _max_examples - 1)
    return embed


# ---------------------------------------------------------------------------
# Button views -- details live behind a tap, one small box per topic,
# so the main panel above never grows. Same plain-language rules.
# ---------------------------------------------------------------------------

# Scored practice calls needed before "beating the traders yet" gets
# a yes/no answer; below that the honest answer is "not enough yet".
BEATING_MIN_SCORED = 10

# (venue, underlying) pairs the pick-a-stock box can show: the two
# Kalshi index markets plus every Polymarket name in the lane.
PICK_CHOICES: tuple[tuple[str, str], ...] = (
    ("kalshi", "SPX"), ("kalshi", "NDX"),
    ("polymarket", "SPX"), ("polymarket", "SPY"),
) + tuple(("polymarket", name) for name in NAME_UNDERLYINGS)

# Where a call's "line to beat" came from, in plain words.
REFERENCE_WORDS = {
    "venue_strike": "the line the site set for today",
    "yahoo_prior_close": "yesterday's closing price (from Yahoo)",
    "session_first_stamp": "the first price we saw this morning",
}


def _window_words(window) -> str:
    text = str(window or "")
    if text.startswith("10"):
        return "10 in the morning"
    if text.startswith("13"):
        return "1 in the afternoon"
    return text


def _plain_outcome(raw) -> str | None:
    """Grade outcome in panel words (the lane stores ties long-form)."""
    if raw is None:
        return None
    text = str(raw)
    return "push" if text.startswith("push") else text


def _features(call: dict) -> dict:
    try:
        parsed = json.loads(call.get("features_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _money(value) -> str:
    if value is None:
        return "?"
    return f"${float(value):,.2f}"


def read_stock_learner(store) -> dict:
    """The learning helper's progress, from its own tables only."""
    calls = _safe_rows(
        store, "SELECT * FROM rival_stock_learner_calls ORDER BY call_id")
    states = _safe_rows(store, "SELECT * FROM rival_stock_learner_state")
    graded = [c for c in calls if c.get("outcome_value") is not None]
    days = {
        (at := _parse_time(c.get("issued_at"))) and at.astimezone(ET).date()
        for c in graded
    }
    days.discard(None)
    verdict = "none"
    if graded:
        if len(graded) < BEATING_MIN_SCORED:
            verdict = "early"
        else:
            ours = sum(float(c["brier_learner"]) for c in graded
                       if c.get("brier_learner") is not None)
            theirs = sum(float(c["brier_market"]) for c in graded
                         if c.get("brier_market") is not None)
            verdict = "yes" if ours < theirs else (
                "no" if ours > theirs else "even")
    paused = any(str(s.get("scope")) == "GLOBAL" and s.get("disabled")
                 for s in states)
    # Per-site progress toward the same trust bar the normal calls
    # are judged by, from the gate's own learner evaluation (one
    # shared source for both). A read failure or a store whose
    # learner calls have no market rows yet leaves this empty and
    # the box falls back to the pooled lines.
    gate_scopes: list[dict] = []
    try:
        from parlay_bot.perpetuals.stock_gate import StockGate

        summary = StockGate(store).learner_summary()
        for key in sorted(summary.get("scopes", {})):
            scope = summary["scopes"][key]
            gate_scopes.append({
                "venue": scope["venue"],
                "scored": scope["settled"],
                "days": scope["trading_days"],
            })
    except Exception:  # noqa: BLE001 - the box must still render
        gate_scopes = []
    return {
        "issued": len(calls),
        "scored": len(graded),
        "days": len(days),
        "verdict": verdict,
        "paused": bool(paused),
        "gate_scopes": gate_scopes,
    }


def build_learner_embed(learner: dict) -> discord.Embed:
    """The Learner box: how far the learning helper has got."""
    from parlay_bot.perpetuals.stock_gate import (
        MIN_SETTLED,
        MIN_TRADING_DAYS,
    )

    embed = discord.Embed(
        title="RivaL • Stock Learning Helper",
        color=discord.Color.blurple())
    if not learner.get("issued"):
        embed.add_field(
            name="Learning helper",
            value=("Our learning helper has not made any practice "
                   "calls yet. When it does, it will learn from every "
                   "final score."),
            inline=False)
        return embed
    lines = [
        ("It makes practice calls on the same stocks, next to our "
         "normal calls, and learns a little from every final score."),
    ]
    gate_scopes = learner.get("gate_scopes") or []
    if gate_scopes:
        # The trust bar is per site, so progress is shown per site
        # -- the same numbers the promotion decision will read.
        for scope in gate_scopes:
            lines.append(
                f"{scope['venue'].capitalize()}: {scope['scored']} of "
                f"{MIN_SETTLED} scored calls · day {scope['days']} of "
                f"{MIN_TRADING_DAYS}.")
    else:
        lines.append(
            f"Scored calls so far: {learner['scored']} of {MIN_SETTLED} "
            "needed to be trusted.")
        lines.append(
            f"Market days so far: {learner['days']} of "
            f"{MIN_TRADING_DAYS} needed.")
    waiting = learner["issued"] - learner["scored"]
    if waiting:
        lines.append(f"{_plural(waiting, 'practice call')} waiting "
                     "for final scores.")
    verdict = learner["verdict"]
    if verdict == "none":
        lines.append("No final scores yet, so it has not started "
                     "learning.")
    elif verdict == "early":
        lines.append("Beating the traders yet? Not enough scores "
                     "yet to tell.")
    elif verdict == "yes":
        lines.append("Beating the traders yet? So far, yes — its "
                     "guesses landed closer to the final answers "
                     "than the traders' prices.")
    elif verdict == "no":
        lines.append("Beating the traders yet? Not yet — the "
                     "traders' prices have been closer so far.")
    else:
        lines.append("Beating the traders yet? Dead even so far.")
    if learner.get("paused"):
        lines.append("It stopped itself to stay safe and is not "
                     "making new practice calls.")
    embed.add_field(name="Learning helper", value="\n".join(lines),
                    inline=False)
    embed.set_footer(
        text="Practice calls only — it never places bets and "
             "changes nothing until it proves itself.")
    return embed


def read_stock_pick(store, now: datetime, venue: str,
                    underlying: str) -> dict:
    """One stock's box: traders' odds, our call, the line, status."""
    from parlay_bot.perpetuals.stock_calls import yahoo_symbol

    local = now.astimezone(ET)
    today = local.date()
    markets = [m for m in _safe_rows(
        store,
        "SELECT * FROM rival_stock_markets WHERE venue=? "
        "AND underlying=? AND family='dud'", (venue, underlying))
        if (close := _parse_time(m.get("close_at"))) is not None
        and close.astimezone(ET).date() == today]
    market = markets[0] if markets else None
    price = None
    call = None
    outcome = None
    venue_result = None
    if market is not None:
        snaps = _safe_rows(
            store,
            "SELECT * FROM rival_stock_market_snapshots "
            "WHERE market_key=? ORDER BY snapshot_at",
            (market["market_key"],))
        if snaps:
            snap = snaps[-1]
            bid, ask = snap.get("yes_bid"), snap.get("yes_ask")
            if bid is not None and ask is not None:
                price = (float(bid) + float(ask)) / 2.0
            else:
                price = snap.get("last_price")
        todays = [c for c in _safe_rows(
            store,
            "SELECT * FROM rival_stock_calls WHERE market_key=? "
            "AND model='stock-baseline-v1' ORDER BY issued_at",
            (market["market_key"],))
            if (issued := _parse_time(c.get("issued_at"))) is not None
            and issued.astimezone(ET).date() == today]
        if todays:
            call = todays[-1]
            grades = {g["call_id"]: g for g in _safe_rows(
                store, "SELECT * FROM rival_stock_grades")}
            grade = grades.get(call["call_id"])
            outcome = _plain_outcome(
                grade.get("outcome") if grade else None)
            venue_result = grade.get("venue_result") if grade else None
    levels = _safe_rows(
        store,
        "SELECT * FROM rival_stock_underlying_snapshots "
        "WHERE underlying=? ORDER BY snapshot_at",
        (yahoo_symbol(underlying),))
    level = float(levels[-1]["level"]) if levels else None
    final = None
    if market is not None:
        final = _final_state(
            {"close_at": market["close_at"], "price": price,
             "venue_result": venue_result}, now)
    return {
        "venue": venue, "underlying": underlying, "today": today,
        "market": market, "price": price, "call": call,
        "outcome": outcome, "level": level, "final": final,
        "closed": bool(market is not None
                       and _parse_time(market["close_at"]) <= now),
    }


def build_pick_embed(data: dict) -> discord.Embed:
    """One stock, one box: traders vs us, the line, where it stands."""
    venue = _venue(data["venue"])
    embed = discord.Embed(
        title=f"RivaL • {_plain_name(data['underlying'])}",
        color=discord.Color.blurple())
    if data["market"] is None:
        embed.add_field(
            name="Today",
            value=f"No market for this one on {venue} today.",
            inline=False)
        return embed
    lines = []
    if data.get("final"):
        lines.append(f"On {venue}, this one {_final_words(data['final'])}.")
    elif data["price"] is not None:
        lines.append(f"Traders on {venue} say {_pct(data['price'])} "
                     "chance of going up right now.")
    call = data["call"]
    if call is not None:
        lines.append(
            f"Our call ({_window_words(call.get('issued_window'))}): "
            f"we said {_pct(call.get('probability_yes'))} chance of "
            "going up.")
        features = _features(call)
        strike = call.get("strike_used")
        if strike is None:
            strike = features.get("strike_used")
        source = REFERENCE_WORDS.get(
            str(features.get("reference_kind") or ""))
        if strike is not None:
            line = f"The line to beat: {_money(strike)}"
            if source:
                line += f" — {source}"
            lines.append(line + ".")
        if data["outcome"] == "win":
            lines.append("Final score: we were right.")
        elif data["outcome"] == "loss":
            lines.append("Final score: we were wrong.")
        elif data["outcome"] == "push":
            lines.append("Final score: it ended in a tie.")
        elif data["closed"]:
            lines.append(f"Still waiting — {venue} has not posted "
                         "the final answer yet.")
        else:
            lines.append("Still waiting — final answers come after "
                         "the market closes.")
    else:
        lines.append("We have not made a call on this one yet today.")
        strike = data["market"].get("strike_low")
        if strike is not None:
            lines.append(f"The line to beat: {_money(strike)} — "
                         "the line the site set for today.")
    if data["level"] is not None:
        lines.append(f"Latest price we saw: {_money(data['level'])} "
                     "(from Yahoo).")
    embed.add_field(name="Today", value="\n".join(lines), inline=False)
    embed.set_footer(text="We only make calls — we never place bets.")
    return embed


def read_stock_history(store, now: datetime, *, days: int = 7) -> dict:
    """Past days, one summary line per day -- never a call list."""
    today = now.astimezone(ET).date()
    calls = _safe_rows(
        store,
        "SELECT c.* FROM rival_stock_calls c "
        "WHERE c.model='stock-baseline-v1' ORDER BY c.issued_at")
    grades = {g["call_id"]: g for g in _safe_rows(
        store, "SELECT * FROM rival_stock_grades")}
    per_day: dict = {}
    totals = {"calls": 0, "wins": 0, "losses": 0, "ties": 0}
    for call in calls:
        issued = _parse_time(call.get("issued_at"))
        if issued is None:
            continue
        grade = grades.get(call["call_id"])
        outcome = _plain_outcome(grade.get("outcome") if grade else None)
        totals["calls"] += 1
        if outcome == "win":
            totals["wins"] += 1
        elif outcome == "loss":
            totals["losses"] += 1
        elif outcome == "push":
            totals["ties"] += 1
        day = issued.astimezone(ET).date()
        if day >= today:
            continue
        bucket = per_day.setdefault(
            day, {"calls": 0, "wins": 0, "losses": 0, "ties": 0})
        bucket["calls"] += 1
        if outcome == "win":
            bucket["wins"] += 1
        elif outcome == "loss":
            bucket["losses"] += 1
        elif outcome == "push":
            bucket["ties"] += 1
    recent = sorted(per_day.items(), reverse=True)[:days]
    return {"days": recent, "totals": totals}


def _day_score_text(bucket: dict) -> str:
    waiting = (bucket["calls"] - bucket["wins"] - bucket["losses"]
               - bucket["ties"])
    parts = [f"{_plural(bucket['wins'], 'win')}",
             f"{_plural(bucket['losses'], 'loss')}"]
    if bucket["ties"]:
        parts.append(f"{_plural(bucket['ties'], 'tie')}")
    if waiting:
        parts.append(f"{waiting} still waiting")
    return " · ".join(parts)


def build_history_embed(data: dict) -> discord.Embed:
    """The History box: past days summed up, plus all-time totals."""
    embed = discord.Embed(
        title="RivaL • Stock Calls — Past Days",
        color=discord.Color.blurple())
    if data["days"]:
        lines = [
            f"{day:%a, %b} {day.day} — {_plural(bucket['calls'], 'call')}: "
            f"{_day_score_text(bucket)}"
            for day, bucket in data["days"]
        ]
        embed.add_field(name="Past days", value="\n".join(lines),
                        inline=False)
    else:
        embed.add_field(
            name="Past days",
            value="No past days yet — the record is still on its "
                  "first day.",
            inline=False)
    totals = data["totals"]
    if totals["calls"]:
        embed.add_field(
            name="All days so far",
            value=(f"{_plural(totals['calls'], 'call')}: "
                   f"{_day_score_text(totals)}"),
            inline=False)
    embed.set_footer(
        text="Scores come from Kalshi and Polymarket's own final "
             "results.")
    return embed


def read_stock_why(store) -> dict:
    """The newest call's own saved facts, for one real example."""
    calls = _safe_rows(
        store,
        "SELECT c.*, m.venue, m.underlying FROM rival_stock_calls c "
        "JOIN rival_stock_markets m ON m.market_key = c.market_key "
        "WHERE c.model='stock-baseline-v1' ORDER BY c.issued_at")
    if not calls:
        return {"call": None}
    call = calls[-1]
    grades = {g["call_id"]: g for g in _safe_rows(
        store, "SELECT * FROM rival_stock_grades")}
    grade = grades.get(call["call_id"])
    call["outcome"] = _plain_outcome(
        grade.get("outcome") if grade else None)
    issued = _parse_time(call.get("issued_at"))
    call["day"] = issued.astimezone(ET).date() if issued else None
    return {"call": call}


def build_why_embed(data: dict) -> discord.Embed:
    """The Why box: how a call is made, plus one real example."""
    embed = discord.Embed(
        title="RivaL • How We Make a Stock Call",
        color=discord.Color.blurple())
    embed.add_field(
        name="Three things we look at",
        value=(
            "1. Where the price is, compared with the line it has "
            "to beat.\n"
            "2. How much the price has been swinging lately — "
            "bigger swings mean less sure.\n"
            "3. How much time is left before the market closes."),
        inline=False)
    call = data.get("call")
    if call is None:
        embed.add_field(
            name="One real example",
            value="No calls yet, so there is no example to show.",
            inline=False)
    else:
        features = _features(call)
        level = call.get("underlying_level")
        if level is None:
            level = features.get("level")
        strike = call.get("strike_used")
        if strike is None:
            strike = features.get("strike_used")
        source = REFERENCE_WORDS.get(
            str(features.get("reference_kind") or ""))
        when = ""
        if call.get("day") is not None:
            when = f"{call['day']:%a, %b} {call['day'].day}, "
        lines = [
            (f"{_plain_name(call['underlying'])} on {_venue(call['venue'])}"
             f" — {when}{_window_words(call.get('issued_window'))}:")
        ]
        if level is not None and strike is not None:
            line = (f"The price was {_money(level)} and the line "
                    f"was {_money(strike)}")
            if source:
                line += f" ({source})"
            lines.append(line + ".")
        lines.append(
            f"We said {_pct(call.get('probability_yes'))} chance of "
            f"going up. Traders said "
            f"{_pct(call.get('market_yes_at_issue'))}.")
        if call.get("outcome") == "win":
            lines.append("Final score: we were right.")
        elif call.get("outcome") == "loss":
            lines.append("Final score: we were wrong.")
        elif call.get("outcome") == "push":
            lines.append("Final score: it ended in a tie.")
        else:
            lines.append("No final score for this one yet.")
        embed.add_field(name="One real example",
                        value="\n".join(lines), inline=False)
    embed.add_field(
        name="The learning helper",
        value=("It watches every final score and nudges its own "
               "guesses a little each time, so it slowly learns "
               "what works. It has to prove itself before anyone "
               "trusts it."),
        inline=False)
    return embed


class StockPickView(discord.ui.View):
    """The pick-a-stock box: a picker, then that stock's own box."""

    def __init__(self, store, *, user_id: int | None = None) -> None:
        super().__init__(timeout=900)
        self.store = store
        self.user_id = user_id
        options = [
            discord.SelectOption(
                label=f"{_plain_name(underlying)} — {_venue(venue)}",
                value=f"{venue}:{underlying}")
            for venue, underlying in PICK_CHOICES
        ]
        select = discord.ui.Select(
            placeholder="Pick a stock or index",
            options=options,
            custom_id="rival:stocks:pick")
        select.callback = self._on_pick
        self.add_item(select)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if self.user_id is not None \
                and interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This box belongs to someone else — run /stocks "
                "for your own.", ephemeral=True)
            return False
        return True

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        value = interaction.data["values"][0]
        venue, underlying = value.split(":", 1)
        try:
            data = await asyncio.wait_for(
                asyncio.to_thread(
                    read_stock_pick, self.store, datetime.now(UTC),
                    venue, underlying),
                timeout=10)
            embed = build_pick_embed(data)
        except Exception:  # noqa: BLE001 - never reveal backend details
            _LOG.exception("stock pick render failed")
            embed = discord.Embed(
                title="⏳ That stock could not be loaded",
                description="Please try again in a moment.",
                color=discord.Color.orange())
        await interaction.response.edit_message(embed=embed, view=self)


class StockPanelView(discord.ui.View):
    """Buttons under the /stocks panel: one small box per tap."""

    def __init__(self, store, *, user_id: int | None = None) -> None:
        super().__init__(timeout=900)
        self.store = store
        self.user_id = user_id
        for action, label in (
                ("today", "Today"), ("learner", "Learner"),
                ("pick", "Pick a stock"), ("history", "History"),
                ("why", "Why")):
            button = discord.ui.Button(
                label=label, style=discord.ButtonStyle.secondary,
                custom_id=f"rival:stocks:{action}")
            button.callback = self._callback(action)
            self.add_item(button)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if self.user_id is not None \
                and interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This panel belongs to someone else — run /stocks "
                "for your own.", ephemeral=True)
            return False
        return True

    def _callback(self, action: str):
        async def handle(interaction: discord.Interaction) -> None:
            if not await self._guard(interaction):
                return
            try:
                if action == "today":
                    data = await asyncio.wait_for(
                        asyncio.to_thread(
                            read_stock_panel, self.store,
                            datetime.now(UTC)),
                        timeout=10)
                    await interaction.response.edit_message(
                        embed=build_stock_embed(data), view=self)
                elif action == "learner":
                    learner = await asyncio.wait_for(
                        asyncio.to_thread(
                            read_stock_learner, self.store),
                        timeout=10)
                    await interaction.response.send_message(
                        embed=build_learner_embed(learner),
                        ephemeral=True)
                elif action == "pick":
                    embed = discord.Embed(
                        title="RivaL • Pick a Stock",
                        description="Choose one to see traders vs "
                                    "us, the line to beat, and where "
                                    "it stands.",
                        color=discord.Color.blurple())
                    await interaction.response.send_message(
                        embed=embed,
                        view=StockPickView(
                            self.store, user_id=self.user_id),
                        ephemeral=True)
                elif action == "history":
                    history = await asyncio.wait_for(
                        asyncio.to_thread(
                            read_stock_history, self.store,
                            datetime.now(UTC)),
                        timeout=10)
                    await interaction.response.send_message(
                        embed=build_history_embed(history),
                        ephemeral=True)
                elif action == "why":
                    why = await asyncio.wait_for(
                        asyncio.to_thread(
                            read_stock_why, self.store),
                        timeout=10)
                    await interaction.response.send_message(
                        embed=build_why_embed(why), ephemeral=True)
            except Exception:  # noqa: BLE001 - never reveal details
                _LOG.exception("stock panel button failed action=%s",
                               action)
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "That box could not be loaded. Please try "
                        "again in a moment.", ephemeral=True)
        return handle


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
    "BEATING_MIN_SCORED",
    "FALLBACK_REFERENCE",
    "FINAL_PIN",
    "INDEX_UNDERLYINGS",
    "MAX_RENDER_LINES",
    "NAME_UNDERLYINGS",
    "PICK_CHOICES",
    "StockPanelView",
    "StockPickView",
    "build_history_embed",
    "build_learner_embed",
    "build_pick_embed",
    "build_stock_embed",
    "build_why_embed",
    "read_stock_history",
    "read_stock_learner",
    "read_stock_panel",
    "read_stock_pick",
    "read_stock_why",
    "render_text",
]
