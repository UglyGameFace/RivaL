"""PolyBolt spot (Pyth) shadow reference: envelope + recorder tests."""
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals.polybolt_spot import (
    CHANNEL,
    PROVIDER,
    PolyBoltSpot,
    SpotReferenceRecorder,
    SpotTick,
)
from parlay_bot.storage.hot import SQLiteHotStore


def stream():
    return PolyBoltSpot(
        api_key="key", secret="secret", passphrase="passphrase"
    )


def snapshot(now, *, source=PROVIDER, symbol="btcusd", seq=1):
    points = []
    for n in range(6):
        ts = now - timedelta(seconds=60 - n * 10)
        points.append({
            "timestamp": int(ts.timestamp() * 1000),
            "full_accuracy_value": str(65000 + n * 3),
        })
    return {
        "v": 1, "channel": CHANNEL, "seq": seq, "snapshot": True,
        "payload": {"symbol": symbol, "source": source,
                    "data": points},
    }


def live_frame(now, *, source=PROVIDER, symbol="btcusd", seq=2,
               price="65100.5"):
    return {
        "v": 1, "channel": CHANNEL, "seq": seq,
        "payload": {
            "symbol": symbol, "source": source,
            "timestamp": int(now.timestamp() * 1000),
            "full_accuracy_value": price,
        },
    }


def test_auth_frame_has_clob_creds_and_no_chainlink_key():
    frame = stream()._auth_frame()
    assert frame["op"] == "auth"
    assert frame["auth"] == {
        "apiKey": "key", "secret": "secret",
        "passphrase": "passphrase",
    }
    # The whole point of this connection: it must stay key-free so
    # the TWAP connection's Chainlink entitlement state is its own.
    assert "chainlink_api_key" not in frame
    assert "chainlinkApiKey" not in frame


def test_subscribe_frame_pins_pyth_spot_for_all_assets():
    frame = stream()._subscribe_frame()
    subs = frame["subscriptions"]
    assert len(subs) == 4
    for sub in subs:
        assert sub["channel"] == "price.crypto"
        assert sub["filter"]["provider"] == "pyth"
        # Spot channel: no TWAP window may ride along.
        assert "window_seconds" not in sub["filter"]
    assert {s["filter"]["symbol"] for s in subs} == {
        "btcusd", "ethusd", "solusd", "xrpusd",
    }


def test_accept_ingests_pyth_snapshot_and_live_frames():
    now = datetime.now(UTC)
    client = stream()
    assert client.accept({"op": "authed"}, received_at=now) == 0
    assert client.accept(
        {"op": "subscribed", "channel": CHANNEL}, received_at=now
    ) == 0
    assert client.accept(snapshot(now), received_at=now) == 6
    tick = client.latest("BTC")
    assert tick is not None
    assert tick.price == pytest.approx(65015.0)
    assert client.accept(live_frame(now), received_at=now) == 1
    assert client.latest("BTC").price == pytest.approx(65100.5)
    status = client.status(now=now)
    assert status["provider"] == "pyth"
    assert status["model_approved"] is False
    assert status["accepted_spot_samples"] == 7


def test_accept_ignores_other_providers_frames():
    now = datetime.now(UTC)
    client = stream()
    client.accept({"op": "authed"}, received_at=now)
    client.accept(
        {"op": "subscribed", "channel": CHANNEL}, received_at=now
    )
    assert client.accept(
        snapshot(now, source="binance"), received_at=now
    ) == 0
    assert client.latest("BTC") is None


def test_sequence_gap_clears_ticks():
    now = datetime.now(UTC)
    client = stream()
    client.accept({"op": "authed"}, received_at=now)
    client.accept(
        {"op": "subscribed", "channel": CHANNEL}, received_at=now
    )
    client.accept(snapshot(now), received_at=now)
    assert client.latest("BTC") is not None
    client.accept(live_frame(now, seq=9), received_at=now)
    assert client.latest("BTC") is None


def test_unconfigured_stream_reports_not_configured():
    client = PolyBoltSpot(api_key=None, secret=None, passphrase=None)
    assert client.configured is False
    assert client.status()["valid_spot_live"] is False


def test_recorder_persists_throttled_pyth_rows(tmp_path):
    store = SQLiteHotStore(str(tmp_path / "hot.sqlite"))
    recorder = SpotReferenceRecorder(store, throttle_seconds=10)
    now = datetime.now(UTC)
    tick = SpotTick(
        asset="BTC", observed_at=now, received_at=now,
        price=65000.0, receipt_sha256="a" * 64,
    )
    recorder.note(tick)
    assert recorder.flush() == 1
    # Inside the throttle window nothing more is written.
    recorder.note(SpotTick(
        asset="BTC", observed_at=now + timedelta(seconds=5),
        received_at=now + timedelta(seconds=5),
        price=65010.0, receipt_sha256="b" * 64,
    ))
    assert recorder.flush() == 0
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT venue, asset, value FROM "
            "rival_spot_reference_ticks"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["venue"] == "polybolt-pyth"
    assert row["asset"] == "BTC"
    assert row["value"] == pytest.approx(65000.0)


def test_recorder_drops_stale_ticks():
    store = SQLiteHotStore(":memory:")
    recorder = SpotReferenceRecorder(store, throttle_seconds=10)
    now = datetime.now(UTC)
    recorder.note(SpotTick(
        asset="ETH", observed_at=now - timedelta(minutes=10),
        received_at=now, price=3000.0, receipt_sha256="c" * 64,
    ))
    assert recorder.flush() == 0


def test_bot_wiring_uses_the_dedicated_attribute():
    # Regression (2026-12-30): the recorder was first wired to
    # self.spot_reference, an attribute the composite engine already
    # owns -- its later assignment silently replaced the recorder,
    # so the flush loop never reached it and no table was created.
    # The spot recorder must live on its own attribute end to end.
    from pathlib import Path
    bot_src = (
        Path(__file__).resolve().parents[1]
        / "src" / "parlay_bot" / "discord_app" / "bot.py"
    ).read_text()
    assert "self.spot_ref_recorder = SpotReferenceRecorder(" in bot_src
    assert "tick_sink = self.spot_ref_recorder.note" in bot_src
    assert "to_thread(self.spot_ref_recorder.flush)" in bot_src
    assert "self.spot_reference = SpotReferenceRecorder(" not in bot_src
