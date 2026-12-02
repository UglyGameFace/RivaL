"""Polymarket US crypto price-targets lane wiring (slice 5 wiring,
2026-12-01).

The target modules (recorder / calls / outcomes / gate) shipped
unwired; this file pins the wiring contract: the config flags and
their defaults/bounds, and one targets collection-loop iteration
driving the paced per-series / per-asset captures -> issue -> settle
with fakes, including that a capture exception does not kill the
iteration (the lane steps still run) and that the issuance flag
gates issue/settle.
"""
import asyncio
from types import SimpleNamespace

import pytest

from parlay_bot.config import Settings
from parlay_bot.discord_app import bot as bot_module
from parlay_bot.discord_app.bot import RivalDiscordClient


@pytest.fixture(autouse=True)
def _no_env_proxy(monkeypatch):
    # The loop builds a real httpx.AsyncClient; ambient proxy env
    # (e.g. bracketed IPv6 NO_PROXY entries on some dev VMs) can make
    # httpx's trust-env parsing fail before any lane step runs. The
    # production container carries no such env.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    # The loop paces gateway-heavy captures at 0.35 s; the wiring
    # contract under test is step order/isolation, not the pause.
    monkeypatch.setattr(bot_module, "_PMUS_TARGETS_PACE_SECONDS", 0)


def test_config_flags():
    settings = Settings()
    assert settings.rival_pmus_targets_enabled is True
    assert settings.rival_pmus_targets_collection_seconds == 3600
    assert settings.rival_pmus_targets_issuance_enabled is True
    with pytest.raises(ValueError):
        Settings(rival_pmus_targets_collection_seconds=299)
    with pytest.raises(ValueError):
        Settings(rival_pmus_targets_collection_seconds=86401)


class _Recorder:
    def __init__(self, calls, *, fail=False):
        self._calls = calls
        self._fail = fail

    def initialize(self):
        self._calls.append("recorder_init")

    async def capture_series(self, client, spec, *, now):
        self._calls.append(f"capture_series:{spec.asset}")
        if self._fail:
            raise RuntimeError("gateway boom")
        return {"discovered": 1, "rows": 1, "skipped": 0}

    async def capture_surface_asset(self, client, asset, *, now,
                                    payload=None):
        self._calls.append(f"surface:{asset}")
        return {"asset": asset, "rows": 1, "skipped": 0}


class _Calls:
    def __init__(self, calls):
        self._calls = calls

    def initialize(self):
        self._calls.append("calls_init")

    async def issue(self, *, now):
        self._calls.append("issue")
        return {"issued": 1, "skipped": {}}


class _Settler:
    def __init__(self, calls):
        self._calls = calls

    def initialize(self):
        self._calls.append("settler_init")

    def due_count(self, now):
        self._calls.append("due_count")
        return 1

    async def settle(self, client, *, now):
        self._calls.append("settle")
        return {"due": 1, "resolved": 1, "graded": 1}


class _Gate:
    def __init__(self, calls):
        self._calls = calls

    def initialize(self):
        self._calls.append("gate_init")


def _bot(calls, *, capture_fail=False, issuance=True):
    bot = object.__new__(RivalDiscordClient)
    bot.settings = SimpleNamespace(
        rival_pmus_targets_issuance_enabled=issuance,
        rival_pmus_targets_collection_seconds=0,
    )
    bot.pmus_targets = _Recorder(calls, fail=capture_fail)
    bot.pmus_target_calls = _Calls(calls)
    bot.pmus_target_outcomes = _Settler(calls)
    bot.pmus_target_gate = _Gate(calls)

    async def _ready():
        return None

    checks = {"n": 0}

    def _is_closed():
        checks["n"] += 1
        return checks["n"] > 1

    bot.wait_until_ready = _ready
    bot.is_closed = _is_closed
    return bot


# SERIES_SPECS order: BTC, ETH, SOL, XRP hit series, then the BTC
# price-target series; ASSETS order: BTC, ETH, SOL, XRP.
_CAPTURES = [
    "capture_series:BTC", "capture_series:ETH", "capture_series:SOL",
    "capture_series:XRP", "capture_series:BTC",
    "surface:BTC", "surface:ETH", "surface:SOL", "surface:XRP",
]


def test_loop_iteration_invokes_capture_issue_settle():
    calls = []
    asyncio.run(_bot(calls)._pmus_targets_collection_loop())
    assert calls == [
        "recorder_init", "calls_init", "settler_init", "gate_init",
        *_CAPTURES, "issue", "due_count", "settle",
    ]


def test_loop_capture_failure_does_not_kill_iteration():
    calls = []
    asyncio.run(
        _bot(calls, capture_fail=True)._pmus_targets_collection_loop())
    assert "capture_series:BTC" in calls
    assert calls[-3:] == ["issue", "due_count", "settle"]


def test_loop_issuance_flag_gates_issue_and_settle():
    calls = []
    asyncio.run(
        _bot(calls, issuance=False)._pmus_targets_collection_loop())
    assert calls[-1] == "surface:XRP"
    assert "issue" not in calls
    assert "settle" not in calls
