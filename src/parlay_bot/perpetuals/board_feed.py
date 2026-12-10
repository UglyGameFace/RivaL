"""Lean evidence-board feed, computed inside the RivaL-Worker.

This module replaces the stream emissions of the old evidence-board
receipt process (``learning_health_receipt`` + ``evidence_score_receipt``
run as one-shot console commands inside the BOT container). That process
peaked at ~733 MB because the frozen-test evaluators' loaders
materialize every recorded window with its book snapshots and
settlement-index tick slices at once; run inside the bot's container it
repeatedly killed the bot (death-correlation audit, 2026-12-02), and it
can never fit in this Worker's 128 MB.

The lean reader computes the SAME board blocks with bounded memory:

- every frozen evaluator's own primitives are reused unchanged
  (``fair_value_evaluation._observe`` / ``._score`` /
  ``._margin_sensitivity``, ``convergence_evaluation._summarise``,
  ``late_window_evaluation.grade_late_window``) -- no frozen math, no
  floor, no verdict rule is re-derived here;
- the window folds in ``_evaluate_venue`` / ``evaluate_windows`` /
  ``collect_observations`` are transcribed as streaming folds over
  rows fetched in bounded chunks, one (venue, asset) series at a time,
  so the only retained state is the evaluators' own small observation
  / trade lists;
- the already-bounded blocks (live model, candidates, perp contexts,
  paired-score scopes) reuse their existing readers.

Emissions ride the existing HMAC live-stream relay
(``live_stream``), the same path the receipt process's one-shot flush
used: live-grading blocks and the perp-context census, plus the
paired-score scopes. Liveness heartbeats are NOT sent -- stream
liveness is the bot process's alone to claim, exactly as with the
one-shot reader. The signed-receipt base layer is not reproduced here:
the collector accepts receipts only from the evidence workflow's
GitHub OIDC identity, which no container process can assume.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from datetime import time as _time

from parlay_bot.perpetuals import (
    convergence_evaluation,
    evidence_score_receipt,
    fair_value_evaluation,
    late_window_core_evaluation,
    late_window_evaluation,
    live_grading,
    live_stream,
)

_LOG = logging.getLogger(__name__)

ENABLED_ENV = "RIVAL_BOARD_FEED_ENABLED"
PUSH_ENV = "RIVAL_BOARD_FEED_PUSH"
CYCLE_SECONDS = 60.0

_FETCH_CHUNK = fair_value_evaluation.FETCH_CHUNK


def env_flag(name: str) -> bool:
    """Opt-in env flag: only an explicit truthy value enables."""
    import os

    return os.environ.get(name, "").strip().lower() in (
        "1", "true", "yes", "on")


def canonical_digest(payload: object) -> str:
    """SHA-256 of the canonical JSON (sorted keys, compact separators)."""
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _rss_mb() -> tuple[float | None, float | None]:
    """(current, peak) RSS of this process in MB from /proc, or Nones."""
    try:
        current = peak = None
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    current = int(line.split()[1]) / 1024.0
                elif line.startswith("VmHWM:"):
                    peak = int(line.split()[1]) / 1024.0
        return current, peak
    except (OSError, ValueError, IndexError):
        return None, None


# ---------------------------------------------------------------------------
# Fair-value / late-window streaming load + fold.
#
# fair_value_evaluation.load_windows materializes ~9,500 windows with
# ~261k snapshot dicts and ~726k tick tuples. The stream below yields
# the identical window dicts one (venue, asset) series at a time: the
# series' tick list is the only large object, it is shared by that
# series' windows exactly as in the loader, and it is released before
# the next series loads.
# ---------------------------------------------------------------------------

def _recording_info(store) -> dict[str, dict]:
    """Per-venue recording span, identical derivation to the loader's.

    The loader derives {days, first_full_start, last_tick} from the
    parsed stamps of the venue's full post-epoch tick series; this is
    the same aggregate computed by the database over the same rows.
    """
    epoch = (convergence_evaluation.EPOCH_WINDOW_START.isoformat(),)
    info: dict[str, dict] = {}
    with store.connect() as conn:
        if not fair_value_evaluation._table_exists(
                store, conn, "rival_settlement_index_ticks"):
            return info
        rows = conn.execute(
            "SELECT venue, MIN(source_at) AS first_at,"
            " MAX(source_at) AS last_at,"
            " COUNT(DISTINCT SUBSTR(source_at, 1, 10)) AS days"
            " FROM rival_settlement_index_ticks"
            " WHERE venue IN ('polymarket', 'kalshi') AND source_at>=?"
            " GROUP BY venue", epoch).fetchall()
    for row in rows:
        first = fair_value_evaluation._parse_time(row["first_at"])
        last = fair_value_evaluation._parse_time(row["last_at"])
        if first is None or last is None:
            continue
        info[str(row["venue"])] = {
            "days": int(row["days"] or 0),
            "first_full_start": datetime.combine(
                first.date() + timedelta(days=1), _time.min, tzinfo=UTC),
            "last_tick": last,
        }
    return info


def _fv_aux_maps(store) -> tuple[dict, dict, dict, dict]:
    """The loader's strike/settlement joins, restricted to epoch ids."""
    epoch = (convergence_evaluation.EPOCH_WINDOW_START.isoformat(),)
    epoch_ids = (
        "SELECT DISTINCT contract_id FROM rival_convergence_book_snapshots"
        " WHERE window_open>=?")
    kalshi_refs: dict[str, float] = {}
    kalshi_results: dict[str, int] = {}
    pm_refs: dict[str, float] = {}
    pm_results: dict[str, int] = {}
    with store.connect() as conn:
        if fair_value_evaluation._table_exists(
                store, conn, "rival_kalshi_updown"):
            for row in conn.execute(
                    "SELECT ticker, open_reference, result_yes"
                    " FROM rival_kalshi_updown"
                    f" WHERE ticker IN ({epoch_ids})", epoch).fetchall():
                if row["open_reference"] is not None:
                    kalshi_refs[str(row["ticker"])] = float(
                        row["open_reference"])
                if row["result_yes"] is not None:
                    kalshi_results[str(row["ticker"])] = int(
                        row["result_yes"])
        for table in ("rival_poly_oracle_observations",
                      "rival_polymarket_ai_calls"):
            if not fair_value_evaluation._table_exists(store, conn, table):
                continue
            for row in conn.execute(
                    f"SELECT slug, evidence_json FROM {table}"
                    f" WHERE slug IN ({epoch_ids})", epoch).fetchall():
                slug = str(row["slug"])
                if slug not in pm_refs:
                    value = convergence_evaluation._reference_from_evidence(
                        row["evidence_json"])
                    if value is not None:
                        pm_refs[slug] = value
        if fair_value_evaluation._table_exists(
                store, conn, "rival_convergence_reference_levels"):
            for row in conn.execute(
                    "SELECT venue, contract_id, reference_level"
                    " FROM rival_convergence_reference_levels"
                    f" WHERE contract_id IN ({epoch_ids})", epoch).fetchall():
                value = convergence_evaluation._snapshot_reference(
                    row["reference_level"])
                if value is None:
                    continue
                if row["venue"] == "polymarket":
                    pm_refs[str(row["contract_id"])] = value
                elif row["venue"] == "kalshi":
                    kalshi_refs[str(row["contract_id"])] = value
        if fair_value_evaluation._table_exists(
                store, conn, "rival_polymarket_ai_outcomes"):
            for row in fair_value_evaluation._stream_rows(
                    conn,
                    "SELECT slug, direction"
                    " FROM rival_polymarket_ai_outcomes"
                    f" WHERE slug IN ({epoch_ids})", epoch):
                direction = str(row["direction"]).upper()
                if direction == "UP":
                    pm_results[str(row["slug"])] = 1
                elif direction == "DOWN":
                    pm_results[str(row["slug"])] = 0
    return kalshi_refs, kalshi_results, pm_refs, pm_results


