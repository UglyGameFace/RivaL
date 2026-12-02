"""Evaluation-only promotion gate for the PMUS price-target lane.

A parallel gate mirroring ``pmus_gate.py`` -- it writes nothing
anywhere and its verdict has no effect: ``would_promote`` is a
reporting boolean only. This is a NEW US registration adopting the
floor SHAPE and leg structure of N1's frozen registration
(ALIGNMENT section 3); no N1 rows are read, no N1 floor is pooled
or loosened, and the -0.005 paired Brier bar is N1's registered bar
for this method, adopted rather than re-derived softer.

Scopes are separate and never pooled: ``targets_btceth`` (the main
arm) and ``targets_solxrp`` (the thin-chain sub-arm). Over settled
DECISIVE grades only (win/loss; a push is evidence, never a settled
call here):

- floors: >= 150 qualifying calls, >= 60 distinct contracts,
  >= 30 distinct UTC days (call issue days), >= 50 calls in each
  chronological half (halves split at the midpoint instant between
  the first and last settled call's issue time). Below any floor
  the verdict is ``collecting`` and no leg is evaluated.
- superiority: paired Brier leg -- mean ``edge_vs_market`` (=
  -paired delta-Brier against the frozen market price) >= 0.005,
  i.e. delta-Brier <= -0.005.
- log loss: mean paired delta log-loss (model minus market, on the
  Yes probability) < 0. Point estimate only -- the contract-
  clustered bootstrap CI of the N1 registration is NOT computed
  here and the leg is labelled accordingly in the summary.
- calibration: |mean probability for the called direction - win
  rate| <= 0.10.
- after cost: mean ``after_cost_edge`` > 0 in BOTH chronological
  halves; where no decisive grade carries an after-cost value the
  leg reports ``unknown`` -- it never blocks and never passes.
"""
from __future__ import annotations

import math
import threading
from datetime import datetime

from parlay_bot.perpetuals.pmus_target_calls import PmusTargetCalls
from parlay_bot.perpetuals.pmus_target_outcomes import (
    PmusTargetOutcomeSettler,
)
from parlay_bot.perpetuals.pmus_targets import PmusTargetsRecorder

MIN_CALLS = 150
MIN_CONTRACTS = 60
MIN_DAYS = 30
MIN_PER_HALF = 50
MIN_BRIER_EDGE = 0.005
MAX_CALIBRATION_GAP = 0.10
SCOPES = ("targets_btceth", "targets_solxrp")
_EPS = 1e-6


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _log_loss(prob_yes: float, outcome_value: float) -> float:
    p = min(1.0 - _EPS, max(_EPS, prob_yes))
    return -(outcome_value * math.log(p)
             + (1.0 - outcome_value) * math.log(1.0 - p))


