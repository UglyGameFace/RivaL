"""Runtime serving set for the archive-serving model (archive_v1).

Spec §2.2/§2.8, Phase 2: the offline-trained archive artifact enters the
bot through the Drive candidate import loop, is stored here (one row per
(asset, horizon, artifact)), and issues shadow forecasts beside the
incumbent every 5-minute cycle. It never serves until Route B promotes it
(`family_governance.selected()`), and the kill switch in
``forward_audit.ISSUE_ARCHIVE_V1_CHALLENGERS`` stops issuance.

The artifact document is validated by ``research.archive_training`` on
import: provider hashes (never normalized hashes), feature contract and
digest, calibration evaluated, offline gates passed. The Drive-manifest
byte cross-check that the historical-candidate path applies
(``fetch_manifests_for_payload``) only understands historical-candidate
documents, so it does not apply to archive documents: the import verifies
the artifact's own provenance claims, and the missing byte-level
manifest cross-check is a known Phase 2 limitation, not a silent pass.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from datetime import UTC, datetime

from parlay_bot.perpetuals import offline_model_pins
from parlay_bot.research import archive_training

_LOG = logging.getLogger(__name__)

FAMILY = "archive_v1"
SCHEMA = archive_training.SCHEMA


def model_sha256(doc: dict) -> str:
    """Artifact SHA: canonical JSON of the document (the pooled precedent)."""
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def is_archive_document(payload: bytes) -> bool:
    return b'"rival-archive-model-v1"' in payload[:4096] or \
        b'"schema":"rival-archive-model-v1"' in payload


class ArchiveModelSet:
    """Imported archive models in the database; serves the pinned one.

    Mirrors ``PooledModelSet``: one stored row per trained file. Import
    takes the newest usable artifact, but the shadow slot serves the
    pinned artifact (D14) -- see ``offline_model_pins`` for the pin rules.
    """

    REFRESH_SECONDS = 600

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False
        self._active: dict[tuple[str, int], dict] = {}
        self._loaded_at: float | None = None
        self._signature: tuple | None = None
        self._pending_usable = True

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS rival_archive_models (
                    asset TEXT NOT NULL, horizon_minutes INTEGER NOT NULL,
                    model_sha256 TEXT NOT NULL, trained_through TEXT NOT NULL,
                    gates_passed INTEGER NOT NULL, imported_at TEXT NOT NULL,
                    drive_file_id TEXT NOT NULL, document TEXT NOT NULL,
                    PRIMARY KEY(asset, horizon_minutes, model_sha256)
                )"""
            )
        offline_model_pins.initialize(self.store)
        self._ready = True

    def imported_file_ids(self) -> frozenset[str]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT drive_file_id FROM rival_archive_models"
            ).fetchall()
        return frozenset(str(r["drive_file_id"]) for r in rows)

    def import_document(self, file_id: str, payload: bytes) -> int:
        """Validate and store one artifact; 0 when already imported.

        ``validate()`` raises ValueError on any artifact that must not
        enter the import path (wrong schema/family/contract/digest,
        non-finite weights, uncalibrated, missing provider hashes, a
        provider hash that is the normalized hash, gates not passed).
        """
        doc = archive_training.validate(json.loads(payload))
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_archive_models
                   (asset,horizon_minutes,model_sha256,trained_through,
                    gates_passed,imported_at,drive_file_id,document)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (doc["asset"], int(doc["horizon_minutes"]), model_sha256(doc),
                 str(doc["trained_through"]),
                 int(doc.get("gates_passed") is True),
                 datetime.now(UTC).isoformat(), file_id, payload.decode()),
            )
        self._loaded_at = None
        return row.rowcount

    def active(self, asset: str, horizon: int, *,
               now: datetime | None = None) -> dict | None:
        """Pinned artifact for (asset, horizon), or None."""
        if (self._loaded_at is None
                or time.monotonic() - self._loaded_at > self.REFRESH_SECONDS):
            self._reload(now)
        return self._active.get((asset, int(horizon)))

    def serving(self, asset: str, horizon: int, *,
                now: datetime | None = None) -> list[dict]:
        doc = self.active(asset, horizon, now=now)
        return [doc] if doc is not None else []

    def usable_docs(self, asset: str, horizon: int, *,
                    now: datetime | None = None) -> list[dict]:
        """Usable artifacts for (asset, horizon), newest first, annotated."""
        self.initialize()
        order = """FROM rival_archive_models
                   WHERE asset=? AND horizon_minutes=? AND gates_passed=1
                   ORDER BY trained_through DESC, imported_at DESC"""
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT document " + order, (asset, int(horizon))
            ).fetchall()
        docs = []
        for row in rows:
            try:
                doc = archive_training.validate(json.loads(row["document"]))
            except (ValueError, TypeError, KeyError):
                continue
            if not archive_training.usable(doc, now=now):
                continue
            clean = {k: v for k, v in doc.items() if not k.startswith("_")}
            # Hash the canonical document BEFORE annotating it: the
            # stored _sha256 must equal the hash of the document as
            # published (the pooled precedent).
            sha = model_sha256(clean)
            clean["_family"] = FAMILY
            clean["_sha256"] = sha
            docs.append(clean)
        return docs

    def queued(self, asset: str, horizon: int, *,
               now: datetime | None = None) -> list[dict]:
        """Usable artifacts waiting behind the pinned one, newest first.

        A rejected fit is not queued: it will never be admitted again.
        """
        active = self.active(asset, horizon, now=now)
        docs = self.usable_docs(asset, horizon, now=now)
        rejected = offline_model_pins.rejected_shas(
            self.store, FAMILY, asset, horizon)
        if active is None:
            return [d for d in docs if d["_sha256"] not in rejected]
        return [d for d in docs
                if d["_sha256"] != active["_sha256"]
                and d["_sha256"] not in rejected]

    def queue_depth(self, asset: str, horizon: int, *,
                    now: datetime | None = None) -> int:
        """Number of usable fits waiting behind the pinned one."""
        return len(self.queued(asset, horizon, now=now))

    def _reload(self, now) -> None:
        self.initialize()
        order = """FROM rival_archive_models
                   WHERE gates_passed=1
                   ORDER BY trained_through DESC, imported_at DESC"""
        with self.store.connect() as conn:
            signature = tuple(
                (str(r["asset"]), int(r["horizon_minutes"]),
                 str(r["model_sha256"]))
                for r in conn.execute(
                    "SELECT asset, horizon_minutes, model_sha256 " + order
                ).fetchall()
            ) + offline_model_pins.pin_signature(self.store, FAMILY)
            if (signature == self._signature and not self._pending_usable):
                self._loaded_at = time.monotonic()
                return
            rows = conn.execute(
                "SELECT asset, horizon_minutes, document " + order
            ).fetchall()
        pending_usable = False
        usable_by_key: dict[tuple[str, int], list[dict]] = {}
        for row in rows:
            key = (str(row["asset"]), int(row["horizon_minutes"]))
            try:
                doc = archive_training.validate(json.loads(row["document"]))
            except (ValueError, TypeError, KeyError):
                continue
            if not archive_training.usable(doc, now=now):
                # Trained through a time not yet reached: it becomes usable
                # later without any row changing, so keep reloading in full.
                pending_usable = pending_usable or doc.get("gates_passed") is True
                continue
            clean = {k: v for k, v in doc.items() if not k.startswith("_")}
            # Hash the canonical document BEFORE annotating it: the
            # stored _sha256 must equal the hash of the document as
            # published (the pooled precedent).
            sha = model_sha256(clean)
            clean["_family"] = FAMILY
            clean["_sha256"] = sha
            usable_by_key.setdefault(key, []).append(clean)
        active: dict[tuple[str, int], dict] = {}
        for (asset, horizon), docs in usable_by_key.items():
            chosen = offline_model_pins.select_pinned(
                self.store, FAMILY, asset, horizon, docs, now=now)
            if chosen is not None:
                active[(asset, horizon)] = chosen
        self._active = active
        self._signature = signature
        self._pending_usable = pending_usable
        self._loaded_at = time.monotonic()


