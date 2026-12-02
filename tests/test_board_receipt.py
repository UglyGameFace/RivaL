"""In-bot evidence-board receipt feed (board_receipt).

Three guarantees are pinned here:

1. The payload summarizers transcribed into the bot produce byte-equal
   output to the GitHub Actions publisher they replace
   (tools/evidence_board_receipt.py) on the same inputs -- the board
   must render exactly the receipt it has always rendered.
2. The host report's live-grading section comes from the injected lean
   reader when the feed assembles it, and from the historical reader
   when nothing is injected.
3. The transport signs with the bot's stream secret, validate mode
   (the shadow gate) is the feed's default posture, and publication
   happens only in push mode after an accepted reply.
"""
from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import evidence_board_receipt as publisher

from parlay_bot.perpetuals import (
    board_github,
    board_receipt,
    evidence_score_receipt,
    learning_health_receipt,
    live_stream,
)

NOW = datetime(2026, 12, 2, 8, 22, 4, tzinfo=UTC)
CHECKED = NOW.isoformat()

REPORT = {
    "outcome": "verified",
    "forecast": {"status": "fresh", "issued": 120, "settled": 118},
    "learning": {"status": "fresh", "settled": 118},
    "actual_learning": {
        "status": "weight_updates_observed",
        "model_version": "prospective-logistic-persistent-v3",
        "latest_weights_sha256_prefix": "0123456789abcdef",
        "latest_seed_sha256_prefix": "fedcba9876543210",
        "latest_online_training_updates": 4321,
        "sampled_forecasts": 900,
        "sampled_model_streams": 40,
        "streams_with_verified_weight_updates": 12,
        "lab": {
            "status": "recorded", "sampled_streams": 8,
            "streams_with_training_updates": 3,
            "latest_checkpoint_at": "2026-12-02T07:00:00+00:00",
        },
    },
    "recent_forward_calls": {
        "status": "observed", "captured_at": "2026-12-02T08:00:00+00:00",
        "rows": [{
            "asset": "BTC", "horizon": 15, "venue": "binance",
            "quote": "USDT",
            "issued_at": "2026-12-02T07:50:00+00:00",
            "target_opened_at": "2026-12-02T07:50:00+00:00",
            "target_close_at": "2026-12-02T08:05:00+00:00",
            "settled_at": None, "probability": 0.62,
        }],
    },
    "forward_proof": {
        "status": "recorded", "evaluated_scopes": 71, "fresh_scopes": 12,
        "qualified_paper_scopes": 0,
        "best_exact_source": {
            "asset": "BTC", "horizon_minutes": 15, "venue": "binance",
            "quote": "USDT", "fresh": True, "qualified_paper": False,
            "checks": {"targets": True, "days": False},
            "quote_coverage": 0.83, "targets": 200, "days": 21,
            "eligible_quotes": 100, "closed_quotes": 83,
            "missing_quote_windows": 17, "trades": 50, "gain": 0.01,
            "severe_lower_bps": -120.0, "promotion_status": "held",
        },
    },
    "perp_contexts": {
        "status": "recorded",
        "venues": [{"venue": "binance", "rows_24h": 100, "contracts": 4,
                    "latest_observed_at": "2026-12-02T08:20:00+00:00"}],
    },
    "venue_streams": {
        "status": "recorded",
        "venues": [{"venue": "bybit", "streams": 12, "candles_24h": 3000,
                    "latest_observed_at": "2026-12-02T08:20:00+00:00"}],
    },
    "research_loop": {
        "status": "recorded", "enabled": True,
        "drive_folder_ids_present": True,
        "recent_by_status": {"queued": 2}, "recent_submitted_to_drive": 1,
    },
    "live_grading": {
        "schema": "rival-live-grading-v1", "status": "recorded",
        "tests": [{"id": "late-window", "calls": 257}],
        "completed_tests": [{"id": "fair-value-pm"}],
        "live_model": {"model": "prospective-logistic-persistent-v3"},
        "candidates": {"status": "recorded"},
    },
}

