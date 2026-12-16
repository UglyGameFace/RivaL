"""Calibration shadow layer for the composed engine (2026-12-15).

The composed engine's weak promotion-gate leg is calibration. (The
~0.2597 figure quoted at S6 cutover was NOT a probability Brier: the
composed summary then scored each call as a hard 0/1 direction, so
the number was the direction error rate, beside the market's true
probability Brier of ~0.1819. On the learner's stated probabilities
the engine's Brier is the ~0.1790 this module's fit starts from.)
This module fits a monotone correction to the learner's stated
probability on graded history and
scores it in shadow. It changes NO live behaviour:

- ``decide()``, the skip edge, presentation, and every presented call
  keep using the RAW learner probability exactly as before. Nothing in
  the decision path reads a calibrated value.
- The mapping is fitted only from settled ``agree`` decisions joined
  to ``rival_polymarket_ai_outcomes`` (the same graded history
  ``summary()`` grades), persisted as an artifact row, and applied
  only to shadow rows.
- One shadow row is written per composed decision, in the same
  off-event-loop worker thread that already writes the decision
  (composition runs under ``asyncio.to_thread`` in the bot), carrying
  the raw probability and its calibrated counterpart. On settlement
  both are Brier-scored on the same settled calls, beside the market
  baseline carried on the trigger call row.

The fit is isotonic (pool-adjacent-violators) on the learner's SIDE
probability — the probability of the side the engine agreed with —
against the realised win frequency of that side. Blocks are stored as
``[p_lo, p_hi, calibrated]`` steps; ``calibrate`` is the step lookup
with linear interpolation between block centres never invented —
a raw value takes its block's fitted frequency, clamped to [0, 1],
and values outside the fitted range take the nearest block's value.
Below ``MIN_FIT_N`` settled agrees the mapping is the identity, so a
cold ledger records honest raw==calibrated rows instead of a fit on
noise.

Promotion bar (stated here, acted on by the self-improvement
loop): calibrated Brier must beat raw Brier AND close on the
market's Brier over a meaningful settled sample, judged on
PROSPECTIVE shadow rows (decisions made after the fit's training
window closed — ``shadow_summary`` reports that split separately
from the in-sample backfill). This layer itself still promotes
nothing and feeds nothing back into decisions; the acting is
``polymarket_improvement``'s: it judges this bar continuously,
writes the promotion record on a pass (and the demotion on
decay), and the composed engine's agreement pricing consults
that record. Until a record stands, decisions run on the raw
probability exactly as they did before the loop existed.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-composed-calibration-v1"

# A fit on fewer settled agrees than this is noise; the mapping stays
# the identity until the graded history clears it.
MIN_FIT_N = 200

# Refit at most this often per recorder instance; the graded history
# moves on settlement cadence, not decision cadence.
REFIT_SECONDS = 3600.0

IDENTITY = {"kind": "identity", "n": 0, "blocks": []}


def side_probability(probability_up, direction: str) -> float | None:
    """The learner's probability for one named side, or None."""
    if probability_up is None:
        return None
    p = float(probability_up)
    return p if direction == "UP" else 1.0 - p


def calibrate_up(mapping: dict, probability_up, direction: str):
    """Calibrate a probability_up through the side the engine took.

    The mapping is fitted on side probabilities; a DOWN agreement's
    side probability is ``1 - probability_up``, calibrated, then
    mapped back. Returns the calibrated probability_up, or None when
    the raw value is missing."""
    side = side_probability(probability_up, direction)
    if side is None:
        return None
    calibrated_side = calibrate(mapping, side)
    return calibrated_side if direction == "UP" else 1.0 - calibrated_side


def calibrate(mapping: dict, p: float) -> float:
    """Apply a fitted mapping to one raw side probability."""
    blocks = (mapping or {}).get("blocks") or []
    if not blocks:
        return min(1.0, max(0.0, float(p)))
    for lo, hi, value in blocks:
        if p <= hi:
            return min(1.0, max(0.0, float(value)))
    return min(1.0, max(0.0, float(blocks[-1][2])))


