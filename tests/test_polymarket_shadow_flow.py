"""Trade-flow shadow test (pre-registered 2026-12-24): the
tagger that marks every new composite shadow decision with the
signed dollar trade flow of the 60 s before it and the CLOB best
asks captured live at the decision moment — segregated in its
own table, graded on real settlements, invisible to every live
surface."""
import asyncio
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.polymarket_composite_shadow import (
    CompositeShadowRecorder,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_research import (
    PolymarketResearch,
)
from parlay_bot.perpetuals.polymarket_shadow_flow import (
    BASE_TRIGGER_MODEL,
    ShadowFlowTagger,
    flow_from_trades,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "b" * 64
UP_TOKEN = "1" * 40
DOWN_TOKEN = "2" * 40
SOURCE = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
OUTCOMES = ["Up", "Down"]


def _now():
    return datetime.now(UTC) - timedelta(seconds=5)


def _slug(decided: datetime) -> str:
    start = int(decided.timestamp()) // 300 * 300
    return f"btc-updown-5m-{start}"


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "flow.sqlite")
    CompositeShadowRecorder(store).initialize()
    PolymarketResearch(store).initialize()
    return store


def _shadow_row(store, decided: datetime, *, decision="agree",
                direction="UP", entry=0.60,
                model=BASE_TRIGGER_MODEL, slug=None):
    slug = slug or _slug(decided)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composite_shadow_decisions
               (shadow_model,trigger_model,slug,condition_id,asset,
                horizon,resolution_source,decided_at,provenance,
                method,trigger_direction,entry_price,learner_model,
                learner_state,decision,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("polymarket-composite-shadow-v1", model, slug,
             CONDITION, "BTC", 5, SOURCE, decided.isoformat(),
             "composite_shadow", "spot-composite-median-1m",
             direction, entry, "learner-x", "ok", decision,
             "ab" * 32, "{}"),
        )
    return slug


def _outcome(store, slug, *, direction="UP"):
    stamp = (_now() + timedelta(minutes=6)).isoformat()
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, CONDITION, direction, stamp, stamp,
             "cd" * 32, "{}"),
        )


def _trade(ts, *, side, outcome_index, price=0.50, size=100.0):
    return {"timestamp": ts, "side": side,
            "outcome_index": outcome_index, "price": price,
            "size": size, "token_id": "x", "proxy_wallet": "0xw",
            "transaction_hash": "0xh"}


def _gamma_ok(slug):
    return {"outcomes": list(OUTCOMES),
            "tokens": [UP_TOKEN, DOWN_TOKEN],
            "condition_id": CONDITION}


def _asks(token_id):
    return 0.62 if token_id == UP_TOKEN else 0.40


class _Clock:
    """A manually advanced clock for the tagger's now seam:
    the settle rule is time-based, so tests move time instead
    of waiting."""

    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def _settled_clock():
    # 400 s past real now: any row decided at or before real
    # now reads as settled (past the 360 s settle bound).
    return _Clock(datetime.now(UTC) + timedelta(seconds=400))


def _tagger(store, tape, *, gamma=_gamma_ok, asks=_asks,
            clock=None):
    return ShadowFlowTagger(
        store, gamma_market_fn=gamma,
        tape_trades_fn=lambda cid, lo: tape,
        best_ask_fn=asks, now_fn=clock or _settled_clock())


def _tags(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_poly_shadow_flow_tags"
        ).fetchall()


def _expected_net(*, entry, won, decided_at):
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=5, issued_at=decided_at)
    return (1.0 if won else 0.0) - entry - polymarket_fee(entry, rate)


# ---- the frozen flow computation ---------------------------------


def test_flow_math_signs_and_window():
    decided = _now()
    hi = int(decided.timestamp())
    trades = [
        _trade(hi - 30, side="BUY", outcome_index=0, size=100.0),
        _trade(hi - 30, side="SELL", outcome_index=0, size=50.0),
        _trade(hi - 20, side="BUY", outcome_index=1, size=40.0),
        _trade(hi - 20, side="SELL", outcome_index=1, size=10.0),
        # the window is [lo, hi): the lo-edge trade (hi-60) is
        # IN, the hi-edge trade (the decision second) is OUT
        _trade(hi - 60, side="BUY", outcome_index=0, size=999.0),
        _trade(hi, side="BUY", outcome_index=0, size=999.0),
        # unusable outcome_index: excluded from both sums
        _trade(hi - 10, side="BUY", outcome_index=7, size=999.0),
        _trade(hi - 10, side="BUY", outcome_index=None, size=999.0),
    ]
    flow = flow_from_trades(trades, OUTCOMES, decided.timestamp())
    # toward UP: BUY Up $50 + SELL Down $5 = 55; toward DOWN:
    # SELL Up $25 + BUY Down $20 = 45; the hi-60 trade sits at the
    # window's open edge — [lo, hi) includes it: +$499.50 up.
    assert flow["state"] == "ok"
    assert flow["n_trades"] == 5
    assert flow["net_usd"] == 50.0 - 25.0 - 20.0 + 5.0 + 499.50
    assert flow["gross_usd"] == 50.0 + 25.0 + 20.0 + 5.0 + 499.50
    assert flow["side"] == "UP"
    assert flow["strength"] == flow["net_usd"] / flow["gross_usd"]


