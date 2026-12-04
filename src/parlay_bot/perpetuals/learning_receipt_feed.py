"""Worker-side learning-cycle receipt feed.

The live learning-cycle receipt is the unattended-acceptance heartbeat:
the ``live-learning-cycle-receipt`` workflow checks it after every
Production Release and daily. Until 2026-12-03 the workflow's tool
exec'd ``learning_health_receipt.main()`` into the BOT container
through the Discloud console, so every check injected a cold Python
process that peaked at several hundred MB next to the bot (the same
injection mechanism the 2026-12-02 death audit convicted for the
evidence-board receipt). This feed moves the computation here, into
the RivaL Worker app, following the evidence-board feed's pattern
(PR #938): the Worker computes the receipt in its own process on a
fixed cycle and stores the finished payload in
``rival_materialized_reads``; the workflow's console child in this app
then only prints the stored markers (see learning_receipt_read).

The receipt is assembled by ``learning_health_receipt.read_receipt``
itself -- the same function the bot-container run used -- with the
board feed's lean live-grading reader injected through the receipt's
own seam. The fat materializing live-grading reader is the one
section that cannot run at this app's memory ceiling (measured
2026-12-03: every other section together peaked at 57 MB in this
app's environment; the fat reader killed the container), and the lean
reader returns the same section schema. Nothing is streamed from
here: the in-bot board feed owns the live-grading stream blocks.

The xmarket shadow probe rides in the same stored payload. It is
diagnostics only -- the acceptance never reads it -- and degrades to
its read_unavailable shape exactly as the acceptance tool's own
fallback does when a probe payload cannot be parsed.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime

from parlay_bot.perpetuals import learning_health_receipt
from parlay_bot.perpetuals.board_feed import read_live_grading_lean
from parlay_bot.perpetuals.xmarket_shadow_diagnostic import read_probe
from parlay_bot.storage.materialized_reads import (
    KIND_LEARNING_CYCLE_RECEIPT,
    materialized_reads,
)

_LOG = logging.getLogger(__name__)

CYCLE_SECONDS = 300.0

_PROBE_UNAVAILABLE = {
    "status": "read_unavailable",
    "read_only": True,
    "does_not_prove_prospective_predictions": True,
}


def _default_receipt() -> dict:
    return learning_health_receipt.read_receipt(
        live_grading_fn=read_live_grading_lean)


def compute_payload(store, now: datetime, *, receipt_fn=None,
                    probe_fn=None) -> dict:
    """Assemble the stored payload: the receipt plus the shadow probe.

    ``receipt_fn``/``probe_fn`` are test seams; production uses the
    real readers. A probe failure degrades to the read_unavailable
    shape and never sinks the receipt.
    """
    receipt = (receipt_fn or _default_receipt)()
    try:
        probe = (probe_fn or read_probe)(store, now)
    except Exception:  # noqa: BLE001 - the probe never sinks the receipt
        _LOG.exception("learning receipt feed: probe read failed")
        probe = None
    if not isinstance(probe, dict) or "status" not in probe:
        probe = dict(_PROBE_UNAVAILABLE)
    return {"receipt": receipt, "xmarket_probe": probe}


class LearningReceiptFeed:
    """One stored receipt payload per cycle, newest wins."""

    def __init__(self, store, *, receipt_fn=None, probe_fn=None) -> None:
        self._store = store
        self._receipt_fn = receipt_fn
        self._probe_fn = probe_fn
        self.cycles = 0

    def run_cycle(self, now: datetime | None = None) -> dict:
        clock = (now or datetime.now(UTC)).astimezone(UTC)
        payload = compute_payload(
            self._store, clock,
            receipt_fn=self._receipt_fn, probe_fn=self._probe_fn)
        materialized_reads(self._store).upsert(
            KIND_LEARNING_CYCLE_RECEIPT, "", 0, payload, computed_at=clock)
        self.cycles += 1
        receipt = payload["receipt"]
        summary = {
            "cycle": self.cycles,
            "outcome": receipt.get("outcome"),
            "forecast": (receipt.get("forecast") or {}).get("status"),
            "learning": (receipt.get("learning") or {}).get("status"),
            "probe": payload["xmarket_probe"].get("status"),
        }
        _LOG.info(
            "learning receipt cycle %s",
            json.dumps(summary, sort_keys=True))
        return summary


def run_forever(store, *, shadow: bool = False) -> None:
    """The Worker's learning-receipt loop (supervised by worker main).

    ``shadow`` is the worker supervisor's uniform argument and is not
    used: the loop's existence is gated by RIVAL_LEARNING_RECEIPT_ENABLED
    in the worker main, and the stored payload is the production one --
    the acceptance tool reads it only through its own freshness gate.
    """
    feed = LearningReceiptFeed(store)
    _LOG.info("learning receipt loop starting")
    while True:
        started = time.monotonic()
        try:
            feed.run_cycle()
        except Exception:  # noqa: BLE001 - a failed cycle retries next tick
            _LOG.exception("learning receipt cycle failed")
        elapsed = time.monotonic() - started
        time.sleep(max(5.0, CYCLE_SECONDS - elapsed))
