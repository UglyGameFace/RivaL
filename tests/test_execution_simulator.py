"""Unit proofs for the execution simulator (one brain, many wallets).

The engine is pure: synthetic recorded calls in, per-wallet paper
ledgers out. These tests pin the book-walking math, the fee math,
bankroll ruin, the fail-closed latency / sell-early exclusion
counting (never a fill at an invented price), drawdown computation,
and wallet independence (results are never pooled; one wallet's
ruin stops only that wallet).
"""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.execution_simulator import (
    WALLET_SPECS,
    max_drawdown,
    simulate_flat,
    simulate_wallet,
    walk_book,
)

OPEN = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
FEE_RATE = 0.072


def _snap(offset, bid, ask, fee_rate=FEE_RATE):
    return {"source_at": (OPEN + timedelta(seconds=offset)).isoformat(),
            "avg_bid": bid, "avg_ask": ask, "fee_rate": fee_rate}


def _call(*, side="up", label=1, snapshots=None, key="w1"):
    return {
        "window_key": key, "window_open": OPEN.isoformat(),
        "window_close": (OPEN + timedelta(seconds=900)).isoformat(),
        "day": "2026-12-01", "asset": "BTC", "side": side,
        "label": label,
        "snapshots": snapshots if snapshots is not None else [
            _snap(840, 0.78, 0.80)],
    }


def _spec(name):
    return next(s for s in WALLET_SPECS if s["name"] == name)


def test_walk_book_vwap_and_partial_fill():
    levels = [(0.60, 10.0), (0.50, 10.0)]  # unordered on purpose
    vwap, filled = walk_book(levels, 15.0)
    assert filled == 15.0
    assert abs(vwap - (10 * 0.50 + 5 * 0.60) / 15) < 1e-12
    vwap, filled = walk_book(levels, 25.0)
    assert filled == 20.0  # partial: the book runs out
    assert abs(vwap - 0.55) < 1e-12
    assert walk_book([], 5.0) == (None, 0.0)


def test_max_drawdown():
    assert max_drawdown([50.0, 60.0, 45.0, 55.0, 30.0]) == 30.0
    assert max_drawdown([50.0, 51.0, 52.0]) == 0.0
    assert max_drawdown([]) == 0.0


def test_hold_to_settlement_win_and_fee_math():
    # Up call, settles Up. CONSERVATIVE: 5% of $50 = $2.50 stake at
    # ask 0.80, fee 0.072 * 0.8 * 0.2 per share.
    result = simulate_wallet([_call()], _spec("CONSERVATIVE"),
                             start_balance=50.0, span_days=1)
    fee = 0.072 * 0.80 * 0.20
    shares = 2.50 / (0.80 + fee)
    assert result["trades"] == 1
    assert abs(result["final_balance"] - (50.0 - 2.50 + shares)) < 1e-3
    assert abs(result["total_fees_usd"] - shares * fee) < 1e-3
    assert result["win_rate"] == 1.0
    assert result["ruined"] is False
    trade = result["ledger"][0]
    assert trade["depth_basis"] == "top_of_book_only"
    # A $2.50 stake buys ~3 shares: inside the recorded 10-share clip.
    assert trade["shares_over_recorded_clip"] is False


