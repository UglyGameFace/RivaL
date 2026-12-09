"""Integration contracts: independent live books and strictly paired forward P&L."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.live_quotes import BookQuote, PerpReferenceBook, PublicBestQuoteClient
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.stream_quotes import StreamingBookHub, parse_stream_message
from parlay_bot.perpetuals.stream_shadow import StreamShadowLedger
from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore


def hyper(at, *, bid=100, ask=100.1, asset="BTC"):
    return PerpReferenceBook(
        asset, "hyperliquid", bid, ask, 100.0, 100.0, at, at,
    )


def binance(at, *, bid=100, ask=100.1, asset="BTC"):
    return BookQuote(
        asset, "binance_usdm", asset + "USDT", bid, 100, ask, 100, at, at,
    )


def wire_hyper(at, *, coin="BTC", bid="100", ask="100.1"):
    return json.dumps({
        "channel": "l2Book",
        "data": {
            "coin": coin, "time": int(at.timestamp() * 1000),
            "levels": [
                [{"px": bid, "sz": "100", "n": 1}],
                [{"px": ask, "sz": "100", "n": 1}],
            ],
        },
    })


def wire_binance(at, *, symbol="BTCUSDT", bid="100", ask="100.1", st=1):
    return json.dumps({
        "stream": f"{symbol.lower()}@bookTicker",
        "data": {
            "e": "bookTicker", "E": int(at.timestamp() * 1000),
            "s": symbol, "st": st,
            "b": bid, "B": "100", "a": ask, "A": "100",
        },
    })


def forecast(store, at, *, venue="hyperliquid", horizon=5, probability=.7):
    identity = {
        "hyperliquid": ("BTC", "USDC"),
        "binance": ("BTCUSDT", "USDT"),
    }
    contract, quote = identity[venue]
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit
               (venue,contract,quote,asset,horizon_minutes,model_version,
                reference_opened_at,reference_close,issued_at,
                target_opened_at,probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                venue, contract, quote, "BTC", horizon, MODEL,
                (at - timedelta(minutes=5)).isoformat(), 100.0, at.isoformat(),
                (at + timedelta(minutes=horizon - 5)).isoformat(),
                probability, 0.5, 90,
            ),
        )


def test_order_book_wire_frames_validate_source_clock_and_market_identity():
    now = datetime.now(UTC).replace(microsecond=0)
    assert parse_stream_message(
        "hyperliquid", wire_hyper(now), received_at=now,
    ).venue == "hyperliquid"
    assert parse_stream_message(
        "binance", wire_binance(now), received_at=now,
    ).venue == "binance_usdm"
    assert parse_stream_message(
        "binance", wire_binance(now, st=2), received_at=now,
    ) is None
    assert parse_stream_message(
        "hyperliquid",
        json.dumps({"channel": "subscriptionResponse", "data": {}}),
        received_at=now,
    ) is None
    assert parse_stream_message(
        "binance", wire_binance(now, symbol="DOGEUSDT"), received_at=now,
    ) is None
    from parlay_bot.perpetuals.live_quotes import QuoteUnavailable

    with pytest.raises(QuoteUnavailable):
        parse_stream_message(
            "binance", wire_binance(now - timedelta(minutes=2)), received_at=now,
        )
    with pytest.raises(QuoteUnavailable):
        parse_stream_message(
            "hyperliquid", wire_hyper(now, bid="120", ask="100"),
            received_at=now,
        )
    with pytest.raises(QuoteUnavailable):
        parse_stream_message("hyperliquid", "not json", received_at=now)
    with pytest.raises(QuoteUnavailable):
        parse_stream_message("binance", b"binary", received_at=now)


@pytest.mark.asyncio
async def test_binance_2026_public_bookticker_route_accepts_only_usdm(monkeypatch):
    """The deployed socket must use Binance's public, not market, stream."""
    from parlay_bot.perpetuals import stream_quotes

    assets = ("BTC", "SOL")
    expected = ("wss://fstream.binance.com/public/stream?streams="
                "btcusdt@bookTicker/solusdt@bookTicker")
    assert stream_quotes.binance_book_stream_url(assets) == expected
    assert stream_quotes.BINANCE_WS == stream_quotes.binance_book_stream_url(
        tuple(stream_quotes.ASSETS)
    )

    urls = []
    processed = asyncio.Event()

    class Socket:
        received = 0

        async def recv(self):
            self.received += 1
            if self.received == 1:
                return wire_binance(datetime.now(UTC), st=2)  # CM is never accepted
            if self.received == 2:
                return wire_binance(datetime.now(UTC), st=1)  # real USD-M payload
            processed.set()
            await asyncio.Future()

        async def send(self, _message):
            raise AssertionError("URL subscription needs no extra SUBSCRIBE")

    class Connection:
        async def __aenter__(self):
            return Socket()

        async def __aexit__(self, *_args):
            return False

    def connect(url, **kwargs):
        urls.append(url)
        assert kwargs["max_queue"] == 32
        return Connection()

    monkeypatch.setattr(stream_quotes.websockets, "connect", connect)
    hub = StreamingBookHub(assets=assets)
    task = asyncio.create_task(hub._run("binance"))
    try:
        await asyncio.wait_for(processed.wait(), timeout=2)
        assert urls == [expected]
        assert hub.health()["binance"]["updates"] == 1
        assert hub.snapshot("binance", "BTC") is not None
        assert hub.snapshot("binance", "SOL") is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    assert not hub.health()["binance"]["connected"]


