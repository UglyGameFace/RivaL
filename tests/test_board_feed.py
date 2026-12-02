"""Board-feed reroute: the lean Worker reader must reproduce the
receipt process's board blocks exactly, with bounded memory.

The equivalence tests run the frozen evaluators' own folds over
synthetic windows and compare full report dicts against the streaming
transcriptions in board_feed -- any drift in exclusion order, float
summation order, or verdict assembly fails here before it can reach
the board. Loader tests compare window dicts against the materializing
loaders on a tiny SQLite store. A subprocess test replays the Worker's
dependency environment (no discord.py et al.) over the module.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from parlay_bot.perpetuals import (
    board_feed,
    convergence_evaluation,
    fair_value_evaluation,
    late_window_evaluation,
    live_grading,
)
from parlay_bot.storage.hot import SQLiteHotStore

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
OPEN = datetime(2026, 11, 27, 22, 45, tzinfo=UTC)  # post late-window epoch


def _ticks(opened: datetime, *, start: float = 100.0, drift: float = 0.002):
    """One print per minute from open-3600s to close, gently drifting."""
    out = []
    value = start
    stamp = opened - timedelta(seconds=3600)
    close = opened + timedelta(seconds=900)
    while stamp <= close:
        out.append((stamp, value))
        value *= 1.0 + drift
        stamp += timedelta(seconds=60)
    return out


def _snap(opened: datetime, offset: int, *, bid: float, ask: float,
          fee: float | None = 0.0) -> dict:
    return {
        "source_at": (opened + timedelta(seconds=offset)).isoformat(),
        "avg_bid": bid, "avg_ask": ask, "fee_rate": fee,
        "best_bid": bid, "best_ask": ask, "book_sha256": "x",
    }


def _fv_window(venue: str, opened: datetime, *, strike=100.5,
               settlement=1, drift=0.002, bid=0.40, ask=0.44,
               recording_days=10) -> dict:
    return {
        "venue": venue, "asset": "BTC",
        "contract_id": f"{venue}-c-{opened.isoformat()}",
        "window_open": opened,
        "window_close": opened + timedelta(seconds=900),
        "strike": strike, "settlement": settlement,
        "snapshots": [_snap(opened, 300, bid=bid, ask=ask),
                      _snap(opened, 600, bid=bid, ask=ask),
                      _snap(opened, 840, bid=bid, ask=ask)],
        "index_ticks": _ticks(opened, drift=drift),
        "recording_days": recording_days,
        "recording_first_full_start": opened - timedelta(days=2),
        "recording_last_tick": opened + timedelta(days=2),
    }


def _fv_windows() -> list[dict]:
    windows = []
    for venue in ("polymarket", "kalshi"):
        for k in range(3):
            opened = OPEN + timedelta(minutes=15 * k)
            windows.append(_fv_window(venue, opened, drift=0.002 + k * 0.001))
        # One excluded per class: no settlement, no strike, stale series.
        windows.append(_fv_window(venue, OPEN + timedelta(minutes=60),
                                  settlement=None))
        windows.append(_fv_window(venue, OPEN + timedelta(minutes=75),
                                  strike=None))
        stale = _fv_window(venue, OPEN + timedelta(minutes=90))
        stale["recording_last_tick"] = stale["window_open"] - timedelta(
            seconds=3600)
        windows.append(stale)
    return windows


def test_fair_value_stream_matches_frozen_evaluator():
    windows = _fv_windows()
    expected = fair_value_evaluation.evaluate_fair_value(windows, now=NOW)
    venues = {}
    for venue in fair_value_evaluation.VENUES:
        venues[venue] = board_feed._evaluate_venue_stream(
            iter([w for w in windows if w["venue"] == venue]), venue=venue)
    actual = board_feed._fair_value_report(venues, NOW)
    assert actual == expected


def test_late_window_stream_matches_block_builder():
    windows = [w for w in _fv_windows() if w["venue"] == "polymarket"]
    expected = live_grading._late_window_block(
        None, NOW, windows=[dict(w) for w in windows])
    fold = board_feed._LateWindowFold(NOW)
    for window in windows:
        fold.add(window)
    actual = board_feed._late_window_block_stream(fold, NOW)
    assert actual == expected
    # The streamed fold's observations are the frozen collector's own.
    observations, exclusions = late_window_evaluation.collect_observations(
        [dict(w) for w in windows])
    assert fold.observations == observations
    assert fold.exclusions == exclusions


def _conv_window(opened: datetime, *, pm_ask=0.40, kalshi_mid=0.50,
                 trigger=True) -> dict:
    if not trigger:
        kalshi_mid = pm_ask + 0.01
    return {
        "asset": "BTC", "window_open": opened,
        "pm_snapshots": [
            _snap(opened, 300, bid=pm_ask - 0.02, ask=pm_ask),
            _snap(opened, 600, bid=0.55, ask=0.57),
        ],
        "kalshi_snapshots": [
            _snap(opened, 300, bid=kalshi_mid - 0.01, ask=kalshi_mid + 0.01),
            _snap(opened, 600, bid=kalshi_mid - 0.01, ask=kalshi_mid + 0.01),
        ],
        "pm_reference": 100.0, "kalshi_reference": 100.05,
    }


def test_convergence_stream_matches_frozen_evaluator(monkeypatch):
    windows = [
        _conv_window(OPEN),
        _conv_window(OPEN + timedelta(minutes=15), trigger=False),
        _conv_window(OPEN + timedelta(minutes=30)),
    ]
    bad = _conv_window(OPEN + timedelta(minutes=45))
    bad["kalshi_reference"] = 103.0  # strike divergence exclusion
    windows.append(bad)
    expected = convergence_evaluation.evaluate_windows(
        [dict(w) for w in windows], now=NOW)
    monkeypatch.setattr(
        board_feed, "_stream_convergence_windows",
        lambda store: iter([dict(w) for w in windows]))
    actual = board_feed.evaluate_convergence_stream(None, NOW)
    assert actual == expected


# ---------------------------------------------------------------------------
# Loader equivalence on a tiny store.
# ---------------------------------------------------------------------------

_SNAPSHOTS_DDL = """
CREATE TABLE rival_convergence_book_snapshots (
    venue TEXT NOT NULL, asset TEXT NOT NULL, contract_id TEXT NOT NULL,
    window_open TEXT NOT NULL, window_close TEXT NOT NULL,
    source_at TEXT NOT NULL, received_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    avg_bid DOUBLE PRECISION, avg_ask DOUBLE PRECISION,
    fee_rate DOUBLE PRECISION, reference_level DOUBLE PRECISION,
    book_sha256 TEXT)
