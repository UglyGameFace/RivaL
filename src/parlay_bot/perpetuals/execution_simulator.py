"""Execution simulator: one brain, many wallets (analysis only).

Replays a test's already-recorded calls as dollar trades so a
per-call edge can be read in money: if these calls had been traded
at realistic size with realistic execution, what would the equity
curve, max drawdown, and profit per day have been?

Architecture: ONE BRAIN, MANY WALLETS. The brain is a recorded call
stream (for the first run, the late-window refined core's calls --
the identical stream the registered evaluator grades). Every wallet
consumes the identical calls; wallets differ ONLY in execution:
stake percent, fill latency, exit style, slippage stress. A wallet
takes every call its execution rules can fill; a skipped call is an
execution exclusion (no fill evidence, wallet ruined, balance below
the tradable floor), counted and reported -- never a signal choice.
Wallets are separately funded paper accounts: own starting fund, own
ledger, own equity curve, own ruin state. Results are never pooled
across wallets. Any other test's recorded call stream (N1, EVT, ...)
can be plugged into the same wallets without redesign.

This module places NO orders, touches NO balances (paper or real),
and changes NO test's grading. Pure functions over call dicts; the
CLI in ``tools/simulate_execution.py`` supplies the call stream.

Call dict shape (one brain's recorded calls)::

    {window_key, window_open, window_close, day, asset,
     side ("up"/"down"), label (1 when the window settled Up else 0),
     snapshots: [{source_at, avg_bid, avg_ask, fee_rate}, ...],
     ask_levels / bid_levels (optional): [(price, size), ...]}

Snapshot prices are the recorded executable averages. When a call
carries raw book levels the fill walks them; when it carries only
the recorded averages the run is labelled TOP-OF-BOOK-ONLY -- the
recorded averages are themselves depth-walked over a fixed 10-share
clip by the collector, but no level depth is stored, so a larger
clip's fill at that average is an extrapolation, flagged per trade
(``shares_over_recorded_clip``), never presented as measured depth.

Fill rules (fail-closed, counted, never invented):
- Decision snapshot: the snapshot closest to the decision time
  (window_open + decision_offset) within the evaluator's checkpoint
  tolerance. Missing -> ``missing_decision_snapshot``.
- Latency variant: the fill uses the first snapshot at or after
  decision time + latency (0s = the decision snapshot itself).
  No such snapshot inside the window -> ``no_fill_evidence``.
- Fees: Polymarket taker fee at the fill snapshot's own recorded
  fee_rate (``polymarket_fee``: rate * p * (1 - p) per share).
  Missing rate -> ``fee_unverified``.
- Sell-early exit: the first snapshot at least
  ``SELL_EARLY_MIN_HOLD_SECONDS`` (30s) after the fill and at or
  before window close; proceeds at that snapshot's executable bid
  for the side, less the taker fee on the exit leg. No such
  snapshot -> ``no_exit_evidence`` (the call is skipped for that
  wallet: its exit style cannot be executed on the evidence).
  Spec history: until 2026-12-12 the exit was the LAST snapshot at
  or before 60s before window close. For this brain that rule was
  unsatisfiable by construction -- the decision time is itself 60s
  before close (offset 840s of a 900s window), so every fill lands
  after the exit bound and the candidate set was always empty. The
  30s-minimum-hold / first-snapshot rule keeps the meaning (an
  early exit that cuts exposure well before settlement) while
  making the exit executable on recorded evidence.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.convergence_quotes import select_checkpoint
from parlay_bot.perpetuals.fair_value_evaluation import _observe
from parlay_bot.perpetuals.late_window_core_evaluation import is_core_call
from parlay_bot.perpetuals.polymarket_learning import polymarket_fee

CHECKPOINT_TOLERANCE_SECONDS = 45
# The collector's depth proof clip: recorded avg_bid/avg_ask are
# walked over this many shares (convergence_quotes.CLIP_SHARES).
RECORDED_CLIP_SHARES = 10.0
DEFAULT_START_BALANCE = 50.0
# A percent-staking wallet's balance decays geometrically and never
# reaches zero on losses alone; below this floor it cannot place a
# meaningful trade and is declared ruined (simulation ends for it).
RUIN_FLOOR_USD = 1.00
MIN_STAKE_USD = 0.01
# Sell-early exit: the position is held at least this long after
# the fill before the early exit may execute (see the module
# docstring's spec history for why the bound is anchored on the
# fill, not on window close).
SELL_EARLY_MIN_HOLD_SECONDS = 30

# The default wallet league. Every wallet is funded the same paper
# start (the desk-lane convention: $50.00) and stakes a percent of
# its OWN current balance. Wallets differ only in execution.
WALLET_SPECS: tuple[dict, ...] = (
    {"name": "CONSERVATIVE", "stake_pct": 0.05, "latency_seconds": 0,
     "exit": "hold", "stress": False},
    {"name": "STANDARD", "stake_pct": 0.10, "latency_seconds": 5,
     "exit": "hold", "stress": False},
    {"name": "AGGRESSIVE", "stake_pct": 0.25, "latency_seconds": 5,
     "exit": "sell_early", "stress": False},
    {"name": "STRESS", "stake_pct": 0.10, "latency_seconds": 30,
     "exit": "hold", "stress": True},
)

FLAT_STAKES_USD: tuple[float, ...] = (10.0, 50.0, 250.0)
FLAT_LATENCIES_SECONDS: tuple[int, ...] = (0, 5, 30)


def _as_dt(value) -> datetime:
    if isinstance(value, datetime):
        at = value
    else:
        at = datetime.fromisoformat(str(value))
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC)


def side_ask(snapshot: dict, side: str, *, stress: bool = False) -> float:
    """Executable ask for the called side from a snapshot's averages."""
    avg_ask, avg_bid = float(snapshot["avg_ask"]), float(snapshot["avg_bid"])
    price = avg_ask if side == "up" else 1.0 - avg_bid
    if stress:
        price += (avg_ask - avg_bid) / 2.0
    return min(price, 1.0)


