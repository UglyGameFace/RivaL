"""Desk trigger challenger: the ported rule must behave exactly as the
Desk's frozen rule, and its RivaL ledger must dedupe, grade and score
like every other Polymarket challenger (terminal outcomes only, market
price at issuance as the baseline). The S1b matrix adds five
one-setting variants as separate challenger identities on shared
polls; each variant's record stays its own."""
import asyncio
import json
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    MODEL,
    VARIANTS,
    VARIANTS_BY_MODEL,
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
    reference, spot_now, displacement, direction = spot_displacement(
        candles, WS, now_epoch=WS + 120)
    assert reference == 100.0
    assert spot_now == 100.08
    assert displacement == pytest.approx(0.0008)
    assert direction == "Up"
    # Missing window-start candle: the Desk's earliest-candle
    # substitution is gone (2026-12-21 staleness guard) — the read
    # fails closed instead of using the WS+60 candle's open. The
    # frozen-data shapes are covered in test_trigger_spot_staleness.
    from parlay_bot.perpetuals.polymarket_trigger import StaleSpotData
    with pytest.raises(StaleSpotData):
        spot_displacement([candles[0], candles[2]], WS,
                          now_epoch=WS + 120)
    down = [[WS, 99.0, 101.0, 100.0, 99.9, 5.0]]
    assert spot_displacement(down, WS, now_epoch=WS + 60)[3] == "Down"
    with pytest.raises(RuntimeError):
        spot_displacement([], WS, now_epoch=WS)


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


def _candles(displacement, now):
    # A live endpoint's answer: one candle per minute from the
    # window start through the current minute (the staleness guard
    # rejects a series whose newest candle is minutes old).
    close = 100.0 * (1 + displacement)
    end_minute = int(now) // 60 * 60
    return [[t, 99.0, 101.0, 100.0, close, 5.0]
            for t in range(WS, end_minute + 1, 60)]


