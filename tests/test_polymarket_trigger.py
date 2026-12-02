"""Desk trigger challenger: the ported rule must behave exactly as the
Desk's frozen rule, and its RivaL ledger must dedupe, grade and score
like every other Polymarket challenger (terminal outcomes only, market
price at issuance as the baseline)."""
import asyncio
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL,
    PolymarketTriggerChallenger,
    book_snapshot,
    evaluate_trigger,
    final_skeptic_check,
    spot_displacement,
    watch_window,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000  # a 15m window start (multiple of 900)


def poll(**overrides):
    base = {"elapsed_s": 300, "remaining_s": 600, "displacement": 0.001,
            "mid": 0.40, "book_age_s": 2.0, "ask_depth": 500.0,
            "best_ask": 0.41}
    base.update(overrides)
    return base


def test_evaluate_trigger_passes_and_each_boundary_rejects():
    assert evaluate_trigger(poll()) == (True, "TRIGGER")
    ok, reason = evaluate_trigger(poll(elapsed_s=119))
    assert not ok and "too early" in reason
    ok, reason = evaluate_trigger(poll(remaining_s=44))
    assert not ok and "too late" in reason
    ok, reason = evaluate_trigger(poll(displacement=0.0004))
    assert not ok and "move too small" in reason
    ok, reason = evaluate_trigger(poll(displacement=-0.001))
    assert ok  # sign only picks the travelled side
    ok, reason = evaluate_trigger(poll(mid=0.91))
    assert not ok and "already repriced" in reason
    ok, reason = evaluate_trigger(poll(mid=None))
    assert not ok and "already repriced" in reason
    ok, reason = evaluate_trigger(poll(book_age_s=10.5))
    assert not ok and "book stale" in reason
    ok, reason = evaluate_trigger(poll(ask_depth=99.0))
    assert not ok and "thin book" in reason
    # Exact frozen edges pass.
    assert evaluate_trigger(poll(elapsed_s=120, remaining_s=45,
                                 displacement=0.0005, mid=0.90,
                                 book_age_s=10.0, ask_depth=100.0))[0]


def test_final_skeptic_check():
    assert final_skeptic_check(poll(), 0.41) is None
    rejection = final_skeptic_check(poll(mid=0.50, displacement=0.0003), 0.50)
    assert rejection is not None and "coin-flip" in rejection
    # In the band but with a real move, the band does not reject.
    assert final_skeptic_check(poll(mid=0.50, displacement=0.002), 0.50) is None
    rejection = final_skeptic_check(poll(best_ask=None), 0.41)
    assert rejection is not None and "no asks" in rejection
    rejection = final_skeptic_check(poll(), 0.55)
    assert rejection is not None and "re-check" in rejection
    # A failed re-check fetch (None) is no drift reading, never a reject.
    assert final_skeptic_check(poll(), None) is None


def test_spot_displacement_uses_window_start_open_and_latest_close():
    candles = [
        [WS + 120, 99.0, 101.0, 100.2, 100.08, 5.0],
        [WS, 99.0, 101.0, 100.0, 100.05, 5.0],
        [WS + 60, 99.0, 101.0, 100.05, 100.02, 5.0],
    ]
    reference, spot_now, displacement, direction = spot_displacement(candles, WS)
    assert reference == 100.0
    assert spot_now == 100.08
    assert displacement == pytest.approx(0.0008)
    assert direction == "Up"
    # Missing window-start candle: the Desk falls back to the earliest
    # candle's open (here the WS+60 candle, open 100.05).
    reference, spot_now, displacement, direction = spot_displacement(
        [candles[0], candles[2]], WS)
    assert reference == 100.05
    assert spot_now == 100.08
    assert displacement == pytest.approx((100.08 - 100.05) / 100.05)
    assert direction == "Up"
    down = [[WS, 99.0, 101.0, 100.0, 99.9, 5.0]]
    assert spot_displacement(down, WS)[3] == "Down"
    with pytest.raises(RuntimeError):
        spot_displacement([], WS)


def test_book_snapshot_sums_all_levels_and_ages_from_book_clock():
    book = {"timestamp": str((WS + 300) * 1000 - 2500),
            "asks": [{"price": "0.35", "size": "150"},
                     {"price": "0.34", "size": "50"}],
            "bids": [{"price": "0.33", "size": "10"}]}
    snap = book_snapshot(book, 0.345, now_epoch=WS + 300)
    assert snap["best_ask"] == 0.34
    assert snap["ask_depth"] == 200.0
    assert snap["best_bid"] == 0.33
    assert snap["bid_depth"] == 10.0
    assert snap["book_age_s"] == pytest.approx(2.5)
    empty = book_snapshot({"timestamp": "0", "asks": [], "bids": []},
                          None, now_epoch=WS)
    assert empty["best_ask"] is None and empty["ask_depth"] == 0.0