def fit_isotonic(pairs) -> dict:
    """Fit the monotone mapping on ``(side_probability, won)`` pairs
    with the pool-adjacent-violators algorithm. Returns the artifact
    dict: block steps plus the fit's own in-sample Briers, so a
    reader can see what the fit bought on its training data (which
    is NOT the promotion evidence — prospective shadow rows are)."""
    points = sorted(
        (float(p), 1.0 if won else 0.0) for p, won in pairs
        if p is not None and 0.0 <= float(p) <= 1.0)
    n = len(points)
    if n < MIN_FIT_N:
        artifact = dict(IDENTITY)
        artifact["n"] = n
        return artifact
    # PAVA over per-probability groups (points sharing a stated
    # probability are one block at their realised frequency — sorting
    # raw points would order wins and losses within a tie and leave
    # the tie unmerged); merge neighbours whose means decrease.
    groups: dict[float, list] = {}
    for p, y in points:
        group = groups.setdefault(p, [0.0, 0.0])
        group[0] += 1.0
        group[1] += y
    blocks = []  # [weight, sum_y, p_lo, p_hi]
    for p in sorted(groups):
        weight, total = groups[p]
        blocks.append([weight, total, p, p])
        while len(blocks) >= 2 and (
                blocks[-2][1] / blocks[-2][0]
                > blocks[-1][1] / blocks[-1][0]):
            top = blocks.pop()
            prev = blocks.pop()
            blocks.append([prev[0] + top[0], prev[1] + top[1],
                           prev[2], top[3]])
    steps = [[lo, hi, total / weight]
             for weight, total, lo, hi in blocks]
    artifact = {"kind": "isotonic-pava", "n": n, "blocks": steps}
    raw_brier = sum((p - y) ** 2 for p, y in points) / n
    cal_brier = sum(
        (calibrate(artifact, p) - y) ** 2 for p, y in points) / n
    artifact["train_raw_brier"] = raw_brier
    artifact["train_calibrated_brier"] = cal_brier
    return artifact


def brier(pairs) -> float | None:
    """Mean Brier over ``(probability_of_up, outcome_was_up)``."""
    rows = [(float(p), 1.0 if up else 0.0) for p, up in pairs
            if p is not None]
    if not rows:
        return None
    return sum((p - y) ** 2 for p, y in rows) / len(rows)


