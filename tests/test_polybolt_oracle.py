"""Official PolyBolt envelope and safe mathematical settlement research tests."""
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.polybolt_twap import CHANNEL, PolyBoltTWAP
from parlay_bot.perpetuals.polymarket_oracle import PolymarketOracleChallenger
from parlay_bot.research.contract_probability import (
    candidate_edge_after_cost,
    threshold_up_probability,
)
from parlay_bot.storage.hot import SQLiteHotStore
from tests.test_polymarket_contract_research import notice

USERNAME = "00000000-0000-4000-8000-000000000001"
BTC_ACK = {"op": "subscribed", "channel": CHANNEL, "rid": "rival-twap-btc",
           "provider": "chainlink"}


def stream():
    return PolyBoltTWAP(api_key="read-only-test", secret="secret", passphrase="passphrase",
                        chainlink_api_key=USERNAME)


def snapshot(now, *, source="chainlink", symbol="btcusd"):
    points = []
    for n in range(12):
        ts = now-timedelta(seconds=112-n*10)
        points.append({
            "timestamp": int(ts.timestamp()*1000),
            "full_accuracy_value": str(65000+n*3),
        })
    return {
        "v": 1, "channel": CHANNEL, "seq": 1, "snapshot": True,
        "payload": {"symbol": symbol, "source": source, "data": points},
    }


def validated_market(now):
    market = notice(now)
    return replace(
        market, price_to_beat=65000.,
        quote_at=now-timedelta(seconds=2),
        rules="BTC USD Chainlink 60-second TWAP at start and settlement",
    )


def test_polybolt_requires_clob_and_chainlink_credentials():
    assert not PolyBoltTWAP(api_key="abc", secret=None, passphrase="abc",
                            chainlink_api_key=USERNAME).configured
    for value in (None, "", "  ", "wrong-key", "a" * 64):
        feed = PolyBoltTWAP(api_key="abc", secret="secret", passphrase="abc",
                            chainlink_api_key=value)
        assert not feed.configured
        assert "CHAINLINK_API_KEY" in feed.status()["last_error"]
        if value and value.strip():
            assert value not in str(feed.status())
            assert "UUID" in feed.status()["last_error"]
    assert stream().configured


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,status", [
    ("chainlink_key_required", 4010),
    ("provider_required", 4011),
    ("chainlink_not_entitled", 4012),
])
async def test_polybolt_host_settings_and_subscription(monkeypatch, tmp_path, caplog,
                                                        reason, status):
    import asyncio
    import json

    from parlay_bot.config import Settings
    from parlay_bot.discord_app.bot import RivalDiscordClient
    from parlay_bot.perpetuals import polybolt_twap

    env = tmp_path / ".env"
    env.write_text(f"CHAINLINK_API_KEY={USERNAME}\n")
    monkeypatch.delenv("CHAINLINK_API_KEY", raising=False)
    settings = Settings(
        _env_file=env, rival_storage_backend="sqlite",
        rival_db_path=str(tmp_path / "test.sqlite"),
        polymarket_clob_api_key="test-clob-key", polymarket_clob_api_secret="test-secret",
        polymarket_clob_api_passphrase="test-passphrase",
    )
    client = RivalDiscordClient(settings)
    frames = []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, data):
            frames.append(json.loads(data))

        async def recv(self):
            return json.dumps({"op": "authed"})

        async def __aiter__(self):
            yield json.dumps({"op": "error", "code": reason, "status": status})

    monkeypatch.setattr(polybolt_twap, "connect", lambda *a, **kw: Socket())
    try:
        feed = client.polybolt
        await asyncio.wait_for(feed.run(), timeout=2)
        auth, *requests = frames
        assert auth["chainlink_api_key"] == USERNAME
        assert auth["auth"] == {"apiKey": "test-clob-key", "secret": "test-secret",
                                "passphrase": "test-passphrase"}
        assert requests == [
            {"op": "subscribe", "rid": f"rival-twap-{asset}", "channel": CHANNEL,
             "filter": {"provider": "chainlink", "window_seconds": 60, "symbol": asset + "usd"}}
            for asset in ("btc", "eth", "sol", "xrp")
        ]
        assert reason in feed.status()["access_error"]
        assert not feed.auth_rejected and not feed.status()["valid_twap_live"]
        assert feed.status()["reconnects"] == 1
        for value in [auth["chainlink_api_key"], *auth["auth"].values()]:
            assert value not in caplog.text + str(feed.status()) + repr(settings)
    finally:
        await client.close()


