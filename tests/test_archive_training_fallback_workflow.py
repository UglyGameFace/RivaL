"""Contract tests for the archive-training workflow guard.

FACTORY-SPEC step 4 replaced the expired Nov-2026 one-time transition
gates with a plain date-free guard: the weekly schedule and manual
dispatch train; pushes never train. These execute the actual guard
script under bash, without accessing private Drive, retraining models
or installing GitHub Actions.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "archive-model-training.yml"


def _guard_script() -> str:
    contents = WORKFLOW.read_text()
    section = contents.split("      - name: Check training guard\n", 1)[1]
    section = section.split("  train:\n", 1)[0]
    script = section.split("        run: |\n", 1)[1]
    return "\n".join(line.removeprefix("          ")
                     for line in script.splitlines())


@pytest.mark.parametrize(("event", "expected"), [
    ("schedule", "true"),
    ("workflow_dispatch", "true"),
    ("push", "false"),
])
def test_plain_training_guard(tmp_path: Path, event: str, expected: str) -> None:
    out = tmp_path / "github-output"
    environment = {**os.environ, "EVENT_NAME": event, "GITHUB_OUTPUT": str(out)}
    result = subprocess.run(
        ["bash", "-eu", "-c", _guard_script()],
        env=environment, capture_output=True, text=True,
        timeout=5, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text().splitlines() == [f"should_run={expected}"]


def test_fallback_cannot_trigger_on_arbitrary_source_changes() -> None:
    workflow = WORKFLOW.read_text()
    assert '  push:\n    branches: [main]\n    paths:\n      - ".github/workflows/archive-model-training.yml"' in workflow
    push = workflow.split("  push:\n", 1)[1].split("  workflow_dispatch:\n", 1)[0]
    paths = [line.strip().removeprefix('- "').removesuffix('"')
             for line in push.splitlines() if line.strip().startswith('- "')]
    assert paths == [".github/workflows/archive-model-training.yml",
                     "src/parlay_bot/research/xmarket_training.py"]
    assert '17 15 13 11 *' not in workflow, "expired annual cron must not rerun"
    assert '    - cron: "30 7 * * 0"' in workflow, "weekly training must be preserved"
    assert '          if [[ "${{ github.event_name }}" == "schedule" || "${{ inputs.publish }}" == "true" ]]; then' in workflow
    assert '          for horizon in 5 15 60; do' in workflow
    assert '        asset: [BTC, ETH, SOL, XRP]' in workflow


def test_expired_one_time_gates_are_gone() -> None:
    workflow = WORKFLOW.read_text()
    # The Nov-2026 transition machinery must not come back: no pinned
    # source run, no exact-base push SHA, no fixed training clock.
    assert 'SOURCE_RUN: "43641543527"' not in workflow
    assert 'verify_xmarket_training_gate' not in workflow
    assert 'b76731e787fe1a7dad5f222b7a934bca82a20121' not in workflow
    assert 'train_end="2026-09-19T00:00:00+00:00"' not in workflow
    assert 'trained_through="2026-11-13T23:55:00+00:00"' not in workflow
    assert '  group: rival-archive-model-training' in workflow
