#!/usr/bin/env python3
"""RivaL Virginia Watcher — Discloud app entry point.

Runs the trigger hot path (the bot's own polymarket_trigger /
polymarket_trigger_ws modules, copied into this package's src/
tree by build_package.py) for all 12 scopes x 6 variants and
records issuance into a signed append-only outbox (logs/
outbox.jsonl). No database credential exists in this app: records
are HMAC-signed with RIVAL_WATCHER_INGEST_SECRET and the bot host
verifies, dedupes, and writes them. Paper calls only — no orders,
no betting, no Discord token.
"""

import sys
from pathlib import Path

sys.stdout.reconfigure(line_buffering=True)
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import watcher_main

if __name__ == "__main__":
    watcher_main.main()
