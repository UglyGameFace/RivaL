"""Weekly archive workflow entry point for the shared verified training input."""

from __future__ import annotations

import json
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory

from parlay_bot.archive.drive import MAX_RESEARCH_DOCUMENT_BYTES
from parlay_bot.config import Settings
from parlay_bot.research import archive_training, gbm_training, volcal_training, xmarket_training
from parlay_bot.research.publish import _artifact, _drive
from parlay_bot.research.scheduled_variants import (
    RESULT_PREFIX,
    lookup_variant,
    next_scheduled_request,
)


def _window(frames: dict, *, through, first: str | None) -> dict:
    from pandas import Timestamp, to_datetime

    bounded = {}
    end = to_datetime(through, utc=True)
    for key, (candles, features) in frames.items():
        first_date = first if first is not None else (
            "2019-09-01" if key.startswith("binance|") else "2021-01-01"
        )
        start = Timestamp(first_date, tz="UTC")
        bounded[key] = (candles.loc[start:end], features.loc[start:end])
    return bounded


def _fit_digest(module, report: dict, model: dict | None, variant: dict) -> str | None:
    """Feature-contract digest a fit trained under, for the trial ledger.

    Resolution order: the artifact's own digest, the report's, the
    variant's contract module, then the training module's contract.
    A migrated run is a new variant, so the ledger must be able to
    tell a v1 trial from a v3 trial of the same family.
    """
    for doc in (model, report):
        if isinstance(doc, dict) and doc.get("feature_digest"):
            return str(doc["feature_digest"])
    contract = variant.get("contract")
    if contract is not None and getattr(contract, "FEATURE_DIGEST", None):
        return str(contract.FEATURE_DIGEST)
    digest = getattr(module, "FEATURE_DIGEST", None)
    return str(digest) if digest else None


def _fit(module, frames: dict, training: dict, **variant) -> tuple[dict, dict | None, str]:
    report, model, status = _fit_run(module, frames, training, **variant)
    digest = _fit_digest(module, report, model, variant)
    if digest and not report.get("feature_digest"):
        report = {**report, "feature_digest": digest}
    return report, model, status


def _fit_run(module, frames: dict, training: dict, **variant) -> tuple[dict, dict | None, str]:
    try:
        if not training["provenance"].get("provider_sha256_by_month"):
            raise archive_training.TrainingDataUnavailable("missing verified provider hashes")
        result = module.train_run(frames, **training, **variant)
    except archive_training.TrainingDataUnavailable as exc:
        # A floor failure still carries its census (regime_v2 attaches
        # it to the exception): the blocked report measures the
        # shortfall instead of merely naming it.
        report = {"gates_passed": False, "gate_failures": [str(exc)]}
        census = getattr(exc, "census", None)
        if census is not None:
            report["trending_census"] = census
        return report, None, "blocked"
    report = result["report"]
    if report.get("training_status") == "blocked":
        return report, None, "blocked"
    if result["artifact"] is None:
        return report, None, "rejected"
    # A fit that trained under a non-default feature contract (the
    # factory sweep's v3 variants) validates against that contract;
    # every other fit keeps the module's default validation.
    contract = variant.get("contract")
    if contract is not None:
        model = module.validate(result["artifact"], contract=contract)
    else:
        model = module.validate(result["artifact"])
    if len(_encode(model)) > MAX_RESEARCH_DOCUMENT_BYTES:
        return {**report, "gates_passed": False,
                "gate_failures": ["portable artifact exceeds the Drive import limit"]}, None, "rejected"
    return report, model, "passed"


def _encode(document: dict) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