class PmusTargetGate:
    """Pure-read evaluation of the PMUS target lane's graded evidence."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._calls = PmusTargetCalls(store)
        self._outcomes = PmusTargetOutcomeSettler(store)
        self._recorder = PmusTargetsRecorder(store)

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            self._recorder.initialize()
            self._outcomes.initialize()
            self._ready = True

    def _rows(self) -> list[dict]:
        """One row per call, joined to its market and (optional) grade."""
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT c.call_id, c.market_key, c.issued_at, "
                "c.issue_day, c.direction, c.probability, "
                "c.probability_yes, c.market_price_at_issue, "
                "m.scope, m.asset, g.outcome, g.outcome_value, "
                "g.edge_vs_market, g.after_cost_edge "
                "FROM rival_pmus_target_calls c "
                "JOIN rival_pmus_target_markets m "
                "ON m.market_key = c.market_key "
                "LEFT JOIN rival_pmus_target_grades g "
                "ON g.call_id = c.call_id ORDER BY c.issued_at, c.call_id")]

    def summary(self) -> dict:
        scopes: dict[str, dict] = {
            scope: {"scope": scope, "issued": 0, "settled": 0,
                    "pushes": 0, "_contracts": set(), "_days": set(),
                    "_rows": []}
            for scope in SCOPES}
        for row in self._rows():
            scope = scopes.setdefault(row["scope"], {
                "scope": row["scope"], "issued": 0, "settled": 0,
                "pushes": 0, "_contracts": set(), "_days": set(),
                "_rows": []})
            scope["issued"] += 1
            if row["outcome"] == "push":
                scope["pushes"] += 1
                continue
            if row["outcome"] not in ("win", "loss"):
                continue
            scope["settled"] += 1
            scope["_contracts"].add(row["market_key"])
            scope["_days"].add(row["issue_day"])
            scope["_rows"].append(row)
        return {"scopes": {key: self._verdict(scope)
                           for key, scope in sorted(scopes.items())}}

    @staticmethod
    def _verdict(scope: dict) -> dict:
        rows = scope["_rows"]
        settled = scope["settled"]
        contracts = len(scope["_contracts"])
        days = len(scope["_days"])
        # Chronological halves: split at the midpoint instant
        # between the first and last settled call's issue time.
        first_half: list[dict] = []
        second_half: list[dict] = []
        if rows:
            stamps = [datetime.fromisoformat(str(r["issued_at"]))
                      for r in rows]
            midpoint = stamps[0] + (stamps[-1] - stamps[0]) / 2
            for row, stamp in zip(rows, stamps, strict=True):
                (first_half if stamp <= midpoint else second_half).append(row)
        edges = [float(r["edge_vs_market"]) for r in rows]
        mean_edge = _mean(edges)
        delta_log_loss = _mean([
            _log_loss(float(r["probability_yes"]), float(r["outcome_value"]))
            - _log_loss(float(r["market_price_at_issue"]),
                        float(r["outcome_value"]))
            for r in rows])
        mean_prob = _mean([float(r["probability"]) for r in rows])
        win_rate = (sum(1 for r in rows if r["outcome"] == "win") / settled
                    if settled else None)
        calibration_gap = (abs(mean_prob - win_rate)
                           if mean_prob is not None and win_rate is not None
                           else None)
        after_rows = [r for r in rows if r["after_cost_edge"] is not None]
        after_status = ("unknown" if not after_rows else
                        "known" if len(after_rows) == settled else "partial")

        def _half_after(half: list[dict]) -> float | None:
            return _mean([float(r["after_cost_edge"]) for r in half
                          if r["after_cost_edge"] is not None])

        after_first = _half_after(first_half)
        after_second = _half_after(second_half)
        floors_met = (settled >= MIN_CALLS and contracts >= MIN_CONTRACTS
                      and days >= MIN_DAYS
                      and len(first_half) >= MIN_PER_HALF
                      and len(second_half) >= MIN_PER_HALF)
        legs = {
            "floors": floors_met,
            "calls_floor": settled >= MIN_CALLS,
            "contracts_floor": contracts >= MIN_CONTRACTS,
            "days_floor": days >= MIN_DAYS,
            "halves_floor": (len(first_half) >= MIN_PER_HALF
                             and len(second_half) >= MIN_PER_HALF),
            "superiority_brier": None, "log_loss": None,
            "calibration": None, "after_cost_both_halves": None,
        }
        verdict = "collecting"
        would_promote = False
        if floors_met:
            legs["superiority_brier"] = (mean_edge is not None
                                         and mean_edge >= MIN_BRIER_EDGE)
            legs["log_loss"] = (delta_log_loss is not None
                                and delta_log_loss < 0)
            legs["calibration"] = (calibration_gap is not None
                                   and calibration_gap
                                   <= MAX_CALIBRATION_GAP)
            if after_status == "unknown":
                legs["after_cost_both_halves"] = "unknown"
            else:
                legs["after_cost_both_halves"] = (
                    after_first is not None and after_first > 0
                    and after_second is not None and after_second > 0)
            evaluable = [legs["superiority_brier"], legs["log_loss"],
                         legs["calibration"]]
            if after_status != "unknown":
                evaluable.append(bool(legs["after_cost_both_halves"]))
            would_promote = all(evaluable)
            verdict = "would_promote" if would_promote else "would_not_promote"
        return {
            "scope": scope["scope"], "issued": scope["issued"],
            "settled": settled, "pushes": scope["pushes"],
            "contracts": contracts, "days": days,
            "first_half_calls": len(first_half),
            "second_half_calls": len(second_half),
            "mean_edge_vs_market": mean_edge,
            "mean_delta_brier": (-mean_edge if mean_edge is not None
                                 else None),
            "mean_delta_log_loss": delta_log_loss,
            "log_loss_note": "point estimate only; no clustered CI",
            "mean_probability": mean_prob, "win_rate": win_rate,
            "calibration_gap": calibration_gap,
            "after_cost_status": after_status,
            "after_cost_first_half": after_first,
            "after_cost_second_half": after_second,
            "legs": legs, "verdict": verdict,
            "would_promote": would_promote,
        }


def render_lines(summary: dict) -> list[str]:
    """Render-ready one-line-per-scope gate status (no promotion effect)."""
    lines = []
    for key, scope in summary.get("scopes", {}).items():
        edge = scope["mean_edge_vs_market"]
        lines.append(
            f"{key}: {scope['verdict']} -- settled "
            f"{scope['settled']}/{MIN_CALLS} calls, "
            f"{scope['contracts']}/{MIN_CONTRACTS} contracts, "
            f"{scope['days']}/{MIN_DAYS} days, halves "
            f"{scope['first_half_calls']}+{scope['second_half_calls']} "
            f"(floor {MIN_PER_HALF} each), edge vs market "
            f"{'n/a' if edge is None else format(edge, '+.4f')}, "
            f"after cost {scope['after_cost_status']} "
            f"(evaluation only; no promotion effect)")
    return lines


__all__ = [
    "MAX_CALIBRATION_GAP",
    "MIN_BRIER_EDGE",
    "MIN_CALLS",
    "MIN_CONTRACTS",
    "MIN_DAYS",
    "MIN_PER_HALF",
    "SCOPES",
    "PmusTargetGate",
    "render_lines",
]
