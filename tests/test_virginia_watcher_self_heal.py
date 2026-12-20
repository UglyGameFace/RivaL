"""Virginia watcher: its single shared client rides a self-healing
transport.

Repro for class 3 of the 2026-12-20 client-wedge audit: the watcher
builds one httpx client in _amain and shares it across every scope
loop for Gamma, Coinbase and CLOB reads; a wedged pool would fail
all of them silently (failures log at INFO there) until a restart.
The fix puts the construction on parlay_bot.http_heal's transport —
the PR #1071 rebuild-after-3-timeouts pattern — leaving timeouts
and read behaviour untouched. The transport's behaviour is proven
in tests/test_http_heal.py; this test guards the wiring.
"""
from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "virginia_watcher_main",
    Path(__file__).resolve().parents[1]
    / "services" / "virginia-watcher" / "watcher_main.py")
watcher_main = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(watcher_main)


def test_watcher_client_uses_a_healing_transport():
    source = inspect.getsource(watcher_main._amain)
    assert "healing_transport(" in source
    assert "httpx.AsyncClient(" in source
