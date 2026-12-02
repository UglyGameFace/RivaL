"""In-bot GitHub evidence reader (board_github).

Pins three things:

1. Port equivalence: on identical fixture responses, the in-bot
   reader produces exactly the sections the Actions publisher's
   reader (tools/evidence_board_github.py) produces -- the board
   renders the sections it has always rendered.
2. The credential-free difference: the publisher's reader refuses to
   run without a token; the in-bot reader reads the public repo with
   no Authorization header at all (and uses one when provided).
3. The pinned-PR cache that keeps the unauthenticated read inside
   the 60 requests/hour budget: closed pinned PRs are fetched once
   per process, open ones never cached, failures never cached.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import evidence_board_github as publisher_github

from parlay_bot.perpetuals import board_github

PINNED = board_github.PINNED_PRS

PULLS = [
    {"number": 940, "title": "Newest work", "state": "open",
     "created_at": "2026-12-02T10:00:00Z", "updated_at": "2026-12-02T11:00:00Z",
     "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40},
     "body": "PRIVATE BODY DO NOT PUBLISH"},
    {"number": 939, "title": "Just merged", "state": "closed",
     "merged_at": "2026-12-02T09:00:00Z", "merge_commit_sha": "c" * 40,
     "created_at": "2026-12-02T08:00:00Z", "updated_at": "2026-12-02T09:00:00Z",
     "head": {"sha": "d" * 40}, "base": {"sha": "e" * 40}},
]

RUNS = {"workflow_runs": [
    {"id": 46850000001, "name": "CI", "event": "push", "status": "completed",
     "conclusion": "success", "head_sha": "f" * 40,
     "created_at": "2026-12-02T11:00:00Z", "updated_at": "2026-12-02T11:05:00Z",
     "run_attempt": 1, "logs_url": "secret-log-url"},
]}

TRAINING_RUNS = {"workflow_runs": [
    {"id": 46770998266, "name": "RivaL archive model weekly training",
     "event": "workflow_dispatch", "status": "completed",
     "conclusion": "success", "head_sha": "a" * 40,
     "created_at": "2026-12-01T23:34:02Z", "updated_at": "2026-12-02T00:13:13Z",
     "run_attempt": 1},
]}


def pinned_pr(number: int, state: str = "closed") -> dict:
    return {"number": number, "title": f"Pinned {number}", "state": state,
            "merged_at": "2026-11-12T20:00:00Z" if state == "closed" else None,
            "merge_commit_sha": "a" * 40,
            "created_at": "2026-11-12T19:00:00Z",
            "updated_at": "2026-11-12T20:00:00Z",
            "head": {"sha": "b" * 40}, "base": {"sha": "c" * 40}}


def make_fake(pulls=None, pinned_state: str = "closed", calls: list | None = None):
    pulls = PULLS if pulls is None else pulls

    def fake(path, token, **kwargs):
        if calls is not None:
            calls.append(path)
        if path.startswith("/pulls?"):
            return pulls
        if path.startswith("/actions/workflows/"):
            return TRAINING_RUNS
        if path.startswith("/actions/runs"):
            return RUNS
        if path.startswith("/pulls/"):
            return pinned_pr(int(path.rsplit("/", 1)[1]), pinned_state)
        raise AssertionError(f"unexpected path {path}")

    return fake


class PortEquivalenceTests(unittest.TestCase):
    def setUp(self) -> None:
        board_github.reset_pinned_cache()
        self.addCleanup(board_github.reset_pinned_cache)

    def test_github_snapshot_matches_publisher(self) -> None:
        with patch("evidence_board_github._github_json",
                   side_effect=make_fake()):
            expected = publisher_github.read_github_snapshot("tok")
        with patch("parlay_bot.perpetuals.board_github._github_json", side_effect=make_fake()):
            actual = board_github.read_github_snapshot("tok")
        self.assertEqual(actual["prs"], expected["prs"])
        self.assertEqual(actual["runs"], expected["runs"])
        self.assertEqual(actual["status"], "verified")
        self.assertNotIn("PRIVATE BODY", json.dumps(actual))
        self.assertNotIn("secret", json.dumps(actual))

    def test_training_snapshot_matches_publisher(self) -> None:
        with patch("evidence_board_github._github_json",
                   side_effect=make_fake()):
            expected = publisher_github.read_training_snapshot("tok")
        with patch("parlay_bot.perpetuals.board_github._github_json", side_effect=make_fake()):
            actual = board_github.read_training_snapshot("tok")
        self.assertEqual(actual["verified_at"], "2026-12-02T00:13:13Z")
        self.assertEqual(actual["latest_run"], expected["latest_run"])
        self.assertEqual(actual["recent_runs"], expected["recent_runs"])


class CredentialFreeTests(unittest.TestCase):
    def setUp(self) -> None:
        board_github.reset_pinned_cache()
        self.addCleanup(board_github.reset_pinned_cache)

    def test_empty_token_reads_public_repo(self) -> None:
        # The publisher refuses outright without a token; the in-bot
        # reader is the deliberate divergence -- it reads anyway.
        self.assertEqual(
            publisher_github.read_github_snapshot("")["status"],
            "unavailable")
        with patch("parlay_bot.perpetuals.board_github._github_json", side_effect=make_fake()):
            snap = board_github.read_github_snapshot("")
        self.assertEqual(snap["status"], "verified")
        with patch("parlay_bot.perpetuals.board_github._github_json", side_effect=make_fake()):
            training = board_github.read_training_snapshot("")
        self.assertEqual(training["version"], 2)

    def test_no_authorization_header_without_token(self) -> None:
        seen = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, limit):
                return b"[]"

        def fake_urlopen(req, timeout=None):
            seen.update(req.headers)
            return Resp()

        with patch("parlay_bot.perpetuals.board_github.request.urlopen", fake_urlopen):
            board_github._github_json("/pulls?per_page=1", "")
        self.assertNotIn("Authorization", seen)
        with patch("parlay_bot.perpetuals.board_github.request.urlopen", fake_urlopen):
            board_github._github_json("/pulls?per_page=1", "tok")
        self.assertEqual(seen.get("Authorization"), "Bearer tok")

    def test_failures_raise_with_publisher_labels(self) -> None:
        # github_pulls_empty needs BOTH an empty pulls list and pinned
        # fetches that sanitize to nothing -- with pinned succeeding,
        # an empty list still yields a verified pinned-only snapshot.
        def empty_fake(path, token, **kwargs):
            if path.startswith("/pulls?"):
                return []
            if path.startswith("/actions/runs"):
                return RUNS
            if path.startswith("/pulls/"):
                return {}
            raise AssertionError(path)

        with patch("parlay_bot.perpetuals.board_github._github_json",
                   side_effect=empty_fake), self.assertRaises(ValueError) as ctx:
            board_github.read_github_snapshot("")
        self.assertEqual(str(ctx.exception), "github_pulls_empty")
        with patch("parlay_bot.perpetuals.board_github._github_json",
                   return_value={"workflow_runs": []}), self.assertRaises(ValueError) as ctx:
            board_github.read_training_snapshot("")
        self.assertEqual(str(ctx.exception), "github_training_runs_missing")


class PinnedCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        board_github.reset_pinned_cache()
        self.addCleanup(board_github.reset_pinned_cache)

    def test_closed_pinned_fetched_once_per_process(self) -> None:
        calls: list = []
        with patch("parlay_bot.perpetuals.board_github._github_json",
                   side_effect=make_fake(calls=calls)):
            board_github.read_github_snapshot("")
            first = [c for c in calls if c.startswith("/pulls/")]
            calls.clear()
            snap = board_github.read_github_snapshot("")
            second = [c for c in calls if c.startswith("/pulls/")]
        self.assertEqual(len(first), len(PINNED))
        self.assertEqual(second, [])
        self.assertEqual(len(snap["prs"]), len(PINNED) + 2)

    def test_open_pinned_is_never_cached(self) -> None:
        calls: list = []
        with patch("parlay_bot.perpetuals.board_github._github_json",
                   side_effect=make_fake(pinned_state="open", calls=calls)):
            board_github.read_github_snapshot("")
            calls.clear()
            board_github.read_github_snapshot("")
        refetched = [c for c in calls if c.startswith("/pulls/")]
        self.assertEqual(len(refetched), len(PINNED))

    def test_failed_pinned_fetch_is_not_cached(self) -> None:
        attempts = {"n": 0}

        def flaky(path, token, **kwargs):
            if path.startswith("/pulls/"):
                attempts["n"] += 1
                raise ValueError("github_response_too_large")
            return make_fake()(path, token, **kwargs)

        with patch("parlay_bot.perpetuals.board_github._github_json",
                   side_effect=flaky), self.assertRaises(ValueError):
            board_github.read_github_snapshot("")
        self.assertEqual(board_github._PINNED_PR_CACHE, {})
        self.assertGreater(attempts["n"], 0)


if __name__ == "__main__":
    unittest.main()
