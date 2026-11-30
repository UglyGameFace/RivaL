"""Binance bookDepth converter + ablation anti-leakage regressions."""
from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from parlay_bot.research.binance_bookdepth_ablation import (
    FEATURE_SETS,
    load_depth_series,
)
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.liquidity_converter import (
    convert_binance_bookdepth,
    load_converted_sidecar,
    write_converted_sidecar,
)

BANDS_12 = ["-5.00", "-4.00", "-3.00", "-2.00", "-1.00", "-0.20",
            "0.20", "1.00", "2.00", "3.00", "4.00", "5.00"]
BANDS_10 = ["-5", "-4", "-3", "-2", "-1", "1", "2", "3", "4", "5"]


def _zip(payload: str, *, name: str = "BTCUSDT-bookDepth-2026-11-26.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, payload)
    return buffer.getvalue()


def _day(snapshots, *, bands=BANDS_12, date="2026-11-26") -> bytes:
    """snapshots: list of (hh:mm:ss, {band: (depth, notional)})."""
    lines = ["timestamp,percentage,depth,notional"]
    for clock, values in snapshots:
        for band in bands:
            depth, notional = values[band]
            lines.append(f"{date} {clock},{band},{depth},{notional}")
    return _zip("\n".join(lines) + "\n")


def _uniform(depth_bid_inner=40.0, depth_ask_inner=60.0):
    values = {}
    for band in BANDS_12:
        magnitude = abs(float(band))
        depth = 100.0 * magnitude
        if band == "-0.20":
            depth = depth_bid_inner
        if band == "0.20":
            depth = depth_ask_inner
        values[band] = (depth, depth * 100.0)
    return values


def _uniform_10():
    return {band: (100.0 * abs(float(band)), 10000.0 * abs(float(band)))
            for band in BANDS_10}


def test_converter_era_transition_inside_one_file():
    # Measured shape of 2026-01-15: 10 bands until 07:00:49, 12 bands
    # from 07:01:04. The mixed 07:00 bucket keeps its wide features
    # but must not claim 20 bps features.
    raw = _zip("\n".join(
        ["timestamp,percentage,depth,notional"]
        + [f"2026-01-15 06:59:00,{b},{d},{n}"
           for b, (d, n) in _uniform_10().items()]
        + [f"2026-01-15 07:00:30,{b},{d},{n}"
           for b, (d, n) in _uniform_10().items()]
        + [f"2026-01-15 07:01:04,{b},{d},{n}"
           for b, (d, n) in _uniform().items()]
        + [f"2026-01-15 07:05:00,{b},{d},{n}"
           for b, (d, n) in _uniform().items()]) + "\n",
        name="BTCUSDT-bookDepth-2026-01-15.csv")
    digest = hashlib.sha256(raw).hexdigest()
    rows = convert_binance_bookdepth(raw, asset="BTC", source_sha256=digest)
    by_bucket = {r["bucket_start"][11:16]: r for r in rows}
    assert set(by_bucket) == {"06:55", "07:00", "07:05"}
    assert by_bucket["06:55"]["extra"]["bin_bd_imb_20bps"] is None
    assert by_bucket["06:55"]["extra"]["bin_bd_imb_500bps"] == pytest.approx(0.0)
    assert by_bucket["07:00"]["fields"]["book_samples"] == 2
    assert by_bucket["07:00"]["extra"]["bin_bd_imb_20bps"] is None
    assert by_bucket["07:00"]["feature_labels"]["bin_bd_imb_20bps"] == "unavailable"
    assert by_bucket["07:00"]["extra"]["bin_bd_imb_500bps"] == pytest.approx(0.0)
    assert by_bucket["07:05"]["extra"]["bin_bd_imb_20bps"] == pytest.approx(-0.2)


def test_converter_rejects_era_regression():
    raw = _zip("\n".join(
        ["timestamp,percentage,depth,notional"]
        + [f"2026-01-15 00:00:30,{b},{d},{n}"
           for b, (d, n) in _uniform().items()]
        + [f"2026-01-15 00:01:00,{b},{d},{n}"
           for b, (d, n) in _uniform_10().items()]) + "\n",
        name="BTCUSDT-bookDepth-2026-01-15.csv")
    with pytest.raises(HistoryImportError):
        convert_binance_bookdepth(
            raw, asset="BTC", source_sha256=hashlib.sha256(raw).hexdigest())


def test_converter_features_and_labels_12_band():
    raw = _day([
        ("00:00:02", _uniform()),
        ("00:00:32", _uniform()),
        ("00:05:01", _uniform(depth_bid_inner=90.0, depth_ask_inner=10.0)),
    ])
    digest = hashlib.sha256(raw).hexdigest()
    rows = convert_binance_bookdepth(raw, asset="BTC", source_sha256=digest)
    assert [r["bucket_start"] for r in rows] == [
        "2026-11-26T00:00:00+00:00", "2026-11-26T00:05:00+00:00"]
    first, second = rows
    assert first["fields"]["book_samples"] == 2
    assert first["labels"]["book_samples"] == "exact"
    assert first["venue"] == "binance" and first["contract"] == "BTCUSDT"
    assert first["model_training_eligible"] is False
    # (40-60)/(40+60) at the +/-0.2 bands.
    assert first["extra"]["bin_bd_imb_20bps"] == pytest.approx(-0.2)
    # +/-1 and +/-5 bands are symmetric in this fixture.
    assert first["extra"]["bin_bd_imb_100bps"] == pytest.approx(0.0)
    assert first["extra"]["bin_bd_imb_500bps"] == pytest.approx(0.0)
    assert first["extra"]["bin_bd_inner_share"] == pytest.approx(
        (40.0 + 60.0) / (500.0 + 500.0))
    assert first["extra"]["bin_bd_ref_price"] == pytest.approx(100.0)
    assert first["feature_labels"]["bin_bd_imb_20bps"] == "approximation"
    assert first["feature_labels"]["bin_bd_imb_100bps"] == "archive"
    assert second["extra"]["bin_bd_imb_20bps"] == pytest.approx(0.8)
    # Live-only fields stay unavailable, never invented.
    assert first["fields"]["spread_bps_mean"] is None
    assert first["labels"]["bid_depth_25bps_mean"] == "unavailable"


def test_converter_10_band_era_marks_20bps_unavailable():
    values = {band: (100.0 * abs(float(band)), 100.0 * abs(float(band)) * 50.0)
              for band in BANDS_10}
    raw = _day([("00:00:03", values)], bands=BANDS_10, date="2025-06-01")
    raw = _zip(
        "\n".join(
            ["timestamp,percentage,depth,notional"]
            + [f"2025-06-01 00:00:03,{b},{values[b][0]},{values[b][1]}"
               for b in BANDS_10]) + "\n",
        name="BTCUSDT-bookDepth-2025-06-01.csv")
    rows = convert_binance_bookdepth(
        raw, asset="BTC", source_sha256=hashlib.sha256(raw).hexdigest())
    assert len(rows) == 1
    row = rows[0]
    assert row["extra"]["bin_bd_imb_20bps"] is None
    assert row["extra"]["bin_bd_inner_share"] is None
    assert row["extra"]["bin_bd_band_slope_bid"] is None
    assert row["feature_labels"]["bin_bd_imb_20bps"] == "unavailable"
    # Wide-band features are computable in both eras.
    assert row["extra"]["bin_bd_imb_100bps"] == pytest.approx(0.0)
    assert row["extra"]["bin_bd_total5_log_notional"] is not None
    assert row["feature_labels"]["bin_bd_imb_100bps"] == "archive"


def test_converter_rejects_incomplete_snapshot_and_bad_header():
    values = _uniform()
    del values["5.00"]
    lines = ["timestamp,percentage,depth,notional"]
    for band in BANDS_12[:-1]:
        lines.append(f"2026-11-26 00:00:02,{band},1,1")
    raw = _zip("\n".join(lines) + "\n")
    with pytest.raises(HistoryImportError):
        convert_binance_bookdepth(
            raw, asset="BTC", source_sha256=hashlib.sha256(raw).hexdigest())
    bad = _zip("ts,pct,depth,notional\n2026-11-26 00:00:02,-5.00,1,1\n")
    with pytest.raises(HistoryImportError):
        convert_binance_bookdepth(
            bad, asset="BTC", source_sha256=hashlib.sha256(bad).hexdigest())


def test_sidecar_round_trip_and_series_feature_sets(tmp_path: Path):
    raw = _day([("00:00:02", _uniform()), ("00:05:01", _uniform())])
    digest = hashlib.sha256(raw).hexdigest()
    rows = convert_binance_bookdepth(raw, asset="BTC", source_sha256=digest)
    _, receipt = write_converted_sidecar(
        rows, source_family="binance/bookdepth", source_sha256=digest,
        out_dir=tmp_path, name="BTCUSDT-bookDepth-2026-11-26")
    loaded = load_converted_sidecar(receipt)
    assert len(loaded) == 2
    series = load_depth_series([receipt], contract="BTCUSDT",
                               feature_set="bd_all")
    assert len(series) == 2
    assert series[0][0] == datetime(2026, 11, 26, 0, 5, tzinfo=UTC)
    assert len(series[0][1]) == len(FEATURE_SETS["bd_all"])
    with pytest.raises(HistoryImportError):
        load_depth_series([receipt], contract="ETHUSDT",
                          feature_set="bd_all")


def test_series_skips_buckets_missing_the_feature_set(tmp_path: Path):
    values = {band: (100.0 * abs(float(band)), 100.0 * abs(float(band)))
              for band in BANDS_10}
    lines = ["timestamp,percentage,depth,notional"]
    for band in BANDS_10:
        lines.append(f"2025-06-01 00:00:03,{band},{values[band][0]},"
                     f"{values[band][1]}")
    raw = _zip("\n".join(lines) + "\n",
               name="BTCUSDT-bookDepth-2025-06-01.csv")
    digest = hashlib.sha256(raw).hexdigest()
    rows = convert_binance_bookdepth(raw, asset="BTC", source_sha256=digest)
    _, receipt = write_converted_sidecar(
        rows, source_family="binance/bookdepth", source_sha256=digest,
        out_dir=tmp_path, name="BTCUSDT-bookDepth-2025-06-01")
    # 20 bps set: the only bucket is 10-band era, so nothing pairs.
    assert load_depth_series([receipt], contract="BTCUSDT",
                             feature_set="bd_20") == []
    # Wide set: the same bucket pairs.
    wide = load_depth_series([receipt], contract="BTCUSDT",
                             feature_set="bd_wide")
    assert len(wide) == 1
    assert wide[0][0] == datetime(2025, 6, 1, 0, 5, tzinfo=UTC)
