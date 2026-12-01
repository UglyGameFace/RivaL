"""Perp-context export bridge (perp_context_export).

The weekly trainer cannot reach the bot's Postgres, so the v2/v3
perp_context feature group was defined-but-unfed and the census never
carried a perp_context section. These tests pin the bridge:

- records-backup day payloads round-trip into raw context rows;
- the v3 frame build's asof join never lets a bar see a context row
  observed after it (point-in-time, no look-ahead);
- the census section computes daily_track_ready truthfully from real
  day counts (27 days false, 28 days on 3 venues true, 28 days on 2
  venues false);
- census_summary carries the section instead of dropping it;
- the sweep degrades to contexts=None cleanly when no export exists.
"""
from __future__ import annotations

import gzip
import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features_v3 as v3
from parlay_bot.research import perp_context_export as export
from parlay_bot.research.archive_training import census_summary
from parlay_bot.research.weekly_archive import _build_v3_frames

PC_FEATURES = ("pc_funding", "pc_funding_chg_24h", "pc_funding_xdisp",
               "pc_basis", "pc_oi_chg_24h")


def _row(venue="bitget", contract="BTCUSDT", quote="USDT",
         observed_at="2026-11-30T00:00:00+00:00", mark=100.0, oracle=99.0,
         funding=0.0001, oi=12.5):
    return {"venue": venue, "contract": contract, "quote": quote,
            "observed_at": observed_at, "mark_price": mark,
            "oracle_price": oracle, "funding_rate": funding,
            "open_interest_base": oi}


def _payload(rows):
    text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    return gzip.compress(text.encode())


def test_parse_payloads_round_trip_and_dedupe():
    day1 = [_row(observed_at="2026-11-30T00:05:00+00:00"),
            _row(venue="deribit", contract="BTC_USDC-PERPETUAL", quote="USDC",
                 observed_at="2026-11-30T00:05:00+00:00", funding=0.0002)]
    day2 = [_row(observed_at="2026-12-01T00:05:00+00:00", funding=0.0003)]
    rows = export.parse_context_payloads([_payload(day2), _payload(day1),
                                          _payload(day1)])
    assert [r["observed_at"] for r in rows] == [
        "2026-11-30T00:05:00+00:00", "2026-11-30T00:05:00+00:00",
        "2026-12-01T00:05:00+00:00"]
    assert rows[0]["funding_rate"] == 0.0001
    assert rows[2]["funding_rate"] == 0.0003


def test_parse_payloads_rejects_conflicting_duplicate_and_bad_shape():
    a = _row(funding=0.0001)
    b = _row(funding=0.0009)
    with pytest.raises(ValueError):
        export.parse_context_payloads([_payload([a]), _payload([b])])
    bad = _row()
    del bad["funding_rate"]
    with pytest.raises(ValueError):
        export.parse_context_payloads([_payload([bad])])


def test_contexts_for_asset_includes_kucoin_xbt_as_btc():
    rows = [_row(contract="BTCUSDT"),
            _row(venue="kucoin", contract="XBTUSDTM"),
            _row(venue="deribit", contract="BTC_USDC-PERPETUAL", quote="USDC"),
            _row(contract="ETHUSDT")]
    btc = export.contexts_for_asset(rows, "BTC")
    assert {r["venue"] for r in btc} == {"bitget", "kucoin", "deribit"}
    assert export.contexts_for_asset(rows, "ETH") == [rows[3]]
    assert export.contexts_for_asset(rows, "SOL") == []


def _candles(start="2026-11-29T00:00:00Z", periods=600):
    idx = pd.date_range(start, periods=periods, freq="5min", tz="UTC")
    close = pd.Series(np.linspace(100.0, 110.0, periods), index=idx)
    return pd.DataFrame({"open": close, "high": close * 1.001,
                         "low": close * 0.999, "close": close,
                         "volume": 1.0, "trades": 1}, index=idx)