async def _save(drive, path: Path, document: dict, *, kind: str) -> None:
    payload = _encode(document)
    if len(payload) > MAX_RESEARCH_DOCUMENT_BYTES:
        raise ValueError("research document exceeds the Drive import limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    if drive is not None:
        artifact = _artifact(path, 1)
        await drive.ensure_research_output(
            artifact=artifact, batch_id=f"archive-train-{artifact.sha256[:24]}", kind=kind,
        )


async def _train_variant(drive, request: dict, *, common: dict, full: dict,
                         training: dict) -> None:
    design = lookup_variant(request["design_sha256"])
    assert design is not None
    if design["train_window"] == "per-venue":
        extended = any(
            len(candles) > len(common[key][0])
            for key, (candles, _) in full.items() if key.startswith("binance|")
        )
        if extended:
            report, model, status = _fit(archive_training, full, training)
        else:
            report = {"gates_passed": False,
                      "gate_failures": ["no verified pre-2021 Binance bars for the window variant"]}
            model, status = None, "blocked"
    elif design["gbm_params"] is not None:
        report, model, status = _fit(gbm_training, common, training, params=design["gbm_params"])
    elif design["model_shape"] == "volcal-offline-v1":
        report, model, status = _fit(
            volcal_training, common, training,
            groups_off=tuple(design["feature_groups_off"]),
        )
    else:
        report, model, status = _fit(
            archive_training, common, training, groups_off=tuple(design["feature_groups_off"]),
        )
    doc = {
        **(model if model is not None else report),
        "asset": training["asset"],
        "horizon_minutes": training["horizon"],
        "scheduled_design_sha256": request["design_sha256"],
        "scheduled_trial": {"request": request, "status": status},
    }
    kind = "model" if status == "passed" and design["shadow_mode"] == "artifact" else "report"
    # Keep the Postgres attempt identity in private Drive, outside the Actions upload directory.
    with TemporaryDirectory() as folder:
        path = Path(folder) / f"{RESULT_PREFIX}{request['experiment_id']}.json"
        await _save(drive, path, doc, kind=kind)
    print(f"{design['variant_id']} {training['asset']}: {status}")


async def train_weekly_archive(frames: dict, *, training: dict, census: dict,
                               out: Path, publish: bool,
                               reference_frames: dict | None = None,
                               perp_contexts: list | None = None,
                               depth_frames: dict | None = None) -> int:
    """Train the four ordinary families and at most one requested variant per scope.

    regime_v2 is retired (spec rival-regime-live-learning-spec-20261108,
    D10): it no longer trains here; the live-learning families replace
    it and train themselves in the bot.
    ``reference_frames`` carries BTC reference candles per venue for
    the factory sweep's v4 frame build (cross-asset groups); the lane
    frames themselves carry only the target asset.
    ``perp_contexts`` carries the raw perp_market_contexts rows
    restored from the records-backup export for the sweep's v4 frame
    build (perp_context group); None leaves that group NaN.
    ``depth_frames`` carries per-stream book-depth frames (bar-close
    indexed, ``depth_features.FEATURES`` columns) for the sweep's
    book_depth group join; streams without an entry stay NaN.
    """
    asset, horizon = training["asset"], training["horizon"]
    through = training["trained_through"]
    full = _window(frames, through=through, first=None)
    common = _window(full, through=through, first="2021-01-01")
    drive = _drive(Settings()) if publish else None
    errors = False
    xmarket_inputs: dict = {}

    async def _xmarket_market_data() -> dict:
        # One acquisition per run, shared by the xmarket family and
        # the factory sweep's v3 frames (prediction-market group).
        if "data" not in xmarket_inputs:
            from parlay_bot.research.xmarket_history import (
                load_local_inputs,
                weekly_inputs_once,
            )

            cache = out.parent / "data" / "xmarket-inputs"
            xmarket_inputs["data"] = (
                await weekly_inputs_once(drive, asset=asset, through=through, cache=cache)
                if drive is not None else
                load_local_inputs(cache, asset=asset) if cache.is_dir() else {})
        return xmarket_inputs["data"]
    try:
        if drive is not None and horizon == 5:
            request = await next_scheduled_request(drive, asset)
            if request is not None:
                await _train_variant(drive, request, common=common, full=full,
                                     training=training)
        for prefix, module in (("archive-v1", archive_training),
                               ("gbm-v1", gbm_training),
                               ("volcal-v1", volcal_training),
                               ("xmarket-v1", xmarket_training)):
            try:
                extra = {}
                if module is xmarket_training:
                    extra["market_data"] = await _xmarket_market_data()
                report, model, status = _fit(module, common, training, **extra)
                if module is volcal_training:
                    # Compare a pre-scheduled group ablation with the full
                    # model on identical source/label rows. This is *only*
                    # an offline report: never alter the validated artifact,
                    # serving weights, eligibility or promotion status.
                    from parlay_bot.research.volcal_group_research import evaluate

                    try:
                        paired = evaluate(common, training, report)
                    except Exception as research_error:  # noqa: BLE001 - optional research must not gate the real model
                        paired = {"status": "diagnostic_unavailable",
                                  "error_class": type(research_error).__name__,
                                  "promotable_from_this_result": False}
                    report = {**report, "paired_feature_ablation_research": paired}
            except Exception as exc:  # noqa: BLE001 - record error, finish peers, fail the run
                errors = True
                status, model = "error", None
                report = {"gates_passed": False,
                          "gate_failures": [f"training_exception:{type(exc).__name__}"],
                          "trace": [{"file": Path(f.filename).name, "function": f.name,
                                     "line": f.lineno}
                                    for f in traceback.extract_tb(exc.__traceback__)[-8:]]}
            report = {**report, "census": census, "training_status": status,
                      "asset": asset, "horizon_minutes": horizon, "family": module.FAMILY}
            # Trial ledger (FACTORY-SPEC §3.6): every fit outcome --
            # passed, rejected, blocked, or error -- appends one row so
            # a winner's denominator is always on the record.
            try:
                from parlay_bot.research.factory_trials import record_trial

                record_trial(
                    out / "factory-trials.jsonl",
                    method_id=module.FAMILY, family=module.FAMILY,
                    asset=asset, horizon=horizon,
                    run_id=str(training.get("run_id")
                               or f"weekly-{asset}-{horizon}-{through}"),
                    outcome=status if status in ("passed", "rejected", "blocked") else "error",
                    gate_failures=report.get("gate_failures", ()),
                    feature_digest=report.get("feature_digest"))
            except Exception:  # noqa: BLE001 - a ledger failure fails the run, not silently
                errors = True
                print(f"trial ledger write failed for {module.FAMILY} {asset} {horizon}m")
            await _save(drive if model is None else None,
                        out / f"{prefix}-{asset}-{horizon}m-report.json", report, kind="report")
            if model is not None:
                await _save(drive, out / f"{prefix}-{asset}-{horizon}m-model.json", model,
                            kind="model")
            print(f"{prefix} {asset} {horizon}m: {status}")
        # Factory sweep (FACTORY-SPEC step 4): fit every active
        # registry variant for this (asset, horizon) lane with the same
        # per-variant failure isolation as the ordinary families.
        try:
            from parlay_bot.research.factory import load_registry

            registry = load_registry()
        except Exception:  # noqa: BLE001 - a broken registry fails the run loudly
            errors = True
            registry = None
            print("factory registry failed to load; sweep skipped")
        if registry is not None:
            try:
                sweep_market = await _xmarket_market_data()
            except Exception:  # noqa: BLE001 - market group stays NaN, fits continue
                sweep_market = {}
                print("xmarket inputs unavailable for factory frames; "
                      "prediction-market group NaN this run")
            await _sweep_factory(
                registry, common=common, training=training, census=census,
                out=out, drive=drive, asset=asset, horizon=horizon,
                run_id=str(training.get("run_id")
                           or f"weekly-{asset}-{horizon}-{through}"),
                market_data=sweep_market, reference_frames=reference_frames,
                perp_contexts=perp_contexts, depth_frames=depth_frames)
            # Automatic retirement pass (step 8) runs on the same
            # ledger this run just wrote.
            try:
                run_retirement_pass(out)
            except Exception:  # noqa: BLE001 - retirement never gates training
                print("factory retirement pass failed; see run record")
    finally:
        if drive is not None:
            await drive.aclose()
    return 1 if errors else 0


def run_retirement_pass(out: Path, *, registry_path: Path | None = None) -> dict:
    """Automatic retirement pass (FACTORY-SPEC step 8).

    Reads this run's trial ledger plus the shadow stats file the import
    side drops beside it (``factory-shadow-stats.json``: family ->
    {shadow_days, settled_windows, paired_gain}), decides retirements
    under factory.retirement_decision, and writes the record:
    ``factory-retirements.json`` (family -> reason) plus a proposed
    registry with the statuses flipped. The proposed registry lands by
    PR like every registry change; a retired family stops being fit as
    soon as the registry on main carries the status, and the bot-side
    enrollment refuses retired families immediately.
    """
    import json as _json

    from parlay_bot.research.factory import (
        apply_retirement,
        load_registry,
        retirement_decision,
    )
    from parlay_bot.research.factory_trials import read_trials

    registry = load_registry(registry_path)
    trials = read_trials(out / "factory-trials.jsonl")
    outcomes: dict[str, list[str]] = {}
    for row in trials:
        outcomes.setdefault(str(row["family"]), []).append(str(row["outcome"]))
    stats_path = out / "factory-shadow-stats.json"
    shadow = _json.loads(stats_path.read_text()) if stats_path.exists() else {}
    decisions: dict[str, str] = {}
    for entry in registry.entries:
        if not entry.active:
            continue
        family_stats = shadow.get(entry.family, {})
        reason = retirement_decision(
            outcomes.get(entry.family, ()),
            shadow_days=int(family_stats.get("shadow_days", 0)),
            settled_windows=int(family_stats.get("settled_windows", 0)),
            paired_gain=family_stats.get("paired_gain"))
        if reason is not None:
            decisions[entry.family] = reason
    (out / "factory-retirements.json").write_text(
        _json.dumps(decisions, indent=2, sort_keys=True) + "\n")
    if decisions:
        text = (registry_path or Path(__file__).with_name("factory_registry.yaml")).read_text()
        for family, reason in decisions.items():
            text = apply_retirement(text, family, reason)
        (out / "factory_registry.proposed.yaml").write_text(text)
    return decisions


def _exclude_holdout(frames: dict) -> dict:
    """Drop every sequestered holdout row from variant training frames.

    Factory variants never train or validate on the locked holdout
    (FACTORY-SPEC §3.6): the rows are removed before fitting and the
    artifact provenance is stamped ``holdout_excluded`` so enrollment
    can verify the discipline was applied.
    """
    from parlay_bot.research.factory_holdout import load_manifest

    manifest = load_manifest()
    bounded = {}
    for key, (candles, features) in frames.items():
        keep_c, keep_f = candles, features
        for window in manifest.windows:
            mask_c = (keep_c.index >= window.start) & (keep_c.index <= window.end)
            keep_c = keep_c.loc[~mask_c]
            mask_f = (keep_f.index >= window.start) & (keep_f.index <= window.end)
            keep_f = keep_f.loc[~mask_f]
        bounded[key] = (keep_c, keep_f)
    return bounded


def _build_v4_frames(frames: dict, *, asset: str, market_data: dict | None,
                     reference_frames: dict | None,
                     contexts: list | None = None,
                     depth_frames: dict | None = None) -> dict:
    """Build contract-v4 feature frames for one lane, once per run.

    The v4 builder's per-row loops are the sweep's hot spot (~1.2 min
    per 500k-bar stream), so frames are built a single time from the
    holdout-excluded candles and shared by every variant in the lane;
    variants differ only by their group masks. ``venues`` (cross-venue
    group) comes from the lane frames' own closes; ``market``
    (prediction-market group) from the xmarket weekly inputs the same
    run already restored -- absent inputs leave the group NaN, never
    imputed. ``contexts`` (perp_context group) is the raw
    perp_market_contexts rows restored from the records-backup export
    (perp_context_export.restore_contexts), filtered to this asset;
    when the restore is absent the group stays NaN exactly as before.
    The v2/v3 builder's backward asof join enforces the point-in-time
    rule: a bar only ever sees contexts observed at or before it.
    ``depth_frames`` (book_depth group) is the per-stream depth frame
    the caller restored from the book-depth estate, joined by bar
    close inside the v4 builder; a stream with no entry -- or no
    depth restore at all -- keeps the group NaN, and the sweep
    reports the group's real per-stream coverage.
    """
    from parlay_bot.research import archive_features_v4 as features_v4
    from parlay_bot.research.perp_context_export import contexts_for_asset
    from parlay_bot.research.xmarket_history import export_market_probabilities

    market = None
    if market_data:
        points = export_market_probabilities(market_data, asset=asset)
        if points.get("polymarket") or points.get("kalshi"):
            market = points
    venues = {key.split("|", 1)[0]: candles
              for key, (candles, _) in frames.items()}
    asset_contexts = contexts_for_asset(contexts, asset) if contexts else None
    built = {}
    for key, (candles, _) in frames.items():
        btc = None
        if asset != "BTC" and reference_frames:
            reference = reference_frames.get(key.split("|", 1)[0])
            if reference is not None:
                btc = reference[["close"]] if hasattr(reference, "columns") else reference
        built[key] = (candles, features_v4.frame_features(
            candles, btc, asset, contexts=asset_contexts, market=market,
            venues=venues, depth=(depth_frames or {}).get(key)))
    return built


def _build_v3_frames(frames: dict, *, asset: str, market_data: dict | None,
                     reference_frames: dict | None,
                     contexts: list | None = None) -> dict:
    """Build contract-v3 feature frames for one lane.

    Retained beside the v4 builder: the sweep trains on v4, but the
    v3 build (with its perp-context join) stays pinned by the
    perp-context export tests and remains the reference for what the
    v4 superset extends. ``contexts`` is the raw perp_market_contexts
    rows restored from the records-backup export, filtered to this
    asset; when the restore is absent the group stays NaN. The
    builder's backward asof join enforces the point-in-time rule: a
    bar only ever sees contexts observed at or before it.
    """
    from parlay_bot.research import archive_features_v3 as features_v3
    from parlay_bot.research.perp_context_export import contexts_for_asset
    from parlay_bot.research.xmarket_history import export_market_probabilities

    market = None
    if market_data:
        points = export_market_probabilities(market_data, asset=asset)
        if points.get("polymarket") or points.get("kalshi"):
            market = points
    venues = {key.split("|", 1)[0]: candles
              for key, (candles, _) in frames.items()}
    asset_contexts = contexts_for_asset(contexts, asset) if contexts else None
    built = {}
    for key, (candles, _) in frames.items():
        btc = None
        if asset != "BTC" and reference_frames:
            reference = reference_frames.get(key.split("|", 1)[0])
            if reference is not None:
                btc = reference[["close"]] if hasattr(reference, "columns") else reference
        built[key] = (candles, features_v3.frame_features(
            candles, btc, asset, contexts=asset_contexts, market=market,
            venues=venues))
    return built


def _book_depth_coverage(frames: dict) -> dict:
    """Per-stream book_depth coverage of built variant frames.

    A bar counts as covered when at least one book_depth feature is
    non-NaN at its close. This is the measured truth the sweep stamps
    on depth-keeping variants: the group is available only where the
    join actually fed bars, partially available when only some
    streams carry depth, and unavailable when none do.
    """
    from parlay_bot.research import depth_features

    cols = list(depth_features.FEATURES)
    coverage = {}
    for key, (_, features) in frames.items():
        present = [c for c in cols if c in features.columns]
        bars = (int(features[present].notna().any(axis=1).sum())
                if present else 0)
        coverage[key] = {"bars_with_depth": bars,
                         "bars_total": len(features)}
    return coverage


def _variant_training(training: dict, v3_frames: dict) -> dict:
    """Split boundaries for factory variants, derived from the frames
    the variants are allowed to see.

    The run-level boundaries are computed from the FULL frames' latest
    bar, which sits inside the trailing locked holdout window; applied
    to holdout-excluded frames they leave the test split empty
    ("split too small: test=0" in the 2026-12-01 live proof run), so
    no variant could ever complete a fit. Deriving the same 28d/14d
    scheme archive_training.main uses from the excluded frames'
    latest bar keeps every split inside permitted data; the holdout
    itself stays locked and is never trained or validated on.
    """
    from datetime import timedelta

    latest = max(features.index.max() for _, features in v3_frames.values())
    derived = dict(training)
    derived["train_end"] = latest - timedelta(days=28)
    derived["test_start"] = latest - timedelta(days=14)
    return derived


async def _sweep_factory(registry, *, common: dict, training: dict, census: dict,
                         out: Path, drive, asset: str, horizon: int,
                         run_id: str, market_data: dict | None = None,
                         reference_frames: dict | None = None,
                         perp_contexts: list | None = None,
                         depth_frames: dict | None = None) -> None:
    """Fit the registry variants for one (asset, horizon) lane.

    Variants train on contract-v4 frames with native v4 masks
    (FACTORY migration PR 2 + the M5 book-depth join): every registry
    group the v4 contract expresses is kept or masked exactly as the
    entry declares. The book_depth group is expressible under v4 but
    real only where the depth join fed the lane's frames, so its
    availability is measured, not assumed: a depth-keeping variant
    whose lane has no covered stream trains on its remaining groups
    with book_depth masked and named unavailable; partial stream
    coverage is stamped partial with per-stream bar counts; full
    coverage needs no stamp. Any other registry group the contract
    cannot express is likewise named unavailable, never silently
    dropped.
    """
    from parlay_bot.research import archive_features_v4 as features_v4
    from parlay_bot.research.factory_trials import record_trial

    variant_frames = None
    variant_training: dict | None = None
    depth_coverage: dict | None = None
    for entry in registry.active_entries():
        def _record(outcome: str, gate_failures=(), feature_digest=None,
                    _entry=entry) -> None:
            record_trial(out / "factory-trials.jsonl",
                         method_id=_entry.method_id, family=_entry.family,
                         asset=asset, horizon=horizon, run_id=run_id,
                         outcome=outcome, gate_failures=gate_failures,
                         feature_digest=feature_digest)

        if entry.label == "daily_cross_section":
            # Data-readiness gate (§3.4): until the census section
            # reports >= 28 context days on >= 3 venues, the daily
            # track logs its skip reason and fits nothing.
            section = (census or {}).get("perp_context") or {}
            if section.get("daily_track_ready") is not True:
                _record("blocked", ["daily_track: insufficient_context_history"])
                print(f"{entry.family} {asset}: blocked "
                      "(daily_track: insufficient_context_history)")
            else:
                _record("blocked", ["daily_track: cross-sectional fit requires the all-asset daily job"])
                print(f"{entry.family} {asset}: blocked "
                      "(daily_track: awaiting all-asset daily job)")
            continue
        if asset not in entry.assets or horizon not in entry.horizons:
            continue
        unavailable: list[str] = []
        partial: list[str] = []
        try:
            if variant_frames is None:
                variant_frames = _build_v4_frames(
                    _exclude_holdout(common), asset=asset,
                    market_data=market_data, reference_frames=reference_frames,
                    contexts=perp_contexts, depth_frames=depth_frames)
                variant_training = _variant_training(training, variant_frames)
                depth_coverage = _book_depth_coverage(variant_frames)
                print(f"factory sweep {asset} {horizon}m: variant splits "
                      f"derived from holdout-excluded frames "
                      f"(train_end={variant_training['train_end']}, "
                      f"test_start={variant_training['test_start']})")
            kept = [g for g in entry.feature_groups if g in features_v4.GROUPS]
            unavailable = [g for g in entry.feature_groups
                           if g not in features_v4.GROUPS]
            if "book_depth" in kept:
                covered = [k for k, c in (depth_coverage or {}).items()
                           if c["bars_with_depth"] > 0]
                if not covered:
                    # The join fed nothing in this lane: the variant
                    # trains on its remaining groups, with the group
                    # masked and named unavailable -- never a fit that
                    # silently carries an all-NaN group as "kept".
                    kept.remove("book_depth")
                    unavailable.append("book_depth")
                elif len(covered) < len(depth_coverage or {}):
                    partial.append("book_depth")
            variant = {
                "groups_off": tuple(
                    g for g in features_v4.GROUPS if g not in kept),
                "contract": features_v4,
                "allow_all_groups": True,
            }
            if entry.label == "leg_end_timing":
                # Hazard-timing variants train on leg-end labels, never
                # direction; their artifacts are gated offline and are
                # never shadow-issued (directional labels only there).
                variant["label_kind"] = "leg_end_timing"
            report, model, status = _fit(
                archive_training, variant_frames, variant_training, **variant)
        except Exception as exc:  # noqa: BLE001 - isolate the variant, keep peers
            status, model = "error", None
            report = {"gates_passed": False,
                      "gate_failures": [f"training_exception:{type(exc).__name__}"]}
        stamp = {"method_id": entry.method_id, "family": entry.family}
        if unavailable:
            stamp["feature_groups_unavailable"] = unavailable
        if partial:
            stamp["feature_groups_partial"] = partial
        report = {**report, "training_status": status, "asset": asset,
                  "horizon_minutes": horizon, "family": entry.family,
                  "feature_contract": features_v4.FEATURE_CONTRACT,
                  "feature_digest": features_v4.FEATURE_DIGEST,
                  "factory": stamp}
        if unavailable:
            report["feature_groups_unavailable"] = unavailable
            print(f"{entry.family} {asset} {horizon}m: feature groups "
                  f"unavailable under contract v4: {unavailable}")
        if "book_depth" in entry.feature_groups and depth_coverage is not None:
            report["book_depth_coverage"] = depth_coverage
            if partial:
                report["feature_groups_partial"] = partial
                print(f"{entry.family} {asset} {horizon}m: book_depth "
                      f"partially available: {depth_coverage}")
        if model is not None:
            provenance = dict(model.get("provenance") or {})
            provenance["holdout_excluded"] = True
            used = variant_training or training
            provenance["training_window"] = {
                "start": str(used.get("train_start") or used.get("train_end")),
                "end": str(used.get("train_end")),
            }
            model = {**model, "provenance": provenance, "factory": stamp}
            await _save(drive, out / f"{entry.family}-{asset}-{horizon}m-model.json",
                        model, kind="model")
        await _save(drive if model is None else None,
                    out / f"{entry.family}-{asset}-{horizon}m-report.json",
                    report, kind="report")
        _record(status if status in ("passed", "rejected", "blocked") else "error",
                report.get("gate_failures", ()),
                feature_digest=report.get("feature_digest")
                or features_v4.FEATURE_DIGEST)
        print(f"{entry.family} {asset} {horizon}m: {status}")
