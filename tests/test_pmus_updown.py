"""Polymarket US Up/Down shadow collection (lane slice 1, 2026-12-01).

Replay tests against the probe's saved raw fixtures (copied into
tests/fixtures/pmus): search discovery filtered by series-slug horizon
suffix and category, dedupe by market id, detail parsing with the
settlement pins read from assetPriceTerms, BBO parsing with an empty
book stored as NULL, and the Coinbase ticker shape (verified live
2026-12-01). 4h is excluded by construction.
"""
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from parlay_bot.config import Settings
from parlay_bot.perpetuals.pmus_updown import (
    SERIES_SPECS,
    PmusUpDownRecorder,
    discover_markets,
    horizon_of,
    market_row,
    parse_bbo,
    parse_coinbase_ticker,
    reference_kind,
    settlement_pin,
)
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus"
T0 = datetime(2026, 12, 1, 23, 21, 0, tzinfo=UTC)

SPEC = {spec.asset: spec for spec in SERIES_SPECS}


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "pmus.sqlite")


# -- scope / discovery -------------------------------------------------------


def test_series_scope_matches_the_design():
    assert [(s.asset, s.family, s.horizons) for s in SERIES_SPECS] == [
        ("BTC", "crypto_updown", ("5m", "15m", "1h", "1d")),
        ("ETH", "crypto_updown", ("5m", "15m", "1h", "1d")),
        ("SOL", "crypto_updown", ("5m", "15m", "1h", "1d")),
        ("XRP", "crypto_updown", ("5m", "15m", "1h", "1d")),
        ("WTI", "oil_updown", ("15m", "1d")),
        ("NATGAS", "gas_updown", ("15m", "1d")),
    ]
    assert all("4h" not in s.horizons for s in SERIES_SPECS)


def test_horizon_of_series_slug():
    assert horizon_of("btc-updown-15m") == "15m"
    assert horizon_of("btc-updown-1d") == "1d"
    assert horizon_of("btc-updown-4h") == "4h"
    assert horizon_of("something-else") is None
    assert horizon_of(None) is None


def test_discovery_btc_search_fixture():
    found = discover_markets(_fixture("search_btc_up_or_down.json"), SPEC["BTC"])
    assert {item["horizon"] for item in found} == {"5m", "15m", "1h", "1d"}
    assert all(item["slug"].startswith("cpc-btc-updown-") for item in found)


def test_discovery_dedupes_by_market_id():
    payload = _fixture("search_btc_up_or_down.json")
    payload["events"] = payload["events"] + payload["events"][:1]
    found = discover_markets(payload, SPEC["BTC"])
    ids = [item["market_id"] for item in found]
    assert len(ids) == len(set(ids))


def test_discovery_excludes_4h_and_wrong_category():
    payload = {"events": [
        {"slug": "btc-updown-4h-x", "seriesSlug": "btc-updown-4h",
         "category": "crypto",
         "markets": [{"id": "1", "slug": "cpc-btc-updown-4h-x"}]},
        {"slug": "btc-updown-15m-y", "seriesSlug": "btc-updown-15m",
         "category": "sports",
         "markets": [{"id": "2", "slug": "cpc-btc-updown-15m-y"}]},
    ]}
    assert discover_markets(payload, SPEC["BTC"]) == []


def test_discovery_wti_and_natgas_fixtures():
    wti = discover_markets(_fixture("search_wti_up_or_down.json"), SPEC["WTI"])
    assert {item["horizon"] for item in wti} == {"15m", "1d"}
    assert all(item["slug"].startswith("cpwtif-") for item in wti)
    gas = discover_markets(
        _fixture("search_natgas_up_or_down.json"), SPEC["NATGAS"])
    assert {item["horizon"] for item in gas} == {"15m", "1d"}
    assert all(item["slug"].startswith("cpngf-") for item in gas)


# -- detail parsing / pins -----------------------------------------------------


def test_market_row_btc_detail_fixture():
    detail = _fixture("detail_btc_15m.json")
    discovered = {"slug": "cpc-btc-updown-15m-2026-12-01-2315z",
                  "horizon": "15m"}
    row = market_row(SPEC["BTC"], discovered, detail)
    assert row is not None
    assert row["family"] == "crypto_updown"
    assert row["asset"] == "BTC"
    assert row["horizon"] == "15m"
    assert row["index_symbol"] == "BRTI"
    assert row["price_to_beat"] == pytest.approx(59694.27)
    assert row["rounding_dp"] == 2
    assert row["settlement_source"] == "cf_benchmarks_rti:BRTI"
    # The detail read is authoritative for the fee: the probe's search
    # rows showed 0.095, this market's detail payload states its own
    # coefficient, and the row must carry the detail's value verbatim.
    assert row["fee_coefficient"] == pytest.approx(
        detail["market"]["feeCoefficient"])
    assert row["window_start"] == "2026-12-01T23:15:00Z"
    assert row["window_end"] == "2026-12-01T23:30:00Z"
    assert row["contract_terms_url"]
    assert row["rules_sha256"]


