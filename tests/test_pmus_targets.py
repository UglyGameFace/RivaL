"""PMUS price-target collection (lane slice 5, 2026-12-01).

Fixtures are live captures from 2026-12-01 (gateway market detail
for BTC/ETH/SOL/XRP one-touch markets, a BBO read, a trimmed search
payload -- search-embedded descriptions stripped and per-event
market lists truncated, identity fields intact -- and trimmed
Deribit book summaries). Pins: the settlement text is the one-touch
60-second TRIMMED MEAN (top/bottom 20% excluded) on the per-coin CF
Benchmarks RTI -- different from the Up/Down lane's 60-price simple
average -- stored verbatim with its sha256; the per-market fee on
detail measured 0.11 (not the probe's search-level 0.095).
"""
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from parlay_bot.perpetuals.pmus_targets import (
    SERIES_SPECS,
    PmusTargetsRecorder,
    deribit_currency,
    discover_markets,
    is_target_candidate,
    parse_target_instrument,
    rounding_from_description,
    scope_for_asset,
    settlement_pin,
    surface_rows,
    target_market_row,
)
from parlay_bot.perpetuals.pmus_updown import parse_bbo
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus_targets"
T0 = datetime(2026, 12, 1, 23, 40, 0, tzinfo=UTC)
SPEC = {spec.asset: spec for spec in SERIES_SPECS}


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _row(name, asset):
    detail = _fixture(name)
    slug = detail["market"]["slug"]
    return target_market_row(SPEC[asset], {"slug": slug}, detail)


# -- scope / discovery -------------------------------------------------------


def test_scopes_split_main_arm_and_sub_arm():
    assert scope_for_asset("BTC") == "targets_btceth"
    assert scope_for_asset("ETH") == "targets_btceth"
    assert scope_for_asset("SOL") == "targets_solxrp"
    assert scope_for_asset("XRP") == "targets_solxrp"


def test_candidate_filter_shapes():
    assert is_target_candidate("BTC", "cpc-btc-hit-h-m-2026-12-65000")
    assert is_target_candidate("BTC", "cpc-btc-hitprice-high-yr-12-31-2026-150k")
    assert is_target_candidate("BTC", "cpc-btc-100k-12-31-2026")
    assert not is_target_candidate("BTC", "cpc-btc-above-yr-12-31-2026-200k")
    assert not is_target_candidate("BTC", "cpc-btc-updown-15m-2026-12-01-2315z")
    assert not is_target_candidate("ETH", "cpc-btc-hit-h-m-2026-12-65000")
    assert is_target_candidate("XRP", "cpcxrp-xrp-hit-h-m-2026-12-1p3")


def test_discovery_from_live_search_fixture():
    found = discover_markets(_fixture("search_bitcoin_hit.json"), SPEC["BTC"])
    slugs = {item["slug"] for item in found}
    assert "cpc-btc-hit-l-m-2026-12-50000" in slugs
    assert "cpc-btc-hitprice-high-yr-12-31-2026-80k" in slugs
    # Terminal above markets are not one-touch candidates.
    assert not any("-above-" in slug for slug in slugs)
    # Dedupe by market id.
    assert len(found) == len({item["market_id"] for item in found})


# -- detail parsing / pins -----------------------------------------------------


def test_detail_row_btc_hit_monthly_low_verbatim_pin():
    detail = _fixture("detail_btc_hit_monthly_low.json")
    row = _row("detail_btc_hit_monthly_low.json", "BTC")
    assert row["strike"] == 50000.0
    assert row["direction"] == "down"
    assert row["horizon"] == "monthly"
    assert row["index_symbol"] == "BRTI"
    assert row["settlement_source"] == (
        "cf_benchmarks_one_touch_trimmed_mean_60s:BRTI")
    assert settlement_pin("BRTI") == row["settlement_source"]
    # Rules text stored verbatim + its sha256.
    assert row["rules_text"] == detail["market"]["description"]
    assert row["rules_sha256"] == hashlib.sha256(
        detail["market"]["description"].encode()).hexdigest()
    assert "trimmed mean" in row["rules_text"]
    assert "top 20% and bottom 20%" in row["rules_text"] or (
        "highest 20% and lowest 20%" in row["rules_text"])
    # Fee measured on market detail: 0.11, not the search-level 0.095.
    assert row["fee_coefficient"] == 0.11
    assert row["rounding_dp"] == 2
    assert row["scope"] == "targets_btceth"


def test_detail_row_annual_short_form_text():
    row = _row("detail_btc_annual_100k.json", "BTC")
    assert row["strike"] == 100000.0
    assert row["direction"] == "up"
    assert row["horizon"] == "yearly"
    assert "crosses the threshold" in row["rules_text"]
    # Short-form text states no rounding: the index map supplies 2dp.
    assert row["rounding_dp"] == 2


