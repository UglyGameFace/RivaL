"""Live grading view: interim, read-only grades for in-flight tests.

The owner (2026-11-24): "I don't want to be in the dark anymore waiting 21
days. I want to see the grading and everything live."

This module computes, from the same recorded state the frozen evaluators
will judge at their floors, an INTERIM picture per in-flight
pre-registered test: accrual counters against the registered floors, the
current value of every qualification leg (applying the registered leg
formulas to the data accrued so far), and stratified cuts. It writes
nothing, changes no criteria, and issues no verdict: each frozen
evaluator remains the only verdict source, and below its floors its own
status stays ACCRUAL with ``verdict: None`` — the interim leg states here
are reporting, so a test can be watched drifting toward pass or kill
instead of producing a verdict from nowhere at the end.

For the fair-value Brier leg the interim state is shown under BOTH the
frozen registered bar (-0.005, which the frozen verdict will use) and
the corrected ruler from research sweep #3 (paired delta Brier < 0 with
its day-cluster interval entirely below 0), labelled reporting-only.

N3's recorder runs outside this store (its own prospective database on
a separate host process), so its counters cannot be read here; its block
says so plainly instead of inventing numbers.
"""
from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import (
    convergence_evaluation,
    fair_value_evaluation,
    late_window_evaluation,
)
from parlay_bot.perpetuals.forward_audit import MODEL as LIVE_MODEL

_LOG = logging.getLogger(__name__)

_EPS = 1e-6


def _round(value, digits=6):
    return None if value is None else round(float(value), digits)


def _day_cluster_ci(totals: dict[str, tuple[float, int]]) -> dict | None:
    """Same day-cluster interval from sums/counts, without retaining rows."""
    if len(totals) < 2:
        return None
    means = [totals[d][0] / totals[d][1] for d in sorted(totals)]
    centre = sum(means) / len(means)
    var = sum((m - centre) ** 2 for m in means) / (len(means) - 1)
    half = 1.96 * math.sqrt(var / len(means))
    return {"lower": _round(centre - half), "upper": _round(centre + half),
            "days": len(means)}


def _fair_value_block(venue: str, report: dict) -> dict:
    block = report["venues"][venue]
    floors = block["floors"]
    primary = block["primary"]
    ci = primary.get("delta_log_loss_ci95") or {}
    brier_ci = primary.get("delta_brier_ci95") or {}
    halves = primary.get("chronological_halves") or {}
    dll = primary.get("delta_log_loss")
    db = primary.get("delta_brier")
    legs = {
        "paired_log_loss": {
            "value": _round(dll), "ci95": ci,
            "passing_now": bool(dll is not None and dll < 0
                                and ci.get("upper") is not None
                                and ci["upper"] < 0),
            "rule": "delta log-loss < 0 with day-cluster 95% CI entirely < 0"},
        "paired_brier_frozen": {
            "value": _round(db), "bar": fair_value_evaluation.PASS_BRIER,
            "passing_now": bool(db is not None
                                and db <= fair_value_evaluation.PASS_BRIER),
            "rule": "delta Brier <= -0.005 (frozen registered leg; the "
                    "verdict at the floors uses this one)"},
        "paired_brier_corrected": {
            "value": _round(db), "ci95": brier_ci,
            "passing_now": bool(db is not None and db < 0
                                and brier_ci.get("upper") is not None
                                and brier_ci["upper"] < 0),
            "rule": "corrected ruler (sweep #3): delta Brier < 0 with "
                    "day-cluster 95% CI entirely < 0 — reporting only"},
        "both_halves_log_loss": {
            "first": _round(halves.get("first_delta_log_loss")),
            "second": _round(halves.get("second_delta_log_loss")),
            "passing_now": bool(
                (halves.get("first_delta_log_loss") or 0.0) < 0
                and (halves.get("second_delta_log_loss") or 0.0) < 0),
            "rule": "delta log-loss < 0 in both chronological halves"},
        "both_halves_call_net": {
            "first": _round(halves.get("first_call_mean_net"), 4),
            "second": _round(halves.get("second_call_mean_net"), 4),
            "passing_now": bool(
                halves.get("first_call_mean_net") is not None
                and halves["first_call_mean_net"] > 0
                and halves.get("second_call_mean_net") is not None
                and halves["second_call_mean_net"] > 0),
            "rule": "after-cost call mean net > 0 in both halves"},
    }
    return {
        "id": f"fair_value_{venue}",
        "title": f"Fair value — {venue.capitalize()}",
        "kind": "fair_value",
        "venue": venue,
        "status": block["status"],
        "verdict": block["verdict"],
        "floors": {
            "recording_days": floors["recording_days"],
            "evaluated_windows": floors["evaluated_windows"],
            "triggered_calls": floors["triggered_calls"],
        },
        "legs": legs,
        "calls": {
            "n": primary["calls"]["n"],
            "mean_net": _round(primary["calls"]["mean_net"], 4),
            "win_rate": _round(primary["calls"]["win_rate"], 4),
        },
        "observations": primary["observations"],
        "per_asset": {
            asset: {
                "delta_log_loss": _round(score.get("delta_log_loss")),
                "delta_brier": _round(score.get("delta_brier")),
                "calls": score["calls"]["n"],
                "call_mean_net": _round(score["calls"]["mean_net"], 4),
            }
            for asset, score in sorted(block["per_asset"].items())
        },
        "coverage": {
            "windows_seen": block["coverage"]["windows_seen"],
            "window_exclusions": block["coverage"]["window_exclusions"],
            "observation_exclusions": block["coverage"]["observation_exclusions"],
        },
        "note": ("Interim leg states are reporting only; the frozen "
                 "evaluator issues the verdict once, when the floors are "
                 "met. The corrected Brier ruler is shown alongside the "
                 "frozen leg the owner's registered design specifies."),
    }


