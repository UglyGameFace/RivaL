"""The /stocks panel (lane slice 3, redesigned 2026-12-01).

The first render (PR #888) was a one-line-per-market grocery list and
the operator rejected it: compact, modular (one block per topic, all
on one screen), and plain language for all ages and backgrounds.
These tests pin that shape: one field per module, a hard line cap,
ladders folded into one line, calls summarized (never listed), and
no jargon anywhere in the rendered text.
"""
from datetime import UTC, datetime

import pytest

from parlay_bot.discord_app.stock_panel import (
    MAX_RENDER_LINES,
    PICK_CHOICES,
    StockPanelView,
    StockPickView,
    build_history_embed,
    build_learner_embed,
    build_pick_embed,
    build_stock_embed,
    build_why_embed,
    read_stock_history,
    read_stock_learner,
    read_stock_panel,
    read_stock_pick,
    read_stock_why,
    render_text,
)
from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_learner import StockLearner
from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    POLY_DUD_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
    poly_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)  # 10:00 ET, trading day
CLOSE = "2026-12-01T21:00:00Z"
STAMP = "2026-12-01T15:00:00+00:00"

KALSHI_SPEC = {spec.series_ticker: spec for spec in KALSHI_SERIES}
POLY_SPEC = {spec.underlying: spec for spec in POLY_DUD_SERIES}

BANNED_JARGON = (
    "edge", "brier", "coverage", "settled", "calibration",
    "superiority", "evaluation only", "proving", "not qualified",
    "baseline", "issuance", "venue x family",
)

MODULE_HEADERS = (
    "Today's score", "Big indexes", "Big stocks", "Our calls",
    "Can this be trusted yet?",
)


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _insert_market(store, *, venue, market_id, underlying, family,
                   strike_low=None, price=None):
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_markets (venue, market_id, "
            "event_id, series, underlying, family, strike_type, "
            "strike_low, strike_high, open_at, close_at, "
            "settlement_source, tie_rule, fee_rate, "
            "fee_schedule_json, title, rules_primary, "
            "rules_secondary, rules_sha256, discovered_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, NULL, "
            "?, ?, NULL, NULL, ?)",
            (venue, market_id, market_id, "TEST", underlying, family,
             "greater" if strike_low is not None else None, strike_low,
             "2026-11-30T14:30:00Z", CLOSE, "test source", "fifty_fifty",
             market_id, "rules", STAMP))
        key = conn.execute(
            "SELECT market_key FROM rival_stock_markets "
            "WHERE venue = ? AND market_id = ?",
            (venue, market_id)).fetchone()["market_key"]
        if price is not None:
            conn.execute(
                "INSERT INTO rival_stock_market_snapshots (market_key, "
                "snapshot_at, yes_bid, yes_ask, no_bid, no_ask, "
                "yes_bid_size, yes_ask_size, last_price) VALUES "
                "(?, ?, ?, ?, NULL, NULL, NULL, NULL, ?)",
                (key, STAMP, price - 0.01, price + 0.01, price))
    return key