def test_detail_rows_per_coin_indices_and_rounding():
    eth = _row("detail_eth_hit_monthly_high.json", "ETH")
    assert eth["index_symbol"] == "ETHUSD_RTI" and eth["strike"] == 2000.0
    sol = _row("detail_sol_hit_monthly_high.json", "SOL")
    assert sol["index_symbol"] == "SOLUSD_RTI" and sol["scope"] == "targets_solxrp"
    # The SOL target text itself rounds to 2dp (its Up/Down pin is 4dp):
    # the market's own description wins.
    assert sol["rounding_dp"] == 2
    xrp = _row("detail_xrp_hit_monthly_high.json", "XRP")
    assert xrp["index_symbol"] == "XRPUSD_RTI" and xrp["rounding_dp"] == 5
    assert xrp["strike"] == 1.3


def test_detail_row_rejects_non_one_touch():
    detail = _fixture("detail_btc_annual_100k.json")
    detail["market"]["assetPriceTerms"]["marketType"] = (
        "ASSET_PRICE_MARKET_TYPE_TERMINAL")
    assert target_market_row(SPEC["BTC"], {"slug": "x"}, detail) is None


def test_rounding_from_description_prefers_text():
    assert rounding_from_description(
        "... averaged, rounded to the nearest 5 decimal places.", "BRTI") == 5
    assert rounding_from_description("no rounding stated", "XRPUSD_RTI") == 5
    assert rounding_from_description(None, "BRTI") == 2


# -- BBO -----------------------------------------------------------------------


def test_bbo_live_fixture_and_empty_book_nulls():
    bbo = parse_bbo(_fixture("bbo_btc_hit_monthly_low.json"))
    assert bbo["best_bid"] == 0.22 and bbo["best_ask"] == 0.23
    empty = parse_bbo({"marketData": {"bestBid": None, "bestAsk": None,
                                      "state": "MARKET_STATE_OPEN"}})
    assert empty["best_bid"] is None and empty["best_ask"] is None


# -- Deribit surface -------------------------------------------------------------


def test_deribit_currency_mapping():
    assert deribit_currency("BTC") == "BTC"
    assert deribit_currency("ETH") == "ETH"
    assert deribit_currency("SOL") == "USDC"
    assert deribit_currency("XRP") == "USDC"


def test_parse_target_instrument_shapes():
    btc = parse_target_instrument("BTC-20NOV26-64000-P")
    assert btc["asset"] == "BTC" and btc["strike"] == 64000.0
    assert btc["option_type"] == "put"
    sol = parse_target_instrument("SOL_USDC-26MAR27-112-P")
    assert sol["asset"] == "SOL" and sol["strike"] == 112.0
    xrp = parse_target_instrument("XRP_USDC-26MAR27-0d52-P")
    assert xrp["asset"] == "XRP" and abs(xrp["strike"] - 0.52) < 1e-12
    assert parse_target_instrument("not-an-option") is None


def test_surface_rows_btc_fixture():
    rows, _skipped = surface_rows(_fixture("deribit_btc_summary.json"),
                                 asset="BTC")
    assert rows and all(r["asset"] == "BTC" for r in rows)
    assert all(r["mark_iv"] > 0 for r in rows)


def test_surface_rows_usdc_fixture_filters_per_asset():
    payload = _fixture("deribit_usdc_summary.json")
    sol, _ = surface_rows(payload, asset="SOL")
    xrp, _ = surface_rows(payload, asset="XRP")
    assert sol and all(r["instrument_name"].startswith("SOL_USDC-")
                       for r in sol)
    assert xrp and all(r["instrument_name"].startswith("XRP_USDC-")
                       for r in xrp)


# -- storage ---------------------------------------------------------------------


def test_recorder_round_trip_and_first_discovery_only(tmp_path):
    store = SQLiteHotStore(tmp_path / "pmus.sqlite")
    recorder = PmusTargetsRecorder(store)
    row = _row("detail_btc_hit_monthly_low.json", "BTC")
    key = recorder.record_market(row, snapshot_at=T0)
    assert key is not None
    # Terms are first-discovery only: a mutated re-record changes nothing.
    again = dict(row, rules_text="mutated", fee_coefficient=0.5)
    assert recorder.record_market(again, snapshot_at=T0) == key
    stored = recorder.markets()
    assert len(stored) == 1 and stored[0]["rules_text"] == row["rules_text"]
    assert stored[0]["fee_coefficient"] == 0.11
    bbo = parse_bbo(_fixture("bbo_btc_hit_monthly_low.json"))
    assert recorder.record_snapshot(key, bbo, snapshot_at=T0)
    assert recorder.snapshots()[0]["best_bid"] == 0.22
    rows, _ = surface_rows(_fixture("deribit_btc_summary.json"), asset="BTC")
    assert recorder.record_surface(rows, snapshot_at=T0) == len(rows)
    assert len(recorder.surface_snapshots(asset="BTC")) == len(rows)


# -- collector pacing / 429 (fix 2026-12-02) ---------------------------------
#
# Measured cause (production diagnosis 2026-12-02): the reads inside
# one capture_series() fired back-to-back (the bot loop paced only
# BETWEEN series); the gateway answers ~45 rapid reads, then HTTP
# 429 (Retry-After: 10) for the rest -- 1,773 per-market failure
# rows in ~3 h against 88 snapshots. The fake gateway below 429s
# BBO calls after a budget, like the venue did in production.

