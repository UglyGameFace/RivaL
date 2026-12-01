"""Challenger factory registry: loader, validation, sweep dispatch helpers.

FACTORY-SPEC.md §3.1/§3.2: the weekly training sweep is driven by a
declarative registry (``factory_registry.yaml`` beside this module)
instead of the hardcoded family tuple. This module owns:

- the restricted-YAML registry parser (the repo has no PyYAML
  dependency; the registry format is deliberately a flat subset),
- validation, including rejection of every method on the method
  library's KILLED list (METHOD-LIBRARY.md) and the per-lane sweep
  bound (§3.1: <= 48 variant fits per (asset, horizon) lane per run),
- the mapping from registry feature groups to the v1 feature contract
  groups the current offline trainer can mask (contract v2 groups are
  carried in the registry now and consumed once contract v2 lands).

No training happens here; ``weekly_archive`` consumes the registry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REGISTRY_VERSION = 1
MAX_VARIANTS_PER_LANE = 48
ASSETS = ("BTC", "ETH", "SOL", "XRP")
DIRECTIONAL_HORIZONS = (5, 15, 60)
DAILY_HORIZON = 1440
MODEL_SHAPES = ("logistic",)
LABELS = ("directional", "daily_cross_section", "leg_end_timing")
STATUSES = ("active", "retired")

# METHOD-LIBRARY.md KILLED list. The factory does NOT re-run these
# as-is; a materially different mechanism needs a new library entry and
# a new method_id, never one of these.
KILLED_METHOD_IDS = frozenset((
    "M2-DIRECTIONAL",               # funding predicts price (Vine 2026 / Presto 2024)
    "FAIR-VALUE-DIRECTIONAL",       # broad directional forecasting on PM/Kalshi Up/Down
    "CROSS-MARKET-DIRECTIONAL-17F",  # 17-feature cross-market directional challenger
    "PM-PRICE-DISAGREEMENT",        # disagreeing with the Polymarket price as a strategy
    "V3-STYLE-PER-STREAM-LOGISTIC",  # per-stream logistic on 10 candle features as candidate
))

# Registry feature groups that map onto v1 contract groups for the
# current trainer's groups_off masking. Contract-v2-only groups
# (cross_asset_ext, vol_compression, perp_context, prediction_market,
# cross_venue) are valid registry values; they simply do not narrow the
# v1 mask until contract v2 is the training contract. The same holds
# for the contract-v3 groups (perp gap fill): swing, trend_slope,
# vol_state, dc_state, dc_prev, dist_moments, autocorr, efficiency,
# range_pos, range_vol, boll_ext, cci, adx, illiq, osc_ext. The
# book_depth group (M5) is not a candle-derived group: it is produced
# by research/depth_features.py from the book-depth estate and, since
# contract v4, is a native contract group the trainer joins onto the
# candle frames by bar close (the sweep restores the Binance
# bookDepth estate; Bitget/Gate streams stay NaN until their sample
# estates are restored by the training job). It still does not narrow
# the v1 mask -- v1_groups_off serves only the legacy v1 ablation
# path; the sweep masks natively via groups_off_for / the v4 GROUPS.
V1_GROUP_MAP = {
    "candle": "candle",
    "multi_horizon": "multi_horizon",
    "calendar": "calendar",
    "cross_asset": "cross_asset",
    "premium": "premium",
    "funding": "funding",
    "binance_tape": "binance_tape",
}
KNOWN_FEATURE_GROUPS = frozenset(V1_GROUP_MAP) | frozenset((
    "cross_asset_ext", "vol_compression", "perp_context",
    "prediction_market", "cross_venue",
    "swing", "trend_slope", "vol_state", "dc_state", "dc_prev",
    "dist_moments", "autocorr", "efficiency", "range_pos", "range_vol",
    "boll_ext", "cci", "adx", "illiq", "osc_ext",
    "book_depth",
))

_ENTRY_FIELDS = (
    "method_id", "family", "feature_groups", "model_shape",
    "assets", "horizons", "label", "status",
)


class RegistryError(ValueError):
    """The factory registry is invalid; the sweep must not run."""


@dataclass(frozen=True)
class FactoryEntry:
    method_id: str
    family: str
    feature_groups: tuple[str, ...]
    model_shape: str
    assets: tuple[str, ...]
    horizons: tuple[int, ...]
    label: str
    status: str

    @property
    def active(self) -> bool:
        return self.status == "active"

    def v1_groups_off(self) -> tuple[str, ...]:
        """v1 contract groups this variant masks OUT for the trainer."""
        keep = {V1_GROUP_MAP[g] for g in self.feature_groups if g in V1_GROUP_MAP}
        from parlay_bot.research.archive_features import GROUPS

        return tuple(name for name in GROUPS if name not in keep)

    def groups_off_for(self, contract) -> tuple[str, ...]:
        """``contract`` groups this variant masks OUT for the trainer.

        Registry feature-group names are the contract group names
        (the v2/v3 contracts carry them natively), so the mask is
        every group in the contract the entry does not keep. Unlike
        the v1 mapping -- which silently ignores groups the v1
        contract cannot express -- a registry group the contract
        lacks raises: under a native contract nothing is dropped
        on the floor.
        """
        unknown = [g for g in self.feature_groups if g not in contract.GROUPS]
        if unknown:
            raise RegistryError(
                f"entry {self.method_id}: feature groups {unknown} are not "
                f"in contract {contract.FEATURE_CONTRACT}")
        keep = set(self.feature_groups)
        return tuple(name for name in contract.GROUPS if name not in keep)


@dataclass(frozen=True)
class Registry:
    version: int
    entries: tuple[FactoryEntry, ...]

    def active_entries(self) -> tuple[FactoryEntry, ...]:
        return tuple(e for e in self.entries if e.active)

    def entry_for_family(self, family: str) -> FactoryEntry | None:
        for entry in self.entries:
            if entry.family == family:
                return entry
        return None

    def families(self) -> tuple[str, ...]:
        return tuple(e.family for e in self.entries)


def default_registry_path() -> Path:
    return Path(__file__).with_name("factory_registry.yaml")


# --- restricted YAML subset parser -------------------------------------
# Supports exactly what the registry uses: top-level ``key: value``
# scalars, one ``entries:`` block list of flat mappings, flow lists
# ``[a, b]``, quoted or bare scalars, and ``#`` comments.

def _scalar(token: str):
    token = token.strip()
    if token.startswith("[") and token.endswith("]"):
        inner = token[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part) for part in inner.split(",")]
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if token in ("true", "false"):
        return token == "true"
    return token


def _strip_comment(line: str) -> str:
    if "#" not in line:
        return line
    out, quote = [], None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out)


def parse_registry_text(text: str) -> dict:
    doc: dict = {}
    entries: list[dict] = []
    in_entries = False
    current: dict | None = None
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_entries = False
            current = None
            key, _, value = stripped.partition(":")
            if key.strip() == "entries":
                in_entries = True
                doc["entries"] = entries
            else:
                doc[key.strip()] = _scalar(value)
            continue
        if not in_entries:
            raise RegistryError(f"unexpected indented line: {raw!r}")
        if stripped.startswith("- "):
            current = {}
            entries.append(current)
            stripped = stripped[2:]
            if not stripped:
                continue
        if current is None:
            raise RegistryError(f"entry field outside an entry: {raw!r}")
        key, _, value = stripped.partition(":")
        current[key.strip()] = _scalar(value)
    doc.setdefault("entries", entries)
    return doc


def _entry_from_raw(raw: dict, index: int) -> FactoryEntry:
    missing = [f for f in _ENTRY_FIELDS if f not in raw]
    if missing:
        raise RegistryError(f"registry entry {index} missing fields: {missing}")
    method_id = str(raw["method_id"])
    if method_id.upper() in KILLED_METHOD_IDS:
        raise RegistryError(
            f"registry entry {index}: method {method_id} is on the KILLED "
            "list and must not be re-run as-is (METHOD-LIBRARY.md)")
    feature_groups = tuple(str(g) for g in raw["feature_groups"])
    unknown = [g for g in feature_groups if g not in KNOWN_FEATURE_GROUPS]
    if unknown:
        raise RegistryError(f"registry entry {index}: unknown feature groups {unknown}")
    assets = tuple(str(a).upper() for a in raw["assets"])
    if not assets or any(a not in ASSETS for a in assets):
        raise RegistryError(f"registry entry {index}: invalid assets {assets}")
    horizons = tuple(int(h) for h in raw["horizons"])
    label = str(raw["label"])
    if label not in LABELS:
        raise RegistryError(f"registry entry {index}: invalid label {label!r}")
    if label == "directional" and any(h not in DIRECTIONAL_HORIZONS for h in horizons):
        raise RegistryError(f"registry entry {index}: invalid directional horizons {horizons}")
    if label == "daily_cross_section" and horizons != (DAILY_HORIZON,):
        raise RegistryError(
            f"registry entry {index}: daily_cross_section horizon must be "
            f"({DAILY_HORIZON},), got {horizons}")
    if label == "leg_end_timing" and any(h not in DIRECTIONAL_HORIZONS for h in horizons):
        raise RegistryError(
            f"registry entry {index}: leg_end_timing horizons must be "
            f"directional horizons {DIRECTIONAL_HORIZONS}, got {horizons}")
    status = str(raw["status"])
    if status not in STATUSES:
        raise RegistryError(f"registry entry {index}: invalid status {status!r}")
    model_shape = str(raw["model_shape"])
    if model_shape not in MODEL_SHAPES:
        raise RegistryError(f"registry entry {index}: invalid model_shape {model_shape!r}")
    return FactoryEntry(
        method_id=method_id, family=str(raw["family"]),
        feature_groups=feature_groups, model_shape=model_shape,
        assets=assets, horizons=horizons, label=label, status=status)


def validate_registry(doc: dict) -> Registry:
    if int(doc.get("version", 0)) != REGISTRY_VERSION:
        raise RegistryError(f"unsupported registry version: {doc.get('version')!r}")
    entries = tuple(_entry_from_raw(raw, i) for i, raw in enumerate(doc.get("entries", ())))
    families = [e.family for e in entries]
    if len(set(families)) != len(families):
        raise RegistryError("registry has duplicate family names")
    lanes: dict[tuple[str, int], int] = {}
    for entry in entries:
        if not entry.active:
            continue
        for asset in entry.assets:
            for horizon in entry.horizons:
                lanes[(asset, horizon)] = lanes.get((asset, horizon), 0) + 1
    over = {lane: n for lane, n in lanes.items() if n > MAX_VARIANTS_PER_LANE}
    if over:
        raise RegistryError(
            f"sweep bound exceeded: lanes over {MAX_VARIANTS_PER_LANE} variants: {over}")
    return Registry(version=REGISTRY_VERSION, entries=entries)


def load_registry(path: Path | None = None) -> Registry:
    text = (path or default_registry_path()).read_text()
    return validate_registry(parse_registry_text(text))


# --- automatic retirement (FACTORY-SPEC §3.7, step 8) -------------------

RETIRE_OFFLINE_FAILURES = 8
RETIRE_SHADOW_DAYS = 90
RETIRE_SETTLED_WINDOWS = 150


def retirement_decision(outcomes, *, shadow_days: int = 0,
                        settled_windows: int = 0,
                        paired_gain: float | None = None) -> str | None:
    """Retirement reason for a family, or None while it keeps its slot.

    (a) offline gates failed in 8 consecutive weekly runs, or
    (b) after 90 days of shadow issuance it has >= 150 settled windows
        and a negative paired after-cost gain.
    Reviving a retired family is a human PR citing new evidence -- the
    sweep never un-retires.
    """
    recent = list(outcomes)[-RETIRE_OFFLINE_FAILURES:]
    if len(recent) == RETIRE_OFFLINE_FAILURES and all(
            o in ("rejected", "blocked", "error") for o in recent):
        return ("offline gates failed in 8 consecutive weekly runs")
    if (shadow_days >= RETIRE_SHADOW_DAYS
            and settled_windows >= RETIRE_SETTLED_WINDOWS
            and paired_gain is not None and paired_gain < 0):
        return ("90+ days of shadow issuance with >= 150 settled windows "
                "and a negative paired after-cost gain")
    return None


def apply_retirement(text: str, family: str, reason: str) -> str:
    """Registry text with ``family`` flipped to retired (line edit).

    Preserves the file's formatting and comments; appends the reason as
    a comment above the entry so the registry itself carries the kill
    record.
    """
    lines = text.splitlines()
    out: list[str] = []
    in_target = False
    changed = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- method_id:"):
            in_target = False
        if stripped.startswith("family:"):
            in_target = stripped.partition(":")[2].strip() == family
            if in_target:
                out.append(f"    # retired: {reason}")
        if in_target and stripped.startswith("status:"):
            replaced = line.replace("status: active", "status: retired")
            if replaced != line:
                changed = True
                line = replaced
            in_target = False
        out.append(line)
    if not changed:
        raise RegistryError(f"family {family} not found active in registry text")
    return "\n".join(out) + "\n"