def _series_ticks(store, venue: str, asset: str) -> list:
    """One (venue, asset) settlement series: [(stamp, value)], parsed
    and ordered exactly as the loader's shared series lists."""
    epoch = (convergence_evaluation.EPOCH_WINDOW_START.isoformat(),)
    ticks: list = []
    with store.connect() as conn:
        if not fair_value_evaluation._table_exists(
                store, conn, "rival_settlement_index_ticks"):
            return ticks
        for row in fair_value_evaluation._stream_rows(
                conn,
                "SELECT source_at, value FROM rival_settlement_index_ticks"
                " WHERE venue=? AND asset=? AND source_at>=?"
                " ORDER BY source_at",
                (venue, asset, epoch[0])):
            stamp = fair_value_evaluation._parse_time(row["source_at"])
            if stamp is None:
                continue
            ticks.append((stamp, float(row["value"])))
    return ticks


def _build_window(record: dict, *, venue: str, asset: str,
                  aux: tuple[dict, dict, dict, dict],
                  recording_info: dict, ticks: list,
                  stamps: list) -> dict | None:
    """One window dict, built exactly as load_windows builds it.

    Returns None when the row's window clock is unparseable (the
    loader skips such rows without creating the window).
    """
    kalshi_refs, kalshi_results, pm_refs, pm_results = aux
    opened = fair_value_evaluation._parse_time(record["window_open"])
    close = fair_value_evaluation._parse_time(record["window_close"])
    if opened is None or close is None:
        return None
    info = recording_info.get(venue) or {
        "days": 0, "first_full_start": None, "last_tick": None}
    window = {
        "venue": venue, "asset": asset,
        "contract_id": str(record["contract_id"]),
        "window_open": opened, "window_close": close,
        "strike": None, "settlement": None,
        "snapshots": [], "index_ticks": [],
        "recording_days": info["days"],
        "recording_first_full_start": info["first_full_start"],
        "recording_last_tick": info["last_tick"],
    }
    if venue == "polymarket":
        window["strike"] = pm_refs.get(str(record["contract_id"]))
        window["settlement"] = pm_results.get(str(record["contract_id"]))
    elif venue == "kalshi":
        window["strike"] = kalshi_refs.get(str(record["contract_id"]))
        window["settlement"] = kalshi_results.get(str(record["contract_id"]))
    if ticks:
        lo = bisect.bisect_left(
            stamps, opened - timedelta(
                seconds=fair_value_evaluation.VOL_LOOKBACK_SECONDS))
        hi = bisect.bisect_right(stamps, close)
        window["index_ticks"] = ticks[lo:hi]
    return window


def _stream_series_windows(store, *, venue: str, asset: str,
                           aux: tuple[dict, dict, dict, dict],
                           recording_info: dict):
    """Yield one series' window dicts in load_windows order.

    Snapshots stream in (window_open, source_at) order; a contract's
    rows are contiguous within its window_open group, so at most one
    window_open's contracts are in flight at once.
    """
    ticks = _series_ticks(store, venue, asset)
    stamps = [stamp for stamp, _ in ticks]
    epoch = (convergence_evaluation.EPOCH_WINDOW_START.isoformat(),)
    with store.connect() as conn:
        ref_expr = (
            "reference_level"
            if "reference_level" in store.database.column_names(
                conn, "rival_convergence_book_snapshots")
            else "NULL AS reference_level")
        cursor = conn.execute(
            "SELECT venue, asset, contract_id, window_open, window_close,"
            " source_at, avg_bid, avg_ask, fee_rate,"
            f" {ref_expr}, book_sha256"
            " FROM rival_convergence_book_snapshots"
            " WHERE venue=? AND asset=? AND window_open>=?"
            " ORDER BY window_open, source_at",
            (venue, asset, epoch[0]))
        groups: dict[str, dict] = {}
        carried: dict[str, float] = {}
        current_open: object = None

        def _flush():
            for key, window in groups.items():
                if key in carried:
                    window["strike"] = carried[key]
                yield window
            groups.clear()
            carried.clear()

        while chunk := cursor.fetchmany(_FETCH_CHUNK):
            for raw in chunk:
                record = dict(raw)
                if current_open is None:
                    current_open = record["window_open"]
                elif record["window_open"] != current_open:
                    yield from _flush()
                    current_open = record["window_open"]
                key = str(record["contract_id"])
                window = groups.get(key)
                if window is None:
                    window = _build_window(
                        record, venue=venue, asset=asset, aux=aux,
                        recording_info=recording_info, ticks=ticks,
                        stamps=stamps)
                    if window is None:
                        continue
                    groups[key] = window
                window["snapshots"].append(record)
                snapshot_ref = convergence_evaluation._snapshot_reference(
                    record.get("reference_level"))
                if snapshot_ref is not None and key not in carried:
                    carried[key] = snapshot_ref
        yield from _flush()