def test_flow_window_edges_and_flat():
    decided = _now()
    hi = int(decided.timestamp())
    # a trade one second before the decision counts; at the
    # decision second it does not
    flow = flow_from_trades(
        [_trade(hi - 1, side="BUY", outcome_index=0, size=10.0),
         _trade(hi, side="BUY", outcome_index=0, size=10.0)],
        OUTCOMES, decided.timestamp())
    assert flow["n_trades"] == 1
    # perfectly offsetting flow is FLAT, not a side
    flow = flow_from_trades(
        [_trade(hi - 5, side="BUY", outcome_index=0, size=10.0),
         _trade(hi - 5, side="SELL", outcome_index=0, size=10.0)],
        OUTCOMES, decided.timestamp())
    assert flow["state"] == "ok" and flow["side"] == "FLAT"
    assert flow["strength"] == 0.0
    # no usable trades at all
    flow = flow_from_trades([], OUTCOMES, decided.timestamp())
    assert flow["state"] == "no_trades"
    assert flow["side"] is None and flow["strength"] is None


# ---- tagging ------------------------------------------------------


def test_watermark_primes_at_tip_no_backfill(tmp_path):
    store = _store(tmp_path)
    decided = _now()
    _shadow_row(store, decided)
    tagger = _tagger(
        store, [],
        clock=_Clock(datetime.now(UTC) + timedelta(seconds=700)))
    first = tagger.poll_once()
    assert first["tagged"] == 0 and first["primed"] is not None
    assert _tags(store) == []
    # a row written after the prime IS tagged (the clock sits
    # past this row's settle bound, so its empty tape settles
    # on the first attempt)
    _shadow_row(store, decided + timedelta(minutes=5),
                slug=_slug(decided + timedelta(minutes=5)))
    tagger.poll_once()
    assert len(_tags(store)) == 1


def test_tag_writes_flow_and_live_asks(tmp_path):
    store = _store(tmp_path)
    holder = {"tape": []}
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=lambda cid, lo: holder["tape"],
        best_ask_fn=_asks, now_fn=_settled_clock())
    tagger.poll_once()  # prime at the empty tip
    decided = _now()
    hi = int(decided.timestamp())
    holder["tape"] = [
        _trade(hi - 30, side="BUY", outcome_index=0, size=200.0),
        _trade(hi - 15, side="SELL", outcome_index=0, size=50.0)]
    slug = _shadow_row(store, decided)
    result = tagger.poll_once()
    assert result["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["slug"] == slug
    assert tag["flow_state"] == "ok"
    assert tag["flow_side"] == "UP"
    assert tag["flow_strength"] > 0
    assert tag["priced"] == 1
    assert tag["ask_up"] == 0.62 and tag["ask_down"] == 0.40
    assert tag["ask_lag_seconds"] is not None
    assert tag["ask_lag_seconds"] >= 0


def test_unpriced_row_is_written_not_dropped(tmp_path):
    store = _store(tmp_path)
    decided = _now()
    hi = int(decided.timestamp())
    tape = [_trade(hi - 30, side="BUY", outcome_index=0,
                   size=200.0)]
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=lambda cid, lo: tape,
        best_ask_fn=lambda token: None, now_fn=_settled_clock())
    tagger.poll_once()  # prime at the empty tip
    _shadow_row(store, decided)
    result = tagger.poll_once()
    assert result["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["priced"] == 0
    assert tag["ask_up"] is None and tag["ask_down"] is None
    assert tag["flow_state"] == "ok"


def test_tape_unavailable_retries_then_writes_state(tmp_path):
    store = _store(tmp_path)
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=lambda cid, lo: None, best_ask_fn=_asks,
        now_fn=_settled_clock())
    tagger.poll_once()  # prime
    _shadow_row(store, _now())
    assert tagger.poll_once()["tagged"] == 0  # attempt 1: retry
    assert tagger.poll_once()["tagged"] == 0  # attempt 2: retry
    assert tagger.poll_once()["tagged"] == 1  # attempt 3: written
    (tag,) = _tags(store)
    assert tag["flow_state"] == "tape_unavailable"
    assert tag["flow_side"] is None


