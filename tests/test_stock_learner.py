"""Self-learning stock challenger (shadow only, 2026-12-01).

The learner mirrors each baseline window into its own tables and
updates online-logistic weights from the baseline's venue grades.
Pinned here: at zero samples its probability IS the market price
(shrinkage prior), graded calls move the weights exactly once with
an audit row per scope, fallback-reference rows never issue, pushes
never teach, and the kill switch trips on a collapsed shadow score.
"""
import json
import logging
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from parlay_bot.perpetuals.stock_calls import StockCalls
from parlay_bot.perpetuals.stock_learner import (
    FEATURE_NAMES,
    StockLearner,
    build_features,
    initial_weights,
    sgd_update,
)
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 1)
T0935 = datetime(2026, 12, 1, 9, 35, tzinfo=ET).astimezone(UTC)
T1000 = datetime(2026, 12, 1, 10, 0, tzinfo=ET).astimezone(UTC)
KALSHI_SPEC = {s.series_ticker: s for s in KALSHI_SERIES}
WINDOW = "2026-12-01T10:00"


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "stock.sqlite")


def _kalshi_market(**overrides):
    market = {
        "ticker": "KXINXDUD-26DEC01H1600-T7344.45",
        "event_ticker": "KXINXDUD-26DEC01H1600",
        "title": "Will the S&P 500 be above 7344.45 on Dec 1, 2026?",
        "strike_type": "greater", "floor_strike": 7344.45,
        "cap_strike": None,
        "yes_bid_dollars": "0.8000", "yes_ask_dollars": "0.9000",
        "no_bid_dollars": "0.0300", "no_ask_dollars": "0.1000",
        "last_price_dollars": "0.9300",
        "open_time": "2026-12-01T01:00:00Z",
        "close_time": "2026-12-01T21:00:00Z",
        "rules_primary": "If the end-of-day price is above, resolves Yes.",
        "rules_secondary": "The target is the prior week's close.",
    }
    market.update(overrides)
    return market


def _seed(store, *, level=7600.0):
    recorder = StockThresholdsRecorder(store)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    recorder.record_rows([row], snapshot_at=T0935)
    recorder.record_rows([row], snapshot_at=T1000)
    for stamp, lvl in ((T0935, 7550.0), (T1000, level)):
        recorder.record_underlyings(
            [{"underlying": "^GSPC", "level": lvl,
              "source": "yahoo_chart"}], snapshot_at=stamp)
        recorder.record_underlyings(
            [{"underlying": "^VIX", "level": 16.0,
              "source": "yahoo_chart"}], snapshot_at=stamp)
    return recorder


async def _issue_baseline(store):
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["issued"] == 1
    return calls


def _grade(store, call_id, outcome_value):
    from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler

    StockOutcomeSettler(store).initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_grades (call_id, market_key,"
            " graded_at, venue_result, outcome, outcome_value,"
            " brier_model, brier_market, edge_vs_market)"
            " VALUES (?, 1, '2026-12-01T21:05:00+00:00', ?, ?, ?,"
            " 0.1, 0.1, 0.0)",
            (call_id, "yes" if outcome_value else "no",
             "win" if outcome_value else "loss", outcome_value))


# -- pure pieces -------------------------------------------------------------


def test_initial_weights_reproduce_market_price():
    weights = initial_weights()
    assert len(weights) == len(FEATURE_NAMES)
    features = build_features(
        market_yes=0.85, baseline_yes=0.99, level=7600.0, strike=7344.45,
        sigma_daily=0.01, hours_to_close=6.0, day=DAY,
        intraday_first=7550.0, intraday_high=7610.0, intraday_low=7540.0,
        prev_day_last=7344.45, vix_first=16.5, vix_now=16.0,
        benchmark_intraday_return=None, yes_bid=0.80, yes_ask=0.90,
        is_single_name=False)
    assert features is not None
    from parlay_bot.perpetuals.stock_learner import _sigmoid
    vector = [features[n] for n in FEATURE_NAMES]
    raw = _sigmoid(sum(w * x for w, x in zip(weights, vector)))
    assert raw == pytest.approx(0.85, abs=1e-9)


