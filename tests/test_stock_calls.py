"""Stock baseline issuance (lane slice 2, 2026-12-01).

The baseline (stock-baseline-v1) issues on every DUD market at the
10:00/13:00 ET windows, freezing the market price and the fair-value
features on the call row. Fair value is a deterministic digital
option: deep ITM -> ~1, deep OTM -> ~0, ATM -> ~0.5, monotone in vol
and time. Polymarket DUD has no stored strike, so its reference is
the underlying level at the day's first snapshot stamp -- pinned here
so the approximation can never silently change.
"""
import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from parlay_bot.perpetuals.stock_calls import (
    MODEL,
    StockCalls,
    digital_fair_value,
    normal_cdf,
    prior_close_from_bars,
    realized_vol_from_closes,
)
from parlay_bot.perpetuals.stock_thresholds import (
    KALSHI_SERIES,
    StockThresholdsRecorder,
    kalshi_market_row,
    poly_market_row,
)
from parlay_bot.storage.hot import SQLiteHotStore

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 1)
T0930 = datetime(2026, 12, 1, 9, 30, tzinfo=ET).astimezone(UTC)
T1000 = datetime(2026, 12, 1, 10, 0, tzinfo=ET).astimezone(UTC)
KALSHI_SPEC = {s.series_ticker: s for s in KALSHI_SERIES}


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


def _poly_market(**overrides):
    market = {
        "conditionId": "0xabc",
        "question": "NVIDIA (NVDA) Up or Down on December 1?",
        "description": "Resolves on the Pyth Close.",
        "endDate": "2026-12-01T21:00:00Z",
        "resolutionSource": "https://pythdata.app/explore/Equity.US.NVDA%2FUSD",
        "bestBid": 0.40, "bestAsk": 0.44, "lastTradePrice": 0.42,
        "outcomePrices": "[\"0.42\", \"0.58\"]",
        "clobTokenIds": "[\"111\", \"222\"]",
        "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True,
                        "rebateRate": 0.25},
    }
    market.update(overrides)
    return market


def _poly_event(market):
    return {"slug": "nvda-up-or-down-on-december-1-2026",
            "startDate": "2026-11-30T13:00:00Z",
            "endDate": "2026-12-01T21:00:00Z", "markets": [market]}


def _seed_kalshi(store, *, level=7600.0, snapshot_at=T1000):
    recorder = StockThresholdsRecorder(store)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market())
    recorder.record_rows([row], snapshot_at=snapshot_at)
    recorder.record_underlyings(
        [{"underlying": "^GSPC", "level": level, "source": "yahoo_chart"}],
        snapshot_at=snapshot_at)
    return recorder


# -- fair value (pure) -------------------------------------------------------


def test_normal_cdf_anchor_points():
    assert normal_cdf(0.0) == 0.5
    assert math.isclose(normal_cdf(1.96), 0.975, abs_tol=1e-3)
    assert math.isclose(normal_cdf(-1.96), 0.025, abs_tol=1e-3)


def test_fair_value_deep_itm_otm_and_atm():
    itm = digital_fair_value(level=7600.0, strike=7344.45,
                             sigma_daily=0.01, hours_to_close=6.0)
    otm = digital_fair_value(level=7100.0, strike=7344.45,
                             sigma_daily=0.01, hours_to_close=6.0)
    atm = digital_fair_value(level=7344.45, strike=7344.45,
                             sigma_daily=0.01, hours_to_close=6.0)
    assert itm > 0.99
    assert otm < 0.01
    assert 0.45 < atm < 0.55


def test_fair_value_vol_and_time_monotonicity():
    # More vol / more time pulls an ITM probability toward 0.5 and
    # pushes an OTM probability up toward 0.5: uncertainty grows.
    base = digital_fair_value(level=7400.0, strike=7344.45,
                              sigma_daily=0.005, hours_to_close=1.0)
    more_vol = digital_fair_value(level=7400.0, strike=7344.45,
                                  sigma_daily=0.02, hours_to_close=1.0)
    more_time = digital_fair_value(level=7400.0, strike=7344.45,
                                   sigma_daily=0.005, hours_to_close=6.0)
    assert more_vol < base
    assert more_time < base
    otm_base = digital_fair_value(level=7290.0, strike=7344.45,
                                  sigma_daily=0.005, hours_to_close=1.0)
    otm_vol = digital_fair_value(level=7290.0, strike=7344.45,
                                 sigma_daily=0.02, hours_to_close=1.0)
    assert otm_vol > otm_base


