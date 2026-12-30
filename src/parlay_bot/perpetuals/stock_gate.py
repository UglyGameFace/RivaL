"""Evaluation-only promotion gate for the stock lane (Slice 2).

A parallel gate mirroring the self-contained floors pattern of
``kalshi_forward.summary`` -- it is NOT an extension of the crypto
``FamilyPromotion`` gate (which is keyed to perp streams), it writes
nothing anywhere, and its verdict has no effect: ``would_promote`` is
a reporting boolean only. No promotion table is touched, no model is
promoted, nothing downstream reads this module in Slice 2.

Floors and legs, per (venue, family) scope, over settled DECISIVE
grades only (win/loss; a 50-50 push is recorded evidence but never
counts as a settled call here):

- floors: >= 150 settled decisive calls and >= 21 distinct trading
  days (the market close date in ET). Below either floor the verdict
  is ``collecting`` and no leg is evaluated.
- coverage: decisive graded calls / issued calls in scope >= 0.80.
- superiority: mean ``edge_vs_market`` (Brier vs the market price
  frozen at issuance) > 0.
- after cost: mean ``after_cost_edge`` > 0 where fees are known.
  Where no decisive grade carries an after-cost value (Kalshi, whose
  markets store no fee rate), the leg reports ``unknown`` -- it never
  blocks and never passes; the verdict is computed from the other
  legs and the leg is surfaced verbatim so a reader can see it.
- calibration: |mean probability for the called direction - win
  rate| <= 0.10.
"""
from __future__ import annotations

import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler
from parlay_bot.perpetuals.stock_thresholds import StockThresholdsRecorder

ET = ZoneInfo("America/New_York")

MIN_SETTLED = 150
MIN_TRADING_DAYS = 21
MIN_COVERAGE = 0.80
MAX_CALIBRATION_GAP = 0.10


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