def side_bid(snapshot: dict, side: str) -> float:
    """Executable bid for the called side (what a sale receives)."""
    avg_ask, avg_bid = float(snapshot["avg_ask"]), float(snapshot["avg_bid"])
    return avg_bid if side == "up" else 1.0 - avg_ask


def walk_book(levels: Iterable[tuple[float, float]], shares: float
              ) -> tuple[float | None, float]:
    """Volume-weighted price walking ask levels for ``shares``.

    Levels are (price, size) pairs in any order. Returns (vwap,
    filled_shares); vwap is None when nothing fills. A partial fill
    is filled_shares < shares -- the caller trades the filled part
    only and reports the remainder.
    """
    remaining = float(shares)
    cost = 0.0
    filled = 0.0
    for price, size in sorted(levels):
        if remaining <= 0:
            break
        take = min(float(size), remaining)
        if take <= 0:
            continue
        cost += take * float(price)
        filled += take
        remaining -= take
    if filled <= 0:
        return None, 0.0
    return cost / filled, filled


def _walk_budget(levels: Iterable[tuple[float, float]], budget: float,
                 fee_rate: float) -> tuple[float, float, float]:
    """Spend ``budget`` walking ask levels.

    Returns (shares, price_vwap, spent_including_fees). The unfilled
    remainder is budget - spent_including_fees.
    """
    shares = 0.0
    spent = 0.0
    price_cost = 0.0
    for price, size in sorted(levels):
        price = float(price)
        per_share = price + polymarket_fee(price, fee_rate)
        if per_share <= 0:
            continue
        take = min(float(size), (budget - spent) / per_share)
        if take <= 0:
            break
        shares += take
        spent += take * per_share
        price_cost += take * price
        if take < float(size):
            break
    if shares <= 0:
        return 0.0, 0.0, 0.0
    return shares, price_cost / shares, spent


def max_drawdown(curve: list[float]) -> float:
    """Largest peak-to-trough decline of an equity curve (>= 0)."""
    peak = None
    worst = 0.0
    for value in curve:
        if peak is None or value > peak:
            peak = value
        if peak is not None:
            worst = max(worst, peak - value)
    return worst


