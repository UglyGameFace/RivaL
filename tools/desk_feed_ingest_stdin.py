#!/usr/bin/env python3
"""Bot-host stdin receiver for Trading Desk feed records.

Reads signed record lines from stdin, verifies them against
RIVAL_WATCHER_INGEST_SECRET (the same shared secret the S4 trigger
ingest uses — one scheme, one secret), applies them to the dedicated
Desk relay store through the receiver core in
parlay_bot.perpetuals.desk_feed, and prints the per-record results as
JSON on stdout. This is the delivery path while the bot host has no
public inbound route; the records, the signatures, and the
exactly-once dedupe are identical either way.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from parlay_bot.config import Settings
from parlay_bot.discord_app.bot import build_hot_store
from parlay_bot.perpetuals.desk_feed import (
    DeskRelayStore,
    apply_signed_desk_records,
    summarize,
)


def main() -> int:
    secret = os.environ.get("RIVAL_WATCHER_INGEST_SECRET", "")
    if not secret:
        print(json.dumps({"error": "secret_not_configured"}))
        return 2
    lines = sys.stdin.read().splitlines()
    relay = DeskRelayStore(build_hot_store(Settings()))
    relay.initialize()
    verify = {"secret": secret}
    results = apply_signed_desk_records(lines, relay, **verify)
    print(json.dumps({"results": results,
                      "counts": summarize(results)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
