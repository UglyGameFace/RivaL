"""Models view gate legs: fold() carries each family's best-scope
gate_status onto its row, and gate_lines() names the still-failing
legs (after-cost, calibration, baseline superiority, days x/21) so
"waiting on days" is never the only visible blocker.

Display only: the gate itself, its floors and its verdicts are
computed by the promotion evidence writer and never change here.
"""
from __future__ import annotations

from parlay_bot.discord_app import trial_board

GATES = {"complete evidence": True, "days": False, "targets": True,
         "incumbent superiority": True, "baseline superiority": False,
         "calibration": False, "quotes": True, "valid records": True,
         "after-cost proof": False, "search correction": True}


def _info(**over):
    info = {"targets": 1590, "days": 20, "forward_gain": 0.00893,
            "market_gain": None, "qualified": False, "cost_proof": {},
            "gate_status": dict(GATES)}
    info.update(over)
    return info


def test_fold_carries_best_scope_gate_status():
    small = _info(targets=100, days=3,
                  gate_status={"days": True, "calibration": True})
    rows = trial_board.fold(
        [("okx", "BTC", {"calib_incumbent_v1": _info()}),
         ("bitget", "BTC", {"calib_incumbent_v1": small})], [])
    row = rows[0]
    # The best scope (most targets) supplies the legs, not the small one.
    assert row.gate_status["days"] is False
    assert row.gate_status["after-cost proof"] is False


def test_gate_lines_names_the_failing_legs():
    rows = trial_board.fold([("okx", "BTC", {"calib_incumbent_v1": _info()})], [])
    text = trial_board.gate_lines(rows)
    assert text == ("• Calibrated — still failing: after-cost · calibration "
                    "· beats baseline · days 20/21")


def test_gate_lines_skips_passed_and_legless_rows():
    passed = _info(qualified=True,
                   gate_status={k: True for k in GATES})
    rows = trial_board.fold([("okx", "BTC", {"calib_incumbent_v1": passed})], [])
    assert trial_board.gate_lines(rows) == ""
    bare = _info()
    del bare["gate_status"]
    rows = trial_board.fold([("okx", "BTC", {"calib_incumbent_v1": bare})], [])
    assert rows[0].gate_status == {}
    assert trial_board.gate_lines(rows) == ""


def test_gate_lines_other_checks_when_only_unnamed_legs_fail():
    info = _info(gate_status={"days": True, "targets": False,
                              "after-cost proof": True, "calibration": True,
                              "baseline superiority": True})
    rows = trial_board.fold([("okx", "BTC", {"calib_incumbent_v1": info})], [])
    assert trial_board.gate_lines(rows) == "• Calibrated — still failing: other checks"
