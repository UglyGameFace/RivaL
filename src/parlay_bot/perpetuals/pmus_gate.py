"""Evaluation-only promotion gate for the PMUS lane (Slice 2).

A parallel gate mirroring ``stock_gate.py`` -- it writes nothing
anywhere and its verdict has no effect: ``would_promote`` is a
reporting boolean only. No promotion table is touched, no model is
promoted, nothing downstream reads this module.

Floors and legs, per family scope -- crypto_updown is evaluated PER
COIN (BTC/ETH/SOL/XRP are separate scopes), oil_updown and gas_updown
are one scope each -- over settled DECISIVE grades only (win/loss; a
push is recorded evidence but never counts as a settled call here):

- floors: >= 150 settled decisive calls and >= 21 distinct days (the
  market window-end date, UTC). Below either floor the verdict is
  ``collecting`` and no leg is evaluated.
- coverage: decisive graded calls / issued calls in scope >= 0.80.
- superiority: mean ``edge_vs_market`` (Brier vs the market price
  frozen at issuance) > 0.
- after cost: mean ``after_cost_edge`` > 0 where fees are known;
  where no decisive grade carries an after-cost value the leg reports
  ``unknown`` -- it never blocks and never passes.
- calibration: |mean probability for the called direction - win
  rate| <= 0.10.
"""
from __future__ import annotations

import threading
from datetime import datetime

from parlay_bot.perpetuals.pmus_calls import PmusCalls
from parlay_bot.perpetuals.pmus_outcomes import PmusOutcomeSettler
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder

MIN_SETTLED = 150
MIN_DAYS = 21
MIN_COVERAGE = 0.80
MAX_CALIBRATION_GAP = 0.10


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def scope_key(family: str, asset: str) -> str:
    """Crypto is gated per coin; oil and gas are one scope each."""
    return f"crypto_updown:{asset}" if family == "crypto_updown" else family


class PmusGate:
    """Pure-read evaluation of the PMUS lane's graded evidence."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._calls = PmusCalls(store)
        self._outcomes = PmusOutcomeSettler(store)
        self._recorder = PmusUpDownRecorder(store)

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
                "SELECT c.call_id, c.direction, c.probability, "
                "m.family, m.asset, m.window_end, "
                "g.outcome, g.edge_vs_market, g.after_cost_edge "
                "FROM rival_pmus_calls c "
                "JOIN rival_pmus_markets m ON m.market_key = c.market_key "
                "LEFT JOIN rival_pmus_grades g ON g.call_id = c.call_id "
                "ORDER BY c.call_id")]

    def summary(self) -> dict:
        scopes: dict[str, dict] = {}
        for row in self._rows():
            key = scope_key(row["family"], row["asset"])
            scope = scopes.setdefault(key, {
                "scope": key, "family": row["family"],
                "asset": row["asset"] if row["family"] == "crypto_updown"
                else None,
                "issued": 0, "_days": set(), "_edges": [], "_after": [],
                "_probs": [], "_wins": 0, "settled": 0, "pushes": 0})
            scope["issued"] += 1
            if row["outcome"] == "push":
                scope["pushes"] += 1
                continue
            if row["outcome"] not in ("win", "loss"):
                continue
            scope["settled"] += 1
            end = datetime.fromisoformat(
                str(row["window_end"]))
            scope["_days"].add(end.date().isoformat())
            scope["_edges"].append(float(row["edge_vs_market"]))
            if row["after_cost_edge"] is not None:
                scope["_after"].append(float(row["after_cost_edge"]))
            scope["_probs"].append(float(row["probability"]))
            scope["_wins"] += 1 if row["outcome"] == "win" else 0
        return {"scopes": {key: self._verdict(scope)
                           for key, scope in sorted(scopes.items())}}

    @staticmethod
    def _verdict(scope: dict) -> dict:
        settled = scope["settled"]
        days = len(scope["_days"])
        coverage = settled / scope["issued"] if scope["issued"] else 0.0
        mean_edge = _mean(scope["_edges"])
        mean_after = _mean(scope["_after"])
        mean_prob = _mean(scope["_probs"])
        win_rate = scope["_wins"] / settled if settled else None
        calibration_gap = (abs(mean_prob - win_rate)
                           if mean_prob is not None and win_rate is not None
                           else None)
        if scope["_after"]:
            after_status = ("known" if len(scope["_after"]) == settled
                            else "partial")
        else:
            after_status = "unknown"
        legs = {
            "floors": settled >= MIN_SETTLED and days >= MIN_DAYS,
            "coverage": None, "superiority": None,
            "after_cost": None, "calibration": None,
        }
        verdict = "collecting"
        would_promote = False
        if legs["floors"]:
            legs["coverage"] = coverage >= MIN_COVERAGE
            legs["superiority"] = mean_edge is not None and mean_edge > 0
            legs["after_cost"] = (mean_after > 0
                                  if mean_after is not None else "unknown")
            legs["calibration"] = (calibration_gap is not None
                                    and calibration_gap
                                    <= MAX_CALIBRATION_GAP)
            evaluable = [legs["coverage"], legs["superiority"],
                         legs["calibration"]]
            if after_status != "unknown":
                evaluable.append(bool(legs["after_cost"]))
            would_promote = all(evaluable)
            verdict = "would_promote" if would_promote else "would_not_promote"
        return {
            "scope": scope["scope"], "family": scope["family"],
            "asset": scope["asset"],
            "issued": scope["issued"], "settled": settled,
            "pushes": scope["pushes"], "days": days,
            "coverage": coverage, "mean_edge_vs_market": mean_edge,
            "mean_after_cost_edge": mean_after,
            "after_cost_status": after_status,
            "mean_probability": mean_prob, "win_rate": win_rate,
            "calibration_gap": calibration_gap,
            "legs": legs, "verdict": verdict,
            "would_promote": would_promote,
        }


def render_lines(summary: dict) -> list[str]:
    """Render-ready one-line-per-scope gate status (no promotion effect)."""
    lines = []
    for key, scope in summary.get("scopes", {}).items():
        edge = scope["mean_edge_vs_market"]
        after = scope["mean_after_cost_edge"]
        lines.append(
            f"{key}: {scope['verdict']} -- settled "
            f"{scope['settled']}/{MIN_SETTLED} over "
            f"{scope['days']}/{MIN_DAYS} days, "
            f"coverage {scope['coverage']:.2f}, edge vs market "
            f"{'n/a' if edge is None else format(edge, '+.4f')}, "
            f"after cost "
            f"{scope['after_cost_status'] if after is None else format(after, '+.4f')}"
            f" (evaluation only; no promotion effect)")
    return lines


__all__ = [
    "MAX_CALIBRATION_GAP",
    "MIN_COVERAGE",
    "MIN_DAYS",
    "MIN_SETTLED",
    "PmusGate",
    "render_lines",
    "scope_key",
]
