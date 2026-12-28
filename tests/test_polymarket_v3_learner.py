"""RivaL v3 learner (pre-registered 2026-12-27): the
continuously-learning shadow challenger — composite gap +
Kalshi's price + the market's own price at open+120 s, into its
own tables only, graded against the venue outcome table, with
its parameters re-read from the params row every cycle."""
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.polymarket_research import (
    PolymarketResearch,
)
from parlay_bot.perpetuals.polymarket_v2_shadow import (
    slug_for,
    window_open_for,
)
from parlay_bot.perpetuals.polymarket_v3_learner import (
    MODEL,
    START_PARAMS,
    STATE_FIRED,
    STATE_NO_AVERAGE,
    STATE_REFUSED_NEARTIE,
    V3Learner,
    clamp_threshold,
    decide,
    normalized_prob_up,
    prob_up_for,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "c" * 64
UP_TOKEN = "0x" + "a" * 64
DOWN_TOKEN = "0x" + "b" * 64
T0 = datetime(2026, 12, 27, 17, 0, 0, tzinfo=UTC)  # a 5m/15m boundary


def _market(strike=100.0):
    return {"strike": strike, "tokens": [UP_TOKEN, DOWN_TOKEN],
            "condition_id": CONDITION}


def _params(**over):
    p = dict(START_PARAMS)
    p.update(over)
    return p


def _learner(store, *, avg=100.10, strike=100.0, up_ask=0.60,
             down_ask=0.42, kalshi=None, now=None):
    asks = {UP_TOKEN: up_ask, DOWN_TOKEN: down_ask}
    return V3Learner(
        store,
        gamma_event_fn=lambda slug: _market(strike),
        best_ask_fn=lambda token: asks[token],
        average_fn=lambda asset, lo, hi: avg,
        kalshi_fn=lambda asset, open_epoch, horizon_min, decided_at:
            kalshi,
        now_fn=lambda: now or (T0 + timedelta(seconds=150)),
    )


def _rows(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_v3_learner_decisions "
            "ORDER BY slug").fetchall()


# ---- pure pieces ---------------------------------------------------

def test_slug_and_window_math():
    epoch = int(T0.timestamp())
    assert slug_for("BTC", 5, epoch) == f"btc-updown-5m-{epoch}"
    assert slug_for("ETH", 15, epoch) == f"eth-updown-15m-{epoch}"
    assert window_open_for(5, epoch + 299) == epoch
    assert window_open_for(15, epoch + 899) == epoch


def test_normalized_prob_up():
    assert normalized_prob_up(0.60, 0.40) == 0.6
    assert normalized_prob_up(None, 0.40) is None
    assert normalized_prob_up(0.60, None) is None
    assert normalized_prob_up(0.0, 0.0) is None


def test_threshold_clamp_fence():
    assert clamp_threshold(1.0) == 3.0
    assert clamp_threshold(4.5) == 4.5
    assert clamp_threshold(9.0) == 6.0


def test_prob_mapping_gap_only_at_start():
    p = _params()
    assert prob_up_for(gap_bp=0.146, kalshi_edge_pp=None,
                       params=p) > 0.5  # the fitted intercept ~0.5
    assert prob_up_for(gap_bp=-20.0, kalshi_edge_pp=None,
                       params=p) < 0.1
    assert prob_up_for(gap_bp=20.0, kalshi_edge_pp=None,
                       params=p) > 0.9
    # The Kalshi term is inert at the starting weight, present
    # or not.
    assert prob_up_for(gap_bp=5.0, kalshi_edge_pp=10.0,
                       params=p) == prob_up_for(
                           gap_bp=5.0, kalshi_edge_pp=None, params=p)


def test_prob_mapping_kalshi_weight_can_flip():
    p = _params(w_kalshi=0.3, mean_kalshi=0.0, sd_kalshi=5.0)
    base = prob_up_for(gap_bp=-2.0, kalshi_edge_pp=None, params=p)
    lifted = prob_up_for(gap_bp=-2.0, kalshi_edge_pp=8.0, params=p)
    assert base < 0.5 < lifted


def test_decide_fire_rule_legs():
    at = T0 + timedelta(seconds=120)
    p = _params()
    fired = decide(avg_price=101.0, strike=100.0, up_ask=0.60,
                   down_ask=0.42, kalshi_prob_up=None, params=p,
                   asset="BTC", horizon_min=5, decided_at=at)
    assert fired["state"] == STATE_FIRED and fired["direction"] == "UP"
    assert fired["kalshi_present"] == 0
    assert fired["entry_price"] == 0.60
    near = decide(avg_price=100.01, strike=100.0, up_ask=0.60,
                  down_ask=0.42, kalshi_prob_up=None, params=p,
                  asset="BTC", horizon_min=5, decided_at=at)
    assert near["state"] == STATE_REFUSED_NEARTIE
    capped = decide(avg_price=101.0, strike=100.0, up_ask=0.80,
                    down_ask=0.22, kalshi_prob_up=None, params=p,
                    asset="BTC", horizon_min=5, decided_at=at)
    assert capped["state"] == "refused_cap"
    thin = decide(avg_price=100.04, strike=100.0, up_ask=0.70,
                  down_ask=0.32, kalshi_prob_up=None, params=p,
                  asset="BTC", horizon_min=5, decided_at=at)
    assert thin["state"] == "refused_fee"
    down = decide(avg_price=99.0, strike=100.0, up_ask=0.42,
                  down_ask=0.60, kalshi_prob_up=None, params=p,
                  asset="ETH", horizon_min=15, decided_at=at)
    assert down["state"] == STATE_FIRED and down["direction"] == "DOWN"
    assert down["entry_price"] == 0.60
    noask = decide(avg_price=101.0, strike=100.0, up_ask=None,
                   down_ask=0.42, kalshi_prob_up=None, params=p,
                   asset="BTC", horizon_min=5, decided_at=at)
    assert noask["state"] == "no_market"


def test_decide_records_kalshi_feature():
    at = T0 + timedelta(seconds=120)
    p = _params()
    rec = decide(avg_price=101.0, strike=100.0, up_ask=0.60,
                 down_ask=0.42, kalshi_prob_up=0.65, params=p,
                 asset="BTC", horizon_min=5, decided_at=at)
    assert rec["kalshi_present"] == 1
    assert rec["kalshi_prob_up"] == 0.65
    # poly implied Up = .60/(.60+.42); the edge is in points.
    assert abs(rec["poly_prob_up"] - 0.60 / 1.02) < 1e-9
    assert abs(rec["kalshi_edge_pp"]
               - (0.65 - 0.60 / 1.02) * 100.0) < 1e-9


# ---- params row ------------------------------------------------------

def test_initialize_seeds_params(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    learner = _learner(store)
    learner.initialize()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT w_gap, b, threshold_bp, source "
            "FROM rival_v3_learner_params WHERE id = 1").fetchone()
    assert row is not None
    assert abs(row[0] - START_PARAMS["w_gap"]) < 1e-9
    assert abs(row[2] - 3.0) < 1e-9
    assert row[3] == "start-20261227"


def test_refit_threshold_takes_effect_without_restart(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    PolymarketResearch(store).initialize()
    learner = _learner(store, avg=100.05)  # +5 bp: fires at 3.0
    learner.initialize()
    learner.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1 and rows[0]["state"] == STATE_FIRED
    # A refit raises the threshold inside its fence; the next
    # cycle's identical gap is refused — no restart involved.
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_v3_learner_params SET threshold_bp = 6.0, "
            "source = 'refit-test' WHERE id = 1")
    later = _learner(store, avg=100.05,
                     now=T0 + timedelta(minutes=5, seconds=150))
    later.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")
            and r["window_open_epoch"] == int(T0.timestamp()) + 300]
    assert len(rows) == 1
    assert rows[0]["state"] == STATE_REFUSED_NEARTIE
    assert rows[0]["params_source"] == "refit-test"
    assert abs(rows[0]["threshold_bp"] - 6.0) < 1e-9


