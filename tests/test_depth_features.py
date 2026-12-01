"""Depth-features builder proof (factory M5, group ``book_depth``).

Feature math is hand-checked per source; alignment is pinned at the
bar boundary (an event exactly at the close belongs to the next
bar); the NaN policy is pinned per era/source (never zero-filled).
"""
from __future__ import annotations

import gzip
import io
import json
import math
import zipfile

import pytest

from parlay_bot.research import depth_features as df
from parlay_bot.research import factory

SHA = "0" * 64
DAY_US = 1_777_593_600_000_000  # 2026-05-01T00:00:00Z in us


def _bookdepth_zip(day: str, snapshots: list[tuple[str, dict]]) -> bytes:
    """Build a Binance bookDepth daily zip from (time, {band: depth}) rows."""
    lines = ["timestamp,percentage,depth,notional"]
    for ts, bands in snapshots:
        for band in sorted(bands):
            depth = bands[band]
            lines.append(f"{day} {ts},{band:g},{depth},{depth * 100.0}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"BTCUSDT-bookDepth-{day}.csv",
                         "\n".join(lines) + "\n")
    return buffer.getvalue()


def _bands_12(bid20=10.0, ask20=30.0) -> dict:
    return {-5.0: 100.0, -4.0: 90.0, -3.0: 80.0, -2.0: 60.0, -1.0: 30.0,
            -0.2: bid20, 0.2: ask20, 1.0: 50.0, 2.0: 70.0, 3.0: 85.0,
            4.0: 95.0, 5.0: 100.0}


def test_binance_12_band_feature_math():
    raw = _bookdepth_zip("2026-11-26", [
        ("00:00:02", _bands_12()), ("00:00:32", _bands_12()),
        ("00:05:00", _bands_12()),  # exactly at the close -> next bar
    ])
    rows = df.binance_bookdepth_features(raw, asset="BTC", source_sha256=SHA)
    assert [r["bucket_start"] for r in rows] == [
        "2026-11-26T00:00:00+00:00", "2026-11-26T00:05:00+00:00"]
    first, second = rows
    f = first["features"]
    assert f["bd_book_samples"] == 2
    assert f["bd_imb_20bps"] == pytest.approx(-0.5)
    assert f["bd_imb_100bps"] == pytest.approx(-0.25)
    assert f["bd_imb_500bps"] == pytest.approx(0.0)
    assert f["bd_inner_share"] == pytest.approx(0.2)
    assert f["bd_slope_bid"] == pytest.approx(20.0 / 90.0)
    assert f["bd_slope_ask"] == pytest.approx(20.0 / 70.0)
    assert f["bd_total_log_notional"] == pytest.approx(math.log(20_000.0))
    # No top-of-book, no trades in bookDepth -- unavailable, not zero.
    assert f["bd_spread_bps_mean"] is None
    assert f["bd_imb_top5"] is None
    assert f["bd_flow_imb"] is None
    assert first["labels"]["bd_imb_20bps"] == "approximation"
    assert first["available_after"] == "2026-11-26T00:05:00+00:00"
    assert second["features"]["bd_book_samples"] == 1


def test_binance_10_band_era_inner_features_unavailable():
    bands = {-5.0: 100.0, -4.0: 90.0, -3.0: 80.0, -2.0: 60.0, -1.0: 30.0,
             1.0: 50.0, 2.0: 70.0, 3.0: 85.0, 4.0: 95.0, 5.0: 100.0}
    raw = _bookdepth_zip("2024-01-01", [("00:00:02", bands)])
    rows = df.binance_bookdepth_features(raw, asset="BTC", source_sha256=SHA)
    f = rows[0]["features"]
    assert f["bd_imb_20bps"] is None
    assert f["bd_inner_share"] is None
    assert f["bd_slope_bid"] is None
    assert rows[0]["labels"]["bd_imb_20bps"] == "unavailable"
    assert f["bd_imb_100bps"] == pytest.approx(-0.25)
    assert f["bd_imb_500bps"] == pytest.approx(0.0)


def _l2_lines(events: list[tuple]) -> list[str]:
    lines = ["exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount"]
    for ts, snap, side, price, amount in events:
        lines.append(
            f"bitget-futures,XRPUSDT,{ts},{ts + 5000},{snap},{side},{price},{amount}")
    return lines


def test_bitget_replay_spread_top_and_bar_boundary():
    events = [
        (DAY_US, "true", "bid", "100.0", "10"),
        (DAY_US, "true", "bid", "99.0", "20"),
        (DAY_US, "true", "ask", "101.0", "10"),
        (DAY_US, "true", "ask", "102.0", "20"),
        (DAY_US + 6_000_000, "false", "ask", "101.0", "30"),
        # Exactly at the bar close: belongs to the NEXT bar.
        (DAY_US + 300_000_000, "false", "bid", "100.0", "999"),
    ]
    rows = df.bitget_l2_features(_l2_lines(events), asset="XRP",
                                 source_sha256=SHA)
    assert len(rows) == 2
    first, second = rows
    f = first["features"]
    assert f["bd_book_samples"] == 60  # 5 s grid over the full bar
    assert f["bd_spread_bps_mean"] == pytest.approx(1.0 / 100.5 * 10_000.0)
    assert f["bd_spread_bps_last"] == pytest.approx(1.0 / 100.5 * 10_000.0)
    # 2 samples before the increment (imb 0), 58 after (imb -0.25).
    assert f["bd_imb_top5"] == pytest.approx(-0.25 * 58 / 60)
    assert f["bd_imb_top10"] == pytest.approx(-0.25 * 58 / 60)
    # The 999 bid at the close is absent here, present in the next bar.
    g = second["features"]
    assert g["bd_book_samples"] == 1
    assert g["bd_imb_top5"] == pytest.approx((1019.0 - 50.0) / 1069.0)