def _evaluate_venue_stream(windows, *, venue: str,
                           extension_used: bool = False) -> dict:
    """_evaluate_venue's fold over a streamed window iterable.

    The per-window body, exclusion order and verdict assembly are the
    frozen evaluator's own; only the window supply differs (a stream
    instead of a materialized list), and the venue's window count is
    tallied as the stream passes.
    """
    fv = fair_value_evaluation
    window_exclusions = {r: 0 for r in fv.WINDOW_EXCLUSION_REASONS}
    observation_exclusions = {r: 0 for r in fv.OBSERVATION_EXCLUSION_REASONS}
    primary: list[dict] = []
    secondary: list[dict] = []
    evaluated_windows = 0
    recording_days = 0
    windows_seen = 0
    for window in windows:
        windows_seen += 1
        recording_days = max(
            recording_days, int(window.get("recording_days") or 0))
        opened, close = window["window_open"], window["window_close"]
        first_full = window.get("recording_first_full_start")
        last_tick = window.get("recording_last_tick")
        if (first_full is None or last_tick is None
                or opened < first_full
                or close > last_tick + timedelta(
                    seconds=fv.VOL_GAP_SECONDS)):
            window_exclusions["outside_recording"] += 1
            continue
        if window.get("strike") is None:
            window_exclusions["strike_unavailable"] += 1
            continue
        if window.get("settlement") is None:
            window_exclusions["settlement_unavailable"] += 1
            continue
        if not window.get("index_ticks"):
            window_exclusions["index_missing"] += 1
            continue
        before = len(primary)
        for offset in fv.PRIMARY_OFFSETS:
            obs = fv._observe(
                window, offset,
                observation_exclusions=observation_exclusions)
            if obs is not None:
                primary.append(obs)
        if len(primary) > before:
            evaluated_windows += 1
        obs = fv._observe(
            window, fv.SECONDARY_OFFSET,
            observation_exclusions=observation_exclusions)
        if obs is not None:
            secondary.append(obs)

    primary_score = fv._score(primary)
    calls = primary_score["calls"]["n"]
    need_days = fv.MIN_RECORDING_DAYS + (
        fv.EXTENSION_DAYS if extension_used else 0)
    floors = {
        "recording_days": {"have": recording_days, "need": need_days},
        "evaluated_windows": {"have": evaluated_windows,
                              "need": fv.MIN_EVALUATED_WINDOWS},
        "triggered_calls": {"have": calls, "need": fv.MIN_TRIGGERED_CALLS},
        "extension_used": extension_used,
    }
    mature = (recording_days >= need_days
              and evaluated_windows >= fv.MIN_EVALUATED_WINDOWS
              and calls >= fv.MIN_TRIGGERED_CALLS)
    legs = None
    status, verdict = "ACCRUAL", None
    if mature:
        halves = primary_score["chronological_halves"] or {}
        ci = primary_score["delta_log_loss_ci95"] or {}
        legs = {
            "paired_log_loss": bool(
                primary_score["delta_log_loss"] is not None
                and primary_score["delta_log_loss"] < 0
                and ci.get("upper") is not None and ci["upper"] < 0),
            "paired_brier": bool(
                primary_score["delta_brier"] is not None
                and primary_score["delta_brier"] <= fv.PASS_BRIER),
            "both_halves_log_loss": bool(
                (halves.get("first_delta_log_loss") or 0.0) < 0
                and (halves.get("second_delta_log_loss") or 0.0) < 0),
            "both_halves_call_net": bool(
                halves.get("first_call_mean_net") is not None
                and halves["first_call_mean_net"] > 0
                and halves.get("second_call_mean_net") is not None
                and halves["second_call_mean_net"] > 0),
        }
        if all(legs.values()):
            status, verdict = "EVALUATED", "PASS"
        elif (not extension_used
              and not legs["paired_brier"]
              and primary_score["delta_brier"] is not None
              and fv.BORDERLINE_BRIER_LOW <= primary_score["delta_brier"]
              < fv.BORDERLINE_BRIER_HIGH
              and legs["paired_log_loss"] and legs["both_halves_log_loss"]
              and legs["both_halves_call_net"]):
            status, verdict = "BORDERLINE_EXTENSION", None
        else:
            status, verdict = "EVALUATED", "KILL"
    return {
        "status": status,
        "verdict": verdict,
        "floors": floors,
        "legs": legs,
        "coverage": {
            "windows_seen": windows_seen,
            "evaluated_windows": evaluated_windows,
            "primary_observations": len(primary),
            "secondary_observations": len(secondary),
            "window_exclusions": window_exclusions,
            "observation_exclusions": observation_exclusions,
        },
        "primary": primary_score,
        "secondary_t840": fv._score(secondary),
        "per_asset": {
            asset: fv._score([o for o in primary if o["asset"] == asset])
            for asset in fv.ASSETS
        },
        "margin_sensitivity": fv._margin_sensitivity(primary),
    }


def _fair_value_report(venues: dict, now: datetime) -> dict:
    """evaluate_fair_value's wrapper dict over streamed venue folds."""
    fv = fair_value_evaluation
    return {
        "schema": "rival-fair-value-evaluation-v1",
        "evaluated_at": now.astimezone(UTC).isoformat(),
        "read_only": True,
        "real_money_orders": 0,
        "frozen_criteria": {
            "window_seconds": fv.WINDOW_SECONDS,
            "primary_offsets": list(fv.PRIMARY_OFFSETS),
            "secondary_offset": fv.SECONDARY_OFFSET,
            "checkpoint_tolerance_seconds": fv.CHECKPOINT_TOLERANCE_SECONDS,
            "vol_lookback_seconds": fv.VOL_LOOKBACK_SECONDS,
            "vol_gap_seconds": fv.VOL_GAP_SECONDS,
            "safety_margin": fv.SAFETY_MARGIN,
            "buffer_floor": fv.BUFFER_FLOOR,
            "min_recording_days": fv.MIN_RECORDING_DAYS,
            "min_evaluated_windows": fv.MIN_EVALUATED_WINDOWS,
            "min_triggered_calls": fv.MIN_TRIGGERED_CALLS,
            "pass_brier": fv.PASS_BRIER,
            "borderline_brier": [fv.BORDERLINE_BRIER_LOW,
                                  fv.BORDERLINE_BRIER_HIGH],
            "extension_days": fv.EXTENSION_DAYS,
        },
        "venues": venues,
    }


class _LateWindowFold:
    """collect_observations + the Calls-feed window set, streamed.

    Mirrors late_window_evaluation.collect_observations' per-window
    filter order and exclusion counting over the same window stream
    the fair-value fold consumes. The Calls-feed set retains only
    what live_grading._late_window_recent_calls can read back: full
    window dicts for the handful of recent unsettled windows an open
    call can be extracted from, and small per-window metadata for a
    window whose observation the graded join looks up (a call
    window, or a later duplicate of one, so the join's last-wins
    result is unchanged). Every other window is never read by the
    feed, so it is not retained.
    """

    def __init__(self, now: datetime) -> None:
        self._now = now
        self.observations: list[dict] = []
        self.exclusions: dict = {}
        self.windows_for_calls: list[dict] = []
        self._call_keys: set[str] = set()
        self._open_cutoff = now - live_grading.OPEN_CALL_LOOKBACK
        self._offset = timedelta(
            seconds=late_window_evaluation.CHECKPOINT_OFFSET)

    def add(self, window: dict) -> None:
        if window.get("venue") != late_window_evaluation.VENUE:
            return
        opened = window["window_open"]
        # collect_observations, transcribed filter order.
        exc = self.exclusions
        opened_check = opened
        if opened_check.tzinfo is None:
            opened_check = opened_check.replace(tzinfo=UTC)
        obs = None
        if (opened_check + self._offset
                < late_window_evaluation.REGISTRATION_EPOCH):
            exc["pre_epoch"] = exc.get("pre_epoch", 0) + 1
        elif window.get("settlement") is None:
            exc["settlement_unavailable"] = (
                exc.get("settlement_unavailable", 0) + 1)
        elif window.get("strike") is None:
            exc["strike_unavailable"] = (
                exc.get("strike_unavailable", 0) + 1)
        else:
            obs = fair_value_evaluation._observe(
                window, late_window_evaluation.CHECKPOINT_OFFSET,
                observation_exclusions=_Counter(exc))
            if obs is not None:
                self.observations.append(obs)
        # Calls-feed bookkeeping (see the class docstring: only the
        # entries the feed's reader can reach are retained).
        if (window.get("settlement") is None
                and opened >= self._open_cutoff
                and opened + self._offset <= self._now):
            self.windows_for_calls.append(window)
        elif (obs is not None and obs.get("call_side") is not None) \
                or window["contract_id"] in self._call_keys:
            if obs is not None and obs.get("call_side") is not None:
                self._call_keys.add(window["contract_id"])
            self.windows_for_calls.append({
                "venue": window["venue"],
                "contract_id": window["contract_id"],
                "asset": window["asset"],
                "window_open": opened,
                "window_close": window["window_close"],
                "strike": window.get("strike"),
                "settlement": window.get("settlement"),
                "snapshots": [],
                "index_ticks": [],
            })


class _Counter:
    """Counter-shaped view over a plain dict for _observe's counts.

    fair_value_evaluation._observe increments
    ``observation_exclusions[reason]``; collect_observations passes a
    collections.Counter (missing keys start at 0). This adapter keeps
    the lean fold's exclusions a plain dict with the same semantics.
    """

    def __init__(self, backing: dict) -> None:
        self._backing = backing

    def __getitem__(self, key):
        return self._backing.get(key, 0)

    def __setitem__(self, key, value):
        self._backing[key] = value