def test_market_row_requires_asset_price_terms():
    detail = _fixture("detail_btc_15m.json")
    stripped = {"market": {k: v for k, v in detail["market"].items()
                           if k != "assetPriceTerms"}}
    assert market_row(SPEC["BTC"], {"slug": "x", "horizon": "15m"},
                      stripped) is None


def test_settlement_pins_and_rounding_map():
    assert settlement_pin("crypto_updown", "SOLUSD_RTI") == \
        "cf_benchmarks_rti:SOLUSD_RTI"
    assert settlement_pin("oil_updown", None) == \
        "chainlink_futures_mid:NY-USOIL/USD"
    assert settlement_pin("gas_updown", None) == \
        "chainlink_futures_mid:NatGas/USD"
    assert reference_kind("BTC") == "spot_proxy_not_brti"
    assert reference_kind("WTI") == "yahoo_futures"


# -- BBO ------------------------------------------------------------------------


def test_parse_bbo_fixture():
    bbo = parse_bbo(_fixture("bbo_btc_15m.json"))
    assert bbo["best_bid"] == pytest.approx(0.22)
    assert bbo["best_ask"] == pytest.approx(0.23)
    assert bbo["last_price"] == pytest.approx(0.23)
    assert bbo["open_interest"] == pytest.approx(17900.97)
    assert bbo["state"] == "MARKET_STATE_OPEN"


def test_parse_bbo_empty_book_is_null_not_zero():
    bbo = parse_bbo(_fixture("bbo_empty_book.json"))
    assert bbo["best_bid"] is None
    assert bbo["best_ask"] is None


def test_empty_book_snapshot_stores_null(tmp_path):
    store = _store(tmp_path)
    recorder = PmusUpDownRecorder(store)
    detail = _fixture("detail_btc_15m.json")
    row = market_row(SPEC["BTC"],
                     {"slug": "cpc-btc-updown-15m-2026-12-01-2315z",
                      "horizon": "15m"}, detail)
    key = recorder.record_market(row, snapshot_at=T0)
    assert key is not None
    assert recorder.record_snapshot(
        key, parse_bbo(_fixture("bbo_empty_book.json")), snapshot_at=T0)
    snap = recorder.snapshots()[0]
    assert snap["best_bid"] is None and snap["best_ask"] is None
    # First-discovery terms are not overwritten by a later record.
    assert recorder.record_market(row, snapshot_at=T0) == key
    assert len(recorder.markets()) == 1


# -- underlying proxies ------------------------------------------------------------


def test_parse_coinbase_ticker_live_shape():
    payload = {"ask": "59624.76", "bid": "59624.75",
               "price": "59624.76", "size": "0.05",
               "time": "2026-12-01T23:27:43Z"}
    assert parse_coinbase_ticker(payload) == pytest.approx(59624.76)
    assert parse_coinbase_ticker({}) is None
    assert parse_coinbase_ticker({"price": "n/a"}) is None


def test_record_underlyings_sources(tmp_path):
    store = _store(tmp_path)
    recorder = PmusUpDownRecorder(store)
    written = recorder.record_underlyings(
        [{"asset": "BTC", "level": 59624.76, "source": "coinbase_spot"},
         {"asset": "WTI", "level": 86.07, "source": "yahoo_chart"},
         {"asset": "ETH", "level": None, "source": "coinbase_spot"}],
        snapshot_at=T0)
    assert written == 2
    rows = recorder.underlying_snapshots()
    assert {(r["asset"], r["source"]) for r in rows} == {
        ("BTC", "coinbase_spot"), ("WTI", "yahoo_chart")}


# -- collector pacing / 429 / rotation (fix 2026-12-01) -----------------------
#
# Measured cause (production diagnosis 2026-12-01): unpaced BBO fan-out
# trips the gateway's 429 partway through each cycle and the fixed
# series order starves the tail. The fake transport below 429s BBO
# calls after a per-cycle budget, like the venue did in production.

import httpx  # noqa: E402

_INDEX = {"BTC": "BRTI", "ETH": "ETHUSD_RTI", "SOL": "SOLUSD_RTI",
          "XRP": "XRPUSD_RTI"}
_ASSETS = ("BTC", "ETH", "SOL", "XRP", "WTI", "NATGAS")


def _slug(asset):
    return f"fake-{asset.lower()}-updown-15m"


def _search_payload(asset):
    spec = SPEC[asset]
    return {"events": [{
        "slug": f"{asset.lower()}-updown-15m-event",
        "seriesSlug": f"{asset.lower()}-updown-15m",
        "category": spec.category,
        "markets": [{"id": f"id-{asset}", "slug": _slug(asset)}],
    }]}


def _detail_payload(asset):
    return {"market": {
        "id": f"id-{asset}", "slug": _slug(asset),
        "description": f"{asset} up or down",
        "feeCoefficient": 0.11,
        "assetPriceTerms": {
            "indexSymbol": _INDEX.get(asset),
            "horizon": "15m",
            "windowStart": "2026-12-01T23:15:00Z",
            "windowEnd": "2026-12-01T23:30:00Z",
            "priceToBeat": {"value": "100.0", "currency": "USD"},
            "asset": {"symbol": asset},
            "priceDecimals": 2,
        }}}