def test_health_reports_updates_per_minute_and_uptime():
    # The raw "updates" count restarts at 0 on every boot, so minutes after
    # a restart it reads small for a slow-pushing venue and huge for a fast
    # one; the per-minute rate is the comparable number.
    start = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
    hub = StreamingBookHub(assets=("BTC",))
    hub._started_at = start
    hub._accepted["hyperliquid"] = 120
    health = hub.health(now=start + timedelta(minutes=10))
    assert health["hyperliquid"]["updates"] == 120
    assert health["hyperliquid"]["updates_per_minute"] == pytest.approx(12.0)
    assert health["hyperliquid"]["uptime_s"] == pytest.approx(600.0)
    # Zero updates at the same uptime reports a zero rate, not a division error.
    hub._accepted["hyperliquid"] = 0
    assert hub.health(
        now=start + timedelta(minutes=10),
    )["hyperliquid"]["updates_per_minute"] == 0.0
    # Zero uptime reports a zero rate.
    hub._accepted["hyperliquid"] = 120
    assert hub.health(now=start)["hyperliquid"]["updates_per_minute"] == 0.0


def test_ram_cache_does_not_resurrect_old_tick_or_replayed_book():
    now = datetime.now(UTC).replace(microsecond=0)
    hub = StreamingBookHub(assets=("BTC",))
    assert hub.accept("hyperliquid", wire_hyper(now), received_at=now)
    assert not hub.accept("hyperliquid", wire_hyper(now), received_at=now)
    assert hub.snapshot("hyperliquid", "BTC", now=now) is not None
    assert hub.snapshot(
        "hyperliquid", "BTC", now=now + timedelta(seconds=11),
    ) is None
    assert not hub.accept(
        "binance", wire_binance(now + timedelta(minutes=1)), received_at=now,
    )
    assert hub.health(now=now)["hyperliquid"]["fresh_assets"] == ("BTC",)
    assert hub.health(now=now + timedelta(seconds=11))["hyperliquid"]["fresh_assets"] == ()


@pytest.mark.asyncio
async def test_existing_live_quote_client_prefers_stream_without_rest_requests():
    now = datetime.now(UTC).replace(microsecond=0)
    hub = StreamingBookHub(assets=("BTC",))
    assert hub.accept("binance", wire_binance(now), received_at=now)
    assert hub.accept("hyperliquid", wire_hyper(now), received_at=now)
    import httpx

    def forbidden(_request):
        raise AssertionError("fresh streams must not trigger REST calls")

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(forbidden), base_url="https://fapi.binance.com",
    )
    reference = httpx.AsyncClient(
        transport=httpx.MockTransport(forbidden),
        base_url="https://api.hyperliquid.xyz",
    )
    quotes = PublicBestQuoteClient(client=client, reference_client=reference)
    quotes.stream_hub = hub
    try:
        assert (await quotes.get("BTC")).venue == "binance_usdm"
        assert (await quotes.get_reference("BTC")).venue == "hyperliquid"
    finally:
        await quotes.aclose()
        await client.aclose()
        await reference.aclose()


