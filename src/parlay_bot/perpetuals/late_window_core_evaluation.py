"""Late-window refined-core test (registered 2026-12-09).

Grades the refined core of the frozen late-window settlement-mechanics
test: the parent fair-value model's t=840s calls on Polymarket
15-minute Up/Down windows, restricted to the subset pre-specified in
the registration (ACTIVE_TASK.md, "Registration -- late-window
refined core"):

- near strike at the checkpoint: |mu - strike| < remaining_std
  (the parent observation's ``near_strike`` field, verbatim), AND
- the called leg's executable cost (the parent's ``call_cost``:
  depth-walked entry price plus taker fee) strictly below 0.85, AND
- the model edge on the called leg (the called side's fair value
  minus its executable cost) at least 0.10.

Everything load-bearing is inherited from the parent evaluator
(``late_window_evaluation`` / ``fair_value_evaluation``): the fair
value, the checkpoint observation, the call rule, the fee basis, the
day-clustered bootstrap, the floors, and the three verdict legs. This
module adds only the core epoch filter, the subset filter, and the
registration's two Correction 1 early-close clauses on top of the
parent's verdict state machine:

- Accrual early-close: at the accrual checkpoint (25% of the accrual
  span), accrual below 25% of ANY floor closes ACCRUAL_FAILED at the
  next read; a measured qualifying rate of zero over any trailing
  30-day span does the same.
- Determined-verdict early-close: the floors-met path below IS that
  clause -- an interim read that meets the floors determines the
  verdict (PASS / KILL) and the test closes on it, exactly as the
  parent's state machine behaves at full floors.

The frozen parent test is untouched: it keeps its own epoch, floors,
legs, and deadline, and finishes on its own terms. Pure functions over
the parent's observation dicts; the CLI in
``tools/evaluate_late_window_core.py`` supplies the store. Read-only.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.fair_value_evaluation import (
    _day_cluster_interval,
    _observe,
)
from parlay_bot.perpetuals.late_window_evaluation import (
    ADVERSE_MAX,
    ADVERSE_NET,
    CHECKPOINT_OFFSET,
    VENUE,
    _halves,
    _mean,
)

# Frozen at registration (2026-12-09). The epoch is the registration's
# prospective start; a window counts only when its DECISION time
# (window_open + 840s) is at or after the epoch.
REGISTRATION_EPOCH = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
ACCRUAL_DEADLINE = datetime(2027, 3, 9, 23, 59, 59, tzinfo=UTC)
# Correction 1 accrual early-close checkpoint: 25% of the accrual span
# (registration section 5: approx. 2026-12-31T22:30Z).
ACCRUAL_CHECKPOINT = datetime(2026, 12, 31, 22, 30, tzinfo=UTC)
ZERO_RATE_SPAN = timedelta(days=30)

MIN_CALLS = 150
MIN_DAYS = 21
MIN_CALLS_PER_HALF = 50

# Pre-specified refined-core constants (mechanism report 2026-12-08;
# registration section 2). Frozen -- do not re-tune.
CORE_COST_MAX = 0.85
CORE_EDGE_MIN = 0.10


def call_edge(observation: dict) -> float | None:
    """The model edge on the called leg, or None for a non-call.

    Exactly the edge ``fair_value_evaluation.call_decision`` returns
    for the called side: fair - cost for an Up call,
    (1 - fair) - cost for a Down call, with cost the parent's
    ``call_cost``. Derived from the observation's stored fields --
    identical arithmetic, no re-pricing.
    """
    side = observation.get("call_side")
    if side is None:
        return None
    cost = float(observation["call_cost"])
    fair = float(observation["fair"])
    if side == "up":
        return fair - cost
    return (1.0 - fair) - cost


def is_core_call(observation: dict) -> bool:
    """True when a parent call is in the registered refined core."""
    if observation.get("call_side") is None:
        return False
    if not observation.get("near_strike"):
        return False
    if not float(observation["call_cost"]) < CORE_COST_MAX:
        return False
    edge = call_edge(observation)
    return edge is not None and edge >= CORE_EDGE_MIN


def core_calls(observations: list[dict]) -> list[dict]:
    """The called observations that pass the registered subset filter."""
    return [o for o in observations if is_core_call(o)]


def collect_observations(windows: Iterable[dict]) -> tuple[list[dict], dict]:
    """Post-core-epoch Polymarket t=840s observations from windows.

    The parent collector's loop and filter order, with the core
    epoch in the epoch slot: venue, then decision time at or after
    the core epoch, then settlement and strike presence, then the
    parent's own checkpoint observation builder (whose exclusions --
    index gap, missing snapshot, unfillable leg, unverified fee --
    are counted by the builder itself).
    """
    exclusions: Counter = Counter()
    observations: list[dict] = []
    offset = timedelta(seconds=CHECKPOINT_OFFSET)
    for window in windows:
        if window.get("venue") != VENUE:
            continue
        opened = window["window_open"]
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=UTC)
        if opened + offset < REGISTRATION_EPOCH:
            exclusions["pre_epoch"] += 1
            continue
        if window.get("settlement") is None:
            exclusions["settlement_unavailable"] += 1
            continue
        if window.get("strike") is None:
            exclusions["strike_unavailable"] += 1
            continue
        obs = _observe(window, CHECKPOINT_OFFSET,
                       observation_exclusions=exclusions)
        if obs is not None:
            observations.append(obs)
    return observations, dict(exclusions)


def _early_close(calls: list[dict], floors: dict, *, now: datetime) -> str | None:
    """The Correction 1 accrual early-close clauses, or None.

    Returns the clause that fires -- "accrual_checkpoint" or
    "zero_rate_30d" -- when the (floors-unmet) accrual must close
    ACCRUAL_FAILED at this read instead of running out its clock.
    """
    if now >= ACCRUAL_CHECKPOINT and any(
            f["have"] * 4 < f["need"] for f in floors.values()):
        return "accrual_checkpoint"
    if now - REGISTRATION_EPOCH >= ZERO_RATE_SPAN:
        offset = timedelta(seconds=CHECKPOINT_OFFSET)
        window_start = now - ZERO_RATE_SPAN
        for obs in calls:
            opened = obs["window_open"]
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=UTC)
            if opened + offset > window_start:
                return None
        return "zero_rate_30d"
    return None


def grade_late_window_core(observations: list[dict], *, now: datetime,
                           exclusions: dict | None = None) -> dict:
    """The registered verdict state machine over t=840s observations.

    ``observations`` are the parent's observation dicts (see
    ``collect_observations``); only the subset-filtered core calls are
    graded. Below the floors the status is ACCRUAL (or ACCRUAL_FAILED
    at the deadline or via an early-close clause); at full floors the
    parent's three legs decide PASS / KILL -- which is also the
    determined-verdict early-close: an interim read at full floors
    closes the test on its verdict. Standing numbers during accrual
    are reported as preliminary and are never a verdict.
    """
    parent_calls = [o for o in observations if o.get("call_side") is not None]
    calls = core_calls(observations)
    days = sorted({o["day"] for o in calls})
    first, second = _halves(calls)
    nets = [float(o["call_net"]) for o in calls]
    mean_net = _mean(nets)
    interval = _day_cluster_interval(calls, "call_net") if len(days) >= 2 else None
    adverse = (sum(1 for n in nets if n <= ADVERSE_NET) / len(nets)
               if nets else None)
    floors = {
        "calls": {"have": len(calls), "need": MIN_CALLS},
        "distinct_days": {"have": len(days), "need": MIN_DAYS},
        "calls_first_half": {"have": len(first), "need": MIN_CALLS_PER_HALF},
        "calls_second_half": {"have": len(second), "need": MIN_CALLS_PER_HALF},
    }
    floors_met = all(f["have"] >= f["need"] for f in floors.values())
    report: dict = {
        "status": "ACCRUAL",
        "verdict": None,
        "test": "late-window-refined-core",
        "venue": VENUE,
        "checkpoint_offset": CHECKPOINT_OFFSET,
        "epoch": REGISTRATION_EPOCH.isoformat(),
        "deadline": ACCRUAL_DEADLINE.isoformat(),
        "subset": {
            "near_strike": "|mu - strike| < remaining_std (|z| < 1)",
            "cost_max": CORE_COST_MAX,
            "edge_min": CORE_EDGE_MIN,
        },
        "evaluated_windows": len(observations),
        "parent_calls": len(parent_calls),
        "calls": len(calls),
        "distinct_days": len(days),
        "floors": floors,
        "exclusions": exclusions or {},
        "early_close": {"clause": None,
                        "checkpoint": ACCRUAL_CHECKPOINT.isoformat()},
        "standing": {
            "mean_net": mean_net,
            "mean_net_ci95": interval,
            "first_half_mean_net": _mean([float(o["call_net"]) for o in first]),
            "second_half_mean_net": _mean([float(o["call_net"]) for o in second]),
            "adverse_share": adverse,
            "preliminary": not floors_met,
        },
    }
    if not floors_met:
        if now > ACCRUAL_DEADLINE:
            report["status"] = "ACCRUAL_FAILED"
            report["early_close"] = {
                "clause": "deadline",
                "checkpoint": ACCRUAL_CHECKPOINT.isoformat(),
            }
            return report
        clause = _early_close(calls, floors, now=now)
        if clause is not None:
            report["status"] = "ACCRUAL_FAILED"
            report["early_close"] = {
                "clause": clause,
                "checkpoint": ACCRUAL_CHECKPOINT.isoformat(),
            }
        return report
    legs = {
        "mean_net_ci_above_zero": bool(
            mean_net is not None and mean_net > 0
            and interval is not None and interval["lower"] > 0),
        "both_halves_mean_net_positive": bool(
            report["standing"]["first_half_mean_net"] is not None
            and report["standing"]["first_half_mean_net"] > 0
            and report["standing"]["second_half_mean_net"] is not None
            and report["standing"]["second_half_mean_net"] > 0),
        "adverse_share_within_cap": bool(
            adverse is not None and adverse <= ADVERSE_MAX),
    }
    report["legs"] = legs
    report["standing"]["preliminary"] = False
    report["verdict"] = "PASS" if all(legs.values()) else "KILL"
    report["status"] = "EVALUATED"
    return report


def evaluate_late_window_core(windows: Iterable[dict], *,
                              now: datetime) -> dict:
    """Collect post-epoch observations and grade the core (pure, no I/O)."""
    observations, exclusions = collect_observations(windows)
    return grade_late_window_core(observations, now=now,
                                  exclusions=exclusions)