def _seed(store) -> dict:
    recorder = StockThresholdsRecorder(store)
    kalshi = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "strike_type": "greater",
        "floor_strike": 7344.45,
        "close_time": CLOSE,
        "open_time": "2026-11-30T01:00:00Z",
        "title": "S&P 500 Daily Up/Down",
        "rules_primary": "rules",
        "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.44",
        "no_bid_dollars": "0.56", "no_ask_dollars": "0.60",
        "last_price_dollars": "0.43",
    })
    poly = poly_market_row("NVDA", "dud", POLY_SPEC["NVDA"].series_slug, {
        "slug": "nvda-up-or-down-on-december-1-2026",
        "startDate": "2026-11-30T14:30:00Z",
        "endDate": CLOSE,
    }, {
        "conditionId": "0xabc",
        "question": "NVIDIA (NVDA) Up or Down on December 1?",
        "description": "rules",
        "resolutionSource": "https://pyth.network/price-feeds/"
                            "Equity.US.NVDA/USD",
        "endDate": CLOSE,
        "feeSchedule": {"rate": 0.05},
        "outcomePrices": ["0.62", "0.38"],
        "bestBid": 0.61, "bestAsk": 0.63,
    })
    assert kalshi is not None and poly is not None
    recorder.record_rows([kalshi, poly], snapshot_at=T0)
    keys = {}
    with store.connect() as conn:
        for row in conn.execute("SELECT * FROM rival_stock_markets"):
            keys[(row["venue"], row["underlying"], row["family"])] = (
                row["market_key"])
    # SPY closes-above ladder: five strikes, price falls across them.
    for strike, price in ((705, 0.99), (720, 0.95), (735, 0.80),
                          (740, 0.30), (755, 0.05)):
        _insert_market(store, venue="polymarket",
                       market_id=f"spy-above-{strike}", underlying="SPY",
                       family="closes_above", strike_low=strike,
                       price=price)
    # Two index range markets (watch-only family).
    for i in range(2):
        _insert_market(store, venue="kalshi", market_id=f"range-{i}",
                       underlying="SPX", family="range", price=0.5)
    keys[("polymarket", "NVDA", "dud")] = keys[
        ("polymarket", "NVDA", "dud")]
    return keys


def _seed_calls(store, keys) -> None:
    StockCalls(store).initialize()
    StockOutcomeSettler(store).initialize()
    spx_key = keys[("kalshi", "SPX", "dud")]
    nvda_key = keys[("polymarket", "NVDA", "dud")]
    calls = [
        # (market_key, window, direction, prob_yes, prob, market_price)
        (spx_key, "10:00", "yes", 0.78, 0.78, 0.98),
        (nvda_key, "10:00", "no", 0.45, 0.55, 0.96),
        (nvda_key, "13:00", "yes", 0.90, 0.90, 0.40),
    ]
    with store.connect() as conn:
        for i, (key, window, direction, p_yes, prob, mkt) in enumerate(
                calls, start=1):
            conn.execute(
                "INSERT INTO rival_stock_calls (call_id, market_key, "
                "model, issued_at, issued_window, direction, "
                "probability_yes, probability, market_yes_at_issue, "
                "price_kind, strike_used, underlying_level, "
                "features_json, features_sha256) VALUES (?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)",
                (i, key, "stock-baseline-v1", STAMP, window, direction,
                 p_yes, prob, mkt, "mid"))
        # Call 1 won, call 2 lost, call 3 still waiting.
        for call_id, key, outcome in ((1, spx_key, "win"),
                                      (2, nvda_key, "loss")):
            conn.execute(
                "INSERT INTO rival_stock_grades (call_id, market_key, "
                "graded_at, venue_result, expiration_value, outcome, "
                "outcome_value, brier_model, brier_market, "
                "edge_vs_market, fee_rate_used, fee_at_issue, "
                "after_cost_edge, settlement_disputed) VALUES (?, ?, "
                "?, ?, NULL, ?, ?, 0.1, 0.2, 0.1, NULL, NULL, NULL, 0)",
                (call_id, key, STAMP, "yes", outcome,
                 1.0 if outcome == "win" else 0.0))


def _render(store):
    return render_text(build_stock_embed(read_stock_panel(store, T0)))


