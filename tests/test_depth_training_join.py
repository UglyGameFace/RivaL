"""Trainer-side book_depth join (factory M5, contract v4).

Pins the join that PR #890's registry entry named as its remaining
step: depth frames from the book-depth estate reach the factory
sweep's training frames as the contract-v4 ``book_depth`` group.

- contract v4 is a strict v3 superset with the group appended, and
  every earlier digest still resolves bot-side;
- the join aligns by bar close exactly -- a depth row one bar off
  lands on its own bar only (no look-ahead, no smearing), and
  missing depth stays NaN, never zero-filled;
- the Binance Vision restore loader verifies, converts, caches per
  day, and records missing/failed days instead of failing the lane;
- the sweep consumes the group when the join fed the lane (M5's
  report carries measured per-stream coverage and no unavailable
  stamp), marks it partial when only some streams carry depth, and
  names it unavailable when the join fed nothing;
- an all-NaN book_depth group never drops training rows (it is a
  context group, not an anchor).
"""
from __future__ import annotations

import io
import json
import math
import zipfile
from datetime import date

import numpy as np
import pandas as pd
import pytest

from parlay_bot.research import archive_features as v1
from parlay_bot.research import archive_features_v2 as v2
from parlay_bot.research import archive_features_v3 as v3
from parlay_bot.research import archive_features_v4 as v4
from parlay_bot.research import archive_training, depth_features, weekly_archive
from parlay_bot.research.factory import load_registry

SHA = "0" * 64
PROV = {"provider_sha256_by_month": {"2025-01": "a" * 64},
        "months_without_provider_hash": []}


# ---------- contract ----------

def test_v4_contract_is_v3_superset_with_book_depth_appended():
    assert v4.FEATURES[:len(v3.FEATURES)] == v3.FEATURES
    assert v4.FEATURES[len(v3.FEATURES):] == depth_features.FEATURES
    assert len(v4.FEATURES) == 115
    assert v4.GROUPS["book_depth"] == tuple(range(100, 115))
    for name, idxs in v3.GROUPS.items():
        assert v4.GROUPS[name] == idxs
    assert v4.FLAG_NAMES[-1] == "book_depth"
    assert v4.FEATURE_DIGEST != v3.FEATURE_DIGEST
    entry = next(e for e in load_registry().entries if e.method_id == "M5")
    assert entry.groups_off_for(v4)  # resolves natively, no raise
    assert "book_depth" not in entry.groups_off_for(v4)


def test_known_contract_digests_cover_v1_through_v4():
    from parlay_bot.perpetuals.archive_model import KNOWN_CONTRACT_DIGESTS

    for module in (v1, v2, v3, v4):
        assert KNOWN_CONTRACT_DIGESTS[module.FEATURE_DIGEST] is module


# ---------- frame join ----------

def _candles(n=40, start="2026-08-03"):
    idx = pd.date_range(start, periods=n, freq="5min", tz="UTC")
    close = 100.0 + np.cumsum(np.full(n, 0.01))
    return pd.DataFrame(
        {"open": close, "high": close * 1.001, "low": close * 0.999,
         "close": close, "volume": 10.0, "trades": 5,
         "taker_buy_volume": 5.0, "count": 10, "prem": 0.0, "fund": 0.0},
        index=idx)


def _depth_row(close_ts: pd.Timestamp, **features) -> dict:
    row = {"available_after": close_ts.isoformat(),
           "features": {name: None for name in depth_features.FEATURES}}
    row["features"].update(features)
    return row


def test_join_aligns_by_bar_close_without_lookahead():
    candles = _candles()
    target = candles.index[10]
    depth = depth_features.rows_to_frame([
        _depth_row(target, bd_imb_100bps=0.25, bd_book_samples=7)])
    frame = v4.frame_features(candles, None, "BTC", depth=depth)
    assert list(frame.columns) == list(v4.FEATURES)
    assert frame.loc[target, "bd_imb_100bps"] == pytest.approx(0.25)
    assert frame.loc[target, "bd_book_samples"] == pytest.approx(7.0)
    # Neighbours carry nothing: the row describes the bar ending at
    # its own close only -- it must not leak into the bar before
    # (look-ahead) or after.
    assert math.isnan(frame.loc[candles.index[9], "bd_imb_100bps"])
    assert math.isnan(frame.loc[candles.index[11], "bd_imb_100bps"])
    assert frame["bd_imb_100bps"].notna().sum() == 1


def test_join_nan_policy_depth_absent_partial_and_era():
    candles = _candles()
    frame = v4.frame_features(candles, None, "BTC", depth=None)
    assert frame[list(depth_features.FEATURES)].isna().all().all()
    # Era-shaped row: the 20 bps family is unavailable (None) while
    # the wider bands carry values -- the join preserves exactly that.
    target = candles.index[5]
    depth = depth_features.rows_to_frame([
        _depth_row(target, bd_imb_100bps=-0.25, bd_imb_500bps=0.1)])
    frame = v4.frame_features(candles, None, "BTC", depth=depth)
    assert math.isnan(frame.loc[target, "bd_imb_20bps"])
    assert frame.loc[target, "bd_imb_100bps"] == pytest.approx(-0.25)
    # A bar with no depth row is NaN, never zero.
    assert frame["bd_imb_500bps"].fillna(0).sum() == pytest.approx(0.1)