def _convergence_block(report: dict, now: datetime) -> dict:
    coverage = report["coverage"]
    pooled = report["cuts"]["pooled"]
    halves = pooled.get("chronological_halves") or {}
    mean_net = pooled.get("mean_net_per_contract")
    deadline = convergence_evaluation.ACCRUAL_DEADLINE
    legs = {
        "mean_net": {
            "value": _round(mean_net, 4),
            "bar": convergence_evaluation.PASS_MEAN_NET,
            "passing_now": bool(mean_net is not None
                                and mean_net > convergence_evaluation.PASS_MEAN_NET),
            "rule": "mean net per contract > +0.5c after costs"},
        "both_halves_net": {
            "first": _round(halves.get("first_mean"), 4),
            "second": _round(halves.get("second_mean"), 4),
            "first_n": halves.get("first_n"), "second_n": halves.get("second_n"),
            "passing_now": bool(
                halves.get("first_mean") is not None
                and halves["first_mean"] > 0
                and halves.get("second_mean") is not None
                and halves["second_mean"] > 0),
            "rule": "mean net > 0 in both chronological halves"},
    }
    return {
        "id": "convergence",
        "title": "PM/Kalshi convergence (lag)",
        "kind": "convergence",
        "venue": "polymarket+kalshi",
        "status": report["status"],
        "verdict": report["verdict"],
        "floors": {
            "trigger_windows": {
                "have": coverage["trigger_windows"],
                "need": convergence_evaluation.MIN_TRIGGER_WINDOWS},
            "distinct_days": {
                "have": coverage["trigger_distinct_days"],
                "need": convergence_evaluation.MIN_DISTINCT_DAYS},
        },
        "accrual_deadline": deadline.isoformat(),
        "days_to_deadline": max(
            0, (deadline.date() - now.date()).days),
        "legs": legs,
        "day_block_interval": pooled.get("day_block_interval"),
        "win_rate": _round(pooled.get("win_rate"), 4),
        "per_asset": {
            asset: {"n": cut["n"],
                    "mean_net": _round(cut.get("mean_net_per_contract"), 4)}
            for asset, cut in sorted(report["cuts"]["per_asset"].items())
        },
        "coverage": {
            "windows_seen": coverage["windows_seen"],
            "exclusions": coverage["exclusions"],
            "fee_verified_rate": _round(coverage.get("fee_verified_rate"), 4),
        },
        "note": ("Interim leg states are reporting only. Known frozen-test "
                 "defect (reported 2026-11-24, running test unchanged): "
                 "recorded fee rates are the raw Gamma schedule rate, "
                 "understating the registered band rate by ~0.6c/trade on "
                 "band-interior fills, so interim nets read slightly "
                 "better than the registered basis."),
    }