DRIVE = {
    "status": "verified_reports", "reports_considered": 3,
    "latest_report_at": "2026-12-02T06:00:00+00:00",
    "reports": [{
        "asset": "BTC", "horizon": 15, "status": "fitted",
        "family": "xmarket_v1", "model_version": "xmarket-v1-abc",
        "artifact_sha256_prefix": "0123456789ab", "gate_failures": [],
        "pm_status": "verified", "kalshi_status": "blocked",
        "pm_pairs": 10, "kalshi_pairs": 0, "eligible_rows": 100,
        "gate_passed": False, "report_modified_at": "2026-12-02T06:00:00+00:00",
        "reason": "offline_gates_failed",
    }],
}

GITHUB_DOWN = {"status": "unavailable", "fetched_at": None,
               "prs": [], "runs": []}

GITHUB_OK = {
    "status": "verified", "fetched_at": CHECKED,
    "prs": [{"number": 939, "title": "Just merged", "state": "closed",
             "merged_at": "2026-12-02T09:00:00Z",
             "merge_commit_sha": "c" * 40,
             "created_at": "2026-12-02T08:00:00Z",
             "updated_at": "2026-12-02T09:00:00Z",
             "html_url": "https://github.com/UglyGameFace/RivaL/pull/939",
             "head_sha": "d" * 40, "base_sha": "e" * 40}],
    "runs": [{"id": 46850000001, "name": "CI", "event": "push",
              "status": "completed", "conclusion": "success",
              "head_sha": "f" * 40,
              "created_at": "2026-12-02T11:00:00Z",
              "updated_at": "2026-12-02T11:05:00Z",
              "html_url": "https://github.com/UglyGameFace/RivaL/actions/runs/46850000001",
              "run_attempt": 1}],
}

TRAINING_OK = {
    "version": 2, "source": "github_actions_archive_model_training",
    "workflow": "archive-model-training.yml",
    "verified_at": "2026-12-02T00:13:13Z", "captured_at": CHECKED,
    "latest_run": {"id": 46770998266,
                   "name": "RivaL archive model weekly training",
                   "event": "workflow_dispatch", "status": "completed",
                   "conclusion": "success", "head_sha": "a" * 40,
                   "created_at": "2026-12-01T23:34:02Z",
                   "updated_at": "2026-12-02T00:13:13Z",
                   "html_url": "https://github.com/UglyGameFace/RivaL/actions/runs/46770998266",
                   "run_attempt": 1},
    "recent_runs": [],
}

PERFORMANCE = {
    "status": "observed", "captured_at": CHECKED, "window_hours": 24,
    "sampling_policy": "per-asset-horizon-close-v3",
    "sample_limit_per_scope": 500,
    "scopes": [{
        "asset": "BTC", "horizon": 15, "paired_outcomes": 42,
        "model_brier": 0.24, "baseline_brier": 0.25,
        "model_version": "prospective-logistic-persistent-v3",
    }],
}

XMARKET_DOC = {
    "asset": "BTC", "horizon_minutes": 15, "status": "recorded",
    "reason": None, "as_of": CHECKED,
    "export": {"status": "recorded", "rows": 100,
               "sha256_prefix": "0123456789abcdef"},
    "history": {"status": "recorded", "rows": 50},
    "training": {"status": "recorded"},
}


