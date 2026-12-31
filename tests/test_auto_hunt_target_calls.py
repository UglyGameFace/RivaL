"""Price-target call DM signals (2026-12-24): the Auto-Hunt
polymarket tier's DMs also carry the PMUS price-target family's
own calls — never the killed up/down or weather families — through
the hunt store's existing claim/finish exactly-once machinery,
preferences, tiers and the SHARED polymarket daily cap, under a
gate independent of the composed-call gate.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from parlay_bot.discord_app import auto_hunt
from parlay_bot.storage.hot import SQLiteHotStore

TARGET_MODEL = "pmus-target-baseline-v1"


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
    hot = SQLiteHotStore(tmp_path / "rival-hunt-target.sqlite")
    hot.initialize()
    store = auto_hunt.AutoHuntStore(hot)
    store.initialize()
    with hot.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_pmus_target_markets (
                   market_key INTEGER PRIMARY KEY,
                   slug TEXT, asset TEXT, title TEXT,
                   direction TEXT, strike REAL,
                   window_start TEXT, window_end TEXT,
                   family TEXT)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_pmus_target_calls (
                   call_id INTEGER PRIMARY KEY AUTOINCREMENT,
                   market_key INTEGER, model TEXT, issued_at TEXT,
                   direction TEXT, probability REAL,
                   market_price_at_issue REAL, strike REAL)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS
               rival_pmus_target_grades (
                   call_id INTEGER PRIMARY KEY,
                   market_key INTEGER, graded_at TEXT,
                   venue_result TEXT, outcome TEXT)""")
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


def _service(store, channels, *, alerts=False, composed=True, target=True):
    users = {uid: _User(ch) for uid, ch in channels.items()}
    service = auto_hunt.AutoHuntService(
        alerts_enabled=alerts, composed_dm_enabled=composed,
        target_dm_enabled=target,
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


def _insert_market(store, *, key=1, asset="SOL", slug=None,
                   title="Will SOL hit $65 by Dec 25?",
                   barrier="up", strike=65.0, ends_in=timedelta(days=1),
                   family="crypto_targets"):
    now = datetime.now(UTC)
    slug = slug or f"{asset.lower()}-target-{key}"
    with store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_pmus_target_markets
               (market_key, slug, asset, title, direction, strike,
                window_start, window_end, family)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (key, slug, asset, title, barrier, strike,
             (now - timedelta(days=1)).isoformat(),
             (now + ends_in).isoformat(), family),
        )
    return slug


def _insert_target_call(store, *, market_key=1, side="no",
                        yes_price=0.08, probability=0.93,
                        model=TARGET_MODEL, issued_ago=60,
                        strike=65.0):
    now = datetime.now(UTC)
    with store.store.connect() as conn:
        cursor = conn.execute(
            """INSERT INTO rival_pmus_target_calls
               (market_key, model, issued_at, direction, probability,
                market_price_at_issue, strike)
               VALUES (?,?,?,?,?,?,?)""",
            (market_key, model,
             (now - timedelta(seconds=issued_ago)).isoformat(),
             side, probability, yes_price, strike),
        )
        return cursor.lastrowid


def _rewind_cooldown(store, user_id="1001"):
    with store.store.connect() as conn:
        conn.execute(
            "UPDATE rival_hunt_subscriptions SET last_sent_at=? "
            "WHERE user_id=?",
            ((datetime.now(UTC) - timedelta(seconds=121)).isoformat(),
             user_id))


