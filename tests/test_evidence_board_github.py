"""Unit tests for the authenticated, public-only GitHub evidence mirror."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from evidence_board_github import (
    PINNED_PRS,
    read_github_snapshot,
    safe_pr,
    safe_run,
)


class GithubSnapshotTests(unittest.TestCase):
    def test_missing_token_is_unavailable_not_a_empty_success(self) -> None:
        with patch("evidence_board_github._github_json") as http:
            snap = read_github_snapshot("")
        self.assertEqual(snap["status"], "unavailable")
        self.assertIsNone(snap["fetched_at"])
        http.assert_not_called()

    def test_public_fields_only_and_source_urls_canonical(self) -> None:
        x = safe_pr({
            "number": 542, "title": "Evidence board",
            "state": "closed", "merged_at": "2026-11-12T21:41:23Z",
            "merge_commit_sha": "a" * 40,
            "head": {"sha": "b" * 40}, "base": {"sha": "c" * 40},
            "body": "PRIVATE TOKEN DO NOT PUBLISH",
            "email": "person@example.com",
            "html_url": "https://example.com/evil",
        })
        self.assertEqual(x["merged_at"], "2026-11-12T21:41:23Z")
        self.assertEqual(x["html_url"], "https://github.com/UglyGameFace/RivaL/pull/542")
        self.assertNotIn("PRIVATE TOKEN", json.dumps(x))
        self.assertNotIn("example.com", json.dumps(x))
        self.assertNotIn("email", x)
        self.assertIsNone(safe_pr({"number": True}))

    def test_run_has_no_secrets_or_logs(self) -> None:
        row = safe_run({
            "id": 43312718711, "name": "CI", "status": "completed",
            "conclusion": "success", "head_sha": "b" * 40,
            "created_at": "2026-11-12T21:41:25Z",
            "logs_url": "secret-log-url", "actor": {"login": "private"},
            "run_attempt": 1,
        })
        self.assertEqual(row["conclusion"], "success")
        self.assertNotIn("actor", row)
        self.assertNotIn("secret", json.dumps(row))

    def test_signed_job_can_collect_complete_bounded_public_snapshot(self) -> None:
        pulls = [
            {"number": n, "title": f"PR {n}", "state": "closed",
             "merged_at": "2026-11-12T20:00:00Z"}
            for n in PINNED_PRS
        ]
        runs = [{"id": 1, "name": "CI", "status": "completed",
                 "conclusion": "success", "created_at": "2026-11-12T20:00:00Z"}]

        def fake(url: str, token: str, **kwargs: object) -> object:
            self.assertEqual(token, "short-lived-token")
            return pulls if url.startswith("/pulls?") else {"workflow_runs": runs}

        with patch("evidence_board_github._github_json", side_effect=fake) as http:
            snap = read_github_snapshot("short-lived-token")
        self.assertEqual(http.call_count, 2)
        self.assertEqual(snap["status"], "verified")
        self.assertEqual(len(snap["prs"]), len(PINNED_PRS))
        self.assertEqual(len(snap["runs"]), 1)
        self.assertIn("fetched_at", snap)

    def test_schema_failure_does_not_mark_a_snapshot_verified(self) -> None:
        with (
            patch("evidence_board_github._github_json", side_effect=[[], {}]),
            self.assertRaises(TypeError),
        ):
            read_github_snapshot("short-lived-token")


if __name__ == "__main__":
    unittest.main()


class TrainingSnapshotTests(unittest.TestCase):
    """A5: the training snapshot is the archive training workflow's own
    newest completed run — a living feed replacing the frozen seed."""

    _RUN: ClassVar[dict] = {
        "id": 46769850756, "name": "RivaL archive model weekly training",
        "event": "workflow_dispatch", "status": "completed",
        "conclusion": "success", "head_sha": "a" * 40,
        "created_at": "2026-12-01T18:30:00Z",
        "updated_at": "2026-12-01T18:34:00Z", "run_attempt": 1,
        "logs_url": "secret-log-url", "actor": {"login": "private"},
    }

    def test_verified_at_is_the_newest_completed_runs_own_stamp(self) -> None:
        from evidence_board_github import read_training_snapshot
        running = {**self._RUN, "id": 46770000000, "status": "in_progress",
                   "conclusion": None, "updated_at": "2026-12-01T19:00:00Z"}
        with patch("evidence_board_github._github_json",
                   return_value={"workflow_runs": [running, self._RUN]}):
            snap = read_training_snapshot("short-lived-token")
        # The in-progress run is newer but proves nothing finished; the
        # verified stamp is the completed run's own updated_at.
        self.assertEqual(snap["verified_at"], "2026-12-01T18:34:00Z")
        self.assertEqual(snap["latest_run"]["id"], 46769850756)
        self.assertEqual(len(snap["recent_runs"]), 2)
        self.assertNotIn("secret", json.dumps(snap))
        self.assertNotIn("actor", snap["latest_run"])

    def test_missing_runs_raise_instead_of_fabricating(self) -> None:
        from evidence_board_github import read_training_snapshot
        with patch("evidence_board_github._github_json",
                   return_value={"workflow_runs": []}), \
                self.assertRaises(ValueError):
            read_training_snapshot("short-lived-token")
        with self.assertRaises(ValueError):
            read_training_snapshot("")
