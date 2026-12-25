"""Composite wide-blend sampler (2026-12-24): standing 2 s
sampling of the venues the production composite does NOT use —
Kraken, OKX, Binance US, Bitfinex books for all four assets —
into a SEPARATE container-local staging file, so an off-box
scorer can measure whether a wider blend tracks Gamma strikes
better than the current three-venue composite. Measurement
infrastructure only: a separate module with its own HTTP client;
it imports nothing from the production reference or the first
sampler, and no live surface reads its file.

These tests drive the sampler with a fake transport returning
canned payloads in the real wire shapes (captured live
2026-12-24) and prove: each venue's parser extracts the right
book mid; the production freshness/spread gates turn stale,
crossed, or wide books into recorded absences; a round lands
one row per asset with the answering venues' prices and ages;
a failed round is a recorded absence, never an exception; the
file's epoch is stable across reopens; the grid loop lands rows
for every asset and stops when told; and the module is
structurally segregated from the production reference path."""
import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals import (
    polymarket_composite_wide_sampler as wide_mod,
)
from parlay_bot.perpetuals.polymarket_composite_wide_sampler import (
    ASSETS,
    CompositeWideSampler,
    build_round_rows,
    extract_binance_us,
    extract_bitfinex,
    extract_kraken,
    extract_okx,
)


def _kraken_payload(bid=100.0, ask=100.2):
    row = {"a": [str(ask), "1", "1.000"], "b": [str(bid), "1", "1.000"],
           "c": [str(ask), "0.01"]}
    return {"result": {"XXBTZUSD": dict(row), "XETHZUSD": dict(row),
                       "SOLUSD": dict(row), "XXRPZUSD": dict(row)},
            "error": []}


def _binance_us_payload(bid=100.0, ask=100.2):
    return [{"symbol": f"{a}USD", "bidPrice": str(bid),
             "bidQty": "0.1", "askPrice": str(ask), "askQty": "0.1"}
            for a in ASSETS]


def _bitfinex_payload(bid=100.0, ask=100.2):
    return [[f"t{a}USD", bid, 5.0, ask, 6.0, 1.0, 0.01,
             (bid + ask) / 2, 100.0, 110.0, 90.0, 1700000000000]
            for a in ASSETS]


def _okx_payload(now, bid=100.0, ask=100.2):
    ts = str(int(now.timestamp() * 1000))
    return {"code": "0", "data": [
        {"instId": f"{a}-USDT", "bidPx": str(bid), "askPx": str(ask),
         "ts": ts} for a in ASSETS]}


def _books(now, *, kraken=(100.0, 100.2), okx=(100.0, 100.2),
           binance_us=(100.0, 100.2), bitfinex=(100.0, 100.2),
           at=None):
    at = at if at is not None else now
    return {
        "kraken": extract_kraken(_kraken_payload(*kraken), at),
        "okx": extract_okx(_okx_payload(now, *okx)),
        "binance_us": extract_binance_us(
            _binance_us_payload(*binance_us), at),
        "bitfinex": extract_bitfinex(_bitfinex_payload(*bitfinex), at),
    }


def _rows(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute(
            "SELECT asset, kraken, okx, binance_us, bitfinex"
            " FROM samples ORDER BY id").fetchall()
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


def test_extractors_read_the_real_wire_shapes():
    now = datetime.now(UTC)
    books = _books(now)
    for venue in ("kraken", "okx", "binance_us", "bitfinex"):
        assert set(books[venue]) == set(ASSETS), venue
        bid, ask, _at = books[venue]["BTC"]
        assert (bid, ask) == (100.0, 100.2), venue


def test_round_rows_carry_mids_and_ages_for_answering_venues():
    now = datetime.now(UTC)
    rows = build_round_rows(_books(now), now)
    assert [r["asset"] for r in rows] == list(ASSETS)
    for row in rows:
        for venue in ("kraken", "okx", "binance_us", "bitfinex"):
            mid, age = row["venues"][venue]
            assert abs(mid - 100.1) < 1e-9, venue
            assert 0.0 <= age <= 1.0, venue


def test_stale_future_and_wide_books_become_absences():
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=30)
    rows = build_round_rows(_books(now, at=stale), now)
    for row in rows:
        # Date-stamped venues are stale; OKX carries its own fresh
        # payload stamp and still answers.
        assert row["venues"]["kraken"] is None
        assert row["venues"]["binance_us"] is None
        assert row["venues"]["bitfinex"] is None
        assert row["venues"]["okx"] is not None
    future = now + timedelta(seconds=5)
    rows = build_round_rows(_books(now, at=future), now)
    assert all(r["venues"]["kraken"] is None for r in rows)
    # a 2%-wide book fails the production spread gate
    rows = build_round_rows(_books(now, kraken=(100.0, 102.5)), now)
    assert all(r["venues"]["kraken"] is None for r in rows)
    assert all(r["venues"]["okx"] is not None for r in rows)
    # a crossed book is an absence, not a price
    rows = build_round_rows(_books(now, okx=(100.4, 100.2)), now)
    assert all(r["venues"]["okx"] is None for r in rows)


