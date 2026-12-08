"""Standing family exclusions from shadow issuance.

Created by the owner-ordered collection cuts of 2026-12-08. The
collection audit measured the Model Lab's auto-generated variants at
47.5% of all shadow issuance (~120 MB/day of the shadow ledger's
~253 MB/day) with no lab family ever promoted. The census behind this
list graded every ``lab_*`` variant on its own settled record: a
variant belongs here when it has had a fair sample -- at least
``MIN_SETTLED`` graded outcomes -- and has never beaten the market
baseline it is graded against (its mean Brier is no better than the
mean baseline Brier on the same rows, overall and in every
asset/horizon scope with a meaningful sample). Variants that beat the
baseline anywhere they contend stay issuing.

How this differs from the neighbours:

- ``early_stop`` is a self-acting, per-stream rule (paired loss against
  the incumbent over 7 days). This list is deliberate and family-wide:
  a human-ordered census populates it, and it is consulted at issuance
  for every stream.
- ``RETIRED_SHADOW_FAMILIES`` is a code-level retirement of named
  designs judged by the promotion gate. Exclusion is a data-level
  stop: the family is not retired, its stored rows are untouched, and
  deleting its row here re-admits it -- that deletion is the reversal,
  done on purpose, never by the code itself.

What an exclusion does and does not do:

- It only stops NEW shadow rows for the family. Rows already issued
  keep settling and stay in the ledger. Nothing is deleted.
- It never touches the main model, promotion, or what serves live
  calls. An excluded family was not serving.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

_LOG = logging.getLogger(__name__)

# Kill switch for the list itself. False: no family is excluded at
# issuance and the recorded rows stay as a record.
ENABLED = True
RULE_VERSION = "lab-baseline-census-20261208-v1"
# The fair-sample floor the 2026-12-08 census applied: a variant with
# fewer graded outcomes than this has not had its chance yet.
MIN_SETTLED = 300

SCHEMA = """CREATE TABLE IF NOT EXISTS rival_shadow_family_exclusions (
    family TEXT PRIMARY KEY,
    stopped_at TEXT NOT NULL, rule_version TEXT NOT NULL,
    settled INTEGER NOT NULL,
    model_brier DOUBLE PRECISION NOT NULL,
    baseline_brier DOUBLE PRECISION NOT NULL,
    note TEXT NOT NULL DEFAULT ''
)"""


def excluded_families(conn) -> frozenset[str]:
    """Every excluded family. Call on the issuing connection."""
    if not ENABLED:
        return frozenset()
    rows = conn.execute(
        "SELECT family FROM rival_shadow_family_exclusions").fetchall()
    return frozenset(str(row["family"]) for row in rows)


class FamilyExclusion:
    def __init__(self, store):
        self.store = store

    def initialize(self) -> None:
        with self.store.connect() as conn:
            conn.execute(SCHEMA)

    def record(self, entries, *, now: datetime | None = None) -> list[str]:
        """Persist exclusions from census entries; returns the new ones.

        Each entry carries family, settled, model_brier, baseline_brier
        and an optional note -- the measured record the stop rests on,
        stored with the stop so the evidence travels with the decision.
        """
        if not ENABLED:
            return []
        stamp = (now or datetime.now(UTC))
        if stamp.utcoffset() is None:
            raise ValueError("family exclusion requires a UTC-aware clock")
        clock = stamp.astimezone(UTC).isoformat()
        self.initialize()
        new = []
        with self.store.connect() as conn:
            for entry in entries or ():
                saved = conn.execute(
                    """INSERT INTO rival_shadow_family_exclusions (
                         family,stopped_at,rule_version,settled,
                         model_brier,baseline_brier,note)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT DO NOTHING""",
                    (str(entry["family"]), clock, RULE_VERSION,
                     int(entry["settled"]), float(entry["model_brier"]),
                     float(entry["baseline_brier"]),
                     str(entry.get("note", ""))),
                ).rowcount
                if saved:
                    new.append(str(entry["family"]))
        for family in new:
            # Breadth control, not a host fault: warning level, like the
            # early-stop records.
            _LOG.warning(
                "RivaL family exclusion family=%s: no new shadow rows, "
                "existing rows keep settling", family)
        return new

    def exclusions(self) -> list[dict]:
        """Every recorded exclusion, newest first (for cards and reports)."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT family,stopped_at,rule_version,settled,
                          model_brier,baseline_brier,note
                   FROM rival_shadow_family_exclusions
                   ORDER BY stopped_at DESC, family""",
            ).fetchall()
        return [dict(row) for row in rows]
