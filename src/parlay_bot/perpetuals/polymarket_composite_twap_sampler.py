"""Composite-TWAP sampler — book-sampled SpotReference composite
on a fixed 2 s grid, recorded to a container-local SQLite file.

Why this exists (2026-12-24): the composite-TWAP research run
(~/workspace/rival-composite-twap-research-20261223/REPORT.md)
showed a 60-second average of the composite tracks the Chainlink
TWAP-60s at median ~1.4–1.9 bp, but the deciding measurement —
the *book-sampled* composite-TWAP scored live against market
strikes — was never collectable, because SpotReference persists
nothing and the shadow records one spot sample per fire. This
sampler is that missing collection: every 2 seconds per asset it
takes the production composite through its own access path
(``SpotReference.snapshots`` + ``combine`` — the same instance
and functions the spot-parity recorder uses, minus the parity
path's 10 s cache, which would alias a 2 s grid) and writes the
composite price, its venue set, and every venue's book price and
age to its OWN SQLite file in the app directory.

Why it lives in the bot process: an external sampler on the
operations VM was built and measured first (2026-12-24 probes).
The composite definition is a pure function of public REST
responses, but two of the four venues (Gemini, Bitfinex) stamp
their books with the HTTP Date header, and ``combine``'s source
gate requires 0 <= now - at <= 15 s. The operations VM's clock
trails the egress path's Date stamps by ~0.3–1 s, so those
venues' ages landed negative and the quorum assembled in ~2% of
rounds (Gemini present in 9 of ~330 sampled rounds; the composite
formed once per asset in a 120 s run) — the external inputs are
NOT the live composite's inputs. In this process the same gates
pass at the rate the live shadow proves (its rows carry the
{bitstamp, coinbase, gemini} set as a matter of routine).

Segregation: the sampler writes only its own file. It reads the
shared SpotReference instance (read-only calls), imports only
``combine`` from the composite's own module, and no live surface
reads the file. An off-box collector pulls the file's rows into
the research store on the operations VM, where they are scored
against Gamma strikes; nothing flows back. The Settings flag
``rival_composite_twap_sampler_enabled`` is the kill switch:
off, the loop is never spawned and the file is never touched.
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
from datetime import UTC, datetime, timedelta

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-composite-twap-sampler-v1"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
VENUES = ("coinbase", "bitstamp", "gemini", "bitfinex")
GRID_S = 2.0
ROUND_TIMEOUT_S = 10.0
FLUSH_EVERY_S = 10.0
DEFAULT_FILENAME = "composite_twap_samples.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms        INTEGER NOT NULL,
    receipt_ms   INTEGER NOT NULL,
    asset        TEXT NOT NULL,
    composite    REAL,
    sources      TEXT,
    coinbase     REAL, coinbase_age_s  REAL,
    bitstamp     REAL, bitstamp_age_s  REAL,
    gemini       REAL, gemini_age_s    REAL,
    bitfinex     REAL, bitfinex_age_s  REAL
);
CREATE INDEX IF NOT EXISTS samples_asset_ts ON samples (asset, ts_ms);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def build_row(asset, raw_sources, comb, receipt):
    """One samples row (dict) from a snapshots() result and its
    combine() result. Pure — unit-tested without a SpotReference.

    ts_ms is the composite's own price-time (the oldest venue
    input) when the composite formed, else the receipt time.
    Per-venue price/age are recorded for every venue that
    answered, whether or not it made the quorum."""
    receipt_ms = int(receipt.timestamp() * 1000)
    venues = {}
    for v in VENUES:
        src = (raw_sources or {}).get(v)
        if src is None:
            venues[v] = None
            continue
        try:
            venues[v] = (float(src["price"]),
                         round((receipt - src["at"]).total_seconds(), 3))
        except Exception:  # noqa: BLE001 - a malformed source is an absence
            venues[v] = None
    composite = None
    sources = None
    ts_ms = receipt_ms
    if comb is not None:
        composite = float(comb["price"])
        sources = sorted(comb["sources"].keys())
        ts_ms = int(comb["at"].timestamp() * 1000)
        for v, s in comb["sources"].items():
            try:
                at = datetime.fromisoformat(s["at"])
                venues[v] = (float(s["price"]),
                             round((receipt - at).total_seconds(), 3))
            except Exception:  # noqa: BLE001 - keep the raw-source row
                _LOG.debug("sampler: quorum source row unparsable",
                           exc_info=True)
    return {"ts_ms": ts_ms, "receipt_ms": receipt_ms, "asset": asset,
            "composite": composite, "sources": sources, "venues": venues}


class CompositeTwapSampler:
    """Standing 2 s sampler over the bot's shared SpotReference.

    Constructed with the bot's own SpotReference instance and the
    staging file path; ``initialize`` (sync — call via to_thread)
    opens/creates the file and its epoch; ``run_forever`` is the
    async grid loop. Fully guarded: a sampler fault is logged and
    counted, never raised into the bot."""

    def __init__(self, spot_reference, path=None):
        self._spot = spot_reference
        self._path = path or os.path.join(os.getcwd(), DEFAULT_FILENAME)
        self._conn = None
        self._buffer = []
        # Writes reach the connection from whichever worker thread
        # asyncio.to_thread picks (initialize, flush, close), so the
        # connection is thread-shareable and every write is taken
        # under this lock — one writer at a time, always.
        self._write_lock = threading.Lock()
        self.stats = {a: {"rounds": 0, "composite_ok": 0,
                          "round_errors": 0, "slots_skipped": 0,
                          "last_sample_ms": None} for a in ASSETS}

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
        _LOG.info("composite TWAP sampler initialized path=%s",
                  self._path)

    def close(self):
        try:
            self._flush_sync()
        except Exception:  # noqa: BLE001 - close is best-effort
            _LOG.debug("sampler: final flush on close failed",
                       exc_info=True)
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            _LOG.debug("sampler: staging connection close failed",
                       exc_info=True)
        self._conn = None

    # -- writes (sync; called directly for a round's 4 rows or via
    #    to_thread on the flush cadence) ---------------------------
    def _insert_sync(self, row):
        venues = row["venues"]
        vals = {}
        for v in VENUES:
            got = venues.get(v)
            vals[v] = got[0] if got else None
            vals[v + "_age"] = got[1] if got else None
        self._conn.execute(
            "INSERT INTO samples (ts_ms, receipt_ms, asset, composite,"
            " sources, coinbase, coinbase_age_s, bitstamp,"
            " bitstamp_age_s, gemini, gemini_age_s, bitfinex,"
            " bitfinex_age_s) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["ts_ms"], row["receipt_ms"], row["asset"],
             row["composite"],
             ",".join(row["sources"]) if row["sources"] else None,
             vals["coinbase"], vals["coinbase_age"],
             vals["bitstamp"], vals["bitstamp_age"],
             vals["gemini"], vals["gemini_age"],
             vals["bitfinex"], vals["bitfinex_age"]))
        self._conn.commit()

    def _flush_sync(self):
        with self._write_lock:
            self._flush_locked()

    def _flush_locked(self):
        rows, self._buffer = self._buffer, []
        for row in rows:
            self._insert_sync(row)
        heartbeat = {
            "rounds_total": sum(s["rounds"] for s in self.stats.values()),
            "composite_ok_total": sum(
                s["composite_ok"] for s in self.stats.values()),
            "last_sample_ms": max(
                (s["last_sample_ms"] or 0 for s in self.stats.values()),
                default=0) or None,
            "stats_json": json.dumps(self.stats),
            "flushed_at_ms": int(time.time() * 1000),
        }
        for key, value in heartbeat.items():
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, None if value is None else str(value)))
        self._conn.commit()

    # -- sampling --------------------------------------------------
    async def sample_once(self, asset):
        """One round for one asset: the composite's own access
        path (snapshots + combine, uncached), buffered for the
        next flush. Never raises."""
        from parlay_bot.perpetuals.spot_reference import combine

        stats = self.stats[asset]
        receipt = datetime.now(UTC)
        try:
            snaps = await asyncio.wait_for(
                self._spot.snapshots([asset]), timeout=ROUND_TIMEOUT_S)
            now = datetime.now(UTC)
            opens = (now - timedelta(minutes=1)).replace(
                second=0, microsecond=0)
            raw = snaps.get(asset, {}) if isinstance(snaps, dict) else {}
            comb = combine(raw, opens=opens, now=now)
            row = build_row(asset, raw, comb, now)
            if comb is not None:
                stats["composite_ok"] += 1
        except Exception:  # noqa: BLE001 - a failed round is a datum
            stats["round_errors"] += 1
            row = build_row(asset, {}, None, receipt)
        self._buffer.append(row)
        stats["rounds"] += 1
        stats["last_sample_ms"] = row["ts_ms"]
        return row

    async def _asset_loop(self, asset, t_end, anchor):
        slot = 0
        while True:
            tick_at = anchor + slot * GRID_S
            now_m = time.monotonic()
            if tick_at >= t_end:
                return
            if now_m < tick_at:
                await asyncio.sleep(tick_at - now_m)
            elif now_m > tick_at + GRID_S:
                missed = int((now_m - tick_at) // GRID_S)
                self.stats[asset]["slots_skipped"] += missed
                slot += missed
                continue
            await self.sample_once(asset)
            slot += 1

    async def run_forever(self, *, should_stop):
        """The standing grid loop: per-asset 2 s sampling tasks
        plus a flush task, until should_stop() says the bot is
        closing. Runs for the life of the process."""
        anchor = time.monotonic()
        far_future = anchor + 10 * 365 * 24 * 3600  # stop via should_stop

        async def flush_loop():
            while not should_stop():
                await asyncio.sleep(FLUSH_EVERY_S)
                try:
                    await asyncio.to_thread(self._flush_sync)
                except Exception:  # noqa: BLE001 - flush never fatal
                    _LOG.exception("composite TWAP sampler flush failed")

        tasks = [asyncio.create_task(
            self._asset_loop(a, far_future, anchor)) for a in ASSETS]
        tasks.append(asyncio.create_task(flush_loop()))
        try:
            while not should_stop():
                done, _pending = await asyncio.wait(
                    tasks, timeout=1.0,
                    return_when=asyncio.FIRST_COMPLETED)
                if done:
                    # A sampling or flush task ended on its own —
                    # the grid is broken; stop rather than run
                    # partial. The bot wrapper logs the exit.
                    _LOG.error(
                        "composite TWAP sampler: a worker task "
                        "ended unexpectedly; sampler stopping")
                    break
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.to_thread(self._flush_sync)
            except Exception:  # noqa: BLE001
                _LOG.exception("composite TWAP sampler final flush failed")
