"""Paired historical Binance bookDepth feature ablation, offline only.

A candidate feature set must beat the existing venue-native 10-feature
baseline on the SAME purged chronological outcomes, following the
retrospective-ablation precedent (``okx_auxiliary_ablation`` /
``gate_l2_shadow_features.evaluate_shadow``): 6 continuous candle
months, paired coverage >= 0.80 computed per feature set, train >= 300,
validation/test >= 100, paired Brier gain > 0.005 on validation AND
test. This is retrospective research, not prospective evidence: passing
buys offline training eligibility only. The report always carries
``live_model_import_allowed: False`` and
``after_cost_edge_verified: False``.

Two deliberate deviations from the precedent's shape:

1. Where the precedent raises on insufficient coverage/counts, this
   module returns a report with ``measurable: False`` and the floor
   that failed, so a not-measurable outcome is recorded as a measured
   result instead of an exception. Integrity failures (wrong venue,
   gaps, < 6 months, sidecar verification) still raise, exactly as in
   the precedent.
2. The precedent's fitter is plain SGD with no feature scaling, and
   its auxiliary features were bounded ratios. This set includes a
   log-level feature (total +/-5% notional, ~20) whose raw scale lets
   the fitter blow up for scale reasons alone (measured: augmented
   log loss 2.10 vs incumbent 0.69 before this fix). The depth
   features are therefore z-scored with TRAIN-split mean/std before
   fitting -- statistics from the train split only, so no leakage --
   which keeps the comparison about information, not feature scale.
   The incumbent fit is untouched and identical to the precedent.

Feature sets (CONSUMPTION-SPEC section 2, labels in the converter):
- ``bd_all``: every band feature. The 20 bps members only exist from
  the 2026-01-15 era boundary, so this set's honest coverage starts
  there; coverage is computed from the data, never assumed.
- ``bd_wide``: the all-era features (100/500 bps imbalances and total
  +/-5% log notional), computable in both band eras.
- ``bd_20``: the 20 bps family only (20 bps qty/notional imbalances and
  the inner share), 2026-01-15 era only.
"""
from __future__ import annotations

import argparse
import bisect
import json
from datetime import timedelta
from pathlib import Path

from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.learning import _as_datetime, assemble
from parlay_bot.research.liquidity_converter import (
    BINANCE_BD_FEATURES,
    load_converted_sidecar,
)
from parlay_bot.research.live_training import (
    compatible_partitions,
    historical_features,
)
from parlay_bot.research.okx_auxiliary_ablation import _fit, _scores

FEATURE_SETS = {
    "bd_all": tuple(name for name in BINANCE_BD_FEATURES
                    if name != "bin_bd_ref_price"),
    "bd_wide": ("bin_bd_imb_100bps", "bin_bd_imb_500bps",
                "bin_bd_total5_log_notional"),
    "bd_20": ("bin_bd_imb_20bps", "bin_bd_imb_20bps_notional",
              "bin_bd_inner_share"),
}
MAX_AGE = timedelta(minutes=5)
GAIN_FLOOR = 0.005
COVERAGE_FLOOR = 0.80


def load_depth_series(receipt_paths: list[Path], *, contract: str,
                      feature_set: str) -> list:
    """Verify converted sidecars and build the (available_after, vector) series.

    Every receipt is re-verified through the converter's own loader
    (schema, converter version, source identity, training-ineligible).
    A bucket whose vector has any missing feature in the chosen set is
    skipped for that set -- per-feature-set coverage, never zero-filled.
    """
    if feature_set not in FEATURE_SETS:
        raise HistoryImportError(f"unknown bookDepth feature set: {feature_set!r}")
    wanted = FEATURE_SETS[feature_set]
    events: dict = {}
    for path in receipt_paths:
        rows = load_converted_sidecar(Path(path))
        for row in rows:
            if (row.get("venue") != "binance"
                    or row.get("contract") != contract
                    or row.get("source_family") != "binance/bookdepth"):
                raise HistoryImportError(
                    "bookDepth sidecar identity is not this Binance contract")
            extra = row.get("extra") or {}
            values = tuple(extra.get(name) for name in wanted)
            if any(value is None for value in values):
                continue
            usable = _as_datetime(row["available_after"])
            if usable in events:
                raise HistoryImportError("duplicate bookDepth feature time")
            events[usable] = tuple(float(value) for value in values)
    return sorted(events.items())


def _asof(samples, series) -> list:
    timestamps = [x[0] for x in series]
    paired = []
    for issue, due, live_features, outcome in samples:
        index = bisect.bisect_right(timestamps, issue) - 1
        if index < 0 or issue - timestamps[index] > MAX_AGE:
            continue
        paired.append((issue, due, live_features, series[index][1], outcome))
    return paired


