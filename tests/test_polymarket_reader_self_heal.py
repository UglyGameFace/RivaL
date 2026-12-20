"""Reader self-heal: a wedged shared HTTP client must be rebuilt.

Repro for the 2026-12-20 scan-91 root cause: the live
PolymarketReader's single lazily-created httpx client degraded to
100% request_timeout failures (every asset, every horizon) and the
reader kept it forever -- every Polymarket consumer (convergence
collector, trigger scope supervision, fire-moment capture) went dark
until a process restart, repeatedly (Dec 13, 14, 15, 17, 18, 20).
A fresh reader in the same container answered in ~0.1s throughout.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx

from parlay_bot.discord_app import polymarket_watch


def run(coroutine):
    return asyncio.run(coroutine)


def _patch_client_factory(monkeypatch):
    # Real construction with a mock transport; trust_env=False keeps
    # the local proxy env out of the client (production has none).
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(404)),
            timeout=kwargs.get("timeout"), trust_env=False)

    monkeypatch.setattr(polymarket_watch.httpx, "AsyncClient", factory)


def _opened(now, horizon=5):
    period = horizon * 60
    return datetime.fromtimestamp(
        int(now.timestamp()) // period * period, tz=UTC)


def _notice(now):
    start = _opened(now)
    return polymarket_watch.PolymarketNotice(
        asset="BTC", horizon=5, issued=start,
        expires=start + timedelta(minutes=5),
        slug=polymarket_watch.market_slug("BTC", 5, now),
        up_ask=0.56, down_ask=0.48, quote_at=now,
    )


def _reader_with_lookup(monkeypatch, outcomes):
    reader = polymarket_watch.PolymarketReader()
    calls = {"n": 0}

    async def fake_lookup(**kwargs):
        outcome = outcomes[min(calls["n"], len(outcomes) - 1)]
        calls["n"] += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(reader, "_lookup", fake_lookup)
    return reader


def test_client_rebuilt_after_repeated_timeouts(monkeypatch):
    async def main():
        _patch_client_factory(monkeypatch)
        reader = _reader_with_lookup(
            monkeypatch, [TimeoutError("wedged client")])
        now = datetime.now(UTC)
        first = reader._http()
        for _ in range(3):
            assert await reader.market(
                "BTC", 5, now=now, opened=_opened(now)) is None
        assert reader._http() is not first

    run(main())


def test_success_resets_the_timeout_streak(monkeypatch):
    async def main():
        _patch_client_factory(monkeypatch)
        now = datetime.now(UTC)
        reader = _reader_with_lookup(monkeypatch, [
            TimeoutError("t1"), TimeoutError("t2"), _notice(now),
            TimeoutError("t3"), TimeoutError("t4"),
        ])
        first = reader._http()
        for _ in range(5):
            await reader.market("BTC", 5, now=now, opened=_opened(now))
        # Never three timeouts in a row: no rebuild.
        assert reader._http() is first

    run(main())


def test_non_timeout_failures_never_rebuild(monkeypatch):
    async def main():
        _patch_client_factory(monkeypatch)
        reader = _reader_with_lookup(
            monkeypatch, [ValueError("bad metadata")])
        now = datetime.now(UTC)
        first = reader._http()
        for _ in range(5):
            assert await reader.market(
                "BTC", 5, now=now, opened=_opened(now)) is None
        assert reader._http() is first

    run(main())
