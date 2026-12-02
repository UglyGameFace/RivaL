"""Safe public GitHub metadata for RivaL's read-only evidence board,
read from inside the bot.

This is the in-bot port of ``tools/evidence_board_github.py`` (the
retired GitHub Actions publisher's reader). The allowlists, the repo
pin, the count caps and the failure labels are identical, and the
equivalence test pins the two readers to identical output on the same
fixture responses, so the board renders exactly the sections it has
always rendered.

Two deliberate differences, both forced by where this copy runs:

- **No credential.** The Actions reader ran under the workflow's
  first-party token; the bot holds no GitHub token and none is
  provisioned for it. That turns out not to matter: the repository is
  public, and every endpoint these sections read (pulls, workflow
  runs, the training workflow's runs) is public metadata that the
  GitHub API serves unauthenticated. A ``GITHUB_TOKEN`` is still
  honored opportunistically if one is ever provisioned, but the read
  does not require one. Nothing private is touched either way: the
  allowlist sanitizers below publish no PR bodies, no workflow logs,
  no account identities and no credentials.
- **Pinned-PR cache.** Unauthenticated API use is budgeted at 60
  requests/hour per egress IP. The twelve pinned PRs are all closed
  (merged in November 2026); a closed PR's allowlisted fields are
  immutable, so a closed pinned PR is fetched once per process and
  reused, while an open one (none exist today) is always refetched.
  Steady state is therefore 3 API calls per receipt cycle (pulls,
  runs, training runs) -- about 18/hour at the 600 s cadence, inside
  budget with headroom. A failed fetch is never cached.

Failure contract, identical to the publisher's: any read failure
raises, and the caller degrades -- the github section publishes as
unavailable (the collector keeps the last verified github snapshot)
and the training section is omitted (the collector keeps the last
good training snapshot). Nothing here fabricates a snapshot.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib import parse, request

REPO = "UglyGameFace/RivaL"
API_ROOT = "https://api.github.com/repos/" + REPO
PINNED_PRS = (447, 463, 526, 529, 531, 532, 533, 534, 536, 538, 542, 543)

# Signed-receipt budget: the collector rejects payloads over the
# receipt cap, so the GitHub sections are capped by count. RivaL keeps
# every pinned PR plus the newest others to 20 PRs / 12 runs. Counts,
# not field widths, are trimmed: titles, SHAs and run names keep their
# full allowlisted lengths.
RECEIPT_PRS_MAX = 20
RECEIPT_RUNS_MAX = 12
_SHA = re.compile(r"[a-fA-F0-9]{40}\Z")

# Closed pinned PRs, fetched once per process (see the module
# docstring). Only successful, closed results are ever stored here.
_PINNED_PR_CACHE: dict[int, dict] = {}


def reset_pinned_cache() -> None:
    """Drop the pinned-PR cache (tests, and any future forced refetch)."""
    _PINNED_PR_CACHE.clear()


def _github_json(path: str, token: str, limit: int = 2_000_000, *,
                 repository: str = REPO) -> object:
    if not path.startswith("/") or "://" in path:
        raise ValueError("github_path_invalid")
    if repository != REPO:
        raise ValueError("github_repository_not_allowed")
    url = "https://api.github.com/repos/" + repository + path
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "RivaL-readonly-evidence-receipt",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    req = request.Request(url, headers=headers)
    with request.urlopen(req, timeout=24) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("github_response_too_large")
    return json.loads(raw)


def _sha(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _SHA.fullmatch(value) else None


def _date(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 36:
        return None
    if re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\Z", value):
        return value
    return None


def safe_pr(value: dict, *, repository: str = REPO) -> dict | None:
    """Allowlist PR fields. No body, email, branch URLs, labels, or comments."""
    number = value.get("number")
    if type(number) is not int or not 1 <= number <= 1_000_000:
        return None
    head, base = value.get("head"), value.get("base")
    merged = _date(value.get("merged_at"))
    return {
        "number": number,
        "title": str(value.get("title") or "")[:160],
        "state": value.get("state") if value.get("state") in ("open", "closed") else "unknown",
        "merged_at": merged,
        "merge_commit_sha": _sha(value.get("merge_commit_sha")),
        "created_at": _date(value.get("created_at")),
        "updated_at": _date(value.get("updated_at")),
        "html_url": f"https://github.com/{repository}/pull/{number}",
        "head_sha": _sha(head.get("sha")) if isinstance(head, dict) else None,
        "base_sha": _sha(base.get("sha")) if isinstance(base, dict) else None,
    }


def safe_run(value: dict, *, repository: str = REPO) -> dict | None:
    number = value.get("id")
    if type(number) is not int or not 1 <= number <= 999_999_999_999_999:
        return None
    status = value.get("status")
    conclusion = value.get("conclusion")
    return {
        "id": number,
        "name": str(value.get("name") or "")[:120],
        "event": str(value.get("event") or "unknown")[:45],
        "status": status if status in ("queued", "in_progress", "completed", "waiting", "pending") else "unknown",
        "conclusion": conclusion if conclusion in (
            "success", "failure", "cancelled", "skipped", "timed_out",
            "neutral", "action_required", "stale", None
        ) else "unknown",
        "head_sha": _sha(value.get("head_sha")),
        "created_at": _date(value.get("created_at")),
        "updated_at": _date(value.get("updated_at")),
        "html_url": f"https://github.com/{repository}/actions/runs/{number}",
        "run_attempt": value.get("run_attempt") if type(value.get("run_attempt")) is int else None,
    }


def read_github_snapshot(token: str = "") -> dict:
    """Read only RivaL's public repo metadata. Failure raises, never an
    empty zero (the caller publishes unavailable and the collector
    keeps the last verified snapshot).

    The signed receipt is capped by the collector, so the GitHub
    section is budgeted, not open-ended. Every pinned PR is kept --
    the audit trail the board links model work to -- plus the newest
    other PRs up to 20 total, and the 12 newest runs. The dashboard
    renders at most 6 runs in the jobs list; GitHub itself remains the
    full archive.
    """
    pulls = _github_json(
        "/pulls?" + parse.urlencode({
            "state": "all", "sort": "updated", "direction": "desc", "per_page": "25"
        }), token
    )
    result = _github_json("/actions/runs?per_page=45", token)
    if not isinstance(pulls, list) or not isinstance(result, dict):
        raise TypeError("github_response_schema_invalid")
    raw_runs = result.get("workflow_runs")
    if not isinstance(raw_runs, list):
        raise TypeError("github_runs_missing")
    by_number: dict[int, dict] = {}
    for item in pulls:
        if isinstance(item, dict):
            clean = safe_pr(item)
            if clean:
                by_number[clean["number"]] = clean
    for number in PINNED_PRS:
        if number not in by_number:
            cached = _PINNED_PR_CACHE.get(number)
            if cached is not None:
                by_number[number] = cached
                continue
            item = _github_json(f"/pulls/{number}", token, limit=350_000)
            clean = safe_pr(item) if isinstance(item, dict) else None
            if clean and clean["number"] == number:
                by_number[number] = clean
                if clean["state"] == "closed":
                    _PINNED_PR_CACHE[number] = clean
    clean_runs = [
        value for item in raw_runs if isinstance(item, dict)
        if (value := safe_run(item)) is not None
    ]
    if not by_number:
        raise ValueError("github_pulls_empty")
    pinned = [by_number[n] for n in PINNED_PRS if n in by_number]
    newest = [p for p in sorted(
        by_number.values(), key=lambda x: x["number"], reverse=True)
        if p["number"] not in set(PINNED_PRS)
    ][: max(0, RECEIPT_PRS_MAX - len(pinned))]
    return {
        "status": "verified",
        "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "prs": sorted(pinned + newest, key=lambda x: x["number"], reverse=True),
        "runs": clean_runs[:RECEIPT_RUNS_MAX],
    }


TRAINING_WORKFLOW = "archive-model-training.yml"


def read_training_snapshot(token: str = "") -> dict:
    """The living training feed: the archive training workflow's own runs.

    ``verified_at`` is the newest completed run's own ``updated_at`` --
    a real GitHub stamp, never the read time -- so the board's
    training-age alert measures the training cadence, not the receipt
    cadence. Any failure raises; the caller degrades to omitting the
    section. Nothing here fabricates a snapshot or backfills one.
    """
    result = _github_json(
        f"/actions/workflows/{TRAINING_WORKFLOW}/runs?per_page=3", token)
    if not isinstance(result, dict):
        raise TypeError("github_response_schema_invalid")
    raw_runs = result.get("workflow_runs")
    if not isinstance(raw_runs, list) or not raw_runs:
        raise ValueError("github_training_runs_missing")
    runs = [value for item in raw_runs if isinstance(item, dict)
            if (value := safe_run(item)) is not None]
    if not runs:
        raise ValueError("github_training_runs_missing")
    completed = [run for run in runs if run["status"] == "completed"]
    verified = (completed or runs)[0]
    if verified["updated_at"] is None:
        raise ValueError("github_training_run_unstamped")
    return {
        "version": 2,
        "source": "github_actions_archive_model_training",
        "workflow": TRAINING_WORKFLOW,
        "verified_at": verified["updated_at"],
        "captured_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "latest_run": verified,
        "recent_runs": runs,
    }