def _watch(challenger, clock, *, displacement, mid=0.345, recheck=None,
           depth=500.0, variants=(BASE_VARIANT,), window_seconds=900,
           window_start=WS, slug="btc-updown-15m-1796184000"):
    async def fetch_spot():
        return _candles(displacement, clock.t)

    async def fetch_book(token_id):
        return ({"timestamp": str(int(clock.t * 1000)),
                 "asks": [{"price": "0.34", "size": str(depth)}],
                 "bids": [{"price": "0.33", "size": "10"}]}, mid)

    async def fetch_recheck(token_id):
        return mid if recheck is None else recheck

    return watch_window(
        challenger, slug=slug,
        condition_id="0x" + "ab" * 32, resolution_source="chainlink",
        window_start=window_start, up_token_id="1" * 40,
        down_token_id="2" * 40, variants=variants,
        window_seconds=window_seconds,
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


# ---- S1b: the variant matrix ----

def test_variant_matrix_is_six_one_setting_variants():
    # The S1b six lead the registry, in order, unchanged: each is the
    # base rule with exactly one setting changed, evaluated in every
    # scope (no window scoping, the base remaining floor).
    s1b = VARIANTS[:6]
    assert [v.model for v in s1b] == [
        "polymarket-desk-trigger-v1",
        "polymarket-desk-trigger-early60-v1",
        "polymarket-desk-trigger-late180-v1",
        "polymarket-desk-trigger-disp03-v1",
        "polymarket-desk-trigger-disp08-v1",
        "polymarket-desk-trigger-cap80-v1",
    ]
    base = (BASE_VARIANT.min_elapsed_s, BASE_VARIANT.min_displacement,
            BASE_VARIANT.max_mid)
    assert base == (120, 0.0005, 0.90)
    for variant in s1b:
        assert variant.windows == ()
        assert variant.min_remaining_s == 45
    for variant in s1b[1:]:
        changed = sum(
            getattr(variant, field) != getattr(BASE_VARIANT, field)
            for field in ("min_elapsed_s", "min_displacement", "max_mid"))
        assert changed == 1, variant.model
    assert VARIANTS_BY_MODEL["polymarket-desk-trigger-disp03-v1"] \
        .min_displacement == 0.0003


def test_evaluate_trigger_variant_axes():
    early = VARIANTS_BY_MODEL["polymarket-desk-trigger-early60-v1"]
    late = VARIANTS_BY_MODEL["polymarket-desk-trigger-late180-v1"]
    disp03 = VARIANTS_BY_MODEL["polymarket-desk-trigger-disp03-v1"]
    disp08 = VARIANTS_BY_MODEL["polymarket-desk-trigger-disp08-v1"]
    cap80 = VARIANTS_BY_MODEL["polymarket-desk-trigger-cap80-v1"]
    assert evaluate_trigger(poll(elapsed_s=60), early)[0]
    assert not evaluate_trigger(poll(elapsed_s=60), BASE_VARIANT)[0]
    assert not evaluate_trigger(poll(elapsed_s=179), late)[0]
    assert evaluate_trigger(poll(elapsed_s=180), late)[0]
    assert evaluate_trigger(poll(displacement=0.0004), disp03)[0]
    assert not evaluate_trigger(poll(displacement=0.0004), BASE_VARIANT)[0]
    assert not evaluate_trigger(poll(displacement=0.0006), disp08)[0]
    assert evaluate_trigger(poll(displacement=0.0008), disp08)[0]
    assert not evaluate_trigger(poll(mid=0.85), cap80)[0]
    assert evaluate_trigger(poll(mid=0.85), BASE_VARIANT)[0]
    # The shared frozen legs bind every variant identically; the
    # remaining-seconds leg is the base 45 s for the whole S1b six
    # (the window-fitted variants carry their own — tested below).
    for variant in VARIANTS:
        assert not evaluate_trigger(poll(book_age_s=10.5), variant)[0]
        assert not evaluate_trigger(poll(ask_depth=99.0), variant)[0]
    for variant in VARIANTS[:6]:
        assert not evaluate_trigger(poll(remaining_s=44), variant)[0]


def test_disp03_coinflip_interaction_is_preserved():
    """Recorded S1b interaction: disp03 changes the trigger's floor,
    not the Skeptic's. A 0.03–0.05% move with the mid inside the
    coin-flip band passes disp03's trigger and is still rejected by
    the unchanged final check; outside the band it passes both."""
    disp03 = VARIANTS_BY_MODEL["polymarket-desk-trigger-disp03-v1"]
    in_band = poll(displacement=0.0004, mid=0.50)
    assert evaluate_trigger(in_band, disp03)[0]
    rejection = final_skeptic_check(in_band, 0.50)
    assert rejection is not None and "coin-flip" in rejection
    out_of_band = poll(displacement=0.0004, mid=0.40)
    assert evaluate_trigger(out_of_band, disp03)[0]
    assert final_skeptic_check(out_of_band, 0.40) is None


# ---- Window-fitted variants (owner order 2026-12-03) ----

WINFIT5 = "polymarket-desk-trigger-winfit5-v1"
WINFIT60 = "polymarket-desk-trigger-winfit60-v1"


def test_winfit_variants_carry_the_fitted_constants():
    """The fitted constants are the measured ones, pinned so a
    silent retune fails the suite: floors at the base floor's own
    CDF point (0.3014) of each window's recorded |displacement|
    distribution; gates at the base gates' window fractions
    (120/900 and 45/900); the 5m cap from the recorded cap response
    against the 15m base's median entry mid; the 60m cap unchanged
    (its measured median is already cheaper than the anchor's)."""
    winfit5 = VARIANTS_BY_MODEL[WINFIT5]
    assert (winfit5.min_elapsed_s, winfit5.min_remaining_s,
            winfit5.min_displacement, winfit5.max_mid,
            winfit5.windows) == (40, 15, 0.00024, 0.67, (300,))
    winfit60 = VARIANTS_BY_MODEL[WINFIT60]
    assert (winfit60.min_elapsed_s, winfit60.min_remaining_s,
            winfit60.min_displacement, winfit60.max_mid,
            winfit60.windows) == (480, 180, 0.00106, 0.90, (3600,))
    assert winfit5.applies_to(300) and not winfit5.applies_to(900)
    assert not winfit5.applies_to(3600)
    assert winfit60.applies_to(3600) and not winfit60.applies_to(300)
    assert not winfit60.applies_to(900)
    assert BASE_VARIANT.applies_to(300) and BASE_VARIANT.applies_to(900)
    assert BASE_VARIANT.applies_to(3600)


def test_winfit_evaluate_axes():
    winfit5 = VARIANTS_BY_MODEL[WINFIT5]
    winfit60 = VARIANTS_BY_MODEL[WINFIT60]
    # 5m fit: earlier gate, smaller fitted floor, tighter cap and
    # remaining floor than the base — each leg discriminates.
    assert evaluate_trigger(poll(
        elapsed_s=40, remaining_s=100, displacement=0.0003,
        mid=0.60), winfit5)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=40, remaining_s=100, displacement=0.0003,
        mid=0.60), BASE_VARIANT)[0]  # base is still too early at 40s
    assert not evaluate_trigger(poll(
        elapsed_s=39, remaining_s=100, displacement=0.0003,
        mid=0.60), winfit5)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=40, remaining_s=14, displacement=0.0003,
        mid=0.60), winfit5)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=40, remaining_s=100, displacement=0.0002,
        mid=0.60), winfit5)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=40, remaining_s=100, displacement=0.0003,
        mid=0.68), winfit5)[0]  # over the fitted 0.67 cap
    # 60m fit: later gate, larger fitted floor, longer remaining
    # floor; the cap is the base's.
    assert evaluate_trigger(poll(
        elapsed_s=480, remaining_s=200, displacement=0.0011,
        mid=0.85), winfit60)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=479, remaining_s=200, displacement=0.0011,
        mid=0.85), winfit60)[0]
    assert evaluate_trigger(poll(
        elapsed_s=479, remaining_s=200, displacement=0.0011,
        mid=0.85), BASE_VARIANT)[0]  # base fires where winfit60 waits
    assert not evaluate_trigger(poll(
        elapsed_s=480, remaining_s=179, displacement=0.0011,
        mid=0.85), winfit60)[0]
    assert not evaluate_trigger(poll(
        elapsed_s=480, remaining_s=200, displacement=0.001,
        mid=0.85), winfit60)[0]  # 0.10% is under the fitted floor


