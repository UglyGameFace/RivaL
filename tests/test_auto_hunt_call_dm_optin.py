"""Call-DM opt-in path (2026-12-24 fix): the Polymarket tier's DMs
carry the composed engine's calls and the PMUS target calls under
their own gates, but the subscribe / tier-toggle / status surface
stayed locked behind the retired forecast-alert gate
(``alerts_enabled=False`` in bot.py) and the GuidedHome buttons
answered "retired" without ever calling the service. The result in
production: the only subscriber's row sat enabled=0 with every tier
off, zero delivery attempts were ever made, and no tap available to
the owner could change that. These tests pin the repaired contract:
while either call-DM gate is live, the Polymarket opt-in works with
the retired gate still on; the forecast surfaces stay retired.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from parlay_bot.discord_app import auto_hunt
from parlay_bot.storage.hot import SQLiteHotStore


def run(coro):
    return asyncio.run(coro)


class _Channel:
    def __init__(self):
        self.sends = []
        self.id = 999

    async def send(self, *args, **kwargs):
        self.sends.append(kwargs.get("embed"))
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
    hot = SQLiteHotStore(tmp_path / "rival-hunt-optin.sqlite")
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
    """Stub for the dispatch quote recheck: both sides at
    0.50, so delivery proceeds."""

    async def market(self, asset, horizon, **kwargs):
        return _Notice()


def _service(store, channel, *, composed=True, target=False):
    """The production bot.py gate shape: retired forecast alerts,
    call-DM gates live."""
    user = _User(channel)
    service = auto_hunt.AutoHuntService(
        alerts_enabled=False, composed_dm_enabled=composed,
        target_dm_enabled=target,
        bot=_Bot({1001: user}), market=object(), quotes=object(),
        store=store,
    )
    service.polymarket = _FreshReader()
    return service, user


def test_polymarket_subscribe_works_with_retired_gate_when_call_dm_live(
        hunt_store):
    channel = _Channel()
    service, user = _service(hunt_store, channel)
    ok, message = run(service.subscribe(user, source="polymarket"))
    assert ok is True
    assert "call DMs" in message
    # The opt-in probe DM went out before anything was enabled.
    assert len(channel.sends) == 1
    assert hunt_store.enabled("1001") is True
    assert hunt_store.tiers("1001") == {
        "research": False, "qualified": False, "polymarket": True}


def test_forecast_subscribe_stays_retired(hunt_store):
    channel = _Channel()
    service, user = _service(hunt_store, channel)
    ok, message = run(service.subscribe(user, source="forecasts"))
    assert ok is False
    assert "retired" in message
    assert hunt_store.enabled("1001") is False
    assert channel.sends == []


def test_toggle_polymarket_works_research_and_qualified_stay_retired(
        hunt_store):
    channel = _Channel()
    service, _user = _service(hunt_store, channel)
    state, _ = run(service.toggle_tier(1001, "polymarket"))
    assert state is True
    assert hunt_store.enabled("1001") is True
    assert hunt_store.tiers("1001")["polymarket"] is True
    state, _ = run(service.toggle_tier(1001, "polymarket"))
    assert state is False
    assert hunt_store.tiers("1001")["polymarket"] is False
    # The retired tiers refuse at the service layer and write nothing:
    # the tiers row is byte-identical before and after each attempt.
    # (The research flag reads True here only because the store seeds
    # a first toggle from the legacy forecasts fallback — the same
    # documented seeding the tiers suite pins; with the forecast
    # gate retired that flag drives no delivery path.)
    before = hunt_store.tiers("1001")
    for tier in ("research", "qualified"):
        state, message = run(service.toggle_tier(1001, tier))
        assert state is False
        assert "retired" in message
        assert hunt_store.tiers("1001") == before


def test_target_gate_alone_unlocks_polymarket_optin(hunt_store):
    channel = _Channel()
    service, _user = _service(
        hunt_store, channel, composed=False, target=True)
    state, _ = run(service.toggle_tier(1001, "polymarket"))
    assert state is True
    assert hunt_store.tiers("1001")["polymarket"] is True


def test_no_call_dm_gate_keeps_the_whole_surface_retired(hunt_store):
    channel = _Channel()
    service, user = _service(
        hunt_store, channel, composed=False, target=False)
    ok, message = run(service.subscribe(user, source="polymarket"))
    assert ok is False and "retired" in message
    state, message = run(service.toggle_tier(1001, "polymarket"))
    assert state is False and "retired" in message
    assert run(service.status(1001)).startswith(
        "OFF • Auto-Hunt delivery retired")
    assert hunt_store.enabled("1001") is False
    assert channel.sends == []


def test_status_renders_store_state_when_call_dm_live(hunt_store):
    channel = _Channel()
    service, user = _service(hunt_store, channel)
    ok, _ = run(service.subscribe(user, source="polymarket"))
    assert ok is True
    text = run(service.status(1001))
    assert text.startswith("ON • ")
    assert "Polymarket on" in text


def test_market_preferences_writable_retired_toggles_stay_locked(
        hunt_store):
    channel = _Channel()
    service, _user = _service(hunt_store, channel)
    prefs = run(service.update_preference(
        1001, "assets", ("BTC", "ETH", "SOL", "XRP")))
    assert prefs["assets"] == ("BTC", "ETH", "SOL", "XRP")
    prefs = run(service.update_preference(
        1001, "horizons", (5, 15, 60)))
    assert prefs["horizons"] == (5, 15, 60)
    for field in ("direction_changes", "live_shifts"):
        with pytest.raises(ValueError):
            run(service.update_preference(1001, field, 1))


def test_end_to_end_subscribed_via_service_receives_call_dm(hunt_store):
    """The production defect, end to end: with bot.py's exact gate
    shape (alerts retired, composed DMs live), a user who opts in
    through the service actually receives the next call DM."""
    channel = _Channel()
    service, user = _service(hunt_store, channel)
    ok, _ = run(service.subscribe(user, source="polymarket"))
    assert ok is True
    assert len(channel.sends) == 1  # the opt-in probe only
    # Prime the discovery watermark, then a fresh call lands.
    assert run(service.composed_call_cycle()) == 0
    now = datetime.now(UTC)
    opened = int(now.timestamp()) - 60
    with hunt_store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (slug, asset, horizon, trigger_direction, entry_price,
                probability_up, decided_at, state_detail, decision)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (f"eth-updown-5m-{opened}", "ETH", 5, "DOWN", 0.68, 0.31,
             (now - timedelta(seconds=20)).isoformat(),
             "composite_primary:no_oracle_reference:stream_not_ready",
             "agree"),
        )
    assert run(service.composed_call_cycle()) == 1
    assert len(channel.sends) == 2
    embed = channel.sends[1]
    assert "ETH" in embed.title and "DOWN" in embed.title
    with hunt_store.store.connect() as conn:
        rows = conn.execute(
            "SELECT state, venue, forecast_key FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchall()
    assert [(r["state"], r["venue"]) for r in rows] == [
        ("sent", "polymarket")]
    assert rows[0]["forecast_key"].startswith("composed|")