def test_bitget_snapshot_block_replaces_book():
    events = [
        (DAY_US, "true", "bid", "100.0", "10"),
        (DAY_US, "true", "ask", "101.0", "10"),
        (DAY_US + 60_000_000, "false", "bid", "100.0", "50"),
        # Mid-file resnapshot: the old book must be gone wholesale.
        (DAY_US + 120_000_000, "true", "bid", "50.0", "5"),
        (DAY_US + 120_000_000, "true", "ask", "51.0", "5"),
    ]
    rows = df.bitget_l2_features(_l2_lines(events), asset="XRP",
                                 source_sha256=SHA)
    f = rows[0]["features"]
    # Samples after the resync see spread 1/50.5, not 1/100.5.
    assert f["bd_spread_bps_last"] == pytest.approx(1.0 / 50.5 * 10_000.0)


def _trades(spec: list[tuple[str, float]], start: int = DAY_US,
            step_us: int = 1_000_000) -> list[tuple]:
    return [(start + i * step_us, side, 100.0, amount)
            for i, (side, amount) in enumerate(spec)]


def test_flow_imbalance_and_vpin(monkeypatch):
    monkeypatch.setattr(df, "VPIN_BUCKET_SHARE", 1.0 / 10.0)
    one_sided = _trades([("buy", 10.0)] * 50 + [("sell", 10.0)] * 50)
    flow = df.bitget_flow_features(one_sided)
    flow_imb, vpin = flow[df._bucket_start_us(DAY_US)]
    assert flow_imb == pytest.approx(0.0)
    assert vpin == pytest.approx(1.0)  # every volume bucket is one-sided
    alternating = _trades([("buy", 10.0), ("sell", 10.0)] * 50)
    flow_imb, vpin = df.bitget_flow_features(alternating)[
        df._bucket_start_us(DAY_US)]
    assert flow_imb == pytest.approx(0.0)
    assert vpin == pytest.approx(0.0)  # every bucket is balanced


def test_vpin_needs_min_buckets(monkeypatch):
    monkeypatch.setattr(df, "VPIN_BUCKET_SHARE", 1.0 / 10.0)
    monkeypatch.setattr(df, "VPIN_MIN_BUCKETS", 11)
    flow = df.bitget_flow_features(_trades([("buy", 10.0)] * 50))
    _, vpin = flow[df._bucket_start_us(DAY_US)]
    assert vpin is None  # only 10 buckets can complete; the gate wants 11


def test_gate_slice_features_and_nan_policy():
    snap = {"id": 1, "current": 1769317202.234, "update": 1769317202.234,
            "asks": [{"s": 100, "p": "101.0"}, {"s": 300, "p": "102.0"}],
            "bids": [{"s": 200, "p": "100.0"}, {"s": 100, "p": "99.0"}]}
    raw = gzip.compress((json.dumps(snap) + "\n").encode())
    rows = df.gate_slice_features(raw, asset="BTC", contract="BTC_USDT",
                                  source_sha256=SHA)
    assert len(rows) == 1
    f = rows[0]["features"]
    assert f["bd_book_samples"] == 1
    assert f["bd_spread_bps_mean"] == pytest.approx(1.0 / 100.5 * 10_000.0)
    assert f["bd_imb_top5"] == pytest.approx((300.0 - 400.0) / 700.0)
    assert f["bd_imb_top10"] == pytest.approx((300.0 - 400.0) / 700.0)
    # Top-10 cannot see a 20 bps band; sizes are unverified contracts.
    assert f["bd_imb_20bps"] is None
    assert f["bd_total_log_notional"] is None
    assert f["bd_vpin"] is None


def test_rows_to_frame_alignment_and_nan():
    raw = _bookdepth_zip("2026-11-26", [
        ("00:00:02", _bands_12()), ("00:05:00", _bands_12())])
    rows = df.binance_bookdepth_features(raw, asset="BTC", source_sha256=SHA)
    frame = df.rows_to_frame(rows)
    assert list(frame.columns) == list(df.FEATURES)
    assert [str(t) for t in frame.index] == [
        "2026-11-26 00:05:00+00:00", "2026-11-26 00:10:00+00:00"]
    assert frame.iloc[0]["bd_imb_20bps"] == pytest.approx(-0.5)
    assert math.isnan(frame.iloc[0]["bd_spread_bps_mean"])


def test_m5_registered_with_book_depth_group():
    assert df.FEATURE_GROUP in factory.KNOWN_FEATURE_GROUPS
    registry = factory.load_registry()
    entry = registry.entry_for_family("factory_m5_book_depth_v1")
    assert entry is not None and entry.active
    assert entry.method_id == "M5"
    assert "book_depth" in entry.feature_groups
    assert entry.label == "directional"
