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
from collections import Counter
from collections.abc import Mapping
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

# --- Live serving failures (loud, counted, never silent) ----------------
# A factory artifact whose contract vector is missing or wrong-width
# must not vanish quietly: every serving failure increments this
# counter and logs at ERROR. The counter is in-process (it resets on
# restart); the ERROR log lines are the durable trace.
SERVING_FAILURES: Counter = Counter()


def serving_failure_counts() -> dict[str, int]:
    """Counted factory serving failures as {"family|reason": count}."""
    return {f"{family}|{reason}": count
            for (family, reason), count in sorted(SERVING_FAILURES.items())}


def _record_serving_failure(family: str, asset: str, horizon: int,
                            reason: str, digest: str | None = None) -> None:
    SERVING_FAILURES[(family, reason)] += 1
    _LOG.error(
        "RivaL factory serving failure family=%s asset=%s horizon=%s "
        "reason=%s digest=%s count=%d",
        family, asset, horizon, reason, digest,
        SERVING_FAILURES[(family, reason)])


def _resolve_contract_vector(vector, digest: str):
    """The (values, flags) built for one contract digest, or None.

    ``vector`` may be a mapping {feature_digest: (values, flags)} or a
    callable taking the digest (the live cycle's per-contract build),
    or a bare (values, flags) tuple. A bare tuple is the v1 contract's
    vector by provenance -- every pre-dispatch caller built exactly
    that -- so it resolves only for the v1 digest; for any other
    contract it is a missing vector, never a guessed fallback.
    """
    if vector is None:
        return None
    if callable(vector):
        return vector(digest)
    if isinstance(vector, Mapping):
        return vector.get(digest)
    return vector if digest == _features_v1.FEATURE_DIGEST else None


def build_contract_vectors(candles, *, asset: str, btc_candles=None,
                           context=None, digests) -> dict:
    """Live (values, flags) per requested contract digest for one stream.

    Each contract's own ``live_vector`` builder runs on the same raw
    inputs the v1 vector is built from. Optional inputs no live source
    feeds yet (perp context, prediction-market probabilities, cross-
    venue closes, depth values) stay unset, so those groups are NaN
    with flag 0 -- the contracts' honest-absence discipline, identical
    to an unrestored training stream. A builder that raises or returns
    None leaves its digest out of the mapping; an enrolled artifact
    for that contract then fails loud in ``factory_calls`` instead of
    silently sitting dark.
    """
    vectors: dict = {}
    for digest in digests:
        module = KNOWN_CONTRACT_DIGESTS.get(digest)
        if module is None or digest == _features_v1.FEATURE_DIGEST:
            continue
        try:
            built = module.live_vector(
                candles, asset=asset, btc_candles=btc_candles,
                context=context)
        except Exception:  # noqa: BLE001 - one contract never blocks the rest
            _LOG.exception(
                "RivaL factory contract vector unavailable digest=%s asset=%s",
                digest, asset)
            continue
        if built is not None:
            vectors[digest] = built
    return vectors


