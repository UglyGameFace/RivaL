"""Compact, market-scoped Performance views with explicit XMarket lifecycle."""
from __future__ import annotations

import math
from datetime import UTC, datetime

import discord

from parlay_bot.discord_app.answer_cards import RESEARCH_FOOTER
from parlay_bot.discord_app.data_dashboard import horizon_label
from parlay_bot.perpetuals.markets import ASSET_NAMES

SECTIONS = {
    "overview": "Overview", "models": "Models", "contests": "Contests",
    "accuracy": "Accuracy", "health": "Health",
}
# Product pass PR-5: Bot Performance is the single results surface and its
# selector holds exactly the five sections above. Old keys keep resolving
# (the Step 3 pattern — a stale menu lands on the consolidated answer,
# never a dead section): "exchanges" was renamed Accuracy, and Full
# evidence ("details") left the selector but stayed reachable from its own
# button on the Performance page. Menu untangle Phase 3: the Polymarket
# section is now Contests (the market-relative screen: Polymarket + Kalshi),
# and Full evidence was CUT — "details" now lands on Models, where its
# facts (leaders, lab, workbench, stopped record) already live.
LEGACY_SECTIONS = {"exchanges": "accuracy", "details": "models",
                   "polymarket": "contests"}


def resolve_section(section):
    """The canonical section key for a current or legacy key, else None."""
    section = LEGACY_SECTIONS.get(section, section)
    return section if section in SECTIONS else None


def _number(value):
    return value if not isinstance(value, bool) and isinstance(value, (int, float)) \
        and math.isfinite(value) else None


def exchange_summary(reports, horizon):
    from parlay_bot.discord_app.home import score_consistency_problems

    report = reports.get("exchange")
    part = report.get("last_7d", {}).get(horizon) if isinstance(report, dict) else None
    if not isinstance(part, dict):
        return "Exchange performance unavailable", "Couldn't load this scope. Press Refresh."
    n, correct = int(part.get("decided") or 0), int(part.get("correct") or 0)
    model, baseline = _number(part.get("brier")), _number(part.get("baseline_brier"))
    if not 0 <= correct <= n or score_consistency_problems(part):
        return "Exchange counts need checking", "Counts are inconsistent; no accuracy shown."
    calls = f"Right **{correct/n:.1%}** — {correct:,} of {n:,} graded calls" if n >= 20 else \
        f"{n:,} graded calls · too few to judge"
    if model is None or baseline is None:
        return "Exchange baseline comparison unavailable", calls + "\nNo paired error score available."
    state = "ahead of" if model < baseline else "behind" if model > baseline else "level with"
    return f"Baseline (unqualified): {state} the base-rate forecast", (
        calls + f"\nProbability error **{model:.3f}** vs **{baseline:.3f}** base-rate forecast; lower is better.")


def poly_summary(reports):
    record = reports.get("polymarket")
    if not isinstance(record, dict):
        return "Couldn't load this market. Press Refresh."
    count = int(record.get("settled_forward_contracts") or 0)
    model, market = _number(record.get("forward_brier")), _number(record.get("market_baseline_brier"))
    if not count or model is None or market is None:
        return f"{count:,} graded contracts · no odds comparison available."
    state = "ahead of" if model < market else "behind" if model > market else "level with"
    return (f"{state.capitalize()} market odds · {count:,} graded contracts\n"
            f"Probability error **{model:.3f}** vs market **{market:.3f}**.")


def after_fee_line(reports):
    """The live Polymarket model's after-fee money result, or the gap stated.

    The figure comes from polymarket_learning.summary(): per settled call,
    the favoured side bought at the recorded issuance book's depth-average
    ask, payout minus price minus the published-schedule taker fee. Calls
    whose recorded book cannot be verified as the issuance book are not
    priced, so the covered count is stated whenever it is partial.
    """
    record = reports.get("polymarket")
    if not isinstance(record, dict):
        return "After-fee money result: not measured yet"
    covered = int(record.get("after_fee_calls") or 0)
    total = int(record.get("settled_forward_contracts") or 0)
    mean = _number(record.get("after_fee_mean_net_cents"))
    if not covered or mean is None:
        return "After-fee money result: not measured yet"
    scope = (f"over {covered:,} graded calls" if covered >= total
             else f"over {covered:,} of {total:,} graded calls")
    return f"After-fee money result: {mean:+.1f}¢ per call {scope} (last 7 days)"