async def test_sample_round_writes_one_row_per_asset(tmp_path):
    async def transport():
        # Stamps sit a hair in the past, as real venue stamps do
        # relative to the sampler's receipt instant.
        return _books(datetime.now(UTC) - timedelta(seconds=0.2))

    sampler = CompositeWideSampler(
        path=str(tmp_path / "w.sqlite"), transport=transport)
    sampler.initialize()
    rows = await sampler.sample_round()
    await asyncio.to_thread(sampler._flush_sync)
    assert len(rows) == 4
    stored = _rows(tmp_path / "w.sqlite")
    assert len(stored) == 4
    assert all(all(abs(v - 100.1) < 1e-9 for v in r[1:])
               for r in stored)
    assert sampler.stats["rounds"] == 1
    assert sampler.stats["venue_answers"]["kraken"] == 4
    sampler.close()


async def test_slow_transport_stamps_are_not_charged_latency(tmp_path):
    """Regression (2026-12-25 pilot): the round's receipt must be
    stamped after the fetches return. A transport that takes
    0.3 s and stamps its books at completion time — exactly what
    a loaded event loop does to real fetches — must still see
    every venue accepted; with a pre-fetch receipt those stamps
    would land in the future and the freshness gate would throw
    the whole round away."""
    async def transport():
        await asyncio.sleep(0.3)
        return _books(datetime.now(UTC))

    sampler = CompositeWideSampler(
        path=str(tmp_path / "w.sqlite"), transport=transport)
    sampler.initialize()
    rows = await sampler.sample_round()
    assert all(got is not None for r in rows
               for got in r["venues"].values())
    assert sampler.stats["venue_answers"]["kraken"] == 4
    sampler.close()


async def test_failed_round_is_recorded_absence_never_raised(tmp_path):
    async def transport():
        raise RuntimeError("transport down")

    sampler = CompositeWideSampler(
        path=str(tmp_path / "w.sqlite"), transport=transport)
    sampler.initialize()
    rows = await sampler.sample_round()  # must not raise
    await asyncio.to_thread(sampler._flush_sync)
    assert all(got is None for r in rows for got in r["venues"].values())
    assert sampler.stats["round_errors"] == 1
    stored = _rows(tmp_path / "w.sqlite")
    assert len(stored) == 4
    assert all(r[1:] == (None, None, None, None) for r in stored)
    sampler.close()


def test_epoch_stable_across_reopen(tmp_path):
    path = str(tmp_path / "w.sqlite")
    first = CompositeWideSampler(path=path)
    first.initialize()
    epoch1 = _meta(path, "epoch")
    first.close()
    second = CompositeWideSampler(path=path)
    second.initialize()
    assert _meta(path, "epoch") == epoch1
    assert len(epoch1) == 32
    second.close()


async def test_grid_loop_lands_rows_for_all_assets_and_stops(
        tmp_path, monkeypatch):
    monkeypatch.setattr(wide_mod, "GRID_S", 0.05)
    monkeypatch.setattr(wide_mod, "FLUSH_EVERY_S", 0.05)

    async def transport():
        return _books(datetime.now(UTC) - timedelta(seconds=0.2))

    path = str(tmp_path / "w.sqlite")
    sampler = CompositeWideSampler(path=path, transport=transport)
    sampler.initialize()
    state = {"stop": False}

    async def _stopper():
        await asyncio.sleep(0.4)
        state["stop"] = True

    await asyncio.gather(
        sampler.run_forever(should_stop=lambda: state["stop"]),
        _stopper())
    sampler.close()
    stored = _rows(path)
    by_asset = {}
    for r in stored:
        by_asset[r[0]] = by_asset.get(r[0], 0) + 1
    assert set(by_asset) == set(ASSETS)
    assert all(n >= 3 for n in by_asset.values())
    assert _meta(path, "rounds_total") is not None
    assert int(_meta(path, "rounds_total")) >= 6


def test_module_is_segregated_from_the_production_reference():
    """Structural: the wide sampler must not import the production
    reference path or the first sampler — it is an independent
    measurement stream by design, so a fault in it cannot reach
    the live composite or the Dec-31 collection. (Prose mentions
    in the docstring are fine; imports are the coupling.)"""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(wide_mod))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    for forbidden in ("parlay_bot.perpetuals.spot_reference",
                      ("parlay_bot.perpetuals"
                       ".polymarket_composite_twap_sampler")):
        assert forbidden not in imported, forbidden
    src = inspect.getsource(wide_mod)
    for forbidden in ("self.store", "upsert", "selected("):
        assert forbidden not in src, forbidden