def _fill(call: dict, fill_snapshot: dict, stake: float, *,
          stress: bool) -> dict | None:
    """Execute one entry. Returns fill detail or None (unfillable)."""
    side = call["side"]
    fee_rate = fill_snapshot.get("fee_rate")
    if fee_rate is None:
        return None
    fee_rate = float(fee_rate)
    levels = call.get("ask_levels")
    if levels:
        shares, vwap, spent = _walk_budget(levels, stake, fee_rate)
        if shares <= 0:
            return None
        return {
            "shares": shares, "fill_price": vwap, "spent": spent,
            "entry_fees": spent - shares * vwap,
            "unfilled_usd": stake - spent,
            "depth_basis": "walked_book_levels",
            "shares_over_recorded_clip": False,
        }
    price = side_ask(fill_snapshot, side, stress=stress)
    fee = polymarket_fee(price, fee_rate)
    per_share = price + fee
    if per_share <= 0:
        return None
    shares = stake / per_share
    return {
        "shares": shares, "fill_price": price, "spent": stake,
        "entry_fees": shares * fee, "unfilled_usd": 0.0,
        "depth_basis": "top_of_book_only",
        "shares_over_recorded_clip": shares > RECORDED_CLIP_SHARES,
    }


def _settle(call: dict, fill: dict, fill_at: datetime, *,
            exit_style: str) -> dict | None:
    """Exit one filled position. Returns proceeds detail or None."""
    side = call["side"]
    shares = fill["shares"]
    if exit_style == "hold":
        won = (call["label"] == 1) if side == "up" else (call["label"] == 0)
        return {"proceeds": shares * (1.0 if won else 0.0),
                "exit_fees": 0.0, "exit_price": 1.0 if won else 0.0,
                "won": won}
    # sell_early: first snapshot at least SELL_EARLY_MIN_HOLD_SECONDS
    # after the fill, at or before window close. (Spec changed
    # 2026-12-12: the previous bound -- at or before close-60s --
    # sat at/before every possible fill for a decision at offset
    # 840s, so no sell-early trade could ever exist.)
    close = _as_dt(call["window_close"])
    earliest = fill_at + timedelta(seconds=SELL_EARLY_MIN_HOLD_SECONDS)
    candidates = []
    for snap in call["snapshots"]:
        at = _as_dt(snap["source_at"])
        if earliest <= at <= close:
            candidates.append((at, snap))
    if not candidates:
        return None
    _, snap = min(candidates, key=lambda pair: pair[0])
    price = side_bid(snap, side)
    fee_rate = snap.get("fee_rate")
    fee = polymarket_fee(price, float(fee_rate)) if fee_rate is not None else 0.0
    proceeds = shares * max(price - fee, 0.0)
    return {"proceeds": proceeds, "exit_fees": shares * fee,
            "exit_price": price, "won": proceeds > fill["spent"]}