import httpx as _httpx

from parlay_bot.perpetuals.pmus_targets import (
    PmusTargetSeriesSpec as _Spec,
    PmusTargetsRecorder as _TargetsRecorder,
)

_TG_SLUGS = ("cpc-btc-hit-l-m-2026-12-50000",
             "cpc-btc-hit-l-m-2026-12-55000",
             "cpc-btc-hit-l-m-2026-12-60000")
_TG_SPEC = _Spec("Bitcoin hit", "BTC")


def _tg_search_payload():
    return {"events": [{
        "seriesSlug": "btc-hit-monthly", "category": "crypto",
        "markets": [{"id": f"tg-{slug}", "slug": slug}
                    for slug in _TG_SLUGS],
    }]}


def _tg_detail_payload(slug):
    strike = slug.rsplit("-", 1)[-1]
    return {"market": {
        "id": f"tg-{slug}", "slug": slug,
        "description": ("One-touch target. The trimmed mean is "
                        "rounded to the nearest 2 decimal places."),
        "feeCoefficient": 0.11,
        "assetPriceTerms": {
            "marketType": "ASSET_PRICE_MARKET_TYPE_ONE_TOUCH",
            "strike": {"value": strike, "currency": "USD"},
            "direction": "DIRECTION_DOWN",
            "windowStart": "2026-12-01T00:00:00Z",
            "windowEnd": "2027-01-01T00:00:00Z",
            "indexSymbol": "BRTI",
            "horizon": "monthly",
        }}}


def _tg_bbo_payload():
    return {"marketData": {
        "bestBid": {"value": "0.40", "currency": "USD"},
        "bestAsk": {"value": "0.45", "currency": "USD"},
        "lastTradePx": {"value": "0.42", "currency": "USD"},
        "state": "MARKET_STATE_OPEN"}}


class _TgFakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _tg_status_error(status, url, retry_after=None):
    request = _httpx.Request("GET", url)
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = _httpx.Response(status, headers=headers, request=request)
    return _httpx.HTTPStatusError(
        f"{status} error", request=request, response=response)


class _TgFakeGateway:
    """Three BTC hit markets; BBO (or search) 429s on demand."""

    def __init__(self, *, bbo_budget=99, retry_after="0",
                 search_429=False):
        self.bbo_budget = bbo_budget
        self.retry_after = retry_after
        self.search_429 = search_429
        self.bbo_attempts = 0

    async def get(self, url, params=None, headers=None):
        if url.endswith("/v1/search"):
            if self.search_429:
                raise _tg_status_error(429, url,
                                       retry_after=self.retry_after)
            return _TgFakeResponse(_tg_search_payload())
        if "/v1/market/slug/" in url:
            return _TgFakeResponse(
                _tg_detail_payload(url.rsplit("/", 1)[-1]))
        if url.endswith("/bbo"):
            self.bbo_attempts += 1
            if self.bbo_attempts > self.bbo_budget:
                raise _tg_status_error(429, url,
                                       retry_after=self.retry_after)
            return _TgFakeResponse(_tg_bbo_payload())
        raise AssertionError(f"unexpected url {url}")


def _tg_paced_recorder(tmp_path, sleeps):
    async def fake_sleep(seconds):
        sleeps.append(seconds)

    return _TargetsRecorder(
        SQLiteHotStore(tmp_path / "pmus_targets.sqlite"),
        request_delay_seconds=0.01, sleep=fake_sleep)


async def test_target_capture_paces_and_lands_every_market(tmp_path):
    sleeps = []
    recorder = _tg_paced_recorder(tmp_path, sleeps)
    receipt = await recorder.capture_series(
        _TgFakeGateway(), _TG_SPEC, now=T0)
    assert receipt["discovered"] == len(_TG_SLUGS)
    assert receipt["rows"] == len(_TG_SLUGS)
    assert len(recorder.snapshots()) == len(_TG_SLUGS)
    # Pacing delays were applied between gateway requests.
    assert 0.01 in sleeps


async def test_target_429_throttles_series_and_keeps_fetched_rows(tmp_path):
    sleeps = []
    recorder = _tg_paced_recorder(tmp_path, sleeps)
    gateway = _TgFakeGateway(bbo_budget=1, retry_after="2")
    receipt = await recorder.capture_series(
        gateway, _TG_SPEC, now=T0)  # must not raise
    assert receipt["rows"] == 1
    assert receipt.get("throttled") is True
    assert receipt["skipped"] == len(_TG_SLUGS) - 1
    assert len(recorder.snapshots()) == 1
    # Retry-After was honoured (2s, under the 5s cap) via the sleeper.
    assert 2.0 in sleeps


async def test_target_search_429_throttles_without_raising(tmp_path):
    sleeps = []
    recorder = _tg_paced_recorder(tmp_path, sleeps)
    gateway = _TgFakeGateway(search_429=True, retry_after="3")
    receipt = await recorder.capture_series(
        gateway, _TG_SPEC, now=T0)  # must not raise
    assert receipt.get("throttled") is True
    assert receipt["discovered"] == 0
    assert recorder.snapshots() == []
    assert 3.0 in sleeps