class _LateWindowCoreFold:
    """collect_observations for the refined-core test, streamed.

    Transcribes late_window_core_evaluation.collect_observations'
    filter order and exclusion counting over the same window stream
    the parent fold consumes -- the parent's collection discipline
    with the core epoch in the epoch slot. Retains only the (small)
    observation dicts -- no window dicts, no Calls-feed bookkeeping;
    the core test has no live-calls surface.
    """

    def __init__(self) -> None:
        self.observations: list[dict] = []
        self.exclusions: dict = {}
        self._offset = timedelta(
            seconds=late_window_evaluation.CHECKPOINT_OFFSET)

    def add(self, window: dict) -> None:
        if window.get("venue") != late_window_evaluation.VENUE:
            return
        exc = self.exclusions
        opened = window["window_open"]
        opened_check = opened
        if opened_check.tzinfo is None:
            opened_check = opened_check.replace(tzinfo=UTC)
        if (opened_check + self._offset
                < late_window_core_evaluation.REGISTRATION_EPOCH):
            exc["pre_epoch"] = exc.get("pre_epoch", 0) + 1
            return
        if window.get("settlement") is None:
            exc["settlement_unavailable"] = (
                exc.get("settlement_unavailable", 0) + 1)
            return
        if window.get("strike") is None:
            exc["strike_unavailable"] = exc.get("strike_unavailable", 0) + 1
            return
        obs = fair_value_evaluation._observe(
            window, late_window_evaluation.CHECKPOINT_OFFSET,
            observation_exclusions=_Counter(exc))
        if obs is not None:
            self.observations.append(obs)