def _live_model_block(store, now: datetime) -> dict:
    """Rolling grade of the live per-stream logistic vs its baseline.

    The baseline is the smoothed historical UP frequency frozen at
    issuance on the same row, not a tradable market price. Perp
    forecasts carry no venue fee; the comparison is paired log-loss and
    Brier on identical settled rows.
    """
    def _empty() -> dict:
        return {"n": 0, "right": 0, "base_right": 0, "dll": 0.0,
                "db": 0.0, "daily": {}, "targets": set()}

    def _grade(group) -> dict:
        n = group["n"]
        if not n:
            return {"settled": 0, "delta_log_loss": None,
                    "delta_log_loss_ci95": None, "delta_brier": None,
                    "delta_brier_ci95": None, "accuracy": None,
                    "baseline_accuracy": None, "days": 0,
                    "unique_target_windows": 0}
        return {
            "settled": n,
            "unique_target_windows": len(group["targets"]),
            "delta_log_loss": _round(group["dll"] / n),
            "delta_log_loss_ci95": _day_cluster_ci({
                day: (v[1], v[0]) for day, v in group["daily"].items()}),
            "delta_brier": _round(group["db"] / n),
            "delta_brier_ci95": _day_cluster_ci({
                day: (v[2], v[0]) for day, v in group["daily"].items()}),
            "accuracy": _round(group["right"] / n, 4),
            "baseline_accuracy": _round(group["base_right"] / n, 4),
            "days": len(group["daily"]),
        }

    # Keep one bounded cursor chunk plus small per-day/target summaries.
    # Materializing ~180k rows and per-row score tuples here adds pressure
    # on the same bot whose memory plateau is still under observation.
    day_ago = (now - timedelta(days=1)).isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    week, daily, horizons = _empty(), _empty(), {}
    with store.connect() as conn:
        cursor = conn.execute(
            """SELECT issued_at, asset, target_opened_at, horizon_minutes,
                      probability_up, baseline_up, outcome_up,
                      model_brier, baseline_brier
               FROM perp_forward_audit
               WHERE model_version=? AND settled_at IS NOT NULL
                 AND outcome_up IN (0,1) AND issued_at>=?""",
            (LIVE_MODEL, week_ago))
        while chunk := cursor.fetchmany(2000):
            for row in chunk:
                issued = str(row["issued_at"])
                if issued < week_ago:
                    continue
                groups = [week, horizons.setdefault(
                    int(row["horizon_minutes"]), _empty())]
                if issued >= day_ago:
                    groups.append(daily)
                p = min(max(float(row["probability_up"]), _EPS), 1 - _EPS)
                b = min(max(float(row["baseline_up"]), _EPS), 1 - _EPS)
                y = int(row["outcome_up"])
                dll = -(y * math.log(p) + (1 - y) * math.log(1 - p)) \
                    + y * math.log(b) + (1 - y) * math.log(1 - b)
                db = float(row["model_brier"]) - float(row["baseline_brier"])
                for group in groups:
                    group["n"] += 1
                    group["dll"] += dll
                    group["db"] += db
                    group["right"] += int((p > 0.5 and y == 1) or (p < 0.5 and y == 0))
                    group["base_right"] += int((b > 0.5 and y == 1) or (b < 0.5 and y == 0))
                    summary = group["daily"].setdefault(issued[:10], [0, 0.0, 0.0])
                    summary[0] += 1
                    summary[1] += dll
                    summary[2] += db
                    group["targets"].add((row["asset"], row["target_opened_at"]))
    return {
        "id": "live_model",
        "title": "Baseline (unqualified) — per-stream logistic, "
                 "rolling grade",
        "role": "baseline",
        "qualified": False,
        "kind": "live_model",
        "baseline_kind": "smoothed_historical_up_rate",
        "last_24h": _grade(daily),
        "last_7d": _grade(week),
        "per_horizon_7d": {
            str(h): _grade(horizons[h]) for h in sorted(horizons)
        },
        "note": ("Role: this model is the baseline/control — the "
                 "original issuer, never promotion-gated and "
                 "unqualified; challengers replace it only through "
                 "the promotion gate. Baseline: historical UP "
                 "frequency frozen at issuance, "
                 "not a market price. Venue/horizon rows share target "
                 "clocks; counts do not prove independent outcomes. "
                 "Negative deltas are better. No after-cost edge is "
                 "established by this probability score."),
    }