# ---- poll cycle ------------------------------------------------------

def test_poll_decides_once_and_grades(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    PolymarketResearch(store).initialize()
    learner = _learner(store)
    learner.initialize()
    learner.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL
    assert row["state"] == STATE_FIRED
    assert row["direction"] == "UP"
    assert abs(row["gap_bp"] - 10.0) < 0.01
    assert row["kalshi_present"] == 0
    assert row["outcome"] is None
    learner.poll_once()
    assert len([r for r in _rows(store)
                if r["slug"].startswith("btc-updown-5m")]) == 1
    slug = row["slug"]
    stamp = (T0 + timedelta(minutes=6)).isoformat()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes "
            "(slug, condition_id, direction, resolved_at, observed_at,"
            " receipt_sha256, receipt_json) VALUES (?,?,?,?,?,?,?)",
            (slug, CONDITION, "UP", stamp, stamp, "cd" * 32, "{}"))
    later = _learner(store, now=T0 + timedelta(minutes=7, seconds=30))
    later.poll_once()
    graded = next(r for r in _rows(store) if r["slug"] == slug)
    assert graded["outcome"] == "UP"
    assert abs(graded["net_cents"] - 38.8) < 1e-9


def test_poll_decides_the_60m_scope(tmp_path):
    # Amendment 1 (owner order, 2026-12-27): the 60-minute scope
    # is decided alongside 5m/15m, recorded under its own horizon.
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    PolymarketResearch(store).initialize()
    learner = _learner(store)
    learner.initialize()
    learner.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-1h")]
    assert len(rows) == 1
    assert rows[0]["horizon_min"] == 60
    assert rows[0]["model"] == MODEL


