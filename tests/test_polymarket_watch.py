"""Live Polymarket source must only alert correctly identified, current events."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from parlay_bot.discord_app import auto_hunt, polymarket_watch
from parlay_bot.storage.hot import SQLiteHotStore


def run(coroutine):
    return asyncio.run(coroutine)


def _notice(now):
    start = datetime.fromtimestamp(
        int(now.timestamp()) // 300 * 300, tz=UTC,
    )
    return polymarket_watch.PolymarketNotice(
        asset="BTC", horizon=5, issued=start,
        expires=start + timedelta(minutes=5),
        slug=polymarket_watch.market_slug("BTC", 5, now),
        up_ask=0.56, down_ask=0.48, quote_at=now,
    )


def test_market_slug_formats_match_live_gamma():
    """Slug shapes verified against live Gamma 2026-11-20: the dated
    "bitcoin-up-or-down-...-et" hourly names 404 for every asset; the live
    hourly series is "<asset>-updown-1h-<hour bucket epoch>"."""
    opened = datetime(2026, 11, 21, 0, 37, tzinfo=UTC)
    bucket_1h = 1795219200  # 2026-11-21T00:00:00Z
    for asset in ("BTC", "ETH", "SOL", "XRP"):
        assert polymarket_watch.market_slug(asset, 60, opened) == (
            f"{asset.lower()}-updown-1h-{bucket_1h}"
        )
    start = datetime(2026, 11, 21, 0, 0, tzinfo=UTC)
    assert polymarket_watch.market_slug("BTC", 5, start) == (
        f"btc-updown-5m-{bucket_1h}"
    )
    assert polymarket_watch.market_slug("BTC", 15, start) == (
        f"btc-updown-15m-{bucket_1h}"
    )


def test_polymarket_source_select_is_user_specific_persistent_and_stoppable(tmp_path):
    store = SQLiteHotStore(tmp_path / "poly-select.sqlite")
    store.initialize()
    hunt = auto_hunt.AutoHuntStore(store)
    hunt.initialize()
    now = datetime.now(UTC)
    try:
        assert hunt.source("101") == "forecasts"
        assert hunt.subscribe("101", now=now)
        hunt.choose_source("101", "polymarket")
        assert hunt.source("101") == "polymarket"
        again = auto_hunt.AutoHuntStore(store)
        assert again.subscribers()[0]["source"] == "polymarket"
        assert not again.claim(
            "102", _notice(now), now=now,
        )
        assert again.claim("101", _notice(now), now=now)
        assert not again.claim("101", _notice(now), now=now)
        assert again.stop("101")
        assert again.subscribers() == []
        assert again.source("101") == "polymarket"
    finally:
        store.close()


def test_polymarket_live_market_only_from_real_gamma_and_clob(monkeypatch):
    now = datetime.fromtimestamp(1793349000 + 60, UTC)
    # Fixed clock keeps the real quote-age and expiry tests deterministic.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(polymarket_watch, "datetime", Clock)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    start = datetime.fromtimestamp(1793349000, UTC)
    expire = start + timedelta(minutes=5)
    tokens = ["1" * 60, "2" * 60]
    response = {
        "slug": slug, "active": True, "closed": False, "archived": False,
        "eventStartTime": start.isoformat(), "endDate": expire.isoformat(),
        "markets": [{
            "active": True, "closed": False, "enableOrderBook": True,
            "acceptingOrders": True, "resolutionSource": f"https://data.chain.link/streams/{slug.split('-')[0]}-usd-twap-60s-streams", "description": "Resolves on the Chainlink 60-second TWAP data stream.", "outcomes": '["Up","Down"]',
            "clobTokenIds": json.dumps(tokens),
            "conditionId": "0x" + "a" * 64,
        }],
    }
    requested = []
    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(str(req.url))
        if req.url.host == "gamma-api.polymarket.com":
            return httpx.Response(200, json=response)
        if req.url.host == "clob.polymarket.com":
            token_id = req.url.params["token_id"]
            price = 0.56 if token_id == tokens[0] else 0.48
            return httpx.Response(200, json={
                "timestamp": str(int(now.timestamp() * 1000)),
                "asset_id": req.url.params["token_id"], "market": "0x" + "a" * 64,
                "asks": [{"price": str(price), "size": "20"}],
            })
        return httpx.Response(400)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **k: real_client(
            transport=httpx.MockTransport(handler), timeout=k["timeout"],
        ),
    )
    reader = polymarket_watch.PolymarketReader()
    result = run(reader.market("BTC", 5, now=now))
    assert result is not None
    assert (result.up_ask, result.down_ask) == (0.56, 0.48)
    assert result.url == f"https://polymarket.com/event/{slug}"
    assert len(requested) == 3
    assert run(reader.market("BTC", 5, now=now)) == result
    assert len(requested) == 3  # 15-second data cache

    response["markets"][0]["outcomes"] = '["Down","Up"]'
    assert run(reader.market(
        "BTC", 5, now=now, opened=start,
    )) is None
    response["markets"][0]["outcomes"] = '["Up","Down"]'
    response["eventStartTime"] = (start - timedelta(minutes=5)).isoformat()
    assert run(reader.market(
        "BTC", 5, now=now, opened=start,
    )) is None


def test_market_rejects_stale_and_no_liquidity():
    now = datetime.now(UTC)
    import pytest
    with pytest.raises(ValueError, match="stale"):
        polymarket_watch._best_ask(
            {"timestamp": str(int((now - timedelta(minutes=3)).timestamp() * 1000)),
             "asks": [{"price": "0.42", "size": "1"}]},
            now=now,
        )
    with pytest.raises(ValueError, match="liquidity"):
        polymarket_watch._best_ask(
            {"timestamp": str(int(now.timestamp() * 1000)),
             "asks": [{"price": "0.01", "size": "0"}]},
            now=now,
        )


def test_polymarket_alert_works_without_rival_collector(tmp_path):
    now = datetime.now(UTC)
    hot = SQLiteHotStore(tmp_path / "poly-only.sqlite")
    hot.initialize()
    hunt = auto_hunt.AutoHuntStore(hot)
    hunt.initialize()
    hunt.subscribe("101", now=now)
    hunt.choose_source("101", "polymarket")
    channel = SimpleNamespace(
        send=AsyncMock(return_value=SimpleNamespace(id=555)),
    )
    user = SimpleNamespace(dm_channel=channel)
    bot = SimpleNamespace(get_user=lambda _: user, fetch_user=AsyncMock())
    service = auto_hunt.AutoHuntService(
        alerts_enabled=True,  # these tests cover the retired mechanism
        bot=bot, market=None, quotes=None, store=hunt,
    )
    # Composed-call wiring (2026-12-24): the polymarket alert no
    # longer comes from the notice scan — the reader still serves
    # panels, but the DM carries the composed engine's call. A
    # mocked notice alone delivers nothing; a composed agree in
    # the ledger delivers exactly one call DM, with no rival
    # collector (market/quotes are None throughout).
    from dataclasses import replace

    current = replace(_notice(now), expires=now + timedelta(minutes=4))
    service.polymarket.active = AsyncMock(return_value=[current])
    service.composed_dm_enabled = True
    with hot.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_poly_composed_decisions (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   slug TEXT, asset TEXT, horizon INTEGER,
                   trigger_direction TEXT, entry_price REAL,
                   probability_up REAL, decided_at TEXT,
                   state_detail TEXT, decision TEXT)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_poly_tournament_slots (
                   scope_key TEXT PRIMARY KEY,
                   holder_engine_id TEXT)""")
        for asset in ("BTC", "ETH", "SOL", "XRP"):
            for horizon in (5, 15, 60):
                conn.execute(
                    "INSERT OR IGNORE INTO "
                    "rival_poly_tournament_slots "
                    "(scope_key, holder_engine_id) VALUES (?, ?)",
                    (f"{asset}:{horizon}",
                     "polymarket-composed-engine-v1"))
    try:
        assert run(service.cycle()) == 0  # notice only: no DM; poll primed
        assert channel.send.await_count == 0
        opened = int(now.timestamp()) - 60
        with hot.connect() as conn:
            conn.execute(
                """INSERT INTO rival_poly_composed_decisions
                   (slug, asset, horizon, trigger_direction, entry_price,
                    probability_up, decided_at, state_detail, decision)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (f"btc-updown-5m-{opened}", "BTC", 5, "UP", 0.55, 0.62,
                 (now - timedelta(seconds=20)).isoformat(),
                 "composite_primary:no_oracle_reference:stream_not_ready",
                 "agree"))
        assert run(service.cycle()) == 1
        assert run(service.cycle()) == 0
        assert channel.send.await_count == 1
        embed = channel.send.await_args.kwargs["embed"]
        assert "RivaL call" in embed.title
        assert "free exchange prices" in embed.description
        assert hunt.stop("101")
        assert run(service.cycle()) == 0
    finally:
        hot.close()


def test_verified_current_and_next_polymarket_targets_without_fabrication(monkeypatch):
    now = datetime.fromtimestamp(1793349000 + 271, UTC)
    start = datetime.fromtimestamp(1793349000, UTC)
    next_start = start + timedelta(minutes=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(polymarket_watch, "datetime", Clock)
    requested = []
    tokens = ["1" * 60, "2" * 60]

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        requested.append(url)
        if req.url.host == "gamma-api.polymarket.com":
            slug = url.rsplit("/", 1)[-1]
            if not slug.endswith((
                str(int(start.timestamp())),
                str(int(next_start.timestamp())),
            )):
                return httpx.Response(404)
            opened = (
                next_start if slug.endswith(str(int(next_start.timestamp())))
                else start
            )
            return httpx.Response(200, json={
                "slug": slug, "active": True, "closed": False, "archived": False,
                "eventStartTime": opened.isoformat(),
                "endDate": (opened + timedelta(minutes=5)).isoformat(),
                "eventMetadata": (
                    {"priceToBeat": "75050.25", "other": "ignored"}
                    if opened == start else {"priceToBeat": "999999"}
                ),
                "markets": [{
                    "active": True, "closed": False,
                    "acceptingOrders": True, "enableOrderBook": True,
                    "resolutionSource": f"https://data.chain.link/streams/{slug.split('-')[0]}-usd-twap-60s-streams", "description": "Resolves on the Chainlink 60-second TWAP data stream.", "outcomes": json.dumps(["Up", "Down"]),
                    "clobTokenIds": json.dumps(tokens),
                    "conditionId": "0x" + "a" * 64,
                }],
            })
        if req.url.host == "clob.polymarket.com":
            token = req.url.params["token_id"]
            return httpx.Response(200, json={
                "timestamp": str(int(now.timestamp() * 1000)),
                "asset_id": req.url.params["token_id"], "market": "0x" + "a" * 64,
                "asks": [{"price": "0.61" if token == tokens[0] else "0.42",
                          "size": "20"}],
            })
        return httpx.Response(400)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **kw: real_client(
            transport=httpx.MockTransport(handler), timeout=kw["timeout"],
        ),
    )
    reader = polymarket_watch.PolymarketReader()
    board = run(reader.window_board("XRP", 5, now=now))
    assert board.current is not None
    assert board.next_window is not None
    assert board.current.price_to_beat == 75050.25
    assert board.current.accepting_orders
    assert board.current_quote is not None
    assert board.current_quote.up_ask == 0.61
    assert board.current_quote.down_ask == 0.42
    assert board.next_window.price_to_beat is None
    assert board.next_window.accepting_orders is False
    assert board.next_window.url.endswith(
        f"/xrp-updown-5m-{int(next_start.timestamp())}"
    )
    assert len([x for x in requested if "/book?" in x]) == 2
    assert len([x for x in requested if "/events/slug/" in x]) == 2
    # The informational late-window quote must not bypass the original
    # >= 90-second alerting rule or populate its notification cache.
    assert run(reader.market("XRP", 5, now=now)) is None


def test_next_polymarket_listing_never_invented_when_gamma_disagrees(monkeypatch):
    now = datetime.fromtimestamp(1793349000 + 20, UTC)
    start = datetime.fromtimestamp(1793349000, UTC)

    def handler(req: httpx.Request) -> httpx.Response:
        slug = str(req.url).rsplit("/", 1)[-1]
        opened = start + timedelta(minutes=5)
        return httpx.Response(200, json={
            "slug": slug, "closed": False, "archived": False,
            "eventStartTime": (opened + timedelta(seconds=15)).isoformat(),
            "endDate": (opened + timedelta(minutes=5)).isoformat(),
            "markets": [{
                "closed": False,
                "resolutionSource": f"https://data.chain.link/streams/{slug.split('-')[0]}-usd-twap-60s-streams", "description": "Resolves on the Chainlink 60-second TWAP data stream.", "outcomes": '["Up","Down"]',
            }],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **kw: real_client(
            transport=httpx.MockTransport(handler), timeout=kw["timeout"],
        ),
    )
    reader = polymarket_watch.PolymarketReader()
    result = run(reader.listed(
        "BTC", 5, start + timedelta(minutes=5), now=now,
    ))
    assert result is None
    assert run(reader.listed(
        "BTC", 5, start + timedelta(minutes=5), now=now,
    )) is None


def test_hourly_listings_use_published_rules_not_fixed_exchange_assumption():
    """Both exact market-specific sources are screened; arbitrary venues fail."""
    now = datetime(2026, 10, 30, 12, 10, tzinfo=UTC)
    start = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    event = {
        "slug": polymarket_watch.market_slug("BTC", 60, start),
        "active": True, "closed": False, "archived": False,
        "eventStartTime": start.isoformat(),
        "endDate": (start + timedelta(hours=1)).isoformat(),
        "markets": [{
            "closed": False, "active": True, "acceptingOrders": True,
            "enableOrderBook": True, "outcomes": '["Up","Down"]',
            "resolutionSource": (
                "https://data.chain.link/streams/btc-usd-twap-60s-streams"
            ),
            "description": (
                "BTC/USD Chainlink 60-second TWAP determines UP or DOWN."
            ),
        }],
    }
    reader = polymarket_watch.PolymarketReader()
    accepted = reader._window(event, asset="BTC", horizon=60, start=start, now=now)
    assert accepted.accepting_orders
    event["markets"][0]["resolutionSource"] = "https://www.bitget.com"
    with pytest.raises(polymarket_watch.MarketUnavailable):
        reader._window(event, asset="BTC", horizon=60, start=start, now=now)
    event["markets"][0]["resolutionSource"] = (
        "https://data.chain.link/streams/eth-usd-twap-60s-streams"
    )
    with pytest.raises(polymarket_watch.MarketUnavailable):
        reader._window(event, asset="BTC", horizon=60, start=start, now=now)
    event["markets"][0]["resolutionSource"] = (
        "https://data.chain.link/streams/btc-usd-twap-60s-streams"
    )
    event["markets"][0]["description"] = "Unspecified oracle source"
    with pytest.raises(polymarket_watch.MarketUnavailable):
        reader._window(event, asset="BTC", horizon=60, start=start, now=now)
    event["markets"][0]["resolutionSource"] = (
        "https://www.binance.com/en/trade/BTC_USDT"
    )
    assert reader._window(event, asset="BTC", horizon=60, start=start, now=now)


@pytest.mark.parametrize("horizon", [5, 15])
def test_five_and_fifteen_minute_markets_must_settle_on_their_chainlink_twap(horizon):
    start = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=1)
    # Real rules text shape (production, Nov 5): Chainlink BTC/USD TWAP stream.
    rules = ('This market will resolve to "Up" if the time-weighted average price '
             '(TWAP) of Bitcoin, generated by Chainlink, ... The resolution source for '
             'this market is information from Chainlink, specifically the BTC/USD TWAP '
             'data stream available at https://data.chain.link/streams/btc-usd-twap-60s-streams.')
    event = {
        "slug": polymarket_watch.market_slug("BTC", horizon, start),
        "active": True, "closed": False, "archived": False,
        "eventStartTime": start.isoformat(),
        "endDate": (start + timedelta(minutes=horizon)).isoformat(),
        "markets": [{
            "closed": False, "active": True, "acceptingOrders": True,
            "enableOrderBook": True, "outcomes": '["Up","Down"]',
            "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
            "description": rules,
        }],
    }
    reader = polymarket_watch.PolymarketReader()
    assert reader._window(event, asset="BTC", horizon=horizon, start=start, now=now)
    for source, details in (
        ("https://www.binance.com/en/trade/BTC_USDT", rules),          # different oracle
        ("https://data.chain.link/streams/eth-usd-twap-60s-streams", rules),  # other coin
        (None, rules),                                                  # no source stated
        ("https://data.chain.link/streams/btc-usd-twap-60s-streams", "Unspecified oracle"),
    ):
        event["markets"][0]["resolutionSource"] = source
        event["markets"][0]["description"] = details
        with pytest.raises(polymarket_watch.MarketUnavailable, match="settlement_source"):
            reader._window(event, asset="BTC", horizon=horizon, start=start, now=now)


def _published_reader(monkeypatch, payload):
    """A reader whose Gamma transport serves one canned event payload."""
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "gamma-api.polymarket.com":
            return httpx.Response(200, json=payload)
        return httpx.Response(400)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **kw: real_client(
            transport=httpx.MockTransport(handler), timeout=kw["timeout"],
        ),
    )
    return polymarket_watch.PolymarketReader()


def test_published_price_to_beat_reads_gamma_post_close_metadata(monkeypatch):
    # The exact shape Gamma served for a closed 15m window in the live
    # 2026-11-19 probe: eventMetadata appears only after close, holding
    # a float priceToBeat beside a context_requires_regen marker. No
    # in-window payload carries the key at all, which is why the live
    # notice paths can never supply this value.
    slug = "btc-updown-15m-1795104900"
    reader = _published_reader(monkeypatch, {
        "slug": slug, "active": True, "closed": False,
        "eventMetadata": {
            "context_requires_regen": True,
            "priceToBeat": 63052.83564008944,
        },
        "markets": [{"slug": slug}],
    })
    try:
        assert run(reader.published_price_to_beat(slug)) == pytest.approx(
            63052.83564008944)
    finally:
        run(reader.aclose())


def test_published_price_to_beat_unknown_until_gamma_publishes(monkeypatch):
    slug = "btc-updown-15m-1795104900"
    # In-window shape: the eventMetadata key is absent entirely.
    reader = _published_reader(monkeypatch, {
        "slug": slug, "active": True, "closed": False, "markets": [],
    })
    try:
        assert run(reader.published_price_to_beat(slug)) is None
    finally:
        run(reader.aclose())
    # Near-close shape: metadata exists but holds only the regen marker.
    reader = _published_reader(monkeypatch, {
        "slug": slug, "active": True, "closed": False,
        "eventMetadata": {"context_requires_regen": True},
        "markets": [],
    })
    try:
        assert run(reader.published_price_to_beat(slug)) is None
    finally:
        run(reader.aclose())


def test_published_price_to_beat_rejects_a_mismatched_event(monkeypatch):
    reader = _published_reader(monkeypatch, {
        "slug": "btc-updown-15m-1795104900", "active": True, "closed": False,
        "eventMetadata": {"priceToBeat": 63052.83564008944},
        "markets": [],
    })
    try:
        assert run(reader.published_price_to_beat(
            "eth-updown-15m-1795104900")) is None
    finally:
        run(reader.aclose())


def _cdn_reader(monkeypatch):
    """A reader behind a simulated Gamma CDN: plain reads serve the
    copy cached before the strike existed; a cache-busting read (the
    junk cb= query) reaches the origin, which already has it. This is
    the live 2026-12-24 measurement in miniature: the events endpoint
    is served with Cache-Control max-age=300, so a plain poll can
    keep answering 'no strike yet' minutes after Gamma published it.
    """
    now = datetime.fromtimestamp(1793349000 + 60, UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(polymarket_watch, "datetime", Clock)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    start = datetime.fromtimestamp(1793349000, UTC)
    expire = start + timedelta(minutes=5)
    tokens = ["1" * 60, "2" * 60]
    base = {
        "slug": slug, "active": True, "closed": False, "archived": False,
        "eventStartTime": start.isoformat(), "endDate": expire.isoformat(),
        "markets": [{
            "active": True, "closed": False, "enableOrderBook": True,
            "acceptingOrders": True, "resolutionSource": f"https://data.chain.link/streams/{slug.split('-')[0]}-usd-twap-60s-streams", "description": "Resolves on the Chainlink 60-second TWAP data stream.", "outcomes": '["Up","Down"]',
            "clobTokenIds": json.dumps(tokens),
            "conditionId": "0x" + "a" * 64,
        }],
    }
    origin = json.loads(json.dumps(base))
    origin["eventMetadata"] = {"priceToBeat": 47160.161570819306}
    requested = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(str(req.url))
        if req.url.host == "gamma-api.polymarket.com":
            busted = "cb" in req.url.params
            return httpx.Response(200, json=origin if busted else base)
        if req.url.host == "clob.polymarket.com":
            token_id = req.url.params["token_id"]
            price = 0.56 if token_id == tokens[0] else 0.48
            return httpx.Response(200, json={
                "timestamp": str(int(now.timestamp() * 1000)),
                "asset_id": req.url.params["token_id"], "market": "0x" + "a" * 64,
                "asks": [{"price": str(price), "size": "20"}],
            })
        return httpx.Response(400)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **k: real_client(
            transport=httpx.MockTransport(handler), timeout=k["timeout"],
        ),
    )
    return polymarket_watch.PolymarketReader(), now, start, slug, requested


def test_cache_bust_market_reads_the_origin_strike(monkeypatch):
    reader, now, start, slug, requested = _cdn_reader(monkeypatch)
    try:
        plain = run(reader.market("BTC", 5, now=now, opened=start))
        assert plain is not None and plain.price_to_beat is None
        busted = run(reader.market(
            "BTC", 5, now=now, opened=start, cache_bust=True))
        assert busted is not None
        assert busted.price_to_beat == pytest.approx(47160.161570819306)
        assert any("cb=" in url for url in requested)
        # The busted read must not leak into the shared event cache:
        # a later plain event read still serves the plain payload.
        event = run(reader._event(slug, now=now, refresh=False))
        assert "eventMetadata" not in event
    finally:
        run(reader.aclose())


def test_cache_bust_published_price_to_beat_reads_origin(monkeypatch):
    reader, _now, _start, slug, _requested = _cdn_reader(monkeypatch)
    try:
        assert run(reader.published_price_to_beat(slug)) is None
        assert run(reader.published_price_to_beat(
            slug, cache_bust=True)) == pytest.approx(47160.161570819306)
    finally:
        run(reader.aclose())


def test_market_timeout_is_counted_with_host_and_kind(monkeypatch, caplog):
    """Step 0 of the loop-stall fix: a reader timeout used to surface
    only as an INFO line and a streak increment; the timeout counter
    now records it under its host and exception class."""
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow venue", request=req)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda *a, **k: real_client(
            transport=httpx.MockTransport(handler), timeout=k["timeout"],
        ),
    )
    reader = polymarket_watch.PolymarketReader()
    try:
        with caplog.at_level(logging.WARNING, logger="parlay_bot.http_heal"):
            assert run(reader.market(
                "BTC", 5, now=datetime.now(UTC))) is None
    finally:
        run(reader.aclose())
    records = [r for r in caplog.records
               if r.getMessage().startswith("HTTP timeout owner=")]
    assert len(records) == 1
    assert records[0].problem_group == (
        "PolymarketReader gamma-api.polymarket.com ReadTimeout")


# -- Panel accuracy fixes (2026-12-24) ----------------------------------
# Measured live that day: Gamma's ORIGIN publishes the current
# window's priceToBeat while the CDN-cached plain read omits it for
# whole windows, and a seconds-old cached quote can be 20 cents off
# the live book. window_board must read the strike from the origin
# and must never hand the panel an unverified stale quote.


_UP_TOKEN = "1" * 40
_DOWN_TOKEN = "2" * 40


def _board_event(start, slug, *, ptb):
    return {
        "slug": slug, "active": True, "closed": False, "archived": False,
        "eventStartTime": start.isoformat(),
        "endDate": (start + timedelta(minutes=5)).isoformat(),
        **({"eventMetadata": {"priceToBeat": ptb}} if ptb is not None else {}),
        "markets": [{
            "slug": slug, "active": True, "closed": False,
            "acceptingOrders": True, "enableOrderBook": True,
            "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
            "description": "Resolves on the Chainlink 60-second TWAP data stream.",
            "outcomes": '["Up","Down"]',
            "clobTokenIds": json.dumps([_UP_TOKEN, _DOWN_TOKEN]),
            "conditionId": "0x" + "a" * 64,
            "outcomePrices": json.dumps(["0.4", "0.6"]),
        }],
    }


def _board_books(now, *, first_age_s, later_age_s, up=0.61, down=0.42):
    counts = {_UP_TOKEN: 0, _DOWN_TOKEN: 0}

    def book(token):
        counts[token] += 1
        age = first_age_s if counts[token] == 1 else later_age_s
        return {
            "timestamp": str(int((now - timedelta(seconds=age)).timestamp() * 1000)),
            "asset_id": token, "market": "0x" + "a" * 64,
            "bids": [{"price": "0.01", "size": "10"}],
            "asks": [{"price": str(up if token == _UP_TOKEN else down),
                      "size": "10"}],
        }
    return book, counts


def _board_reader(monkeypatch, now, handler):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    real_client = httpx.AsyncClient
    monkeypatch.setattr(polymarket_watch, "datetime", Clock)
    monkeypatch.setattr(
        polymarket_watch.httpx, "AsyncClient",
        lambda **_kw: real_client(
            transport=httpx.MockTransport(handler)),
    )
    return polymarket_watch.PolymarketReader()


def test_window_board_reads_price_to_beat_from_gamma_origin(monkeypatch):
    """The plain (CDN) event payload has no eventMetadata; the
    cache-busted origin read carries the strike. The board must show
    the origin's figure, and cache it for later cycles."""
    now = datetime(2026, 12, 24, 3, 2, tzinfo=UTC)
    start = now - timedelta(seconds=120)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    book, _counts = _board_books(now, first_age_s=0, later_age_s=0)
    cb_requests = []

    def handler(request):
        url = str(request.url)
        if "gamma-api" in url:
            event_slug = url.rsplit("/", 1)[-1].split("?")[0]
            origin = "cb=" in url
            if origin:
                cb_requests.append(event_slug)
            ptb = 49325.63 if (origin and event_slug == slug) else None
            event_start = start if event_slug == slug else start + timedelta(minutes=5)
            return httpx.Response(200, json=_board_event(
                event_start, event_slug, ptb=ptb))
        return httpx.Response(200, json=book(
            _UP_TOKEN if _UP_TOKEN in url else _DOWN_TOKEN))

    reader = _board_reader(monkeypatch, now, handler)
    board = run(reader.window_board("BTC", 5, now=now))
    assert board.current is not None and board.current.slug == slug
    assert board.current.price_to_beat == 49325.63
    assert cb_requests == [slug]
    # Second cycle: the strike is cached, no second origin read.
    board = run(reader.window_board("BTC", 5, now=now))
    assert board.current.price_to_beat == 49325.63
    assert cb_requests == [slug]


def test_live_price_to_beat_miss_is_throttled(monkeypatch):
    """An unpublished strike is re-polled at most every few seconds,
    not on every board cycle."""
    now = datetime(2026, 12, 24, 3, 2, tzinfo=UTC)
    start = now - timedelta(seconds=120)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    cb_requests = []

    def handler(request):
        cb_requests.append(str(request.url))
        return httpx.Response(200, json=_board_event(start, slug, ptb=None))

    reader = _board_reader(monkeypatch, now, handler)
    assert run(reader.live_price_to_beat(slug, now=now)) is None
    assert run(reader.live_price_to_beat(slug, now=now)) is None
    assert len(cb_requests) == 1
    assert run(reader.live_price_to_beat(
        slug, now=now + timedelta(seconds=5))) is None
    assert len(cb_requests) == 2


def test_window_board_refreshes_a_stale_display_quote(monkeypatch):
    """A 20 s-old quote is re-read bypassing the caches and the board
    carries the fresh book, not the stale one."""
    now = datetime(2026, 12, 24, 3, 2, tzinfo=UTC)
    start = now - timedelta(seconds=120)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    book, counts = _board_books(now, first_age_s=20, later_age_s=0)

    def handler(request):
        url = str(request.url)
        if "gamma-api" in url:
            event_slug = url.rsplit("/", 1)[-1].split("?")[0]
            event_start = start if event_slug == slug else start + timedelta(minutes=5)
            return httpx.Response(200, json=_board_event(
                event_start, event_slug, ptb=49000.0))
        return httpx.Response(200, json=book(
            _UP_TOKEN if _UP_TOKEN in url else _DOWN_TOKEN))

    reader = _board_reader(monkeypatch, now, handler)
    board = run(reader.window_board("BTC", 5, now=now))
    assert board.current_quote is not None
    assert board.current_quote.up_ask == 0.61
    assert board.current_quote.down_ask == 0.42
    assert board.current_quote.quote_at == now
    assert counts == {_UP_TOKEN: 2, _DOWN_TOKEN: 2}


def test_window_board_drops_an_unverifiable_stale_quote(monkeypatch):
    """A 15 s-old quote whose freshness re-read fails is not shown:
    no prices beats wrong prices."""
    now = datetime(2026, 12, 24, 3, 2, tzinfo=UTC)
    start = now - timedelta(seconds=120)
    slug = polymarket_watch.market_slug("BTC", 5, now)
    book, counts = _board_books(now, first_age_s=15, later_age_s=15)

    def handler(request):
        url = str(request.url)
        if "gamma-api" in url:
            event_slug = url.rsplit("/", 1)[-1].split("?")[0]
            event_start = start if event_slug == slug else start + timedelta(minutes=5)
            return httpx.Response(200, json=_board_event(
                event_start, event_slug, ptb=49000.0))
        token = _UP_TOKEN if _UP_TOKEN in url else _DOWN_TOKEN
        if counts[token] >= 1:
            return httpx.Response(500, json={})
        return httpx.Response(200, json=book(token))

    reader = _board_reader(monkeypatch, now, handler)
    board = run(reader.window_board("BTC", 5, now=now))
    assert board.current_quote is None
    assert board.quote_unavailable_reason == "book_stale"