def archive_calls(model_set, *, asset, horizon, vector,
                  now: datetime | None = None) -> list[dict]:
    """One shadow call for the active archive artifact, or none.

    ``vector`` is the (values, flags) tuple from
    ``archive_features.live_vector`` for this stream's candles. No call
    when there is no usable artifact, when the vector is unavailable, or
    when every feature group is unavailable (the flow_v3 skip rule).
    Never raises: an unavailable challenger is an empty list, never a
    failed incumbent cycle.
    """
    if model_set is None or vector is None:
        return []
    try:
        values, flags = vector
        if all(float(f) == 0 for f in flags):
            return []
        doc = model_set.active(asset, horizon, now=now)
        if doc is None:
            return []
        # The active document carries _family/_sha256 annotations; the
        # stored _sha256 is the canonical-document hash (the pooled
        # precedent), so use it rather than rehashing the annotated doc.
        return [{"family": FAMILY,
                 "probability": archive_training.probability(doc, values),
                 "training_rows": int(doc.get("training_rows") or 0),
                 "model_sha256": doc.get("_sha256") or model_sha256(doc)}]
    except (ValueError, KeyError, TypeError, OverflowError):
        _LOG.warning("RivaL archive model call unavailable asset=%s horizon=%s",
                     asset, horizon)
        return []


