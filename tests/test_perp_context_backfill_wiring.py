"""Backfill wiring: parse / merge / census / replay proofs.

Pins the trainer seam for the landed ``perp_market_contexts_backfill``
family:
- every consumed backfilled row stays labeled (source / backfill=true /
  source_ref) and excludable end-to-end;
- LIVE rows win on key conflict -- a backfilled row never displaces a
  live-recorded row;
- backfilled days stay OUT of the live daily-track readiness verdict;
- replay: with backfill excluded (or only duplicating live keys) the
  v3 feature outputs are unchanged; with backfill included, no future
  information leaks into historical features (backward asof only).
"""
from __future__ import annotations

import gzip
import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import perp_context_export as export
from parlay_bot.research.weekly_archive import _build_v3_frames


def _live(venue="bitget", contract="BTCUSDT", quote="USDT",
          observed_at="2026-11-30T00:00:00+00:00", mark=100.0, oracle=99.0,
          funding=0.0001, oi=12.5):
    return {"venue": venue, "contract": contract, "quote": quote,
            "observed_at": observed_at, "mark_price": mark,
            "oracle_price": oracle, "funding_rate": funding,
            "open_interest_base": oi}


def _bf(**kw):
    kw.setdefault("venue", "binance")
    kw.setdefault("contract", "BTCUSDT")
    row = _live(**kw)
    row.update({"source": "binance_vision", "backfill": True,
                "source_ref": "vision:BTC:2026-05:markdeadbeef+metrics"})
    return row


def _payload(rows):
    text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    return gzip.compress(text.encode())


def test_parse_backfill_preserves_provenance():
    rows = export.parse_backfill_payloads([_payload([_bf()])])
    assert len(rows) == 1
    assert rows[0]["source"] == "binance_vision"
    assert rows[0]["backfill"] is True
    assert rows[0]["source_ref"].startswith("vision:BTC:")


def test_parse_backfill_rejects_unlabeled_or_unreferenced():
    unlabeled = _bf()
    del unlabeled["backfill"]
    with pytest.raises(ValueError):
        export.parse_backfill_payloads([_payload([unlabeled])])
    no_ref = _bf()
    del no_ref["source_ref"]
    with pytest.raises(ValueError):
        export.parse_backfill_payloads([_payload([no_ref])])
    false_label = _bf()
    false_label["backfill"] = False
    with pytest.raises(ValueError):
        export.parse_backfill_payloads([_payload([false_label])])


def test_parse_backfill_rejects_conflicting_duplicate():
    with pytest.raises(ValueError):
        export.parse_backfill_payloads(
            [_payload([_bf(funding=0.1)]), _payload([_bf(funding=0.2)])])


def test_merge_live_wins_on_key_conflict():
    key = {"venue": "binance", "contract": "BTCUSDT",
           "observed_at": "2026-11-30T00:00:00+00:00"}
    live = _live(funding=0.0001, **key)
    backfill = _bf(funding=0.9999, **{k: v for k, v in key.items()
                                     if k != "venue"})
    merged = export.merge_context_rows([live], [backfill])
    assert len(merged) == 1
    assert merged[0]["funding_rate"] == 0.0001
    assert merged[0].get("backfill") is not True


def test_merge_keeps_backfill_labels_and_rejects_unlabeled():
    merged = export.merge_context_rows([_live()], [_bf(
        observed_at="2026-05-01T00:00:00+00:00")])
    bf = [r for r in merged if r.get("backfill") is True]
    assert len(bf) == 1 and bf[0]["source_ref"]
    with pytest.raises(ValueError):
        export.merge_context_rows([], [_live()])  # unlabeled as backfill
    with pytest.raises(ValueError):
        export.merge_context_rows([_bf()], [])  # labeled as live


def test_backfill_excludable_end_to_end():
    live = [_live(), _live(observed_at="2026-11-30T01:00:00+00:00")]
    backfill = [_bf(observed_at="2026-05-01T00:00:00+00:00")]
    merged = export.merge_context_rows(live, backfill)
    excluded = [r for r in merged if r.get("backfill") is not True]
    assert excluded == export.merge_context_rows(live, [])
    for_asset = export.contexts_for_asset(merged, "BTC")
    assert any(r.get("backfill") is True for r in for_asset)