def test_panel_groups_todays_markets_with_latest_prices(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    data = read_stock_panel(store, T0)
    assert data["trading_day"] is True
    by_underlying = {m["underlying"]: m for m in data["markets"]
                     if m["family"] == "dud"}
    assert set(by_underlying) == {"SPX", "NVDA"}
    assert by_underlying["SPX"]["price"] == pytest.approx(0.42)
    assert by_underlying["NVDA"]["price"] == pytest.approx(0.62)
    assert data["calls"] == []


def test_render_is_modular_one_field_per_block(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_calls(store, keys)
    embed = build_stock_embed(read_stock_panel(store, T0))
    headers = [f.name for f in embed.fields]
    for header in MODULE_HEADERS:
        assert header in headers
    # One field per module, in reading order.
    assert headers == [h for h in MODULE_HEADERS if h in headers]


def test_render_fits_one_screen_and_has_no_jargon(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_calls(store, keys)
    text = _render(store)
    assert len(text.splitlines()) <= MAX_RENDER_LINES
    lowered = text.lower()
    for word in BANNED_JARGON:
        assert word not in lowered, f"jargon leaked: {word}"
    assert "Still learning — not proven yet" in text
    assert "never place bets" in text


def test_ladder_is_one_line_not_one_per_strike(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    text = _render(store)
    ladder_lines = [ln for ln in text.splitlines() if "ladder" in ln]
    assert len(ladder_lines) == 1
    assert "above $735" in ladder_lines[0]
    assert "not above $740" in ladder_lines[0]
    assert "5 prices watched" in ladder_lines[0]


def test_calls_are_summarized_not_listed(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_calls(store, keys)
    text = _render(store)
    assert "We made 3 calls today" in text
    assert "Score so far: 1 win · 1 loss" in text
    assert "1 more waiting for final answers" in text
    # Biggest difference first, in plain words.
    assert ("Nvidia (NVDA): we said 45% chance of going up — "
            "traders said 96%") in text
    assert "we were wrong" in text
    # No per-call grocery lines for every call.
    assert text.count("we said") <= 3


def test_trust_block_says_the_goal_in_plain_words(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_calls(store, keys)
    text = _render(store)
    assert "needs 150 scored calls over 21 market days" in text
    assert "Polymarket: 1 scored call · day 1 of 21" in text
    assert "Kalshi: 1 scored call · day 1 of 21" in text


def test_panel_empty_store_renders_honest_state(tmp_path):
    store = _store(tmp_path)
    data = read_stock_panel(store, T0)
    assert data["markets"] == [] and data["calls"] == []
    text = _render(store)
    assert "No stock markets have come in yet today" in text
    assert len(text.splitlines()) <= MAX_RENDER_LINES


def test_panel_tolerates_missing_calls_tables(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    data = read_stock_panel(store, T0)
    assert data["calls"] == []
    text = _render(store)
    assert "No calls yet today" in text


# ---------------------------------------------------------------------------
# Button views (2026-12-01): Today / Learner / Pick a stock / History /
# Why. Details live behind the tap; every box obeys the same rules as
# the main panel -- modular, one screen, plain words, no jargon.
# ---------------------------------------------------------------------------

SUBVIEW_MAX_LINES = 14


def _assert_clean(text: str) -> None:
    assert len(text.splitlines()) <= SUBVIEW_MAX_LINES
    lowered = text.lower()
    for word in BANNED_JARGON:
        assert word not in lowered, f"jargon leaked: {word}"


def _seed_learner(store, *, graded=0, ungraded=0, learner_brier=0.04,
                  market_brier=0.25, stamps=(STAMP,)):
    StockLearner(store).initialize()
    with store.connect() as conn:
        cid = 0
        for i in range(graded):
            cid += 1
            conn.execute(
                "INSERT INTO rival_stock_learner_calls (call_id, "
                "baseline_call_id, market_key, venue, underlying, "
                "family, issued_at, issued_window, direction, "
                "probability_yes, raw_probability_yes, "
                "market_yes_at_issue, baseline_probability_yes, "
                "features_json, features_sha256, outcome_value, "
                "graded_at, brier_learner, brier_market) VALUES "
                "(?, ?, 1, 'kalshi', 'SPX', 'dud', ?, '10:00', 'yes', "
                "0.8, 0.8, 0.5, 0.6, '{}', 'x', 1.0, ?, ?, ?)",
                (cid, 1000 + cid, stamps[i % len(stamps)],
                 stamps[i % len(stamps)], learner_brier, market_brier))
        for i in range(ungraded):
            cid += 1
            conn.execute(
                "INSERT INTO rival_stock_learner_calls (call_id, "
                "baseline_call_id, market_key, venue, underlying, "
                "family, issued_at, issued_window, direction, "
                "probability_yes, raw_probability_yes, "
                "market_yes_at_issue, baseline_probability_yes, "
                "features_json, features_sha256, outcome_value, "
                "graded_at, brier_learner, brier_market) VALUES "
                "(?, ?, 1, 'kalshi', 'SPX', 'dud', ?, '13:00', 'yes', "
                "0.8, 0.8, 0.5, 0.6, '{}', 'x', NULL, NULL, NULL, NULL)",
                (cid, 2000 + cid, STAMP))


def test_learner_box_counts_progress_and_verdict(tmp_path):
    store = _store(tmp_path)
    _seed_learner(store, graded=12, ungraded=2,
                  stamps=(STAMP, "2026-11-30T15:00:00+00:00"))
    learner = read_stock_learner(store)
    assert learner["issued"] == 14
    assert learner["scored"] == 12
    assert learner["days"] == 2
    assert learner["verdict"] == "yes"
    text = render_text(build_learner_embed(learner))
    _assert_clean(text)
    assert "Scored calls so far: 12 of 150" in text
    assert "Market days so far: 2 of 21" in text
    assert "2 practice calls waiting for final scores" in text
    assert "So far, yes" in text
    assert "closer to the final answers" in text


def test_learner_box_not_enough_scores_yet(tmp_path):
    store = _store(tmp_path)
    _seed_learner(store, graded=3)
    learner = read_stock_learner(store)
    assert learner["verdict"] == "early"
    text = render_text(build_learner_embed(learner))
    _assert_clean(text)
    assert "Not enough scores yet to tell" in text


def test_learner_box_losing_and_empty_states(tmp_path):
    store = _store(tmp_path)
    _seed_learner(store, graded=12, learner_brier=0.30,
                  market_brier=0.10)
    text = render_text(build_learner_embed(read_stock_learner(store)))
    _assert_clean(text)
    assert "Not yet — the traders' prices have been closer" in text

    empty = _store(tmp_path / "other")
    learner = read_stock_learner(empty)
    assert learner["issued"] == 0
    text = render_text(build_learner_embed(learner))
    _assert_clean(text)
    assert "has not made any practice calls yet" in text


def test_main_panel_gets_one_compact_learner_line(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_calls(store, keys)
    _seed_learner(store, graded=12)
    text = _render(store)
    assert "learning helper has 12 scored calls" in text
    assert len(text.splitlines()) <= MAX_RENDER_LINES
    headers = [f.name for f in
               build_stock_embed(read_stock_panel(store, T0)).fields]
    assert headers == [h for h in MODULE_HEADERS if h in headers]


def _seed_pick_call(store, key) -> None:
    StockCalls(store).initialize()
    StockOutcomeSettler(store).initialize()
    features = (
        '{"reference_kind": "yahoo_prior_close", "level": 131.2, '
        '"strike_used": 129.5, "sigma_daily": 0.02, '
        '"hours_to_close": 6.0}')
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_calls (call_id, market_key, "
            "model, issued_at, issued_window, direction, "
            "probability_yes, probability, market_yes_at_issue, "
            "price_kind, strike_used, underlying_level, "
            "features_json, features_sha256) VALUES (7, ?, "
            "'stock-baseline-v1', ?, '10:00', 'yes', 0.70, 0.70, "
            "0.55, 'mid', 129.5, 131.2, ?, 'x')",
            (key, STAMP, features))
        conn.execute(
            "INSERT INTO rival_stock_underlying_snapshots "
            "(underlying, snapshot_at, level, source) VALUES "
            "('NVDA', ?, 132.0, 'yahoo')", (STAMP,))


def test_pick_box_shows_traders_vs_us_line_and_status(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_pick_call(store, keys[("polymarket", "NVDA", "dud")])
    data = read_stock_pick(store, T0, "polymarket", "NVDA")
    text = render_text(build_pick_embed(data))
    _assert_clean(text)
    assert "Traders on Polymarket say 62% chance of going up" in text
    assert "Our call (10 in the morning): we said 70%" in text
    assert ("The line to beat: $129.50 — yesterday's closing price "
            "(from Yahoo).") in text
    assert "Latest price we saw: $132.00 (from Yahoo)." in text
    assert "final answers come after the market closes" in text


def test_pick_box_without_a_market_today(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    data = read_stock_pick(store, T0, "kalshi", "NVDA")
    text = render_text(build_pick_embed(data))
    _assert_clean(text)
    assert "No market for this one on Kalshi today." in text


def _seed_history(store, keys) -> None:
    StockCalls(store).initialize()
    StockOutcomeSettler(store).initialize()
    past = "2026-11-30T15:00:00+00:00"  # Mon Nov 30, 10:00 ET
    # Distinct (market, window) pairs: the calls table is unique on
    # (market_key, model, issued_window).
    rows = [(50, keys[("kalshi", "SPX", "dud")], "10:00", "win", 1.0),
            (51, keys[("kalshi", "SPX", "dud")], "13:00", "loss", 0.0),
            (52, keys[("polymarket", "NVDA", "dud")], "10:00",
             "push_fifty_fifty", 0.5)]
    with store.connect() as conn:
        for call_id, key, window, outcome, value in rows:
            conn.execute(
                "INSERT INTO rival_stock_calls (call_id, market_key, "
                "model, issued_at, issued_window, direction, "
                "probability_yes, probability, market_yes_at_issue, "
                "price_kind, strike_used, underlying_level, "
                "features_json, features_sha256) VALUES (?, ?, "
                "'stock-baseline-v1', ?, ?, 'yes', 0.6, 0.6, "
                "0.5, 'mid', NULL, NULL, NULL, NULL)",
                (call_id, key, past, window))
            conn.execute(
                "INSERT INTO rival_stock_grades (call_id, market_key, "
                "graded_at, venue_result, expiration_value, outcome, "
                "outcome_value, brier_model, brier_market, "
                "edge_vs_market, fee_rate_used, fee_at_issue, "
                "after_cost_edge, settlement_disputed) VALUES (?, ?, "
                "?, 'yes', NULL, ?, ?, 0.1, 0.2, 0.1, NULL, NULL, "
                "NULL, 0)",
                (call_id, key, past, outcome, value))


def test_history_box_sums_past_days_not_calls(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_history(store, keys)
    data = read_stock_history(store, T0)
    assert len(data["days"]) == 1
    day, bucket = data["days"][0]
    assert day.isoformat() == "2026-11-30"
    assert bucket == {"calls": 3, "wins": 1, "losses": 1, "ties": 1}
    text = render_text(build_history_embed(data))
    _assert_clean(text)
    assert "Mon, Nov 30 — 3 calls: 1 win · 1 loss · 1 tie" in text
    assert "All days so far" in text
    assert "3 calls: 1 win · 1 loss · 1 tie" in text


def test_history_box_first_day_state(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    text = render_text(build_history_embed(read_stock_history(store, T0)))
    _assert_clean(text)
    assert "No past days yet" in text


def test_why_box_explains_with_one_real_example(tmp_path):
    store = _store(tmp_path)
    keys = _seed(store)
    _seed_pick_call(store, keys[("polymarket", "NVDA", "dud")])
    text = render_text(build_why_embed(read_stock_why(store)))
    _assert_clean(text)
    assert "Three things we look at" in text
    assert "Nvidia (NVDA) on Polymarket" in text
    assert "The price was $131.20 and the line was $129.50" in text
    assert "yesterday's closing price (from Yahoo)" in text
    assert ("We said 70% chance of going up. Traders said 55%.") in text
    assert "No final score for this one yet." in text


def test_why_box_without_any_calls(tmp_path):
    store = _store(tmp_path)
    text = render_text(build_why_embed(read_stock_why(store)))
    _assert_clean(text)
    assert "No calls yet, so there is no example to show." in text


def test_panel_view_has_the_five_buttons(tmp_path):
    view = StockPanelView(_store(tmp_path))
    labels = [child.label for child in view.children]
    assert labels == ["Today", "Learner", "Pick a stock", "History",
                      "Why"]


def test_pick_view_covers_the_whole_lane(tmp_path):
    view = StockPickView(_store(tmp_path))
    select = view.children[0]
    values = [option.value for option in select.options]
    assert len(values) == len(PICK_CHOICES) == 11
    for expected in ("kalshi:SPX", "kalshi:NDX", "polymarket:SPX",
                     "polymarket:SPY", "polymarket:NVDA",
                     "polymarket:META"):
        assert expected in values
