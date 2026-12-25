"""RivaL v2 shadow caller (pre-registered 2026-12-25): the
corrected-design challenger — trailing 60 s averaged reference,
fitted probability, frozen fire rule — deciding into its own
table only, graded against the venue outcome table."""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.polymarket_research import (
    PolymarketResearch,
)
from parlay_bot.perpetuals.polymarket_v2_shadow import (
    MODEL,
    STATE_FIRED,
    STATE_NO_AVERAGE,
    STATE_REFUSED_FEE,
    STATE_REFUSED_NEARTIE,
    V2ShadowCaller,
    average_from_samples,
    decide,
    net_cents_for,
    slug_for,
    win_probability,
    window_open_for,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "c" * 64
UP_TOKEN = "111"
DOWN_TOKEN = "222"
T0 = datetime(2026, 12, 25, 17, 0, 0, tzinfo=UTC)  # a 5m/15m/1h boundary


def _market(strike=100.0):
    return {"strike": strike, "tokens": [UP_TOKEN, DOWN_TOKEN],
            "condition_id": CONDITION}


def _caller(store, *, avg=100.10, strike=100.0, ask=0.60, now=None):
    return V2ShadowCaller(
        store,
        gamma_event_fn=lambda slug: _market(strike),
        best_ask_fn=lambda token: ask,
        average_fn=lambda asset, lo, hi: avg,
        now_fn=lambda: now or (T0 + timedelta(seconds=150)),
    )


def _rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_v2_shadow_decisions "
            "ORDER BY slug").fetchall()


# ---- pure pieces ---------------------------------------------------

def test_slug_and_window_math():
    epoch = int(T0.timestamp())
    assert slug_for("BTC", 5, epoch) == f"btc-updown-5m-{epoch}"
    assert slug_for("ETH", 60, epoch) == f"eth-updown-1h-{epoch}"
    assert window_open_for(5, epoch + 299) == epoch
    assert window_open_for(15, epoch + 899) == epoch


def test_average_formation_rule():
    base = 1_700_000_000_000
    good = [(base + i * 2000, 100.0 + i * 0.01) for i in range(30)]
    avg = average_from_samples(good)
    assert avg is not None and 100.0 < avg < 100.3
    assert average_from_samples(good[:10]) is None  # too few
    dense = [(base + i * 100, 100.0) for i in range(30)]
    assert average_from_samples(dense) is None  # span too short
    assert average_from_samples([(base, None)] * 30) is None


def test_probability_mapping_is_monotone_and_bounded():
    assert 0.0 < win_probability(0.5) < win_probability(5) \
        < win_probability(30) < 1.0


def test_decide_fire_rule_legs():
    at = T0 + timedelta(seconds=120)
    fired = decide(avg_price=101.0, strike=100.0, ask=0.60,
                   asset="BTC", horizon_min=5, decided_at=at)
    assert fired["state"] == STATE_FIRED and fired["direction"] == "UP"
    near = decide(avg_price=100.01, strike=100.0, ask=0.60,
                  asset="BTC", horizon_min=5, decided_at=at)
    assert near["state"] == STATE_REFUSED_NEARTIE
    capped = decide(avg_price=101.0, strike=100.0, ask=0.80,
                    asset="BTC", horizon_min=5, decided_at=at)
    assert capped["state"] == "refused_cap"
    thin = decide(avg_price=100.10, strike=100.0, ask=0.74,
                  asset="BTC", horizon_min=5, decided_at=at)
    assert thin["state"] == STATE_REFUSED_FEE
    down = decide(avg_price=99.0, strike=100.0, ask=0.60,
                  asset="ETH", horizon_min=15, decided_at=at)
    assert down["state"] == STATE_FIRED and down["direction"] == "DOWN"


def test_net_cents_formula():
    won = net_cents_for(won=True, entry_price=0.60, asset="BTC",
                        horizon_min=5, issued_at=T0)
    assert abs(won - 38.8) < 1e-9  # (1 - .60 - .05*.6*.4) * 100
    lost = net_cents_for(won=False, entry_price=0.60, asset="BTC",
                         horizon_min=5, issued_at=T0)
    assert abs(lost - (-61.2)) < 1e-9


# ---- poll cycle ------------------------------------------------------

def test_poll_decides_once_and_grades(tmp_path):
    store = SQLiteHotStore(tmp_path / "v2.sqlite")
    PolymarketResearch(store).initialize()
    caller = _caller(store)
    caller.initialize()
    caller.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL
    assert row["state"] == STATE_FIRED
    assert row["direction"] == "UP"
    assert abs(row["gap_bp"] - 10.0) < 0.01
    assert row["outcome"] is None
    # A second poll inside the same window writes nothing new.
    caller.poll_once()
    assert len([r for r in _rows(store)
                if r["slug"].startswith("btc-updown-5m")]) == 1
    # The venue outcome lands; a later poll grades the row.
    slug = row["slug"]
    stamp = (T0 + timedelta(minutes=6)).isoformat()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes "
            "(slug, condition_id, direction, resolved_at, observed_at,"
            " receipt_sha256, receipt_json) VALUES (?,?,?,?,?,?,?)",
            (slug, CONDITION, "UP", stamp, stamp, "cd" * 32, "{}"))
    later = _caller(store, now=T0 + timedelta(minutes=7, seconds=30))
    later.poll_once()
    graded = next(r for r in _rows(store) if r["slug"] == slug)
    assert graded["outcome"] == "UP"
    assert abs(graded["net_cents"] - 38.8) < 1e-9


def test_poll_records_neartie_refusal(tmp_path):
    store = SQLiteHotStore(tmp_path / "v2.sqlite")
    PolymarketResearch(store).initialize()
    caller = _caller(store, avg=100.01)  # +1 bp: inside the floor
    caller.initialize()
    caller.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    assert rows[0]["state"] == STATE_REFUSED_NEARTIE
    assert rows[0]["entry_price"] is not None  # counterfactual kept


def test_poll_records_missing_average(tmp_path):
    store = SQLiteHotStore(tmp_path / "v2.sqlite")
    PolymarketResearch(store).initialize()
    caller = _caller(store, avg=None)
    caller.initialize()
    caller.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    assert rows[0]["state"] == STATE_NO_AVERAGE
    assert rows[0]["direction"] is None
