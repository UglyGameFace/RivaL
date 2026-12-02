"""Bot-host stdin receiver for Virginia watcher issuance records.

Reads signed record lines from stdin, verifies them against
RIVAL_WATCHER_INGEST_SECRET, applies them to the challenger tables
through the same receiver core the HTTP endpoint uses
(parlay_bot.perpetuals.polymarket_trigger_ingest), and prints the
per-record results as JSON on stdout. This is the delivery path
while the bot host has no public inbound route; the records, the
signatures, and the exactly-once dedupe are identical either way.

After a batch lands, the receiver also records as-of learner reads
(slice S5b) for any trigger call still missing one — watcher fires
carry no fire-moment read, so theirs is provenance ``ingest_asof``,
computed only from data recorded at or before the fire. The counts
ride along in the output JSON under ``asof_reads``; a failure there
never fails the ingest itself.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from parlay_bot.config import Settings
from parlay_bot.discord_app.bot import build_hot_store
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import (
    apply_signed_records,
    summarize,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)


def main() -> int:
    secret = os.environ.get("RIVAL_WATCHER_INGEST_SECRET", "")
    if not secret:
        print(json.dumps({"error": "secret_not_configured"}))
        return 2
    lines = sys.stdin.read().splitlines()
    challenger = PolymarketTriggerChallenger(build_hot_store(Settings()))
    challenger.initialize()
    results = apply_signed_records(lines, challenger, secret=secret)
    asof_reads = None
    try:
        measurement = TriggerLearnerMeasurement(challenger.store)
        measurement.initialize()
        asof_reads = measurement.record_missing_reads()
    except Exception as exc:  # noqa: BLE001 - reads never fail ingest
        asof_reads = {"error": f"{type(exc).__name__}:{exc}"}
    print(json.dumps({"results": results,
                      "counts": summarize(results),
                      "asof_reads": asof_reads}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