def is_factory_document(payload: bytes) -> bool:
    """Cheap routing probe for factory artifacts in the import loop.

    Factory documents carry the archive schema string, so the archive
    probe would claim them first if the factory branch did not run
    before it; they would then land in the archive set, whose pin never
    serves a factory family. A payload is a factory document only when
    its top-level ``factory`` block names a method and family -- the
    full validation stays in ``validate_factory_document``.
    """
    if b'"factory"' not in payload[:8192]:
        return False
    try:
        doc = json.loads(payload)
    except (ValueError, UnicodeError):
        return False
    if not isinstance(doc, dict):
        return False
    block = doc.get("factory")
    return (
        isinstance(block, dict)
        and isinstance(block.get("family"), str)
        and isinstance(block.get("method_id"), str)
    )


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

    def imported_file_ids(self) -> frozenset[str]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT drive_file_id FROM rival_factory_models"
            ).fetchall()
        return frozenset(str(r["drive_file_id"]) for r in rows)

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

    def active_digests(self, asset: str, *,
                       now: datetime | None = None) -> set[str]:
        """Known-contract digests with a usable-window artifact for asset.

        A build/no-build signal for the live cycle (which contract
        vectors are worth computing for this asset), read from the
        stored documents' own claims. It deliberately does not run
        full validation: an artifact that would fail ``active()``'s
        validation only costs a vector build that goes unused, never
        an issuance.
        """
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT document FROM rival_factory_models
                   WHERE asset=?""",
                (asset,),
            ).fetchall()
        stamp = now or datetime.now(UTC)
        digests: set[str] = set()
        for row in rows:
            try:
                doc = json.loads(row["document"])
                trained = datetime.fromisoformat(str(doc["trained_through"]))
                trained = trained if trained.utcoffset() else trained.replace(tzinfo=UTC)
                if trained >= stamp:
                    continue
                digest = doc.get("feature_digest")
                if digest in KNOWN_CONTRACT_DIGESTS:
                    digests.add(digest)
            except (ValueError, TypeError, KeyError):
                continue
        return digests


def factory_calls(model_set, *, family: str, asset: str, horizon: int,
                  vector, now: datetime | None = None) -> list[dict]:
    """One shadow call for an enrolled factory family, or none.

    Honors the per-family kill switch before anything else. The
    artifact's recorded ``feature_digest`` selects the contract: the
    live vector built for THAT contract is resolved from ``vector``
    (see ``_resolve_contract_vector``) and served through
    ``archive_training.probability`` under its own contract, so the
    artifact's native feature-group masks apply exactly as trained.
    The v1 path is the pre-dispatch behavior unchanged. A missing or
    wrong-width contract vector fails loud (counted, ERROR-logged) --
    never a silent skip and never a wrong-width fallback. Never
    raises: a failed challenger is an empty list.
    """
    if model_set is None or vector is None or not issuance_enabled(family):
        return []
    digest: str | None = None
    try:
        doc = model_set.active(asset, horizon, family, now=now)
        if doc is None:
            return []
        digest = doc["feature_digest"]
        contract = KNOWN_CONTRACT_DIGESTS.get(digest)
        if contract is None:
            _record_serving_failure(
                family, asset, horizon, "unknown_contract_digest", digest)
            return []
        resolved = _resolve_contract_vector(vector, digest)
        if resolved is None:
            _record_serving_failure(
                family, asset, horizon, "contract_vector_missing", digest)
            return []
        values, flags = resolved
        if len(values) != len(contract.FEATURES):
            _record_serving_failure(
                family, asset, horizon, "width_mismatch", digest)
            return []
        if all(float(f) == 0 for f in flags):
            return []
        if digest == _features_v1.FEATURE_DIGEST:
            probability = archive_training.probability(doc, values)
        else:
            probability = archive_training.probability(
                doc, values, contract=contract)
        return [{"family": family, "probability": probability,
                 "training_rows": int(doc.get("training_rows") or 0),
                 "model_sha256": doc.get("_sha256") or model_sha256(doc)}]
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        _record_serving_failure(
            family, asset, horizon, type(exc).__name__, digest)
        return []


def factory_calls_all(model_set, *, asset: str, horizon: int, vector,
                      now: datetime | None = None) -> list[dict]:
    """Shadow calls for every active registry family with an artifact.

    ``vector`` is forwarded to ``factory_calls`` per family, where it
    resolves by each artifact's own feature digest (a per-contract
    mapping from the live cycle, or the legacy bare v1 tuple).
    Non-directional label kinds (e.g. M9 leg timing) never issue here
    by construction.
    """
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


def factory_timing_calls_all(model_set, *, asset: str, horizon: int, vector,
                             now: datetime | None = None) -> list[dict]:
    """Shadow calls for every active leg_end_timing registry family.

    The mirror of ``factory_calls_all`` for the non-directional label
    kinds: entries whose label is ``leg_end_timing`` (M9) are served
    here, and only here. Their probability is P(the live DC leg ends
    within the horizon) -- a timing forecast, never a direction -- so
    the caller writes these items to the timing ledger
    (``factory_timing.FactoryTimingLedger``), never to the directional
    shadow ledger that ``factory_calls_all`` feeds. Directional
    entries are never served here, exactly as timing entries are never
    served there; the split is by registry label, pinned by tests on
    both sides.
    """
    if model_set is None or vector is None:
        return []
    from parlay_bot.research.factory import load_registry

    items: list[dict] = []
    for entry in load_registry().active_entries():
        if entry.label != "leg_end_timing":
            continue
        if asset not in entry.assets or horizon not in entry.horizons:
            continue
        items.extend(factory_calls(
            model_set, family=entry.family, asset=asset, horizon=horizon,
            vector=vector, now=now))
    return items