def _run_stream(calls: list[dict], *, stake_for, latency_seconds: int,
                exit_style: str, stress: bool, start_balance: float,
                decision_offset: int, span_days: int,
                ruin_floor: float | None) -> dict:
    """One independent run (one wallet, or one flat-stake cell)."""
    balance = float(start_balance)
    curve = [balance]
    ledger: list[dict] = []
    exclusions: Counter = Counter()
    ruined_at = None
    total_fees = 0.0
    total_slippage = 0.0
    wins = 0
    worst = None
    depth_labels: Counter = Counter()
    for call in calls:
        if ruined_at is not None:
            exclusions["wallet_ruined"] += 1
            continue
        stake = stake_for(balance)
        if stake is None or stake < MIN_STAKE_USD:
            exclusions["insufficient_balance"] += 1
            if ruin_floor is not None:
                ruined_at = {"day": call["day"],
                             "after_trades": len(ledger),
                             "balance": round(balance, 4)}
            continue
        opened = _as_dt(call["window_open"])
        decision_at = opened + timedelta(seconds=decision_offset)
        decision_snap = select_checkpoint(
            call["snapshots"], window_open=opened,
            offset_seconds=decision_offset,
            tolerance_seconds=CHECKPOINT_TOLERANCE_SECONDS)
        if decision_snap is None:
            exclusions["missing_decision_snapshot"] += 1
            continue
        baseline_price = side_ask(decision_snap, call["side"])
        if latency_seconds <= 0:
            fill_snap = decision_snap
            fill_at = _as_dt(fill_snap["source_at"])
        else:
            fill_snap = None
            fill_at = None
            target = decision_at + timedelta(seconds=latency_seconds)
            close = _as_dt(call["window_close"])
            for snap in sorted(call["snapshots"],
                               key=lambda s: _as_dt(s["source_at"])):
                at = _as_dt(snap["source_at"])
                if target <= at <= close:
                    fill_snap, fill_at = snap, at
                    break
            if fill_snap is None:
                exclusions["no_fill_evidence"] += 1
                continue
        if fill_snap.get("fee_rate") is None:
            exclusions["fee_unverified"] += 1
            continue
        fill = _fill(call, fill_snap, stake, stress=stress)
        if fill is None:
            exclusions["unfillable"] += 1
            continue
        settled = _settle(call, fill, fill_at, exit_style=exit_style)
        if settled is None:
            exclusions["no_exit_evidence"] += 1
            continue
        net = settled["proceeds"] - fill["spent"]
        balance += net
        if balance < 0:
            balance = 0.0
        curve.append(balance)
        total_fees += fill["entry_fees"] + settled["exit_fees"]
        slippage = (fill["fill_price"] - baseline_price) * fill["shares"]
        total_slippage += slippage
        if net > 0:
            wins += 1
        worst = net if worst is None else min(worst, net)
        depth_labels[fill["depth_basis"]] += 1
        ledger.append({
            "window_key": call["window_key"], "day": call["day"],
            "asset": call.get("asset"), "side": call["side"],
            "stake_usd": round(fill["spent"], 4),
            "shares": round(fill["shares"], 4),
            "fill_price": round(fill["fill_price"], 6),
            "baseline_price": round(baseline_price, 6),
            "slippage_usd": round(slippage, 4),
            "fees_usd": round(fill["entry_fees"] + settled["exit_fees"], 4),
            "exit": exit_style, "exit_price": round(settled["exit_price"], 6),
            "proceeds_usd": round(settled["proceeds"], 4),
            "net_usd": round(net, 4), "balance_after": round(balance, 4),
            "depth_basis": fill["depth_basis"],
            "shares_over_recorded_clip": fill["shares_over_recorded_clip"],
            "unfilled_usd": round(fill["unfilled_usd"], 4),
        })
        if ruin_floor is not None and balance < ruin_floor:
            ruined_at = {"day": call["day"], "after_trades": len(ledger),
                         "balance": round(balance, 4)}
    trades = len(ledger)
    net_profit = balance - float(start_balance)
    return {
        "start_balance": round(float(start_balance), 4),
        "final_balance": round(balance, 4),
        "net_profit": round(net_profit, 4),
        "profit_per_day": (round(net_profit / span_days, 4)
                           if span_days > 0 else None),
        "trades": trades,
        "win_rate": (round(wins / trades, 4) if trades else None),
        "max_drawdown_usd": round(max_drawdown(curve), 4),
        "worst_trade_usd": (round(worst, 4) if worst is not None else None),
        "total_fees_usd": round(total_fees, 4),
        "total_slippage_usd": round(total_slippage, 4),
        "ruined": ruined_at is not None,
        "ruined_at": ruined_at,
        "exclusions": dict(exclusions),
        "depth_basis": dict(depth_labels),
        "equity_curve": [round(v, 4) for v in curve],
        "ledger": ledger,
    }


def simulate_wallet(calls: list[dict], spec: dict, *,
                    start_balance: float = DEFAULT_START_BALANCE,
                    decision_offset: int = 840,
                    span_days: int = 1) -> dict:
    """Replay the call stream through one percent-staking wallet."""
    pct = float(spec["stake_pct"])
    result = _run_stream(
        calls, stake_for=lambda bal: bal * pct,
        latency_seconds=int(spec["latency_seconds"]),
        exit_style=str(spec["exit"]), stress=bool(spec["stress"]),
        start_balance=start_balance, decision_offset=decision_offset,
        span_days=span_days, ruin_floor=RUIN_FLOOR_USD)
    result["wallet"] = spec["name"]
    result["stake_pct"] = pct
    result["latency_seconds"] = int(spec["latency_seconds"])
    result["exit"] = str(spec["exit"])
    result["stress"] = bool(spec["stress"])
    return result


