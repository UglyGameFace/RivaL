"""RivaL Virginia watcher — the trigger hot path, standalone.

Runs the same watch_window rule as the bot (same module, same
variants, same scopes) from a small app close to Polymarket's US
infrastructure, and records issuance into a signed append-only
outbox instead of a database. This process holds NO database
credential: every outbox line is HMAC-signed with the shared ingest
secret, and the bot host's receiver verifies, dedupes (record_id +
(model, slug)), and writes the rows. See
polymarket_trigger_ingest.py in the bot tree for the receiver.

The in-bot loop stays the writer of record if this watcher stops:
its rows and the watcher's race on the same (model, slug) keys and
land exactly once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from parlay_bot.http_heal import healing_transport
from parlay_bot.perpetuals import polymarket_trigger as trigger
from parlay_bot.perpetuals import polymarket_trigger_ingest as ingest
from parlay_bot.perpetuals import polymarket_trigger_ws as trigger_ws

_LOG = logging.getLogger("rival.virginia_watcher")
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
ORIGIN = "virginia-watcher"


def _serialize(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


class OutboxChallenger:
    """The challenger interface watch_window records through, backed
    by a signed append-only outbox file instead of the database."""

    def __init__(self, outbox_path: Path, secret: str):
        self._path = outbox_path
        self._secret = secret
        self._lock = threading.Lock()
        self._fired: set[tuple[str, str]] = set()
        self._no_trigger: set[tuple[str, str]] = set()
        if outbox_path.exists():
            for line in outbox_path.read_text().splitlines():
                try:
                    payload = json.loads(line)["payload"]
                except Exception:  # noqa: BLE001,S112 - torn line
                    continue
                key = (payload.get("model") or trigger.MODEL,
                       payload.get("slug") or "")
                if payload.get("kind") == "call":
                    self._fired.add(key)
                kwargs = payload.get("kwargs") or {}
                if str(kwargs.get("reject_reason", "")).startswith(
                        "no_trigger"):
                    self._no_trigger.add(key)

    def _append(self, payload: dict) -> None:
        line = ingest.signed_line(self._secret, payload)
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a") as fh:
                fh.write(line + "\n")

    def already_fired(self, slug: str, model: str = trigger.MODEL) -> bool:
        return (model, slug) in self._fired

    def fired_models(self, slug: str) -> set:
        return {model for (model, s) in self._fired if s == slug}

    def record_call(self, *, model: str = trigger.MODEL, **kwargs) -> bool:
        kwargs = {k: _serialize(v) for k, v in kwargs.items()}
        kwargs["trigger_meta"] = {
            **(kwargs.get("trigger_meta") or {}), "origin": ORIGIN}
        self._append({"kind": "call", "model": model,
                      "slug": kwargs["slug"],
                      "kwargs": {"model": model, **kwargs}})
        self._fired.add((model, kwargs["slug"]))
        return True

    def record_rejection(self, *, model: str = trigger.MODEL,
                         **kwargs) -> bool:
        kwargs = {k: _serialize(v) for k, v in kwargs.items()}
        kwargs["trigger_meta"] = {
            **(kwargs.get("trigger_meta") or {}), "origin": ORIGIN}
        if str(kwargs.get("reject_reason", "")).startswith("no_trigger") \
                and (model, kwargs["slug"]) in self._no_trigger:
            return False
        self._append({"kind": "rejection", "model": model,
                      "slug": kwargs["slug"],
                      "kwargs": {"model": model, **kwargs}})
        if str(kwargs.get("reject_reason", "")).startswith("no_trigger"):
            self._no_trigger.add((model, kwargs["slug"]))
        return True


def _slug_candidates(asset: str, window_seconds: int,
                     window_start: int) -> list[str]:
    if window_seconds == 3600:
        return [f"{asset.lower()}-updown-1h-{window_start}"]
    return [(f"{asset.lower()}-updown-{window_seconds // 60}m-"
             f"{window_start}")]


async def _find_notice(client: httpx.AsyncClient, asset: str,
                       window_seconds: int, window_start: int):
    """The window's market identity from Gamma, validated the same
    way the bot's reader validates it (declared token ids, distinct
    Up/Down, condition id present). Retries until window_start+120,
    the same deadline the bot uses; None when the market never
    appears — the window is skipped, never invented."""
    deadline = window_start + 120
    while int(time.time()) <= deadline:
        for slug in _slug_candidates(asset, window_seconds, window_start):
            try:
                res = await client.get(f"{GAMMA}/markets",
                                       params={"slug": slug})
                res.raise_for_status()
                rows = res.json()
            except Exception:  # noqa: BLE001 - retry until deadline
                rows = []
            for market in rows or []:
                try:
                    tokens = json.loads(market.get("clobTokenIds") or "[]")
                except Exception:  # noqa: BLE001 - malformed: not usable
                    tokens = []
                if len(tokens) == 2 and tokens[0] != tokens[1] \
                        and market.get("conditionId"):
                    return {"slug": slug,
                            "condition_id": market["conditionId"],
                            "resolution_source":
                                market.get("resolutionSource") or "",
                            "up_token_id": str(tokens[0]),
                            "down_token_id": str(tokens[1])}
        await asyncio.sleep(10)
    return None


async def _scope_loop(outbox: OutboxChallenger,
                      client: httpx.AsyncClient, *,
                      asset: str, window_seconds: int) -> None:
    horizon = window_seconds // 60
    pair = trigger.COINBASE_PAIRS[asset]
    supervised: int | None = None
    while True:
        now = int(time.time())
        window_start = now - (now % window_seconds)
        if supervised == window_start:
            await asyncio.sleep(
                max(1.0, window_start + window_seconds - time.time()))
            continue
        if now < window_start + 2:
            await asyncio.sleep(window_start + 2 - now)
        notice = await _find_notice(client, asset, window_seconds,
                                    window_start)
        if notice is None:
            _LOG.info("no %s %dm market for window=%d; skipping",
                      asset, horizon, window_start)
            supervised = window_start
            continue

        async def fetch_spot(window_start=window_start, pair=pair):
            start_iso = datetime.fromtimestamp(
                window_start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            end_iso = datetime.fromtimestamp(
                int(time.time()) + 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            res = await client.get(
                f"{trigger.COINBASE}/products/{pair}/candles",
                params={"granularity": 60, "start": start_iso,
                        "end": end_iso})
            res.raise_for_status()
            data = res.json()
            if not data:
                raise RuntimeError("Coinbase returned no candles")
            return data

        async def fetch_book(token_id, _cid=notice["condition_id"]):
            res = await client.get(f"{CLOB}/book",
                                   params={"token_id": token_id})
            res.raise_for_status()
            book = res.json()
            if not isinstance(book, dict) \
                    or book.get("asset_id") != token_id \
                    or book.get("market") != _cid:
                raise RuntimeError("book identity")
            mid_res = await client.get(
                f"{CLOB}/midpoint", params={"token_id": token_id})
            mid_res.raise_for_status()
            return book, float(mid_res.json()["mid"])

        async def fetch_recheck(token_id):
            res = await client.get(f"{CLOB}/midpoint",
                                   params={"token_id": token_id})
            res.raise_for_status()
            return float(res.json()["mid"])

        async def feed_factory(_up=notice["up_token_id"],
                               _down=notice["down_token_id"], _pair=pair):
            feed = trigger_ws.TriggerFeed(
                [_up, _down], _pair,
                log=lambda message: _LOG.info(
                    "%s %dm %s", asset, horizon, message))
            await feed.start()
            return feed

        try:
            summary = await trigger.watch_window(
                outbox,
                slug=notice["slug"], condition_id=notice["condition_id"],
                resolution_source=notice["resolution_source"],
                window_start=window_start,
                up_token_id=notice["up_token_id"],
                down_token_id=notice["down_token_id"],
                variants=trigger.VARIANTS,
                window_seconds=window_seconds, asset=asset,
                feed_factory=feed_factory,
                fetch_spot=fetch_spot, fetch_book=fetch_book,
                fetch_recheck=fetch_recheck,
                log=lambda message: _LOG.info(
                    "%s %dm %s", asset, horizon, message))
        except Exception:  # noqa: BLE001 - one bad window never loops
            _LOG.exception("%s %dm window=%d watcher error; skipping",
                           asset, horizon, window_start)
            supervised = window_start
            continue
        supervised = window_start
        _LOG.info("%s %dm window=%d summary=%s",
                  asset, horizon, window_start, summary.get("outcome"))


async def _amain() -> None:
    secret = os.environ.get("RIVAL_WATCHER_INGEST_SECRET", "")
    if not secret:
        raise SystemExit("RIVAL_WATCHER_INGEST_SECRET is required")
    outbox = OutboxChallenger(
        Path(os.environ.get("RIVAL_WATCHER_OUTBOX", "logs/outbox.jsonl")),
        secret)
    _LOG.info("virginia watcher live: scopes=%d variants=%d",
              len(trigger.SCOPES), len(trigger.VARIANTS))
    # The one client every scope shares rides a self-healing
    # transport: a wedged pool is rebuilt after repeated timeouts
    # (with a WARNING) instead of failing every Gamma/Coinbase/CLOB
    # read until a restart — the wedge shape PR #1071 fixed for the
    # bot's Polymarket reader.
    async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0),
            transport=healing_transport("Virginia watcher")) as client:
        await asyncio.gather(*(
            _scope_loop(outbox, client, asset=asset,
                        window_seconds=window_seconds)
            for asset, window_seconds in trigger.SCOPES))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