class PortEquivalenceTests(unittest.TestCase):
    """The in-bot port must equal the publisher it replaces."""

    def test_summarize_host_matches_publisher(self) -> None:
        self.assertEqual(board_receipt.summarize_host(REPORT),
                         publisher.summarize_host(REPORT))
        self.assertEqual(board_receipt.summarize_host(None),
                         publisher.summarize_host(None))
        self.assertEqual(board_receipt.summarize_host({}),
                         publisher.summarize_host({}))

    def test_source_details_match_publisher(self) -> None:
        host, db = board_receipt.summarize_host(REPORT)
        for errors in ({}, {"drive": ValueError(
                "drive_credentials_not_configured")},
                {"host": RuntimeError("db down")},
                {"performance": HTTPError(
                    "https://example.invalid", 403, "no", {}, None)}):
            self.assertEqual(
                board_receipt.build_source_details(
                    host, db, DRIVE, GITHUB_DOWN, PERFORMANCE, errors,
                    CHECKED),
                publisher.build_source_details(
                    host, db, DRIVE, GITHUB_DOWN, PERFORMANCE, errors,
                    CHECKED))

    def test_xmarket_summary_and_grading_block_match(self) -> None:
        self.assertEqual(
            board_receipt.summarize_xmarket_report(
                XMARKET_DOC, "2026-12-02T06:00:00+00:00"),
            publisher.summarize_xmarket_report(
                XMARKET_DOC, "2026-12-02T06:00:00+00:00"))
        self.assertEqual(board_receipt._live_grading_block(REPORT),
                         publisher._live_grading_block(REPORT))
        self.assertEqual(board_receipt._live_grading_block(None),
                         publisher._live_grading_block(None))


class ReadReceiptSeamTests(unittest.TestCase):
    """read_receipt uses the injected lean reader only when given one."""

    def _patched(self, live_grading_impl):
        store = SimpleNamespace(close=lambda: None)
        patches = [
            patch.object(learning_health_receipt, "Settings", lambda: SimpleNamespace(
                rival_storage_backend="postgres",
                rival_database_url=SimpleNamespace(
                    get_secret_value=lambda: "dsn"))),
            patch.object(learning_health_receipt, "PostgresHotStore",
                         lambda dsn: store),
            patch.object(learning_health_receipt, "_performance_cycles",
                         lambda ctx: {"forecast": {}, "learning": {}}),
            patch.object(learning_health_receipt, "_status",
                         lambda cycle, now: {"status": "fresh"}),
            patch.object(learning_health_receipt, "_xmarket_progress",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_future_proof",
                         lambda s, n: {"xmarket_v1": {}}),
            patch.object(learning_health_receipt, "_xmarket_forward_handoff",
                         lambda x, f: {}),
            patch.object(learning_health_receipt, "_actual_learning_progress",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "read_forward_calls",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "read_advance_receipt",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_perp_contexts",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_venue_stream_coverage",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_path_target_progress",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_contest_progress",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "read_xmarket_watchdog",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "read_xmarket_quotes",
                         lambda s, n, x: {}),
            patch.object(learning_health_receipt, "_research_progress",
                         lambda s, settings: {}),
            patch.object(learning_health_receipt, "_runtime_diagnostics",
                         lambda s, n: {}),
            patch.object(learning_health_receipt, "_live_grading",
                         live_grading_impl),
        ]
        for item in patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in patches])

    def test_injected_reader_wins(self) -> None:
        def forbidden(store, now):
            raise AssertionError("fat reader must not run for the feed")

        self._patched(forbidden)
        sentinel = {"schema": "rival-live-grading-v1", "status": "lean"}
        report = learning_health_receipt.read_receipt(
            live_grading_fn=lambda store, now: sentinel)
        self.assertIs(report["live_grading"], sentinel)

    def test_default_reader_unchanged(self) -> None:
        sentinel = {"schema": "rival-live-grading-v1", "status": "fat"}
        self._patched(lambda store, now: sentinel)
        report = learning_health_receipt.read_receipt()
        self.assertIs(report["live_grading"], sentinel)


