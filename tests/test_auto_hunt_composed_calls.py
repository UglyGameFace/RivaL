"""Composed-call DM signals (2026-12-24): the Auto-Hunt polymarket
tier's DMs carry the composed engine's own calls — never the
market-notice scan — through the hunt store's existing
claim/finish exactly-once machinery, preferences, tiers and caps.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app import auto_hunt
from parlay_bot.storage.hot import SQLiteHotStore


def run(coro):
    return asyncio.run(coro)


class _Channel:
    def __init__(self):
        self.sends = []
        self.views = []
        self.id = 999

    async def send(self, *args, **kwargs):
        self.sends.append(kwargs.get("embed"))
        self.views.append(kwargs.get("view"))
        return SimpleNamespace(id=1000 + len(self.sends))


class _User:
    def __init__(self, channel):
        self.dm_channel = channel
        self.id = 1001

    async def create_dm(self):
        return self.dm_channel


class _Bot:
    def __init__(self, users):
        self._users = users

    def get_user(self, user_id):
        return self._users.get(int(user_id))

    async def fetch_user(self, user_id):
        return self._users.get(int(user_id))


@pytest.fixture
def hunt_store(tmp_path):
    hot = SQLiteHotStore(tmp_path / "rival-hunt-composed.sqlite")
    hot.initialize()
    store = auto_hunt.AutoHuntStore(hot)
    store.initialize()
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
    return store


class _Notice:
    def __init__(self, up_ask=0.50, down_ask=0.50):
        self.up_ask = up_ask
        self.down_ask = down_ask


class _FreshReader:
    """The dispatch quote recheck's reader, stubbed: every
    market quotes both sides at the configured asks (default
    0.50 — under the cap and below every fixture's model
    probability for its side), so delivery proceeds unless a
    test configures a stale quote."""

    def __init__(self, notice=None):
        self._notice = notice if notice is not None else _Notice()

    async def market(self, asset, horizon, **kwargs):
        return self._notice


class _DeadReader:
    """The recheck's reader with no readable market at all."""

    async def market(self, asset, horizon, **kwargs):
        return None


def _service(store, channels, *, alerts=True, composed=True):
    users = {uid: _User(ch) for uid, ch in channels.items()}
    service = auto_hunt.AutoHuntService(
        alerts_enabled=alerts, composed_dm_enabled=composed,
        bot=_Bot(users), market=object(), quotes=object(), store=store,
    )
    service.polymarket = _FreshReader()
    return service


def _subscribe_poly(store, user_id, *, now=None, **prefs):
    now = now or datetime.now(UTC)
    assert store.subscribe(user_id, now=now - timedelta(minutes=5))
    store.set_tier(user_id, "polymarket", True)
    for field, value in prefs.items():
        store.set_preference(user_id, field, value)


def _insert_call(store, *, asset="ETH", horizon=5, direction="DOWN",
                 entry=0.68, probability=0.31, decided_ago=20,
                 opened_ago=60, state_detail="composite_primary:"
                 "no_oracle_reference:stream_not_ready",
                 decision="agree"):
    now = datetime.now(UTC)
    opened = int(now.timestamp()) - opened_ago
    slug = f"{asset.lower()}-updown-{horizon}m-{opened}"
    with store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (slug, asset, horizon, trigger_direction, entry_price,
                probability_up, decided_at, state_detail, decision)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (slug, asset, horizon, direction, entry, probability,
             (now - timedelta(seconds=decided_ago)).isoformat(),
             state_detail, decision),
        )
    return slug


