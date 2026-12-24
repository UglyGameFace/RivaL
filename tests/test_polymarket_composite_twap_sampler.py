"""Composite-TWAP sampler (2026-12-24): standing 2 s sampling of
the production SpotReference composite into a container-local
staging file — the deciding measurement for whether a book-sampled
composite-TWAP can serve as the primary reference. Measurement
infrastructure only: it writes solely to its own file, reads the
shared SpotReference read-only, and no live surface reads it.

These tests drive the sampler with a fake SpotReference whose
snapshots() returns canned venue books + candle history that
satisfy the real combine() gates, and prove: a formed composite is
recorded with its true median price, venue set, and per-venue
prices/ages; an abstention still records the answering venues with
a NULL composite; the file's epoch is stable across reopens; the
grid loop lands rows for every asset and stops when told; and a
failed round is a recorded absence, never an exception."""
import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import (
    polymarket_composite_twap_sampler as sampler_mod,
)
from parlay_bot.perpetuals.polymarket_composite_twap_sampler import (
    ASSETS,
    CompositeTwapSampler,
    build_row,
)


def _candles(now, *, n=240, base=100.0):
    """Closed 1-minute bars in the shape _source returns them:
    (epoch_seconds, open, close) triples, consecutive, the last
    bar already closed."""
    last_closed = int(now.timestamp()) // 60 * 60 - 60
    start = last_closed - (n - 1) * 60
    return [(start + i * 60, base, base) for i in range(n)]


def _books(now, prices, *, candles_n=240):
    """A snapshots() payload for one asset in the real post-_source
    shape: every named venue answering with a fresh book price, a
    microprice, and enough closed 1-minute bars for the composite's
    candle gate."""
    out = {}
    for venue, price in prices.items():
        out[venue] = {"price": float(price), "microprice": float(price),
                      "at": now, "clock": "book",
                      "candles": _candles(now, n=candles_n,
                                          base=float(price))}
    return out


class FakeSpot:
    """Stands in for the bot's shared SpotReference: canned
    snapshots per asset, or a scripted failure."""

    def __init__(self, payloads=None, fail=False):
        self.payloads = payloads or {}
        self.fail = fail
        self.calls = []

    async def snapshots(self, assets):
        self.calls.append(tuple(assets))
        if self.fail:
            raise RuntimeError("venue transport down")
        return {a: self.payloads.get(a, {}) for a in assets}


