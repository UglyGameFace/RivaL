"""Composite wide-blend sampler — book mids from the venues the
production composite does NOT use, on the same 2 s grid, into its
own container-local staging file.

Why this exists (2026-12-24): the live SpotReference composite
forms from exactly {bitstamp, coinbase, gemini} — Bitfinex is in
the venue list but its candle gate keeps it out of the composite
for every asset, and for ETH/SOL/XRP its book is never even
sampled. The owner asked what a wider blend is missing. This
sampler is the measurement that answers it: every 2 seconds it
records the top-of-book mid of each additional venue that is
reachable from this host — Kraken, OKX, Binance US, and Bitfinex
(books for all four assets, fetched directly, no candle gate) —
so an off-box scorer can rebuild wider composites from the same
instants and grade their trailing-60 s TWAPs against the same
Gamma strikes the composite-TWAP recorder already scores.

Reachability is a measured property of THIS host, not an
assumption (probed 2026-12-24 from inside the app container):
api.binance.com answers 451 (restricted location) and Bybit
answers 403 (country block) — neither can join a blend from here
and neither is attempted. Kraken, OKX, Binance US and Bitfinex
answer 200. No proxy, rotation, or geographic bypass is used or
would be acceptable.

Segregation, stronger than the composite-TWAP sampler's: this
module is a SEPARATE module with its own HTTP client, its own
staging file, its own Settings flag (default OFF) and its own
guard in the wiring. It does not import or call the production
reference or the first sampler, shares no state with them, and
adds no requests to Coinbase, Bitstamp or Gemini (their rate
budgets are the first sampler's). Its venues are fetched with
four batched calls per round (Kraken multi-pair, Binance US
multi-symbol, Bitfinex multi-ticker, OKX per-asset). A fault
here can only ever cost this measurement its own rows.

Price definition mirrors the production book rule: the mid of
the best bid/ask, accepted only when the venue stamp is fresh
(0 <= receipt - at <= 15 s) and the spread is sane (ask/bid
<= 1.01); anything else is a recorded absence. Venue stamps:
OKX carries a real millisecond book timestamp in its payload;
the other three are stamped from the HTTP Date header — the
production http-snapshot choice for venues without a
trustworthy book stamp.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-composite-wide-sampler-v1"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
VENUES = ("kraken", "okx", "binance_us", "bitfinex")
GRID_S = 2.0
ROUND_TIMEOUT_S = 10.0
FLUSH_EVERY_S = 10.0
MAX_AGE_S = 15.0
MAX_SPREAD = 1.01
DEFAULT_FILENAME = "composite_twap_wide_samples.sqlite"

KRAKEN_PAIRS = "XBTUSD,ETHUSD,SOLUSD,XRPUSD"
KRAKEN_KEYS = {"BTC": "XXBTZUSD", "ETH": "XETHZUSD",
               "SOL": "SOLUSD", "XRP": "XXRPZUSD"}
BINANCE_US_SYMBOLS = '["BTCUSD","ETHUSD","SOLUSD","XRPUSD"]'
BITFINEX_SYMBOLS = "tBTCUSD,tETHUSD,tSOLUSD,tXRPUSD"

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms        INTEGER NOT NULL,
    receipt_ms   INTEGER NOT NULL,
    asset        TEXT NOT NULL,
    kraken       REAL, kraken_age_s      REAL,
    okx          REAL, okx_age_s         REAL,
    binance_us   REAL, binance_us_age_s  REAL,
    bitfinex     REAL, bitfinex_age_s    REAL
);
CREATE INDEX IF NOT EXISTS samples_asset_ts ON samples (asset, ts_ms);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _gate(bid, ask, at, receipt):
    """(mid, age_s) for one venue book, or None. Mirrors the
    production book gates: positive crossed-free quotes, spread
    within 1%, venue stamp fresh within [0, 15] s of receipt."""
    try:
        bid = float(bid)
        ask = float(ask)
    except (TypeError, ValueError):
        return None
    if at is None or bid <= 0 or ask <= 0 or ask < bid:
        return None
    if ask / bid > MAX_SPREAD:
        return None
    age = (receipt - at).total_seconds()
    if not 0.0 <= age <= MAX_AGE_S:
        return None
    return ((bid + ask) / 2.0, round(age, 3))


def extract_kraken(payload, at):
    """Kraken Ticker payload -> {asset: (bid, ask, at)}.
    a[0] is the ask, b[0] the bid; the stamp is the HTTP Date."""
    out = {}
    result = (payload or {}).get("result") or {}
    for asset, key in KRAKEN_KEYS.items():
        row = result.get(key)
        if not row:
            continue
        try:
            out[asset] = (float(row["b"][0]), float(row["a"][0]), at)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return out


def extract_binance_us(payload, at):
    """Binance US bookTicker array -> {asset: (bid, ask, at)}."""
    out = {}
    for row in payload or []:
        try:
            symbol = row["symbol"]
            if not symbol.endswith("USD"):
                continue
            asset = symbol[:-3]
            if asset in ASSETS:
                out[asset] = (float(row["bidPrice"]),
                              float(row["askPrice"]), at)
        except (KeyError, TypeError, ValueError):
            continue
    return out


def extract_bitfinex(payload, at):
    """Bitfinex /v2/tickers rows -> {asset: (bid, ask, at)}.
    Row layout: [symbol, bid, bid_size, ask, ask_size, ...]."""
    out = {}
    for row in payload or []:
        try:
            symbol = row[0]
            if not (isinstance(symbol, str) and symbol.startswith("t")
                    and symbol.endswith("USD")):
                continue
            asset = symbol[1:-3]
            if asset in ASSETS:
                out[asset] = (float(row[1]), float(row[3]), at)
        except (IndexError, TypeError, ValueError):
            continue
    return out


def extract_okx(payload):
    """OKX ticker payload -> {asset: (bid, ask, at)} with the
    venue's own millisecond book timestamp as the stamp."""
    out = {}
    for row in (payload or {}).get("data") or []:
        try:
            inst = row["instId"]
            if not inst.endswith("-USDT"):
                continue
            asset = inst[:-5]
            if asset not in ASSETS:
                continue
            at = datetime.fromtimestamp(int(row["ts"]) / 1000.0, UTC)
            out[asset] = (float(row["bidPx"]), float(row["askPx"]), at)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return out