def test_poll_records_kalshi_present(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    PolymarketResearch(store).initialize()
    learner = _learner(store, kalshi=0.65)
    learner.initialize()
    learner.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    assert rows[0]["kalshi_present"] == 1
    assert abs(rows[0]["kalshi_prob_up"] - 0.65) < 1e-9


def test_poll_records_missing_average(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    PolymarketResearch(store).initialize()
    learner = _learner(store, avg=None)
    learner.initialize()
    learner.poll_once()
    rows = [r for r in _rows(store)
            if r["slug"].startswith("btc-updown-5m")]
    assert len(rows) == 1
    assert rows[0]["state"] == STATE_NO_AVERAGE
    assert rows[0]["direction"] is None


# ---- production row shape (dict rows) ---------------------------------

class _DictRowConn:
    """A connection double whose rows are plain dicts — the
    production Postgres store's shape. Positional row access
    raises KeyError on these, exactly as it did live."""

    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        rows = self._rows.get(sql.split("FROM ")[1].split(" ")[0])
        return _DictCursor(rows)


class _DictCursor:
    def __init__(self, rows):
        self._rows = rows or []

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DictStore:
    def __init__(self, rows):
        self._rows = rows

    def connect(self):
        return _DictRowConn(self._rows)


def test_params_and_kalshi_read_dict_rows():
    # Regression: the first live deploy crashed every cycle —
    # _load_params indexed the params row positionally, which
    # the Postgres dict-row store rejects (the SQLite test
    # store tolerates it, so only a dict-row double catches it).
    store = _DictStore({
        "rival_v3_learner_params": [{
            "w_gap": 1.5, "b": 0.1, "mean_gap": 0.0, "sd_gap": 8.0,
            "w_kalshi": 0.2, "mean_kalshi": 0.0, "sd_kalshi": 4.0,
            "threshold_bp": 9.0, "source": "refit-x"}],
        "rival_kalshi_updown": [{"yes_ask": 0.66, "no_ask": 0.36}],
    })
    learner = _learner(store)
    params = learner._load_params()
    assert params["w_gap"] == 1.5
    assert params["threshold_bp"] == 6.0  # clamped to the fence
    assert params["source"] == "refit-x"
    got = learner._kalshi_lookup(
        "BTC", int(T0.timestamp()), 5, T0 + timedelta(seconds=120))
    assert got is not None and abs(got - 0.66 / 1.02) < 1e-9


# ---- the default Kalshi lookup ---------------------------------------

def test_kalshi_lookup_containment_and_knowability(tmp_path):
    store = SQLiteHotStore(tmp_path / "v3.sqlite")
    learner = _learner(store)
    learner.initialize()
    open_epoch = int(T0.timestamp())
    decided = T0 + timedelta(seconds=120)
    with store.connect() as conn:
        conn.execute(
            "CREATE TABLE rival_kalshi_updown (asset TEXT, "
            "opens_at TEXT, closes_at TEXT, issued_at TEXT, "
            "yes_ask DOUBLE PRECISION, no_ask DOUBLE PRECISION)")
        # The containing 15m window, issued a minute after open.
        conn.execute(
            "INSERT INTO rival_kalshi_updown VALUES (?,?,?,?,?,?)",
            ("BTC", T0.isoformat(),
             (T0 + timedelta(minutes=15)).isoformat(),
             (T0 + timedelta(seconds=60)).isoformat(), 0.66, 0.36))
        # A later re-issue AFTER the decision instant must not
        # be used (it was not knowable yet).
        conn.execute(
            "INSERT INTO rival_kalshi_updown VALUES (?,?,?,?,?,?)",
            ("BTC", T0.isoformat(),
             (T0 + timedelta(minutes=15)).isoformat(),
             (T0 + timedelta(seconds=180)).isoformat(), 0.90, 0.12))
    got = learner._kalshi_lookup("BTC", open_epoch, 5, decided)
    assert got is not None
    assert abs(got - 0.66 / 1.02) < 1e-9
    assert learner._kalshi_lookup("ETH", open_epoch, 5,
                                   decided) is None