def _rows(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute(
            "SELECT asset, composite, sources, coinbase, bitstamp,"
            " gemini, bitfinex FROM samples ORDER BY id").fetchall()
    finally:
        conn.close()


def _meta(path, key):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


async def test_formed_composite_recorded_with_venues_and_ages(tmp_path):
    now = datetime.now(UTC)
    spot = FakeSpot({"BTC": _books(now, {
        "coinbase": 100.0, "bitstamp": 100.4, "gemini": 99.8})})
    sampler = CompositeTwapSampler(spot, path=str(tmp_path / "s.sqlite"))
    sampler.initialize()
    row = await sampler.sample_once("BTC")
    await asyncio.to_thread(sampler._flush_sync)
    assert row["composite"] is not None
    # median of the three venue books
    assert abs(row["composite"] - 100.0) < 1e-9
    assert row["sources"] == ["bitstamp", "coinbase", "gemini"]
    rows = _rows(tmp_path / "s.sqlite")
    assert len(rows) == 1
    asset, composite, sources, cb, bs, gm, bf = rows[0]
    assert asset == "BTC" and abs(composite - 100.0) < 1e-9
    assert sources == "bitstamp,coinbase,gemini"
    assert (cb, bs, gm) == (100.0, 100.4, 99.8)
    assert bf is None  # bitfinex did not answer: recorded as absence
    sampler.close()


async def test_abstention_records_venues_with_null_composite(tmp_path):
    now = datetime.now(UTC)
    # only two venues answer -> below the >=3 quorum
    spot = FakeSpot({"ETH": _books(now, {
        "coinbase": 50.0, "bitstamp": 50.1})})
    sampler = CompositeTwapSampler(spot, path=str(tmp_path / "s.sqlite"))
    sampler.initialize()
    row = await sampler.sample_once("ETH")
    await asyncio.to_thread(sampler._flush_sync)
    assert row["composite"] is None and row["sources"] is None
    rows = _rows(tmp_path / "s.sqlite")
    assert len(rows) == 1
    assert rows[0][1] is None and rows[0][2] is None
    assert rows[0][3] == 50.0 and rows[0][4] == 50.1
    assert sampler.stats["ETH"]["rounds"] == 1
    assert sampler.stats["ETH"]["composite_ok"] == 0
    sampler.close()


async def test_failed_round_is_recorded_absence_never_raised(tmp_path):
    sampler = CompositeTwapSampler(
        FakeSpot(fail=True), path=str(tmp_path / "s.sqlite"))
    sampler.initialize()
    row = await sampler.sample_once("SOL")  # must not raise
    await asyncio.to_thread(sampler._flush_sync)
    assert row["composite"] is None
    assert sampler.stats["SOL"]["round_errors"] == 1
    rows = _rows(tmp_path / "s.sqlite")
    assert len(rows) == 1 and rows[0][1] is None
    sampler.close()


def test_epoch_stable_across_reopen(tmp_path):
    path = str(tmp_path / "s.sqlite")
    first = CompositeTwapSampler(FakeSpot(), path=path)
    first.initialize()
    epoch1 = _meta(path, "epoch")
    first.close()
    second = CompositeTwapSampler(FakeSpot(), path=path)
    second.initialize()
    assert _meta(path, "epoch") == epoch1
    assert len(epoch1) == 32
    second.close()


async def test_grid_loop_lands_rows_for_all_assets_and_stops(
        tmp_path, monkeypatch):
    monkeypatch.setattr(sampler_mod, "GRID_S", 0.05)
    monkeypatch.setattr(sampler_mod, "FLUSH_EVERY_S", 0.05)
    now = datetime.now(UTC)
    payloads = {a: _books(now, {"coinbase": 10.0, "bitstamp": 10.04,
                                 "gemini": 9.96}) for a in ASSETS}
    spot = FakeSpot(payloads)
    path = str(tmp_path / "s.sqlite")
    sampler = CompositeTwapSampler(spot, path=path)
    sampler.initialize()
    state = {"stop": False}

    async def _stopper():
        await asyncio.sleep(0.4)
        state["stop"] = True

    await asyncio.gather(
        sampler.run_forever(should_stop=lambda: state["stop"]),
        _stopper())
    sampler.close()
    rows = _rows(path)
    by_asset = {}
    for r in rows:
        by_asset[r[0]] = by_asset.get(r[0], 0) + 1
    assert set(by_asset) == set(ASSETS)
    assert all(n >= 3 for n in by_asset.values())
    assert all(r[1] is not None for r in rows)  # composite formed
    assert _meta(path, "rounds_total") is not None
    assert int(_meta(path, "rounds_total")) >= 12


def test_build_row_uses_composite_time_not_receipt_time():
    receipt = datetime.now(UTC)
    comb_at = receipt - timedelta(seconds=1.25)
    comb = {"price": 42.5, "at": comb_at,
            "sources": {"coinbase": {
                "price": 42.5, "at": comb_at.isoformat()}}}
    row = build_row("XRP", {}, comb, receipt)
    assert row["ts_ms"] == int(comb_at.timestamp() * 1000)
    assert row["receipt_ms"] == int(receipt.timestamp() * 1000)
    assert row["composite"] == 42.5
    assert row["venues"]["coinbase"] == (42.5, 1.25)


def test_module_never_touches_the_bot_store_or_live_surfaces():
    """Segregation, structural: the sampler module's source must
    not reference the composed engine, the shadow ledger, the Desk,
    or any store write — it is a staging-file writer only."""
    import inspect

    src = inspect.getsource(sampler_mod)
    for forbidden in ("self.store", "PolymarketComposedEngine",
                      "composite_shadow_samples", "upsert",
                      "desk", "selected("):
        assert forbidden not in src, forbidden