def test_target_dm_fires_once_per_subscriber_and_call(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    # First pass primes the discovery watermark; nothing is sent.
    assert run(service.target_call_cycle()) == 0
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 1
    assert len(channel.sends) == 1
    # Exactly-once: later passes never re-deliver the same call.
    assert run(service.target_call_cycle()) == 0
    assert len(channel.sends) == 1
    embed = channel.sends[0]
    assert "SOL" in embed.title and "NO" in embed.title
    # The No side's entry: 1 - 0.08 Yes price = $0.92/share.
    assert "$0.92/share" in embed.description
    assert "Will SOL hit $65 by Dec 25?" in embed.description
    assert "Market ends" in embed.description
    # The free-price line belongs to composite window calls only.
    assert "free exchange prices" not in embed.description
    with hunt_store.store.connect() as conn:
        rows = conn.execute(
            "SELECT state, venue, horizon FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchall()
    # venue polymarket (shared cap budget); horizon 0 = date-level.
    assert [(r["state"], r["venue"], r["horizon"]) for r in rows] == [
        ("sent", "polymarket", 0)]


def test_watermark_never_replays_history(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    _insert_target_call(hunt_store)  # issued before the first poll
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []


def test_ended_market_never_dms(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store, ends_in=timedelta(hours=-1))
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store, issued_ago=7200)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []
    with hunt_store.store.connect() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchone()
    assert rows["n"] == 0


def test_killed_families_never_dm(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store, key=1)
    # A market row outside the targets family, carrying a call
    # under the target model: the family predicate must hide it.
    _insert_market(hunt_store, key=2, asset="ETH", family="weather")
    assert run(service.target_call_cycle()) == 0  # prime
    # Calls written by the killed families' models into this
    # ledger shape must never become candidates.
    _insert_target_call(hunt_store, market_key=1,
                        model="pmus-baseline-v1")
    _insert_target_call(hunt_store, market_key=1,
                        model="pmus-weather-baseline-v1")
    # The target model on a non-target-family market: still silent.
    _insert_target_call(hunt_store, market_key=2)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []
    # The genuine target call on the genuine target market DMs.
    _insert_target_call(hunt_store, market_key=1)
    assert run(service.target_call_cycle()) == 1
    assert len(channel.sends) == 1


def test_preference_mapping_asset_horizon_side(hunt_store):
    channels = {uid: _Channel() for uid in range(1001, 1005)}
    service = _service(hunt_store, channels)
    _subscribe_poly(hunt_store, "1001", assets=("BTC",))    # asset off
    _subscribe_poly(hunt_store, "1002", horizons=("5",))    # no filter
    _subscribe_poly(hunt_store, "1003", side="up")          # YES only
    _subscribe_poly(hunt_store, "1004")                     # control
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0  # prime
    # A NO call: 1002's window-horizon pick must NOT suppress a
    # date-level call; 1003's side pick must.
    _insert_target_call(hunt_store, side="no")
    assert run(service.target_call_cycle()) == 2
    assert len(channels[1001].sends) == 0
    assert len(channels[1002].sends) == 1
    assert len(channels[1003].sends) == 0
    assert len(channels[1004].sends) == 1
    # A YES call flips the side pick: 1003 receives it, and the
    # side="down" reading is pinned by the NO result above.
    _insert_target_call(hunt_store, side="yes", yes_price=0.40,
                        probability=0.44)
    _rewind_cooldown(hunt_store, "1002")
    _rewind_cooldown(hunt_store, "1004")
    assert run(service.target_call_cycle()) == 3
    assert len(channels[1003].sends) == 1
    assert "YES" in channels[1003].sends[0].title


def test_ask_cap_applies_to_the_called_side(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001", max_ask_pct=50)
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0  # prime
    # NO call whose Yes price is 0.04: the No side costs 0.96 —
    # over the 50% cap even though the recorded Yes price is low.
    _insert_target_call(hunt_store, side="no", yes_price=0.04,
                        probability=0.97)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []
    # A YES call at 0.40 is under the cap and delivers.
    _insert_target_call(hunt_store, side="yes", yes_price=0.40,
                        probability=0.44)
    assert run(service.target_call_cycle()) == 1
    assert "$0.40/share" in channel.sends[0].description


def test_tier_off_suppresses(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    hunt_store.set_tier("1001", "polymarket", False)
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []


def test_daily_cap_is_shared_with_window_calls(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    now = datetime.now(UTC)
    # Fill the shared polymarket budget the way window-call
    # deliveries fill it: sent delivery rows with venue
    # 'polymarket'. The default cap is 12.
    for index in range(12):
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
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []


def test_target_gate_off_silent_and_independent(hunt_store):
    channel = _Channel()
    service = _service(
        hunt_store, {1001: channel}, composed=True, target=False)
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 0
    assert channel.sends == []
    # The composed path is untouched by the target gate: prime,
    # insert a composed agree, and it still delivers.
    assert run(service.composed_call_cycle()) == 0  # prime
    now = datetime.now(UTC)
    opened = int(now.timestamp()) - 60
    with hunt_store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (slug, asset, horizon, trigger_direction, entry_price,
                probability_up, decided_at, state_detail, decision)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (f"eth-updown-5m-{opened}", "ETH", 5, "DOWN", 0.68, 0.31,
             (now - timedelta(seconds=20)).isoformat(), "ok", "agree"))
    assert run(service.composed_call_cycle()) == 1
    assert len(channel.sends) == 1


def test_composed_gate_off_does_not_block_targets(hunt_store):
    channel = _Channel()
    service = _service(
        hunt_store, {1001: channel}, composed=False, target=True)
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 1
    assert len(channel.sends) == 1


def test_fallback_market_line_without_title(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store, asset="BTC", title=None, barrier="up",
                   strike=42500.0)
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store, side="yes", yes_price=0.30,
                        probability=0.36, strike=42500.0)
    assert run(service.target_call_cycle()) == 1
    description = channel.sends[0].description
    assert "touch" in description and "$42,500" in description
    assert "BTC" in channel.sends[0].title


def test_cooldown_defers_instead_of_dropping(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store, key=1)
    _insert_market(hunt_store, key=2, asset="ETH",
                   title="Will ETH hit $4,000 by Dec 31?",
                   strike=4000.0)
    assert run(service.target_call_cycle()) == 0  # prime
    _insert_target_call(hunt_store, market_key=1)
    assert run(service.target_call_cycle()) == 1
    # A second call lands inside the per-user cooldown: not sent
    # now, but it stays pending — it is not dropped.
    _insert_target_call(hunt_store, market_key=2, side="yes",
                        yes_price=0.30, probability=0.36,
                        strike=4000.0)
    assert run(service.target_call_cycle()) == 0
    assert len(channel.sends) == 1
    _rewind_cooldown(hunt_store)
    assert run(service.target_call_cycle()) == 1
    assert "ETH" in channel.sends[-1].title


# ---- the DM cleanup (2026-12-24): no buttons, honest model read,
# ---- and a review that is a genuine status card -------------------

def test_target_dm_carries_no_buttons(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0
    _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 1
    assert len(channel.sends) == 1
    # One call, one self-contained DM: no view, no buttons.
    assert channel.views == [None]


def _target_candidate(*, probability):
    now = datetime.now(UTC)
    return auto_hunt.TargetCallCandidate(
        asset="BTC", venue="polymarket", issued=now,
        expires=now + timedelta(days=1), side="NO",
        entry_price=0.96, probability=probability,
        title="Reaches $55,000", barrier_direction="up",
        strike=55000.0, slug="btc-target-x", call_id=1)


def test_target_embed_suppresses_certain_model_read():
    for probability in (0.999999, 1.0, 0.995):
        embed = auto_hunt.hunt_embed(
            _target_candidate(probability=probability),
            observed_at=datetime.now(UTC))
        assert "Model read" not in embed.description
        assert "100%" not in embed.description
        assert "not calibrated odds" not in embed.description
        assert "Prices move after issuance" not in embed.description
        assert embed.description.count("No bet placed") == 1
    embed = auto_hunt.hunt_embed(
        _target_candidate(probability=0.87),
        observed_at=datetime.now(UTC))
    assert "Model read at decision time: **87%**" in embed.description
    assert "not calibrated odds" not in embed.description


def _delivery_row(store, user_id="1001"):
    with store.store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM rival_hunt_delivery WHERE user_id=?",
            (user_id,)).fetchone()
    return dict(row)


def test_target_review_is_a_status_card(hunt_store):
    channel = _Channel()
    service = _service(hunt_store, {1001: channel})
    _subscribe_poly(hunt_store, "1001")
    _insert_market(hunt_store)
    assert run(service.target_call_cycle()) == 0
    call_id = _insert_target_call(hunt_store)
    assert run(service.target_call_cycle()) == 1
    row = _delivery_row(hunt_store)
    embed = run(auto_hunt.current_alert_review(service, row))
    # The same clean card as the DM, plus the open status line.
    assert "Will SOL hit $65 by Dec 25?" in embed.description
    assert "$0.92/share" in embed.description
    assert "Status: still open." in embed.description
    assert "settles on its own published result" not in (
        embed.description)
    assert "not a current quote" not in embed.description
    # The review sent nothing and the ledger still holds one row.
    assert len(channel.sends) == 1
    with hunt_store.store.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_hunt_delivery "
            "WHERE user_id='1001'").fetchone()["n"]
    assert count == 1
    # Once graded, the same review carries the result line.
    with hunt_store.store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_pmus_target_grades
               (call_id, market_key, graded_at, venue_result, outcome)
               VALUES (?,?,?,?,?)""",
            (call_id, 1, datetime.now(UTC).isoformat(), "No", "win"))
    embed = run(auto_hunt.current_alert_review(service, row))
    assert "Result: **won** — the market resolved No." in (
        embed.description)
