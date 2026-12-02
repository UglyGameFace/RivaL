"""Polymarket US full-catalog recorder wiring (record-only lane,
2026-12-01).

Pins the wiring contract: the config flags and their defaults /
bounds, and one catalog collection-loop iteration driving the
recorder's capture with a fake, including that a capture exception
does not kill the loop (the next iteration still runs its sleep).
"""
import asyncio
from types import SimpleNamespace

import pytest

from parlay_bot.config import Settings
from parlay_bot.discord_app.bot import RivalDiscordClient


@pytest.fixture(autouse=True)
def _no_env_proxy(monkeypatch):
    # The loop builds a real httpx.AsyncClient; ambient proxy env
    # can make httpx's trust-env parsing fail before any step runs.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(var, raising=False)


def test_config_flags():
    settings = Settings()
    assert settings.rival_pmus_catalog_enabled is True
    assert settings.rival_pmus_catalog_collection_seconds == 3600
    with pytest.raises(ValueError):
        Settings(rival_pmus_catalog_collection_seconds=899)
    with pytest.raises(ValueError):
        Settings(rival_pmus_catalog_collection_seconds=86401)


class _Recorder:
    def __init__(self, calls, *, fail=False):
        self._calls = calls
        self._fail = fail

    def initialize(self):
        self._calls.append("catalog_init")

    async def capture(self, client, *, now):
        self._calls.append("capture")
        if self._fail:
            raise RuntimeError("gateway boom")
        return {"seen": 10, "snapshots": 4}


def _bot(calls, *, capture_fail=False):
    bot = object.__new__(RivalDiscordClient)
    bot.settings = SimpleNamespace(
        rival_pmus_catalog_collection_seconds=0,
    )
    bot.pmus_catalog = _Recorder(calls, fail=capture_fail)

    async def _ready():
        return None

    checks = {"n": 0}

    def _is_closed():
        checks["n"] += 1
        return checks["n"] > 1

    bot.wait_until_ready = _ready
    bot.is_closed = _is_closed
    return bot


def test_loop_iteration_invokes_capture():
    calls = []
    asyncio.run(_bot(calls)._pmus_catalog_collection_loop())
    assert calls == ["catalog_init", "capture"]


def test_loop_capture_failure_does_not_kill_loop():
    calls = []
    asyncio.run(
        _bot(calls, capture_fail=True)._pmus_catalog_collection_loop())
    assert calls == ["catalog_init", "capture"]