def _history(days, venues, *, backfill=False):
    rows = []
    start = date(2026, 5, 1) if backfill else date(2026, 11, 30)
    contracts = {"bitget": "BTCUSDT", "deribit": "BTC_USDC-PERPETUAL",
                 "kucoin": "XBTUSDTM", "binance": "BTCUSDT"}
    for venue in venues:
        for offset in range(days):
            day = start + timedelta(days=offset)
            row = _live(venue=venue, contract=contracts[venue],
                        quote="USDC" if venue == "deribit" else "USDT",
                        observed_at=f"{day.isoformat()}T00:05:00+00:00")
            if backfill:
                row.update({"source": "binance_vision", "backfill": True,
                            "source_ref": "vision:BTC:x"})
            rows.append(row)
    return rows


def test_census_backfill_days_never_make_live_track_ready():
    # 214 backfilled days on one venue + no live rows: not ready.
    section = export.census_section(_history(214, ("binance",), backfill=True))
    assert section["daily_track_ready"] is False
    assert section["venues_with_28_days"] == 0
    assert section["backfill_rows"] == 214
    assert section["backfill_days"] == 214
    assert section["backfill_excluded_from_readiness"] is True
    # Live 27 days on 3 venues + backfill does not tip it to ready.
    live27 = _history(27, ("bitget", "deribit", "kucoin"))
    merged = export.merge_context_rows(
        live27, _history(60, ("binance",), backfill=True))
    assert export.census_section(merged)["daily_track_ready"] is False
    # Live 28 days on 3 venues is ready on live evidence alone.
    live28 = _history(28, ("bitget", "deribit", "kucoin"))
    assert export.census_section(live28)["daily_track_ready"] is True


def _candles(start="2026-11-29T00:00:00Z", periods=600):
    idx = pd.date_range(start, periods=periods, freq="5min", tz="UTC")
    close = pd.Series(np.linspace(100.0, 110.0, periods), index=idx)
    return pd.DataFrame({"open": close, "high": close * 1.001,
                         "low": close * 0.999, "close": close,
                         "volume": 1.0, "trades": 1}, index=idx)


def _features(contexts):
    candles = _candles()
    frames = {"bitget|BTCUSDT|USDT": (candles, candles)}
    built = _build_v3_frames(frames, asset="BTC", market_data=None,
                             reference_frames=None, contexts=contexts)
    return built["bitget|BTCUSDT|USDT"][1]


def test_replay_live_path_unchanged_when_backfill_only_duplicates_live():
    live = [_live(venue="binance",
                  observed_at="2026-11-29T01:00:00+00:00",
                  funding=0.0011, mark=101.0, oracle=100.0, oi=10.0)]
    # Same key, wildly different values: live must win, so the merged
    # build is byte-identical to the live-only build.
    dup = _bf(observed_at="2026-11-29T01:00:00+00:00",
              funding=0.9999, mark=999.0, oracle=100.0, oi=999.0)
    merged = export.merge_context_rows(live, [dup])
    pd.testing.assert_frame_equal(_features(live), _features(merged))
    # Excluding backfill from any merged set reproduces the live build.
    pd.testing.assert_frame_equal(
        _features(live),
        _features([r for r in merged if r.get("backfill") is not True]))


def test_replay_included_backfill_never_leaks_backwards():
    early_live = _live(venue="binance",
                       observed_at="2026-11-29T01:00:00+00:00",
                       funding=0.0011, mark=101.0, oracle=100.0, oi=10.0)
    future_bf = _bf(observed_at="2026-11-30T12:00:00+00:00",
                    funding=0.0099, mark=105.0, oracle=100.0, oi=99.0)
    merged = export.merge_context_rows([early_live], [future_bf])
    features = _features(merged)
    mid = features.loc["2026-11-30T06:00:00Z"]
    assert mid["pc_funding"] == pytest.approx(0.0011)  # not the future row
    late = features.loc["2026-11-30T13:00:00Z"]
    assert late["pc_funding"] == pytest.approx(0.0099)  # included after its time
    assert pd.isna(features.loc["2026-11-29T00:55:00Z", "pc_funding"])