def test_build_features_requires_core_inputs():
    assert build_features(
        market_yes=0.5, baseline_yes=0.5, level=0.0, strike=100.0,
        sigma_daily=0.01, hours_to_close=6.0, day=DAY,
        intraday_first=None, intraday_high=None, intraday_low=None,
        prev_day_last=None, vix_first=None, vix_now=None,
        benchmark_intraday_return=None, yes_bid=None, yes_ask=None,
        is_single_name=False) is None


def test_sgd_update_moves_toward_outcome_and_decays():
    weights = initial_weights()
    vector = [0.0] * len(FEATURE_NAMES)
    vector[FEATURE_NAMES.index("logit_market")] = 2.0
    after, lr = sgd_update(weights, vector, raw_prob=0.9, outcome=0.0,
                           n_updates=0)
    assert after[FEATURE_NAMES.index("logit_market")] < weights[
        FEATURE_NAMES.index("logit_market")]
    _, lr_late = sgd_update(weights, vector, raw_prob=0.9, outcome=0.0,
                            n_updates=10000)
    assert 0 < lr_late < lr


# -- shadow issuance + learning -------------------------------------------------


async def test_shadow_issue_starts_at_market_price(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    await _issue_baseline(store)
    learner = StockLearner(store)
    receipt = await learner.issue_shadow(now=T1000, window_label=WINDOW)
    assert receipt["issued"] == 1
    rows = learner.calls()
    assert len(rows) == 1
    # Zero graded samples -> full shrinkage to the market price.
    assert rows[0]["probability_yes"] == pytest.approx(0.85)
    assert rows[0]["market_yes_at_issue"] == pytest.approx(0.85)
    feats = json.loads(rows[0]["features_json"])
    assert feats["intraday_return"] > 0  # 7550 -> 7600 path was read
    # Idempotent.
    again = await learner.issue_shadow(now=T1000, window_label=WINDOW)
    assert again["issued"] == 0
    assert len(learner.calls()) == 1


async def test_shadow_issue_refuses_closed_market_below_error(
        tmp_path, caplog):
    # Learner twin of the baseline guard: mirroring after the close
    # is a designed refusal, logged below ERROR (see stock_calls).
    store = _store(tmp_path)
    _seed(store)
    await _issue_baseline(store)
    learner = StockLearner(store)
    after_close = datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
    with caplog.at_level(logging.INFO,
                         logger="parlay_bot.perpetuals.stock_learner"):
        receipt = await learner.issue_shadow(now=after_close,
                                             window_label=WINDOW)
    assert receipt["issued"] == 0
    assert set(receipt["skipped"].values()) == {"market_closed"}
    assert learner.calls() == []
    refusals = [r for r in caplog.records
                if "stock learner issuance refused" in r.getMessage()]
    assert refusals
    assert all(r.levelno < logging.ERROR for r in refusals)


async def test_learn_updates_weights_once_with_audit(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    calls = await _issue_baseline(store)
    learner = StockLearner(store)
    await learner.issue_shadow(now=T1000, window_label=WINDOW)
    baseline_id = calls.calls()[0]["call_id"]
    # Issuance created the scope states at the market prior (0 updates).
    assert all(s["n_updates"] == 0 for s in learner.states())
    _grade(store, baseline_id, 0.0)  # market said 85% up; it fell
    receipt = learner.learn(now=T1000)
    assert receipt["updated_calls"] == 1
    assert receipt["scope_updates"] == 2  # underlying + pooled venue
    states = {s["scope"]: s for s in learner.states()}
    assert set(states) == {"kalshi:SPX", "kalshi:ALL"}
    assert all(s["n_updates"] == 1 for s in states.values())
    with store.connect() as conn:
        audits = conn.execute(
            "SELECT * FROM rival_stock_learner_updates").fetchall()
    assert len(audits) == 2
    row = learner.calls()[0]
    assert row["outcome_value"] == 0.0
    assert row["brier_learner"] == pytest.approx(0.85 ** 2)
    # Second learn is a no-op: consumption is exactly-once.
    again = learner.learn(now=T1000)
    assert again["updated_calls"] == 0


async def test_push_outcome_never_teaches(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    calls = await _issue_baseline(store)
    learner = StockLearner(store)
    await learner.issue_shadow(now=T1000, window_label=WINDOW)
    _grade(store, calls.calls()[0]["call_id"], 0.5)
    receipt = learner.learn(now=T1000)
    assert receipt["updated_calls"] == 0
    assert all(s["n_updates"] == 0 for s in learner.states())


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        assert self.status_code == 200


class _FakeClient:
    """Earnings outcomes scriptable per call: "ok" / "fail".

    Once the plan is exhausted every earnings call succeeds.
    """

    def __init__(self, earnings_plan=()):
        self._earnings_plan = list(earnings_plan)
        self.earnings_calls = 0
        self.earnings_timeouts = []

    async def get(self, url, params=None, headers=None, timeout=None):
        if "cboe" in url:
            return _FakeResponse({"data": {"iv30": 18.0}})
        if "calendar/earnings" in url:
            self.earnings_calls += 1
            self.earnings_timeouts.append(timeout)
            outcome = (self._earnings_plan.pop(0)
                       if self._earnings_plan else "ok")
            if outcome == "fail":
                raise TimeoutError("nasdaq hung")
            return _FakeResponse({"data": {"rows": [
                {"symbol": "NVDA"}]}})
        return _FakeResponse({"chart": {"result": []}})


async def test_capture_reference_stores_iv_and_earnings(tmp_path):
    store = _store(tmp_path)
    learner = StockLearner(store)
    receipt = await learner.capture_reference(_FakeClient(), day=DAY)
    assert receipt["iv"] == 9  # every CBOE_IV_SYMBOL underlying
    assert receipt["earnings"] >= 1  # NVDA inside the 30d horizon
    premium = learner._iv_premium("SPX", DAY, 0.01)
    assert premium == pytest.approx(18.0 / 100.0 / 0.01 - 1.0)
    days = learner._earnings_days("NVDA", DAY)
    assert days is not None and 0 <= days <= 30
    assert learner._earnings_days("SPX", DAY) is None  # index: n/a


async def test_capture_reference_earnings_fail_fast(tmp_path):
    # Provider hanging on every date (2026-12-17): the sweep
    # must stop after 2 consecutive failures instead of 31
    # sequential timeouts, and bars/IV capture must proceed.
    store = _store(tmp_path)
    learner = StockLearner(store)
    client = _FakeClient(earnings_plan=["fail"] * 31)
    receipt = await learner.capture_reference(client, day=DAY)
    assert client.earnings_calls == 2
    assert receipt["earnings"] == 0
    assert receipt["iv"] == 9


async def test_capture_reference_single_failure_no_trip(tmp_path):
    # One transient failure must not trip the breaker: the
    # rest of the horizon still completes.
    store = _store(tmp_path)
    learner = StockLearner(store)
    client = _FakeClient(earnings_plan=["ok", "fail", "ok"])
    receipt = await learner.capture_reference(client, day=DAY)
    assert client.earnings_calls == 31
    assert receipt["earnings"] >= 1


async def test_capture_reference_earnings_timeout_passed(tmp_path):
    store = _store(tmp_path)
    learner = StockLearner(store)
    client = _FakeClient()
    await learner.capture_reference(client, day=DAY)
    assert client.earnings_calls == 31
    assert client.earnings_timeouts == [10.0] * 31


class _WeekendShapeClient(_FakeClient):
    """Weekend/holiday dates answer with the venue's real
    no-calendar shape (envelope present, rows null); NVDA reports
    on day+7 only."""

    async def get(self, url, params=None, headers=None, timeout=None):
        if "calendar/earnings" in url:
            self.earnings_calls += 1
            self.earnings_timeouts.append(timeout)
            target = date.fromisoformat(params["date"])
            if target.weekday() >= 5:
                return _FakeResponse({"data": {
                    "asOf": target.isoformat(),
                    "headers": {"symbol": "Symbol"}, "rows": None}})
            if target == DAY + timedelta(days=7):
                return _FakeResponse({"data": {"rows": [
                    {"symbol": "NVDA"}]}})
            return _FakeResponse({"data": {"rows": []}})
        return await super().get(url, params=params, headers=headers,
                                 timeout=timeout)


async def test_capture_reference_sweep_crosses_weekends(tmp_path):
    # Regression (2026-12-18): rows:null is the venue's legitimate
    # no-calendar answer for weekends/holidays. Reading it as a
    # failed fetch tripped the 2-failure circuit breaker on the
    # first Saturday of every horizon, so the sweep never reached
    # the dates where names actually report.
    store = _store(tmp_path)
    learner = StockLearner(store)
    client = _WeekendShapeClient()
    receipt = await learner.capture_reference(client, day=DAY)
    assert client.earnings_calls == 31  # the full horizon completed
    assert receipt["earnings"] == 1  # NVDA on day+7 was reached
    assert learner._earnings_days("NVDA", DAY) == 7


async def test_capture_reference_skips_sweep_when_fresh(tmp_path):
    # A restart later the same ET day must not re-run the
    # sweep when today's capture already stored rows.
    store = _store(tmp_path)
    learner = StockLearner(store)
    learner.initialize()
    today = datetime.now(ET).date()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_earnings_dates"
            " (underlying, earnings_date, fetched_at)"
            " VALUES ('NVDA', ?, ?)",
            (today.isoformat(),
             datetime.now(UTC).isoformat()))
    client = _FakeClient()
    receipt = await learner.capture_reference(client, day=today)
    assert client.earnings_calls == 0
    assert receipt["iv"] == 9


def test_vol_ratio_from_stored_bars(tmp_path):
    store = _store(tmp_path)
    learner = StockLearner(store)
    learner.initialize()
    from datetime import timedelta

    closes = [100.0]
    for i in range(30):
        closes.append(closes[-1] * (1.01 if i % 2 else 0.995))
    with store.connect() as conn:
        for i, close in enumerate(closes):
            day = date(2026, 10, 30) + timedelta(days=i)
            conn.execute(
                "INSERT INTO rival_stock_daily_bars (underlying, day,"
                " close, source) VALUES ('NVDA', ?, ?, 'yahoo_chart')",
                (day.isoformat(), close))
    ratio = learner._vol_ratio("NVDA", DAY)
    assert ratio is not None and ratio > 0
    assert learner._vol_ratio("NVDA", date(2026, 11, 2)) is None


async def test_kill_switch_trips_on_collapsed_score(tmp_path):
    store = _store(tmp_path)
    learner = StockLearner(store)
    learner.initialize()
    with store.connect() as conn:
        for i in range(30):
            conn.execute(
                "INSERT INTO rival_stock_learner_calls"
                " (baseline_call_id, market_key, venue, underlying,"
                " family, issued_at, issued_window, direction,"
                " probability_yes, raw_probability_yes,"
                " market_yes_at_issue, outcome_value, graded_at,"
                " brier_learner, brier_market) VALUES (?, 1,"
                " 'polymarket', 'SPY', 'dud', '2026-11-01T15:00:00+00:00',"
                " 'w', 'yes', 0.9, 0.9, 0.5, 0.0,"
                " '2026-11-01T21:05:00+00:00', 0.81, 0.25)", (1000 + i,))
    assert learner._kill_switch_check(T1000) is True
    receipt = await learner.issue_shadow(now=T1000, window_label=WINDOW)
    assert receipt.get("disabled") is True