def test_partial_access_isolated_by_request_and_reset_on_reconnect(caplog):
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    denied = {"op": "error", "status": 4012, "rid": "rival-twap-eth",
              "channel": CHANNEL, "message": USERNAME}
    feed.accept(denied, received_at=now)
    feed.accept(denied, received_at=now)
    assert not feed.access_error and not feed.subscription_lost
    assert not feed.status(now=now)["connected"]
    feed.accept(BTC_ACK, received_at=now)
    # Neither a late ack for a denied asset nor a tick without an ack is trusted.
    feed.accept({**BTC_ACK, "rid": "rival-twap-eth"}, received_at=now)
    assert feed.accept(snapshot(now, symbol="ethusd"), received_at=now) == 0
    assert feed.accept({**snapshot(now, symbol="solusd"), "seq": 2}, received_at=now) == 0
    assert feed.accept({**snapshot(now), "seq": 3}, received_at=now) == 12
    state = feed.status(now=now)
    assert state["assets_denied"] == ["ETH"]
    assert state["assets_fresh"] == ["BTC"] and state["valid_twap_live"]
    assert USERNAME not in str(state) + caplog.text
    assert feed.reference(validated_market(now), now=now) is not None
    market = replace(validated_market(now), asset="ETH")
    assert feed.reference_diagnostic(market, now=now) == (None, "chainlink_not_entitled")
    feed.reset()
    assert not feed.status(now=now)["assets_denied"]
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept({**BTC_ACK, "rid": "rival-twap-eth"}, received_at=now)
    assert feed.accept(snapshot(now, symbol="ethusd"), received_at=now) == 12
    assert feed.status(now=now)["assets_fresh"] == ["ETH"]


def test_all_four_refused_stops_worker_and_redacts_errors(caplog):
    feed = stream()
    feed.accept({"op": "authed"})
    for asset in ("btc", "eth", "sol", "xrp"):
        assert not feed.subscription_lost
        feed.accept({"op": "error", "code": "chainlink_not_entitled",
                     "rid": f"rival-twap-{asset}"})
    assert feed.subscription_lost and not feed.auth_rejected
    assert "chainlink_not_entitled" in feed.access_error
    assert feed.status()["assets_denied"] == ["BTC", "ETH", "SOL", "XRP"]
    stream().accept({"op": "error", "code": USERNAME})
    assert USERNAME not in caplog.text


def test_only_requested_chainlink_twap_is_accepted():
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept({**BTC_ACK, "rid": "unknown"}, received_at=now)
    assert not feed.status(now=now)["connected"]
    feed.accept(BTC_ACK, received_at=now)
    bad = snapshot(now)
    bad["payload"]["window_seconds"] = 30
    assert feed.accept(bad, received_at=now) == 0
    feed.accept({**BTC_ACK, "provider": "pyth"}, received_at=now)
    assert "Unexpected provider" in feed.access_error
    assert not feed.status(now=now)["valid_twap_live"]


def test_chainlink_twap_source_creates_real_threshold_features_and_math(tmp_path):
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed", "rid": "a1"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    assert feed.accept(snapshot(now), received_at=now) == 12
    market = validated_market(now)
    reference = feed.reference(market, now=now)
    assert reference is not None
    assert reference.asset == "BTC"
    assert reference.method == "chainlink-twap-60s"
    assert reference.price == pytest.approx(65033.)
    assert reference.horizon_volatility_pct > 0
    assert len(reference.source_receipt_sha256) == 64
    state = PolymarketOracleChallenger(SQLiteHotStore(tmp_path / "polybolt.sqlite"))
    try:
        from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
        PolymarketResearch(state.store).initialize()
        state.initialize()
        assert state.observe(market, reference, now=now) is None
        data = state.summary()
        assert data["observed_contracts"] == 1
        assert data["learned_contracts"] == 0
        with state.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM rival_poly_oracle_math_forward"
            ).fetchone()
        assert row["oracle_receipt_sha256"] == reference.source_receipt_sha256
        assert 0 < row["probability_up"] < 1
        assert 0 < row["market_baseline"] < 1
        assert data["threshold_math_forward_resolved"] == 0
        assert data["threshold_math_brier"] is None
        assert data["promoted"] is False
    finally:
        state.store.close()