"""
_TICKS_DDL = """
CREATE TABLE rival_settlement_index_ticks (
    venue TEXT NOT NULL, asset TEXT NOT NULL,
    source_at TEXT NOT NULL, value DOUBLE PRECISION)
"""


@pytest.fixture
def tiny_store(tmp_path):
    store = SQLiteHotStore(tmp_path / "board-feed.sqlite")
    opened = OPEN
    close = opened + timedelta(seconds=900)
    with store.connect() as conn:
        conn.execute(_SNAPSHOTS_DDL)
        conn.execute(_TICKS_DDL)
        for offset in (300, 600, 840):
            conn.execute(
                "INSERT INTO rival_convergence_book_snapshots VALUES"
                " (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("polymarket", "BTC", "pm-1", opened.isoformat(),
                 close.isoformat(),
                 (opened + timedelta(seconds=offset)).isoformat(),
                 (opened + timedelta(seconds=offset)).isoformat(),
                 0.40, 0.44, 0.40, 0.44, 0.0, 100.5, "sha"))
        for stamp, value in _ticks(opened):
            conn.execute(
                "INSERT INTO rival_settlement_index_ticks VALUES (?,?,?,?)",
                ("polymarket", "BTC", stamp.isoformat(), value))
    yield store
    store.close()


def test_series_windows_match_materializing_loader(tiny_store):
    expected = fair_value_evaluation.load_windows(tiny_store)
    aux = board_feed._fv_aux_maps(tiny_store)
    recording = board_feed._recording_info(tiny_store)
    actual = list(board_feed._stream_series_windows(
        tiny_store, venue="polymarket", asset="BTC", aux=aux,
        recording_info=recording))
    assert len(actual) == len(expected) == 1
    assert actual[0] == expected[0]


def test_convergence_windows_match_materializing_loader(tiny_store):
    expected = convergence_evaluation.load_windows(tiny_store)
    actual = list(board_feed._stream_convergence_windows(tiny_store))
    assert len(actual) == len(expected) == 1
    assert actual[0] == expected[0]


# ---------------------------------------------------------------------------
# Feed cycle behaviour.
# ---------------------------------------------------------------------------

class _RecordingStreamer:
    def __init__(self):
        self.events = []
        self.flushed = 0

    def emit(self, event_type, **fields):
        self.events.append((event_type, fields))

    def flush_once(self):
        self.flushed += 1
        return True


def test_cycle_shadow_computes_digest_and_pushes_nothing(monkeypatch):
    monkeypatch.setattr(board_feed, "read_live_grading_lean",
                        lambda store, now: {
                            "schema": "rival-live-grading-v1",
                            "tests": [{"id": "convergence"}],
                            "completed_tests": [{"id": "fair_value_kalshi"}]})
    monkeypatch.setattr(board_feed, "read_contexts_lean",
                        lambda store, now: {"status": "recorded",
                                            "venues": []})
    monkeypatch.setattr(board_feed, "read_scopes_payload", list)
    streamer = _RecordingStreamer()
    feed = board_feed.BoardFeed(None, streamer=streamer, push=False)
    summary = feed.run_cycle(NOW)
    assert summary["pushed"] is False
    assert streamer.events == [] and streamer.flushed == 0
    assert summary["blocks"] == ["convergence", "fair_value_kalshi"]
    assert len(summary["digest"]) == 64


def test_cycle_push_emits_blocks_contexts_scopes(monkeypatch):
    monkeypatch.setattr(board_feed, "read_live_grading_lean",
                        lambda store, now: {
                            "tests": [{"id": "late_window"}],
                            "completed_tests": []})
    monkeypatch.setattr(board_feed, "read_contexts_lean",
                        lambda store, now: {
                            "status": "recorded",
                            "venues": [{"venue": "bitget", "rows_24h": 5,
                                        "contracts": 4,
                                        "latest_observed_at": "x"}]})
    monkeypatch.setattr(board_feed, "read_scopes_payload",
                        lambda: [{"asset": "BTC", "horizon": 5,
                                  "id": "BTC|5"}])
    streamer = _RecordingStreamer()
    feed = board_feed.BoardFeed(None, streamer=streamer, push=True)
    summary = feed.run_cycle(NOW)
    assert summary["pushed"] is True and streamer.flushed == 1
    kinds = [kind for kind, _ in streamer.events]
    assert kinds == ["live_grading", "contexts", "scopes"]
    contexts_block = streamer.events[1][1]["block"]
    assert contexts_block == {
        "status": "recorded",
        "venues": [{"venue": "bitget", "rows_24h": 5, "contracts": 4,
                    "latest_observed_at": "x"}]}


def test_env_flag_is_opt_in(monkeypatch):
    monkeypatch.delenv("RIVAL_BOARD_FEED_PUSH", raising=False)
    assert board_feed.env_flag("RIVAL_BOARD_FEED_PUSH") is False
    monkeypatch.setenv("RIVAL_BOARD_FEED_PUSH", "1")
    assert board_feed.env_flag("RIVAL_BOARD_FEED_PUSH") is True
    monkeypatch.setenv("RIVAL_BOARD_FEED_PUSH", "0")
    assert board_feed.env_flag("RIVAL_BOARD_FEED_PUSH") is False


def test_board_page_auto_refresh_matches_push_cadence():
    """An open board page must refresh its own data on a short poll
    (the reroute addition): the visibility-gated board refresh ticks
    every 30 s against the ~60 s Worker push cadence, same endpoints,
    no new route."""
    worker_js = (ROOT / "web" / "evidence-board" / "worker.js").read_text(
        encoding="utf-8")
    assert "window.setInterval(refreshBoardIfVisible,30000)" in worker_js
    assert "boardLastRefresh<25000" in worker_js


def test_worker_main_board_feed_flag_defaults_off():
    spec = importlib.util.spec_from_file_location(
        "rival_worker_main", ROOT / "services" / "rival-worker" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    os.environ.pop("RIVAL_BOARD_FEED_ENABLED", None)
    assert module.board_feed_enabled() is False
    os.environ["RIVAL_BOARD_FEED_ENABLED"] = "1"
    try:
        assert module.board_feed_enabled() is True
    finally:
        os.environ.pop("RIVAL_BOARD_FEED_ENABLED", None)


# ---------------------------------------------------------------------------
# Worker-environment isolation: the module must import and run a cycle
# with the bot-only packages refused, as in the promotion-path test.
# ---------------------------------------------------------------------------

_BOT_ONLY = (
    "discord", "websockets", "sentry_sdk", "duckdb", "numpy", "pandas",
    "sklearn", "lightgbm", "xgboost", "catboost",
)

_SCENARIO = r"""
import sys