def test_market_unresolved_writes_state(tmp_path):
    store = _store(tmp_path)
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=lambda slug: None,
        tape_trades_fn=lambda cid, lo: [], best_ask_fn=_asks,
        now_fn=_settled_clock())
    tagger.poll_once()  # prime
    _shadow_row(store, _now())
    tagger.poll_once()
    tagger.poll_once()
    assert tagger.poll_once()["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["flow_state"] == "market_unresolved"
    assert tag["priced"] == 0


# ---- orientation + grading, end to end ----------------------------


def _settled_pair(tmp_path, *, flow_side_up: bool):
    """One settled base-lane agree (model says UP, entry 0.60,
    outcome UP) whose tape leans with or against the model."""
    store = _store(tmp_path)
    decided = _now()
    hi = int(decided.timestamp())
    if flow_side_up:
        tape = [_trade(hi - 30, side="BUY", outcome_index=0,
                       size=200.0),
                _trade(hi - 15, side="SELL", outcome_index=0,
                       size=50.0)]
    else:
        tape = [_trade(hi - 30, side="SELL", outcome_index=0,
                       size=200.0),
                _trade(hi - 15, side="BUY", outcome_index=0,
                       size=50.0)]
    # Two-phase clock, mirroring production: the first attempt
    # lands ~10 s after the decision (asks captured then, flow
    # read still provisional), the write lands after the settle
    # bound with the first attempt's asks — so the ask lag stays
    # ~10 s and view (c)'s 60 s gate sees the row.
    clock = _Clock(decided + timedelta(seconds=10))
    tagger = _tagger(store, tape, clock=clock)
    tagger.poll_once()  # prime at empty tip
    slug = _shadow_row(store, decided)
    _outcome(store, slug, direction="UP")
    tagger.poll_once()  # provisional: retry, nothing written
    clock.advance(400)
    tagger.poll_once()  # settled: written
    return store, tagger, decided


def test_orientation_agree_bucket_and_grading(tmp_path):
    _store, tagger, decided = _settled_pair(
        tmp_path, flow_side_up=True)
    summary = tagger.summary()
    view_a = summary["view_a_agreement"]
    # the flow leaned UP, the model called UP, the outcome was
    # UP: the call sits in the agree bucket and won. If the sign
    # convention were inverted anywhere (trade side, outcome
    # index, model side), it would land in disagree instead.
    assert view_a["flow_agree"]["settled"] == 1
    assert view_a["flow_agree"]["accuracy"] == 1.0
    assert view_a["flow_disagree"]["settled"] == 0
    expected = _expected_net(entry=0.60, won=True,
                             decided_at=decided)
    assert view_a["flow_agree"]["mean_net_cents"] == \
        expected * 100
    # view (c): the flow side (UP) bought at the captured live
    # ask 0.62 also won, priced off the ask, not the entry
    view_c = summary["view_c_flow_standalone_at_live_asks"]
    assert view_c["settled"] == 1
    expected_c = _expected_net(entry=0.62, won=True,
                               decided_at=decided)
    assert view_c["mean_net_cents"] == expected_c * 100
    # far below every floor: accrual only, nothing promoted
    assert summary["accrual"]["floors_met"] is False
    assert view_a["claim"] == "ACCRUAL"
    assert summary["view_b_veto"]["claim"] == "ACCRUAL"
    assert summary["promoted"] is False


def test_orientation_disagree_bucket(tmp_path):
    _store, tagger, _decided = _settled_pair(
        tmp_path, flow_side_up=False)
    summary = tagger.summary()
    view_a = summary["view_a_agreement"]
    assert view_a["flow_disagree"]["settled"] == 1
    assert view_a["flow_agree"]["settled"] == 0
    # the model still won its call (outcome UP) — the veto view
    # records the disagreement honestly rather than rewriting it
    assert view_a["flow_disagree"]["accuracy"] == 1.0


def test_tagger_writes_only_its_own_table(tmp_path):
    store = _store(tmp_path)
    with store.connect() as conn:
        before = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    tagger = _tagger(store, [])
    tagger.poll_once()
    decided = _now()
    _shadow_row(store, decided)
    with store.connect() as conn:
        shadow_before = conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "rival_poly_composite_shadow_decisions").fetchone()["n"]
    tagger.poll_once()
    with store.connect() as conn:
        after = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        shadow_after = conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "rival_poly_composite_shadow_decisions").fetchone()["n"]
    assert after - before == {"rival_poly_shadow_flow_tags"}
    assert shadow_after == shadow_before


