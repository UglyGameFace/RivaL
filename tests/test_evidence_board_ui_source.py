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
    def test_authentic_read_only_receiver(self) -> None:
        script = (ROOT / "web/evidence-board/worker.js").read_text()
        self.assertIn("RIVAL_EVIDENCE_RECEIPTS.fetch", script)
        self.assertIn("req.method!=='GET'&&req.method!=='HEAD'", script)
        self.assertIn("not-in-signed-snapshot", script)
        self.assertIn("publicGithubRunDetails", script)
        self.assertNotIn("return tracked.map(", script)

    def test_embedded_js_with_signed_fixture(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_board_ui.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_source_health_requires_real_production_reads(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_board_status.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_public_market_bridge_sanitization(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_rival_operations_api.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_safe_cloudflare_builds_deployment_contract(self) -> None:
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_worker_deploy.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_board_live_routes_and_strip(self) -> None:
        script = (ROOT / "web/evidence-board/worker.js").read_text()
        # Read-only surface stays read-only: the live routes are GET
        # routes behind the same method gate as every other route.
        self.assertIn("url.pathname==='/live-state'", script)
        self.assertIn("url.pathname==='/live'", script)
        self.assertIn("websocket_upgrade_required", script)
        self.assertIn("typeof BOARD_LIVE!=='undefined'", script)
        self.assertIn("STREAM DOWN", script)
        self.assertIn("rival-live-state", script)
        node = _require_node(self)
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_live_strip.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_alert_webhook_body_carries_discord_content(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is not installed")
        result = subprocess.run(
            [node, str(ROOT / "tools/test_evidence_board_alert.js")],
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
