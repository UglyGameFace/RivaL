"""N1 forward evaluator (design 2026-11-19, forward amendment 2026-11-19).

Grades the options-implied family on the forward-collected sample:
every Polymarket BTC/ETH Above / Range / Reach / Dip contract recorded
by the hourly threshold-market recorder (PR #722) against the hourly
Deribit options surface (PR #719), labelled by the venue's own
published settlements (``rival_threshold_outcomes``). The criteria are
frozen by the design (section 6-7) as amended for forward collection;
this module implements them, it does not choose them:

- Benchmark: Kou (2002) double-exponential jump-diffusion calibrated
  per hourly surface snapshot in IV space (``kou_model``, the
  family's tested reference implementation), listed European
  calls/puts with expiry <= 45 days, martingale drift off the
  snapshot underlying, r = 0. Terminal probabilities from the
  calibrated CDF; barrier (Reach/Dip) first-passage probabilities by
  Monte Carlo over the remaining life, fixed seed, 5-minute steps,
  step-end monitoring plus the Brownian-bridge crossing correction.
- Wedge = market price - options-implied probability. Conditioned
  sample: |wedge| >= 3pp. Call rule: call the cheap side iff
  |wedge| - fee >= 2pp, fee = coefficient x p x (1 - p) with the
  coefficient read from each snapshot's own recorded feeSchedule
  (``fee_rate``); a snapshot row stating no schedule (NULL fee_rate)
  fails closed -- the observation is excluded and counted, never
  graded on a substituted constant.
- Thinning: at most one call per contract per UTC day (the first
  qualifying observation that day), held to settlement.
- Floors (forward amendment section 3): >= 150 qualifying calls,
  >= 60 distinct contracts contributing conditioned observations,
  >= 25 distinct UTC days (owner-amended 2026-12-15; originally
  >= 30), >= 50 calls in each chronological half
  (halves split at the median conditioned-observation timestamp).
  Floor counts and verdict legs are computed on settled contracts
  only -- the registered sample is settled contracts; unsettled
  pipeline counts are reported separately.
- Owner amendment 2026-12-15: the distinct-UTC-day floor was
  lowered from 30 to 25 by the owner's order, with the costs stated
  to him first (an owner-amended read instead of a registered
  verdict, ~17% fewer independent day-clusters widening the
  accuracy-leg confidence intervals, and a less-settled sample).
  Every other floor and all PASS legs, the borderline and
  NOT-MEASURABLE rules, are unchanged. Any verdict computed under
  this floor is reported labeled: judged under the owner-amended
  25-day floor (2026-12-15).
- PASS legs (all four): (1) conditioned paired delta-log-loss < 0
  with the contract-clustered 95% CI entirely below 0; (2) paired
  delta-Brier <= -0.005; (3) delta-log-loss < 0 in both halves;
  (4) call-subset after-cost mean net > 0 in both halves. Any leg
  fails -> KILL. Borderline: delta-Brier in [-0.005, -0.002) with
  legs 1, 3, 4 passing -> the one registered extension (next 30
  days of contract inceptions) decides; this module reports
  BORDERLINE_EXTENSION and no verdict.
- Discipline: the verdict is computed once, when the floors are
  first met. Below the floors the report carries accrual counts
  only -- no verdict-shaped statistics.

Implementation notes (measured 2026-12-09, build record): the
reference per-observation barrier Monte Carlo cannot grade this
sample (112,915 distinct barrier combinations in the first 20 days;
1.5-6 s per combination locally). The barrier estimator here is a
batched realization of the same estimator: one seeded simulation per
(snapshot, currency) whose bridge-adjusted running extremes are read
off at every barrier/horizon pair of that hour. Per step and path,
the bridge-adjusted maximum is the exact inversion of the
reference's crossing-probability formula (one uniform per path-step
per side, so touch events are nested in the barrier level); jump
draws, step size, path count and seed are the reference's own. The
batch grid uses 5-minute steps throughout (the reference's finer
grid; its 10-minute branch for >16-day horizons is coarser, and the
bridge correction is the mechanism that makes the estimator
step-size robust). Calibration is warm-started per currency from the
previous snapshot's fit, the stage-A pattern; the fit itself is the
reference's.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import UTC, datetime

import numpy as np

from parlay_bot.perpetuals import kou_model

# Frozen constants -- design section 6-7 + forward amendment section 3.
WEDGE_MIN = 0.03
CALL_MARGIN = 0.02
MAX_EXPIRY_DAYS = 45.0
MIN_CALLS = 150
MIN_CONTRACTS = 60
MIN_DAYS = 25  # owner-amended 30 -> 25 on 2026-12-15 (see docstring)
MIN_CALLS_PER_HALF = 50
BRIER_PASS = -0.005
BORDERLINE_HIGH = -0.002
MC_PATHS = 20000
MC_SEED = 12345
MC_CHUNK = 500
YEAR_SECONDS = 365.0 * 24 * 3600
STEP_SECONDS = 5 * 60
EPS = 1e-6  # log-loss clip, the family grader's convention

VENUE = "polymarket"


def _as_utc(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


# ------------------------------------------------------------ calibration
def calibrate_snapshot(rows: list[dict], *, x0=None) -> tuple:
    """Kou-calibrate one (snapshot, currency) surface slice.

    ``rows`` are options-surface rows for one snapshot and currency.
    Returns (params, rmse, n_used, underlying). Raises ValueError on
    a failed fit (the caller excludes and counts the snapshot).
    Stored mark IV is Deribit percent; the family's loading
    convention divides by 100 before calibration.
    """
    snap = _as_utc(rows[0]["snapshot_at"])
    underlying = float(np.median([float(r["underlying_price"]) for r in rows]))
    taus, log_strikes, is_call, ivs = [], [], [], []
    for row in rows:
        tau = (_as_utc(row["expiry_at"]) - snap).total_seconds() / YEAR_SECONDS
        if tau <= 0 or tau > MAX_EXPIRY_DAYS * 86400 / YEAR_SECONDS:
            continue
        taus.append(tau)
        log_strikes.append(math.log(float(row["strike"]) / underlying))
        is_call.append(row["option_type"] == "call")
        ivs.append(float(row["mark_iv"]) / 100.0)
    params, rmse, n_used = kou_model.calibrate(
        np.array(taus), np.array(log_strikes), np.array(is_call, dtype=bool),
        np.array(ivs), x0=x0)
    if not np.all(np.isfinite(params)) or not math.isfinite(rmse):
        raise ValueError("non-finite calibration result")
    return params, rmse, n_used, underlying


# ------------------------------------------------------- barrier estimator
def _bridge_extremes(params, taus, *, seed: int = MC_SEED,
                     n_paths: int = MC_PATHS, chunk: int = MC_CHUNK):
    """Bridge-adjusted running extremes of Kou log-return paths.

    Simulates ``n_paths`` paths on a 5-minute grid and returns a dict
    mapping each requested horizon (years) to (maxima, minima): the
    per-path running maximum / minimum of the bridge-adjusted
    log-return through the first step ending at or after that horizon.
    One uniform per path-step per side inverts the reference's bridge
    crossing formula, so a barrier read-off at any level is the same
    estimator the reference implements per barrier.

    Memory is bounded by the path chunk and the 512-step block, never
    by the horizon: running extremes are kept per path and copied out
    only at the requested horizons. (The first Worker run of this
    evaluator was RAM-killed because an earlier shape stored the
    extremes at every step: 20,000 paths x a 30-day grid x 2 arrays
    is ~2.8 GB in a 362 MB container.)
    """
    sigma, lam, p, eta1, eta2 = (float(v) for v in params)
    zeta = p * eta1 / (eta1 - 1.0) + (1.0 - p) * eta2 / (eta2 + 1.0) - 1.0
    mu = -0.5 * sigma * sigma - lam * zeta
    dt = STEP_SECONDS / YEAR_SECONDS
    if isinstance(taus, (int, float)):
        taus = [taus]
    wanted = sorted({float(t) for t in taus})
    # First step index (0-based) whose end time is >= the horizon.
    capture_at = {max(0, math.ceil(t / dt) - 1): t for t in wanted}
    n_steps = max(capture_at) + 1
    maxima = {t: np.empty(n_paths) for t in wanted}
    minima = {t: np.empty(n_paths) for t in wanted}
    rng = np.random.default_rng(seed)
    block = 512
    var_dt = sigma * sigma * dt
    done = 0
    while done < n_paths:
        m = min(chunk, n_paths - done)
        run_max = np.full(m, -np.inf)
        run_min = np.full(m, np.inf)
        level = np.zeros(m)
        for start in range(0, n_steps, block):
            steps = min(block, n_steps - start)
            z = rng.standard_normal((m, steps))
            x = z * (sigma * math.sqrt(dt)) + mu * dt
            pj = lam * dt
            if pj > 0:
                hit = rng.random((m, steps)) < pj
                if hit.any():
                    up = rng.random((m, steps)) < p
                    mag = np.where(
                        up,
                        rng.exponential(1.0 / eta1, (m, steps)),
                        -rng.exponential(1.0 / eta2, (m, steps)))
                    x = x + np.where(hit, mag, 0.0)
            path = np.cumsum(x, axis=1) + level[:, None]
            prev = np.concatenate(
                [level[:, None], path[:, :-1]], axis=1)
            # Bridge-adjusted step extremes: invert
            # pcross = exp(-2*g0*g1/(sigma^2 dt)) with one uniform.
            with np.errstate(divide="ignore", invalid="ignore"):
                disc_u = ((path - prev) / 2.0) ** 2 - 0.5 * var_dt * np.log(
                    np.maximum(rng.random((m, steps)), 1e-300))
                disc_l = ((path - prev) / 2.0) ** 2 - 0.5 * var_dt * np.log(
                    np.maximum(rng.random((m, steps)), 1e-300))
            mid = (prev + path) / 2.0
            cap = 10.0 * sigma * math.sqrt(dt) + 0.05
            step_max = np.maximum(
                path, mid + np.minimum(np.sqrt(np.maximum(disc_u, 0.0)), cap))
            step_min = np.minimum(
                path, mid - np.minimum(np.sqrt(np.maximum(disc_l, 0.0)), cap))
            block_max = np.maximum.accumulate(
                np.concatenate(
                    [run_max[:, None], step_max], axis=1), axis=1)[:, 1:]
            block_min = np.minimum.accumulate(
                np.concatenate(
                    [run_min[:, None], step_min], axis=1), axis=1)[:, 1:]
            for j in range(steps):
                t = capture_at.get(start + j)
                if t is not None:
                    maxima[t][done:done + m] = block_max[:, j]
                    minima[t][done:done + m] = block_min[:, j]
            run_max = block_max[:, -1]
            run_min = block_min[:, -1]
            level = path[:, -1]
        done += m
    return {t: (maxima[t], minima[t]) for t in wanted}


def barrier_probability(extremes, log_barrier: float, tau: float, *,
                        upper: bool) -> float:
    """Read one first-passage probability off batched extremes."""
    maxima, minima = extremes[float(tau)]
    if upper:
        return float(np.mean(maxima >= log_barrier))
    return float(np.mean(minima <= log_barrier))


# ------------------------------------------------------------- observations
class ObservationBuilder:
    """Incremental observation assembly, one snapshot hour at a time.

    Carries the per-currency calibration warm start across hours
    (the stage-A pattern) and accumulates exclusions and calibration
    statistics. Surface and market rows for one hour are processed
    and released, so a full-sample pass holds one hour in memory.
    """

    def __init__(self, outcomes: dict):
        self.outcomes = outcomes
        self.exclusions: Counter = Counter()
        self.calib_rmse: list[float] = []
        self.calibration_failures = 0
        self.calibrations = 0
        self._warm: dict[str, object] = {}

    def stats(self) -> dict:
        return {
            "calibrations": self.calibrations,
            "calibration_failures": self.calibration_failures,
            "calibration_iv_rmse_mean": (
                float(np.mean(self.calib_rmse)) if self.calib_rmse else None),
        }

    def state_dict(self) -> dict:
        """The builder's full cross-snapshot state, JSON-safe.

        This is everything a later run needs to continue exactly
        where this one stopped: the per-asset calibration warm start
        (float64 parameters; a JSON repr round-trip is exact), the
        exclusion counter, and the calibration statistics inputs.
        """
        return {
            "exclusions": dict(self.exclusions),
            "calibrations": self.calibrations,
            "calibration_failures": self.calibration_failures,
            "calib_rmse": [float(v) for v in self.calib_rmse],
            "warm": {
                asset: [float(v) for v in params]
                for asset, params in self._warm.items()
            },
        }

    def load_state(self, state: dict) -> None:
        """Restore a state produced by :meth:`state_dict` (or folded
        from checkpoint records by :func:`fold_builder_state`)."""
        self.exclusions = Counter(state["exclusions"])
        self.calibrations = int(state["calibrations"])
        self.calibration_failures = int(state["calibration_failures"])
        self.calib_rmse = [float(v) for v in state["calib_rmse"]]
        self._warm = {
            asset: np.array(params, dtype=float)
            for asset, params in state["warm"].items()
        }

    def add_snapshot(self, surface_rows: list[dict],
                     market_rows: list[dict]) -> list[dict]:
        """Observations for one snapshot hour (both assets)."""
        surface: dict[str, list[dict]] = defaultdict(list)
        for row in surface_rows:
            surface[row["currency"]].append(row)
        markets: dict[str, list[dict]] = defaultdict(list)
        for row in market_rows:
            markets[row["asset"]].append(row)
        observations: list[dict] = []
        for asset, rows in sorted(markets.items()):
            observations.extend(
                self._asset_observations(asset, surface.get(asset), rows))
        return observations

    def _asset_observations(self, asset, surface_rows, rows):
        if not surface_rows:
            self.exclusions["surface_missing"] += len(rows)
            return []
        try:
            fitted = calibrate_snapshot(
                surface_rows, x0=self._warm.get(asset))
        except Exception:  # noqa: BLE001 - a failed fit excludes the hour
            self.calibration_failures += 1
            self.exclusions["calibration_failed"] += len(rows)
            return []
        params, _rmse, _n, underlying = fitted
        self._warm[asset] = params
        self.calibrations += 1
        self.calib_rmse.append(_rmse)
        snap = _as_utc(rows[0]["snapshot_at"])
        barrier_rows = []
        terminal: dict[float, list[dict]] = defaultdict(list)
        live_rows = []
        for row in rows:
            tau = (_as_utc(row["end_date"]) - snap).total_seconds() \
                / YEAR_SECONDS
            if tau <= 0:
                self.exclusions["expired_at_snapshot"] += 1
                continue
            if (row["yes_price"] is None
                    or (row["contract_type"] in ("above", "reach", "range")
                        and row["strike_low"] is None)
                    or (row["contract_type"] in ("range", "dip")
                        and row["strike_high"] is None)):
                # The recorder stores rows whose level parse failed;
                # without the fields the observation cannot be priced.
                self.exclusions["missing_fields"] += 1
                continue
            live_rows.append((row, tau))
            if row["contract_type"] in ("reach", "dip"):
                barrier_rows.append((row, tau))
            else:
                terminal[tau].append(row)
        implied: dict[int, float] = {}
        for tau, group in terminal.items():
            moneyness = []
            for row in group:
                moneyness.append(
                    math.log(float(row["strike_low"]) / underlying))
                if row["contract_type"] == "range":
                    moneyness.append(
                        math.log(float(row["strike_high"]) / underlying))
            probs = kou_model.kou_cdf_above(np.array(moneyness), tau, *params)
            i = 0
            for row in group:
                if row["contract_type"] == "above":
                    implied[id(row)] = float(probs[i])
                    i += 1
                else:
                    implied[id(row)] = float(probs[i] - probs[i + 1])
                    i += 2
        if barrier_rows:
            extremes = _bridge_extremes(
                params, [t for _r, t in barrier_rows])
            for row, tau in barrier_rows:
                if row["contract_type"] == "reach":
                    barrier = math.log(float(row["strike_low"]) / underlying)
                    implied[id(row)] = barrier_probability(
                        extremes, barrier, tau, upper=True)
                else:
                    barrier = math.log(float(row["strike_high"]) / underlying)
                    implied[id(row)] = barrier_probability(
                        extremes, barrier, tau, upper=False)
        observations = []
        for row, _tau in live_rows:
            if row["fee_rate"] is None:
                self.exclusions["fee_unavailable"] += 1
                continue
            market_price = float(row["yes_price"])
            prob = float(min(max(implied[id(row)], 0.0), 1.0))
            wedge = market_price - prob
            fee = float(row["fee_rate"]) * market_price * (1.0 - market_price)
            conditioned = abs(wedge) >= WEDGE_MIN
            is_call = conditioned and abs(wedge) - fee >= CALL_MARGIN
            side = None
            entry = None
            if is_call:
                side = "no" if wedge > 0 else "yes"
                entry = (1.0 - market_price) if side == "no" else market_price
            obs = {
                "snapshot_at": snap,
                "day": snap.date().isoformat(),
                "condition_id": row["condition_id"],
                "asset": asset,
                "contract_type": row["contract_type"],
                "market_price": market_price,
                "implied_prob": prob,
                "wedge": wedge,
                "fee": fee,
                "conditioned": conditioned,
                "is_call": is_call,
                "call_side": side,
                "entry_price": entry,
            }
            attach_label_fields(obs, self.outcomes.get(row["condition_id"]))
            observations.append(obs)
        return observations


def build_observations(surface_rows: list[dict], market_rows: list[dict],
                       outcomes: dict) -> tuple[list[dict], dict, dict]:
    """Assemble graded observations from recorder rows (batch form).

    ``outcomes`` maps condition_id -> resolved_yes (bool) or None.
    Groups the rows by snapshot hour and feeds them through
    ``ObservationBuilder`` in time order. Returns (observations,
    exclusions, calibration_stats).
    """
    builder = ObservationBuilder(outcomes)
    surface: dict[object, list[dict]] = defaultdict(list)
    for row in surface_rows:
        surface[_as_utc(row["snapshot_at"])].append(row)
    markets: dict[object, list[dict]] = defaultdict(list)
    for row in market_rows:
        markets[_as_utc(row["snapshot_at"])].append(row)
    observations: list[dict] = []
    for snap in sorted(set(surface) | set(markets)):
        observations.extend(builder.add_snapshot(
            surface.get(snap, []), markets.get(snap, [])))
    return observations, dict(builder.exclusions), builder.stats()


def attach_label_fields(obs: dict, label) -> dict:
    """Attach the settlement-derived fields to an observation.

    ``label`` is the venue-published ``resolved_yes`` for the
    contract, or None while unsettled. This is the single code path
    that derives ``settled`` / ``label`` / ``d_logloss`` /
    ``d_brier`` / ``call_net`` from (implied_prob, market_price,
    call_side, entry_price, fee) — the builder calls it at pricing
    time, and the incremental finalize calls it with the outcomes
    read at finalize time, so both derive bit-identical fields from
    the same persisted inputs.
    """
    obs["settled"] = label is not None
    obs["label"] = (1 if label else 0) if label is not None else None
    if label is None:
        return obs
    y = 1.0 if label else 0.0
    prob = obs["implied_prob"]
    market_price = obs["market_price"]
    obs["d_logloss"] = _logloss(prob, y) - _logloss(market_price, y)
    obs["d_brier"] = (prob - y) ** 2 - (market_price - y) ** 2
    if obs["is_call"]:
        payoff = y if obs["call_side"] == "yes" else 1.0 - y
        obs["call_net"] = payoff - (obs["entry_price"] + obs["fee"])
    return obs


# ------------------------------------------------- incremental checkpoints
# A checkpoint record covers one snapshot hour. It persists the
# label-free observation records in builder emission order plus the
# builder state after that hour, so a later run can (a) resume
# pricing exactly where the last run stopped and (b) finalize the
# grading sample from the records alone, with labels read fresh at
# finalize time. An incremental finalize at time T is therefore the
# full pass run at time T, by construction.

_RECORD_FIELDS = (
    "day", "condition_id", "asset", "contract_type", "market_price",
    "implied_prob", "wedge", "fee", "conditioned", "is_call",
    "call_side", "entry_price",
)


def observation_record(obs: dict) -> dict:
    """The label-free, JSON-safe record persisted for one observation.

    Float64 values round-trip exactly through JSON repr; the
    timestamp is stored as an ISO string that ``_as_utc`` parses back
    to the identical instant.
    """
    record = {"snapshot_at": _as_utc(obs["snapshot_at"]).isoformat()}
    for field in _RECORD_FIELDS:
        record[field] = obs[field]
    return record


def observation_from_record(record: dict, label) -> dict:
    """Rebuild a full observation from its record and a fresh label."""
    obs = {"snapshot_at": _as_utc(record["snapshot_at"])}
    for field in _RECORD_FIELDS:
        obs[field] = record[field]
    return attach_label_fields(obs, label)


def builder_checkpoint(builder: ObservationBuilder,
                       rmse_before: int) -> dict:
    """The per-snapshot builder-state block of a checkpoint record.

    Cumulative counters and the full warm-start map are stored
    verbatim; the calibration RMSE list is stored as only the values
    this snapshot appended (``rmse_before`` is the list length before
    the snapshot ran), so folding the records in order rebuilds the
    builder's exact list.
    """
    state = builder.state_dict()
    return {
        "exclusions": state["exclusions"],
        "calibrations": state["calibrations"],
        "calibration_failures": state["calibration_failures"],
        "calib_rmse_new": state["calib_rmse"][rmse_before:],
        "warm": state["warm"],
    }


def fold_builder_state(records: list[dict]) -> dict:
    """Fold checkpoint records into a builder state (see state_dict).

    The cumulative fields are the last record's; the RMSE list is the
    concatenation of every record's appended values, in order — the
    identical list the uninterrupted builder holds.
    """
    state = {
        "exclusions": {},
        "calibrations": 0,
        "calibration_failures": 0,
        "calib_rmse": [],
        "warm": {},
    }
    for record in records:
        block = record["builder"]
        state["exclusions"] = block["exclusions"]
        state["calibrations"] = block["calibrations"]
        state["calibration_failures"] = block["calibration_failures"]
        state["calib_rmse"].extend(block["calib_rmse_new"])
        state["warm"] = block["warm"]
    return state


def _canonical(value):
    """A JSON-stable rendering of one loaded row value."""
    if isinstance(value, datetime):
        return _as_utc(value).isoformat()
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def snapshot_digest(market_rows: list[dict],
                    surface_rows: list[dict]) -> str:
    """Content digest of one snapshot hour, over the loaded rows.

    Covers every field the evaluator reads, in the order the rows
    were loaded, so any rewrite of a recorded hour — a changed price,
    an added or dropped row — changes the digest. (A pure row
    reordering also changes it: that invalidates conservatively,
    costing a reprice, never correctness.)
    """
    h = hashlib.md5()
    for rows in (market_rows, surface_rows):
        h.update(b"[")
        for row in rows:
            canon = {k: _canonical(v) for k, v in sorted(row.items())}
            h.update(json.dumps(canon, sort_keys=True).encode())
        h.update(b"]")
    return h.hexdigest()


def surviving_prefix(records: list[dict],
                     expected: list[tuple]) -> int:
    """How many leading checkpoint records still match the database.

    ``expected`` is the current stamp list as (snapshot key,
    content digest) in processing order. Records are a prefix of
    that order by construction; the first record whose key or
    digest differs marks a rewritten hour — it and everything after
    it are discarded, because the warm-start state folded from the
    tail depends on the rewritten history.
    """
    keep = 0
    for record, (key, digest) in zip(records, expected):
        if (record["snapshot_at"] != key
                or record.get("digest") != digest):
            break
        keep += 1
    return keep


def sample_from_records(records: list[dict], outcomes: dict) -> dict:
    """The grading sample for checkpoint records + fresh outcomes.

    Feeds the records, in persisted (emission) order, through the
    same SampleAccumulator the full pass feeds — thinning and all
    accumulation happen here, identically.
    """
    acc = SampleAccumulator()
    for record in records:
        for obs_record in record["observations"]:
            acc.add(observation_from_record(
                obs_record, outcomes.get(obs_record["condition_id"])))
    return acc.sample()


def _logloss(p: float, y: float) -> float:
    p = min(max(p, EPS), 1.0 - EPS)
    return -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))


# ------------------------------------------------------------------ grading
def _cluster_boot_ci(deltas: list[float], clusters: list[str], *,
                     n_boot: int = 2000, seed: int = 99) -> list | None:
    """Contract-clustered bootstrap 95% CI for the mean delta."""
    if not deltas:
        return None
    by: dict[str, list[float]] = defaultdict(list)
    for d, c in zip(deltas, clusters):
        by[c].append(d)
    uniq = sorted(by)
    if len(uniq) < 2:
        return None
    rng = np.random.default_rng(seed)
    sums = {u: float(np.sum(by[u])) for u in uniq}
    counts = {u: len(by[u]) for u in uniq}
    means = np.empty(n_boot)
    for b in range(n_boot):
        pick = rng.choice(uniq, size=len(uniq), replace=True)
        total = sum(sums[u] for u in pick)
        n = sum(counts[u] for u in pick)
        means[b] = total / n
    return [float(np.percentile(means, 2.5)),
            float(np.percentile(means, 97.5))]


def _mean(values) -> float | None:
    values = list(values)
    return float(np.mean(values)) if values else None


class SampleAccumulator:
    """Incremental grading sample, fed one observation at a time.

    Keeps only what the verdict state machine reads -- conditioned
    settled deltas with their contract clusters and timestamps, the
    thinned calls, and running sums for the context lines -- so a
    full-sample pass never holds the observation dicts. Thinning is
    incremental: observations must arrive in timestamp order (the
    recorders' natural order, and ``build_observations``' order).
    """

    def __init__(self):
        # (timestamp, d_logloss, d_brier, condition_id)
        self.conditioned: list[tuple] = []
        # (timestamp, call_net)
        self.calls: list[tuple] = []
        self._seen_call_days: set[tuple[str, str]] = set()
        self.total = 0
        self.settled = 0
        self.unsettled_conditioned = 0
        self.unsettled_calls = 0
        self._uncond_ll = 0.0
        self._uncond_br = 0.0
        self._uncond_n = 0
        # (kind, key) -> [n, dlogloss_sum, dbrier_sum] on conditioned
        self.breakdowns: dict[tuple, list] = defaultdict(
            lambda: [0, 0.0, 0.0])

    def add(self, obs: dict) -> None:
        self.total += 1
        if not obs["settled"]:
            if obs["conditioned"]:
                self.unsettled_conditioned += 1
            if obs["is_call"]:
                key = (obs["condition_id"], obs["day"])
                if key not in self._seen_call_days:
                    self._seen_call_days.add(key)
                    self.unsettled_calls += 1
            return
        self.settled += 1
        if not obs["conditioned"]:
            self._uncond_n += 1
            self._uncond_ll += obs["d_logloss"]
            self._uncond_br += obs["d_brier"]
            return
        ts = obs["snapshot_at"]
        self.conditioned.append(
            (ts, obs["d_logloss"], obs["d_brier"], obs["condition_id"]))
        for kind, key in (("type", obs["contract_type"]),
                          ("asset", obs["asset"])):
            cell = self.breakdowns[(kind, key)]
            cell[0] += 1
            cell[1] += obs["d_logloss"]
            cell[2] += obs["d_brier"]
        if obs["is_call"]:
            key = (obs["condition_id"], obs["day"])
            if key not in self._seen_call_days:
                self._seen_call_days.add(key)
                self.calls.append((ts, obs["call_net"]))

    def sample(self) -> dict:
        return {
            "conditioned": list(self.conditioned),
            "calls": list(self.calls),
            "total": self.total,
            "settled": self.settled,
            "unsettled_conditioned": self.unsettled_conditioned,
            "unsettled_calls": self.unsettled_calls,
            "unconditioned": {
                "n": self._uncond_n,
                "dlogloss_mean": (
                    self._uncond_ll / self._uncond_n if self._uncond_n
                    else None),
                "dbrier_mean": (
                    self._uncond_br / self._uncond_n if self._uncond_n
                    else None),
            },
            "breakdowns": {
                f"{kind}:{key}": {
                    "n": cell[0],
                    "dlogloss_mean": cell[1] / cell[0],
                    "dbrier_mean": cell[2] / cell[0],
                }
                for (kind, key), cell in sorted(self.breakdowns.items())
            },
        }


def summarize_observations(observations: list[dict]) -> dict:
    """The grading sample for a batch of observation dicts."""
    acc = SampleAccumulator()
    for obs in sorted(observations, key=lambda o: o["snapshot_at"]):
        acc.add(obs)
    return acc.sample()


def grade_sample(sample: dict, *, now: datetime,
                 exclusions: dict | None = None,
                 calibration: dict | None = None) -> dict:
    """The registered verdict state machine over a grading sample.

    Below the floors: ACCRUAL with counts only. At the floors: the
    four frozen legs decide PASS / KILL, or BORDERLINE_EXTENSION
    under the one registered borderline rule.
    """
    conditioned = sample["conditioned"]
    calls = sample["calls"]
    contracts = {c[3] for c in conditioned}
    days = sorted({c[0].date().isoformat() for c in conditioned})
    if conditioned:
        ordered_ts = sorted(c[0] for c in conditioned)
        median = ordered_ts[len(ordered_ts) // 2]
    else:
        median = None
    first = [c for c in conditioned if median is not None and c[0] <= median]
    second = [c for c in conditioned if median is not None and c[0] > median]
    first_calls = [c for c in calls if median is not None and c[0] <= median]
    second_calls = [c for c in calls if median is not None and c[0] > median]
    floors = {
        "calls": {"have": len(calls), "need": MIN_CALLS},
        "contracts": {"have": len(contracts), "need": MIN_CONTRACTS},
        "distinct_days": {"have": len(days), "need": MIN_DAYS},
        "calls_first_half": {"have": len(first_calls),
                             "need": MIN_CALLS_PER_HALF},
        "calls_second_half": {"have": len(second_calls),
                              "need": MIN_CALLS_PER_HALF},
    }
    floors_met = all(f["have"] >= f["need"] for f in floors.values())
    report: dict = {
        "status": "ACCRUAL",
        "verdict": None,
        "test": "n1-forward",
        "venue": VENUE,
        "evaluated_observations": sample["total"],
        "settled_observations": sample["settled"],
        "conditioned_observations": len(conditioned),
        "calls": len(calls),
        "distinct_contracts": len(contracts),
        "distinct_days": len(days),
        "floors": floors,
        "exclusions": exclusions or {},
        "calibration": calibration or {},
        "pipeline": {
            "unsettled_conditioned": sample["unsettled_conditioned"],
            "unsettled_calls": sample["unsettled_calls"],
        },
    }
    if not floors_met:
        return report
    deltas_ll = [c[1] for c in conditioned]
    deltas_br = [c[2] for c in conditioned]
    clusters = [c[3] for c in conditioned]
    ci = _cluster_boot_ci(deltas_ll, clusters)
    d_ll = _mean(deltas_ll)
    d_br = _mean(deltas_br)
    half_ll = [_mean([c[1] for c in first]), _mean([c[1] for c in second])]
    half_net = [_mean([c[1] for c in first_calls]),
                _mean([c[1] for c in second_calls])]
    legs = {
        "dlogloss_negative_ci_below_zero": bool(
            d_ll is not None and d_ll < 0 and ci is not None and ci[1] < 0),
        "dbrier_at_most_minus_0_005": bool(
            d_br is not None and d_br <= BRIER_PASS),
        "dlogloss_negative_both_halves": bool(
            half_ll[0] is not None and half_ll[0] < 0
            and half_ll[1] is not None and half_ll[1] < 0),
        "call_net_positive_both_halves": bool(
            half_net[0] is not None and half_net[0] > 0
            and half_net[1] is not None and half_net[1] > 0),
    }
    report["metrics"] = {
        "dlogloss_mean": d_ll,
        "dlogloss_ci_contract_clustered": ci,
        "dbrier_mean": d_br,
        "dlogloss_halves": half_ll,
        "call_net_halves": half_net,
        "call_net_mean": _mean([c[1] for c in calls]),
    }
    report["context"] = {
        "unconditioned": sample["unconditioned"],
        "breakdowns": sample["breakdowns"],
    }
    report["legs"] = legs
    if (d_br is not None and BRIER_PASS <= d_br < BORDERLINE_HIGH
            and legs["dlogloss_negative_ci_below_zero"]
            and legs["dlogloss_negative_both_halves"]
            and legs["call_net_positive_both_halves"]):
        report["status"] = "BORDERLINE_EXTENSION"
        return report
    report["verdict"] = "PASS" if all(legs.values()) else "KILL"
    report["status"] = "EVALUATED"
    return report


def grade_n1_forward(observations: list[dict], *, now: datetime,
                     exclusions: dict | None = None,
                     calibration: dict | None = None) -> dict:
    """Grade a batch of observation dicts (see ``build_observations``)."""
    return grade_sample(
        summarize_observations(observations), now=now,
        exclusions=exclusions, calibration=calibration)