RECENT_CALLS_MAX = 25
OPEN_CALL_LOOKBACK = timedelta(hours=3)


def _late_window_open_call(window: dict) -> dict | None:
    """The call the frozen rule makes on a not-yet-settled window.

    Display extraction only: the identical frozen primitives the
    evaluator's own observation builder uses (fair value at the
    checkpoint, the recorded book snapshot, the registered call rule),
    stopping before the settlement label — an unsettled window has no
    outcome, no net, and nothing here is graded. Any missing input
    (strike, checkpoint book, index series, verified fee) means no
    call row at all, exactly as the evaluator would exclude it later.
    """
    if window.get("strike") is None:
        return None
    opened = window["window_open"]
    offset = late_window_evaluation.CHECKPOINT_OFFSET
    at = opened + timedelta(seconds=offset)
    fv = fair_value_evaluation.fair_value(
        window["index_ticks"], window_open=opened,
        strike=window["strike"], at=at)
    if fv is None:
        return None
    snap = fair_value_evaluation.select_checkpoint(
        window["snapshots"], window_open=opened, offset_seconds=offset,
        tolerance_seconds=fair_value_evaluation.CHECKPOINT_TOLERANCE_SECONDS)
    if snap is None:
        return None
    avg_bid, avg_ask = snap.get("avg_bid"), snap.get("avg_ask")
    if avg_bid is None or avg_ask is None:
        return None
    avg_bid, avg_ask = float(avg_bid), float(avg_ask)
    fee_up = fair_value_evaluation._fee("polymarket", avg_ask,
                                        snap.get("fee_rate"))
    fee_down = fair_value_evaluation._fee("polymarket", 1.0 - avg_bid,
                                          snap.get("fee_rate"))
    if fee_up is None or fee_down is None:
        return None
    side, _cost, _edge = fair_value_evaluation.call_decision(
        fair=fv["fair_value"], avg_ask=avg_ask, avg_bid=avg_bid,
        fee_up=fee_up, fee_down=fee_down,
        buffer=fair_value_evaluation._buffer(avg_ask, avg_bid))
    if side is None:
        return None
    return {
        "call_id": window["contract_id"],
        "asset": window["asset"],
        "venue": "polymarket",
        "window_open": opened.isoformat(),
        "window_close": window["window_close"].isoformat(),
        "call_at": at.isoformat(),
        "direction": side,
        "entry_price": _round(avg_ask if side == "up" else 1.0 - avg_bid),
        "target_line": _round(window["strike"]),
        "status": "open",
        "outcome": None,
        "won": None,
        "net_per_call": None,
    }


def _late_window_recent_calls(windows: list[dict],
                              observations: list[dict],
                              now: datetime) -> list[dict]:
    """The test's newest calls for the board's Calls feed.

    Graded rows are the frozen evaluator's own observations (the same
    rows its floors and legs are computed from), joined back to each
    window's recorded strike — the target line the window settles
    against. Open rows are decided-but-unsettled windows (see
    ``_late_window_open_call``). Bounded to the newest
    ``RECENT_CALLS_MAX``; reads only the already-loaded windows, never
    the store.
    """
    by_key = {w["contract_id"]: w for w in windows
              if w.get("venue") == "polymarket"}
    rows: list[dict] = []
    graded_keys: set[str] = set()
    for obs in observations:
        side = obs.get("call_side")
        if side is None:
            continue
        window = by_key.get(obs["window_key"]) or {}
        opened = obs["window_open"]
        label = obs["label"]
        rows.append({
            "call_id": obs["window_key"],
            "asset": obs["asset"],
            "venue": "polymarket",
            "window_open": opened.isoformat(),
            "window_close": (window["window_close"].isoformat()
                             if window.get("window_close") else None),
            "call_at": (opened + timedelta(
                seconds=late_window_evaluation.CHECKPOINT_OFFSET)
            ).isoformat(),
            "direction": side,
            "entry_price": _round(
                obs["_avg_ask"] if side == "up" else 1.0 - obs["_avg_bid"]),
            "target_line": _round(window.get("strike")),
            "status": "graded",
            "outcome": "up" if label == 1 else "down",
            "won": bool((side == "up") == (label == 1)),
            "net_per_call": _round(obs.get("call_net")),
        })
        graded_keys.add(obs["window_key"])
    cutoff = now - OPEN_CALL_LOOKBACK
    offset = timedelta(seconds=late_window_evaluation.CHECKPOINT_OFFSET)
    for window in windows:
        if window.get("venue") != "polymarket":
            continue
        if window.get("settlement") is not None:
            continue
        if window["contract_id"] in graded_keys:
            continue
        opened = window["window_open"]
        if opened < cutoff or opened + offset > now:
            continue
        row = _late_window_open_call(window)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda r: r["window_open"], reverse=True)
    return rows[:RECENT_CALLS_MAX]


