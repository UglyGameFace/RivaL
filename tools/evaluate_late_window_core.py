"""Read-only late-window refined-core evaluator.

Runs the refined-core test (registered 2026-12-09, ACTIVE_TASK.md
"Registration -- late-window refined core") against the bot's hot
store: the parent fair-value model's t=840s calls on Polymarket
15-minute Up/Down windows, restricted to the registered subset
(near strike, entry cost < 0.85, model edge >= 0.10), windows decided
at or after the registration epoch 2026-12-09T06:00:00Z only. The
report is computed by the streamed fold in
``parlay_bot.perpetuals.board_feed``
(``evaluate_late_window_core_stream``) -- the registered
``grade_late_window_core`` state machine over the same observations
as the materializing ``load_windows`` +
``evaluate_late_window_core`` path, without holding the whole epoch
in memory. The evaluation is SELECT-only: unlike the parent tool it
writes nothing at all -- the stored exclusion-run series
(``rival_frozen_test_exclusion_runs``) is the parent test's
intake-health record, and this test's counters ride in its own
report. Below the registered floors (>= 150 core calls, >= 21
distinct days, >= 50 calls per half) it reports ACCRUAL and refuses
to print a PASS/KILL verdict; past the 2027-03-09 deadline, at the
2026-12-31 accrual checkpoint with accrual below 25% of any floor,
or after a 30-day span with zero qualifying calls, it reports
ACCRUAL_FAILED.

Usage (on the host, from the deployed source tree):
    python tools/evaluate_late_window_core.py [--output report.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parlay_bot.config import Settings
from parlay_bot.perpetuals.board_feed import evaluate_late_window_core_stream
from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore

MARKER = "RIVAL_LATE_WINDOW_CORE_EVALUATION="


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only late-window refined-core evaluation "
                    "(registered criteria)",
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
    report = evaluate_late_window_core_stream(store, now=datetime.now(UTC))
    if args.output is not None:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True))
    print(MARKER + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