def artifact_identity(store, asset: str, horizon: int) -> dict | None:
    """Pinned artifact for (asset, horizon), or None.

    The pinning identity for the ``selected()`` branch (spec §3.4, D14):
    feature digest, weights SHA recomputed from the stored weights (never
    trusted from a stored column), trained-through, and the graded count
    read live from the shadow ledger -- the number of settled archive_v1
    rows for this (asset, horizon) under the pinned artifact's document
    hash only. A queued fit's rows never count toward the pinned fit.
    """
    try:
        doc = ArchiveModelSet(store).active(asset, horizon)
    except Exception:  # noqa: BLE001 - fail closed to the incumbent
        return None
    if doc is None:
        return None
    try:
        identity = archive_training.artifact_identity(doc)
    except (ValueError, KeyError, TypeError):
        return None
    try:
        with store.connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts
                   WHERE family=? AND asset=? AND horizon_minutes=?
                   AND training_sha256=?
                   AND settled_at IS NOT NULL AND outcome_up IN (0,1)""",
                (FAMILY, asset, int(horizon), doc["_sha256"]),
            ).fetchone()
        graded = int(row["n"]) if row is not None else 0
    except Exception:  # noqa: BLE001 - fail closed to the incumbent
        return None
    return {**identity, "model_sha256": doc["_sha256"], "graded_count": graded}


def calibration_status(store, asset: str, horizon: int) -> dict:
    """Calibration record for receipts; unevaluated until an artifact ships."""
    try:
        doc = ArchiveModelSet(store).active(asset, horizon)
    except Exception:  # noqa: BLE001 - fail closed to the incumbent
        doc = None
    if doc is None:
        return {"method": "platt", "status": "unevaluated"}
    calibration = dict(doc.get("calibration") or {})
    calibration.setdefault("method", "platt")
    calibration.setdefault("status", "unevaluated")
    return calibration


# --- Factory enrollment (FACTORY-SPEC step 6) ---------------------------
# A factory artifact is an archive-training document carrying a
# ``factory`` block ({method_id, family}) produced by the registry
# sweep. Enrollment is generalized beyond the archive_v1 payload: the
# artifact's FEATURE_DIGEST must match a known contract (v1-v4) and
# its factory family must appear, active, in the registry. Enrollment
# starts shadow issuance into the forward ledgers; Path B's
# FamilyPromotion then treats the family as an ordinary citizen.

import os

from parlay_bot.research import archive_features as _features_v1
from parlay_bot.research import archive_features_v2 as _features_v2
from parlay_bot.research import archive_features_v3 as _features_v3
from parlay_bot.research import archive_features_v4 as _features_v4

KNOWN_CONTRACT_DIGESTS = {
    _features_v1.FEATURE_DIGEST: _features_v1,
    _features_v2.FEATURE_DIGEST: _features_v2,
    _features_v3.FEATURE_DIGEST: _features_v3,
    _features_v4.FEATURE_DIGEST: _features_v4,
}


def issuance_enabled(family: str) -> bool:
    """Per-family kill switch: ISSUE_<FAMILY>_CHALLENGERS, default ON."""
    raw = os.getenv(f"ISSUE_{family.upper()}_CHALLENGERS")
    return raw is None or raw.strip().lower() not in ("0", "false", "off", "no")


def validate_factory_document(doc: dict) -> dict:
    """Fail closed on any factory artifact that must not enroll."""
    factory_block = doc.get("factory") if isinstance(doc, dict) else None
    if not isinstance(factory_block, dict):
        raise TypeError("not a factory model document")
    digest = doc.get("feature_digest")
    contract = KNOWN_CONTRACT_DIGESTS.get(digest)
    if contract is None:
        raise ValueError("factory model feature digest matches no known contract")
    if doc.get("feature_contract") != contract.FEATURE_CONTRACT:
        raise ValueError("factory model feature contract mismatch")
    if tuple(doc.get("features", ())) != contract.FEATURES:
        raise ValueError("factory model built for different inputs")
    weights = doc.get("weights")
    if not isinstance(weights, list) or len(weights) != len(contract.FEATURES) + 1:
        raise ValueError("factory model weights have the wrong width")
    if not all(isinstance(w, (int, float)) and math.isfinite(w) for w in weights):
        raise ValueError("factory model weights are not finite")
    calibration = doc.get("calibration") or {}
    if calibration.get("status") != "evaluated":
        raise ValueError("factory model calibration did not pass its gate")
    if doc.get("gates_passed") is not True:
        raise ValueError("factory model did not pass its offline gates")
    from parlay_bot.research.factory import load_registry

    entry = load_registry().entry_for_family(str(factory_block.get("family")))
    if entry is None:
        raise ValueError("factory family is not in the registry")
    if not entry.active:
        raise ValueError("factory family is retired in the registry")
    if str(factory_block.get("method_id")) != entry.method_id:
        raise ValueError("factory method_id does not match the registry entry")
    # Locked-holdout discipline: a factory artifact must state its
    # training window, and the window must not touch the holdout.
    from parlay_bot.research.factory_holdout import check_artifact_provenance

    check_artifact_provenance(doc)
    return doc


class FactoryModelSet:
    """Imported factory artifacts, one table beside the archive set."""

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS rival_factory_models (
                    asset TEXT NOT NULL, horizon_minutes INTEGER NOT NULL,
                    family TEXT NOT NULL, model_sha256 TEXT NOT NULL,
                    trained_through TEXT NOT NULL,
                    imported_at TEXT NOT NULL, drive_file_id TEXT NOT NULL,
                    document TEXT NOT NULL,
                    PRIMARY KEY(asset, horizon_minutes, family, model_sha256)
                )"""
            )
        self._ready = True

    def import_document(self, file_id: str, payload: bytes) -> int:
        doc = validate_factory_document(json.loads(payload))
        self.initialize()
        family = str(doc["factory"]["family"])
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_factory_models
                   (asset,horizon_minutes,family,model_sha256,trained_through,
                    imported_at,drive_file_id,document)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (doc["asset"], int(doc["horizon_minutes"]), family,
                 model_sha256(doc), str(doc["trained_through"]),
                 datetime.now(UTC).isoformat(), file_id, payload.decode()),
            )
        return row.rowcount

    def active(self, asset: str, horizon: int, family: str, *,
               now: datetime | None = None) -> dict | None:
        """Newest usable artifact for (asset, horizon, family), or None."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT document FROM rival_factory_models
                   WHERE asset=? AND horizon_minutes=? AND family=?
                   ORDER BY trained_through DESC, imported_at DESC""",
                (asset, int(horizon), family),
            ).fetchall()
        stamp = now or datetime.now(UTC)
        for row in rows:
            try:
                doc = validate_factory_document(json.loads(row["document"]))
            except (ValueError, TypeError, KeyError):
                continue
            trained = datetime.fromisoformat(str(doc["trained_through"]))
            trained = trained if trained.utcoffset() else trained.replace(tzinfo=UTC)
            if trained >= stamp:
                continue
            clean = {k: v for k, v in doc.items() if not k.startswith("_")}
            clean["_family"] = family
            clean["_sha256"] = model_sha256(clean)
            return clean
        return None