def test_feed_disagreement_stale_snapshots_and_sequence_gaps_cannot_train():
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    market = validated_market(now)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    assert feed.accept(snapshot(now, source="pyth"), received_at=now) == 0
    assert feed.reference(market, now=now) is None
    feed.reset()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    feed.accept(snapshot(now), received_at=now)
    assert feed.reference(market, now=now) is not None
    assert feed.reference(market, now=now+timedelta(seconds=9)) is None
    bad_market = replace(market, resolution_source="https://www.binance.com")
    assert feed.reference(bad_market, now=now) is None
    assert feed.accept({
        "v":1, "channel":CHANNEL, "seq":4, "payload":{
            "symbol":"btcusd","source":"chainlink",
            "value":65040.,"timestamp":int(now.timestamp()*1000),
        },
    }, received_at=now) == 0
    assert feed.reference(market, now=now) is None
    assert feed.status(now=now)["last_error"] is not None


def test_unsupported_twap_payload_never_substitutes_unrelated_asset():
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    assert feed.accept(snapshot(now, symbol="dogeusd"), received_at=now) == 0
    assert feed.reference(validated_market(now), now=now) is None
    feed.reset()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    altered = snapshot(now)
    altered["payload"]["data"][0]["full_accuracy_value"] = "nan"
    assert feed.accept(altered, received_at=now) == 11


def test_digital_math_is_monotonic_and_unverified_costs_are_unknown():
    base = {"price_to_beat": 65000., "remaining_volatility_pct": .8}
    above = threshold_up_probability(current_oracle_price=65100., **base)
    at = threshold_up_probability(current_oracle_price=65000., **base)
    below = threshold_up_probability(current_oracle_price=64900., **base)
    assert 0 < below < at < above < 1
    assert math.isfinite(above)
    assert threshold_up_probability(
        current_oracle_price=65100., price_to_beat=65000.,
        remaining_volatility_pct=1.6,
    ) < above
    with pytest.raises(ValueError):
        threshold_up_probability(
            current_oracle_price=1., price_to_beat=0.,
            remaining_volatility_pct=.8,
        )
    assert candidate_edge_after_cost(
        predicted_up=.7, yes_ask=.6, no_ask=.41,
        fee_per_share=None, slippage_per_share=None,
    )["status"] == "unknown_cost"
    costs = candidate_edge_after_cost(
        predicted_up=.7, yes_ask=.6, no_ask=.41,
        fee_per_share=.01, slippage_per_share=.005,
    )
    assert costs["yes_ev"] == pytest.approx(.085)
    assert costs["verified_edge"] is False


def test_polybolt_health_reports_real_twap_not_just_configuration():
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    feed = stream()
    cold = feed.status(now=now)
    assert cold["configured"] is True
    assert cold["connected"] is False
    assert cold["valid_twap_live"] is False
    feed.accept({"op": "authed"}, received_at=now)
    assert feed.status(now=now)["authenticated"] is True
    assert feed.status(now=now)["valid_twap_live"] is False
    feed.accept(BTC_ACK, received_at=now)
    assert feed.status(now=now)["connected"] is True
    assert feed.status(now=now)["valid_twap_live"] is False
    assert feed.accept(snapshot(now), received_at=now) == 12
    live = feed.status(now=now)
    assert live["valid_twap_live"] is True
    assert live["accepted_twap_samples"] == 12
    assert live["assets_fresh"] == ["BTC"]
    assert live["last_valid_twap_at"] == now.isoformat()
    assert feed.status(now=now+timedelta(seconds=9))["valid_twap_live"] is False
    feed.accept({"op": "error", "code": "unsupported-provider-message"}, received_at=now)
    assert feed.status(now=now)["last_error"] == "provider_error"
    assert feed.status(now=now)["connected"] is False


