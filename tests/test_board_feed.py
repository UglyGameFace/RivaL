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


def _zigzag_ticks(opened: datetime, *, base: float = 100.45,
                  amp: float = 0.003):
    """A noisy path hovering at the strike: real volatility, no drift,
    so the fair value lands mid-range instead of saturating."""
    out = []
    stamp = opened - timedelta(seconds=3600)
    close = opened + timedelta(seconds=900)
    i = 0
    while stamp <= close:
        out.append((stamp, base * (1.0 + (amp if i % 2 == 0 else -amp))))
        stamp += timedelta(seconds=60)
        i += 1
    return out


def _retention_windows() -> list[dict]:
    """A long Polymarket history covering every retention class."""
    windows = []
    for k in range(24):
        opened = OPEN + timedelta(minutes=15 * k)
        if k % 2 == 0:  # drifting series against a low book: a call
            windows.append(_fv_window(
                "polymarket", opened, drift=0.004,
                settlement=k % 4 == 0))
        else:  # noisy series, book priced at fair: observation, no call
            window = _fv_window(
                "polymarket", opened, bid=0.78, ask=0.82,
                settlement=k % 4 == 1)
            window["index_ticks"] = _zigzag_ticks(opened)
            windows.append(window)
    gap = _fv_window("polymarket", OPEN + timedelta(minutes=15 * 24))
    gap["index_ticks"] = []  # excluded inside _observe (index_gap)
    windows.append(gap)
    windows.append(_fv_window("polymarket", OPEN + timedelta(minutes=375),
                              strike=None))
    windows.append(_fv_window("polymarket", OPEN + timedelta(minutes=390),
                              settlement=None))  # unsettled, long past
    windows.append(_fv_window(  # settled, before the registration epoch
        "polymarket", OPEN - timedelta(hours=3), drift=0.004))
    # Duplicates: a call window restruck (the join reads the LAST
    # copy), then a non-call window repeated verbatim.
    call_original = windows[0]
    restruck = dict(call_original)
    restruck["strike"] = call_original["strike"] + 5.0
    windows.append(restruck)
    windows.append(dict(windows[1]))
    # Open-call candidates and near-now unsettled windows.
    windows.append(_fv_window("polymarket", NOW - timedelta(hours=2),
                              settlement=None, drift=0.004))
    windows.append(_fv_window("polymarket", NOW - timedelta(minutes=30),
                              settlement=None, drift=0.004))
    windows.append(_fv_window("polymarket", NOW - timedelta(minutes=5),
                              settlement=None))  # checkpoint still ahead
    return windows


def test_late_window_fold_retains_only_feed_readable_windows():
    """The bounded fold's block is byte-identical to the frozen block
    builder's over the full window list, and the retained Calls-feed
    set holds only entries the feed's reader can reach."""
    import json

    windows = _retention_windows()
    expected = live_grading._late_window_block(
        None, NOW, windows=[dict(w) for w in windows])
    fold = board_feed._LateWindowFold(NOW)
    for window in windows:
        fold.add(window)
    actual = board_feed._late_window_block_stream(fold, NOW)
    assert actual == expected
    assert json.dumps(actual["recent_calls"], sort_keys=True) == \
        json.dumps(expected["recent_calls"], sort_keys=True)
    observations, exclusions = late_window_evaluation.collect_observations(
        [dict(w) for w in windows])
    assert fold.observations == observations
    assert fold.exclusions == exclusions
    # The fixture really exercises the classes (no silent degenerate).
    call_keys = {o["window_key"] for o in observations
                 if o["call_side"] is not None}
    non_call = [o for o in observations if o["call_side"] is None]
    assert len(call_keys) >= 3
    assert len(non_call) >= 3
    # Retention: every retained entry is a full open-candidate dict
    # or a stub for a call window (duplicates of one included).
    retained = fold.windows_for_calls
    assert 0 < len(retained) < len(windows) // 2
    for entry in retained:
        assert entry["settlement"] is None or \
            entry["contract_id"] in call_keys
    retained_ids = [e["contract_id"] for e in retained]
    # The restruck duplicate of the call window is retained after the
    # original, so the graded join still reads the last copy.
    assert retained_ids.count(windows[0]["contract_id"]) == 2
    # Classes the reader can never reach are gone entirely.
    dropped = {windows[24]["contract_id"], windows[25]["contract_id"],
               windows[26]["contract_id"], windows[27]["contract_id"],
               windows[-1]["contract_id"]}
    assert not dropped & set(retained_ids)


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


# ---------------------------------------------------------------------------
# Trigger challenger fold: the window-fit variants' per-scope records.
# ---------------------------------------------------------------------------

_OUTCOMES_DDL = """
CREATE TABLE rival_polymarket_ai_outcomes (
    slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
    direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
    observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
    receipt_json TEXT NOT NULL)
"""

_TRIGGER_INSERT = (
    "INSERT INTO rival_poly_trigger_calls (model,slug,condition_id,"
    "asset,horizon,resolution_source,window_start,opens_at,expires_at,"
    "issued_at,direction,entry_price,mid_price,up_ask,down_ask,"
    "market_baseline,displacement,reference_price,spot_price,"
    "evidence_sha256,evidence_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"
    "?,?,?,?,?,?,?,?,?)")


def _trigger_row(model, slug, asset, horizon, direction, entry, issued,
                 ):
    opened = issued - timedelta(seconds=60)
    return (model, slug, f"cond-{slug}", asset, horizon, "chainlink",
            int(opened.timestamp()), opened.isoformat(),
            (opened + timedelta(seconds=horizon * 60)).isoformat(),
            issued.isoformat(), direction, entry, entry, entry, 1 - entry,
            0.5, 0.001, 100.0, 100.1, "sha", "{}")


