"""The /pmus panel: the Polymarket US Up/Down lane, on one screen.

Slice 3 (2026-12-01), mirroring the /stocks panel (stock_panel.py):
presentation only -- reads only the PMUS lane's own tables
(rival_pmus_markets / rival_pmus_calls / rival_pmus_grades) plus the
evaluation-only gate summary, and builds ONE embed from small
per-module builder functions. Short labels and numbers, no paragraph
walls. The gate writes nothing and this panel promotes nothing:
``would_promote`` is reported as a gate note only, and the promoted
count stays 0 until the gate process itself says otherwise.

Headline, always: PROVING -- still learning, not proven yet.
Calls only: no order is ever placed, and scores come only from
Polymarket US published settlement.
"""
from __future__ import annotations

import logging
from datetime import datetime

import discord

_LOG = logging.getLogger(__name__)

# Scope display order: crypto per coin, then oil, then gas.
CRYPTO_ASSETS = ("BTC", "ETH", "SOL", "XRP")
SCOPE_LABELS = {"oil_updown": "Oil", "gas_updown": "Gas"}

MAX_RENDER_LINES = 25


def _safe_rows(store, sql: str, params: tuple = ()) -> list[dict]:
    """Rows for ``sql``, or [] when the table does not exist yet."""
    try:
        with store.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]
    except Exception:  # noqa: BLE001 - a missing lane table renders empty
        return []


def _scope_key(family: str, asset: str | None) -> str:
    from parlay_bot.perpetuals.pmus_gate import scope_key

    return scope_key(family, asset or "")


def _scope_label(scope: dict) -> str:
    if scope["family"] == "crypto_updown":
        return str(scope.get("asset") or "?")
    return SCOPE_LABELS.get(scope["family"], scope["family"])


def _scope_sort(scope: dict) -> tuple:
    if scope["family"] == "crypto_updown":
        asset = str(scope.get("asset") or "")
        rank = (CRYPTO_ASSETS.index(asset) if asset in CRYPTO_ASSETS
                else len(CRYPTO_ASSETS))
        return (0, rank)
    return (1, 0) if scope["family"] == "oil_updown" else (2, 0)


def read_pmus_panel(store, now: datetime) -> dict:
    """Assemble the panel data from the PMUS lane's tables only."""
    rows = _safe_rows(
        store,
        "SELECT c.call_id, c.direction, m.family, m.asset, "
        "g.outcome FROM rival_pmus_calls c "
        "JOIN rival_pmus_markets m ON m.market_key = c.market_key "
        "LEFT JOIN rival_pmus_grades g ON g.call_id = c.call_id "
        "ORDER BY c.call_id")
    scopes: dict[str, dict] = {}
    for row in rows:
        key = _scope_key(row["family"], row.get("asset"))
        scope = scopes.setdefault(key, {
            "scope": key, "family": row["family"],
            "asset": (row.get("asset")
                      if row["family"] == "crypto_updown" else None),
            "issued": 0, "graded": 0, "wins": 0, "losses": 0,
            "pushes": 0, "settled": 0, "days": 0, "coverage": 0.0,
            "verdict": "collecting", "would_promote": False})
        scope["issued"] += 1
        outcome = row.get("outcome")
        if outcome is not None:
            scope["graded"] += 1
        if outcome == "win":
            scope["wins"] += 1
        elif outcome == "loss":
            scope["losses"] += 1
        elif outcome == "push":
            scope["pushes"] += 1

    gate: dict = {}
    try:
        from parlay_bot.perpetuals.pmus_gate import PmusGate

        gate = PmusGate(store).summary()
    except Exception:  # noqa: BLE001 - the panel never dies on the gate
        _LOG.exception("pmus gate summary unavailable for panel")
    for key, gate_scope in (gate.get("scopes") or {}).items():
        scope = scopes.setdefault(key, {
            "scope": key, "family": gate_scope["family"],
            "asset": gate_scope.get("asset"),
            "issued": 0, "graded": 0, "wins": 0, "losses": 0,
            "pushes": 0, "settled": 0, "days": 0, "coverage": 0.0,
            "verdict": "collecting", "would_promote": False})
        scope["issued"] = gate_scope["issued"]
        scope["settled"] = gate_scope["settled"]
        scope["days"] = gate_scope["days"]
        scope["coverage"] = gate_scope["coverage"]
        scope["verdict"] = gate_scope["verdict"]
        scope["would_promote"] = bool(gate_scope["would_promote"])

    ordered = sorted(scopes.values(), key=_scope_sort)
    totals = {
        "issued": sum(s["issued"] for s in ordered),
        "graded": sum(s["graded"] for s in ordered),
        "wins": sum(s["wins"] for s in ordered),
        "losses": sum(s["losses"] for s in ordered),
        "pushes": sum(s["pushes"] for s in ordered),
    }
    return {
        "now": now,
        "scopes": ordered,
        "totals": totals,
        "gate": gate,
        # The gate writes nothing and promotes nothing; this stays 0
        # unless a future gate process (not this panel) changes it.
        "promoted": 0,
        "would_promote": [s["scope"] for s in ordered
                           if s["would_promote"]],
    }


