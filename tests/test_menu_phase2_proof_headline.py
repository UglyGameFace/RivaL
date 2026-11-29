"""Phase 2 / B7: the proof-card headline must speak for the scope the
reader is looking at, not always the 5-minute evaluation.

Before the fix, proof_card headlined evaluations[0]; evaluations are
sorted ascending by horizon, so the headline was structurally the 5m
scope's verdict and a 60m model's "missing" list could be its 5m
scope's. The headline now follows an explicit horizon when the screen
has one, and otherwise speaks for the valid evaluation furthest along
the gate, naming that scope when several exist.
"""
from __future__ import annotations

from parlay_bot.discord_app.answer_cards import proof_card


def _candidate(*, name="xmarket_v1", targets=0, days=0, missing=("outcomes",)):
    checks = {
        "future_outcomes": "outcomes" not in missing,
        "beats_baselines": "baselines" not in missing,
        "quote_coverage": "quotes" not in missing,
        "after_cost_paper": "cost" not in missing,
        "valid_records": "records" not in missing,
    }
    return {
        "name": name, "valid": True, "targets": targets, "days": days,
        "checks": checks, "quote_coverage": 0.5, "closed_quotes": 10,
        "eligible_quotes": 20,
    }


def _evaluation(horizon, *, targets, days, missing=("outcomes",)):
    return {
        "horizon": horizon, "venue": "hyperliquid", "contract": "BTC",
        "fresh": True, "candidate": _candidate(
            targets=targets, days=days, missing=missing),
        "reason": "Still missing", "paper_qualified": False,
    }


def _proof(evaluations):
    return {"status": "recorded", "evaluations": evaluations, "reason": "x"}


def test_headline_speaks_for_the_furthest_along_scope_not_5m():
    proof = _proof([
        _evaluation(5, targets=12, days=3, missing=("outcomes",)),
        _evaluation(60, targets=140, days=20, missing=("cost",)),
    ])
    value = proof_card(proof, raw_text="raw").field_value()
    assert "still missing: cost." in value
    assert "Day 20 (21 required) — 140 targets so far." in value
    assert "Headline check: the 60-minute scope (furthest along)" in value


def test_explicit_horizon_wins_over_progress():
    proof = _proof([
        _evaluation(5, targets=12, days=3, missing=("outcomes",)),
        _evaluation(60, targets=140, days=20, missing=("cost",)),
    ])
    value = proof_card(proof, raw_text="raw", horizon=5).field_value()
    assert "still missing: outcomes." in value
    assert "Day 3 (21 required) — 12 targets so far." in value


def test_single_scope_headline_needs_no_scope_label():
    proof = _proof([_evaluation(5, targets=12, days=3)])
    value = proof_card(proof, raw_text="raw").field_value()
    assert "Headline check" not in value


def test_invalid_evaluation_never_headlines_over_a_valid_one():
    invalid = _evaluation(5, targets=0, days=0)
    invalid["candidate"]["valid"] = False
    proof = _proof([invalid, _evaluation(60, targets=30, days=4)])
    value = proof_card(proof, raw_text="raw").field_value()
    assert value.split("\n")[0].startswith("Not yet")
    assert "Day 4 (21 required) — 30 targets so far." in value
