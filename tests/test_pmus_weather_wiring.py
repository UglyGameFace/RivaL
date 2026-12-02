"""Polymarket US weather lane wiring (slice 4 wiring, 2026-12-01).

The weather modules (recorder / calls / outcomes / gate) shipped
unwired; this file pins the wiring contract: the config flags and
their defaults/bounds, and one weather collection-loop iteration
driving capture -> issue -> settle with fakes, including that a
capture exception does not kill the iteration (the lane steps still
run) and that the issuance flag gates issue/settle.
"""
import asyncio
from types import SimpleNamespace

import pytest

from parlay_bot.config import Settings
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


def test_config_flags():
    settings = Settings()
    assert settings.rival_pmus_weather_enabled is True
    assert settings.rival_pmus_weather_collection_seconds == 300
    assert settings.rival_pmus_weather_issuance_enabled is True
    with pytest.raises(ValueError):
        Settings(rival_pmus_weather_collection_seconds=59)
    with pytest.raises(ValueError):
        Settings(rival_pmus_weather_collection_seconds=3601)


class _Recorder:
    def __init__(self, calls, *, fail=False):
        self._calls = calls
        self._fail = fail

    def initialize(self):
        self._calls.append("recorder_init")

    async def capture(self, client, *, now):
        self._calls.append("capture")
        if self._fail:
            raise RuntimeError("gateway boom")
        return {"high": {"snapshots": 1}}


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
        rival_pmus_weather_issuance_enabled=issuance,
        rival_pmus_weather_collection_seconds=0,
    )
    bot.pmus_weather = _Recorder(calls, fail=capture_fail)
    bot.pmus_weather_calls = _Calls(calls)
    bot.pmus_weather_outcomes = _Settler(calls)
    bot.pmus_weather_gate = _Gate(calls)

    async def _ready():
        return None

    checks = {"n": 0}

    def _is_closed():
        checks["n"] += 1
        return checks["n"] > 1

    bot.wait_until_ready = _ready
    bot.is_closed = _is_closed
    return bot


def test_loop_iteration_invokes_capture_issue_settle():
    calls = []
    asyncio.run(_bot(calls)._pmus_weather_collection_loop())
    assert calls == [
        "recorder_init", "calls_init", "settler_init", "gate_init",
        "capture", "issue", "due_count", "settle",
    ]


def test_loop_capture_failure_does_not_kill_iteration():
    calls = []
    asyncio.run(
        _bot(calls, capture_fail=True)._pmus_weather_collection_loop())
    assert "capture" in calls
    assert calls[-3:] == ["issue", "due_count", "settle"]


def test_loop_issuance_flag_gates_issue_and_settle():
    calls = []
    asyncio.run(
        _bot(calls, issuance=False)._pmus_weather_collection_loop())
    assert calls[-1] == "capture"
    assert "issue" not in calls
    assert "settle" not in calls