def test_watch_window_five_minute_scope_evaluates_winfit5_only(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 45)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.001, variants=VARIANTS,
        window_seconds=300, window_start=WS,
        slug=f"btc-updown-5m-{WS}"))
    assert result["variants"][WINFIT5]["outcome"] == "fired"
    assert WINFIT60 not in result["variants"]
    assert challenger.summary(WINFIT5)["calls"] == 1
    # winfit60 was never evaluated in this scope: no call, and not
    # even a no_trigger row under its identity.
    assert challenger.summary(WINFIT60)["calls"] == 0
    assert challenger.summary(WINFIT60)["no_trigger_windows"] == 0
    # The fire's evidence carries the full fitted constant set.
    with challenger.store.connect() as conn:
        row = conn.execute(
            "SELECT evidence_json FROM rival_poly_trigger_calls "
            "WHERE model=?", (WINFIT5,)).fetchone()
    evidence = json.loads(row["evidence_json"])
    assert evidence["variant"] == {
        "min_elapsed_s": 40, "min_displacement": 0.00024,
        "max_mid": 0.67, "min_remaining_s": 15, "windows": [300]}


def test_watch_window_hour_scope_evaluates_winfit60_only(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 500)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.0011, variants=VARIANTS,
        window_seconds=3600, window_start=WS,
        slug=f"btc-updown-1h-{WS}"))
    assert result["variants"][WINFIT60]["outcome"] == "fired"
    assert WINFIT5 not in result["variants"]
    assert challenger.summary(WINFIT60)["calls"] == 1
    assert challenger.summary(WINFIT5)["calls"] == 0
    assert challenger.summary(WINFIT5)["no_trigger_windows"] == 0


def test_ledger_identities_are_per_variant(tmp_path):
    _, challenger = _challenger(tmp_path)
    disp08 = "polymarket-desk-trigger-disp08-v1"
    assert _record(challenger) is True
    assert _record(challenger, model=disp08) is True  # same slug, own ledger
    assert _record(challenger, model=disp08) is False
    assert challenger.already_fired("btc-updown-15m-1796184000") is True
    assert challenger.already_fired(
        "btc-updown-15m-1796184000", "polymarket-desk-trigger-cap80-v1") \
        is False
    assert challenger.fired_models("btc-updown-15m-1796184000") == \
        {MODEL, disp08}
    assert challenger.summary()["calls"] == 1
    assert challenger.summary(disp08)["calls"] == 1
    assert challenger.summary(
        "polymarket-desk-trigger-cap80-v1")["calls"] == 0


