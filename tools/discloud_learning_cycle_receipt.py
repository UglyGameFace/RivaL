"""Read-only production heartbeat acceptance via existing Discloud console API.

Runs in GitHub Actions after verified native Discloud source parity.
The console command targets the RivaL Worker app (DISCLOUD_WORKER_APP_ID)
and only prints the receipt payload the Worker's learning receipt feed
stores there on its own cycle -- no receipt computation runs in the bot
container anymore. Does not spend AI allowance, execute model inference,
or mutate PostgreSQL.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from urllib import error, parse, request

MARKER = "RIVAL_LEARNING_CYCLE_RECEIPT="
XMARKET_MARKER = "RIVAL_XMARKET_SHADOW_DIAGNOSTIC="
STORED_AT_MARKER = "RIVAL_LEARNING_RECEIPT_STORED_AT="
# The Worker feed stores a fresh payload every 300 s; anything older
# than this is a dead feed, not a healthy receipt. The old flow
# computed the receipt at check time, so this gate restores its
# freshness guarantee for the stored payload.
MAX_STORED_AGE_SECONDS = 900
CMD = (
    "python -c 'import sys;"
    'sys.path.insert(0,"src");'
    "from parlay_bot.perpetuals.learning_receipt_read import main;"
    "main()'"
)


def parse_receipt(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        if line.startswith(MARKER):
            report = json.loads(line[len(MARKER):])
            if not isinstance(report, dict):
                raise ValueError("invalid host report")
            if report.get("outcome") not in ("verified", "unverified"):
                raise ValueError("invalid outcome")
            for name in ("forecast", "learning"):
                value = report.get(name)
                if value is not None and (
                    not isinstance(value, dict)
                    or value.get("status") not in (
                        "fresh", "stale_or_clock_invalid",
                        "not_recorded", "read_unavailable",
                    )
                ):
                    raise ValueError("invalid cycle status")
            return report
    raise ValueError("missing host learning receipt")



def parse_xmarket_probe(stdout: str) -> dict:
    """Structured source-stage evidence; never accept success without safety flags."""
    for line in reversed(stdout.splitlines()):
        if line.startswith(XMARKET_MARKER):
            probe = json.loads(line[len(XMARKET_MARKER):])
            if not isinstance(probe, dict) or probe.get("status") not in (
                "recorded", "read_unavailable",
            ):
                raise ValueError("invalid XMarket diagnostic status")
            if probe.get("read_only") is not True or probe.get(
                "does_not_prove_prospective_predictions"
            ) is not True:
                raise ValueError("invalid XMarket diagnostic safety flags")
            return probe
    raise ValueError("missing XMarket diagnostic")


def parse_stored_at(stdout: str) -> datetime:
    """When the Worker feed stored the payload being read."""
    for line in reversed(stdout.splitlines()):
        if line.startswith(STORED_AT_MARKER):
            stamp = datetime.fromisoformat(line[len(STORED_AT_MARKER):])
            if stamp.tzinfo is None:
                raise ValueError("stored receipt stamp has no timezone")
            return stamp
    raise ValueError("missing stored receipt stamp")


def accepted(report: dict) -> bool:
    """No success for skipped, absent, stale or failed worker receipts."""
    forecast, learning = report.get("forecast"), report.get("learning")
    return (
        report.get("outcome") == "verified"
        and isinstance(forecast, dict)
        and isinstance(learning, dict)
        and forecast.get("status") == "fresh"
        and learning.get("status") == "fresh"
        and learning.get("math_ok") is True
        and learning.get("model_review_ok") is True
        and report.get("does_not_prove_prediction_edge") is True
    )


def main() -> int:
    token = os.environ.get("DISCLOUD_TOKEN")
    app_id = (os.environ.get("DISCLOUD_WORKER_APP_ID")
              or os.environ.get("DISCLOUD_APP_ID"))
    if not token or not app_id:
        print("Learning acceptance credentials unavailable")
        return 1
    req = request.Request(
        "https://api.discloud.app/v2/app/"
        + parse.quote(app_id, safe="") + "/console",
        data=json.dumps({"command": CMD}).encode(),
        headers={"api-token": token, "Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with request.urlopen(req, timeout=110) as response:
            data = json.load(response)
        shell = data.get("apps", {}).get("shell", {})
        stdout = str(shell.get("stdout", ""))
        report = parse_receipt(stdout)
        stored_at = parse_stored_at(stdout)
        try:
            shadow = parse_xmarket_probe(stdout)
        except (ValueError, KeyError, TypeError):
            shadow = {"status": "read_unavailable",
                      "does_not_prove_prospective_predictions": True}
    except (error.URLError, TimeoutError, ValueError, KeyError,
            OSError, TypeError, AttributeError) as exc:
        # Do not echo shell output, SQL, database URL, app token or API errors.
        print("Learning acceptance unreadable:", type(exc).__name__)
        return 1
    age_seconds = (datetime.now(UTC) - stored_at).total_seconds()
    if not -120 <= age_seconds <= MAX_STORED_AGE_SECONDS:
        # A stale stored payload proves the Worker feed is down, not
        # that the learning cycles are healthy. Fail closed.
        print("Learning acceptance stale: stored receipt age out of bounds")
        return 1
    # The only host data emitted are bounded aggregate worker metrics.
    print("RivaL learning host receipt:", json.dumps(report, sort_keys=True))
    print("XMarket shadow input diagnosis:", json.dumps(shadow, sort_keys=True))
    return 0 if accepted(report) else 1


if __name__ == "__main__":
    sys.exit(main())