def _late_window_block(store, now: datetime,
                       windows: list[dict] | None = None) -> dict:
    """Interim state of the frozen late-window mechanics test.

    Shaped like the convergence block: floors as have/need pairs and
    the frozen legs as interim states. While accrual is open the
    block labels its numbers standing, not a verdict — the frozen
    evaluator (``late_window_evaluation``) is the only verdict source.

    ``windows`` lets the caller share the fair-value loader's output:
    the late-window test judges the identical window set, so a second
    load is pure cost. When it is None (or the shared load failed),
    the block loads for itself, exactly as before.
    """
    if windows is None:
        windows = fair_value_evaluation.load_windows(store)
    report = late_window_evaluation.evaluate_late_window(windows, now=now)
    standing = report["standing"]
    floors = report["floors"]
    mean_net = standing.get("mean_net")
    ci = standing.get("mean_net_ci95") or {}
    first = standing.get("first_half_mean_net")
    second = standing.get("second_half_mean_net")
    legs = {
        "mean_net_per_call": {
            "value": _round(mean_net, 4), "ci95": ci,
            "passing_now": bool(
                mean_net is not None and mean_net > 0
                and ci.get("lower") is not None and ci["lower"] > 0),
            "rule": "mean net per call > 0 with the day-cluster 95% "
                    "CI entirely above 0"},
        "both_halves_net": {
            "first": _round(first, 4), "second": _round(second, 4),
            "first_n": floors["calls_first_half"]["have"],
            "second_n": floors["calls_second_half"]["have"],
            "passing_now": bool(
                first is not None and first > 0
                and second is not None and second > 0),
            "rule": "mean net > 0 in both chronological halves"},
    }
    frozen_legs = report.get("legs") or {}
    if "adverse_share_within_cap" in frozen_legs:
        legs["adverse_share"] = {
            "value": _round(standing.get("adverse_share"), 4),
            "bar": late_window_evaluation.ADVERSE_MAX,
            "passing_now": bool(frozen_legs["adverse_share_within_cap"]),
            "rule": "share of calls at or below the adverse net "
                    "threshold stays within the registered cap"}
    preliminary = bool(standing.get("preliminary"))
    deadline = late_window_evaluation.ACCRUAL_DEADLINE
    block = {
        "id": "late_window",
        "title": "Late-window settlement mechanics (Polymarket 15m)",
        "kind": "late_window",
        "venue": "polymarket",
        "status": report["status"],
        "verdict": report["verdict"],
        "floors": {
            "graded_calls": floors["calls"],
            "distinct_days": floors["distinct_days"],
            "calls_first_half": floors["calls_first_half"],
            "calls_second_half": floors["calls_second_half"],
        },
        "legs": legs,
        "accrual_deadline": deadline.isoformat(),
        "days_to_deadline": max(0, (deadline.date() - now.date()).days),
        "note": (
            "Standing, not a verdict: these are the interim numbers "
            "of the frozen late-window test while it accrues. The "
            "frozen evaluator issues the verdict once, when its "
            "floors are met."
            if preliminary else
            "The frozen late-window evaluator has issued its verdict "
            "at its registered floors."),
    }
    # The Calls feed rides the same block (receipt base layer and the
    # live stream both carry grading blocks whole). Its rows are the
    # evaluator's own observations, collected here over the windows
    # already loaded above — no extra store reads. Fail-independent:
    # a feed extraction failure omits the list — the block, its floors
    # and its legs are the test's record and must not sink with a
    # display surface.
    try:
        observations, _exclusions = \
            late_window_evaluation.collect_observations(windows)
        block["recent_calls"] = _late_window_recent_calls(
            windows, observations, now)
    except Exception:  # noqa: BLE001 - display surface, never the block
        _LOG.exception("RivaL late-window calls feed unavailable")
    return block


