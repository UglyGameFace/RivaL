"""Stock baseline issuance (lane slice 2, 2026-12-01).

The baseline (stock-baseline-v1) issues on every DUD market at the
10:00/13:00 ET windows, freezing the market price and the fair-value
features on the call row. Fair value is a deterministic digital
option: deep ITM -> ~1, deep OTM -> ~0, ATM -> ~0.5, monotone in vol
and time. Polymarket DUD has no stored strike, so its reference is
the underlying level at the day's first snapshot stamp -- pinned here
so the approximation can never silently change.
"""
import logging
import math
from datetime import UTC, date, datetime, time, timedelta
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
from parlay_bot.perpetuals.stock_outcomes import StockOutcomeSettler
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
        # The endpoint's real payload shape (measured 2026-12-18):
        # rows live at data.rows.
        return _EarningsResponse({"data": {"rows": [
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


# -- earnings calendar: parsing, persistence, prefetch (2026-12-18 fix) --


def test_parse_earnings_calendar_shapes():
    from parlay_bot.perpetuals.stock_thresholds import (
        parse_earnings_calendar,
    )
    # The real payload shape: rows at data.rows.
    assert parse_earnings_calendar({"data": {"rows": [
        {"symbol": "nvda"}, {"symbol": "AAPL"}, {"symbol": ""},
        {"name": "no symbol"}]}}) == {"NVDA", "AAPL"}
    # A day with nobody reporting is an empty set, not a failure.
    assert parse_earnings_calendar({"data": {"rows": []}}) == set()
    # The venue's no-calendar shape (weekends/holidays, measured
    # 2026-12-18): full envelope, rows null -- a calendar actually
    # read, saying nobody reports.
    assert parse_earnings_calendar({"data": {
        "asOf": "Sat, Dec 19, 2026", "headers": {"symbol": "Symbol"},
        "rows": None}}) == set()
    # The legacy key is accepted as a defensive alternate.
    assert parse_earnings_calendar({"data": {"earningsCalendar": [
        {"symbol": "MSFT"}]}}) == {"MSFT"}
    # Anything unreadable is a failed fetch (None), never an
    # invented empty calendar.
    assert parse_earnings_calendar({"data": {}}) is None
    assert parse_earnings_calendar({"data": None}) is None
    assert parse_earnings_calendar({"data": {"rows": "oops"}}) is None
    assert parse_earnings_calendar({"status": {"rCode": 400}}) is None
    assert parse_earnings_calendar(None) is None
    assert parse_earnings_calendar("not a dict") is None


class _CalendarClient:
    """Scriptable earnings endpoint; every other URL is an inert
    Yahoo chart response (Yahoo was healthy on 2026-12-18 -- only
    the Nasdaq endpoint was dead).

    ``calendars`` maps ISO date -> symbols served for that date;
    ``dead`` makes every earnings request raise (the Dec-18 shape:
    the endpoint tarpits and no fetch succeeds all day).
    """

    def __init__(self, calendars=None, dead=False):
        self.calendars = calendars or {}
        self.dead = dead
        self.earnings_calls = []  # (date, headers) per attempt

    async def get(self, url, params=None, headers=None, timeout=None):
        if "calendar/earnings" in url:
            self.earnings_calls.append((params["date"], headers))
            if self.dead:
                raise TimeoutError("read timed out")
            symbols = self.calendars.get(params["date"], [])
            return _EarningsResponse({"data": {"rows": [
                {"symbol": s} for s in symbols]}})
        return _EarningsResponse({"chart": {"result": []}})


async def test_earnings_fetch_sends_browser_headers(tmp_path):
    # Nasdaq tarpits non-browser header shapes (measured
    # 2026-12-18): the fix must keep sending the full browser set.
    calls = StockCalls(_store(tmp_path))
    client = _CalendarClient({DAY.isoformat(): ["NVDA"]})
    assert await calls.fetch_earnings_symbols(client, DAY) == {"NVDA"}
    _day, headers = client.earnings_calls[0]
    assert "Chrome" in headers["User-Agent"]
    assert headers["Sec-Fetch-Site"] == "same-origin"
    assert headers["Sec-Fetch-Mode"] == "cors"
    assert headers["Sec-Fetch-Dest"] == "empty"


async def test_earnings_fetch_persists_calendar(tmp_path):
    store = _store(tmp_path)
    calls = StockCalls(store)
    client = _CalendarClient({DAY.isoformat(): ["NVDA", "abc"]})
    assert await calls.fetch_earnings_symbols(client, DAY) == {
        "NVDA", "ABC"}
    persisted = calls._read_persisted_earnings_calendar(DAY)
    assert persisted is not None
    symbols, fetched_at, source = persisted
    assert symbols == {"NVDA", "ABC"}
    assert fetched_at  # a real stamp, recorded at fetch time
    assert source == "nasdaq"


async def test_earnings_calendar_survives_restart_and_outage(tmp_path):
    # The 2026-12-18 shape: the endpoint is dead all day and the
    # container restarts (17:46Z) -- the in-memory cache is gone,
    # so the persisted copy is the only thing standing between
    # issuance and a burned day.
    store = _store(tmp_path)
    morning = StockCalls(store)
    live = _CalendarClient({DAY.isoformat(): ["AAPL"]})
    assert await morning.fetch_earnings_symbols(live, DAY) == {"AAPL"}
    restarted = StockCalls(store)  # fresh instance, empty memory
    dead = _CalendarClient(dead=True)
    assert await restarted.fetch_earnings_symbols(dead, DAY) == {"AAPL"}


async def test_earnings_failure_never_overwrites_persisted(tmp_path):
    store = _store(tmp_path)
    calls = StockCalls(store)
    live = _CalendarClient({DAY.isoformat(): ["NVDA"]})
    assert await calls.fetch_earnings_symbols(live, DAY) == {"NVDA"}
    # Age the stored copy: a calendar fetched days earlier for
    # this date is still the valid copy for the date.
    with store.connect() as conn:
        conn.execute(
            "UPDATE rival_stock_earnings_calendar SET fetched_at=? "
            "WHERE day=?", ("2026-11-28T12:00:00+00:00", DAY.isoformat()))
    restarted = StockCalls(store)
    dead = _CalendarClient(dead=True)
    assert await restarted.fetch_earnings_symbols(dead, DAY) == {"NVDA"}
    symbols, fetched_at, _source = \
        restarted._read_persisted_earnings_calendar(DAY)
    assert symbols == {"NVDA"}
    assert fetched_at == "2026-11-28T12:00:00+00:00"  # untouched


async def test_earnings_fail_closed_only_with_no_copy_anywhere(tmp_path):
    store = _store(tmp_path)
    calls = StockCalls(store)
    dead = _CalendarClient(dead=True)
    assert await calls.fetch_earnings_symbols(dead, DAY) is None
    # And the failures wrote nothing: fail-closed stays honest.
    assert calls._read_persisted_earnings_calendar(DAY) is None


async def test_prefetch_populates_today_and_next_trading_day(tmp_path):
    store = _store(tmp_path)
    calls = StockCalls(store)
    friday = date(2026, 12, 18)
    monday = date(2026, 12, 21)
    client = _CalendarClient({
        friday.isoformat(): ["CCL"], monday.isoformat(): ["PAYX"]})
    receipt = await calls.prefetch_earnings(client, day=friday)
    # Friday's prefetch persists Monday's calendar too -- the
    # weekend cannot strand Monday morning.
    assert receipt == {friday.isoformat(): "fetched",
                       monday.isoformat(): "fetched"}
    assert calls._read_persisted_earnings_calendar(friday)[0] == {"CCL"}
    assert calls._read_persisted_earnings_calendar(monday)[0] == {"PAYX"}
    assert calls._read_persisted_earnings_calendar(
        date(2026, 12, 19)) is None  # no weekend dates fetched
    assert calls._read_persisted_earnings_calendar(
        date(2026, 12, 20)) is None
    # A second prefetch finds both copies and fetches nothing.
    calls2 = StockCalls(store)
    receipt = await calls2.prefetch_earnings(client, day=friday)
    assert receipt == {friday.isoformat(): "persisted",
                       monday.isoformat(): "persisted"}
    assert len(client.earnings_calls) == 2


async def test_prefetch_failure_is_a_receipt_not_a_crash(tmp_path):
    calls = StockCalls(_store(tmp_path))
    dead = _CalendarClient(dead=True)
    receipt = await calls.prefetch_earnings(
        dead, day=date(2026, 12, 18))
    assert receipt == {"2026-12-18": "failed", "2026-12-21": "failed"}


def _seed_kalshi_and_name(store):
    _seed_kalshi(store)
    recorder = StockThresholdsRecorder(store)
    market = _poly_market()
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                          _poly_event(market), market)
    recorder.record_rows([row], snapshot_at=T1000)
    recorder.record_underlyings(
        [{"underlying": "NVDA", "level": 180.0, "source": "yahoo_chart"}],
        snapshot_at=T0930)
    return row


async def test_issuance_after_restart_uses_persisted_calendar(tmp_path):
    # Dec-18 replay: prior prefetch persisted today's calendar,
    # the endpoint is dead all day, the container restarted --
    # single names must still issue from the persisted copy.
    store = _store(tmp_path)
    row = _seed_kalshi_and_name(store)
    before = StockCalls(store)
    live = _CalendarClient({DAY.isoformat(): ["AAPL"]})
    assert await before.fetch_earnings_symbols(live, DAY) == {"AAPL"}
    restarted = StockCalls(store)
    dead = _CalendarClient(dead=True)
    receipt = await restarted.issue(
        dead, now=T1000, earnings=None,
        vols={"SPX": 0.01, "NVDA": 0.02})
    assert receipt["issued"] == 2  # Kalshi SPX + NVDA
    assert row["market_id"] not in receipt["skipped"]


async def test_issuance_blackout_from_persisted_calendar(tmp_path):
    # The persisted copy is a real calendar, not a rubber stamp:
    # a name on it is still blacked out after a restart + outage.
    store = _store(tmp_path)
    row = _seed_kalshi_and_name(store)
    before = StockCalls(store)
    live = _CalendarClient({DAY.isoformat(): ["NVDA"]})
    assert await before.fetch_earnings_symbols(live, DAY) == {"NVDA"}
    restarted = StockCalls(store)
    dead = _CalendarClient(dead=True)
    receipt = await restarted.issue(
        dead, now=T1000, earnings=None,
        vols={"SPX": 0.01, "NVDA": 0.02})
    assert receipt["issued"] == 1  # Kalshi SPX only
    assert receipt["skipped"][row["market_id"]] == "earnings_blackout"


async def test_issuance_fail_closed_with_dead_endpoint_and_no_copy(
        tmp_path):
    # The honest limit: endpoint dead AND nothing persisted --
    # single names still fail closed, indices still issue.
    store = _store(tmp_path)
    row = _seed_kalshi_and_name(store)
    calls = StockCalls(store)
    dead = _CalendarClient(dead=True)
    receipt = await calls.issue(
        dead, now=T1000, earnings=None,
        vols={"SPX": 0.01, "NVDA": 0.02})
    assert receipt["issued"] == 1
    assert receipt["skipped"][row["market_id"]] == \
        "earnings_calendar_unavailable_fail_closed"


# -- issuance guard: never issue on a closed / settled market (2026-12-19) --
#
# The 2026-12-18 shape: the lane loop's window bookkeeping is
# in-memory, so the earnings-fix deploy restart at 23:37Z replayed
# both of the day's windows 2h37m after the 21:00Z close. Earnings
# (freshly persisted by the same deploy) no longer failed closed,
# and issue() priced the settled markets off their final snapshots
# (0.001/0.999) with zero hours-to-close: 14 degenerate calls,
# probability 1.0, all graded as wins. These tests pin the guard in
# issue() itself: closed, settled, and extreme-priced markets are
# refused on every entry point, and normal windows are untouched.

T2100 = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
T1837 = datetime(2026, 12, 1, 18, 37, tzinfo=ET).astimezone(UTC)


def _seed_poly_name(store, *, snapshot_at=T1000, **market_overrides):
    recorder = StockThresholdsRecorder(store)
    market = _poly_market(**market_overrides)
    row = poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                          _poly_event(market), market)
    recorder.record_rows([row], snapshot_at=snapshot_at)
    recorder.record_underlyings(
        [{"underlying": "NVDA", "level": 180.0, "source": "yahoo_chart"}],
        snapshot_at=T0930)
    return recorder, row


async def test_issue_refuses_closed_markets_on_restart_replay(tmp_path):
    store = _store(tmp_path)
    recorder = _seed_kalshi(store)
    # Final close stamps carry the settled prices, as on 2026-12-18.
    recorder.record_rows(
        [kalshi_market_row(KALSHI_SPEC["KXINXDUD"], _kalshi_market(
            yes_bid_dollars="0.9990", yes_ask_dollars="1.0000",
            last_price_dollars="0.9990"))],
        snapshot_at=T2100)
    poly_recorder, _poly_row = _seed_poly_name(store)
    poly_recorder.record_rows(
        [poly_market_row("NVDA", "dud", "nvda-daily-up-down",
                         _poly_event(_poly_market(
                             bestBid=0.998, bestAsk=1.0,
                             lastTradePrice=0.999)),
                         _poly_market(bestBid=0.998, bestAsk=1.0,
                                      lastTradePrice=0.999))],
        snapshot_at=T2100)
    calls = StockCalls(store)
    # The restart replay fires BOTH windows after the close; the
    # earnings calendar is available (persisted), so nothing else
    # can save the batch -- the close guard has to.
    for window in (time(10, 0), time(13, 0)):
        receipt = await calls.issue(
            None, now=T1837, window=window, earnings=set(),
            vols={"SPX": 0.01, "NVDA": 0.02})
        assert receipt["issued"] == 0
        assert set(receipt["skipped"].values()) == {"market_closed"}
    assert calls.calls() == []


async def test_closed_market_refusal_is_not_logged_at_error(
        tmp_path, caplog):
    # The market-closed refusal is a designed outcome (a restart
    # replaying an already-issued window), not a fault: it must keep
    # firing and keep logging, but below ERROR so the problem-log
    # census stops minting false error findings on every post-close
    # restart (2026-12-21: 80 in one evening).
    store = _store(tmp_path)
    _seed_kalshi(store)
    calls = StockCalls(store)
    with caplog.at_level(logging.INFO,
                         logger="parlay_bot.perpetuals.stock_calls"):
        receipt = await calls.issue(None, now=T2100, earnings=set(),
                                    vols={"SPX": 0.01})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_closed"]
    assert calls.calls() == []
    refusals = [r for r in caplog.records
                if "stock issuance refused: market already closed"
                in r.getMessage()]
    assert refusals
    assert all(r.levelno < logging.ERROR for r in refusals)


async def test_issue_refuses_market_at_its_close_instant(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T2100, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_closed"]
    assert calls.calls() == []


async def test_issue_refuses_settled_market_before_close(tmp_path):
    store = _store(tmp_path)
    _seed_kalshi(store)
    StockOutcomeSettler(store).initialize()
    with store.connect() as conn:
        market_key = conn.execute(
            "SELECT market_key FROM rival_stock_markets").fetchone()[0]
        conn.execute(
            "INSERT INTO rival_stock_grades (call_id, market_key,"
            " graded_at, venue_result, outcome, outcome_value) VALUES"
            " (1, ?, '2026-12-01T22:00:00+00:00', 'yes', 'win', 1.0)",
            (market_key,))
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"SPX": 0.01})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_settled"]
    assert calls.calls() == []


async def test_issue_refuses_extreme_prices_before_close(tmp_path):
    # High extreme: a settled-looking 0.999 mid during live hours.
    store = _store(tmp_path)
    _seed_poly_name(store, bestBid=0.998, bestAsk=1.0,
                    lastTradePrice=0.999)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"NVDA": 0.02})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_price_extreme"]
    # Low extreme: a 0.001 mid is the other side of the same corpse.
    store = _store(tmp_path)
    _seed_poly_name(store, bestBid=0.0, bestAsk=0.002,
                    lastTradePrice=0.001)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"NVDA": 0.02})
    assert receipt["issued"] == 0
    assert list(receipt["skipped"].values()) == ["market_price_extreme"]
    assert calls.calls() == []


async def test_issue_just_inside_extremes_still_issues(tmp_path):
    # 0.998 is a lopsided but live price late in a session; the guard
    # must not eat legitimate deep-ITM issuance.
    store = _store(tmp_path)
    _seed_poly_name(store, bestBid=0.996, bestAsk=1.0,
                    lastTradePrice=0.998)
    calls = StockCalls(store)
    receipt = await calls.issue(None, now=T1000, earnings=set(),
                                vols={"NVDA": 0.02})
    assert receipt["issued"] == 1
