"""Desk feed relay — the Trading Desk's btc-15m-live calls land in
their own labeled store exactly once, HMAC-verified with the S4
scheme, are never written into the bot's own ledgers, and format into
the plain-words DM the operator reads. The Desk sender
(trading-desk/runner/desk_feed_sync.py) is pinned to the same signing
test vector asserted here, so both sides implement one scheme."""
import json

import pytest

from parlay_bot.perpetuals.desk_feed import (
    DeskRelayStore,
    apply_signed_desk_records,
    format_desk_call_message,
    validate_desk_payload,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import signed_line
from parlay_bot.storage.hot import SQLiteHotStore

KEY = "desk-feed-" + "test-key"
KW = {"secret": KEY}
WS = 1_796_364_900  # 2026-12-04 06:15:00 UTC = 1:15 AM ET

# Pinned signing vector: this exact payload + KEY must always produce
# this record_id / signature (the Desk sender's tests assert the same
# values against its own signing code).
VECTOR_RECORD_ID = \
    "a10b0fa43fe00d0befebd3ca2ca3028ec706cbfe7afd4436416372e48fcc5118"
VECTOR_SIG = \
    "913997b7d99b18f495737d6d92d31f8f9f30e8af0480ceebe3f5482f6ee9b33e"


def _payload(**over):
    payload = {
        "kind": "desk_call",
        "call_id": "btc-15m-live-1796364900-down",
        "lane": "btc-15m-live",
        "asset": "BTC",
        "window_start": WS,
        "window_end": WS + 900,
        "direction": "Down",
        "entry_price": 0.58,
        "mid_price": 0.575,
        "fired_at": "2026-12-04T01:17:00-05:00",
        "trigger": {"elapsed_at_trigger_s": 120,
                    "displacement_pct": -0.1402082301210211,
                    "feed": "ws"},
        "replay": False,
    }
    payload.update(over)
    return payload


def _relay(tmp_path):
    store = SQLiteHotStore(tmp_path / "desk-feed.sqlite")
    relay = DeskRelayStore(store)
    relay.initialize()
    return store, relay


def test_signing_vector_is_pinned():
    line = signed_line(KEY, _payload())
    envelope = json.loads(line)
    assert envelope["payload"]["record_id"] == VECTOR_RECORD_ID
    assert envelope["sig"] == VECTOR_SIG


def test_signed_call_lands_once_and_dedupes(tmp_path):
    _, relay = _relay(tmp_path)
    line = signed_line(KEY, _payload())
    first = apply_signed_desk_records([line], relay, **KW)
    assert [r["status"] for r in first] == ["inserted"]
    second = apply_signed_desk_records([line], relay, **KW)
    assert [r["status"] for r in second] == ["duplicate"]
    stored = relay.get_call("btc-15m-live-1796364900-down")
    assert stored is not None
    assert stored["direction"] == "Down"
    assert stored["entry_price"] == 0.58
    assert stored["window_start"] == WS
    assert stored["window_end"] == WS + 900
    assert len(relay.recent_calls()) == 1


def test_resigned_duplicate_cannot_double_land(tmp_path):
    _, relay = _relay(tmp_path)
    apply_signed_desk_records([signed_line(KEY, _payload())], relay, **KW)
    # Same call, different envelope bytes (an extra ignored field
    # changes the record_id): the call_id key still dedupes it.
    again = signed_line(KEY, _payload(sender_note="retry"))
    result = apply_signed_desk_records([again], relay, **KW)
    assert [r["status"] for r in result] == ["duplicate"]
    assert len(relay.recent_calls()) == 1


def test_bad_signature_and_bad_records_are_named(tmp_path):
    _, relay = _relay(tmp_path)
    line = signed_line(KEY, _payload())
    envelope = json.loads(line)
    envelope["sig"] = "0" * 64
    forged = json.dumps(envelope)
    wrong_lane = signed_line(KEY, _payload(lane="btc-15m-frozen"))
    results = apply_signed_desk_records(
        [forged, wrong_lane, "not json", line], relay, **KW)
    assert [r["status"] for r in results] == [
        "bad_signature", "error", "bad_record", "inserted"]


def test_validation_rejects_non_calls():
    with pytest.raises(ValueError):
        validate_desk_payload(_payload(kind="rejection"))
    with pytest.raises(ValueError):
        validate_desk_payload(_payload(window_end=WS + 300))
    with pytest.raises(ValueError):
        validate_desk_payload(_payload(direction="Sideways"))
    with pytest.raises(ValueError):
        validate_desk_payload(_payload(entry_price=None))


def test_relay_never_writes_bot_ledgers(tmp_path):
    store, relay = _relay(tmp_path)
    apply_signed_desk_records([signed_line(KEY, _payload())], relay, **KW)
    with store.connect() as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "rival_desk_relay_calls" in tables
    assert not any(name.startswith("rival_poly_trigger")
                   for name in tables)


def test_subscription_toggle_roundtrip(tmp_path):
    _, relay = _relay(tmp_path)
    assert relay.subscribed_user_ids() == []
    assert relay.toggle_subscription("42") is True
    assert relay.is_subscribed("42")
    assert relay.subscribed_user_ids() == ["42"]
    assert relay.toggle_subscription("42") is False
    assert not relay.is_subscribed("42")
    assert relay.subscribed_user_ids() == []


def test_message_is_plain_words_with_label(tmp_path):
    _, relay = _relay(tmp_path)
    apply_signed_desk_records([signed_line(KEY, _payload())], relay, **KW)
    text = format_desk_call_message(
        relay.get_call("btc-15m-live-1796364900-down"))
    assert "Trading Desk trigger lane" in text
    assert "Bitcoin (BTC), 15-minute window" in text
    assert "1:15 AM – 1:30 AM ET" in text
    assert "**Down**" in text
    assert "entry price **0.58**" in text
    assert "2 minutes into the window" in text
    assert "Not a RivaL model call" in text
    assert "btc-15m-live" not in text  # never only a lane code


def _lane_payload(lane, asset, ws, seconds, **over):
    payload = {
        "kind": "desk_call",
        "call_id": f"{lane}-{ws}-down",
        "lane": lane,
        "asset": asset,
        "window_start": ws,
        "window_end": ws + seconds,
        "direction": "Down",
        "entry_price": 0.76,
        "mid_price": 0.755,
        "fired_at": "2026-12-05T00:55:57-05:00",
        "trigger": {"elapsed_at_trigger_s": 58,
                    "displacement_pct": 0.1366, "feed": "ws"},
        "replay": False,
    }
    payload.update(over)
    return payload


def test_panel_call_reads_only_the_scopes_own_lane(tmp_path):
    _, relay = _relay(tmp_path)
    apply_signed_desk_records(
        [signed_line(KEY, _lane_payload("xrp-5m-live2", "XRP", WS, 300)),
         signed_line(KEY, _payload())], relay, **KW)
    call = relay.panel_call("XRP", 5, WS)
    assert call is not None
    assert call["lane"] == "xrp-5m-live2"
    assert call["label"] == "Desk Live 2 · 5-minute banded trigger"
    assert call["direction"] == "Down" and call["entry_price"] == 0.76
    assert call["elapsed_s"] == 58
    # Another scope's lane is never substituted, and a window with
    # no relayed call reads as no call.
    assert relay.panel_call("ETH", 5, WS) is None
    assert relay.panel_call("XRP", 5, WS + 300) is None


def test_panel_call_15m_requires_the_entry_band_stamp(tmp_path):
    _, relay = _relay(tmp_path)
    # The original btc-15m-live payload carries no band stamp: it is
    # stored for the record but is NOT a Live 2 panel call.
    apply_signed_desk_records([signed_line(KEY, _payload())], relay, **KW)
    assert relay.get_call("btc-15m-live-1796364900-down") is not None
    assert relay.panel_call("BTC", 15, WS) is None
    banded = _lane_payload(
        "eth-15m-live", "ETH", WS, 900, entry_band=[0.7, 0.9],
        trigger={"elapsed_at_trigger_s": 121,
                 "displacement_pct": 0.2057, "feed": "ws"})
    apply_signed_desk_records([signed_line(KEY, banded)], relay, **KW)
    call = relay.panel_call("ETH", 15, WS)
    assert call is not None and call["elapsed_s"] == 121
    assert "banded trigger" in call["label"]


def test_panel_call_60m_is_the_cap_only_lane(tmp_path):
    _, relay = _relay(tmp_path)
    apply_signed_desk_records(
        [signed_line(KEY, _lane_payload("btc-60m-live", "BTC", WS, 3600))],
        relay, **KW)
    call = relay.panel_call("BTC", 60, WS)
    assert call is not None
    assert call["label"] == "Desk live trigger · 0.90 cap only"


def test_validation_rejects_lane_mismatches():
    with pytest.raises(ValueError):
        validate_desk_payload(_lane_payload("btc-5m-live2", "ETH", WS, 300))
    with pytest.raises(ValueError):
        validate_desk_payload(_lane_payload("btc-5m-live2", "BTC", WS, 900))
    with pytest.raises(ValueError):
        validate_desk_payload(_lane_payload("btc-15m-frozen", "BTC", WS, 900))


def test_message_marks_replays(tmp_path):
    _, relay = _relay(tmp_path)
    apply_signed_desk_records(
        [signed_line(KEY, _payload(replay=True))], relay, **KW)
    text = format_desk_call_message(
        relay.get_call("btc-15m-live-1796364900-down"))
    assert "replay" in text.lower()
