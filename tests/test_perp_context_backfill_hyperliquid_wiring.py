"""Hyperliquid-segment backfill wiring: parse / merge / census / replay.

Pins the trainer seam's consumption of the landed
``perp_market_contexts_backfill_hyperliquid`` table under the SAME
rules as the Binance segment (test_perp_context_backfill_wiring.py):
- every consumed row stays labeled (source / backfill=true /
  source_ref) and excludable end-to-end; provenance fails closed;
- LIVE rows win on key conflict;
- backfilled days stay OUT of the live daily-track readiness verdict;
- replay: excluded -> live-path outputs unchanged; included -> no
  future-information leak (funding applies only from its event time).

The one scoped difference: this segment's source legitimately records
null mark/oracle on hours where OI exists (landed as nulls, never
interpolated), so the segment's parse tolerates null prices -- and
only there. The strict default parser still rejects them, funding and
open interest stay mandatory in every segment, and a null-mark row
contributes funding and OI but no basis.
"""
from __future__ import annotations

import asyncio
import gzip
import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import perp_context_export as export
from parlay_bot.research.weekly_archive import _build_v3_frames

SOURCE = "ironflow_hyperliquid_open_interest"


def _hl(observed_at="2026-06-01T00:00:00+00:00", mark=100.0, oracle=99.0,
        funding=0.0001, oi=12.5, contract="BTC"):
    return {"venue": "hyperliquid", "contract": contract, "quote": "USDC",
            "observed_at": observed_at, "mark_price": mark,
            "oracle_price": oracle, "funding_rate": funding,
            "open_interest_base": oi, "source": SOURCE, "backfill": True,
            "source_ref": f"ironflow:{contract}:2026-06:deadbeef"}


def _live(venue="binance", contract="BTCUSDT", quote="USDT",
          observed_at="2026-06-01T00:00:00+00:00", mark=100.0, oracle=99.0,
          funding=0.0001, oi=12.5):
    return {"venue": venue, "contract": contract, "quote": quote,
            "observed_at": observed_at, "mark_price": mark,
            "oracle_price": oracle, "funding_rate": funding,
            "open_interest_base": oi}


def _payload(rows):
    text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    return gzip.compress(text.encode())


def test_parse_hyperliquid_segment_preserves_nulls_and_provenance():
    rows = export.parse_backfill_payloads(
        [_payload([_hl(mark=None, oracle=None)])], allow_null_prices=True)
    assert len(rows) == 1
    assert rows[0]["mark_price"] is None
    assert rows[0]["oracle_price"] is None
    assert rows[0]["source"] == SOURCE
    assert rows[0]["backfill"] is True
    assert rows[0]["source_ref"].startswith("ironflow:BTC:")


def test_strict_parser_still_rejects_null_prices():
    # The shared/Binance segment stays fail-closed on null prices: the
    # tolerance is scoped to the Hyperliquid segment's parse call only.
    with pytest.raises(ValueError):
        export.parse_backfill_payloads([_payload([_hl(mark=None)])])
    with pytest.raises(ValueError):
        export.parse_backfill_payloads([_payload([_hl(oracle=None)])])


def test_hyperliquid_parse_rejects_unlabeled_and_missing_mandatory():
    unlabeled = _hl()
    del unlabeled["backfill"]
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([unlabeled])], allow_null_prices=True)
    no_ref = _hl()
    del no_ref["source_ref"]
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([no_ref])], allow_null_prices=True)
    # Only prices are nullable in this segment: funding and OI are not.
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([_hl(funding=None)])], allow_null_prices=True)
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([_hl(oi=None)])], allow_null_prices=True)


def test_hyperliquid_parse_rejects_conflicting_duplicate():
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([_hl(funding=0.1)]), _payload([_hl(funding=0.2)])],
            allow_null_prices=True)


def test_merge_hyperliquid_live_wins_on_key_conflict():
    key = {"venue": "hyperliquid", "contract": "BTC", "quote": "USDC",
           "observed_at": "2026-06-01T00:00:00+00:00"}
    live = _live(funding=0.0001, **key)
    backfill = _hl(funding=0.9999)
    merged = export.merge_context_rows([live], [backfill])
    assert len(merged) == 1
    assert merged[0]["funding_rate"] == 0.0001
    assert merged[0].get("backfill") is not True


def test_hyperliquid_backfill_excludable_end_to_end():
    live = [_live(), _live(observed_at="2026-06-01T01:00:00+00:00")]
    backfill = [_hl(observed_at="2026-06-01T02:00:00+00:00")]
    merged = export.merge_context_rows(live, backfill)
    excluded = [r for r in merged if r.get("backfill") is not True]
    assert excluded == export.merge_context_rows(live, [])
    for_asset = export.contexts_for_asset(merged, "BTC")
    assert any(r.get("backfill") is True for r in for_asset)