# ---- the kill switch ----------------------------------------------


def test_kill_switch_flag_and_stopped_loop(tmp_path):
    from parlay_bot.config import Settings

    assert Settings().rival_shadow_flow_tagger_enabled is True
    store = _store(tmp_path)
    tagger = _tagger(store, [])
    asyncio.run(tagger.run_forever(should_stop=lambda: True))
    assert tagger.stats["cycles"] == 0
    with store.connect() as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "rival_poly_shadow_flow_tags" not in tables


# ---- the tape settle rule (live-proof fixes, 2026-12-24) ---------
#
# A tape pull can only contain trades the data API had indexed
# when the pull ran, and that indexing lags the market by
# minutes: the first live hour read 41 of 44 tags no_trades
# (an early lane's young pull was cached and inherited by the
# later lanes), and even settled-at-60 s pulls still missed
# windows the tape later showed 47–578 trades for (a watched
# XRP window was empty at +130 s, complete at +290 s). These
# tests pin the fix: a pull settles a row only when it started
# >= TAPE_SETTLE_SECONDS after the window closed; any younger
# read retries until the write deadline; asks are captured on
# the first attempt; and a retrying row never blocks the rows
# behind it.


def test_tape_cache_never_serves_a_later_window(tmp_path):
    store = _store(tmp_path)
    holder = {"tape": [], "calls": 0}

    def tape_fn(cid, lo):
        holder["calls"] += 1
        return holder["tape"]

    decided_a = _now() - timedelta(seconds=200)
    clock = _Clock(decided_a + timedelta(seconds=400))
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=tape_fn, best_ask_fn=_asks, now_fn=clock)
    tagger.poll_once()  # prime
    hi_a = int(decided_a.timestamp())
    slug = _slug(decided_a)
    holder["tape"] = [_trade(hi_a - 30, side="BUY",
                             outcome_index=0, size=200.0)]
    _shadow_row(store, decided_a, slug=slug)
    assert tagger.poll_once()["tagged"] == 1
    assert holder["calls"] == 1
    # A later lane on the SAME condition, decided 150 s after A:
    # its window holds a trade only a settled pull can see. The
    # pull that served A started before this window closed, so
    # it must not settle B — B retries, untagged, and the tape
    # is not re-pulled inside the throttle either.
    decided_b = decided_a + timedelta(seconds=150)
    hi_b = int(decided_b.timestamp())
    holder["tape"] = holder["tape"] + [
        _trade(hi_b - 30, side="BUY", outcome_index=0, size=200.0)]
    _shadow_row(store, decided_b, slug=slug,
                model="polymarket-desk-trigger-early30-v1")
    assert tagger.poll_once()["tagged"] == 0
    assert holder["calls"] == 1
    # Once B's window is settle-old, a fresh pull settles it.
    clock.advance(200)
    assert tagger.poll_once()["tagged"] == 1
    assert holder["calls"] == 2  # re-pulled, not inherited
    tags = {t["trigger_model"]: t for t in _tags(store)}
    assert tags[BASE_TRIGGER_MODEL]["flow_state"] == "ok"
    later = tags["polymarket-desk-trigger-early30-v1"]
    assert later["flow_state"] == "ok"
    assert later["flow_trades"] == 1


def test_settled_cache_serves_within_its_coverage(tmp_path):
    store = _store(tmp_path)
    holder = {"tape": [], "calls": 0}

    def tape_fn(cid, lo):
        holder["calls"] += 1
        return holder["tape"]

    decided_a = _now() - timedelta(seconds=200)
    clock = _Clock(decided_a + timedelta(seconds=400))
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=tape_fn, best_ask_fn=_asks, now_fn=clock)
    tagger.poll_once()  # prime
    hi_a = int(decided_a.timestamp())
    slug = _slug(decided_a)
    holder["tape"] = [_trade(hi_a - 10, side="BUY",
                             outcome_index=0, size=200.0)]
    _shadow_row(store, decided_a, slug=slug)
    assert tagger.poll_once()["tagged"] == 1
    # Row B decided 10 s after A: the pull that served A started
    # long after B's window closed (settled for B too) and
    # reaches back past B's window start, so it serves B — no
    # second pull.
    decided_b = decided_a + timedelta(seconds=10)
    _shadow_row(store, decided_b, slug=slug,
                model="polymarket-desk-trigger-early30-v1")
    assert tagger.poll_once()["tagged"] == 1
    assert holder["calls"] == 1
    tags = {t["trigger_model"]: t for t in _tags(store)}
    assert tags["polymarket-desk-trigger-early30-v1"][
        "flow_state"] == "ok"