class PayloadAssemblyTests(unittest.TestCase):
    def _payload(self, report=REPORT, drive=DRIVE, performance=PERFORMANCE,
                 github=GITHUB_OK, training=TRAINING_OK):
        github_patch = patch.object(
            board_github, "read_github_snapshot",
            side_effect=github if isinstance(github, BaseException)
            else None, return_value=github)
        training_patch = patch.object(
            board_github, "read_training_snapshot",
            side_effect=training if isinstance(training, BaseException)
            else None, return_value=training)
        with patch.object(learning_health_receipt, "read_receipt",
                          return_value=report) as read_mock, \
                patch.object(evidence_score_receipt, "read_scores",
                             return_value=performance), \
                patch.object(board_receipt, "read_drive",
                             return_value=drive), \
                github_patch, training_patch:
            payload, parts = board_receipt.build_receipt_payload(NOW)
        # The feed must inject its lean reader into the host report.
        kwargs = read_mock.call_args.kwargs
        self.assertIs(kwargs.get("live_grading_fn"),
                      board_receipt._lean_live_grading)
        return payload, parts

    def test_payload_shape(self) -> None:
        payload, parts = self._payload()
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["captured_at"], CHECKED)
        self.assertEqual(payload["collection"]["event"], "schedule")
        self.assertEqual(payload["collection"]["dispatch_type"],
                         "in-bot-board-feed")
        self.assertIsNone(payload["collection"]["run_id"])
        self.assertEqual(payload["github"], GITHUB_OK)
        self.assertEqual(payload["training"], TRAINING_OK)
        self.assertEqual(payload["sources"]["github"]["status"], "ok")
        self.assertEqual(payload["live_grading"]["tests"][0]["id"],
                         "late-window")
        self.assertEqual(set(payload["sources"]),
                         set(board_receipt.SOURCE_NAMES))
        body = live_stream.canonical_body(payload)
        self.assertLessEqual(len(body), board_receipt.RECEIPT_MAX_BYTES)
        self.assertEqual(parts["errors"], [])

    def test_github_failure_degrades_like_the_publisher(self) -> None:
        payload, parts = self._payload(
            github=ValueError("github_pulls_empty"))
        self.assertEqual(payload["github"], GITHUB_DOWN)
        self.assertEqual(parts["errors"], ["github"])
        self.assertEqual(payload["sources"]["github"]["status"],
                         "failed_read")
        # The shared classifier's fixed vocabulary: an unrecognized
        # ValueError label publishes as invalid_response, never hidden.
        self.assertEqual(payload["sources"]["github"]["reason"],
                         "invalid_response")
        # The training section is unaffected by the github failure.
        self.assertEqual(payload["training"], TRAINING_OK)

    def test_training_failure_omits_the_section(self) -> None:
        payload, parts = self._payload(
            training=ValueError("github_training_runs_missing"))
        self.assertIsNone(payload["training"])
        self.assertEqual(parts["errors"], ["training"])
        # The github section is unaffected by the training failure.
        self.assertEqual(payload["github"], GITHUB_OK)

    def test_host_failure_degrades_not_hides(self) -> None:
        with patch.object(learning_health_receipt, "read_receipt",
                          side_effect=RuntimeError("db down")), \
                patch.object(evidence_score_receipt, "read_scores",
                             return_value=PERFORMANCE), \
                patch.object(board_receipt, "read_drive",
                             return_value=DRIVE), \
                patch.object(board_github, "read_github_snapshot",
                             return_value=GITHUB_OK), \
                patch.object(board_github, "read_training_snapshot",
                             return_value=TRAINING_OK):
            payload, parts = board_receipt.build_receipt_payload(NOW)
        self.assertEqual(parts["errors"], ["host"])
        self.assertEqual(payload["host"]["status"], "unavailable")
        # The failure is published, not hidden: the forecast source
        # detail carries the read error (the postgres detail reports
        # no_records, the publisher's own branch order for a host read
        # that produced no counts at all).
        self.assertEqual(payload["sources"]["discloud_forecast"]["status"],
                         "failed_read")
        self.assertEqual(payload["sources"]["postgres"]["status"],
                         "no_records")


