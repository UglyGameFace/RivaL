"""Per-scope call-source selector for the stock lane (switch OFF).

Owner-approved plan (2026-12-10) for correctly changing the real
calls over to the self-learning challenger, part 3: a safe switch
with fallback. This module is the machinery only -- it is built,
tested, and wired, but the switch itself stays off:

- The serving source per (venue, family) scope comes from the
  ``rival_stock_call_source`` setting, written
  ``"venue:family=learner,..."``. Anything unlisted, unparsable,
  or not exactly ``learner`` resolves to the baseline. The default
  (empty) resolves every scope to the baseline, so behavior is
  exactly the pre-switch behavior and this module never touches
  the store at all.
- Automatic fallback: while any scope is armed (configured to the
  learner), ``evaluate_fallback`` watches that venue's pooled
  learner score. If it trails the market past the learner's own
  kill-switch line (mean Brier gap > 0.10 over the last 30 graded
  calls -- the identical constants and query shape as
  ``StockLearner._kill_switch_check``), every armed scope of that
  venue flips back to the baseline: an override row is recorded
  and the flip is logged. The override is durable -- a flipped
  scope stays on the baseline until an operator clears the row;
  nothing here ever flips a scope TO the learner.
- With no scope armed, ``evaluate_fallback`` returns immediately
  and writes nothing -- the fallback only arms when the flag is
  on, and it is not.

Nothing in this module issues, grades, or promotes a call. The
issuance consult point is the future promotion-day change; today
the selector records intent and stands guard over it.
"""
from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime

from parlay_bot.perpetuals.stock_learner import (
    KILL_BRIER_GAP,
    KILL_MIN_GRADED,
)

_LOG = logging.getLogger(__name__)

BASELINE = "baseline"
LEARNER = "learner"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_stock_source_overrides (
    venue TEXT NOT NULL, family TEXT NOT NULL,
    flipped_at TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY (venue, family)
);
"""


def parse_call_source_config(text: str | None) -> dict[tuple[str, str], str]:
    """Parse ``"venue:family=learner,..."`` into armed scopes.

    Only an exact ``learner`` value arms a scope; every other
    entry is ignored (the baseline is the default everywhere, so
    an ignored entry and an explicit baseline entry mean the
    same thing). Malformed entries are logged and skipped, never
    guessed at.
    """
    armed: dict[tuple[str, str], str] = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        scope_part, sep, value = part.partition("=")
        venue, colon, family = scope_part.strip().partition(":")
        if not sep or not colon or not venue.strip() \
                or not family.strip() or not value.strip():
            _LOG.warning("stock call-source entry ignored"
                         " (unparsable): %r", part)
            continue
        if value.strip().lower() != LEARNER:
            continue
        armed[(venue.strip().lower(), family.strip().lower())] = LEARNER
    return armed


def switch_armed(text: str | None) -> bool:
    """True when the setting arms at least one scope."""
    return bool(parse_call_source_config(text))


class StockCallSource:
    """Resolves the serving call source per (venue, family) scope."""

    def __init__(self, store, config_text: str | None = ""):
        self.store = store
        self._armed = parse_call_source_config(config_text)
        self._lock = threading.RLock()
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(_SCHEMA)
            self._ready = True

    # -- resolution ----------------------------------------------------------

    def configured_source(self, venue: str, family: str) -> str:
        return self._armed.get((venue.lower(), family.lower()), BASELINE)

    def armed_scopes(self) -> list[tuple[str, str]]:
        return sorted(self._armed)

    def overrides(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_source_overrides"
                " ORDER BY venue, family")]

    def _flipped(self, venue: str, family: str) -> bool:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT venue FROM rival_stock_source_overrides"
                " WHERE venue=? AND family=?",
                (venue.lower(), family.lower())).fetchone()
        return row is not None

    def effective_source(self, venue: str, family: str) -> str:
        """The source that serves this scope right now.

        A recorded fallback flip wins over the configuration: once
        a scope has flipped back, it stays on the baseline until
        an operator clears the override row.
        """
        if self.configured_source(venue, family) != LEARNER:
            return BASELINE
        self.initialize()
        if self._flipped(venue, family):
            return BASELINE
        return LEARNER

    # -- automatic fallback ----------------------------------------------------

    def evaluate_fallback(self, *, now: datetime | None = None) -> list[dict]:
        """Flip armed scopes back to the baseline on a score collapse.

        Disarmed (the default) is a strict no-op: no store reads or
        writes, no table creation. Armed: for each venue with an
        armed, not-yet-flipped scope, apply the learner's own
        kill-switch test to that venue's pooled graded shadow
        calls; on a trip, record an override for every armed scope
        of the venue and log it. Returns the flips made this pass.
        """
        pending = [scope for scope in self.armed_scopes()
                   if not self._already_flipped(*scope)]
        if not pending:
            return []
        now = now or datetime.now(UTC)
        flipped: list[dict] = []
        for venue in sorted({venue for venue, _family in pending}):
            gap = self._venue_brier_gap(venue)
            if gap is None or gap <= KILL_BRIER_GAP:
                continue
            for scope_venue, scope_family in pending:
                if scope_venue != venue:
                    continue
                reason = (
                    f"learner live score trailed the market by "
                    f"{gap:.4f} (line {KILL_BRIER_GAP}) over the last "
                    f"{KILL_MIN_GRADED} graded calls on {venue}")
                self._record_flip(scope_venue, scope_family, now, reason)
                flipped.append({"venue": scope_venue,
                                "family": scope_family,
                                "reason": reason})
                _LOG.error(
                    "stock call source flipped back to baseline"
                    " venue=%s family=%s: %s",
                    scope_venue, scope_family, reason)
        return flipped

    def _already_flipped(self, venue: str, family: str) -> bool:
        # Only ever called for armed scopes (evaluate_fallback
        # returns before any store access when nothing is armed),
        # so creating the overrides table here cannot happen in
        # the default, disarmed configuration.
        self.initialize()
        return self._flipped(venue, family)

    def _venue_brier_gap(self, venue: str) -> float | None:
        """Mean (learner Brier - market Brier) over the venue's
        last ``KILL_MIN_GRADED`` graded shadow calls -- the same
        pooled test as the learner's own kill switch. None when
        fewer than that many graded calls exist."""
        from parlay_bot.perpetuals.stock_learner import StockLearner

        StockLearner(self.store).initialize()
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT brier_learner, brier_market FROM"
                " rival_stock_learner_calls WHERE venue=?"
                " AND outcome_value IS NOT NULL"
                " ORDER BY call_id DESC LIMIT ?",
                (venue, KILL_MIN_GRADED))]
        if len(rows) < KILL_MIN_GRADED:
            return None
        return (sum(float(r["brier_learner"]) for r in rows)
                - sum(float(r["brier_market"]) for r in rows)) / len(rows)

    def _record_flip(self, venue: str, family: str, now: datetime,
                     reason: str) -> None:
        self.initialize()
        with self._lock, self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_stock_source_overrides (venue,"
                " family, flipped_at, reason) VALUES (?, ?, ?, ?)"
                " ON CONFLICT DO NOTHING",
                (venue, family, now.astimezone(UTC).isoformat(), reason))


__all__ = [
    "BASELINE",
    "LEARNER",
    "StockCallSource",
    "parse_call_source_config",
    "switch_armed",
]
