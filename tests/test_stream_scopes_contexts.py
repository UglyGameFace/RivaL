"""WS1 C3: the scopes and contexts stream emit sites.

Before this wiring the streamer's ``scopes``/``contexts`` event types
had collector + BoardLiveDO support but no in-bot emit site, so
``/live-state`` served ``scopes: []`` and ``contexts: null`` forever.
The two receipt readers that compute this state are its emit owners,
mirroring the live-grading one-shot pattern: env-gated, flush before
exit, and a stream failure never touches the printed report.
"""
from __future__ import annotations

import json
from pathlib import Path

from parlay_bot.perpetuals import (
    evidence_score_receipt,
    learning_health_receipt,
    live_stream,
)
from parlay_bot.perpetuals.live_stream import LiveStreamer, sign_body

SECRET = "ws1-scopes-contexts-secret-32-chars!"


class Capture:
    def __init__(self):
        self.batches: list[dict] = []

    def __call__(self, url, body, signature):
        assert sign_body(SECRET, body) == signature
        self.batches.append(json.loads(body))
        return {"applied": 1, "need_resync": False}


def _events(capture: Capture) -> list[dict]:
    return [event for batch in capture.batches for event in batch["events"]]


def _install_streamer(monkeypatch, tmp_path: Path) -> Capture:
    capture = Capture()
    streamer = LiveStreamer(
        transport=capture, secret=SECRET, epoch="ws1-epoch",
        coalesce_seconds=0.05, heartbeat_seconds=60.0)
    monkeypatch.setattr(
        live_stream, "build_from_env", lambda **kwargs: streamer)
    return capture


def _scope(asset: str, horizon: int) -> dict:
    return {
        "asset": asset, "horizon": horizon, "paired_outcomes": 42,
        "model_brier": 0.24, "baseline_brier": 0.25, "market_gain": None,
        "champion_family": None, "champion_promoted_at": None,
        "champion_market_gain": None, "sample_bounded": True,
        "after_cost_qualified": False,
        "model_version": "prospective-logistic-persistent-v3",
        "sampling_policy": "per-asset-horizon-close-v3",
    }


def test_scopes_emit_attaches_stable_id_without_mutating_report(
        monkeypatch, tmp_path):
    capture = _install_streamer(monkeypatch, tmp_path)
    report = {"status": "observed",
              "scopes": [_scope("BTC", 5), _scope("ETH", 15)]}
    evidence_score_receipt._stream_scopes(report)
    emitted = [e for e in _events(capture) if e["type"] == "scopes"]
    assert [e["scope"]["id"] for e in emitted] == ["BTC|5", "ETH|15"]
    assert emitted[0]["scope"]["paired_outcomes"] == 42
    # The printed report's scope shape is unchanged: no id leaks into it.
    assert all("id" not in scope for scope in report["scopes"])


def test_scopes_emit_skips_malformed_scopes(monkeypatch, tmp_path):
    capture = _install_streamer(monkeypatch, tmp_path)
    report = {"status": "partial", "scopes": [
        _scope("SOL", 60), {"asset": "XRP"}, "not-a-dict", None]}
    evidence_score_receipt._stream_scopes(report)
    emitted = [e for e in _events(capture) if e["type"] == "scopes"]
    assert [e["scope"]["id"] for e in emitted] == ["SOL|60"]


def test_scopes_emit_is_dark_without_streamer(monkeypatch):
    monkeypatch.setattr(
        live_stream, "build_from_env", lambda **kwargs: None)
    # Must not raise: the printed report is the product.
    evidence_score_receipt._stream_scopes(
        {"status": "observed", "scopes": [_scope("BTC", 5)]})


def test_contexts_emit_uses_the_published_summary_shape(
        monkeypatch, tmp_path):
    capture = _install_streamer(monkeypatch, tmp_path)
    venues = [{
        "venue": f"venue{i}", "rows_24h": 100 + i, "contracts": 4,
        "latest_observed_at": "2026-12-02T03:00:00+00:00",
        "internal_note": "must not ride along",
    } for i in range(13)]
    report = {"live_grading": {"tests": [], "completed_tests": []},
              "perp_contexts": {"status": "recorded", "venues": venues}}
    learning_health_receipt._stream_live_grading(report)
    emitted = [e for e in _events(capture) if e["type"] == "contexts"]
    assert len(emitted) == 1
    block = emitted[0]["block"]
    assert block["status"] == "recorded"
    assert len(block["venues"]) == 12, "venues are capped like the receipt"
    assert block["venues"][0] == {
        "venue": "venue0", "rows_24h": 100, "contracts": 4,
        "latest_observed_at": "2026-12-02T03:00:00+00:00"}


def test_contexts_emit_unknown_status_fails_closed(monkeypatch, tmp_path):
    capture = _install_streamer(monkeypatch, tmp_path)
    report = {"live_grading": {"tests": [], "completed_tests": []},
              "perp_contexts": {"status": "surprise", "venues": []}}
    learning_health_receipt._stream_live_grading(report)
    emitted = [e for e in _events(capture) if e["type"] == "contexts"]
    assert len(emitted) == 1
    assert emitted[0]["block"]["status"] == "read_unavailable"


def test_contexts_absent_section_emits_nothing(monkeypatch, tmp_path):
    capture = _install_streamer(monkeypatch, tmp_path)
    report = {"live_grading": {"tests": [], "completed_tests": []}}
    learning_health_receipt._stream_live_grading(report)
    assert [e for e in _events(capture) if e["type"] == "contexts"] == []