def test_strict_prospective_venue_matching_and_realized_after_cost_losses(tmp_path):
    store = SQLiteHotStore(tmp_path / "shadow.sqlite")
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    proof = StreamShadowLedger(store)
    issued = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=6)
    entry = issued + timedelta(seconds=20)
    exit_at = issued + timedelta(minutes=5, seconds=20)
    try:
        forecast(store, issued, venue="hyperliquid", probability=.75)
        assert proof.observe(binance(entry), now=entry)["opened"] == 0
        assert proof.observe(hyper(entry), now=entry)["opened"] == 1
        assert proof.observe(hyper(entry), now=entry)["opened"] == 0
        assert proof.observe(binance(exit_at), now=exit_at)["closed"] == 0
        observed = proof.observe(
            hyper(exit_at, bid=99.0, ask=99.1), now=exit_at,
        )
        assert observed["closed"] == 1
        report = proof.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )
        assert report["eligible_windows"] == 1
        assert report["entries"] == 1 and report["closed"] == 1
        assert report["coverage"] == 1
        assert report["costs"]["conservative"]["mean_net_bps"] < 0
        assert report["status"] == "NOT_PROVEN"
        assert not report["real_fills_verified"]
        restarted = StreamShadowLedger(SQLiteHotStore(tmp_path / "shadow.sqlite"))
        assert restarted.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )["closed"] == 1
    finally:
        store.close()


def test_short_costs_and_missed_exits_are_not_backfilled(tmp_path):
    store = SQLiteHotStore(tmp_path / "short.sqlite")
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    proof = StreamShadowLedger(store)
    issued = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    entry = issued + timedelta(seconds=15)
    try:
        forecast(store, issued, venue="binance", probability=.2)
        assert proof.observe(binance(entry), now=entry)["opened"] == 1
        assert proof.observe(
            hyper(issued + timedelta(minutes=5, seconds=10)),
            now=issued + timedelta(minutes=5, seconds=10),
        )["closed"] == 0
        assert proof.expire(now=issued + timedelta(minutes=7)) == 1
        assert proof.observe(
            binance(issued + timedelta(minutes=8), bid=50, ask=50.1),
            now=issued + timedelta(minutes=8),
        )["closed"] == 0
        report = proof.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )
        assert report["closed"] == 0
        assert report["missed_exits"] == 1
        assert report["coverage"] == 0
    finally:
        store.close()


def test_paired_short_has_correct_entry_proceeds_denominator(tmp_path):
    store = SQLiteHotStore(tmp_path / "shortpaired.sqlite")
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    proof = StreamShadowLedger(store)
    issued = datetime.now(UTC) - timedelta(minutes=6)
    try:
        forecast(store, issued, venue="binance", probability=.2)
        entry = issued + timedelta(seconds=12)
        exit_at = issued + timedelta(minutes=5, seconds=12)
        proof.observe(binance(entry, bid=100, ask=100.2), now=entry)
        assert proof.observe(
            binance(exit_at, bid=99, ask=99.1), now=exit_at,
        )["closed"] == 1
        out = proof.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )
        assert out["costs"]["conservative"]["mean_net_bps"] == pytest.approx(
            90 - 14,
        )
    finally:
        store.close()


def test_postgres_restart_and_idempotent_same_venue_forward_proof():
    dsn = os.getenv("RIVAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("No PostgreSQL 16 integration service")
    store = PostgresHotStore(dsn)
    market = PerpetualMarketStore(store)
    ForwardAccuracyMonitor(market).initialize()
    proof = StreamShadowLedger(store)
    issued = datetime.now(UTC) - timedelta(minutes=6)
    try:
        forecast(store, issued, venue="hyperliquid", probability=.74)
        entry = issued + timedelta(seconds=10)
        closed_at = issued + timedelta(minutes=5, seconds=10)
        assert proof.observe(hyper(entry), now=entry)["opened"] == 1
        other = StreamShadowLedger(PostgresHotStore(dsn))
        assert other.observe(hyper(entry), now=entry)["opened"] == 0
        assert other.observe(
            hyper(closed_at, bid=101, ask=101.1), now=closed_at,
        )["closed"] == 1
        assert other.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )["closed"] >= 1
    finally:
        with store.connect() as conn:
            conn.execute(
                "DELETE FROM rival_stream_shadow WHERE asset='BTC' "
                "AND venue='hyperliquid' AND target_close_at=?",
                ((issued + timedelta(minutes=5)).isoformat(),),
            )
            conn.execute(
                "DELETE FROM perp_forward_audit WHERE venue='hyperliquid' "
                "AND contract='BTC' AND reference_opened_at=?",
                ((issued - timedelta(minutes=5)).isoformat(),),
            )
        store.close()


