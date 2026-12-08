"""Read-only late-window settlement-mechanics evaluator.

Runs the pre-registered late-window test (registered 2026-11-27,
``rival-late-window-mechanics-preregistration-20261127.md``) against the
bot's hot store: Polymarket 15-minute Up/Down windows only, the parent
fair-value model at t=840s only, windows decided at or after the
registration epoch 2026-11-27T22:45:00Z only. The report is computed
by the streamed fold in ``parlay_bot.perpetuals.board_feed``
(``evaluate_late_window_stream``) -- the same frozen
``grade_late_window`` state machine over the same observations as the
materializing ``load_windows`` + ``evaluate_late_window`` path,
without holding the whole epoch in memory. The evaluation is
SELECT-only -- it never writes to the research tables, never issues a
forecast, and is not wired into any bot loop or schedule. The one
write the CLI makes is appending this run's exclusion counters to
``rival_frozen_test_exclusion_runs`` (the stored intake-health series;
tracking audit 2026-11-30 section 8.6), after the report is computed;
a failure of that write warns on stderr and never changes the report
or the exit code. Below the frozen floors (>= 150 calls, >= 21
distinct days, >= 50 calls per half) it reports ACCRUAL and refuses to
print a PASS/KILL verdict; past the 2027-01-31 deadline with floors
unmet it reports ACCRUAL_FAILED.

Usage (on the host, from the deployed source tree):
    python tools/evaluate_late_window.py [--output report.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parlay_bot.config import Settings
from parlay_bot.perpetuals.board_feed import evaluate_late_window_stream
from parlay_bot.perpetuals.frozen_test_exclusions import (
    record_late_window_exclusions,
)
from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore

MARKER = "RIVAL_LATE_WINDOW_EVALUATION="


def _record_exclusions(store, report) -> None:
    """Best-effort append of this run's exclusion counters.

    The frozen report is the run's product: a failed audit write warns
    on stderr and never changes the report, the marker line, or the
    exit code.
    """
    try:
        record_late_window_exclusions(store, report)
    except Exception as exc:  # noqa: BLE001 - audit write must not fail the run
        print(f"warning: exclusion record not stored: {exc}",
              file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only late-window evaluation (frozen criteria)",
    )
    parser.add_argument(
        "--output", type=Path, default=None,
        help="Also write the JSON report to this path",
    )
    args = parser.parse_args(argv)
    settings = Settings()
    if settings.rival_storage_backend == "postgres":
        if settings.rival_database_url is None:
            print(json.dumps({
                "status": "UNVERIFIED", "reason": "host database not configured",
            }))
            return 2
        store = PostgresHotStore(settings.rival_database_url.get_secret_value())
    else:
        store = SQLiteHotStore(settings.rival_db_path)
    report = evaluate_late_window_stream(store, now=datetime.now(UTC))
    _record_exclusions(store, report)
    if args.output is not None:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True))
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