def test_census_hyperliquid_days_never_make_live_track_ready():
    # The landed segment's exact shape: 92 days x 24 hours x 4 assets.
    rows = []
    start = date(2026, 5, 1)
    for offset in range(92):
        day = start + timedelta(days=offset)
        for hour in range(24):
            for contract in ("BTC", "ETH", "SOL", "XRP"):
                rows.append(_hl(
                    contract=contract,
                    observed_at=f"{day.isoformat()}T{hour:02d}:00:00+00:00"))
    assert len(rows) == 8832
    section = export.census_section(rows)
    assert section["daily_track_ready"] is False
    assert section["venues_with_28_days"] == 0
    assert section["backfill_rows"] == 8832
    assert section["backfill_days"] == 92
    assert section["backfill_excluded_from_readiness"] is True


def test_restore_hyperliquid_reads_its_own_table(monkeypatch, tmp_path):
    from parlay_bot.research import training_warehouse

    seen = {}

    class FakeWarehouse:
        def __init__(self, drive, cache):
            self.stats = {}
            self.record_provenance = {}

        async def records(self, table, **kw):
            seen["table"] = table
            seen["require_sha256"] = kw.get("require_sha256")
            self.record_provenance[table] = [{"day": "2026-06-01"}]
            return [_payload([_hl(mark=None, oracle=None)])]

    monkeypatch.setattr(training_warehouse, "TrainingWarehouse",
                        FakeWarehouse)
    rows, coverage = asyncio.run(
        export.restore_context_backfill_hyperliquid(object(),
                                                    cache=tmp_path))
    assert seen["table"] == "perp_market_contexts_backfill_hyperliquid"
    assert seen["require_sha256"] is True
    assert rows[0]["mark_price"] is None
    assert rows[0]["backfill"] is True
    assert coverage["table"] == "perp_market_contexts_backfill_hyperliquid"
    assert coverage["rows"] == 1


def _candles(start="2026-06-01T00:00:00Z", periods=600):
    idx = pd.date_range(start, periods=periods, freq="5min", tz="UTC")
    close = pd.Series(np.linspace(100.0, 110.0, periods), index=idx)
    return pd.DataFrame({"open": close, "high": close * 1.001,
                         "low": close * 0.999, "close": close,
                         "volume": 1.0, "trades": 1}, index=idx)


def _features(contexts):
    candles = _candles()
    frames = {"binance|BTCUSDT|USDT": (candles, candles)}
    built = _build_v3_frames(frames, asset="BTC", market_data=None,
                             reference_frames=None, contexts=contexts)
    return built["binance|BTCUSDT|USDT"][1]


def test_replay_hyperliquid_live_path_unchanged_when_excluded():
    live = [_live(venue="hyperliquid", contract="BTC", quote="USDC",
                  observed_at="2026-06-01T01:00:00+00:00",
                  funding=0.0011, mark=101.0, oracle=100.0, oi=10.0)]
    # Same key, wildly different values: live must win, so the merged
    # build is byte-identical to the live-only build.
    dup = _hl(observed_at="2026-06-01T01:00:00+00:00",
              funding=0.9999, mark=999.0, oracle=100.0, oi=999.0)
    merged = export.merge_context_rows(live, [dup])
    pd.testing.assert_frame_equal(_features(live), _features(merged))
    # Non-conflicting HL rows change nothing once excluded by label.
    extra = _hl(observed_at="2026-06-01T05:00:00+00:00", funding=0.0042)
    merged_all = export.merge_context_rows(live, [dup, extra])
    pd.testing.assert_frame_equal(
        _features(live),
        _features([r for r in merged_all if r.get("backfill") is not True]))


def test_replay_hyperliquid_included_never_leaks_backwards():
    early_live = _live(observed_at="2026-06-01T01:00:00+00:00",
                       funding=0.0011, mark=101.0, oracle=100.0, oi=10.0)
    future_hl = _hl(observed_at="2026-06-02T12:00:00+00:00",
                    funding=0.0099, mark=None, oracle=None, oi=99.0)
    merged = export.merge_context_rows([early_live], [future_hl])
    features = _features(merged)
    mid = features.loc["2026-06-02T06:00:00Z"]
    assert mid["pc_funding"] == pytest.approx(0.0011)  # not the future row
    late = features.loc["2026-06-02T13:00:00Z"]
    # The HL row's funding applies from its event time onward...
    assert late["pc_funding"] == pytest.approx(0.0099)
    # ...while its null mark contributes no basis at all.
    assert pd.isna(late["pc_basis"])
    assert pd.isna(features.loc["2026-06-01T00:55:00Z", "pc_funding"])