@pytest.mark.asyncio
async def test_hub_shutdown_is_cancellation_safe(monkeypatch):
    started = asyncio.Event()

    async def stalled(_venue):
        started.set()
        await asyncio.Future()

    hub = StreamingBookHub(assets=("BTC",))
    monkeypatch.setattr(hub, "_run", stalled)
    hub.start()
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.wait_for(hub.aclose(), timeout=1)
    assert hub._tasks == []


@pytest.mark.asyncio
async def test_websocket_subscription_reconnect_and_stop_without_network(monkeypatch):
    from parlay_bot.perpetuals import stream_quotes

    sessions = []

    class FakeSocket:
        def __init__(self):
            self.sent = []
            self.number = len(sessions) + 1
            sessions.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, raw):
            self.sent.append(json.loads(raw))

        async def recv(self):
            if not getattr(self, 'delivered', False):
                self.delivered = True
                return wire_hyper(datetime.now(UTC))
            if self.number > 1:
                await asyncio.Future()  # hold the restored WS until shutdown
            raise stream_quotes.websockets.exceptions.ConnectionClosedOK(None, None)

    def fake_connect(url, **kwargs):
        assert url == stream_quotes.HYPERLIQUID_WS
        assert kwargs["max_queue"] <= 32
        assert kwargs["open_timeout"] <= 10
        return FakeSocket()

    monkeypatch.setattr(stream_quotes.websockets, "connect", fake_connect)
    monkeypatch.setattr(stream_quotes.random, "uniform", lambda _a, _b: 0)
    hub = StreamingBookHub(assets=("BTC", "ETH"))
    task = asyncio.create_task(hub._run("hyperliquid"))
    try:
        async def until_reconnected():
            while len(sessions) < 2:
                await asyncio.sleep(.02)
        await asyncio.wait_for(until_reconnected(), timeout=4)
        assert hub.health()["hyperliquid"]["reconnects"] >= 1
        assert {item["subscription"]["coin"] for item in sessions[0].sent} == {
            "BTC", "ETH",
        }
        assert hub.snapshot("hyperliquid", "BTC") is not None
    finally:
        task.cancel()
        try:
            # Bound the shutdown wait: a hub task that ignores its cancel
            # must fail this test fast with its stack, never hang the whole
            # suite until the CI ceiling kills it.
            result = await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=10)
        except TimeoutError:
            stack = "\n".join(
                f"{frame.f_code.co_filename}:{frame.f_lineno} "
                f"{frame.f_code.co_name}"
                for frame in (task.get_stack() or []))
            pytest.fail(
                "hub task did not stop after cancel; stack:\n" + stack)
        assert isinstance(result[0], asyncio.CancelledError)
        assert not hub.health()["hyperliquid"]["connected"]



def test_proof_funnel_identifies_weak_model_instead_of_no_exchange_data(tmp_path):
    store = SQLiteHotStore(tmp_path / "weak-funnel.sqlite")
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    issued = datetime.now(UTC) - timedelta(minutes=6)
    try:
        forecast(store, issued, venue="hyperliquid", probability=.514)
        proof = StreamShadowLedger(store).report(
            asset="BTC", horizon_minutes=5,
            now=issued + timedelta(minutes=9),
        )
        assert proof["issued_windows"] == 1
        assert proof["weak_windows"] == 1
        assert proof["eligible_windows"] == 0
        assert proof["entries"] == 0
        assert not proof["readiness"]["forward_windows"]
        assert not proof["qualified_shadow"]
    finally:
        store.close()