def test_rejected_credentials_mid_stream_clear_authentication():
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept({"op": "error", "code": "auth_invalid"}, received_at=now)
    status = feed.status(now=now)
    assert status["authenticated"] is False and status["connected"] is False
    assert status["auth_rejected"] is True and feed.auth_rejected is True


@pytest.mark.asyncio
async def test_worker_marks_itself_terminal_when_login_is_rejected(monkeypatch):
    import json as _json

    from parlay_bot.perpetuals import polybolt_twap

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, _):
            return None

        async def recv(self):
            return _json.dumps({"op": "error", "code": "auth_invalid"})

    monkeypatch.setattr(polybolt_twap, "connect", lambda *a, **k: Socket())
    feed = stream()
    await feed.run()  # returns: retrying the same credentials cannot help
    assert feed.auth_rejected is True
    assert feed.status()["last_error"] == "PolyBolt authentication rejected"


def _live_feed(now, snap=None):
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    feed.accept(snapshot(now) if snap is None else snap, received_at=now)
    return feed


def _custom_snapshot(now, offsets, *, step_price=3):
    points = [{
        "timestamp": int((now - timedelta(seconds=off)).timestamp() * 1000),
        "full_accuracy_value": str(65000 + i * step_price),
    } for i, off in enumerate(offsets)]
    return {
        "v": 1, "channel": CHANNEL, "seq": 1, "snapshot": True,
        "payload": {"symbol": "btcusd", "source": "chainlink",
                    "data": points},
    }


def test_reference_diagnostic_names_every_rejection_bar():
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    market = validated_market(now)

    # Success: the diagnostic agrees with reference() and names no bar.
    feed = _live_feed(now)
    reference, reason = feed.reference_diagnostic(market, now=now)
    assert reason is None and reference is not None
    assert reference == feed.reference(market, now=now)

    # Stream never authenticated/subscribed.
    assert stream().reference_diagnostic(market, now=now) == \
        (None, "stream_not_ready")
    # Naive diagnostic clock.
    assert feed.reference_diagnostic(
        market, now=datetime(2026, 10, 30, 12, 2, 30)) == \
        (None, "clock_unaware")
    # Notice outside the supported scopes.
    assert feed.reference_diagnostic(
        replace(market, horizon=7), now=now) == (None, "notice_scope")
    # Notice missing the fields a reference is built from.
    assert feed.reference_diagnostic(
        replace(market, price_to_beat=None), now=now) == \
        (None, "notice_incomplete")
    # Market not settled by the Chainlink TWAP-60s source.
    assert feed.reference_diagnostic(
        replace(market, resolution_source="https://www.binance.com"),
        now=now) == (None, "rules_mismatch")
    # Freshest tick older than the 8-second freshness bar.
    assert feed.reference_diagnostic(
        market, now=now + timedelta(seconds=9)) == (None, "tick_stale")
    # Freshest tick stamped ahead of the local clock.
    assert feed.reference_diagnostic(
        market, now=now - timedelta(seconds=5)) == (None, "tick_ahead")
    # Fire quote too far from the freshest tick (20-second bar).
    assert feed.reference_diagnostic(
        replace(market, quote_at=now - timedelta(seconds=60)),
        now=now) == (None, "quote_misaligned")
    # Window nearly over: the remaining-life bar.
    assert feed.reference_diagnostic(
        replace(market, expires=now + timedelta(seconds=3)),
        now=now) == (None, "window_remaining")


BOUNDARY = 1_796_184_000  # a 300s-aligned window open


def _batch(seq, points):
    return {
        "v": 1, "channel": CHANNEL, "seq": seq, "snapshot": True,
        "payload": {"symbol": "btcusd", "source": "chainlink",
                    "data": [{
                        "timestamp": int(ts.timestamp() * 1000),
                        "full_accuracy_value": str(price),
                    } for ts, price in points]},
    }


def _boundary_feed():
    boundary = datetime.fromtimestamp(BOUNDARY, UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=boundary)
    feed.accept(BTC_ACK,
                received_at=boundary)
    return feed, boundary


