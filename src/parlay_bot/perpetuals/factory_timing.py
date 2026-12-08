"""Timing-graded live ledger for factory leg_end_timing families (M9).

The factory registry's M9 entry forecasts *when* the live
directional-change leg ends: its probability is P(the leg live at
issuance is confirmed ended within the horizon) under the volcal
confirmation rule (``archive_training.build_leg_end_labels``). That is
not a direction, so these forecasts must never enter the directional
shadow ledger (``rival_model_shadow_forecasts`` grades every row as
P(price up)); the registry names a timing-graded live ledger as the
remaining step, and this module is that ledger.

Issuance scope for this first lane (owner-approved 2026-12-07): BTC
and ETH, 15-minute horizon, one forecast per (stream, 15-minute
window). The forward cycle calls :func:`leg_state_at` and
``FactoryTimingLedger.record_calls`` at issuance; the settler runs
once per forward cycle and replays ``volcal_features.dc_leg_series``
over the stream's persisted 5-minute candles -- the exact series the
offline label is built from -- to grade each forecast exactly once.

Settlement rule (deterministic): for a forecast anchored at bar t
(the last closed 5-minute bar at issuance) with horizon H minutes,
step = H // 5; the outcome is 1 iff any confirmation flag falls in
bars t+1 .. t+step of the replayed series, with the bars t .. t+step
required contiguous. The replay runs over the candles the store
returns for the stream (up to 1000 bars ending at the read time), the
same bounded-window practice the live feature vectors use. A forecast
whose anchor bar or outcome bars are not in the returned window stays
unsettled and is retried on later cycles; settlement is guarded by
``settled_at IS NULL``, so a forecast settles exactly once.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime, timedelta

from parlay_bot.research.volcal_features import dc_leg_series

_LOG = logging.getLogger(__name__)

# First-lane issuance scope: the two assets whose M9 artifacts passed
# their offline gates, at the horizon they passed at.
TIMING_ASSETS = ("BTC", "ETH")
TIMING_HORIZON_MINUTES = 15

_BAR = timedelta(minutes=5)


def _stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.utcoffset() else parsed.replace(tzinfo=UTC)


def _aware(value: datetime) -> datetime:
    return value if value.utcoffset() else value.replace(tzinfo=UTC)


def leg_state_at(closes) -> dict:
    """DC leg state on the final bar of ``closes`` (the anchor bar).

    The same three series the offline label builder reads, taken at
    the anchor: leg age (log1p bars), retrace distance from the leg
    extreme in sigma units, and the anchor bar's own confirmed flag.
    """
    age, dist, confirmed = dc_leg_series([float(c) for c in closes])
    if not age:
        return {"dc_age_log1p_bars": 0.0, "dc_retrace_sigma": 0.0,
                "dc_confirmed_at_anchor": 0.0}
    return {
        "dc_age_log1p_bars": float(age[-1]),
        "dc_retrace_sigma": float(dist[-1]),
        "dc_confirmed_at_anchor": float(confirmed[-1]),
    }


class FactoryTimingLedger:
    """Prospective leg-timing forecasts and their settlements."""

    def __init__(self, store) -> None:
        self.store = store
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self.store.connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS rival_factory_timing_forecasts (
                    family TEXT NOT NULL, venue TEXT NOT NULL,
                    contract TEXT NOT NULL, quote TEXT NOT NULL,
                    asset TEXT NOT NULL, horizon_minutes INTEGER NOT NULL,
                    anchor_at TEXT NOT NULL, issued_at TEXT NOT NULL,
                    probability REAL NOT NULL,
                    training_rows INTEGER NOT NULL,
                    model_sha256 TEXT NOT NULL, leg_state TEXT NOT NULL,
                    settled_at TEXT, outcome INTEGER, leg_end_at TEXT,
                    PRIMARY KEY(family, venue, contract, asset,
                                horizon_minutes, anchor_at)
                )"""
            )
        self._ready = True

    def record(self, *, family: str, venue: str, contract: str, quote: str,
               asset: str, horizon: int, anchor_at: datetime,
               issued_at: datetime, probability: float, training_rows: int,
               model_sha256: str, leg_state: dict) -> int:
        """Store one forecast; 0 when this window already has one."""
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """INSERT INTO rival_factory_timing_forecasts
                   (family,venue,contract,quote,asset,horizon_minutes,
                    anchor_at,issued_at,probability,training_rows,
                    model_sha256,leg_state)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT DO NOTHING""",
                (family, venue, contract, quote, asset, int(horizon),
                 _stamp(anchor_at), _stamp(issued_at), float(probability),
                 int(training_rows), str(model_sha256),
                 json.dumps(leg_state, separators=(",", ":"))),
            )
        return row.rowcount

    def record_calls(self, items, *, venue: str, contract: str, quote: str,
                     asset: str, horizon: int, anchor_at: datetime,
                     issued_at: datetime, leg_state: dict) -> int:
        """Store every timing call produced for one stream window."""
        added = 0
        for item in items:
            added += self.record(
                family=str(item["family"]), venue=venue, contract=contract,
                quote=quote, asset=asset, horizon=horizon,
                anchor_at=anchor_at, issued_at=issued_at,
                probability=float(item["probability"]),
                training_rows=int(item.get("training_rows") or 0),
                model_sha256=str(item.get("model_sha256") or ""),
                leg_state=leg_state)
        return added

    def settle_due(self, candles_for, *, now: datetime,
                   limit: int = 500) -> dict:
        """Settle every due forecast exactly once.

        ``candles_for(venue, contract, quote, as_of)`` returns the
        stream's persisted 5-minute candles (objects with
        ``opened_at`` / ``close_price``), oldest first. Returns the
        counts {due, settled, skipped}: skipped forecasts could not be
        graded from the returned window (anchor or outcome bars
        missing or non-contiguous) and stay unsettled for a later
        cycle.
        """
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT family,venue,contract,quote,asset,horizon_minutes,
                          anchor_at
                   FROM rival_factory_timing_forecasts
                   WHERE settled_at IS NULL ORDER BY anchor_at LIMIT ?""",
                (int(limit),),
            ).fetchall()
        due = [r for r in rows
               if _parse(r["anchor_at"]) + timedelta(
                   minutes=int(r["horizon_minutes"])) <= now]
        settled = skipped = 0
        groups: dict[tuple[str, str, str], list] = {}
        for row in due:
            groups.setdefault(
                (row["venue"], row["contract"], row["quote"]), []).append(row)
        for (venue, contract, quote), group in groups.items():
            try:
                candles = sorted(
                    candles_for(venue, contract, quote, now),
                    key=lambda c: c.opened_at)
            except Exception:  # noqa: BLE001 - one stream never blocks the rest
                _LOG.exception(
                    "RivaL factory timing candles unavailable %s %s",
                    venue, contract)
                skipped += len(group)
                continue
            if not candles:
                skipped += len(group)
                continue
            closes = [float(c.close_price) for c in candles]
            _, _, confirmed = dc_leg_series(closes)
            by_anchor = {}
            for idx, candle in enumerate(candles):
                by_anchor[_aware(candle.opened_at) + _BAR] = idx
            for row in group:
                anchor = _parse(row["anchor_at"])
                step = int(row["horizon_minutes"]) // 5
                idx = by_anchor.get(anchor)
                if idx is None or idx + step >= len(candles):
                    skipped += 1
                    continue
                base = _aware(candles[idx].opened_at)
                contiguous = all(
                    _aware(candles[idx + j].opened_at) == base + j * _BAR
                    for j in range(step + 1))
                if not contiguous:
                    skipped += 1
                    continue
                outcome = 0
                leg_end_at = None
                for j in range(idx + 1, idx + step + 1):
                    if confirmed[j] > 0:
                        outcome = 1
                        leg_end_at = _stamp(
                            _aware(candles[j].opened_at) + _BAR)
                        break
                with self.store.connect() as conn:
                    updated = conn.execute(
                        """UPDATE rival_factory_timing_forecasts
                           SET settled_at=?, outcome=?, leg_end_at=?
                           WHERE family=? AND venue=? AND contract=?
                             AND asset=? AND horizon_minutes=?
                             AND anchor_at=? AND settled_at IS NULL""",
                        (_stamp(now), outcome, leg_end_at, row["family"],
                         venue, contract, row["asset"],
                         int(row["horizon_minutes"]), row["anchor_at"]),
                    )
                if updated.rowcount:
                    settled += 1
                else:
                    skipped += 1
        return {"due": len(due), "settled": settled, "skipped": skipped}

    def summary(self, *, now: datetime | None = None) -> dict:
        """The timing lane's standing, in the family-summary style.

        Counts and settled-only calibration fields (base rate, mean
        Brier, mean log-loss) per the whole ledger and per
        (family, asset, horizon) scope. No gate is applied here --
        this is the readout a later gate read consumes.
        """
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT family,asset,horizon_minutes,anchor_at,issued_at,
                          probability,settled_at,outcome
                   FROM rival_factory_timing_forecasts"""
            ).fetchall()
        issued = len(rows)
        settled_rows = [r for r in rows if r["settled_at"] is not None]
        days = {str(r["issued_at"])[:10] for r in rows}
        due_unsettled = None
        if now is not None:
            due_unsettled = sum(
                1 for r in rows
                if r["settled_at"] is None
                and _parse(r["anchor_at"]) + timedelta(
                    minutes=int(r["horizon_minutes"])) <= now)
        by_scope: dict[tuple, dict] = {}
        for r in rows:
            key = (r["family"], r["asset"], int(r["horizon_minutes"]))
            scope = by_scope.setdefault(key, {"issued": 0, "settled": 0})
            scope["issued"] += 1
            if r["settled_at"] is not None:
                scope["settled"] += 1

        def calibration(selected):
            if not selected:
                return {"base_rate": None, "mean_brier": None,
                        "mean_log_loss": None}
            outcomes = [int(r["outcome"]) for r in selected]
            brier = sum(
                (float(r["probability"]) - o) ** 2
                for r, o in zip(selected, outcomes)) / len(selected)
            log_loss = sum(
                -(o * math.log(min(max(float(r["probability"]), 1e-6),
                                    1 - 1e-6))
                  + (1 - o) * math.log(min(max(1 - float(r["probability"]),
                                               1e-6), 1 - 1e-6)))
                for r, o in zip(selected, outcomes)) / len(selected)
            return {"base_rate": sum(outcomes) / len(outcomes),
                    "mean_brier": brier, "mean_log_loss": log_loss}

        return {
            "issued": issued,
            "settled": len(settled_rows),
            "unsettled": issued - len(settled_rows),
            "due_unsettled": due_unsettled,
            "distinct_days": len(days),
            "by_scope": {
                f"{family}|{asset}|{horizon}m": scope
                for (family, asset, horizon), scope in sorted(by_scope.items())
            },
            "calibration": calibration(settled_rows),
        }