def test_two_exchanges_same_target_are_not_two_independent_trials(tmp_path):
    store = SQLiteHotStore(tmp_path / "correlated.sqlite")
    ForwardAccuracyMonitor(PerpetualMarketStore(store)).initialize()
    issued = datetime.now(UTC) - timedelta(minutes=6)
    book_time = issued + timedelta(seconds=20)
    close_time = issued + timedelta(minutes=5, seconds=20)
    ledger = StreamShadowLedger(store)
    try:
        for venue in ("hyperliquid", "binance"):
            forecast(store, issued, venue=venue, probability=.70)
        assert ledger.observe(hyper(book_time), now=book_time)["opened"] == 1
        assert ledger.observe(binance(book_time), now=book_time)["opened"] == 1
        assert ledger.observe(
            hyper(close_time, bid=101, ask=101.1), now=close_time,
        )["closed"] == 1
        assert ledger.observe(
            binance(close_time, bid=101, ask=101.1), now=close_time,
        )["closed"] == 1
        result = ledger.report(
            asset="BTC", horizon_minutes=5, now=issued + timedelta(minutes=9),
        )
        assert result["issued_windows"] == 2
        assert result["eligible_windows"] == 2
        assert result["entries"] == result["closed"] == 2
        assert result["distinct_target_windows"] == 1
        assert result["needed_unique_exits"] == 149
        assert result["readiness"]["distinct_target_windows"] is False
        assert result["coverage"] == 1
        assert result["qualified_shadow"] is False
    finally:
        store.close()


def test_discord_proof_shows_all_gate_failures_and_explains_missing_data():
    from parlay_bot.discord_app.stream_proof import stream_proof_embed

    base = {
        "status": "NOT_PROVEN", "asset": "BTC", "horizon_minutes": 5,
        "issued_windows": 3, "weak_windows": 2,
        "eligible_windows": 1, "entries": 0, "closed": 0,
        "missed_exits": 0, "coverage": 0, "days": 0,
        "distinct_target_windows": 0, "missing_entries": 1,
        "needed_unique_exits": 150, "needed_days": 21,
        "readiness": {
            "forward_windows": False, "observed_exits": False,
            "distinct_target_windows": False, "observed_days": False,
            "quote_coverage": False, "after_cost_stress": False,
        },
        "costs": {
            "conservative": {
                "assumed_extra_cost_bps": 14, "mean_net_bps": None,
                "daily_lower_bps": None, "positive_days": 0,
            },
            "severe": {
                "assumed_extra_cost_bps": 80, "mean_net_bps": None,
                "daily_lower_bps": None, "positive_days": 0,
            },
        },
    }
    embed = stream_proof_embed(base)
    values = "\n".join(str(f.value) for f in embed.fields)
    assert "Qualification progress" in [f.name for f in embed.fields]
    assert "150 distinct target windows" in values
    assert "Actual forecasts issued: **3**" in values
    assert "Weak: **2**" in values
    assert "Days still needed: **21**" in values
    assert "No real-money profit" in embed.description
    base["issued_windows"] = 0
    base["weak_windows"] = 0
    no_issued = stream_proof_embed(base)
    assert any(
        "No eligible issuer history" in str(f.value) for f in no_issued.fields
    )



@pytest.mark.asyncio
async def test_slow_reference_for_one_asset_does_not_block_other_assets():
    """A stale BTC REST request must not make a fresh SOL quote miss its deadline."""
    import httpx

    started = asyncio.Event()
    release = asyncio.Event()

    async def source(request: httpx.Request) -> httpx.Response:
        coin = json.loads(request.content)["coin"]
        if coin == "BTC":
            started.set()
            await release.wait()
        now = datetime.now(UTC)
        return httpx.Response(200, json={
            "coin": coin, "time": int(now.timestamp() * 1000),
            "levels": [
                [{"px": "100", "sz": "100"}],
                [{"px": "100.1", "sz": "100"}],
            ],
        })

    reference = httpx.AsyncClient(
        transport=httpx.MockTransport(source),
        base_url="https://api.hyperliquid.xyz",
    )
    quotes = PublicBestQuoteClient(reference_client=reference)
    blocked = asyncio.create_task(quotes.get_reference("BTC"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        sol = await asyncio.wait_for(quotes.get_reference("SOL"), timeout=2)
        assert sol.asset == "SOL"
    finally:
        release.set()
        await blocked
        await quotes.aclose()
        await reference.aclose()