@pytest.fixture
def trigger_store(tmp_path):
    from parlay_bot.perpetuals import polymarket_trigger

    store = SQLiteHotStore(tmp_path / "board-feed-trigger.sqlite")
    base = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    rows = [
        _trigger_row("polymarket-desk-trigger-winfit5-v1", "w5-btc-win",
                     "BTC", 5, "UP", 0.60, base),
        _trigger_row("polymarket-desk-trigger-winfit5-v1", "w5-btc-loss",
                     "BTC", 5, "DOWN", 0.55,
                     base + timedelta(minutes=5)),
        _trigger_row("polymarket-desk-trigger-winfit5-v1", "w5-btc-open",
                     "BTC", 5, "UP", 0.50,
                     base + timedelta(minutes=10)),
        _trigger_row("polymarket-desk-trigger-winfit5-v1", "w5-eth-win",
                     "ETH", 5, "UP", 0.40,
                     base + timedelta(minutes=1)),
        _trigger_row("polymarket-desk-trigger-winfit60-v1", "w60-sol-loss",
                     "SOL", 60, "UP", 0.70, base),
        _trigger_row("polymarket-desk-trigger-v1", "base-btc-win",
                     "BTC", 5, "UP", 0.60, base),
    ]
    outcomes = [
        ("w5-btc-win", "UP"), ("w5-btc-loss", "UP"),
        ("w5-eth-win", "UP"), ("w60-sol-loss", "DOWN"),
        ("base-btc-win", "UP"),
    ]
    with store.connect() as conn:
        conn.execute(polymarket_trigger._CALLS_DDL)
        conn.execute(_OUTCOMES_DDL)
        for row in rows:
            conn.execute(_TRIGGER_INSERT, row)
        for slug, direction in outcomes:
            conn.execute(
                "INSERT INTO rival_polymarket_ai_outcomes VALUES"
                " (?,?,?,?,?,?,?)",
                (slug, f"cond-{slug}", direction,
                 base.isoformat(), base.isoformat(), "sha", "{}"))
    yield store
    store.close()


def _expected_net(asset, horizon, direction, entry, outcome, issued):
    from parlay_bot.perpetuals.polymarket_learning import (
        polymarket_fee,
        polymarket_scheduled_fee_rate,
    )

    rate = polymarket_scheduled_fee_rate(
        asset=asset, horizon=horizon, issued_at=issued)
    won = outcome == direction
    return (1.0 if won else 0.0) - entry - polymarket_fee(entry, rate)


def test_trigger_challenger_block_per_scope(trigger_store):
    base = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    block = board_feed._trigger_challenger_block(
        trigger_store, model="polymarket-desk-trigger-winfit5-v1",
        block_id="trigger_winfit5", title="t", horizon=5)
    assert block["id"] == "trigger_winfit5"
    assert block["kind"] == "trigger_challenger"
    assert block["status"] == "recorded"
    # The base variant's call never leaks into the winfit record.
    assert block["observations"] == 4
    assert block["calls"]["n"] == 3
    assert block["calls"]["win_rate"] == pytest.approx(2 / 3)
    btc = block["per_asset"]["BTC"]
    assert btc["calls"] == 3 and btc["n"] == 2 and btc["wins"] == 1
    net_btc = (
        _expected_net("BTC", 5, "UP", 0.60, "UP", base)
        + _expected_net("BTC", 5, "DOWN", 0.55, "UP",
                        base + timedelta(minutes=5)))
    # Published nets are rounded to 6dp (live_grading._round).
    assert btc["net_sum"] == pytest.approx(net_btc, abs=2e-6)
    assert btc["mean_net"] == pytest.approx(net_btc / 2, abs=2e-6)
    eth = block["per_asset"]["ETH"]
    assert eth["n"] == 1 and eth["wins"] == 1
    assert eth["net_sum"] == pytest.approx(
        _expected_net("ETH", 5, "UP", 0.40, "UP",
                      base + timedelta(minutes=1)), abs=2e-6)
    # Recent calls: newest first; the unsettled call stays open.
    recent = block["recent_calls"]
    assert [r["call_id"] for r in recent] == [
        "w5-btc-open", "w5-btc-loss", "w5-eth-win", "w5-btc-win"]
    assert recent[0]["status"] == "open"
    assert recent[0]["won"] is None and recent[0]["net_per_call"] is None
    assert recent[1]["status"] == "graded" and recent[1]["won"] is False
    assert recent[1]["net_per_call"] == pytest.approx(
        _expected_net("BTC", 5, "DOWN", 0.55, "UP",
                      base + timedelta(minutes=5)), abs=2e-6)


def test_trigger_blocks_cover_both_window_fit_variants(trigger_store):
    blocks = board_feed._trigger_blocks(trigger_store)
    assert [b["id"] for b in blocks] == [
        "trigger_winfit5", "trigger_winfit60"]
    winfit60 = blocks[1]
    assert winfit60["observations"] == 1
    assert winfit60["per_asset"]["SOL"]["n"] == 1
    assert winfit60["per_asset"]["SOL"]["wins"] == 0
    assert "BTC" not in winfit60["per_asset"]


def test_trigger_blocks_degrade_without_tables(tmp_path):
    store = SQLiteHotStore(tmp_path / "board-feed-empty.sqlite")
    try:
        blocks = board_feed._trigger_blocks(store)
    finally:
        store.close()
    assert [b["status"] for b in blocks] == [
        "read_unavailable", "read_unavailable"]