# ---------------------------------------------------------------------------
# Modules -- one builder per block.
# ---------------------------------------------------------------------------

def _score_module(data: dict) -> str:
    """Module: totals -- calls issued, graded, wins/losses/pushes."""
    totals = data["totals"]
    if not totals["issued"]:
        return "No calls yet — still collecting markets."
    return (f"{totals['issued']} calls · {totals['graded']} graded · "
            f"{totals['wins']}W-{totals['losses']}L · "
            f"{totals['pushes']} pushes")


def _families_module(data: dict) -> str | None:
    """Module: one short line per family scope."""
    if not data["scopes"]:
        return None
    lines = []
    for scope in data["scopes"]:
        lines.append(
            f"{_scope_label(scope)}: {scope['issued']} calls · "
            f"{scope['graded']} graded · "
            f"{scope['wins']}W-{scope['losses']}L · "
            f"{scope['pushes']} pushes")
    return "\n".join(lines)


def _gate_module(data: dict) -> str:
    """Module: gate progress vs the floors, per scope."""
    from parlay_bot.perpetuals.pmus_gate import MIN_DAYS, MIN_SETTLED

    if not data["scopes"]:
        return (f"No graded calls yet. Floors per family: "
                f"{MIN_SETTLED} settled · {MIN_DAYS} days.")
    lines = []
    for scope in data["scopes"]:
        lines.append(
            f"{_scope_label(scope)}: settled "
            f"{scope['settled']}/{MIN_SETTLED} · days "
            f"{scope['days']}/{MIN_DAYS} · cov "
            f"{scope['coverage']:.2f}")
    return "\n".join(lines)


def _promoted_module(data: dict) -> str:
    """Module: promoted count -- 0 unless the gate says otherwise."""
    text = f"Promoted: {data['promoted']}"
    if data["would_promote"]:
        names = ", ".join(data["would_promote"])
        text += f" (gate report only: {names} would promote — not promoted)"
    return text


def build_pmus_embed(data: dict) -> discord.Embed:
    """Assemble the one-screen panel from its modules."""
    embed = discord.Embed(
        title="RivaL • Polymarket US Up/Down",
        description=(
            "**PROVING — still learning, not proven yet.** "
            "Crypto, oil and gas Up/Down calls on Polymarket US, "
            "scored only on its published results."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Score", value=_score_module(data),
                    inline=False)
    families = _families_module(data)
    if families:
        embed.add_field(name="Families", value=families, inline=False)
    embed.add_field(name="Gate progress", value=_gate_module(data),
                    inline=False)
    embed.add_field(name="Promoted", value=_promoted_module(data),
                    inline=False)
    embed.set_footer(
        text="We only make calls — we never place bets. Scores come "
             "from Polymarket US published results only.")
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
    "CRYPTO_ASSETS",
    "MAX_RENDER_LINES",
    "build_pmus_embed",
    "read_pmus_panel",
    "render_text",
]