def test_boundary_tick_supplies_strike_when_gamma_notice_incomplete():
    feed, boundary = _boundary_feed()
    now = boundary + timedelta(seconds=150)
    # Ticks straddling the open: -4s (65000) and +6s are the in-bound
    # candidates; the nearer one is the boundary value.
    early = [(boundary + timedelta(seconds=s), 65000 + (s + 4) // 2)
             for s in (-4, 6, 16, 26)]
    assert feed.accept(
        _batch(1, early),
        received_at=boundary + timedelta(seconds=30)) == 4
    later = [(boundary + timedelta(seconds=s), 65020 + (s - 36) // 2)
             for s in range(36, 147, 10)]
    assert feed.accept(_batch(2, later), received_at=now) == len(later)

    tick = feed.boundary_tick("BTC", boundary)
    assert tick is not None
    assert tick.price == 65000
    assert tick.observed_at == boundary - timedelta(seconds=4)

    # A notice Gamma has not completed fails the diagnostic on the
    # strike gate alone...
    market = replace(
        validated_market(now), issued=boundary,
        expires=boundary + timedelta(seconds=300),
        quote_at=now - timedelta(seconds=2), price_to_beat=None)
    assert feed.reference_diagnostic(market, now=now) == \
        (None, "notice_incomplete")
    # ...and with the boundary tick as the strike, the same
    # diagnostic validates every other bar and issues the reference.
    rescued = replace(market, price_to_beat=tick.price)
    reference, reason = feed.reference_diagnostic(rescued, now=now)
    assert reason is None and reference is not None
    from parlay_bot.perpetuals.polymarket_oracle import oracle_features
    features = oracle_features(rescued, reference, now=now)
    assert len(features) == 13
    # The reference's latest price sits above the boundary strike.
    assert features[10] > 0


def test_boundary_tick_keeps_the_nearest_tick():
    feed, boundary = _boundary_feed()
    points = [(boundary + timedelta(seconds=s), 65000 + i)
              for i, s in enumerate((-9, 2, 8))]
    assert feed.accept(
        _batch(1, points),
        received_at=boundary + timedelta(seconds=30)) == 3
    tick = feed.boundary_tick("BTC", boundary)
    assert tick is not None
    # The +2s tick replaced the -9s one; the +8s tick did not
    # replace the +2s one.
    assert tick.observed_at == boundary + timedelta(seconds=2)
    assert tick.price == 65001


def test_boundary_tick_fails_closed_outside_the_bound():
    feed, boundary = _boundary_feed()
    points = [(boundary + timedelta(seconds=s), 65000)
              for s in (-11, 25)]
    assert feed.accept(
        _batch(1, points),
        received_at=boundary + timedelta(seconds=40)) == 2
    # Neither tick is within 10 seconds of the open: no strike.
    assert feed.boundary_tick("BTC", boundary) is None
    # Exactly at the bound is inside it.
    feed, boundary = _boundary_feed()
    assert feed.accept(
        _batch(1, [(boundary + timedelta(seconds=10), 65001)]),
        received_at=boundary + timedelta(seconds=40)) == 1
    tick = feed.boundary_tick("BTC", boundary)
    assert tick is not None and tick.price == 65001
    # Unknown assets and naive clocks never resolve a tick.
    assert feed.boundary_tick("DOGE", boundary) is None
    assert feed.boundary_tick("BTC", datetime(2026, 1, 1)) is None


def test_boundary_snapshot_survives_stream_reset():
    feed, boundary = _boundary_feed()
    points = [(boundary + timedelta(seconds=3), 65000)]
    assert feed.accept(
        _batch(1, points),
        received_at=boundary + timedelta(seconds=30)) == 1
    feed.reset()
    # The snapshot is a settled fact about the window open, not
    # stream state: a reconnect does not erase it, even though the
    # tick deque (and with it the live reference path) restarts.
    tick = feed.boundary_tick("BTC", boundary)
    assert tick is not None and tick.price == 65000
    assert feed.reference(validated_market(
        boundary + timedelta(seconds=30)),
        now=boundary + timedelta(seconds=30)) is None


def test_reference_diagnostic_tick_count_span_and_volatility_bars():
    now = datetime(2026, 10, 30, 12, 2, 30, tzinfo=UTC)
    market = validated_market(now)

    # Only three ticks buffered: the count bar fires before freshness.
    few = _custom_snapshot(now, [112, 102, 92])
    assert _live_feed(now, few).reference_diagnostic(market, now=now) == \
        (None, "too_few_ticks")

    # Twelve ticks one second apart: sampled 10-second steps span
    # under 60 seconds, so the span bar fires.
    dense = _custom_snapshot(now, list(range(11, -1, -1)))
    assert _live_feed(now, dense).reference_diagnostic(market, now=now) == \
        (None, "span_insufficient")

    # A flat price series yields zero volatility: the validity bar.
    flat = _custom_snapshot(
        now, [112 - n * 10 for n in range(12)], step_price=0)
    assert _live_feed(now, flat).reference_diagnostic(market, now=now) == \
        (None, "volatility_invalid")


def test_provider_error_marks_subscription_lost_for_the_worker():
    now = datetime(2026, 12, 21, 17, 50, 20, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    assert feed.subscription_lost is False
    feed.accept(
        {"op": "error", "code": "unsupported-provider-message"},
        received_at=now)
    # The venue has ended the subscription on an otherwise open socket:
    # the worker must treat that as a lost subscription to recover from,
    # not sit on the connection waiting for frames that will not come.
    assert feed.status(now=now)["connected"] is False
    assert feed.subscription_lost is True


@pytest.mark.asyncio
async def test_worker_reconnects_after_provider_error_clears_subscription(
        monkeypatch):
    import asyncio as _asyncio
    import json as _json

    from parlay_bot.perpetuals import polybolt_twap

    class Socket:
        def __init__(self, frames):
            self._frames = list(frames)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, _):
            return None

        async def recv(self):
            return _json.dumps({"op": "authed", "rid": "rival-auth"})

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._frames:
                return _json.dumps(self._frames.pop(0))
            # Open but silent: the venue sends nothing more on a
            # connection whose subscription it has ended.
            await _asyncio.sleep(3600)
            raise StopAsyncIteration

    attempts = []

    def fake_connect(*args, **kwargs):
        attempts.append(1)
        now = datetime.now(UTC)
        if len(attempts) == 1:
            return Socket([
                BTC_ACK,
                snapshot(now),
                {"op": "error", "code": "unsupported-provider-message"},
            ])
        return Socket([
            {"op": "error", "rid": "rival-twap-eth", "code": "chainlink_not_entitled"},
            BTC_ACK,
            snapshot(now),
        ])

    monkeypatch.setattr(polybolt_twap, "connect", fake_connect)
    feed = stream()
    worker = _asyncio.create_task(feed.run())
    try:
        deadline = _asyncio.get_running_loop().time() + 10
        while _asyncio.get_running_loop().time() < deadline:
            if len(attempts) >= 2 and feed.status()["valid_twap_live"]:
                break
            await _asyncio.sleep(0.05)
        assert len(attempts) >= 2, (
            "worker never reconnected after the provider error ended "
            "its subscription")
        assert feed.status()["connected"] is True
        assert feed.status()["assets_denied"] == ["ETH"]
        assert feed.status()["assets_fresh"] == ["BTC"]
    finally:
        worker.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await worker


def test_unlisted_provider_error_code_is_logged_verbatim(caplog):
    import logging as _logging

    now = datetime(2026, 12, 21, 21, 14, 24, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    feed.accept(BTC_ACK, received_at=now)
    with caplog.at_level(_logging.WARNING, logger="parlay_bot.perpetuals.polybolt_twap"):
        feed.accept(
            {"op": "error", "code": "venue_specific_reason"},
            received_at=now)
    # The mapped bucket stays provider_error, but the venue's own code
    # must survive into the log: it is the only evidence that names
    # why the venue ended the subscription.
    assert feed.status(now=now)["last_error"] == "provider_error"
    assert "venue_specific_reason" in caplog.text


def test_non_string_provider_error_code_never_crashes_the_stream(caplog):
    import logging as _logging

    now = datetime(2026, 12, 21, 21, 14, 24, tzinfo=UTC)
    feed = stream()
    feed.accept({"op": "authed"}, received_at=now)
    with caplog.at_level(_logging.WARNING, logger="parlay_bot.perpetuals.polybolt_twap"):
        feed.accept({"op": "error", "code": 4201}, received_at=now)
    assert feed.status(now=now)["last_error"] == "provider_error"
    assert "provider_code=None" in caplog.text