def factory_calls(model_set, *, family: str, asset: str, horizon: int,
                  vector, now: datetime | None = None) -> list[dict]:
    """One shadow call for an enrolled factory family, or none.

    Honors the per-family kill switch before anything else. v1-contract
    artifacts serve through archive_training.probability (the artifact
    is an archive document plus its factory block); v2-contract
    artifacts evaluate through the shared logistic runtime. Never
    raises: an unavailable challenger is an empty list.
    """
    if model_set is None or vector is None or not issuance_enabled(family):
        return []
    try:
        values, flags = vector
        if all(float(f) == 0 for f in flags):
            return []
        doc = model_set.active(asset, horizon, family, now=now)
        if doc is None:
            return []
        if doc["feature_digest"] == _features_v1.FEATURE_DIGEST:
            probability = archive_training.probability(doc, values)
        else:
            from parlay_bot.research.logistic_runtime import calibrated_probability

            probability = calibrated_probability(
                doc, list(values), serve_clamp=archive_training.SERVE_CLAMP)
        return [{"family": family, "probability": probability,
                 "training_rows": int(doc.get("training_rows") or 0),
                 "model_sha256": doc.get("_sha256") or model_sha256(doc)}]
    except (ValueError, KeyError, TypeError, OverflowError):
        _LOG.warning("RivaL factory model call unavailable family=%s asset=%s horizon=%s",
                     family, asset, horizon)
        return []


def factory_calls_all(model_set, *, asset: str, horizon: int, vector,
                      now: datetime | None = None) -> list[dict]:
    """Shadow calls for every active registry family with an artifact."""
    if model_set is None or vector is None:
        return []
    from parlay_bot.research.factory import load_registry

    items: list[dict] = []
    for entry in load_registry().active_entries():
        if entry.label != "directional":
            continue
        if asset not in entry.assets or horizon not in entry.horizons:
            continue
        items.extend(factory_calls(
            model_set, family=entry.family, asset=asset, horizon=horizon,
            vector=vector, now=now))
    return items