def _challenger(tmp_path):
    store = SQLiteHotStore(tmp_path / "trigger.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger


def _record(challenger, **overrides):
    fields = {
        "slug": "btc-updown-15m-1796184000", "condition_id": "0x" + "ab" * 32,
        "resolution_source": "https://data.chain.link/streams/btc-usd",
        "window_start": WS,
        "issued_at": datetime.fromtimestamp(WS + 300, UTC),
        "direction": "Up", "entry_price": 0.34, "mid_price": 0.345,
        "up_ask": 0.34, "down_ask": 0.65, "displacement": 0.001,
        "reference_price": 100.0, "spot_price": 100.1, "trigger_meta": {},
    }
    fields.update(overrides)
    return challenger.record_call(**fields)


def test_ledger_dedupes_one_call_per_window(tmp_path):
    _, challenger = _challenger(tmp_path)
    assert _record(challenger) is True
    assert _record(challenger) is False  # restart can never double-fire
    assert challenger.already_fired("btc-updown-15m-1796184000") is True
    summary = challenger.summary()
    assert summary["model"] == MODEL
    assert summary["calls"] == 1 and summary["graded"] == 0
    assert summary["pending"] == 1 and summary["promoted"] is False


def test_summary_grades_on_terminal_outcomes_after_fees(tmp_path):
    store, challenger = _challenger(tmp_path)
    assert _record(challenger) is True
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes VALUES (?,?,?,?,?,?,?)",
            ("btc-updown-15m-1796184000", "0x" + "ab" * 32, "UP",
             datetime.fromtimestamp(WS + 900, UTC).isoformat(),
             datetime.fromtimestamp(WS + 960, UTC).isoformat(), "x", "{}"),
        )
    summary = challenger.summary()
    assert summary["graded"] == 1 and summary["wins"] == 1
    # BTC 15m fee coefficient is 0.05 on the published schedule:
    # net = 1 - 0.34 - 0.05*0.34*0.66 = 0.64878 -> 64.878 cents.
    assert summary["after_fee_mean_net_cents"] == pytest.approx(64.878)
    assert summary["call_brier"] == 0.0
    baseline = 0.34 / (0.34 + 0.65)
    assert summary["market_baseline_brier"] == pytest.approx((baseline - 1) ** 2)


def test_summary_loss_nets_entry_plus_fee(tmp_path):
    store, challenger = _challenger(tmp_path)
    assert _record(challenger) is True
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_polymarket_ai_outcomes VALUES (?,?,?,?,?,?,?)",
            ("btc-updown-15m-1796184000", "0x" + "ab" * 32, "DOWN",
             datetime.fromtimestamp(WS + 900, UTC).isoformat(),
             datetime.fromtimestamp(WS + 960, UTC).isoformat(), "x", "{}"),
        )
    summary = challenger.summary()
    assert summary["wins"] == 0
    assert summary["after_fee_mean_net_cents"] == pytest.approx(-35.122)
    assert summary["call_brier"] == 1.0


def test_rejections_no_trigger_once_final_checks_append(tmp_path):
    _, challenger = _challenger(tmp_path)
    stamp = datetime.fromtimestamp(WS + 900, UTC)
    assert challenger.record_rejection(
        slug="s", window_start=WS, recorded_at=stamp, direction="Up",
        reject_reason="no_trigger: never met", mid_price=None,
        trigger_meta={}) is True
    assert challenger.record_rejection(
        slug="s", window_start=WS, recorded_at=stamp, direction="Up",
        reject_reason="no_trigger: never met", mid_price=None,
        trigger_meta={}) is False
    for _ in range(2):
        assert challenger.record_rejection(
            slug="s", window_start=WS, recorded_at=stamp, direction="Up",
            reject_reason="conflicting data on re-check", mid_price=0.4,
            trigger_meta={}) is True
    summary = challenger.summary()
    assert summary["rejections"] == 3
    assert summary["no_trigger_windows"] == 1


class _Clock:
    def __init__(self, start):
        self.t = float(start)

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += max(0.0, seconds) + 0.05


def _candles(displacement):
    close = 100.0 * (1 + displacement)
    return [[WS, 99.0, 101.0, 100.0, close, 5.0],
            [WS + 60, 99.0, 101.0, 100.0, close, 5.0]]


def _watch(challenger, clock, *, displacement, mid=0.345, recheck=None,
           depth=500.0):
    async def fetch_spot():
        return _candles(displacement)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": str(depth)}],
                 "bids": [{"price": "0.33", "size": "10"}]}, mid)

    async def fetch_recheck(token_id):
        return mid if recheck is None else recheck

    return watch_window(
        challenger, slug="btc-updown-15m-1796184000",
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=WS, up_token_id="1" * 40, down_token_id="2" * 40,
        fetch_spot=fetch_spot, fetch_book=fetch_book,
        fetch_recheck=fetch_recheck, now_fn=clock.now, sleep_fn=clock.sleep)


def test_watch_window_fires_once_and_dedupes(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 130)
    result = asyncio.run(_watch(challenger, clock, displacement=0.001))
    assert result["outcome"] == "fired"
    assert challenger.already_fired("btc-updown-15m-1796184000") is True
    clock2 = _Clock(WS + 200)
    result = asyncio.run(_watch(challenger, clock2, displacement=0.001))
    assert result["outcome"] == "already_fired"
    assert challenger.summary()["calls"] == 1


def test_watch_window_no_trigger_is_part_of_the_record(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 10)
    result = asyncio.run(_watch(challenger, clock, displacement=0.0))
    assert result["outcome"] == "no_trigger"
    summary = challenger.summary()
    assert summary["calls"] == 0 and summary["no_trigger_windows"] == 1


def test_watch_window_skeptic_rejection_keeps_watching(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 130)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.001, recheck=0.90))
    assert result["outcome"] == "triggered_but_rejected"
    summary = challenger.summary()
    assert summary["calls"] == 0 and summary["rejections"] >= 1