def test_v3_frames_asof_never_sees_future_context():
    candles = _candles()
    frames = {"bitget|BTCUSDT|USDT": (candles, candles)}
    early = _row(observed_at="2026-11-29T01:00:00+00:00", funding=0.0011,
                 mark=101.0, oracle=100.0, oi=10.0)
    future = _row(observed_at="2026-11-30T12:00:00+00:00", funding=0.0099,
                  mark=105.0, oracle=100.0, oi=99.0)
    built = _build_v3_frames(frames, asset="BTC", market_data=None,
                             reference_frames=None, contexts=[early, future])
    features = built["bitget|BTCUSDT|USDT"][1]
    # Bars before the first context see nothing.
    assert pd.isna(features.loc["2026-11-29T00:55:00Z", "pc_funding"])
    # Bars after the early context but before the future one carry the
    # EARLY row's values -- the future row must not leak backwards.
    mid = features.loc["2026-11-30T06:00:00Z"]
    assert mid["pc_funding"] == pytest.approx(0.0011)
    assert mid["pc_basis"] == pytest.approx(0.01)
    # Bars after the future context carry its values.
    late = features.loc["2026-11-30T13:00:00Z"]
    assert late["pc_funding"] == pytest.approx(0.0099)


def test_v3_frames_without_contexts_leave_group_nan():
    candles = _candles()
    frames = {"bitget|BTCUSDT|USDT": (candles, candles)}
    built = _build_v3_frames(frames, asset="BTC", market_data=None,
                             reference_frames=None, contexts=None)
    features = built["bitget|BTCUSDT|USDT"][1]
    for name in PC_FEATURES:
        assert features[name].isna().all(), name


def _history_rows(days: int, venues: tuple[str, ...]):
    rows = []
    start = date(2026, 11, 30)
    for venue in venues:
        contract = {"bitget": "BTCUSDT", "deribit": "BTC_USDC-PERPETUAL",
                    "kucoin": "XBTUSDTM", "hyperliquid": "BTC"}[venue]
        quote = "USDC" if venue == "deribit" else "USDT"
        for offset in range(days):
            day = start + timedelta(days=offset)
            rows.append(_row(venue=venue, contract=contract, quote=quote,
                             observed_at=f"{day.isoformat()}T00:05:00+00:00"))
    return rows


def test_census_section_readiness_math():
    three = ("bitget", "deribit", "kucoin")
    section27 = export.census_section(_history_rows(27, three))
    assert section27["measured"] is True
    assert section27["daily_track_ready"] is False
    assert section27["venues"]["bitget"]["days"] == 27
    assert section27["max_days"] == 27

    section28 = export.census_section(_history_rows(28, three))
    assert section28["daily_track_ready"] is True
    assert section28["venues_with_28_days"] == 3
    assert section28["daily_track_reason"] is None

    section_two_venues = export.census_section(
        _history_rows(28, ("bitget", "deribit")))
    assert section_two_venues["daily_track_ready"] is False
    assert section_two_venues["venues_with_28_days"] == 2
    assert section_two_venues["max_days"] == 28


def test_census_section_names_funding_interval_absence():
    section = export.census_section(_history_rows(1, ("deribit",)))
    assert section["funding_interval_hours"] == {"deribit": 8}
    assert "not stored" in section["funding_interval_note"]


def test_census_summary_carries_perp_context_section(tmp_path):
    path = tmp_path / "drive-source-census.json"
    section = export.census_section(_history_rows(28, ("bitget", "deribit",
                                                       "kucoin")))
    path.write_text(json.dumps({"month_scopes": [], "perp_context": section}))
    summary = census_summary(path)
    assert summary["perp_context"]["daily_track_ready"] is True
    assert summary["perp_context"]["venues"]["kucoin"]["days"] == 28
    # A legacy census file without the section stays without one.
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"month_scopes": []}))
    assert "perp_context" not in census_summary(legacy)


def test_frame_features_direct_asof_point_in_time():
    # The builder-level proof, independent of the sweep wiring: a
    # context row timestamped after a bar must not affect that bar.
    candles = _candles(periods=300)
    contexts = [_row(observed_at="2026-11-29T02:00:00+00:00", funding=0.0042)]
    features = v3.frame_features(candles, None, "BTC", contexts=contexts)
    before = features.loc["2026-11-29T01:55:00Z", "pc_funding"]
    after = features.loc["2026-11-29T02:05:00Z", "pc_funding"]
    assert pd.isna(before)  # nothing observed yet
    assert after == pytest.approx(0.0042)
