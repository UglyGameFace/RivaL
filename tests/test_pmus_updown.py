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


def test_config_flags():
    settings = Settings()
    assert settings.rival_pmus_lane_enabled is True
    assert settings.rival_pmus_collection_seconds == 30
    with pytest.raises(ValueError):
        Settings(rival_pmus_collection_seconds=5)