def test_realized_vol_from_closes():
    assert realized_vol_from_closes([100.0, 101.0]) is None
    flat = realized_vol_from_closes([100.0] * 10)
    assert flat == 0.0
    jittery = [100.0, 102.0, 99.0, 103.0, 98.0, 104.0, 97.0, 105.0]
    assert realized_vol_from_closes(jittery) > 0.01


# -- issuance ------------------------------------------------------------------


async def test_issue_kalshi_dud_freezes_market_price_and_features(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["issued"] == 1
    rows = calls.calls()
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == MODEL == "stock-baseline-v1"
    assert row["market_yes_at_issue"] == pytest.approx(0.85)  # mid of 0.80/0.90
    assert row["price_kind"] == "mid"
    assert row["strike_used"] == 7344.45  # the venue's own strike
    assert row["probability_yes"] > 0.99  # 7600 vs 7344.45, deep ITM
    assert row["direction"] == "yes"
    assert row["issued_window"] == "2026-12-01T10:00"
    assert '"reference_kind": "venue_strike"' in row["features_json"]
    assert row["features_sha256"]


async def test_issue_is_idempotent_per_window(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    calls = StockCalls(store)
    first = await calls.issue(None, now=T1000, earnings=set(),
                              vols={"SPX": 0.01})
    second = await calls.issue(None, now=T1000 + timedelta(minutes=5),
                               earnings=set(), vols={"SPX": 0.01})
    assert first["issued"] == 1 and second["issued"] == 0
    assert len(calls.calls()) == 1
    # The 13:00 window is a distinct call.
    t1300 = datetime(2026, 12, 1, 13, 0, tzinfo=ET).astimezone(UTC)
    third = await calls.issue(None, now=t1300, earnings=set(),
                              vols={"SPX": 0.01})
    assert third["issued"] == 1
    assert len(calls.calls()) == 2


async def test_issue_skips_market_without_snapshot_price(tmp_path):
    store = _store(tmp_path)
    recorder = StockThresholdsRecorder(store)
    row = kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market(
        yes_bid_dollars=None, yes_ask_dollars=None,
        last_price_dollars=None))
    # Dimension row only: record at a stamp, then remove the snapshot
    # price by recording a price-less row shape is not possible -- so
    # seed the dimension directly through a snapshot-free path.
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_stock_markets (venue, market_id, event_id,"
            " series, underlying, family, strike_type, strike_low,"
            " strike_high, open_at, close_at, settlement_source, tie_rule,"
            " fee_rate, fee_schedule_json, title, rules_primary,"
            " rules_secondary, rules_sha256, discovered_at) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["venue"], row["market_id"], row["event_id"], row["series"],
             row["underlying"], row["family"], row["strike_type"],
             row["strike_low"], row["strike_high"], row["open_at"],
             row["close_at"], row["settlement_source"], row["tie_rule"],
             row["fee_rate"], row["fee_schedule_json"], row["title"],
             row["rules_primary"], row["rules_secondary"], None,
             "2026-12-01T14:00:00+00:00"))
    recorder.record_underlyings(
        [{"underlying": "^GSPC", "level": 7600.0, "source": "yahoo_chart"}],
        snapshot_at=T1000)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["no_market_price"]


async def test_issue_polymarket_uses_first_stamp_session_reference(tmp_path):
    store = _store(tmp_path)
    recorder = StockThresholdsRecorder(store)
    market = _poly_market()
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                          _poly_event(market), market)
    recorder.record_rows([row], snapshot_at=T1000)
    # First stamp of the day anchors the reference; the level then rises.
    recorder.record_underlyings(
        [{"underlying": "NVDA", "level": 180.0, "source": "yahoo_chart"}],
        snapshot_at=T0930)
    recorder.record_underlyings(
        [{"underlying": "NVDA", "level": 190.0, "source": "yahoo_chart"}],
        snapshot_at=T1000)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"NVDA": 0.02})
    assert receipt["issued"] == 1
    row = calls.calls()[0]
    assert row["strike_used"] == 180.0  # first stamp, not the 10:00 level
    assert row["underlying_level"] == 190.0
    assert row["probability_yes"] > 0.9
    assert '"reference_kind": "session_first_stamp"' in row["features_json"]
    assert row["market_yes_at_issue"] == pytest.approx(0.42)  # mid of 0.40/0.44