def _late_window_block_stream(fold: _LateWindowFold,
                              now: datetime) -> dict:
    """_late_window_block's assembly over the streamed fold.

    The verdict state machine is the frozen grade_late_window itself;
    the block shaping mirrors live_grading._late_window_block.
    """
    lw = late_window_evaluation
    report = lw.grade_late_window(
        fold.observations, now=now, exclusions=fold.exclusions)
    standing = report["standing"]
    floors = report["floors"]
    mean_net = standing.get("mean_net")
    ci = standing.get("mean_net_ci95") or {}
    first = standing.get("first_half_mean_net")
    second = standing.get("second_half_mean_net")
    legs = {
        "mean_net_per_call": {
            "value": live_grading._round(mean_net, 4), "ci95": ci,
            "passing_now": bool(
                mean_net is not None and mean_net > 0
                and ci.get("lower") is not None and ci["lower"] > 0),
            "rule": "mean net per call > 0 with the day-cluster 95% "
                    "CI entirely above 0"},
        "both_halves_net": {
            "first": live_grading._round(first, 4),
            "second": live_grading._round(second, 4),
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
            "value": live_grading._round(standing.get("adverse_share"), 4),
            "bar": lw.ADVERSE_MAX,
            "passing_now": bool(frozen_legs["adverse_share_within_cap"]),
            "rule": "share of calls at or below the adverse net "
                    "threshold stays within the registered cap"}
    preliminary = bool(standing.get("preliminary"))
    deadline = lw.ACCRUAL_DEADLINE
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
    try:
        block["recent_calls"] = live_grading._late_window_recent_calls(
            fold.windows_for_calls, fold.observations, now)
    except Exception:  # noqa: BLE001 - display surface, never the block
        _LOG.exception("RivaL late-window calls feed unavailable")
    return block


def evaluate_late_window_stream(store, now: datetime) -> dict:
    """The frozen late-window report over the streamed window supply.

    Returns exactly the report dict
    ``late_window_evaluation.evaluate_late_window(load_windows(store))``
    produces -- the verdict state machine is the frozen
    ``grade_late_window`` itself, fed by the streamed fold's
    observations -- computed with bounded memory (one asset series'
    windows in flight at a time), so the daily evaluator can run
    inside the memory-capped Worker container. Only Polymarket series
    stream: the frozen collector skips every other venue uncounted.
    """
    fold = _LateWindowFold(now)
    aux = _fv_aux_maps(store)
    recording_info = _recording_info(store)
    for asset in fair_value_evaluation.ASSETS:
        for window in _stream_series_windows(
                store, venue="polymarket", asset=asset, aux=aux,
                recording_info=recording_info):
            fold.add(window)
    return late_window_evaluation.grade_late_window(
        fold.observations, now=now, exclusions=fold.exclusions)


def evaluate_late_window_core_stream(store, now: datetime) -> dict:
    """The refined-core report over the streamed window supply.

    Returns exactly the report dict
    ``late_window_core_evaluation.evaluate_late_window_core(
    load_windows(store))`` produces -- the registered
    ``grade_late_window_core`` state machine fed by the streamed
    fold's observations -- computed with bounded memory (one asset
    series' windows in flight at a time), so the daily evaluator can
    run inside the memory-capped Worker container. Only Polymarket
    series stream: the collector skips every other venue uncounted.
    """
    fold = _LateWindowCoreFold()
    aux = _fv_aux_maps(store)
    recording_info = _recording_info(store)
    for asset in fair_value_evaluation.ASSETS:
        for window in _stream_series_windows(
                store, venue="polymarket", asset=asset, aux=aux,
                recording_info=recording_info):
            fold.add(window)
    return late_window_core_evaluation.grade_late_window_core(
        fold.observations, now=now, exclusions=fold.exclusions)


# ---------------------------------------------------------------------------
# Convergence streaming load + fold.
# ---------------------------------------------------------------------------

def _convergence_aux_maps(store) -> tuple[dict, dict]:
    """load_windows' reference joins, restricted to epoch contracts."""
    conv = convergence_evaluation
    epoch = (conv.EPOCH_WINDOW_START.isoformat(),
             conv.ACCRUAL_DEADLINE.isoformat())
    epoch_ids = (
        "SELECT DISTINCT contract_id FROM rival_convergence_book_snapshots"
        " WHERE window_open>=? AND window_open<?")
    kalshi_refs: dict[str, float] = {}
    pm_refs: dict[str, float] = {}
    with store.connect() as conn:
        if fair_value_evaluation._table_exists(
                store, conn, "rival_kalshi_updown"):
            for row in conn.execute(
                    "SELECT ticker, open_reference FROM rival_kalshi_updown"
                    " WHERE open_reference IS NOT NULL"
                    f" AND ticker IN ({epoch_ids})", epoch).fetchall():
                kalshi_refs[str(row["ticker"])] = float(
                    row["open_reference"])
        for table in ("rival_poly_oracle_observations",
                      "rival_polymarket_ai_calls"):
            if not fair_value_evaluation._table_exists(store, conn, table):
                continue
            for row in conn.execute(
                    f"SELECT slug, evidence_json FROM {table}"
                    f" WHERE slug IN ({epoch_ids})", epoch).fetchall():
                slug = str(row["slug"])
                if slug not in pm_refs:
                    value = conv._reference_from_evidence(
                        row["evidence_json"])
                    if value is not None:
                        pm_refs[slug] = value
        if fair_value_evaluation._table_exists(
                store, conn, "rival_convergence_reference_levels"):
            for row in conn.execute(
                    "SELECT venue, contract_id, reference_level"
                    " FROM rival_convergence_reference_levels"
                    f" WHERE contract_id IN ({epoch_ids})", epoch).fetchall():
                value = conv._snapshot_reference(row["reference_level"])
                if value is None:
                    continue
                if row["venue"] == "polymarket":
                    pm_refs[str(row["contract_id"])] = value
                elif row["venue"] == "kalshi":
                    kalshi_refs[str(row["contract_id"])] = value
    return kalshi_refs, pm_refs


def _stream_convergence_windows(store, asset: str | None = None):
    """Yield load_windows' window dicts one (asset, window) at a time.

    With ``asset`` set, only that asset's windows stream. Without it,
    the stream chains one shard per asset: the asset list is read in
    the database's own ordering, so the chained shards reproduce
    load_windows' (asset, window_open) window order exactly, while
    each shard's snapshot query is a fraction of the full read --
    which bounds the result the database driver holds at any moment
    and lets the fold run inside the memory-capped Worker container
    as well as in the bot.

    Rows stream in the loader's own order (asset, window_open, venue,
    source_at); each group is folded with the loader's per-row rules
    (join refs per row, first snapshot-carried ref per venue wins and
    outranks the joins) and released before the next group starts.
    """
    conv = convergence_evaluation
    epoch = (conv.EPOCH_WINDOW_START.isoformat(),
             conv.ACCRUAL_DEADLINE.isoformat())
    if asset is None:
        with store.connect() as conn:
            assets = [str(row["asset"]) for row in conn.execute(
                "SELECT DISTINCT asset"
                " FROM rival_convergence_book_snapshots"
                " WHERE window_open>=? AND window_open<?"
                " ORDER BY asset", epoch).fetchall()]
        for shard_asset in assets:
            yield from _stream_convergence_windows(
                store, asset=shard_asset)
        return
    kalshi_refs, pm_refs = _convergence_aux_maps(store)
    with store.connect() as conn:
        ref_expr = (
            "reference_level"
            if "reference_level" in store.database.column_names(
                conn, "rival_convergence_book_snapshots")
            else "NULL AS reference_level")
        asset_clause = " AND asset=?" if asset is not None else ""
        cursor = conn.execute(
            "SELECT venue, asset, contract_id, window_open, source_at,"
            " received_at, best_bid, best_ask, avg_bid, avg_ask, fee_rate,"
            f" {ref_expr}, book_sha256"
            " FROM rival_convergence_book_snapshots"
            " WHERE window_open>=? AND window_open<?" + asset_clause +
            " ORDER BY asset, window_open, venue, source_at",
            epoch + ((asset,) if asset is not None else ()))
        group_key: tuple | None = None
        window: dict | None = None
        carried: dict[str, float] = {}

        def _finish():
            nonlocal window, carried
            if window is None:
                return None
            done = window
            if carried.get("pm") is not None:
                done["pm_reference"] = carried["pm"]
            if carried.get("kalshi") is not None:
                done["kalshi_reference"] = carried["kalshi"]
            window = None
            carried = {}
            if done["window_open"] is None:
                return None
            return done

        while chunk := cursor.fetchmany(_FETCH_CHUNK):
            for raw in chunk:
                record = dict(raw)
                key = (str(record["asset"]), str(record["window_open"]))
                if key != group_key:
                    finished = _finish()
                    if finished is not None:
                        yield finished
                    group_key = key
                    window = {
                        "asset": key[0],
                        "window_open": conv._parse_time(
                            record["window_open"]),
                        "pm_snapshots": [], "kalshi_snapshots": [],
                        "pm_reference": None, "kalshi_reference": None,
                    }
                snapshot_ref = conv._snapshot_reference(
                    record.get("reference_level"))
                if record["venue"] == "polymarket":
                    window["pm_snapshots"].append(record)
                    if snapshot_ref is not None:
                        carried.setdefault("pm", snapshot_ref)
                    ref = pm_refs.get(str(record["contract_id"]))
                    if ref is not None:
                        window["pm_reference"] = ref
                elif record["venue"] == "kalshi":
                    window["kalshi_snapshots"].append(record)
                    if snapshot_ref is not None:
                        carried.setdefault("kalshi", snapshot_ref)
                    ref = kalshi_refs.get(str(record["contract_id"]))
                    if ref is not None:
                        window["kalshi_reference"] = ref
        finished = _finish()
        if finished is not None:
            yield finished


def evaluate_convergence_stream(store, now: datetime) -> dict:
    """evaluate_windows' fold + report assembly over streamed windows."""
    import math

    from parlay_bot.perpetuals.convergence_quotes import (
        ENTRY_OFFSET_SECONDS,
        EXIT_OFFSET_SECONDS,
        select_checkpoint,
    )
    from parlay_bot.perpetuals.kalshi_updown import kalshi_fee  # noqa: F401
    from parlay_bot.perpetuals.polymarket_learning import polymarket_fee

    conv = convergence_evaluation
    clock = now.astimezone(UTC)
    exclusions = {reason: 0 for reason in conv.EXCLUSION_REASONS}
    checkpoint_missing = {"pm_entry": 0, "kalshi_entry": 0, "pm_exit": 0}
    trades: list[dict] = []
    non_trigger = 0
    secondary_line_triggers = 0
    paired = 0
    with_entry_and_exit = 0
    kalshi_ages: list[float] = []
    strike_divergences: list[float] = []
    fee_verified = 0
    fee_seen = 0
    windows_seen = 0

    for window in _stream_convergence_windows(store):
        windows_seen += 1
        asset = str(window.get("asset") or "")
        opened = window["window_open"].astimezone(UTC)
        pm_rows = list(window.get("pm_snapshots") or [])
        kalshi_rows = list(window.get("kalshi_snapshots") or [])
        if pm_rows and kalshi_rows:
            paired += 1
        pm_ref = window.get("pm_reference")
        kalshi_ref = window.get("kalshi_reference")
        if (pm_ref is None or kalshi_ref is None
                or not math.isfinite(pm_ref) or not math.isfinite(kalshi_ref)
                or pm_ref <= 0 or kalshi_ref <= 0):
            exclusions["strike_unavailable"] += 1
            continue
        divergence = abs(pm_ref - kalshi_ref) / ((pm_ref + kalshi_ref) / 2)
        strike_divergences.append(divergence)
        if divergence > conv.STRIKE_ALIGNMENT_TOLERANCE_REL:
            exclusions["strike_divergence"] += 1
            continue
        pm_entry = select_checkpoint(
            pm_rows, window_open=opened,
            offset_seconds=ENTRY_OFFSET_SECONDS)
        kalshi_entry = select_checkpoint(
            kalshi_rows, window_open=opened,
            offset_seconds=ENTRY_OFFSET_SECONDS)
        pm_exit = select_checkpoint(
            pm_rows, window_open=opened,
            offset_seconds=EXIT_OFFSET_SECONDS)
        missing = False
        if pm_entry is None:
            checkpoint_missing["pm_entry"] += 1
            missing = True
        if kalshi_entry is None:
            checkpoint_missing["kalshi_entry"] += 1
            missing = True
        if pm_exit is None:
            checkpoint_missing["pm_exit"] += 1
            missing = True
        if missing:
            exclusions["missing_snapshot"] += 1
            continue
        with_entry_and_exit += 1
        age = conv._kalshi_book_age_seconds(kalshi_rows, kalshi_entry, opened)
        kalshi_ages.append(age)
        if age > conv.KALSHI_REFERENCE_STALE_SECONDS:
            exclusions["stale_kalshi_reference"] += 1
            continue
        if (kalshi_entry.get("best_bid") is None
                or kalshi_entry.get("best_ask") is None):
            exclusions["missing_snapshot"] += 1
            checkpoint_missing["kalshi_entry"] += 1
            continue
        if pm_entry.get("avg_ask") is None:
            exclusions["unfillable_leg"] += 1
            continue
        kalshi_mid = (float(kalshi_entry["best_bid"])
                      + float(kalshi_entry["best_ask"])) / 2
        entry_ask = float(pm_entry["avg_ask"])
        gap = kalshi_mid - entry_ask
        if gap > conv.SECONDARY_FEE_ONLY_GAP:
            secondary_line_triggers += 1
        if gap <= conv.TRIGGER_GAP:
            non_trigger += 1
            continue
        fee_seen += 1
        entry_rate = pm_entry.get("fee_rate")
        if entry_rate is None:
            exclusions["fee_unverified"] += 1
            continue
        fee_verified += 1
        if pm_exit.get("avg_bid") is None:
            exclusions["unfillable_leg"] += 1
            continue
        exit_rate = pm_exit.get("fee_rate")
        if exit_rate is None:
            exit_rate = entry_rate
        exit_bid = float(pm_exit["avg_bid"])
        fee_entry = polymarket_fee(entry_ask, float(entry_rate))
        fee_exit = polymarket_fee(exit_bid, float(exit_rate))
        pnl = exit_bid - entry_ask - fee_entry - fee_exit
        trades.append({
            "asset": asset, "window_open": opened,
            "pnl_per_contract": pnl,
            "entry_cost_per_contract": entry_ask + fee_entry,
            "gap": gap, "kalshi_mid": kalshi_mid,
            "kalshi_reference_fee": conv.kalshi_reference_fee(kalshi_mid),
            "kalshi_book_age_seconds": age,
            "strike_divergence_rel": divergence,
        })

    pooled = conv._summarise(trades)
    per_asset = {
        asset: conv._summarise([t for t in trades if t["asset"] == asset])
        for asset in conv.ASSETS
    }
    post_fee_change = conv._summarise(
        [t for t in trades if t["window_open"] > conv.FEE_CHANGE_AT])
    n = pooled["n"]
    days = pooled["distinct_days"]
    mature = n >= conv.MIN_TRIGGER_WINDOWS and days >= conv.MIN_DISTINCT_DAYS
    if mature:
        halves = pooled["chronological_halves"] or {}
        passed = (pooled["mean_net_per_contract"] > conv.PASS_MEAN_NET
                  and halves.get("first_mean", 0.0) > 0
                  and halves.get("second_mean", 0.0) > 0)
        verdict = "PASS" if passed else "KILL"
        status = "EVALUATED"
    elif clock > conv.ACCRUAL_DEADLINE:
        verdict = None
        status = "ACCRUAL_FAILED"
    else:
        verdict = None
        status = "ACCRUAL"

    def _dist(values):
        if not values:
            return None
        ordered = sorted(values)
        return {"mean": sum(ordered) / len(ordered),
                "median": ordered[len(ordered) // 2],
                "max": ordered[-1], "n": len(ordered)}

    return {
        "schema": "rival-pm-lag-convergence-evaluation-v1",
        "evaluated_at": clock.isoformat(),
        "status": status,
        "verdict": verdict,
        "read_only": True,
        "real_money_orders": 0,
        "frozen_criteria": {
            "trigger_gap": conv.TRIGGER_GAP,
            "pass_mean_net": conv.PASS_MEAN_NET,
            "min_trigger_windows": conv.MIN_TRIGGER_WINDOWS,
            "min_distinct_days": conv.MIN_DISTINCT_DAYS,
            "clip_shares": conv.CLIP_SHARES,
            "entry_offset_seconds": ENTRY_OFFSET_SECONDS,
            "exit_offset_seconds": EXIT_OFFSET_SECONDS,
            "checkpoint_tolerance_seconds":
                conv.CHECKPOINT_TOLERANCE_SECONDS,
            "accrual_deadline": conv.ACCRUAL_DEADLINE.isoformat(),
            "strike_alignment_tolerance_rel":
                conv.STRIKE_ALIGNMENT_TOLERANCE_REL,
            "kalshi_reference_stale_seconds":
                conv.KALSHI_REFERENCE_STALE_SECONDS,
            "fee_change_at": conv.FEE_CHANGE_AT.isoformat(),
        },
        "coverage": {
            "windows_seen": windows_seen,
            "windows_paired_both_venues": paired,
            "windows_with_entry_and_exit_checkpoints": with_entry_and_exit,
            "checkpoint_missing": checkpoint_missing,
            "exclusions": exclusions,
            "non_trigger_windows": non_trigger,
            "secondary_fee_only_line_triggers": secondary_line_triggers,
            "trigger_windows": n,
            "trigger_distinct_days": days,
            "fee_verified_rate": (fee_verified / fee_seen) if fee_seen else None,
            "kalshi_reference_book_age_seconds": _dist(kalshi_ages),
            "strike_divergence_rel": _dist(strike_divergences),
        },
        "cuts": {
            "pooled": pooled,
            "per_asset": per_asset,
            "post_fee_change_only": post_fee_change,
        },
    }


# ---------------------------------------------------------------------------
# Trigger challengers: the window-fit variants' own per-scope records.
#
# The Desk trigger challengers (S1b + the window-fit variants) record
# into rival_poly_trigger_calls, a ledger no board surface read: the
# variants existed only as database rows. This fold publishes the two
# window-fit variants (owner order 2026-12-03: the fixed 5-minute
# lanes go to the Desk page; winfit60 rides the same fold) as
# live-grading blocks, one block per variant, per-scope aggregates
# computed with the ledger's own grading math (TriggerLedger.summary:
# outcome joined on (slug, condition_id), after-fee net per call from
# the published fee schedule) -- grouped per scope here, never pooled
# across scopes or variants. The base and S1b variants are NOT in
# this fold: the receipt cleaner's test budget (8 blocks) is already
# spoken for, and no surface asked for them.
# ---------------------------------------------------------------------------

_TRIGGER_BOARD_VARIANTS = (
    ("polymarket-desk-trigger-winfit5-v1", "trigger_winfit5",
     "Window-fit trigger — 5-minute scopes (inside RivaL)", 5),
    ("polymarket-desk-trigger-winfit60-v1", "trigger_winfit60",
     "Window-fit trigger — 60-minute scopes (inside RivaL)", 60),
)
_TRIGGER_RECENT_CALLS = 10


def _trigger_net(row, outcome, fee_fns) -> float:
    """One graded trigger call's after-fee net, TriggerLedger.summary's
    exact per-row math."""
    polymarket_fee, polymarket_scheduled_fee_rate = fee_fns
    issued = datetime.fromisoformat(str(row["issued_at"]))
    rate = polymarket_scheduled_fee_rate(
        asset=row["asset"], horizon=int(row["horizon"]), issued_at=issued)
    entry = float(row["entry_price"])
    won = outcome == row["direction"]
    return (1.0 if won else 0.0) - entry - polymarket_fee(entry, rate)


def _trigger_challenger_block(store, *, model: str, block_id: str,
                              title: str, horizon: int) -> dict:
    """One window-fit variant's board block: per-scope graded count,
    wins and after-fee net, plus its most recent calls.

    Rows stream in (asset, horizon) order and fold into per-scope
    counters only -- no call rows are retained beyond the bounded
    recent-calls read.
    """
    from parlay_bot.perpetuals.polymarket_learning import (
        polymarket_fee,
        polymarket_scheduled_fee_rate,
    )

    fee_fns = (polymarket_fee, polymarket_scheduled_fee_rate)
    scopes: dict[str, dict] = {}
    totals = {"issued": 0, "graded": 0, "wins": 0, "net": 0.0}
    recent: list[dict] = []
    with store.connect() as conn:
        for table in ("rival_poly_trigger_calls",
                      "rival_polymarket_ai_outcomes"):
            if not fair_value_evaluation._table_exists(store, conn, table):
                raise LookupError(f"{table} missing")
        for row in fair_value_evaluation._stream_rows(
                conn,
                "SELECT c.asset, c.horizon, c.direction, c.entry_price,"
                " c.issued_at, o.direction AS outcome"
                " FROM rival_poly_trigger_calls c"
                " LEFT JOIN rival_polymarket_ai_outcomes o"
                " ON o.slug=c.slug AND o.condition_id=c.condition_id"
                " WHERE c.model=? ORDER BY c.asset, c.horizon",
                (model,)):
            agg = scopes.setdefault(str(row["asset"]), {
                "issued": 0, "graded": 0, "wins": 0, "net": 0.0})
            agg["issued"] += 1
            totals["issued"] += 1
            outcome = row["outcome"]
            if outcome not in ("UP", "DOWN"):
                continue
            net = _trigger_net(row, outcome, fee_fns)
            agg["graded"] += 1
            agg["wins"] += int(outcome == row["direction"])
            agg["net"] += net
            totals["graded"] += 1
            totals["wins"] += int(outcome == row["direction"])
            totals["net"] += net
        for row in conn.execute(
                "SELECT c.slug, c.asset, c.direction, c.entry_price,"
                " c.reference_price, c.opens_at, c.expires_at,"
                " c.issued_at, c.horizon, o.direction AS outcome"
                " FROM rival_poly_trigger_calls c"
                " LEFT JOIN rival_polymarket_ai_outcomes o"
                " ON o.slug=c.slug AND o.condition_id=c.condition_id"
                " WHERE c.model=? ORDER BY c.issued_at DESC LIMIT ?",
                (model, _TRIGGER_RECENT_CALLS)).fetchall():
            outcome = row["outcome"]
            graded = outcome in ("UP", "DOWN")
            recent.append({
                "call_id": str(row["slug"]),
                "asset": str(row["asset"]),
                "venue": "polymarket",
                "window_open": row["opens_at"],
                "window_close": row["expires_at"],
                "call_at": row["issued_at"],
                "direction": str(row["direction"]).lower(),
                "entry_price": float(row["entry_price"]),
                "target_line": (float(row["reference_price"])
                                if row["reference_price"] is not None
                                else None),
                "status": "graded" if graded else "open",
                "outcome": outcome.lower() if graded else None,
                "won": (outcome == row["direction"]) if graded else None,
                "net_per_call": (
                    live_grading._round(_trigger_net(row, outcome, fee_fns))
                    if graded else None),
            })
    per_asset = {}
    for asset in sorted(scopes):
        agg = scopes[asset]
        mean = agg["net"] / agg["graded"] if agg["graded"] else None
        per_asset[asset] = {
            "n": agg["graded"],
            "calls": agg["issued"],
            "wins": agg["wins"],
            "mean_net": live_grading._round(mean),
            "call_mean_net": live_grading._round(mean),
            "net_sum": live_grading._round(agg["net"]),
        }
    mean_total = totals["net"] / totals["graded"] if totals["graded"] else None
    return {
        "id": block_id,
        "title": title,
        "kind": "trigger_challenger",
        "venue": "polymarket",
        "status": "recorded" if totals["issued"] else "no_records",
        "calls": {
            "n": totals["graded"],
            "mean_net": live_grading._round(mean_total),
            "win_rate": (live_grading._round(
                totals["wins"] / totals["graded"])
                if totals["graded"] else None),
        },
        "observations": totals["issued"],
        "per_asset": per_asset,
        "recent_calls": recent,
        "note": (
            f"Per-scope record of {model} — the window-fit Desk-trigger "
            f"variant running inside RivaL on {horizon}-minute scopes "
            "(shadow challenger; it issues no live calls). Per scope: "
            "n = graded calls, calls = issued, wins, net_sum and "
            "mean_net are after-fee per-call nets in dollars per share, "
            "graded with the trigger ledger's own math. The variant's "
            "own record only — never pooled across scopes, variants, "
            "or with the Desk lanes."),
    }


def _trigger_blocks(store) -> list[dict]:
    """The window-fit variants' blocks; each fails independently to
    read_unavailable, exactly as the other blocks in this section."""
    blocks = []
    for model, block_id, title, horizon in _TRIGGER_BOARD_VARIANTS:
        try:
            blocks.append(_trigger_challenger_block(
                store, model=model, block_id=block_id, title=title,
                horizon=horizon))
        except Exception:  # noqa: BLE001
            _LOG.exception(
                "board feed: trigger challenger block unavailable: %s",
                block_id)
            blocks.append({"id": block_id, "kind": "trigger_challenger",
                           "status": "read_unavailable"})
    return blocks


# ---------------------------------------------------------------------------
# Section assembly: read_live_grading's shape over the streamed folds.
# ---------------------------------------------------------------------------

def _evaluate_fair_value_stream(store, now: datetime,
                                late_fold: _LateWindowFold | None):
    """Stream the fair-value window set once, folding per venue.

    Each venue's series stream straight into its fold (tapped for the
    late-window fold on the way past), so window dicts are released
    series by series and the only retained state is the evaluators'
    observation lists.
    """
    aux = _fv_aux_maps(store)
    recording_info = _recording_info(store)
    venues: dict[str, dict] = {}
    for venue in fair_value_evaluation.VENUES:
        def _series_windows(venue=venue):
            for asset in fair_value_evaluation.ASSETS:
                yield from _stream_series_windows(
                    store, venue=venue, asset=asset, aux=aux,
                    recording_info=recording_info)
        venues[venue] = _evaluate_venue_stream(
            _late_tap(_series_windows(), late_fold, venue), venue=venue)
        live_grading._release_memory()
    return _fair_value_report(venues, now)


def _late_tap(windows, late_fold: _LateWindowFold | None, venue: str):
    for window in windows:
        if late_fold is not None and venue == "polymarket":
            late_fold.add(window)
        yield window


def _late_block_only(store, now: datetime) -> dict:
    """The late-window block computed on its own pass (the fallback
    read_live_grading uses when the shared fair-value load failed)."""
    fold = _LateWindowFold(now)
    aux = _fv_aux_maps(store)
    recording_info = _recording_info(store)
    for asset in fair_value_evaluation.ASSETS:
        for window in _stream_series_windows(
                store, venue="polymarket", asset=asset, aux=aux,
                recording_info=recording_info):
            fold.add(window)
    return _late_window_block_stream(fold, now)


def read_live_grading_lean(store, now: datetime | None = None) -> dict:
    """The live-grading section, identical in shape and content to
    live_grading.read_live_grading, computed with bounded memory.

    Each block fails independently to read_unavailable, exactly as in
    the original assembly.
    """
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    out: dict = {"schema": "rival-live-grading-v1",
                 "computed_at": clock.isoformat(), "tests": [],
                 "completed_tests": []}
    conv_block: dict
    try:
        conv = evaluate_convergence_stream(store, clock)
        conv_block = live_grading._convergence_block(conv, clock)
    except Exception:  # noqa: BLE001
        _LOG.exception("board feed: convergence block unavailable")
        conv_block = {"id": "convergence", "kind": "convergence",
                      "status": "read_unavailable"}
    live_grading._release_memory()
    fv_tests: list[dict] = []
    fv_completed: list[dict] = []
    late_fold = _LateWindowFold(clock)
    fv_ok = True
    try:
        fv = _evaluate_fair_value_stream(store, clock, late_fold)
        for venue in fair_value_evaluation.VENUES:
            block = live_grading._fair_value_block(venue, fv)
            if block["status"] == "EVALUATED" and block["verdict"] is not None:
                fv_completed.append(block)
            else:
                fv_tests.append(block)
    except Exception:  # noqa: BLE001 - one block must not sink the feed
        _LOG.exception("board feed: fair-value blocks unavailable")
        fv_ok = False
        fv_tests.append({"id": "fair_value", "kind": "fair_value",
                         "status": "read_unavailable"})
    live_grading._release_memory()
    late_block: dict
    late_completed = False
    try:
        late = (_late_window_block_stream(late_fold, clock) if fv_ok
                else _late_block_only(store, clock))
        if late["status"] == "EVALUATED" and late["verdict"] is not None:
            late_completed = True
        late_block = late
    except Exception:  # noqa: BLE001
        _LOG.exception("board feed: late-window block unavailable")
        late_block = {"id": "late_window", "kind": "late_window",
                      "status": "read_unavailable"}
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
    out["tests"].extend(_trigger_blocks(store))
    live_grading._release_memory()
    try:
        out["live_model"] = live_grading._live_model_block(store, clock)
    except Exception:  # noqa: BLE001
        out["live_model"] = {"id": "live_model", "status": "read_unavailable"}
    try:
        out["candidates"] = live_grading._candidates_block(store)
    except Exception:  # noqa: BLE001
        out["candidates"] = {"status": "read_unavailable"}
    return out


# ---------------------------------------------------------------------------
# Perp contexts (learning_health_receipt._perp_contexts, transcribed:
# that module cannot be imported here -- it pulls the Discord app).
# ---------------------------------------------------------------------------

def read_contexts_lean(store, now: datetime) -> dict:
    """Per-venue perp market-context census; counts and stamps only."""
    try:
        with store.connect() as conn:
            if not fair_value_evaluation._table_exists(
                    store, conn, "perp_market_contexts"):
                return {"status": "not_initialized", "venues": []}
            rows = conn.execute(
                """SELECT venue, COUNT(*) AS rows_24h,
                          MAX(observed_at) AS latest_observed_at,
                          COUNT(DISTINCT contract || ':' || quote)
                              AS contracts
                   FROM perp_market_contexts
                   WHERE observed_at>=? AND observed_at<=?
                   GROUP BY venue ORDER BY venue""",
                ((now - timedelta(days=1)).isoformat(), now.isoformat()),
            ).fetchall()
        return {
            "status": "recorded" if rows else "no_records",
            "venues": [{
                "venue": row["venue"],
                "rows_24h": int(row["rows_24h"]),
                "contracts": int(row["contracts"]),
                "latest_observed_at": row["latest_observed_at"],
            } for row in rows],
        }
    except Exception:  # noqa: BLE001 - optional section by design
        return {"status": "read_unavailable", "venues": []}


def contexts_stream_block(contexts: dict) -> dict:
    """The stream-shaped contexts block (the one-shot reader's shape)."""
    venues = []
    for row in list(contexts.get("venues") or [])[:12]:
        if isinstance(row, dict) and isinstance(row.get("venue"), str):
            venues.append({
                "venue": row["venue"],
                "rows_24h": row.get("rows_24h"),
                "contracts": row.get("contracts"),
                "latest_observed_at": row.get("latest_observed_at"),
            })
    status = contexts.get("status")
    return {
        "status": status if status in (
            "recorded", "no_records", "not_initialized",
            "read_unavailable") else "read_unavailable",
        "venues": venues,
    }


def read_scopes_payload() -> list[dict]:
    """The paired-score scopes in stream shape (id attached), from
    evidence_score_receipt's own bounded reader."""
    report = evidence_score_receipt.read_scores()
    scopes = []
    for scope in report.get("scopes") or []:
        if not isinstance(scope, dict):
            continue
        asset, horizon = scope.get("asset"), scope.get("horizon")
        if not asset or horizon is None:
            continue
        scopes.append({**scope, "id": f"{asset}|{horizon}"})
    return scopes


# ---------------------------------------------------------------------------
# The feed loop.
# ---------------------------------------------------------------------------

class BoardFeed:
    """One board-feed cycle: compute the blocks, optionally push them.

    With push off (shadow), the cycle only computes and logs the
    payload digest and headline counters -- the in-Worker proof that
    the lean reader runs at a safe footprint before it may publish.
    """

    def __init__(self, store, *, streamer=None, push: bool = False) -> None:
        self._store = store
        self._streamer = streamer
        self._push = bool(push and streamer is not None)
        self.cycles = 0

    def run_cycle(self, now: datetime | None = None) -> dict:
        clock = (now or datetime.now(UTC)).astimezone(UTC)
        section = read_live_grading_lean(self._store, clock)
        contexts = read_contexts_lean(self._store, clock)
        try:
            scopes = read_scopes_payload()
        except Exception:  # noqa: BLE001 - scopes never sink the cycle
            _LOG.exception("board feed: scopes read unavailable")
            scopes = []
        blocks = list(section.get("tests") or []) + list(
            section.get("completed_tests") or [])
        payload = {"live_grading": section, "contexts": contexts,
                   "scopes": scopes}
        digest = canonical_digest(payload)
        pushed = False
        if self._push:
            for block in blocks:
                if isinstance(block, dict) and block.get("id"):
                    self._streamer.emit("live_grading", block=block)
            self._streamer.emit(
                "contexts", block=contexts_stream_block(contexts))
            for scope in scopes:
                self._streamer.emit("scopes", scope=scope)
            pushed = bool(self._streamer.flush_once())
        self.cycles += 1
        rss, peak = _rss_mb()
        summary = {
            "cycle": self.cycles, "digest": digest, "pushed": pushed,
            "blocks": [b.get("id") for b in blocks
                       if isinstance(b, dict)],
            "scopes": len(scopes),
            "rss_mb": rss, "peak_rss_mb": peak,
        }
        _LOG.info("board feed cycle %s", json.dumps(summary, sort_keys=True))
        return summary


def run_forever(store, *, shadow: bool = False) -> None:
    """The Worker's board-feed loop (supervised by the worker main).

    ``shadow`` is the worker supervisor's uniform argument and is not
    used: this loop's modes are governed by its own env flags
    (RIVAL_BOARD_FEED_ENABLED gates the thread's existence in main;
    RIVAL_BOARD_FEED_PUSH gates publication). Without push, cycles are
    compute-and-digest only.
    """
    import time

    push = env_flag(PUSH_ENV)
    streamer = live_stream.build_from_env(spool=False) if push else None
    if push and streamer is None:
        _LOG.warning(
            "board feed: push requested but the live stream is dark "
            "(RIVAL_LIVE_STREAM_ENABLED / RIVAL_STREAM_HMAC_SECRET); "
            "running compute-only")
        push = False
    feed = BoardFeed(store, streamer=streamer, push=push)
    _LOG.info("board feed loop starting (push=%s)", push)
    while True:
        started = time.monotonic()
        try:
            feed.run_cycle()
        except Exception:  # noqa: BLE001 - a failed cycle retries next tick
            _LOG.exception("board feed cycle failed")
        elapsed = time.monotonic() - started
        time.sleep(max(5.0, CYCLE_SECONDS - elapsed))
