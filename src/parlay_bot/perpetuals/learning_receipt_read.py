"""Print the Worker-stored learning-cycle receipt markers.

Runs inside the RivaL-Worker app, invoked through the Discloud
console by ``tools/discloud_learning_cycle_receipt.py``: it reads the
newest payload the learning receipt feed stored in
``rival_materialized_reads`` and prints the marker lines the
acceptance tool parses -- the stored-at stamp first, then the receipt
marker, then the xmarket probe marker, in the same shapes the old
bot-container run printed.

Deliberately tiny: a point lookup and three prints, no receipt
computation, and no import of the receipt module itself (the marker
strings are duplicated here on purpose and pinned to their owners by
test). The console child therefore stays a few dozen MB next to the
Worker process instead of the several hundred MB the bot-container
computation peaked at.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC

from parlay_bot.storage.hot import PostgresHotStore
from parlay_bot.storage.materialized_reads import (
    KIND_LEARNING_CYCLE_RECEIPT,
    MaterializedReads,
    decode_payload,
)

# Pinned by test to learning_health_receipt.MARKER and
# xmarket_shadow_diagnostic.MARKER; duplicated so this reader never
# imports the receipt chain.
RECEIPT_MARKER = "RIVAL_LEARNING_CYCLE_RECEIPT="
PROBE_MARKER = "RIVAL_XMARKET_SHADOW_DIAGNOSTIC="
STORED_AT_MARKER = "RIVAL_LEARNING_RECEIPT_STORED_AT="


def render_markers(store) -> list[str] | None:
    """The marker lines for the newest stored payload, or None."""
    row = MaterializedReads(store).read_row(
        KIND_LEARNING_CYCLE_RECEIPT, "", 0)
    if row is None:
        return None
    stamp, payload_json = row
    payload = decode_payload(payload_json)
    if not isinstance(payload, dict):
        return None
    receipt = payload.get("receipt")
    probe = payload.get("xmarket_probe")
    if not isinstance(receipt, dict) or not isinstance(probe, dict):
        return None
    return [
        f"{STORED_AT_MARKER}{stamp.astimezone(UTC).isoformat()}",
        f"{RECEIPT_MARKER}{json.dumps(receipt, default=str)}",
        f"{PROBE_MARKER}{json.dumps(probe, default=str)}",
    ]


def main(store=None) -> int:
    """Print the stored markers; 1 when no payload is stored yet."""
    own_store = store is None
    if own_store:
        url = os.environ.get("RIVAL_DATABASE_URL")
        if not url:
            return 1
        store = PostgresHotStore(url)
    try:
        lines = render_markers(store)
    finally:
        if own_store:
            store.close()
    if lines is None:
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
