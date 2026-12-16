"""Step 4.5 display proving tests (D1–D11 + board D10), as amended by
the owner-approved Option A display basis (2026-12-09).

- No user-facing headline says "Edge vs main" anywhere in discord_app.
- "main model" survives only in the explicit allow-list: the Q&A
  synonym map's input phrase, and model_detail's module docstring /
  historical design descriptions (design history, not headlines).
- trial_board folds market_gain as the headline wherever a scope has
  a real market gain; a scope with no market gain (perp slots never
  have one) falls back to forward_gain vs the baseline model, the
  row is labeled with that basis, and the two bases are never
  blended. Display basis only — promotion gates are untouched.
- The board receipt publishes baseline_comparator as the same object
  as the deprecated incumbent alias.
"""
from __future__ import annotations

from pathlib import Path

from parlay_bot.discord_app import trial_board

DISCORD_APP = Path(__file__).resolve().parents[1] / "src" / "parlay_bot" / "discord_app"


def test_no_edge_vs_main_anywhere_in_discord_app():
    offenders = []
    for path in sorted(DISCORD_APP.glob("*.py")):
        if "Edge vs main" in path.read_text(encoding="utf-8"):
            offenders.append(path.name)
    assert offenders == []


def test_main_model_only_in_allow_list():
    offenders = []
    for path in sorted(DISCORD_APP.glob("*.py")):
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1):
            if "main model" not in line:
                continue
            if path.name == "answer_cards.py" and '"main model": "baseline model"' in line:
                continue  # the Q&A synonym map's input phrase
            if path.name == "model_detail.py" and lineno < 140:
                continue  # module docstring + historical design descriptions
            offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == []


def test_fold_prefers_market_gain_and_labels_basis():
    info = {"targets": 200, "days": 21, "forward_gain": -0.01,
            "market_gain": 0.02, "qualified": False,
            "cost_proof": {"severe": {"paired_gain_bps": 10.0, "windows": 100}}}
    rows = trial_board.fold([("okx", "BTC", {"flow_v3": info})], [])
    assert len(rows) == 1
    row = rows[0]
    assert row.gain == 0.02
    assert row.gain_basis == "market"
    assert row.status == "ahead"
    text = trial_board.table(rows)
    assert "Ahead of the market" in text


def test_fold_falls_back_when_scope_has_no_market_gain():
    info = {"targets": 200, "days": 21, "forward_gain": 0.02,
            "qualified": False,
            "cost_proof": {"severe": {"paired_gain_bps": 10.0, "windows": 100}}}
    rows = trial_board.fold([("okx", "BTC", {"flow_v3": info})], [])
    row = rows[0]
    assert row.gain == 0.02
    assert row.gain_basis == "baseline"
    text = trial_board.table(rows)
    assert "Ahead of the baseline model" in text
    # Owner-approved Option A (2026-12-09): a post-rework perp scope
    # stores market_gain=None because it has no market reference; it
    # falls back to forward_gain, labeled with the baseline basis.
    info2 = dict(info, market_gain=None)
    rows2 = trial_board.fold([("okx", "BTC", {"flow_v3": info2})], [])
    assert rows2[0].gain == 0.02
    assert rows2[0].gain_basis == "baseline"
    assert rows2[0].status == "ahead"
    # Two no-market scopes fold into one result-weighted baseline gain.
    info3 = dict(info, targets=100, forward_gain=-0.01, market_gain=None)
    rows3 = trial_board.fold(
        [("okx", "BTC", {"flow_v3": info2}),
         ("bitget", "BTC", {"flow_v3": info3})], [])
    assert rows3[0].gain_basis == "baseline"
    assert abs(rows3[0].gain - (0.02 * 200 - 0.01 * 100) / 300) < 1e-12


def test_fold_never_blends_bases_across_scopes():
    market = {"targets": 100, "days": 21, "forward_gain": -0.05,
              "market_gain": 0.03, "qualified": False, "cost_proof": {}}
    legacy = {"targets": 100, "days": 21, "forward_gain": 0.09,
              "qualified": False, "cost_proof": {}}
    rows = trial_board.fold(
        [("okx", "BTC", {"flow_v3": market}),
         ("bitget", "BTC", {"flow_v3": legacy})], [])
    row = rows[0]
    assert row.gain_basis == "market"
    assert row.gain == 0.03  # the market aggregate only; 0.09 never enters
    # Same rule when the no-market scope is post-rework (key present,
    # value None): its forward_gain still never enters a market row.
    perp = dict(legacy, market_gain=None)
    rows2 = trial_board.fold(
        [("okx", "BTC", {"flow_v3": market}),
         ("bitget", "BTC", {"flow_v3": perp})], [])
    assert rows2[0].gain_basis == "market"
    assert rows2[0].gain == 0.03


def test_leader_line_market_wording():
    info = {"targets": 100, "days": 10, "forward_gain": -0.05,
            "market_gain": 0.03, "qualified": False, "cost_proof": {}}
    rows = trial_board.fold([("okx", "BTC", {"flow_v3": info})], [])
    line = trial_board.leader_line(rows)
    assert "Closest on current evidence" in line
    passed = trial_board.TrialRow(
        name="X", days=21, results=200, gain=0.02, ahead=1, exchanges=1,
        stopped=0, passed=True, after_fees_bps=5.0)
    assert "can become champion here" in trial_board.leader_line([passed])
    empty = trial_board.leader_line([])
    assert empty == "No test model is beating the market here yet."


def test_receipt_baseline_comparator_alias():
    import sys

    tools = Path(__file__).resolve().parents[1] / "tools"
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    import evidence_board_receipt as module
    report = {"actual_learning": {
        "status": "weight_updates_observed",
        "model_version": "prospective-logistic-persistent-v3",
        "latest_weights_sha256_prefix": "abcdef012345",
        "latest_seed_sha256_prefix": "0123456789ab",
        "latest_online_training_updates": 84,
        "sampled_forecasts": 12, "sampled_model_streams": 3,
        "streams_with_verified_weight_updates": 2,
        "lab": {"status": "recorded", "sampled_streams": 4,
                "streams_with_training_updates": 2,
                "latest_checkpoint_at": "2026-11-16T10:00:00+00:00"},
    }}
    out = module._model_artifacts(report, "fresh", [])
    assert out["status"] == "recorded"
    assert out["baseline_comparator"] is out["incumbent"]
    assert out["baseline_comparator"]["model_version"] == (
        "prospective-logistic-persistent-v3")
    empty = module._model_artifacts(None, None, None)
    assert empty["incumbent"] is None
    assert empty["baseline_comparator"] is None
    # The board worker itself was retired 2026-12-15 by owner order:
    # it no longer renders these strings — every route serves the
    # retired notice. The receipt-side alias assertions above stand;
    # the worker-side assertions now pin the retired state instead of
    # the retired-away B2/B3 rendering.
    worker = (Path(__file__).resolve().parents[1]
              / "web" / "evidence-board" / "worker.js").read_text(
                  encoding="utf-8")
    assert "RivaL Evidence Board — Retired" in worker
    assert "<b>Baseline (unqualified)</b>" not in worker
    assert "a.baseline_comparator||a.incumbent" not in worker