def _namespaces(k):
    from types import SimpleNamespace

    return [SimpleNamespace(opened_at=t.to_pydatetime(), open_price=r.open,
                            high_price=r.high, low_price=r.low,
                            close_price=r.close, volume_base=r.volume,
                            venue="binance", contract="BTCUSDT", quote="USDT")
            for t, r in zip(k.index, k.itertuples())]


def test_live_vector_depth_values_and_flag():
    rng = np.random.default_rng(7)
    n = 1200
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    candles = pd.DataFrame(
        {"open": close, "high": close * 1.001, "low": close * 0.999,
         "close": close, "volume": rng.uniform(10, 20, n)}, index=idx)
    plain = v4.live_vector(_namespaces(candles), asset="BTC")
    assert plain is not None
    values, flags = plain
    assert len(values) == len(v4.FEATURES)
    assert all(math.isnan(x) for x in values[100:])
    assert flags[-1] == 0.0
    fed = v4.live_vector(_namespaces(candles), asset="BTC",
                         depth_values={"bd_imb_100bps": 0.3,
                                       "bd_book_samples": 4.0})
    assert fed is not None
    values, flags = fed
    assert values[v4.FEATURES.index("bd_imb_100bps")] == pytest.approx(0.3)
    assert math.isnan(values[v4.FEATURES.index("bd_imb_20bps")])
    assert flags[-1] == 1.0
    # Twin discipline: the frame tail and the live vector agree on
    # the book_depth group when both are fed the same snapshot.
    depth = depth_features.rows_to_frame([
        _depth_row(idx[-1], bd_imb_100bps=0.3, bd_book_samples=4)])
    frame = v4.frame_features(candles, None, "BTC", depth=depth)
    for name in depth_features.FEATURES:
        live_value = values[v4.FEATURES.index(name)]
        frame_value = frame[name].iloc[-1]
        assert (math.isnan(live_value) and math.isnan(frame_value)) or \
            live_value == pytest.approx(frame_value), name


# ---------- Vision restore loader ----------

def _bookdepth_zip(day: str) -> bytes:
    bands = {-5.0: 100.0, -4.0: 90.0, -3.0: 80.0, -2.0: 60.0, -1.0: 30.0,
             -0.2: 10.0, 0.2: 30.0, 1.0: 50.0, 2.0: 70.0, 3.0: 85.0,
             4.0: 95.0, 5.0: 100.0}
    lines = ["timestamp,percentage,depth,notional"]
    for band in sorted(bands):
        lines.append(f"{day} 00:00:02,{band:g},{bands[band]},{bands[band] * 100.0}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"BTCUSDT-bookDepth-{day}.csv",
                         "\n".join(lines) + "\n")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_depth_loader_converts_caches_and_records_gaps(tmp_path):
    good = _bookdepth_zip("2026-11-20")
    calls = []

    async def fetch(url):
        calls.append(url)
        if "2026-11-20" in url:
            return good
        if "2026-11-21" in url:
            return None  # unpublished day
        return b"not a zip"  # 2026-11-22 fails conversion

    frame, coverage = await archive_training.load_binance_depth_frame(
        "BTC", tmp_path / "cache",
        first_day=date(2026, 11, 20), last_day=date(2026, 11, 22),
        fetch=fetch)
    assert frame is not None and len(frame) == 1
    assert frame.index[0] == pd.Timestamp("2026-11-20T00:05:00Z")
    assert coverage["days_requested"] == 3
    assert coverage["days_with_data"] == 1
    assert coverage["days_missing_count"] == 1
    assert list(coverage["days_failed"]) == ["2026-11-22"]
    assert coverage["bars_with_data"] == 1
    # Second run is served from the per-day cache: the fetch must
    # not be consulted for the converted day at all.
    async def no_fetch(url):
        if "2026-11-20" in url:
            raise AssertionError("converted day refetched")

    frame2, coverage2 = await archive_training.load_binance_depth_frame(
        "BTC", tmp_path / "cache",
        first_day=date(2026, 11, 20), last_day=date(2026, 11, 20),
        fetch=no_fetch)
    assert frame2 is not None and len(frame2) == 1
    assert coverage2["days_with_data"] == 1


# ---------- sweep consumption ----------

def _constant_lane():
    idx = pd.date_range("2026-08-03", "2026-09-28", freq="5min", tz="UTC")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0},
        index=idx)
    return idx, {"binance|BTC": (candles, candles),
                 "bitget|BTC": (candles, candles)}


