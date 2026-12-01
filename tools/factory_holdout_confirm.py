"""One-time locked-holdout confirmation for a factory family.

Manual dispatch only (FACTORY-SPEC step 5). Reads a results JSON with
``paired_gain_after_costs`` for the family, spends the family's single
holdout access in the access log, and prints the provenance fields to
stamp onto the artifact: ``holdout_access: 1`` plus the paired gain.
A second access for the same family is refused (exit 2); a
non-positive gain is a failed confirmation (exit 1) and still spends
the access -- the holdout is a firewall, not a retry loop.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from parlay_bot.research.factory_holdout import HoldoutError, confirm


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--family", required=True)
    parser.add_argument("--results", type=Path, required=True,
                        help="JSON with paired_gain_after_costs for the family")
    parser.add_argument("--access-log", type=Path,
                        default=Path("factory-holdout-access.jsonl"))
    args = parser.parse_args(argv)
    results = json.loads(args.results.read_text())
    gain = float(results["paired_gain_after_costs"])
    try:
        provenance = confirm(args.access_log, family=args.family,
                             paired_gain_after_costs=gain)
    except HoldoutError as exc:
        print(f"refused: {exc}")
        return 2
    print(json.dumps({"family": args.family, **provenance}, sort_keys=True))
    return 0 if provenance["holdout_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