async def test_earnings_blackout_and_fail_closed_for_names(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    recorder = StockThresholdsRecorder(store)
    market = _poly_market()
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                          _poly_event(market), market)
    recorder.record_rows([row], snapshot_at=T1000)
    recorder.record_underlyings(
        [{"underlying": "NVDA", "level": 180.0, "source": "yahoo_chart"}],
        snapshot_at=T0930)
    calls = StockCalls(store)
    # NVDA reports today: the index issues, the name does not.
    receipt = await calls.issue(None, now=T1000, earnings={"NVDA"},
                                vols={"SPX": 0.01, "NVDA": 0.02})
    assert receipt["issued"] == 1
    assert receipt["skipped"][row["market_id"]] == "earnings_blackout"
    # Calendar unavailable (earnings=None, no client): indices still
    # issue, single names fail closed.
    t1300 = datetime(2026, 12, 1, 13, 0, tzinfo=ET).astimezone(UTC)
    receipt = await calls.issue(None, now=t1300, earnings=None,
                                vols={"SPX": 0.01, "NVDA": 0.02})
    assert receipt["issued"] == 1
    assert receipt["skipped"][row["market_id"]] == \
        "earnings_calendar_unavailable_fail_closed"


async def test_issue_skips_non_trading_day(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    calls = StockCalls(store)
    saturday = datetime(2026, 12, 5, 10, 0, tzinfo=ET).astimezone(UTC)
    receipt = await calls.issue(None, now=saturday, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["trading_day"] is False
    assert calls.calls() == []


# -- prior-close reference (the strike a Daily Up/Down actually uses) ----


def test_prior_close_from_bars_picks_last_bar_before_the_day():
    bars = [(date(2026, 11, 26), 100.0), (date(2026, 11, 27), 101.5),
            (date(2026, 12, 1), 999.0)]
    # Today's own bar never counts, even when present in the payload.
    assert prior_close_from_bars(bars, date(2026, 12, 1)) == 101.5
    assert prior_close_from_bars(bars, date(2026, 11, 27)) == 100.0
    assert prior_close_from_bars(bars, date(2026, 11, 26)) is None
    assert prior_close_from_bars([], date(2026, 12, 1)) is None


# -- earnings calendar fetch: day cache + retries (2026-12-17 fix) -------


class _EarningsResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload

    def raise_for_status(self):
        assert self.status_code == 200


class _FlakyEarningsClient:
    """Fails the first ``failures`` earnings gets, then succeeds."""

    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    async def get(self, url, params=None, headers=None, timeout=None):
        assert "calendar/earnings" in url
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("read timed out")
        return _EarningsResponse({"data": {"earningsCalendar": [
            {"symbol": "NVDA"}, {"symbol": "abc"}]}})


async def test_earnings_fetch_retries_then_succeeds(tmp_path):
    calls = StockCalls(_store(tmp_path))
    client = _FlakyEarningsClient(failures=2)
    symbols = await calls.fetch_earnings_symbols(client, DAY)
    assert symbols == {"NVDA", "ABC"}
    assert client.calls == 3


async def test_earnings_fetch_cached_for_the_day(tmp_path):
    calls = StockCalls(_store(tmp_path))
    client = _FlakyEarningsClient(failures=0)
    first = await calls.fetch_earnings_symbols(client, DAY)
    # The endpoint dies after the morning window: the afternoon
    # window must reuse the cached calendar, never re-fetch.
    client.failures = 99
    second = await calls.fetch_earnings_symbols(client, DAY)
    assert second == first == {"NVDA", "ABC"}
    assert client.calls == 1


async def test_earnings_fetch_failure_is_not_cached(tmp_path):
    calls = StockCalls(_store(tmp_path))
    client = _FlakyEarningsClient(failures=99)
    assert await calls.fetch_earnings_symbols(client, DAY) is None
    assert client.calls == 3
    client.failures = 3  # endpoint recovers on the next window's try
    assert await calls.fetch_earnings_symbols(client, DAY) == {
        "NVDA", "ABC"}