def _stub_fit(seen):
    def fit(module, frames, training, **kwargs):
        if "groups_off" in kwargs:
            seen.append(kwargs)
            model = {"schema": "rival-archive-model-v1", "family": "archive_v1",
                     "provenance": {"provider_sha256_by_month": {"2026-08": "a" * 64}}}
            return {"gates_passed": True, "gate_failures": []}, model, "passed"
        return {"gates_passed": False, "gate_failures": ["fixture"]}, None, "blocked"
    return fit


_TRAINING = {"asset": "BTC", "horizon": 5,
             "trained_through": "2026-09-28T00:00:00+00:00",
             "train_start": "2026-08-01T00:00:00+00:00",
             "train_end": "2026-08-31T00:00:00+00:00",
             "provenance": PROV}


@pytest.mark.asyncio
async def test_sweep_consumes_book_depth_and_marks_partial(tmp_path, monkeypatch):
    idx, frames = _constant_lane()
    covered = idx[(idx >= "2026-08-10") & (idx < "2026-08-17")]
    depth = pd.DataFrame(
        {"bd_imb_100bps": 0.1, "bd_book_samples": 3.0}, index=covered)
    for name in depth_features.FEATURES:
        if name not in depth.columns:
            depth[name] = np.nan
    depth = depth[list(depth_features.FEATURES)]
    seen: list = []
    monkeypatch.setattr(weekly_archive, "_fit", _stub_fit(seen))
    out = tmp_path / "models"
    result = await weekly_archive.train_weekly_archive(
        frames, training=dict(_TRAINING), census={}, out=out, publish=False,
        depth_frames={"binance|BTC": depth})
    assert result == 0
    # Exactly one variant keeps book_depth, and with the join fed it
    # is NOT masked off for that variant.
    keeping = [c for c in seen if "book_depth" not in c["groups_off"]]
    assert len(keeping) == 1
    assert keeping[0]["contract"] is v4
    report = json.loads(
        (out / "factory_m5_book_depth_v1-BTC-5m-report.json").read_text())
    assert "feature_groups_unavailable" not in report
    assert report["feature_groups_partial"] == ["book_depth"]
    coverage = report["book_depth_coverage"]
    assert coverage["binance|BTC"]["bars_with_depth"] == len(covered)
    assert coverage["binance|BTC"]["bars_total"] == len(idx)
    assert coverage["bitget|BTC"]["bars_with_depth"] == 0


@pytest.mark.asyncio
async def test_sweep_names_book_depth_unavailable_without_depth(tmp_path, monkeypatch):
    _, frames = _constant_lane()
    seen: list = []
    monkeypatch.setattr(weekly_archive, "_fit", _stub_fit(seen))
    out = tmp_path / "models"
    result = await weekly_archive.train_weekly_archive(
        frames, training=dict(_TRAINING), census={}, out=out, publish=False)
    assert result == 0
    # Nothing fed the group: every variant masks it, M5 names it.
    assert seen and all("book_depth" in c["groups_off"] for c in seen)
    report = json.loads(
        (out / "factory_m5_book_depth_v1-BTC-5m-report.json").read_text())
    assert report["feature_groups_unavailable"] == ["book_depth"]
    assert report["book_depth_coverage"]["binance|BTC"]["bars_with_depth"] == 0


# ---------- trainer discipline ----------

def _walk_frame(n=14000, seed=3):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="5min", tz="UTC")
    r = np.zeros(n)
    for t in range(1, n):
        r[t] = 0.6 * r[t - 1] + rng.normal(0, 0.0015)
    close = 100 * np.exp(np.cumsum(r))
    volume = 1000 * (1 + np.abs(r) * 5000)
    return pd.DataFrame(
        {"open": np.concatenate([[close[0]], close[:-1]]),
         "high": close * 1.0002, "low": close * 0.9998, "close": close,
         "volume": volume, "trades": 10, "taker_buy_volume": volume * 0.5,
         "count": 100, "prem": 0.0001, "fund": 0.0001},
        index=idx)


def test_train_run_all_nan_book_depth_drops_no_rows():
    """book_depth is a context group: with the group entirely NaN and
    NOT masked off, the fit still completes on the anchor rows."""
    candles = _walk_frame()
    features = v4.frame_features(candles, None, "BTC", depth=None)
    assert features[list(depth_features.FEATURES)].isna().all().all()
    entry = next(e for e in load_registry().entries if e.method_id == "M5")
    result = archive_training.train_run(
        {"binance|BTC": (candles, features)},
        asset="BTC", horizon=5,
        train_end=candles.index[9000], test_start=candles.index[12000],
        trained_through=str(candles.index[-1]), provenance=PROV,
        code_version="test-sha", groups_off=entry.groups_off_for(v4),
        contract=v4, allow_all_groups=True)
    report = result["report"]
    assert report["feature_contract"] == v4.FEATURE_CONTRACT
    assert report["evaluation"]["train_rows"] >= 300
    if result["artifact"] is not None:
        doc = archive_training.validate(result["artifact"], contract=v4)
        assert doc["feature_digest"] == v4.FEATURE_DIGEST
        assert len(doc["weights"]) == len(v4.FEATURES) + 1
