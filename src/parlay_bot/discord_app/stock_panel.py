"""The /stocks PROVING panel: today's stock prediction markets.

Slice 3 of the stock prediction-markets lane (FINAL-DESIGN
2026-12-01). Display only: it reads the stock lane's own tables
(``rival_stock_markets`` / snapshots from Slice 1, ``rival_stock_calls``
/ ``rival_stock_grades`` from Slice 2 when present) and renders today's
markets, the baseline's calls, and the evaluation-only gate status.

Everything on this panel is labeled PROVING -- not qualified: the
stock gate's floors (>=150 settled calls and >=21 settled trading days
per venue x family) cannot be met at launch, and this panel never
promotes anything. No pickers/selects are involved (there is nothing
to pick -- the panel is a read-only board), so the house picker
framework is not triggered. Calls only: no order is ever placed, and
grades come only from the venues' published results.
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
        return "n/a"
    return f"{float(value) * 100:.0f}%"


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

    gate_lines: list[str] = []
    try:
        from parlay_bot.perpetuals.stock_gate import StockGate, render_lines

        gate_lines = render_lines(StockGate(store).summary())
    except Exception:  # noqa: BLE001 - the panel never dies on the gate
        _LOG.exception("stock gate summary unavailable for panel")

    return {
        "today": today,
        "trading_day": is_trading_day(today),
        "markets": markets,
        "calls": calls,
        "gate_lines": gate_lines,
    }


def _market_line(market: dict) -> str:
    label = market["underlying"]
    if market["family"] == "closes_above" and market.get("strike_low"):
        label += f" above ${market['strike_low']:,.0f}"
    return f"{label} {market['venue']}: {_pct(market.get('price'))}"


def build_stock_embed(data: dict) -> discord.Embed:
    """Render the PROVING embed from :func:`read_stock_panel` data."""
    embed = discord.Embed(
        title="RivaL • Stock Prediction Markets — PROVING",
        description=(
            "**PROVING — not qualified.** The stock baseline is being "
            "graded against the market price frozen at issuance. "
            "Promotion needs >=150 settled calls and >=21 settled "
            "trading days per venue x family, with coverage, "
            "superiority and calibration legs — none of that is met "
            "yet, by design."
        ),
        color=discord.Color.blurple(),
    )
    if not data["markets"]:
        embed.add_field(
            name=f"Today ({data['today'].isoformat()})",
            value=("No stock markets collected yet for today."
                   if data["trading_day"] else
                   "Not a trading day — the stock lane is closed."),
            inline=False)
    else:
        indices = [m for m in data["markets"]
                   if m["underlying"] in INDEX_UNDERLYINGS]
        names = [m for m in data["markets"]
                 if m["underlying"] in NAME_UNDERLYINGS]
        range_count = sum(1 for m in data["markets"]
                          if m["family"] == "range")
        index_lines = [_market_line(m) for m in indices
                       if m["family"] != "range"]
        if range_count:
            index_lines.append(
                f"Index range ladders tracked: {range_count} markets")
        if index_lines:
            embed.add_field(name="Indices", value="\n".join(
                index_lines)[:1024], inline=False)
        name_lines = [_market_line(m) for m in names if m["family"] == "dud"]
        if name_lines:
            embed.add_field(name="Single names — Daily Up/Down",
                            value="\n".join(name_lines)[:1024],
                            inline=False)
        ladder_count = sum(1 for m in names if m["family"] == "closes_above")
        if ladder_count:
            embed.add_field(
                name="Closes Above ladders",
                value=f"{ladder_count} strike markets tracked today "
                      "(collection only in this phase).",
                inline=False)
    if data["calls"]:
        lines = []
        for call in data["calls"]:
            edge = (float(call["probability_yes"])
                    - float(call["market_yes_at_issue"]))
            line = (
                f"{call['underlying']} {call['venue']}: "
                f"{call['direction'].upper()} — baseline "
                f"{_pct(call['probability_yes'])} vs market "
                f"{_pct(call['market_yes_at_issue'])} at issuance "
                f"(edge {edge:+.0%})")
            if call.get("outcome"):
                line += f" → {call['outcome']}"
            lines.append(line)
        embed.add_field(name="Baseline calls today",
                        value="\n".join(lines)[:1024], inline=False)
    elif data["markets"]:
        embed.add_field(
            name="Baseline calls today",
            value="None issued yet — issuance windows are 10:00 AM and "
                  "1:00 PM ET on trading days.",
            inline=False)
    if data["gate_lines"]:
        embed.add_field(name="Stock gate (evaluation only)",
                        value="\n".join(data["gate_lines"])[:1024],
                        inline=False)
    embed.set_footer(
        text="Calls only — no orders are placed. Grades use the "
             "venues' published results only.")
    return embed
