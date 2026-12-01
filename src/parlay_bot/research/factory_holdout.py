"""Locked holdout discipline (FACTORY-SPEC.md §3.6, step 5).

The multiple-testing firewall: weekly walk-forward winners are
expected by chance, so before a factory family can be marked
promotion-eligible, a one-time confirmation on the locked holdout must
pass (paired gain > 0 after costs), and the access is spent forever --
a second access for the same family is refused by the tool.

This module owns the manifest (``factory_holdout.yaml`` beside this
module: sequestered windows, rotation by PR only, rotated-out windows
stay listed forever), the training-window overlap rejection used at
publication/enrollment time, and the access log the confirmation tool
writes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


class HoldoutError(ValueError):
    """Holdout discipline would be violated; fail closed."""


@dataclass(frozen=True)
class HoldoutWindow:
    start: datetime
    end: datetime
    frame_index_sha256: str


@dataclass(frozen=True)
class HoldoutManifest:
    version: int
    windows: tuple[HoldoutWindow, ...]


def default_manifest_path() -> Path:
    return Path(__file__).with_name("factory_holdout.yaml")


def _parse(text: str) -> HoldoutManifest:
    version = None
    windows: list[HoldoutWindow] = []
    current: dict | None = None
    in_windows = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_windows = stripped.startswith("windows:")
            if stripped.startswith("version:"):
                version = int(stripped.partition(":")[2])
            current = None
            continue
        if not in_windows:
            continue
        if stripped.startswith("- "):
            current = {}
            windows.append(current)  # placeholder, replaced below
            stripped = stripped[2:]
        if current is None:
            raise HoldoutError(f"holdout window field outside a window: {raw!r}")
        key, _, value = stripped.partition(":")
        current[key.strip()] = value.strip()
    parsed = tuple(
        HoldoutWindow(
            start=datetime.fromisoformat(w["start"]),
            end=datetime.fromisoformat(w["end"]),
            frame_index_sha256=w["frame_index_sha256"])
        for w in windows if isinstance(w, dict) and "start" in w
    )
    if version != 1 or not parsed:
        raise HoldoutError("invalid holdout manifest")
    return HoldoutManifest(version=version, windows=parsed)


def load_manifest(path: Path | None = None) -> HoldoutManifest:
    return _parse((path or default_manifest_path()).read_text())


def _as_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def intersects(manifest: HoldoutManifest, start, end) -> HoldoutWindow | None:
    """The sequestered window a [start, end] training window touches."""
    start, end = _as_dt(start), _as_dt(end)
    for window in manifest.windows:
        if start <= window.end and end >= window.start:
            return window
    return None


def assert_no_overlap(manifest: HoldoutManifest, start, end) -> None:
    hit = intersects(manifest, start, end)
    if hit is not None:
        raise HoldoutError(
            f"training window {start}..{end} intersects locked holdout "
            f"{hit.start.isoformat()}..{hit.end.isoformat()}")


def check_artifact_provenance(doc: dict, manifest: HoldoutManifest | None = None) -> None:
    """Publication/enrollment gate: reject artifacts trained on holdout data.

    Reads the artifact's training window from its provenance
    (``train_start``/``train_end`` or ``training_window``) -- an artifact
    that cannot state its window fails closed.
    """
    manifest = manifest or load_manifest()
    provenance = doc.get("provenance") or {}
    if provenance.get("holdout_excluded") is True:
        # The producer sequestered the holdout before fitting (the
        # factory sweep drops holdout rows from variant frames), so an
        # intersecting calendar window is expected and clean.
        return
    window = provenance.get("training_window") or {}
    start = window.get("start") or provenance.get("train_start") or doc.get("train_start")
    end = window.get("end") or provenance.get("train_end") or doc.get("train_end")
    if start is None or end is None:
        raise HoldoutError("artifact does not state its training window")
    assert_no_overlap(manifest, start, end)


# --- one-time confirmation access log ---------------------------------

def read_accesses(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def confirm(path: Path, *, family: str, paired_gain_after_costs: float,
            accessed_at: datetime | None = None) -> dict:
    """Spend the family's one holdout access and record the verdict.

    Refuses a second access for the same family. The access is spent
    whether or not the confirmation passes -- that is what makes the
    holdout a firewall instead of a retry loop.
    """
    accesses = read_accesses(path)
    if any(a.get("family") == family for a in accesses):
        raise HoldoutError(f"holdout already accessed for family {family}; refused")
    passed = paired_gain_after_costs > 0
    record = {
        "family": str(family),
        "paired_gain_after_costs": float(paired_gain_after_costs),
        "passed": passed,
        "holdout_access": 1,
        "accessed_at": (accessed_at or datetime.now().astimezone()).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
    return {"holdout_access": 1, "holdout_passed": passed,
            "holdout_paired_gain_after_costs": float(paired_gain_after_costs)}