def main_after_cost_line(reports):
    """The baseline model's after-cost verdict as one permanent line.

    The After-Cost Check button's replacement on the Models home: the
    strict stream-shadow ledger's own status and severe-cost mean, read
    from its report — never inferred from the Brier scoreboard.
    """
    record = reports.get("shadow")
    if not isinstance(record, dict):
        return "After-cost: not measured yet"
    severe = ((record.get("costs") or {}).get("severe") or {}).get("mean_net_bps")
    line = f"After-cost: {record.get('status') or 'NOT_PROVEN'}"
    if isinstance(severe, (int, float)) and math.isfinite(severe):
        line += f" · severe-cost mean {severe:+.1f} bps per trade"
    closed = int(record.get("closed") or 0)
    eligible = int(record.get("eligible_windows") or 0)
    if eligible:
        line += f" · {closed:,}/{eligible:,} windows with quoted exits"
    return line


def xmarket_summary(record, *, horizon):
    if not isinstance(record, dict) or record.get("status") != "recorded":
        return "XMarket lifecycle unavailable; missing data is not zero models. Press Refresh."
    lines = []
    available = []
    for scope in record["scopes"]:
        h, status = scope["horizon_minutes"], scope["status"]
        if scope["usable_imports"]:
            available.append(h)
        text = {"no_qualifying_fit": "no qualifying fit", "fit_unavailable": "fit unavailable",
                "imported_no_shadows": "imported; waiting for first shadow",
                "shadow_stale": "no recent issuance", "shadowing": "shadowing"}[status]
        if scope["issued_24h"]:
            text += f" · {scope['issued_24h']:,} issued / {scope['settled_24h']:,} graded"
        lines.append(f"**{horizon_label(h, 'compact')}** — {text}")
    if horizon not in available and available:
        lines.append("Qualified imports are on **" + "/".join(horizon_label(h, 'compact') for h in available)
                     + "**; this selected timeframe has no usable fit.")
    lines.append("Last 24h. Test-model forecasts change what serves only after promotion checks pass.")
    return "\n".join(lines)


def activity_summary(reports, now):
    cycles = reports.get("cycles")
    if not isinstance(cycles, dict):
        return "Forecast/learning heartbeat unavailable."
    lines = []
    for key, label in (("forecast", "Forecasts"), ("learning", "Learning/review")):
        part = cycles.get(key)
        if not isinstance(part, dict) or part.get("status") != "recorded":
            lines.append(f"{label}: unavailable")
            continue
        try:
            stamp = part["checked_at"]
            stamp = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(stamp)
            age = (now-stamp).total_seconds()
            if stamp.utcoffset() is None or age < 0:
                raise ValueError("invalid heartbeat clock")
            state = "recent" if age <= 600 else "stale"
            if key == "learning" and (not part.get("math_ok") or not part.get("model_review_ok")):
                state = "last cycle failed"
            lines.append(f"{label}: {state} · {int(age//60)} min ago")
        except (ValueError, TypeError, KeyError):
            lines.append(f"{label}: clock unavailable")
    return "\n".join(lines)