def _release_memory() -> None:
    """Best-effort: hand freed heap pages back to the OS (never raises).

    The receipt runs as a guest process inside the bot's container,
    under the bot's one memory cap (measured 2026-12-01: the receipt
    peaked at ~1,060 MB RSS while the bot sat near ~490 MB, and the
    container total peaked at ~1,480 MB of the 1,794 MB cap). Freed
    Python objects stay mapped in the C allocator until a trim, so
    without an explicit release each phase of this section starts from
    the previous phase's high-water floor and the phases' peaks stack
    instead of taking turns. Same mechanism as the bot's
    release_job_memory (PR #882): gc.collect plus glibc malloc_trim,
    kept local so this module's import graph — and therefore the
    receipt process's — is unchanged.
    """
    try:
        import gc

        gc.collect()
    except Exception:  # noqa: BLE001 - a failed release changes nothing
        _LOG.debug("live grading memory release: gc failed", exc_info=True)
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 - non-glibc platforms simply skip it
        _LOG.debug("live grading memory release: trim unavailable",
                   exc_info=True)


def read_live_grading(store, now: datetime | None = None) -> dict:
    """The full live-grading section; each block fails independently."""
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    out: dict = {"schema": "rival-live-grading-v1",
                 "computed_at": clock.isoformat(), "tests": [],
                 "completed_tests": []}
    # Container memory (measured 2026-12-01): this section is the
    # receipt process's peak, and the receipt shares the bot's
    # container cap. The convergence window set is therefore loaded,
    # judged and RELEASED before the fair-value set exists, so the two
    # window sets never coexist; the blocks are assembled into ``out``
    # afterwards in the original order, so the published section is
    # unchanged. Each block still fails independently to
    # read_unavailable, exactly as before.
    conv_block: dict
    try:
        conv_windows = convergence_evaluation.load_windows(store)
        try:
            conv = convergence_evaluation.evaluate_windows(
                conv_windows, now=clock)
            conv_block = _convergence_block(conv, clock)
        finally:
            del conv_windows
            _release_memory()
    except Exception:  # noqa: BLE001
        conv_block = {"id": "convergence", "kind": "convergence",
                      "status": "read_unavailable"}
    # The fair-value windows are loaded once and shared with the
    # late-window block below: both frozen evaluators judge the same
    # window set, and the load is the receipt's dominant cost. A failed
    # load leaves fv_windows None, so the late-window block still
    # attempts its own load and degrades independently, as before.
    fv_tests: list[dict] = []
    fv_completed: list[dict] = []
    fv_windows: list[dict] | None = None
    try:
        fv_windows = fair_value_evaluation.load_windows(store)
        fv = fair_value_evaluation.evaluate_fair_value(fv_windows, now=clock)
        for venue in fair_value_evaluation.VENUES:
            block = _fair_value_block(venue, fv)
            # A test whose frozen evaluator has issued its verdict is
            # finished, not in flight: it leaves the active tests list
            # for the completed record, verdict intact (cleanup audit
            # B1 — fair-value reached EVALUATED/KILL on both venues).
            if block["status"] == "EVALUATED" and block["verdict"] is not None:
                fv_completed.append(block)
            else:
                fv_tests.append(block)
    except Exception:  # noqa: BLE001 - one block must not sink the receipt
        fv_tests.append({"id": "fair_value", "kind": "fair_value",
                         "status": "read_unavailable"})
    late_block: dict
    late_completed = False
    try:
        late = _late_window_block(store, clock, windows=fv_windows)
        # Same rule as fair-value: a test whose frozen evaluator has
        # issued its verdict is finished, not in flight.
        if late["status"] == "EVALUATED" and late["verdict"] is not None:
            late_completed = True
        late_block = late
    except Exception:  # noqa: BLE001
        late_block = {"id": "late_window", "kind": "late_window",
                      "status": "read_unavailable"}
    if fv_windows is not None:
        del fv_windows
        _release_memory()
    out["tests"].extend(fv_tests)
    out["completed_tests"].extend(fv_completed)
    out["tests"].append(conv_block)
    if late_completed:
        out["completed_tests"].append(late_block)
    else:
        out["tests"].append(late_block)
    out["tests"].append({
        "id": "n3", "title": "N3 — post-determination band (PM crypto)",
        "kind": "n3", "venue": "polymarket", "status": "external_recorder",
        "live_counters": None,
        "registered": {
            "band": [0.90, 0.97], "deadline": "2027-03-31",
            "rule": "calls accrue from BUY fills of the winning outcome "
                    "inside the band after determination"},
        "note": ("N3's recorder runs outside the bot's database (its own "
                 "prospective store), so this receipt cannot read its "
                 "counters. Last verified census (2026-11-24): 4 calls, "
                 "all winners; accrual ~1.1/day against a ~2.7/day "
                 "expectation — verified market reality, not a recorder "
                 "fault. Wiring its counters in needs a publisher from "
                 "the N3 host."),
    })
    try:
        out["live_model"] = _live_model_block(store, clock)
    except Exception:  # noqa: BLE001
        out["live_model"] = {"id": "live_model", "status": "read_unavailable"}
    try:
        out["candidates"] = _candidates_block(store)
    except Exception:  # noqa: BLE001
        out["candidates"] = {"status": "read_unavailable"}
    return out


