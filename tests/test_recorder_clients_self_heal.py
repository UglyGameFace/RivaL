"""Recorder loops: every loop-lifetime client rides a self-healing
transport.

Repro for class 5 of the 2026-12-20 client-wedge audit: seven
recorder loops in the bot each build one httpx client for the
loop's whole lifetime, so a wedged connection pool starves that
record silently until a restart (the convergence recorder's rate
halving traced to exactly this shape on its Polymarket leg). The
fix puts each construction on parlay_bot.http_heal's transport —
the PR #1071 rebuild-after-3-timeouts pattern at the transport
layer — leaving the client object, timeouts and capture behaviour
untouched. The transport's behaviour is proven in
tests/test_http_heal.py; this test guards the wiring.
"""
from __future__ import annotations

import inspect

from parlay_bot.discord_app.bot import RivalDiscordClient

RECORDER_LOOPS = (
    "_n1_collection_loop",
    "_stock_collection_loop",
    "_pmus_collection_loop",
    "_pmus_weather_collection_loop",
    "_pmus_targets_collection_loop",
    "_pmus_catalog_collection_loop",
    "_convergence_quote_loop",
)


def test_every_recorder_loop_uses_a_healing_transport():
    for name in RECORDER_LOOPS:
        source = inspect.getsource(getattr(RivalDiscordClient, name))
        assert "healing_transport(" in source, name
        assert "httpx.AsyncClient(" in source, name