class CalibrationShadowRecorder:
    """The shadow ledger: one row per composed decision carrying the
    raw and calibrated probabilities, plus the persisted fit artifact
    the calibrated values came from. Writes are additive inserts on
    the recorder's own tables; a failure here never reaches the
    decision path (the caller guards, and every method that can fail
    on data grounds fails soft to the identity mapping)."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        self._mapping: dict | None = None
        self._fit_id: int | None = None
        self._trained_through: str | None = None
        self._fit_monotonic = 0.0

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            auto_id = self.store.database.auto_increment_primary_key
            with self.store.connect() as conn:
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_composed_calibration_fits (
                        id {auto_id},
                        model TEXT NOT NULL,
                        fitted_at TEXT NOT NULL,
                        trained_through TEXT,
                        n INTEGER NOT NULL,
                        mapping_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS
                        rival_poly_composed_calibration_shadow (
                        id {auto_id},
                        trigger_model TEXT NOT NULL, slug TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        decided_at TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        trigger_direction TEXT NOT NULL,
                        raw_probability_up DOUBLE PRECISION,
                        calibrated_probability_up DOUBLE PRECISION,
                        raw_side_probability DOUBLE PRECISION,
                        calibrated_side_probability DOUBLE PRECISION,
                        fit_id INTEGER,
                        UNIQUE(trigger_model, slug)
                    );
                """)
            self._initialized = True

    # ---- fitting -----------------------------------------------------

    def _graded_agree_pairs(self):
        """Settled agrees as (side_probability, won, decided_at):
        the graded history the mapping is fitted on, read from the
        composed ledger joined to terminal outcomes — the same join
        ``summary()`` grades through."""
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT d.probability_up AS probability_up,
                          d.trigger_direction AS direction,
                          d.decided_at AS decided_at,
                          o.direction AS outcome
                   FROM rival_poly_composed_decisions d
                   JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=d.slug AND o.condition_id=d.condition_id
                   WHERE d.decision='agree'
                     AND d.probability_up IS NOT NULL
                     AND o.direction IN ('UP','DOWN')"""
            ).fetchall()
        pairs, stamps = [], []
        for row in rows:
            side = side_probability(
                row["probability_up"], row["direction"])
            if side is None:
                continue
            pairs.append((side, row["outcome"] == row["direction"]))
            stamps.append(str(row["decided_at"]))
        return pairs, (max(stamps) if stamps else None)

    def ensure_mapping(self, *, force: bool = False) -> dict:
        """The current mapping, refitted from graded history at most
        every ``REFIT_SECONDS``. Each genuine (non-identity) fit is
        persisted as an artifact row so every shadow row's fit_id
        names the exact mapping that produced it."""
        now = time.monotonic()
        if (not force and self._mapping is not None
                and now - self._fit_monotonic < REFIT_SECONDS):
            return self._mapping
        self.initialize()
        pairs, trained_through = self._graded_agree_pairs()
        mapping = fit_isotonic(pairs)
        mapping = dict(mapping)
        mapping["fitted_at"] = datetime.now(UTC).isoformat()
        mapping["trained_through"] = trained_through
        with self._lock, self.store.connect() as conn:
            # RETURNING, not lastrowid: the live store is psycopg,
            # whose cursor has no lastrowid — a fit that raised here
            # rolled back and silently shadowed nothing (caught live
            # on the first deploy, 2026-12-15).
            row = conn.execute(
                """INSERT INTO rival_poly_composed_calibration_fits
                   (model, fitted_at, trained_through, n, mapping_json)
                   VALUES (?,?,?,?,?) RETURNING id""",
                (MODEL, mapping["fitted_at"], trained_through,
                 int(mapping["n"]), json.dumps(mapping)),
            ).fetchone()
            self._fit_id = row["id"]
        self._mapping = mapping
        self._trained_through = trained_through
        self._fit_monotonic = now
        _LOG.info(
            "RivaL calibration shadow fit kind=%s n=%s blocks=%d "
            "train raw brier=%s calibrated brier=%s",
            mapping["kind"], mapping["n"], len(mapping["blocks"]),
            mapping.get("train_raw_brier"),
            mapping.get("train_calibrated_brier"))
        return mapping

    # ---- recording -----------------------------------------------------

    def record(self, *, trigger_model: str, slug: str, decision: str,
               decided_at: str, trigger_direction: str,
               probability_up) -> bool:
        """Write the one shadow row for a composed decision. Returns
        True when a row was written. Never raises on a missing
        probability — the row records NULLs so the gap is visible —
        and a duplicate decision writes nothing (exactly-once, keyed
        like the decisions ledger)."""
        self.initialize()
        mapping = self.ensure_mapping()
        calibrated_up = calibrate_up(
            mapping, probability_up, trigger_direction)
        raw_side = side_probability(probability_up, trigger_direction)
        cal_side = side_probability(calibrated_up, trigger_direction) \
            if calibrated_up is not None else None
        with self._lock, self.store.connect() as conn:
            cur = conn.execute(
                """INSERT INTO rival_poly_composed_calibration_shadow
                   (trigger_model,slug,decision,decided_at,recorded_at,
                    trigger_direction,raw_probability_up,
                    calibrated_probability_up,raw_side_probability,
                    calibrated_side_probability,fit_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trigger_model,slug) DO NOTHING""",
                (trigger_model, slug, decision, str(decided_at),
                 datetime.now(UTC).isoformat(), trigger_direction,
                 probability_up, calibrated_up, raw_side, cal_side,
                 self._fit_id),
            )
        return cur.rowcount > 0

    # ---- scoring -------------------------------------------------------

    def shadow_summary(self) -> dict:
        """Score raw vs calibrated on the same settled shadow rows.

        ``all_settled_agrees`` includes rows backfilled from decisions
        that predate the fit — in-sample for the mapping, reported
        for completeness only. ``prospective_settled_agrees`` counts
        only agrees that are prospective to the fit that calibrated
        THEM: decided after their own row's fit training window
        closed (``fit_id`` -> that fit's ``trained_through``). The
        per-row reading is the only one that survives continuous
        refitting — judged against the LATEST fit's window, the
        prospective set would reset toward zero at every hourly
        refit and the promotion bar could never be reached, however
        the calibration performed. That split is the promotion
        evidence. Market Brier rides along on both, from the
        trigger call's baseline."""
        self.initialize()
        mapping = self.ensure_mapping()
        trained_through = mapping.get("trained_through")
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT s.decision AS decision,
                          s.decided_at AS decided_at,
                          s.raw_probability_up AS raw_up,
                          s.calibrated_probability_up AS cal_up,
                          f.trained_through AS fit_trained_through,
                          o.direction AS outcome,
                          c.market_baseline AS market_baseline
                   FROM rival_poly_composed_calibration_shadow s
                   LEFT JOIN rival_poly_composed_calibration_fits f
                     ON f.id=s.fit_id
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=s.slug
                   LEFT JOIN rival_poly_trigger_calls c
                     ON c.model=s.trigger_model AND c.slug=s.slug"""
            ).fetchall()
        total = len(rows)

        def _score(selected):
            settled = [r for r in selected
                       if r["outcome"] in ("UP", "DOWN")]
            return {
                "settled": len(settled),
                "raw_brier": brier(
                    (r["raw_up"], r["outcome"] == "UP")
                    for r in settled),
                "calibrated_brier": brier(
                    (r["cal_up"], r["outcome"] == "UP")
                    for r in settled),
                "market_brier": brier(
                    (r["market_baseline"], r["outcome"] == "UP")
                    for r in settled
                    if r["market_baseline"] is not None),
            }

        agrees = [r for r in rows if r["decision"] == "agree"]
        prospective = [
            r for r in agrees
            if r["fit_trained_through"] is not None
            and str(r["decided_at"]) > str(r["fit_trained_through"])]
        return {
            "model": MODEL,
            "shadow_rows": total,
            "fit": {
                "kind": mapping["kind"], "n": mapping["n"],
                "blocks": len(mapping["blocks"]),
                "fitted_at": mapping.get("fitted_at"),
                "trained_through": trained_through,
                "train_raw_brier": mapping.get("train_raw_brier"),
                "train_calibrated_brier":
                    mapping.get("train_calibrated_brier"),
            },
            "all_settled_agrees": _score(agrees),
            "prospective_settled_agrees": _score(prospective),
            "promotion_bar": (
                "calibrated Brier beats raw Brier AND closes on the "
                "market Brier on prospective settled agrees over a "
                "meaningful sample; not judged by this layer"),
            "promoted": False,
        }