def test_losing_call_costs_the_stake():
    result = simulate_wallet([_call(label=0)], _spec("CONSERVATIVE"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 1
    assert abs(result["final_balance"] - 47.50) < 1e-9
    assert result["worst_trade_usd"] == -2.50


def test_latency_variant_excludes_without_fill_evidence():
    # Only the decision snapshot exists: the 5s-latency STANDARD
    # wallet must exclude the call, never fill at the stale price.
    calls = [_call()]
    standard = simulate_wallet(calls, _spec("STANDARD"),
                               start_balance=50.0, span_days=1)
    assert standard["trades"] == 0
    assert standard["exclusions"] == {"no_fill_evidence": 1}
    conservative = simulate_wallet(calls, _spec("CONSERVATIVE"),
                                   start_balance=50.0, span_days=1)
    assert conservative["trades"] == 1


def test_latency_fill_uses_later_snapshot_price():
    snaps = [_snap(840, 0.78, 0.80), _snap(846, 0.88, 0.90)]
    result = simulate_wallet([_call(snapshots=snaps)], _spec("STANDARD"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 1
    trade = result["ledger"][0]
    assert trade["fill_price"] == 0.90
    # Slippage vs the decision-ask baseline is reported, not hidden.
    assert trade["slippage_usd"] > 0


def test_sell_early_exclusion_and_success():
    # No snapshot at least 30s after the fill: excluded (the exit
    # style cannot be executed on the evidence, never invented).
    snaps = [_snap(840, 0.78, 0.80)]
    result = simulate_flat([_call(snapshots=snaps)], stake_usd=10.0,
                           latency_seconds=0, exit_style="sell_early",
                           span_days=1)
    assert result["trades"] == 0
    assert result["exclusions"] == {"no_exit_evidence": 1}
    # Success path on an earlier-deciding brain (decision_offset
    # 600): fill at the 600s snapshot, exit at the first snapshot at
    # least 30s later -- the 700s bid.
    snaps = [_snap(600, 0.78, 0.80), _snap(700, 0.85, 0.87)]
    result = simulate_flat([_call(snapshots=snaps)], stake_usd=10.0,
                           latency_seconds=0, exit_style="sell_early",
                           decision_offset=600, span_days=1)
    assert result["trades"] == 1
    trade = result["ledger"][0]
    assert trade["exit_price"] == 0.85
    assert trade["net_usd"] > 0  # sold at 0.85 after buying at 0.80


def test_sell_early_late_window_decision_now_trades():
    # The case that was empty BY CONSTRUCTION under the pre-2026-12-12
    # spec: the late-window brain decides at offset 840s (close-60s)
    # and the AGGRESSIVE wallet fills 5s later, so every fill landed
    # after the old exit bound (close-60s) and no sell-early trade
    # could ever exist. Under the current spec (first snapshot at
    # least 30s after the fill, no later than close) it trades.
    snaps = [
        _snap(840, 0.78, 0.80),   # decision snapshot
        _snap(846, 0.82, 0.84),   # fill: first snapshot >= decision+5s
        _snap(860, 0.98, 0.99),   # 14s after the fill: too early, skip
        _snap(876, 0.88, 0.90),   # exactly 30s after the fill: EXIT
        _snap(890, 0.40, 0.42),   # later and worse: must NOT be picked
    ]
    result = simulate_wallet([_call(snapshots=snaps)], _spec("AGGRESSIVE"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 1
    assert result["exclusions"] == {}
    trade = result["ledger"][0]
    assert trade["fill_price"] == 0.84
    assert trade["exit_price"] == 0.88  # bid of the 876s snapshot
    assert trade["net_usd"] > 0  # sold at 0.88 after buying at 0.84


def test_sell_early_minimum_hold_and_close_bound():
    # Only a too-early snapshot (14s after the fill) exists: excluded.
    snaps = [_snap(840, 0.78, 0.80), _snap(846, 0.82, 0.84),
             _snap(860, 0.98, 0.99)]
    result = simulate_wallet([_call(snapshots=snaps)], _spec("AGGRESSIVE"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 0
    assert result["exclusions"] == {"no_exit_evidence": 1}
    # An exit exactly at window close is allowed (at or before close).
    snaps = [_snap(840, 0.78, 0.80), _snap(846, 0.82, 0.84),
             _snap(900, 0.88, 0.90)]
    result = simulate_wallet([_call(snapshots=snaps)], _spec("AGGRESSIVE"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 1
    assert result["ledger"][0]["exit_price"] == 0.88


def test_bankroll_ruin_stops_only_the_ruined_wallet():
    # 40 straight losers. A 25%-staking hold wallet's balance decays
    # 0.75^n and crosses the $1 floor; CONSERVATIVE at 5% survives.
    calls = [_call(label=0, key=f"w{i}") for i in range(40)]
    heavy = {"name": "HEAVY", "stake_pct": 0.25, "latency_seconds": 0,
             "exit": "hold", "stress": False}
    ruined = simulate_wallet(calls, heavy, start_balance=50.0, span_days=1)
    assert ruined["ruined"] is True
    assert ruined["ruined_at"]["after_trades"] == ruined["trades"]
    assert ruined["exclusions"].get("wallet_ruined", 0) > 0
    assert ruined["trades"] + ruined["exclusions"]["wallet_ruined"] == 40
    conservative = simulate_wallet(calls, _spec("CONSERVATIVE"),
                                   start_balance=50.0, span_days=1)
    assert conservative["ruined"] is False
    assert conservative["trades"] == 40
    # Wallets never share money: balances are independent.
    assert conservative["final_balance"] > ruined["final_balance"]


def test_stress_wallet_pays_ask_plus_half_spread():
    calls = [_call(snapshots=[_snap(840, 0.78, 0.80),
                              _snap(871, 0.78, 0.80)])]
    result = simulate_wallet(calls, _spec("STRESS"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 1
    trade = result["ledger"][0]
    assert abs(trade["fill_price"] - 0.81) < 1e-9  # 0.80 + (0.80-0.78)/2
    assert trade["slippage_usd"] > 0


def test_missing_fee_rate_is_fail_closed():
    snap = _snap(840, 0.78, 0.80, fee_rate=None)
    result = simulate_wallet([_call(snapshots=[snap])],
                             _spec("CONSERVATIVE"),
                             start_balance=50.0, span_days=1)
    assert result["trades"] == 0
    assert result["exclusions"] == {"fee_unverified": 1}


def test_flat_stake_table_reports_net_profit():
    result = simulate_flat([_call()], stake_usd=50.0, span_days=2)
    fee = 0.072 * 0.80 * 0.20
    shares = 50.0 / (0.80 + fee)
    assert abs(result["net_profit"] - (shares - 50.0)) < 1e-3
    assert abs(result["profit_per_day"] - (shares - 50.0) / 2) < 1e-3
    # A $50 stake buys ~61 shares: beyond the recorded 10-share clip,
    # flagged as an extrapolation of the recorded average.
    assert result["ledger"][0]["shares_over_recorded_clip"] is True