def build_round_rows(books, receipt):
    """One staging row per asset from a round's venue books.
    books: {venue: {asset: (bid, ask, at)}}. Pure — unit-tested
    without any transport. A venue that is missing, stale, or
    crossed is a recorded absence for that asset, never an error."""
    receipt_ms = int(receipt.timestamp() * 1000)
    rows = []
    for asset in ASSETS:
        venues = {}
        for venue in VENUES:
            got = (books.get(venue) or {}).get(asset)
            venues[venue] = _gate(*got, receipt) if got else None
        rows.append({"ts_ms": receipt_ms, "receipt_ms": receipt_ms,
                     "asset": asset, "venues": venues})
    return rows


class CompositeWideSampler:
    """Standing 2 s sampler of the wide-blend venues.

    ``initialize`` (sync — call via to_thread) opens/creates its
    own staging file and epoch; ``run_forever`` is the async grid
    loop. Fully guarded: a sampler fault is logged and counted,
    never raised into the bot. The transport is injectable for
    tests; production uses its own httpx client."""

    def __init__(self, path=None, transport=None):
        self._path = path or os.path.join(os.getcwd(), DEFAULT_FILENAME)
        self._transport = transport
        self._client = None
        self._conn = None
        self._buffer = []
        self._write_lock = threading.Lock()
        self.stats = {"rounds": 0, "round_errors": 0,
                      "slots_skipped": 0, "last_sample_ms": None,
                      "venue_answers": {v: 0 for v in VENUES}}

    # -- lifecycle -------------------------------------------------
    def initialize(self):
        conn = sqlite3.connect(self._path, timeout=30,
                               check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        row = conn.execute(
            "SELECT value FROM meta WHERE key='epoch'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('epoch', ?)",
                (uuid.uuid4().hex,))
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('model', ?)",
                (MODEL,))
            conn.execute(
                "INSERT INTO meta (key, value)"
                " VALUES ('created_at_ms', ?)",
                (str(int(time.time() * 1000)),))
        conn.commit()
        self._conn = conn
        _LOG.info("composite wide-blend sampler initialized path=%s",
                  self._path)

    def close(self):
        try:
            self._flush_sync()
        except Exception:  # noqa: BLE001 - close is best-effort
            _LOG.debug("wide sampler: final flush failed",
                       exc_info=True)
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            _LOG.debug("wide sampler: connection close failed",
                       exc_info=True)
        self._conn = None
        self._client = None

    # -- writes ----------------------------------------------------
    def _insert_sync(self, row):
        venues = row["venues"]
        vals = {}
        for v in VENUES:
            got = venues.get(v)
            vals[v] = got[0] if got else None
            vals[v + "_age"] = got[1] if got else None
        self._conn.execute(
            "INSERT INTO samples (ts_ms, receipt_ms, asset, kraken,"
            " kraken_age_s, okx, okx_age_s, binance_us,"
            " binance_us_age_s, bitfinex, bitfinex_age_s)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (row["ts_ms"], row["receipt_ms"], row["asset"],
             vals["kraken"], vals["kraken_age"],
             vals["okx"], vals["okx_age"],
             vals["binance_us"], vals["binance_us_age"],
             vals["bitfinex"], vals["bitfinex_age"]))
        self._conn.commit()

    def _flush_sync(self):
        with self._write_lock:
            rows, self._buffer = self._buffer, []
            for row in rows:
                self._insert_sync(row)
            heartbeat = {
                "rounds_total": self.stats["rounds"],
                "last_sample_ms": self.stats["last_sample_ms"],
                "stats_json": json.dumps(self.stats),
                "flushed_at_ms": int(time.time() * 1000),
            }
            for key, value in heartbeat.items():
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET"
                    " value=excluded.value",
                    (key, None if value is None else str(value)))
            self._conn.commit()

    # -- transport ---------------------------------------------------
    def _http(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=8, follow_redirects=False,
                limits=httpx.Limits(max_connections=16))
        return self._client

    @staticmethod
    def _date_header(response):
        try:
            return parsedate_to_datetime(response.headers["Date"])
        except Exception:  # noqa: BLE001 - a missing stamp is an absence
            return None

    async def _fetch_venue(self, venue):
        """{asset: (bid, ask, at)} for one venue; {} on any
        failure — a failed venue is an absence, never raised."""
        try:
            client = self._http()
            if venue == "kraken":
                r = await client.get(
                    "https://api.kraken.com/0/public/Ticker",
                    params={"pair": KRAKEN_PAIRS})
                r.raise_for_status()
                return extract_kraken(r.json(), self._date_header(r))
            if venue == "binance_us":
                r = await client.get(
                    "https://api.binance.us/api/v3/ticker/bookTicker",
                    params={"symbols": BINANCE_US_SYMBOLS})
                r.raise_for_status()
                return extract_binance_us(r.json(),
                                          self._date_header(r))
            if venue == "bitfinex":
                r = await client.get(
                    "https://api-pub.bitfinex.com/v2/tickers",
                    params={"symbols": BITFINEX_SYMBOLS})
                r.raise_for_status()
                return extract_bitfinex(r.json(), self._date_header(r))
            if venue == "okx":
                async def one(asset):
                    r = await client.get(
                        "https://www.okx.com/api/v5/market/ticker",
                        params={"instId": f"{asset}-USDT"})
                    r.raise_for_status()
                    return extract_okx(r.json())

                merged = {}
                for part in await asyncio.gather(
                        *(one(a) for a in ASSETS),
                        return_exceptions=True):
                    if isinstance(part, dict):
                        merged.update(part)
                return merged
        except Exception:  # noqa: BLE001 - a failed venue is a datum
            _LOG.debug("wide sampler: venue fetch failed venue=%s",
                       venue, exc_info=True)
            return {}
        return {}

    async def _round_books(self):
        if self._transport is not None:
            return await self._transport()
        parts = await asyncio.gather(
            *(self._fetch_venue(v) for v in VENUES))
        return dict(zip(VENUES, parts, strict=True))

    # -- sampling ----------------------------------------------------
    async def sample_round(self):
        """One round for all four assets, buffered for the next
        flush. Never raises.

        The receipt instant is stamped AFTER the fetches return
        — the production sampler's own convention (its ages are
        computed against the post-fetch now). Stamping it before
        the fetch would charge every venue's stamp with the
        fetch's own latency: under this bot's event-loop load a
        response routinely lands seconds after the round starts,
        its Date stamp then sits AFTER the receipt, and the
        freshness gate reads a negative age and throws away a
        perfectly fresh book. (Measured on the first pilot hour,
        2026-12-25: steady-state answer rates of only ~40-65%
        per venue with pre-fetch stamping, while isolated fetches
        from the same host answered 8/8 with sub-second stamps.)
        """
        started = datetime.now(UTC)
        try:
            books = await asyncio.wait_for(
                self._round_books(), timeout=ROUND_TIMEOUT_S)
            receipt = datetime.now(UTC)
            rows = build_round_rows(books, receipt)
            for row in rows:
                for venue, got in row["venues"].items():
                    if got is not None:
                        self.stats["venue_answers"][venue] += 1
        except Exception:  # noqa: BLE001 - a failed round is a datum
            self.stats["round_errors"] += 1
            rows = build_round_rows({}, started)
        self._buffer.extend(rows)
        self.stats["rounds"] += 1
        self.stats["last_sample_ms"] = rows[0]["ts_ms"]
        return rows

    async def run_forever(self, *, should_stop):
        """The standing grid: one 2 s round task (all assets per
        round) plus a flush task, until should_stop()."""
        anchor = time.monotonic()
        far_future = anchor + 10 * 365 * 24 * 3600

        async def flush_loop():
            while not should_stop():
                await asyncio.sleep(FLUSH_EVERY_S)
                try:
                    await asyncio.to_thread(self._flush_sync)
                except Exception:  # noqa: BLE001 - flush never fatal
                    _LOG.exception("composite wide sampler flush failed")

        async def grid_loop():
            slot = 0
            while True:
                tick_at = anchor + slot * GRID_S
                now_m = time.monotonic()
                if tick_at >= far_future:
                    return
                if now_m < tick_at:
                    await asyncio.sleep(tick_at - now_m)
                elif now_m > tick_at + GRID_S:
                    missed = int((now_m - tick_at) // GRID_S)
                    self.stats["slots_skipped"] += missed
                    slot += missed
                    continue
                await self.sample_round()
                slot += 1

        tasks = [asyncio.create_task(grid_loop()),
                 asyncio.create_task(flush_loop())]
        try:
            while not should_stop():
                done, _pending = await asyncio.wait(
                    tasks, timeout=1.0,
                    return_when=asyncio.FIRST_COMPLETED)
                if done:
                    _LOG.error(
                        "composite wide-blend sampler: a worker "
                        "task ended unexpectedly; sampler stopping")
                    break
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.to_thread(self._flush_sync)
            except Exception:  # noqa: BLE001
                _LOG.exception(
                    "composite wide sampler final flush failed")