def _candidates_block(store) -> dict:
    """The candidate factory's recorded state: every candidate with
    its status, its specific blocker and its floor progress, from the
    workbench results table (written by workbench runs; the snapshot
    timestamp travels with it so a stale snapshot reads as stale).
    The owner (2026-11-24): the "not measurable yet" pile must be
    watchable draining, candidate by candidate -- never a bare count.

    Split by decision state (cleanup audit B2): ``candidates`` is the
    ACTIVE grading table -- candidates still being decided.
    KILL-verdict candidates are decided, so they ride in
    ``stopped_candidates``, the archive record, with their full
    grading detail intact; counts still cover every candidate.
    """
    from parlay_bot.perpetuals import replay_generation
    from parlay_bot.perpetuals.model_competition import (
        RETIRED_SHADOW_FAMILIES,
    )

    record = replay_generation.read_results_for_board(store)
    candidates = []
    stopped = []
    counts = {"total": 0, "passed": 0, "killed": 0,
              "not_measurable": 0, "data_blocked": 0, "evaluated": 0}
    snapshot_at = None
    for cand in record.get("candidates") or []:
        # Retired designs (operator decision 2026-12-01) are removed
        # from the board entirely: they leave the published lists and
        # every published count. Their stored rows are untouched —
        # this is a display exclusion only, read from the module's
        # frozenset, never a copied list.
        if cand.get("candidate_id") in RETIRED_SHADOW_FAMILIES:
            continue
        counts["total"] += 1
        if cand.get("status") == "EVALUATED":
            # Counted independently of the verdict buckets below: an
            # EVALUATED candidate with a KILL verdict is BOTH killed
            # and evaluated. The earlier if/elif chain let the verdict
            # swallow it, so the headline read "0 evaluated" directly
            # above a list of evaluated candidates.
            counts["evaluated"] += 1
        if cand.get("verdict") == "PASS":
            counts["passed"] += 1
        elif cand.get("verdict") == "KILL":
            counts["killed"] += 1
        elif cand.get("status") == "NOT_MEASURABLE":
            counts["not_measurable"] += 1
        elif cand.get("status") == "DATA-BLOCKED":
            counts["data_blocked"] += 1
        evaluated = cand.get("evaluated_at")
        if isinstance(evaluated, str) and (
                snapshot_at is None or evaluated > snapshot_at):
            snapshot_at = evaluated
        entry = {
            "id": cand.get("candidate_id"), "display": cand.get("display"),
            "screen": cand.get("screen"), "status": cand.get("status"),
            "verdict": cand.get("verdict"),
            "graded_rows": cand.get("graded_rows"),
            "calls": cand.get("calls"), "days": cand.get("days"),
            "blocker": cand.get("blocker"), "progress": cand.get("progress"),
            "floors": cand.get("floors"),
            "grading_version": cand.get("grading_version"),
            "cluster_unit": cand.get("cluster_unit"),
            "evaluated_at": evaluated,
        }
        if cand.get("verdict") == "KILL":
            stopped.append(entry)
        else:
            candidates.append(entry)
    return {"status": "recorded", "snapshot_at": snapshot_at,
            "counts": counts, "candidates": candidates,
            "stopped_candidates": stopped,
            "note": ("Recorded by the last workbench run; candidates "
                     "re-grade when the workbench runs, and their "
                     "blockers name what each one is waiting on. "
                     "Killed candidates are in stopped_candidates, "
                     "the archive record.")}