class StockGate:
    """Pure-read evaluation of the stock lane's graded evidence."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._calls = StockCalls(store)
        self._outcomes = StockOutcomeSettler(store)
        self._recorder = StockThresholdsRecorder(store)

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
                "m.venue, m.family, m.close_at, "
                "g.outcome, g.edge_vs_market, g.after_cost_edge "
                "FROM rival_stock_calls c "
                "JOIN rival_stock_markets m ON m.market_key = c.market_key "
                "LEFT JOIN rival_stock_grades g ON g.call_id = c.call_id "
                "ORDER BY c.call_id")]

    def summary(self) -> dict:
        scopes: dict[tuple[str, str], dict] = {}
        for row in self._rows():
            scope = scopes.setdefault((row["venue"], row["family"]), {
                "venue": row["venue"], "family": row["family"],
                "issued": 0, "_days": set(), "_edges": [], "_after": [],
                "_probs": [], "_wins": 0, "settled": 0, "pushes": 0})
            scope["issued"] += 1
            if row["outcome"] == "push_fifty_fifty":
                scope["pushes"] += 1
                continue
            if row["outcome"] not in ("win", "loss"):
                continue
            scope["settled"] += 1
            close = datetime.fromisoformat(
                str(row["close_at"]))
            scope["_days"].add(close.astimezone(ET).date().isoformat())
            scope["_edges"].append(float(row["edge_vs_market"]))
            if row["after_cost_edge"] is not None:
                scope["_after"].append(float(row["after_cost_edge"]))
            scope["_probs"].append(float(row["probability"]))
            scope["_wins"] += 1 if row["outcome"] == "win" else 0
        return {"scopes": {f"{venue}:{family}": self._verdict(scope)
                           for (venue, family), scope
                           in sorted(scopes.items())}}

    def _learner_rows(self) -> list[dict]:
        """One row per learner shadow call, joined to its market.

        The learner stores its own Brier scores at learning time;
        its per-call edge uses the identical definition as the
        baseline's grades (``edge_vs_market = brier_market -
        brier_model``, here ``brier_market - brier_learner``).
        """
        from parlay_bot.perpetuals.stock_learner import StockLearner

        self.initialize()
        StockLearner(self.store).initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT lc.direction, lc.probability_yes, "
                "lc.outcome_value, lc.brier_learner, lc.brier_market, "
                "lc.venue, lc.family, m.close_at "
                "FROM rival_stock_learner_calls lc "
                "JOIN rival_stock_markets m "
                "ON m.market_key = lc.market_key "
                "ORDER BY lc.call_id")]

    def learner_summary(self) -> dict:
        """The baseline gate's exact floors and legs, applied to the
        learner's shadow calls (``stock-learner-v1``).

        Same scope shape, same ``_verdict`` math, same verdicts --
        a future promotion decision reads the baseline's
        ``summary()`` and this from one shape. Differences are in
        the evidence, not the math: a learner call is settled when
        its learning pass recorded a decisive outcome (0.0/1.0; 0.5
        is a push), and the learner stores no fee data, so its
        after-cost leg reports ``unknown`` and neither blocks nor
        passes -- the same treatment Kalshi's baseline scope gets.
        Evaluation only: it grades no calls, changes no evidence,
        and promotes nothing.
        """
        scopes: dict[tuple[str, str], dict] = {}
        for row in self._learner_rows():
            scope = scopes.setdefault((row["venue"], row["family"]), {
                "venue": row["venue"], "family": row["family"],
                "issued": 0, "_days": set(), "_edges": [], "_after": [],
                "_probs": [], "_wins": 0, "settled": 0, "pushes": 0})
            scope["issued"] += 1
            outcome = row["outcome_value"]
            if outcome is None:
                continue
            outcome = float(outcome)
            if outcome == 0.5:
                scope["pushes"] += 1
                continue
            if outcome not in (0.0, 1.0):
                continue
            if row["brier_learner"] is None or row["brier_market"] is None:
                continue
            scope["settled"] += 1
            close = datetime.fromisoformat(str(row["close_at"]))
            scope["_days"].add(close.astimezone(ET).date().isoformat())
            scope["_edges"].append(
                float(row["brier_market"]) - float(row["brier_learner"]))
            prob_yes = float(row["probability_yes"])
            scope["_probs"].append(
                prob_yes if row["direction"] == "yes" else 1.0 - prob_yes)
            won = (row["direction"] == "yes") == (outcome == 1.0)
            scope["_wins"] += 1 if won else 0
        return {"scopes": {f"{venue}:{family}": self._verdict(scope)
                           for (venue, family), scope
                           in sorted(scopes.items())}}

    def _learner2_rows(self) -> list[dict]:
        """One row per learner-v2 shadow call, joined to its market.

        Same shape as ``_learner_rows`` over v2's own tables:
        v2 stores its Brier scores at learning time and its edge
        uses the identical definition (``brier_market -
        brier_model``).
        """
        from parlay_bot.perpetuals.stock_learner_v2 import StockLearnerV2

        self.initialize()
        StockLearnerV2(self.store).initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT lc.direction, lc.probability_yes, "
                "lc.outcome_value, lc.brier_learner, lc.brier_market, "
                "lc.venue, lc.family, m.close_at "
                "FROM rival_stock_learner2_calls lc "
                "JOIN rival_stock_markets m "
                "ON m.market_key = lc.market_key "
                "ORDER BY lc.call_id")]

    def learner2_summary(self) -> dict:
        """The baseline gate's exact floors and legs, applied to
        learner v2's shadow calls (``stock-learner-v2``).

        Identical math to ``learner_summary`` -- same ``_verdict``,
        same floors, after-cost ``unknown`` (v2 stores no fee
        data) -- over v2's own evidence, whose count starts fresh
        from v2's first shadow day (2026-12-31). Evaluation only:
        it grades no calls, changes no evidence, and promotes
        nothing.
        """
        scopes: dict[tuple[str, str], dict] = {}
        for row in self._learner2_rows():
            scope = scopes.setdefault((row["venue"], row["family"]), {
                "venue": row["venue"], "family": row["family"],
                "issued": 0, "_days": set(), "_edges": [], "_after": [],
                "_probs": [], "_wins": 0, "settled": 0, "pushes": 0})
            scope["issued"] += 1
            outcome = row["outcome_value"]
            if outcome is None:
                continue
            outcome = float(outcome)
            if outcome == 0.5:
                scope["pushes"] += 1
                continue
            if outcome not in (0.0, 1.0):
                continue
            if row["brier_learner"] is None or row["brier_market"] is None:
                continue
            scope["settled"] += 1
            close = datetime.fromisoformat(str(row["close_at"]))
            scope["_days"].add(close.astimezone(ET).date().isoformat())
            scope["_edges"].append(
                float(row["brier_market"]) - float(row["brier_learner"]))
            prob_yes = float(row["probability_yes"])
            scope["_probs"].append(
                prob_yes if row["direction"] == "yes" else 1.0 - prob_yes)
            won = (row["direction"] == "yes") == (outcome == 1.0)
            scope["_wins"] += 1 if won else 0
        return {"scopes": {f"{venue}:{family}": self._verdict(scope)
                           for (venue, family), scope
                           in sorted(scopes.items())}}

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
            "floors": settled >= MIN_SETTLED and days >= MIN_TRADING_DAYS,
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
            "venue": scope["venue"], "family": scope["family"],
            "issued": scope["issued"], "settled": settled,
            "pushes": scope["pushes"], "trading_days": days,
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
            f"{scope['trading_days']}/{MIN_TRADING_DAYS} trading days, "
            f"coverage {scope['coverage']:.2f}, edge vs market "
            f"{'n/a' if edge is None else format(edge, '+.4f')}, "
            f"after cost "
            f"{scope['after_cost_status'] if after is None else format(after, '+.4f')}"
            f" (evaluation only; no promotion effect)")
    return lines


def render_learner_lines(summary: dict) -> list[str]:
    """One line per learner scope, same shape as ``render_lines``."""
    lines = []
    for key, scope in summary.get("scopes", {}).items():
        edge = scope["mean_edge_vs_market"]
        lines.append(
            f"{key} (learner): {scope['verdict']} -- settled "
            f"{scope['settled']}/{MIN_SETTLED} over "
            f"{scope['trading_days']}/{MIN_TRADING_DAYS} trading days, "
            f"coverage {scope['coverage']:.2f}, edge vs market "
            f"{'n/a' if edge is None else format(edge, '+.4f')}, "
            f"after cost {scope['after_cost_status']} "
            f"(evaluation only; no promotion effect)")
    return lines


def render_learner2_lines(summary: dict) -> list[str]:
    """One line per learner-v2 scope, same shape as the others."""
    lines = []
    for key, scope in summary.get("scopes", {}).items():
        edge = scope["mean_edge_vs_market"]
        lines.append(
            f"{key} (learner v2): {scope['verdict']} -- settled "
            f"{scope['settled']}/{MIN_SETTLED} over "
            f"{scope['trading_days']}/{MIN_TRADING_DAYS} trading days, "
            f"coverage {scope['coverage']:.2f}, edge vs market "
            f"{'n/a' if edge is None else format(edge, '+.4f')}, "
            f"after cost {scope['after_cost_status']} "
            f"(evaluation only; no promotion effect)")
    return lines


__all__ = [
    "MAX_CALIBRATION_GAP",
    "MIN_COVERAGE",
    "MIN_SETTLED",
    "MIN_TRADING_DAYS",
    "StockGate",
    "render_learner2_lines",
    "render_learner_lines",
    "render_lines",
]