def test_young_read_retries_until_settled_then_writes(tmp_path):
    store = _store(tmp_path)
    decided = _now()
    clock = _Clock(decided + timedelta(seconds=10))
    tagger = _tagger(store, [], clock=clock)
    tagger.poll_once()  # prime
    _shadow_row(store, decided)
    # The tape is empty and the pull is far inside the settle
    # window: nothing is written yet.
    assert tagger.poll_once()["tagged"] == 0
    assert _tags(store) == []
    # Past the settle bound, the empty tape is the settled
    # truth and the honest no_trades lands.
    clock.advance(400)
    assert tagger.poll_once()["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["flow_state"] == "no_trades"
    assert tag["flow_side"] is None


def test_no_trades_from_a_settled_pull_writes_immediately(tmp_path):
    store = _store(tmp_path)
    tagger = _tagger(store, [])
    tagger.poll_once()  # prime
    # The default test clock sits 400 s past real now, so the
    # pull taken for this row is settled the moment it runs.
    _shadow_row(store, _now() - timedelta(seconds=200))
    assert tagger.poll_once()["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["flow_state"] == "no_trades"


def test_asks_are_captured_once_across_settle_retries(tmp_path):
    store = _store(tmp_path)
    holder = {"tape": []}
    ask_calls = {"n": 0}

    def asks(token_id):
        ask_calls["n"] += 1
        if ask_calls["n"] <= 2:  # the first attempt's capture
            return 0.62 if token_id == UP_TOKEN else 0.40
        return 0.99 if token_id == UP_TOKEN else 0.01

    decided = _now()
    clock = _Clock(decided + timedelta(seconds=10))
    tagger = ShadowFlowTagger(
        store, gamma_market_fn=_gamma_ok,
        tape_trades_fn=lambda cid, lo: holder["tape"],
        best_ask_fn=asks, now_fn=clock)
    tagger.poll_once()  # prime
    hi = int(decided.timestamp())
    _shadow_row(store, decided)
    assert tagger.poll_once()["tagged"] == 0  # young read: retry
    holder["tape"] = [_trade(hi - 30, side="BUY",
                             outcome_index=0, size=200.0)]
    clock.advance(400)
    assert tagger.poll_once()["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["flow_state"] == "ok"
    # The written asks are the FIRST attempt's (decision moment),
    # not the retry's — and the book was only read once per token.
    assert tag["ask_up"] == 0.62 and tag["ask_down"] == 0.40
    assert ask_calls["n"] == 2


def test_a_retrying_row_never_blocks_the_rows_behind_it(tmp_path):
    store = _store(tmp_path)
    decided_a = _now()
    decided_b = decided_a - timedelta(seconds=400)
    hi_b = int(decided_b.timestamp())
    tape = [_trade(hi_b - 30, side="BUY",
                   outcome_index=0, size=200.0)]
    clock = _Clock(decided_a + timedelta(seconds=10))
    tagger = _tagger(store, tape, clock=clock)
    tagger.poll_once()  # prime
    # Row A (older id, attempted first) sits inside its settle
    # window with an empty window tape: it retries. Row B,
    # decided earlier, is settled and must be tagged in the
    # SAME cycle anyway.
    _shadow_row(store, decided_a)
    _shadow_row(store, decided_b,
                model="polymarket-desk-trigger-early30-v1")
    result = tagger.poll_once()
    assert result["tagged"] == 1
    (tag,) = _tags(store)
    assert tag["trigger_model"] == \
        "polymarket-desk-trigger-early30-v1"
    assert tag["flow_state"] == "ok"
    # And A lands once its own window settles.
    clock.advance(400)
    assert tagger.poll_once()["tagged"] == 1
    states = {t["trigger_model"]: t["flow_state"]
              for t in _tags(store)}
    assert states[BASE_TRIGGER_MODEL] == "no_trades"