def simulate_flat(calls: list[dict], *, stake_usd: float,
                  latency_seconds: int = 0, exit_style: str = "hold",
                  stress: bool = False, decision_offset: int = 840,
                  span_days: int = 1) -> dict:
    """Replay the stream at one flat stake (equity starts at $0)."""
    result = _run_stream(
        calls, stake_for=lambda bal: float(stake_usd),
        latency_seconds=latency_seconds, exit_style=exit_style,
        stress=stress, start_balance=0.0,
        decision_offset=decision_offset, span_days=span_days,
        ruin_floor=None)
    result["stake_usd"] = float(stake_usd)
    result["latency_seconds"] = latency_seconds
    result["exit"] = exit_style
    result["stress"] = stress
    # Flat cells report net profit as the headline, not a balance.
    result["final_balance"] = result["net_profit"]
    return result


def simulate_call_set(calls: list[dict], *, set_name: str,
                      decision_offset: int = 840,
                      start_balance: float = DEFAULT_START_BALANCE,
                      wallet_specs: Iterable[dict] = WALLET_SPECS) -> dict:
    """All wallets + the flat-stake table over one labelled call set."""
    days = sorted({c["day"] for c in calls})
    span_days = 0
    if days:
        first = datetime.fromisoformat(days[0]).date()
        last = datetime.fromisoformat(days[-1]).date()
        span_days = (last - first).days + 1
    wallets = {}
    for spec in wallet_specs:
        wallets[spec["name"]] = simulate_wallet(
            calls, spec, start_balance=start_balance,
            decision_offset=decision_offset, span_days=span_days)
    flat = []
    for stake in FLAT_STAKES_USD:
        for latency in FLAT_LATENCIES_SECONDS:
            flat.append(simulate_flat(
                calls, stake_usd=stake, latency_seconds=latency,
                decision_offset=decision_offset, span_days=span_days))
    return {
        "set": set_name,
        "calls": len(calls),
        "distinct_days": len(days),
        "span_days": span_days,
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
        "wallets": wallets,
        "flat_stakes": flat,
    }


def build_sim_calls(windows: Iterable[dict], *, epoch: datetime | None,
                    mode: str, decision_offset: int = 840
                    ) -> tuple[list[dict], dict]:
    """Core calls of one labelled set from loaded windows (pure).

    ``mode`` is "post" (decision time at/after ``epoch``) or "pre"
    (decision time before ``epoch``). The two sets are built and
    reported separately -- never blended. The brain is the parent
    evaluator's own observation builder plus the registered core
    filter, identical to what the frozen test grades; this function
    only attaches the window's recorded snapshots (from
    decision_offset - 240s to close) so the execution variants have
    their evidence.
    """
    from parlay_bot.perpetuals.late_window_evaluation import VENUE

    exclusions: Counter = Counter()
    calls: list[dict] = []
    offset = timedelta(seconds=decision_offset)
    for window in windows:
        if window.get("venue") != VENUE:
            continue
        opened = _as_dt(window["window_open"])
        decision_at = opened + offset
        if mode == "post" and decision_at < epoch:
            exclusions["pre_epoch"] += 1
            continue
        if mode == "pre" and decision_at >= epoch:
            exclusions["post_epoch"] += 1
            continue
        if window.get("settlement") is None:
            exclusions["settlement_unavailable"] += 1
            continue
        if window.get("strike") is None:
            exclusions["strike_unavailable"] += 1
            continue
        obs = _observe(window, decision_offset,
                       observation_exclusions=exclusions)
        if obs is None or obs.get("call_side") is None:
            continue
        if not is_core_call(obs):
            exclusions["not_core"] += 1
            continue
        close = _as_dt(window["window_close"])
        snaps = []
        for snap in window["snapshots"]:
            at = _as_dt(snap["source_at"])
            if opened + offset - timedelta(seconds=240) <= at <= close:
                snaps.append({
                    "source_at": at.isoformat(),
                    "avg_bid": snap.get("avg_bid"),
                    "avg_ask": snap.get("avg_ask"),
                    "fee_rate": snap.get("fee_rate"),
                })
        snaps.sort(key=lambda s: s["source_at"])
        calls.append({
            "window_key": window["contract_id"],
            "window_open": opened.isoformat(),
            "window_close": close.isoformat(),
            "day": opened.date().isoformat(),
            "asset": window["asset"],
            "side": obs["call_side"],
            "label": int(window["settlement"]),
            "snapshots": snaps,
        })
    calls.sort(key=lambda c: (c["window_open"], c["window_key"]))
    return calls, dict(exclusions)
