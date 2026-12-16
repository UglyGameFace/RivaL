"""Evidence Board Worker source and DOM-free UI smoke tests."""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _require_node(test_case: unittest.TestCase) -> str:
    """Node is required for the evidence-board JS checks.

    Under CI (GitHub Actions always sets CI=true) a missing Node must fail
    loudly: a silent skip would let these checks vanish from the suite
    without anyone noticing (audit F16). Locally Node is optional, so a
    missing install only skips — with a message naming what was skipped.
    """
    node = shutil.which("node")
    if node:
        return node
    if os.environ.get("CI"):
        test_case.fail(
            "Node is required for the evidence-board JS checks but is not "
            "installed (CI must provide Node; the checks cannot silently "
            "skip)."
        )
    test_case.skipTest(
        "Node is not installed; evidence-board JS checks skipped — "
        "install Node to run them."
    )
    raise AssertionError("unreachable: fail/skipTest above always raise")


class EvidenceBoardSourceTests(unittest.TestCase):
    def test_board_worker_is_retired_notice(self) -> None:
        # The board was retired 2026-12-15 by owner order. The worker
        # serves only the retired notice: no signed-snapshot receiver,
        # no live routes, no market bridge, no alert webhook. The
        # board-UI JS harnesses that tested the old surface
        # (test_evidence_board_ui/status/alert/live_strip and
        # test_rival_operations_api) were removed with it; the
        # collector, stream and deploy-contract checks below remain
        # because the collector and its records are preserved.
        script = (ROOT / "web/evidence-board/worker.js").read_text()
        self.assertIn("RivaL Evidence Board — Retired", script)
        self.assertIn("desk.the420lobby.com", script)
        self.assertNotIn("RIVAL_EVIDENCE_RECEIPTS.fetch", script)
        self.assertNotIn("not-in-signed-snapshot", script)
        self.assertNotIn("publicGithubRunDetails", script)
        self.assertNotIn("/live-state", script)
        self.assertNotIn("STREAM DOWN", script)

    def test_safe_cloudflare_builds_deployment_contract(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_worker_deploy.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_actual_collector_signed_round_trip(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_collector.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_live_stream_relay_round_trip(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_stream.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