def build(coin, horizon, reports, *, section, now, venues=()):
    # Reuse the authoritative section renderers and saved-copy annotations.
    from parlay_bot.discord_app.home import (
        _add_field,
        _best_sections,
        _calibration_sections,
        _contest_text,
        _exchange_score_lines,
        _health_text,
        _scoreboard_text,
        _trials_sections,
        score_consistency_problems,
        workbench_takeaway,
        workbench_text,
    )

    section = LEGACY_SECTIONS.get(section, section)
    section = section if section in SECTIONS else "overview"
    label = ASSET_NAMES.get(coin, coin)
    headline, main = exchange_summary(reports, horizon)
    embed = discord.Embed(title=f"📊 {label} · {horizon_label(horizon, 'adjective')} · {SECTIONS[section]}",
                          color=discord.Color.blurple())
    stale = reports.get("_stale") or {}

    def field(name, value, *sources):
        _add_field(embed, stale, name, value, sources)

    if section == "overview":
        # Product pass PR-2: the Overview leads with the existing Polymarket
        # verdict (the same headline the Full evidence scoreboard computes);
        # the exchange-model line demotes to its field. PR-2b: the Polymarket
        # field carries the model's after-fee money result (after_fee_line),
        # falling back to stating the gap plainly when it is not measured.
        verdict, _scoreboard = _scoreboard_text(coin, horizon, reports, now,
                                                polymarket_only=True)
        embed.description = f"{verdict}\nTest models are evaluated separately."
        field("Exchange model · last 7 days", f"{headline}\n{main}", "exchange")
        field("Polymarket · last 7 days",
              poly_summary(reports) + "\n" + after_fee_line(reports),
              "polymarket")
        board = reports.get("trials")
        if isinstance(board, dict):
            rows = board.get("rows") or []
            ahead = sum(r.status in ("ahead", "PASSED") for r in rows)
            passed = sum(r.passed for r in rows)
            # The comparison the rows' edges actually rest on: market
            # wording only when a gain-bearing row uses the market basis.
            basis = ("the baseline model" if any(
                r.gain is not None and r.gain_basis == "baseline" for r in rows)
                else "the market")
            text = (f"{len(rows)} test models scored · {ahead} ahead of {basis} · {passed} passed.\n"
                    "Open Models for the comparisons and import status.")
            hidden = int(board.get("cut_here") or 0) + int(board.get("stopped_here") or 0)
            if hidden:
                text += (f"\n{hidden} retired or early-stopped design(s) not counted "
                         "here — the stopped record is listed on the Models view.")
        else:
            text = "Test model comparisons unavailable. Open Models to check again."
        field(f"Test models · {horizon_label(horizon, 'compact')}", text, "trials")
        field("Activity", activity_summary(reports, now))
    elif section == "models":
        trials = _trials_sections(reports)
        takeaway = workbench_takeaway(reports.get("workbench")) \
            if "workbench" in reports else ""
        embed.description = f"**{coin} · {horizon_label(horizon, 'compact')} comparisons**\n" \
            + ((takeaway + "\n") if takeaway else "") + trials["leader"]
        # Menu untangle Phase 3: the Models home opens with the main
        # model's own scoreboard header — right%, error vs the base-rate
        # forecast, the one counts chain, and the permanent after-cost
        # line — above the test models it is compared against.
        exchange = reports.get("exchange")
        part = (exchange.get("last_7d", {}).get(horizon)
                if isinstance(exchange, dict) else None)
        main_text = f"{headline}\n{main}"
        if isinstance(part, dict) and not score_consistency_problems(part):
            main_text += (
                f"\nCounts: {int(part.get('issued') or 0):,} issued → "
                f"{int(part.get('settled') or 0):,} settled → "
                f"{int(part.get('scored', part.get('settled') or 0)):,} scored → "
                f"{int(part.get('decided') or 0):,} decided")
        main_text += f"\n{main_after_cost_line(reports)}"
        field("Baseline (unqualified) · last 7 days", main_text, "exchange", "shadow")
        field("XMarket activity · all timeframes", xmarket_summary(reports.get("xmarket"), horizon=horizon),
              "xmarket")
        rows = (reports.get("trials") or {}).get("rows", []) if isinstance(reports.get("trials"), dict) else []
        status = reports.get("xmarket")
        scope = next((s for s in status.get("scopes", []) if s["horizon_minutes"] == horizon), None) \
            if isinstance(status, dict) else None
        if scope and scope["issued_24h"] and not any(r.family == "xmarket_v1" for r in rows):
            field("XMarket comparison pending", "Forecasts are recorded. The hourly comparison "
                  "has not supplied a scored XMarket row for this scope yet.", "xmarket", "trials")
        if trials["table"]:
            field(trials["name"], trials["table"] + trials["missing"], "trials")
            if trials.get("proving"):
                field("🔬 PROVING — not qualified", trials["proving"], "trials")
        if rows:
            # Why each live model has not qualified: the failing legs of
            # its saved promotion gate, so "waiting on days" is never the
            # only visible story when other legs are the real blockers.
            from parlay_bot.discord_app import trial_board as _tb

            gates = _tb.gate_lines(rows)
            if gates:
                field("Promotion gates — still failing", gates, "trials")
        field("Comparison scope", trials["how_to_read"] or "No scored trial comparisons yet.", "trials")
        # The stopped trial record's home is here now (it lived only in
        # Full evidence): rows whose issuance is off or that were cut,
        # which the live table counts but never lists.
        board = reports.get("trials")
        if isinstance(board, dict) and not board.get("unavailable"):
            live_families = {r.family for r in board.get("rows") or []}
            stopped_rows = [r for r in board.get("all_rows") or []
                            if r.family not in live_families]
            if stopped_rows:
                from parlay_bot.discord_app import trial_board

                field("🧪 Stopped trial record",
                      trial_board.table(stopped_rows) + trials["missing"], "trials")
        leaders, lab = _best_sections(reports)
        if leaders:
            field(f"Leaders · {coin}", leaders, "best")
        if lab:
            field("Model Lab", lab, "best")
        if "workbench" in reports:
            # The workbench's full per-candidate detail lives here now
            # (Full evidence is cut): blocked candidates carry their own
            # blocker and progress; overflow points at the Grading page.
            field("Replay workbench",
                  workbench_text(reports.get("workbench"), full=True),
                  "workbench")
    elif section == "accuracy":
        embed.description = f"**{headline}.**\nBaseline (unqualified) only · last 7 days."
        field("Measured performance",
              "\n".join(_exchange_score_lines(coin, horizon, reports)) or main,
              "exchange")
        confidence, conditions = _calibration_sections(reports)
        field("Confidence calibration", confidence, "calibration")
        if conditions:
            field("Market conditions", conditions, "calibration")
    elif section == "contests":
        headline, scores = _scoreboard_text(coin, horizon, reports, now, polymarket_only=True)
        embed.description = headline + "\nMarket-relative contests only · last 7 days."
        field("Against the market's own odds", scores.replace("Its bets", "Practice bets"), "polymarket")
        contest = _contest_text(reports)
        if contest:
            field("Polymarket contest", contest)
        # Kalshi is the second contest: same market-relative rule (the
        # market's own odds are the baseline), its own field. Approval
        # there is per series, so the field points at the per-series
        # gate progress instead of pooling anything.
        kalshi = (reports.get("polymarket") or {}).get("kalshi") or {} \
            if isinstance(reports.get("polymarket"), dict) else {}
        k_model, k_market = _number(kalshi.get("model_brier")), _number(kalshi.get("market_brier"))
        if kalshi.get("contracts") and k_model is not None and k_market is not None:
            state = "ahead of" if k_model < k_market else "behind" if k_model > k_market else "level with"
            field("Kalshi · last 7 days",
                  f"Baseline (unqualified): {state} Kalshi's odds · error {k_model:.3f} vs "
                  f"{k_market:.3f} · {int(kalshi['contracts']):,} contracts\n"
                  "Approval is per series — per-series gate progress is under "
                  "Markets → Kalshi.", "polymarket")
    else:
        embed.description = "Operational activity and baseline evidence are different checks."
        field("Running and baseline checks", _health_text(coin, horizon, reports, now, venues), "benefit")
    if stale:
        embed.description = "⚠️ Sections marked OLD COPY are cached after a failed read.\n" + embed.description
    embed.timestamp = now.astimezone(UTC)
    embed.set_footer(text=f"{RESEARCH_FOOTER} · Snapshot — Refresh checks again")
    return [embed]