def test_s1_tables_migrate_to_variant_identities(tmp_path):
    store = SQLiteHotStore(tmp_path / "legacy.sqlite")
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE rival_poly_trigger_calls (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                resolution_source TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                opens_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                issued_at TEXT NOT NULL, direction TEXT NOT NULL,
                entry_price DOUBLE PRECISION NOT NULL,
                mid_price DOUBLE PRECISION NOT NULL,
                up_ask DOUBLE PRECISION, down_ask DOUBLE PRECISION,
                market_baseline DOUBLE PRECISION,
                displacement DOUBLE PRECISION NOT NULL,
                reference_price DOUBLE PRECISION NOT NULL,
                spot_price DOUBLE PRECISION NOT NULL,
                evidence_sha256 TEXT NOT NULL,
                evidence_json TEXT NOT NULL
            );
            CREATE TABLE rival_poly_trigger_rejections (
                id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL,
                window_start INTEGER NOT NULL,
                recorded_at TEXT NOT NULL, direction TEXT NOT NULL,
                reject_reason TEXT NOT NULL,
                mid_price DOUBLE PRECISION,
                trigger_json TEXT NOT NULL
            );
            CREATE TABLE rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO rival_poly_trigger_calls VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("btc-updown-15m-1796184000", "0x" + "ab" * 32, "BTC", 15,
             "chainlink", WS, "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:15:00+00:00", "2026-01-01T00:05:00+00:00",
             "UP", 0.34, 0.345, 0.34, 0.65, 0.3434, 0.001, 100.0, 100.1,
             "sha", "{}"),
        )
        conn.execute(
            "INSERT INTO rival_poly_trigger_rejections "
            "(slug,window_start,recorded_at,direction,reject_reason,"
            "mid_price,trigger_json) VALUES (?,?,?,?,?,?,?)",
            ("btc-updown-15m-1796184000", WS, "2026-01-01T00:15:00+00:00",
             "UP", "no_trigger: never met", None, "{}"),
        )
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    challenger.initialize()  # migration is idempotent
    # The S1 row survives, re-keyed as the base variant's own record.
    assert challenger.already_fired("btc-updown-15m-1796184000") is True
    assert challenger.summary()["calls"] == 1
    assert challenger.summary()["no_trigger_windows"] == 1
    # And the same slug is now free for another variant's own call.
    assert _record(challenger,
                   model="polymarket-desk-trigger-early60-v1") is True
    assert challenger.summary(
        "polymarket-desk-trigger-early60-v1")["calls"] == 1


def test_watch_window_matrix_fires_each_variant_on_shared_polls(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 130)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.001, variants=VARIANTS))
    assert result["outcome"] == "fired"
    # This is a 900s window: every unscoped variant (the S1b six
    # and the fire-offset test's +30 s lane) is evaluated and
    # fires; the window-fitted variants are scoped to other window
    # lengths and are not evaluated here at all.
    for variant in VARIANTS:
        if variant.windows:
            assert variant.model not in result["variants"]
            assert challenger.summary(variant.model)["calls"] == 0
        else:
            assert result["variants"][variant.model][
                "outcome"] == "fired"
            assert challenger.summary(variant.model)["calls"] == 1
    # A second watch of the same window is fully deduped per variant.
    clock2 = _Clock(WS + 200)
    result = asyncio.run(_watch(
        challenger, clock2, displacement=0.001, variants=VARIANTS))
    assert result["outcome"] == "already_fired"
    for variant in VARIANTS:
        if not variant.windows:
            assert challenger.summary(variant.model)["calls"] == 1


def test_watch_window_matrix_cap80_keeps_its_own_no_trigger(tmp_path):
    _, challenger = _challenger(tmp_path)
    clock = _Clock(WS + 130)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.001, mid=0.85, variants=VARIANTS))
    cap80 = "polymarket-desk-trigger-cap80-v1"
    assert result["variants"][cap80]["outcome"] == "no_trigger"
    assert challenger.summary(cap80)["calls"] == 0
    assert challenger.summary(cap80)["no_trigger_windows"] == 1
    assert challenger.summary()["calls"] == 1  # base fired at mid 0.85


def test_watch_window_five_minute_scope_records_its_own_horizon(tmp_path):
    _, challenger = _challenger(tmp_path)
    ws5 = WS - (WS % 300)
    clock = _Clock(ws5 + 130)
    result = asyncio.run(_watch(
        challenger, clock, displacement=0.001, variants=(BASE_VARIANT,),
        window_seconds=300, window_start=ws5,
        slug=f"btc-updown-5m-{ws5}"))
    assert result["outcome"] == "fired"
    with challenger.store.connect() as conn:
        row = conn.execute(
            "SELECT horizon,expires_at FROM rival_poly_trigger_calls "
            "WHERE slug=?", (f"btc-updown-5m-{ws5}",)).fetchone()
    assert row["horizon"] == 5
    assert row["expires_at"] == datetime.fromtimestamp(
        ws5 + 300, UTC).isoformat()