BLOCKED = __BLOCKED__


class _Blocker:
    def find_module(self, name, path=None):
        if name.split(".")[0] in BLOCKED:
            return self
        return None

    def load_module(self, name):
        raise ImportError("blocked in worker environment: " + name)


sys.meta_path.insert(0, _Blocker())
for _name in list(sys.modules):
    if _name.split(".")[0] in BLOCKED:
        del sys.modules[_name]

from datetime import UTC, datetime

from parlay_bot.perpetuals import board_feed


class _DeadStore:
    database = None

    def connect(self):
        raise RuntimeError("no database in the smoke test")


feed = board_feed.BoardFeed(_DeadStore(), streamer=None, push=False)
summary = feed.run_cycle(datetime(2026, 12, 2, tzinfo=UTC))
assert summary["pushed"] is False
assert len(summary["digest"]) == 64
print("WORKER_ENV_SMOKE_OK", summary["blocks"])
""".replace("__BLOCKED__", repr(_BOT_ONLY))


def test_board_feed_runs_in_worker_environment():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    result = subprocess.run(
        [sys.executable, "-c", _SCENARIO],
        check=False, capture_output=True, text=True, env=env,
        timeout=300, cwd=str(ROOT))
    assert result.returncode == 0, result.stderr[-3000:]
    assert "WORKER_ENV_SMOKE_OK" in result.stdout