def evaluate_ablation(manifests: list[Path], receipts: list[Path], *,
                      horizon: int, feature_set: str = "bd_all") -> dict:
    """Same-paired-outcomes retrospective ablation; never live approval."""
    identity, candles, provenance = assemble(manifests)
    if identity["venue"] != "binance" or identity["interval_minutes"] != 5:
        raise HistoryImportError("Binance source-native 5m evidence required")
    if len(provenance["months"]) < 6 or provenance["gaps_between_rows"] != 0:
        raise HistoryImportError("six contiguous source-native OHLCV months required")
    series = load_depth_series(receipts, contract=identity["contract"],
                               feature_set=feature_set)
    vectors = historical_features(candles, identity)
    train, validation, test = compatible_partitions(
        candles, vectors, horizon=horizon, identity=identity)
    whole = train + validation + test
    matched = _asof(whole, series)
    coverage = len(matched) / len(whole) if whole else 0.0
    splits = {
        "train": _asof(train, series),
        "validation": _asof(validation, series),
        "test": _asof(test, series),
    }
    report = {
        "schema_version": "binance-bookdepth-ablation-v1",
        "identity": identity,
        "horizon_minutes": horizon,
        "feature_set": feature_set,
        "features": list(FEATURE_SETS[feature_set]),
        "converted_sidecars": len(receipts),
        "depth_buckets_in_series": len(series),
        "paired_coverage": round(coverage, 6),
        "counts": {name: len(rows) for name, rows in splits.items()},
        "floors": {
            "paired_coverage_min": COVERAGE_FLOOR,
            "train_min": 300, "validation_min": 100, "test_min": 100,
            "paired_brier_gain_min_exclusive": GAIN_FLOOR,
        },
        "measurable": False,
        "not_measurable_reason": None,
        "scores": None,
        "retrospective_gain_supported": False,
        "source_event_available_at_original_time_proven": False,
        "prospective_outcomes": 0,
        "after_cost_edge_verified": False,
        "live_model_import_allowed": False,
        "promoted_live": False,
    }
    if coverage < COVERAGE_FLOOR:
        report["not_measurable_reason"] = (
            f"paired coverage {coverage:.3f} below {COVERAGE_FLOOR}")
        return report
    if (len(splits["train"]) < 300 or len(splits["validation"]) < 100
            or len(splits["test"]) < 100):
        report["not_measurable_reason"] = "purged paired holdout counts below floors"
        return report
    # Z-score the depth features on train-split statistics only (see
    # module docstring, deviation 2); the incumbent never sees them.
    width = len(FEATURE_SETS[feature_set])
    train_extra = [row[3] for row in splits["train"]]
    means = [sum(column) / len(column) for column in zip(*train_extra)]
    stds = []
    for j in range(width):
        variance = sum((row[j] - means[j]) ** 2 for row in train_extra)
        stds.append(max((variance / len(train_extra)) ** 0.5, 1e-9))

    def standardized(rows):
        return [(issue, due, live, tuple(
            (value - means[j]) / stds[j] for j, value in enumerate(extra)),
            outcome) for issue, due, live, extra, outcome in rows]

    splits = {name: standardized(rows) for name, rows in splits.items()}
    report["aux_standardization"] = (
        "z-score with train-split mean/std (deviation 2, see docstring)")
    incumbent, base = _fit(splits["train"], with_aux=False)
    augmented, aug_base = _fit(splits["train"], with_aux=True)
    scores = {}
    for name in ("validation", "test"):
        old = _scores(splits[name], incumbent, base, with_aux=False)
        new = _scores(splits[name], augmented, aug_base, with_aux=True)
        scores[name] = {
            "incumbent": old, "augmented": new,
            "paired_brier_gain": round(old["brier"] - new["brier"], 8),
        }
    report["scores"] = scores
    report["measurable"] = True
    report["retrospective_gain_supported"] = all(
        scores[name]["paired_brier_gain"] > GAIN_FLOOR
        for name in ("validation", "test"))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Binance bookDepth retrospective ablation (offline only).")
    parser.add_argument("--manifests", nargs="+", required=True,
                        help="Binance 5m candle manifest .json files (>= 6 months).")
    parser.add_argument("--receipts", nargs="+", required=True,
                        help="Converted bookDepth sidecar receipt .json files.")
    parser.add_argument("--horizon", type=int, required=True)
    parser.add_argument("--feature-set", default="bd_all",
                        choices=sorted(FEATURE_SETS))
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        report = evaluate_ablation(
            [Path(p) for p in args.manifests],
            [Path(p) for p in args.receipts],
            horizon=args.horizon, feature_set=args.feature_set)
    except (HistoryImportError, ValueError, KeyError, OSError) as exc:
        print(f"binance bookdepth ablation failed: {exc}")
        return 1
    out = Path(args.out)
    out.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n",
                   encoding="utf-8")
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
