"""Execution simulator CLI: one brain, many wallets (read-only).

Replays the late-window refined core's recorded calls as dollar
trades through separately funded paper wallets (see
``parlay_bot.perpetuals.execution_simulator``). Places no orders,
touches no balances, and changes no test's grading. The
pre-registration probe set and the post-epoch accrual set are
simulated and reported separately -- never blended, and neither is
a verdict about the frozen test.

Usage (on the host, from the deployed source tree):
    python tools/simulate_execution.py [--output sim.json]
                                       [--report report.md]
                                       [--start-balance 50]
    python tools/simulate_execution.py --input-json calls.json ...

With ``--input-json`` the call stream comes from a JSON export of
``build_sim_calls`` output ({"sets": {"post": [...], "pre": [...]},
"build_exclusions": {...}}) instead of the store -- the same engine
runs either way.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parlay_bot.perpetuals.execution_simulator import (
    DEFAULT_START_BALANCE,
    build_sim_calls,
    simulate_call_set,
)
from parlay_bot.perpetuals.late_window_core_evaluation import (
    REGISTRATION_EPOCH,
)

MARKER = "RIVAL_EXECUTION_SIMULATION="

SET_LABELS = {
    "post": "post-epoch accrual set (decision at/after the "
            "2026-12-09T06:00:00Z registration epoch)",
    "pre": "pre-registration probe set (development only -- NOT "
           "evidence about the frozen test)",
}


def _money(value) -> str:
    if value is None:
        return "n/a"
    return f"${value:,.2f}"


def render_report(report: dict) -> str:
    lines = [
        "# Execution simulator — late-window refined core",
        "",
        ("**One brain, many wallets.** The brain is the late-window "
        "refined core's recorded call stream; every wallet below "
        "consumes the identical calls and differs only in execution "
        "(stake %, latency, exit style, slippage stress). Each wallet "
        "is its own paper account — own $50.00 start (configurable), "
        "own ledger, own ruin state — and results are never pooled "
        "across wallets."),
        "",
        ("These are simulated replays of recorded calls. Not live "
        "trading, no orders were placed, no balances were touched, "
        "and nothing here is a qualification verdict on the frozen "
        "test. Fill prices are the recorded executable averages "
        "(themselves depth-walked over a 10-share clip); no level "
        "depth is stored, so runs are labelled TOP-OF-BOOK-ONLY and "
        "fills larger than 10 shares extrapolate that average."),
        "",
    ]
    for set_key in ("post", "pre"):
        block = report["sets"].get(set_key)
        if block is None:
            continue
        lines += [
            f"## Call set: {SET_LABELS[set_key]}",
            "",
            (f"{block['calls']} core calls over {block['distinct_days']} "
            f"distinct days ({block['first_day']} to {block['last_day']})."),
            "",
            "### Wallet league table",
            "",
            ("| Wallet | Stake | Latency | Exit | Final | Net | $/day | "
            "Win rate | Trades | Max DD | Fees | Slippage | State |"),
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for name, w in block["wallets"].items():
            state = ("RUINED " + w["ruined_at"]["day"]
                     + " after " + str(w["ruined_at"]["after_trades"])
                     + " trades" if w["ruined"] else "alive")
            wr = ("%.1f%%" % (w["win_rate"] * 100)
                  if w["win_rate"] is not None else "n/a")
            lines.append(
                f"| {name} | {w['stake_pct']:.0%} | "
                f"{w['latency_seconds']}s | {w['exit']} | "
                f"{_money(w['final_balance'])} | {_money(w['net_profit'])} | "
                f"{_money(w['profit_per_day'])} | {wr} | "
                f"{w['trades']} | {_money(w['max_drawdown_usd'])} | "
                f"{_money(w['total_fees_usd'])} | "
                f"{_money(w['total_slippage_usd'])} | {state} |")
        lines += [
            "",
            ("### Flat-stake table (secondary; equity starts at $0, "
            "hold to settlement)"),
            "",
            ("| Stake | Latency | Net profit | $/day | Trades | "
            "Win rate | Max DD | Fees | Slippage |"),
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for cell in block["flat_stakes"]:
            wr = ("%.1f%%" % (cell["win_rate"] * 100)
                  if cell["win_rate"] is not None else "n/a")
            lines.append(
                f"| {_money(cell['stake_usd'])} | "
                f"{cell['latency_seconds']}s | {_money(cell['net_profit'])} | "
                f"{_money(cell['profit_per_day'])} | {cell['trades']} | "
                f"{wr} | {_money(cell['max_drawdown_usd'])} | "
                f"{_money(cell['total_fees_usd'])} | "
                f"{_money(cell['total_slippage_usd'])} |")
        lines += ["", "### Execution exclusions (per wallet)", ""]
        for name, w in block["wallets"].items():
            lines.append(f"- {name}: {w['exclusions'] or 'none'}")
        lines.append("")
    lines += [
        "## What the recording could not support",
        "",
        report["recording_gaps"],
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only execution simulation over recorded calls")
    parser.add_argument("--output", type=Path, default=None,
                        help="Write the full JSON (incl. ledgers) here")
    parser.add_argument("--report", type=Path, default=None,
                        help="Write the human-readable report here")
    parser.add_argument("--input-json", type=Path, default=None,
                        help="Read an exported call stream instead of "
                             "the store")
    parser.add_argument("--start-balance", type=float,
                        default=DEFAULT_START_BALANCE,
                        help="Per-wallet paper starting fund (default 50)")
    args = parser.parse_args(argv)

    build_exclusions: dict = {}
    if args.input_json is not None:
        payload = json.loads(args.input_json.read_text())
        sets = payload["sets"]
        build_exclusions = payload.get("build_exclusions", {})
    else:
        from parlay_bot.config import Settings
        from parlay_bot.perpetuals.fair_value_evaluation import load_windows
        from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore

        settings = Settings()
        if settings.rival_storage_backend == "postgres":
            if settings.rival_database_url is None:
                print(json.dumps({
                    "status": "UNVERIFIED",
                    "reason": "host database not configured"}))
                return 2
            store = PostgresHotStore(
                settings.rival_database_url.get_secret_value())
        else:
            store = SQLiteHotStore(settings.rival_db_path)
        windows = load_windows(store)
        # Tail book recording (2026-12-11) lives in its own table so
        # the frozen graders' checkpoint selection is untouched; this
        # analysis CLI is its only reader and unions it in here.
        from parlay_bot.perpetuals.book_tail import attach_tail_windows

        tail_stats = attach_tail_windows(store, windows)
        sets = {}
        for mode in ("post", "pre"):
            calls, exclusions = build_sim_calls(
                windows, epoch=REGISTRATION_EPOCH, mode=mode)
            sets[mode] = calls
            build_exclusions[mode] = exclusions

    report = {
        "schema": "rival-execution-simulation-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "read_only": True,
        "real_money_orders": 0,
        "architecture": "one brain, many wallets",
        "brain": "late-window-refined-core",
        "wallet_start_balance": args.start_balance,
        "build_exclusions": build_exclusions,
        "tail_attach": tail_stats if args.input_json is None else None,
        "recording_gaps": (
            "Stored snapshots carry executable bid/ask averages "
            "walked over a fixed 10-share clip; no level-by-level "
            "book depth is recorded, so fills are labelled "
            "TOP-OF-BOOK-ONLY and clips over 10 shares extrapolate "
            "the recorded average. MEASURED on the 2026-12-11 run: "
            "the convergence collector's snapshots stop at a median "
            "of ~+805s into the 900s window (max +813s) -- in 111 of "
            "111 core-call windows the decision snapshot is the LAST "
            "snapshot recorded, so there is zero post-decision book "
            "evidence. Every latency variant (5s/30s) and the "
            "sell-early exit are therefore unmeasurable on the "
            "current recording: those wallets exclude every call "
            "(counted, never filled at an invented price). Only the "
            "0s-latency hold execution the registered evaluator "
            "itself grades can be replayed in dollars today. "
            "Extending book recording past the decision checkpoint "
            "to window close is the single recording change that "
            "unlocks the latency, stress, and sell-early wallets."),
        "sets": {},
    }
    for mode in ("post", "pre"):
        calls = sets.get(mode) or []
        if calls:
            report["sets"][mode] = simulate_call_set(
                calls, set_name=mode, start_balance=args.start_balance)
    if args.output is not None:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True))
    if args.report is not None:
        args.report.write_text(render_report(report))
    summary = {mode: {name: {"final": w["final_balance"],
                             "net": w["net_profit"],
                             "trades": w["trades"],
                             "ruined": w["ruined"]}
                      for name, w in block["wallets"].items()}
               for mode, block in report["sets"].items()}
    print(MARKER + json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