def test_call_dm_fires_once_per_subscriber_and_call(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    # First pass primes the discovery watermark; nothing is sent.
    assert run(service.composed_call_cycle()) == 0
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 1
    assert len(channel.sends) == 1
    # Exactly-once: later passes never re-deliver the same call.
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 1
    embed = channel.sends[0]
    assert "ETH" in embed.title and "DOWN" in embed.title
    assert "$0.68/share" in embed.description
    # Composed window-call DMs keep their review buttons — the
    # no-buttons rule is for price-target DMs only (2026-12-24).
    assert isinstance(channel.views[0], auto_hunt.AutoHuntActions)
    with hunt_store.store.connect() as conn:
        rows = conn.execute(
            "SELECT state, venue FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchall()
    assert [(r["state"], r["venue"]) for r in rows] == [
        ("sent", "polymarket")]


def test_watermark_never_replays_history(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    _insert_call(hunt_store)  # decided before the service ever polled
    assert run(service.composed_call_cycle()) == 0
    assert channel.sends == []


def test_fresh_call_delivered_on_the_next_poll(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store, decided_ago=20)
    # One poll discovers and delivers it — no window-boundary wait.
    assert run(service.composed_call_cycle()) == 1


def test_free_price_mark_only_on_composite_calls(hunt_store):
    free_channel, primary_channel = _Channel(), _Channel()
    service = _service(
        hunt_store, {1001: free_channel, 1002: primary_channel},
        alerts=False)
    _subscribe_poly(hunt_store, "1001")
    _subscribe_poly(hunt_store, "1002")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store, asset="ETH")
    assert run(service.composed_call_cycle()) == 2
    assert "free exchange prices" in free_channel.sends[0].description
    # Rewind the shared per-user claim cooldown so the second call
    # can be delivered inside the same test.
    with hunt_store.store.connect() as conn:
        conn.execute(
            "UPDATE rival_hunt_subscriptions SET last_sent_at=?",
            ((datetime.now(UTC) - timedelta(seconds=121)).isoformat(),))
    # A primary agree (the official feed's own call) carries no mark.
    _insert_call(
        hunt_store, asset="SOL", direction="UP", entry=0.63,
        probability=0.66, state_detail="ok")
    assert run(service.composed_call_cycle()) == 2
    assert "free exchange prices" not in (
        primary_channel.sends[-1].description)
    assert "SOL" in primary_channel.sends[-1].title


def test_preference_filters_each_suppress(hunt_store):
    channels = {uid: _Channel() for uid in range(1001, 1008)}
    service = _service(hunt_store, channels, alerts=False)
    _subscribe_poly(hunt_store, "1001", assets=("BTC",))       # asset off
    _subscribe_poly(hunt_store, "1002", horizons=("5",))       # horizon off
    _subscribe_poly(hunt_store, "1003", side="up")             # side off
    _subscribe_poly(hunt_store, "1004", max_ask_pct=50)        # price cap
    _subscribe_poly(hunt_store, "1005", min_remaining_seconds=300)
    _subscribe_poly(hunt_store, "1006")                        # control
    _subscribe_poly(hunt_store, "1007")
    hunt_store.set_tier("1007", "polymarket", False)           # tier off
    assert run(service.composed_call_cycle()) == 0  # prime
    # ETH 15m DOWN @ 0.68, ~240 s left in the window.
    _insert_call(hunt_store, asset="ETH", horizon=15, opened_ago=660)
    assert run(service.composed_call_cycle()) == 1
    for uid, channel in channels.items():
        expected = 1 if uid == 1006 else 0
        assert len(channel.sends) == expected, uid


def test_daily_cap_suppresses(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    now = datetime.now(UTC)
    for index in range(12):  # the default polymarket daily cap
        watch = auto_hunt.HuntCandidate(
            asset="BTC", horizon=5, venue="polymarket",
            issued=now - timedelta(minutes=30, seconds=index),
            expires=now + timedelta(minutes=30),
            probability_up=0.6, bid=None, ask=None, quote_at=now,
            engine="history", model_version=f"fill-{index}")
        assert hunt_store.claim(
            "1001", watch, now=now, apply_cooldown=False)
        hunt_store.finish("1001", watch, sent=True,
                          message_id=f"fill-{index}")
    assert hunt_store.count_sent_today("1001", "polymarket", now) == 12
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert channel.sends == []


def test_window_closed_call_never_dms(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    # Window opened 6 minutes ago on a 5-minute horizon: closed.
    _insert_call(hunt_store, opened_ago=360, decided_ago=30)
    assert run(service.composed_call_cycle()) == 0
    assert channel.sends == []
    with hunt_store.store.connect() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchone()
    assert rows["n"] == 0


def test_notice_pipeline_no_longer_dms(hunt_store, monkeypatch):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=True)
    _subscribe_poly(hunt_store, "1001")
    now = datetime.now(UTC)
    from parlay_bot.discord_app.polymarket_watch import PolymarketNotice
    notice = PolymarketNotice(
        asset="BTC", horizon=5, issued=now,
        expires=now + timedelta(minutes=4), slug="btc-updown-5m-1",
        up_ask=0.55, down_ask=0.45, quote_at=now)
    monkeypatch.setattr(
        auto_hunt.PolymarketReader, "active",
        AsyncMock(return_value=[notice]))
    # A fresh notice is available and the tier is on — and still no
    # DM: notices are not a DM source any more.
    assert run(service.cycle(scope="polymarket")) == 0
    assert channel.sends == []


def test_composed_dm_gate_off_suppresses_both_paths(hunt_store):
    channel = _Channel()
    service = _service(
        hunt_store, {1001: channel}, alerts=True, composed=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert run(service.cycle(scope="polymarket")) == 0
    assert channel.sends == []


def test_cooldown_is_per_scope_not_per_user(hunt_store):
    # 2026-12-30 delivery fix: the cooldown throttles a market
    # scope, not the user. A call in another scope inside the
    # window sends at once; a second call in the SAME scope
    # defers — pending, not dropped — until that scope's
    # cooldown passes.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store, asset="ETH")
    assert run(service.composed_call_cycle()) == 1
    # A different scope, seconds later: no throttle.
    _insert_call(hunt_store, asset="SOL", direction="UP", entry=0.63,
                 probability=0.66)
    assert run(service.composed_call_cycle()) == 1
    assert "SOL" in channel.sends[-1].title
    # The same scope as the first call, inside its cooldown:
    # deferred, still pending.
    _insert_call(hunt_store, asset="ETH", opened_ago=30)
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 2
    # Age the scope's last claim past the cooldown: it delivers.
    with hunt_store.store.connect() as conn:
        conn.execute(
            "UPDATE rival_hunt_delivery SET attempted_at=? "
            "WHERE user_id='1001' AND asset='ETH'",
            ((datetime.now(UTC) - timedelta(seconds=121)).isoformat(),))
    assert run(service.composed_call_cycle()) == 1
    assert "ETH" in channel.sends[-1].title


def _set_holder(store, scope, holder):
    with store.store.connect() as conn:
        conn.execute(
            "UPDATE rival_poly_tournament_slots "
            "SET holder_engine_id=? WHERE scope_key=?",
            (holder, scope))


def test_call_dm_suppressed_and_counted_when_slot_not_held(
        hunt_store):
    # 2026-12-30 delivery-path fix: a composed call DM is a
    # qualified alert only while the composed engine holds the
    # scope's tournament slot. An empty or foreign-held slot
    # suppresses the alert and the suppression is counted.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _set_holder(hunt_store, "ETH:5", None)
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 0
    assert hunt_store.blocked_counts() == {"slot_not_held": 1}
    _set_holder(hunt_store, "ETH:5", "some-other-engine")
    _insert_call(hunt_store, opened_ago=30)
    assert run(service.composed_call_cycle()) == 0
    assert hunt_store.blocked_counts() == {"slot_not_held": 2}
    with hunt_store.store.connect() as conn:
        holders = [row["holder"] for row in conn.execute(
            "SELECT holder FROM rival_hunt_blocked "
            "ORDER BY rowid").fetchall()]
    assert holders == [None, "some-other-engine"]
    # Restoring the composed holder lets the next call through.
    _set_holder(hunt_store, "ETH:5",
                "polymarket-composed-engine-v1")
    _insert_call(hunt_store, opened_ago=10)
    assert run(service.composed_call_cycle()) == 1
    assert len(channel.sends) == 1


def test_cooldown_decline_is_counted_once_per_user_and_call(
        hunt_store):
    now = datetime.now(UTC)
    _subscribe_poly(hunt_store, "1001", now=now)
    # A first claim in the ETH:5 scope lands at `now`; a second
    # call in the same scope inside the cooldown is declined.
    first_slug = _insert_call(hunt_store)
    first = auto_hunt._composed_candidate_from_row({
        "slug": first_slug, "asset": "ETH", "horizon": 5,
        "trigger_direction": "DOWN", "entry_price": 0.68,
        "probability_up": 0.31, "decided_at": now.isoformat(),
        "state_detail": "composite_primary:x"})
    assert first is not None
    assert hunt_store.claim("1001", first, now=now) is True
    slug = _insert_call(hunt_store, opened_ago=30)
    candidate = auto_hunt._composed_candidate_from_row({
        "slug": slug, "asset": "ETH", "horizon": 5,
        "trigger_direction": "DOWN", "entry_price": 0.68,
        "probability_up": 0.31, "decided_at": now.isoformat(),
        "state_detail": "composite_primary:x"})
    assert candidate is not None
    assert hunt_store.claim("1001", candidate, now=now) is False
    assert hunt_store.blocked_counts() == {"cooldown": 1}
    # A retry inside the same cooldown is the same blocked
    # delivery, not a new one.
    assert hunt_store.claim("1001", candidate, now=now) is False
    assert hunt_store.blocked_counts() == {"cooldown": 1}


def test_stale_quote_over_cap_suppresses_and_counts(hunt_store):
    # The dispatch recheck: the live DOWN ask is 0.80, above the
    # entry cap the call was issued under — the DM waits, and
    # the suppression is counted, not silent.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    service.polymarket = _FreshReader(
        _Notice(up_ask=0.50, down_ask=0.80))
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 0
    assert hunt_store.blocked_counts() == {"stale_quote": 1}


def test_evaporated_edge_suppresses_and_counts(hunt_store):
    # Under the cap is not enough: at a 0.70 ask the market
    # charges more than the model's own 0.69 probability for
    # the DOWN side — the claimed edge is gone, so the DM waits.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    service.polymarket = _FreshReader(
        _Notice(up_ask=0.50, down_ask=0.70))
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 0
    assert hunt_store.blocked_counts() == {"stale_quote": 1}


def test_unreadable_quote_suppresses_and_counts(hunt_store):
    # Nothing is sent from a guessed state: with no readable
    # market the pass suppresses the call and counts it.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    service.polymarket = _DeadReader()
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 0
    assert hunt_store.blocked_counts() == {"quote_unavailable": 1}


def test_undelivered_call_is_counted_at_expiry(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    now = datetime.now(UTC)
    assert service._poll_composed_calls(now) == []  # prime
    _insert_call(hunt_store)
    pending = service._poll_composed_calls(now)
    assert len(pending) == 1
    later = now + timedelta(seconds=400)
    assert service._poll_composed_calls(later) == []
    assert hunt_store.blocked_counts() == {
        "expired_undelivered": 1}


# ---- the authoritative call record's dispatch side (part 2) -----

def _call_record(store, *, asset="ETH", horizon=5):
    with store.store.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM rival_call_record "
            "WHERE asset=? AND horizon=?",
            (asset, horizon)).fetchall()
    assert len(rows) == 1
    return rows[0]


def test_sent_dm_is_noted_on_the_call_record(hunt_store):
    # A delivered DM lands on the window's record: the Desk
    # reads dispatch state from the record, so a send it
    # cannot see there did not happen as far as the surface
    # is concerned. The decision side (holder, state) belongs
    # to the tournament sweep and stays empty here.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 1
    record = _call_record(hunt_store)
    assert record["sent_count"] == 1
    assert record["first_sent_at"] is not None
    assert record["holder_engine_id"] is None
    assert record["blocked_reasons_json"] is None


def test_stale_quote_block_is_noted_on_the_call_record(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    service.polymarket = _FreshReader(
        _Notice(up_ask=0.50, down_ask=0.80))
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    record = _call_record(hunt_store)
    assert record["sent_count"] == 0
    assert json.loads(record["blocked_reasons_json"]) == {
        "stale_quote": 1}


def test_slot_block_is_noted_on_the_call_record(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _set_holder(hunt_store, "ETH:5", None)
    _insert_call(hunt_store)
    assert run(service.composed_call_cycle()) == 0
    record = _call_record(hunt_store)
    assert record["sent_count"] == 0
    assert json.loads(record["blocked_reasons_json"]) == {
        "slot_not_held": 1}


# ---- the DM gate reads the holder from the call record (part 4) --

def _record_holder(store, holder):
    """Write the authoritative record's holder for the window
    of the most recently inserted composed call."""
    with store.store.connect() as conn:
        slug = conn.execute(
            "SELECT slug FROM rival_poly_composed_decisions "
            "ORDER BY id DESC LIMIT 1").fetchone()["slug"]
        asset, horizon = conn.execute(
            "SELECT asset, horizon FROM "
            "rival_poly_composed_decisions "
            "ORDER BY id DESC LIMIT 1").fetchone()
        window_start = int(slug.rsplit("-", 1)[1])
        conn.execute(
            """INSERT INTO rival_call_record
               (venue, asset, horizon, window_start, slug,
                holder_engine_id, updated_at)
               VALUES ('polymarket', ?, ?, ?, ?, ?, ?)""",
            (asset, horizon, window_start, slug, holder,
             datetime.now(UTC).isoformat()))


def test_gate_follows_the_record_over_the_slots_table(hunt_store):
    # The slots table says the composed engine holds ETH:5
    # (the fixture default), but the record for this call's
    # window — resolved as of the window's open — names
    # another holder: the DM is suppressed. A promotion after
    # the window opened does not qualify its calls.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _insert_call(hunt_store)
    _record_holder(hunt_store, "some-other-engine")
    assert run(service.composed_call_cycle()) == 0
    assert len(channel.sends) == 0
    assert hunt_store.blocked_counts() == {"slot_not_held": 1}


def test_gate_follows_the_record_when_slots_table_is_empty(
        hunt_store):
    # The reverse: the slot is empty NOW, but the composed
    # engine held it when this window opened — the record
    # qualifies the call and the DM goes out.
    channel = _Channel()
    service = _service(hunt_store, {1001: channel}, alerts=False)
    _subscribe_poly(hunt_store, "1001")
    assert run(service.composed_call_cycle()) == 0  # prime
    _set_holder(hunt_store, "ETH:5", None)
    _insert_call(hunt_store)
    _record_holder(hunt_store, auto_hunt.COMPOSED_ENGINE_MODEL)
    assert run(service.composed_call_cycle()) == 1
    assert len(channel.sends) == 1