def _bbo_payload():
    return {"marketData": {
        "bestBid": {"value": "0.40", "currency": "USD"},
        "bestAsk": {"value": "0.45", "currency": "USD"},
        "lastTradePx": {"value": "0.42", "currency": "USD"},
        "state": "MARKET_STATE_OPEN"}}


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeGateway:
    """One market per series; BBO calls 429 once the budget is spent."""

    def __init__(self, *, bbo_budget, retry_after="0"):
        self.bbo_budget = bbo_budget
        self.retry_after = retry_after
        self.bbo_attempts = 0
        self._by_query = {spec.query: spec.asset for spec in SERIES_SPECS}
        self._by_slug = {_slug(asset): asset for asset in _ASSETS}

    def reset_cycle(self):
        self.bbo_attempts = 0

    async def get(self, url, params=None, headers=None):
        params = params or {}
        if url.endswith("/v1/search"):
            return _FakeResponse(_search_payload(self._by_query[params["query"]]))
        if "/v1/market/slug/" in url:
            return _FakeResponse(_detail_payload(self._by_slug[url.rsplit("/", 1)[-1]]))
        if url.endswith("/bbo"):
            self.bbo_attempts += 1
            if self.bbo_attempts > self.bbo_budget:
                request = httpx.Request("GET", url)
                response = httpx.Response(
                    429, headers={"Retry-After": self.retry_after},
                    request=request)
                raise httpx.HTTPStatusError(
                    "429 Too Many Requests", request=request,
                    response=response)
            return _FakeResponse(_bbo_payload())
        raise AssertionError(f"unexpected url {url}")


def _paced_recorder(tmp_path, sleeps):
    async def fake_sleep(seconds):
        sleeps.append(seconds)

    recorder = PmusUpDownRecorder(
        _store(tmp_path), request_delay_seconds=0.01, sleep=fake_sleep)

    async def no_underlyings(client, *, now):
        return {"assets": 0, "rows": 0}

    recorder.capture_underlyings = no_underlyings
    return recorder


async def test_rotation_lets_tail_series_land_snapshots_across_cycles(tmp_path):
    from datetime import timedelta

    sleeps = []
    recorder = _paced_recorder(tmp_path, sleeps)
    gateway = _FakeGateway(bbo_budget=4)
    # Cycle 1 starts at BTC: BTC/ETH/SOL/XRP land, WTI/NATGAS throttle.
    receipt1 = await recorder.capture(gateway, now=T0)
    assert receipt1["WTI"].get("throttled") is True
    gateway.reset_cycle()
    # Cycle 2 rotates the start to ETH, so WTI is inside the budget.
    await recorder.capture(gateway, now=T0 + timedelta(seconds=30))
    keys = {row["market_key"]: row["slug"] for row in recorder.markets()}
    snapped = {keys[row["market_key"]] for row in recorder.snapshots()}
    # Later series that starved under the fixed order now have rows.
    assert _slug("SOL") in snapped
    assert _slug("XRP") in snapped
    assert _slug("WTI") in snapped


async def test_429_cycle_completes_and_keeps_fetched_rows(tmp_path):
    sleeps = []
    recorder = _paced_recorder(tmp_path, sleeps)
    gateway = _FakeGateway(bbo_budget=1, retry_after="2")
    receipt = await recorder.capture(gateway, now=T0)  # must not raise
    assert len(recorder.snapshots()) == 1
    assert receipt["BTC"]["rows"] == 1
    assert receipt["NATGAS"].get("throttled") is True
    # Retry-After was honoured (2s, under the 5s cap) via the sleeper.
    assert 2.0 in sleeps
    # Pacing delays were applied between gateway requests.
    assert 0.01 in sleeps


def test_bbo_priority_orders_in_window_before_far_future():
    from parlay_bot.perpetuals.pmus_updown import bbo_priority

    now = datetime(2026, 12, 1, 23, 20, 0, tzinfo=UTC)
    in_window = {"window_start": "2026-12-01T23:15:00Z",
                 "window_end": "2026-12-01T23:30:00Z"}
    near = {"window_start": "2026-12-01T23:21:00Z",
            "window_end": "2026-12-01T23:36:00Z"}
    far = {"window_start": "2026-12-02T23:15:00Z",
           "window_end": "2026-12-02T23:30:00Z"}
    assert bbo_priority(in_window, now=now) < bbo_priority(near, now=now)
    assert bbo_priority(near, now=now) < bbo_priority(far, now=now)


def test_config_flags():
    settings = Settings()
    assert settings.rival_pmus_lane_enabled is True
    assert settings.rival_pmus_collection_seconds == 30
    with pytest.raises(ValueError):
        Settings(rival_pmus_collection_seconds=5)