class TransportTests(unittest.TestCase):
    SECRET = "s" * 40

    def _env(self):
        return patch.dict("os.environ",
                          {live_stream.SECRET_ENV: self.SECRET}, clear=False)

    def test_signing_and_validate_header(self) -> None:
        captured = {}

        def fake_transport(url, body, headers):
            captured.update(url=url, body=body, headers=headers)
            return 200, {"status": "validated"}

        with self._env():
            out = board_receipt.post_receipt(
                {"schema_version": 1, "captured_at": CHECKED},
                mode="validate", transport=fake_transport)
        self.assertEqual(out["status"], "validated")
        self.assertTrue(captured["url"].endswith("/stream/receipt"))
        self.assertEqual(
            captured["headers"]["x-stream-signature"],
            live_stream.sign_body(self.SECRET, captured["body"]))
        self.assertEqual(captured["headers"].get("x-receipt-mode"),
                         "validate")

    def test_publish_mode_sends_no_validate_header(self) -> None:
        captured = {}

        def fake_transport(url, body, headers):
            captured.update(headers=headers)
            return 202, {"status": "accepted"}

        with self._env():
            board_receipt.post_receipt(
                {"schema_version": 1}, mode="publish",
                transport=fake_transport)
        self.assertNotIn("x-receipt-mode", captured["headers"])

    def test_missing_secret_and_oversize_fail_loudly(self) -> None:
        with patch.dict("os.environ", {}, clear=True), \
                self.assertRaises(ValueError):
            board_receipt.post_receipt({"schema_version": 1})
        with self._env():
            big = {"blob": "x" * (board_receipt.RECEIPT_MAX_BYTES + 1)}
            with self.assertRaises(ValueError):
                board_receipt.post_receipt(
                    big, transport=lambda u, b, h: (200, {}))


class FeedCycleTests(unittest.TestCase):
    def _run(self, push, reply):
        posts = []
        emitted = []

        def fake_post(payload, *, mode):
            posts.append(mode)
            return reply

        with patch.object(board_receipt, "build_receipt_payload",
                          return_value=({"captured_at": CHECKED,
                                         "live_grading": {"tests": []}},
                                        {"live_grading": None})), \
                patch.object(board_receipt, "post_receipt", fake_post), \
                patch.object(board_receipt, "emit_stream_blocks",
                             lambda parts: emitted.append(parts)):
            summary = board_receipt.BoardReceiptFeed(push=push).run_cycle(NOW)
        return summary, posts, emitted

    def test_shadow_cycle_validates_and_publishes_nothing(self) -> None:
        summary, posts, emitted = self._run(
            False, {"status": "validated", "_http_status": 200,
                    "digest": "ab12"})
        self.assertEqual(posts, ["validate"])
        self.assertEqual(emitted, [])
        self.assertEqual(summary["mode"], "shadow")
        self.assertFalse(summary["published"])
        self.assertEqual(summary["collector_status"], "validated")
        self.assertIn("rss_before_mb", summary)
        self.assertIn("hwm_after_mb", summary)

    def test_push_cycle_publishes_and_echoes(self) -> None:
        summary, posts, emitted = self._run(
            True, {"status": "accepted", "_http_status": 202})
        self.assertEqual(posts, ["publish"])
        self.assertTrue(summary["published"])
        self.assertEqual(len(emitted), 1)

    def test_push_cycle_without_acceptance_echoes_nothing(self) -> None:
        summary, _posts, emitted = self._run(
            True, {"status": "stale_ignored", "_http_status": 200})
        self.assertFalse(summary["published"])
        self.assertEqual(emitted, [])


class FlagTests(unittest.TestCase):
    def test_flags_default_off_and_cadence_default(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(board_receipt.env_flag(
                board_receipt.ENABLED_ENV))
            self.assertFalse(board_receipt.env_flag(
                board_receipt.PUSH_ENV))
            self.assertEqual(board_receipt.cycle_seconds(), 600.0)

    def test_cadence_override_and_clamp(self) -> None:
        with patch.dict("os.environ",
                        {board_receipt.SECONDS_ENV: "120"}, clear=True):
            self.assertEqual(board_receipt.cycle_seconds(), 120.0)
        with patch.dict("os.environ",
                        {board_receipt.SECONDS_ENV: "5"}, clear=True):
            self.assertEqual(board_receipt.cycle_seconds(), 30.0)


if __name__ == "__main__":
    unittest.main()
