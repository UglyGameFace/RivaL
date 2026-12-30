"""Authenticated Polymarket PolyBolt SPOT stream (provider: Pyth).

Shadow reference only -- NOT a settlement substitute, never a strike
source, and no model reads this table yet.

Why this exists (2026-12-30): the official reference channel
(price.crypto.twap, 60-second Chainlink) is gated on a Chainlink Data
Streams key this deployment does not hold -- every TWAP subscription
is refused (chainlink_not_entitled) and the composed engine's oracle
reference has been dark since 2026-12-21. The venue's older RTDS
price topics were retired on 2026-11-30. What the venue DOES serve
on the same authenticated PolyBolt connection, under the CLOB
credentials the bot already holds and with no Chainlink key, is the
spot channel (price.crypto) with named non-Chainlink providers.
Measured live from inside this deployment on 2026-12-30: auth
accepted, subscriptions accepted, ~1 frame/second per provider
(pyth and binance) for btcusd.

This module records the Pyth spot stream so its basis against the
settlement series can be MEASURED before anyone proposes trusting
it. Pyth spot is not the Chainlink TWAP-60s the venue settles on:
gaps measured against it carry basis risk, exactly like the
composite blend's. Promotion of this stream to any live use (a
caller reference, a strike source) requires its own registered
read against the settlement record -- collection alone approves
nothing. The digest is of transport-received data, NOT a signed
oracle attestation.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import threading
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from websockets.asyncio.client import connect

_LOG = logging.getLogger(__name__)
WS = "wss://ws-live-v2.polymarket.com/ws"
CHANNEL = "price.crypto"
PROVIDER = "pyth"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
SYMBOLS = {asset.lower() + "usd": asset for asset in ASSETS}
MAX_AGE = timedelta(seconds=8)
MAX_SAMPLE_AGE = timedelta(minutes=3)


class _TransientAuthUnavailable(Exception):
    """The provider explicitly reported temporary auth failure."""


@dataclass(frozen=True)
class SpotTick:
    asset: str
    observed_at: datetime
    received_at: datetime
    price: float
    receipt_sha256: str


def _ms(value: object) -> datetime:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("missing source timestamp")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid PolyBolt source timestamp")
    return datetime.fromtimestamp(value / 1000, UTC)


class PolyBoltSpot:
    """Read-only, bounded Pyth spot snapshots from PolyBolt.

    A second, independent connection beside the TWAP client's: it
    never carries a Chainlink key, so nothing here can disturb the
    official channel's auth or subscription state.
    """

    def __init__(self, *, api_key: str | None, secret: str | None,
                 passphrase: str | None):
        self._creds = (api_key, secret, passphrase)
        self._ticks: dict[str, deque[SpotTick]] = {
            asset: deque(maxlen=220) for asset in ASSETS
        }
        self._sequence: int | None = None
        self._authenticated = False
        self._subscribed = False
        self._subscription_lost = False
        self._healthy_since: datetime | None = None
        self._last_error = "not connected"
        self.auth_rejected = False
        self._auth_at: datetime | None = None
        self._valid_observations: int = 0
        self._reconnects: int = 0
        # Optional sink for every accepted tick (the spot reference
        # recorder). Set by the owner after construction; None means
        # the stream behaves exactly as before, ticks in memory only.
        self.tick_sink = None

    @property
    def configured(self) -> bool:
        return all(
            isinstance(x, str) and bool(x.strip()) for x in self._creds
        )

    def _auth_frame(self) -> dict:
        """The connection's first frame, per the venue's contract.

        CLOB credentials only. No chainlink_api_key is ever sent on
        this connection: the spot channel with a non-Chainlink
        provider does not need one, and keeping this connection
        key-free is what leaves the TWAP connection's entitlement
        state entirely its own.
        """
        key, secret, passphrase = self._creds
        return {
            "op": "auth", "rid": "rival-spot-auth",
            "auth": {
                "apiKey": key, "secret": secret,
                "passphrase": passphrase,
            },
        }

    def _subscribe_frame(self) -> dict:
        subscriptions = [
            {
                "channel": CHANNEL,
                "filter": {
                    "symbol": asset.lower() + "usd",
                    "provider": PROVIDER,
                },
            }
            for asset in ASSETS
        ]
        return {
            "op": "subscribe", "rid": "rival-spot",
            "subscriptions": subscriptions,
        }

    @property
    def subscription_lost(self) -> bool:
        return self._subscription_lost

    def reset(self) -> None:
        self._sequence = None
        self._subscribed = False
        self._subscription_lost = False
        self._authenticated = False
        self._healthy_since = None
        self._auth_at = None
        for ticks in self._ticks.values():
            ticks.clear()

    def status(self, *, now: datetime | None = None) -> dict:
        checked = now or datetime.now(UTC)
        if checked.tzinfo is None or checked.utcoffset() is None:
            raise ValueError("diagnostic clock must be timezone-aware")
        checked = checked.astimezone(UTC)
        fresh = [
            asset for asset in ASSETS
            if self._ticks[asset]
            and timedelta(0)
            <= checked - self._ticks[asset][-1].observed_at
            <= MAX_AGE
        ]
        return {
            "configured": self.configured,
            "connected": self._authenticated and self._subscribed,
            "authenticated": self._authenticated,
            "channel": CHANNEL,
            "provider": PROVIDER,
            "assets_fresh": fresh,
            "valid_spot_live": bool(
                self._authenticated and self._subscribed and fresh
            ),
            "accepted_spot_samples": self._valid_observations,
            "last_valid_spot_at": (
                self._healthy_since.isoformat()
                if self._healthy_since else None
            ),
            "auth_at": (
                self._auth_at.isoformat() if self._auth_at else None
            ),
            "auth_rejected": self.auth_rejected,
            "reconnects": self._reconnects,
            "last_error": self._last_error,
            "model_approved": False,
        }

    def latest(self, asset: str) -> SpotTick | None:
        ticks = self._ticks.get(asset)
        return ticks[-1] if ticks else None

    def accept(self, message: object, *,
               received_at: datetime | None = None) -> int:
        """Apply server frames. A dropped/gapped stream clears."""
        received = received_at or datetime.now(UTC)
        if received.utcoffset() is None:
            raise ValueError("receipt clock must be aware")
        received = received.astimezone(UTC)
        if not isinstance(message, dict):
            raise TypeError("invalid PolyBolt frame")
        operation = message.get("op")
        if operation == "authed":
            self._authenticated = True
            self._auth_at = received
            self._last_error = None
            return 0
        if operation == "error":
            raw_code = message.get("code")
            code = raw_code if raw_code in (
                "auth_invalid", "auth_required", "auth_unavailable",
                "bad_filter", "bad_channel", "sub_limit",
                "rate_limited",
            ) else "provider_error"
            self._last_error = code
            self._subscribed = False
            self._subscription_lost = True
            if code in ("auth_invalid", "auth_required"):
                self._authenticated = False
                self.auth_rejected = True
            provider_code = (
                raw_code if isinstance(raw_code, str)
                and 0 < len(raw_code) <= 64
                and raw_code.isprintable()
                else None
            )
            _LOG.warning(
                "RivaL PolyBolt spot provider error code=%s "
                "provider_code=%s (no credentials logged)",
                code, provider_code,
            )
            return 0
        if operation == "subscribed":
            if message.get("channel") == CHANNEL \
                    and self._authenticated:
                if not self._subscribed:
                    _LOG.info(
                        "RivaL PolyBolt spot (Pyth) subscription "
                        "accepted"
                    )
                self._subscribed = True
                self._subscription_lost = False
            return 0
        if message.get("channel") != CHANNEL \
                or not self._authenticated:
            return 0
        seq = message.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) \
                or seq < 1:
            raise ValueError("missing source sequence")
        if message.get("dropped", 0) or (
            self._sequence is not None and seq != self._sequence + 1
        ):
            for ticks in self._ticks.values():
                ticks.clear()
            self._last_error = "PolyBolt dropped or out-of-order frames"
            self._sequence = seq
            return 0
        if self._sequence is None and seq != 1:
            self._last_error = "PolyBolt stream lacks initial sequence"
            return 0
        self._sequence = seq
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return 0
        symbol = payload.get("symbol")
        if symbol not in SYMBOLS or payload.get("source") != PROVIDER:
            return 0
        asset = SYMBOLS[symbol]
        batch = payload.get("data") if message.get("snapshot") \
            else [payload]
        if not isinstance(batch, list) or len(batch) > 150:
            return 0
        updated = 0
        for item in batch:
            if not isinstance(item, dict):
                continue
            try:
                stamp = _ms(item.get("timestamp"))
                raw_price = item.get("full_accuracy_value")
                if raw_price is None:
                    raw_price = item.get("value")
                price = float(raw_price)
                if (
                    not math.isfinite(price) or price <= 0
                    or received - stamp > MAX_SAMPLE_AGE
                    or stamp - received > timedelta(seconds=3)
                    or stamp < received - timedelta(minutes=2,
                                                    seconds=10)
                ):
                    continue
                evidence = json.dumps({
                    "channel": CHANNEL, "symbol": symbol,
                    "source": PROVIDER,
                    "seq": seq, "timestamp": item["timestamp"],
                    "value": str(raw_price),
                }, sort_keys=True, separators=(",", ":")).encode()
                tick = SpotTick(
                    asset, stamp, received, price,
                    hashlib.sha256(evidence).hexdigest(),
                )
                stream = self._ticks[asset]
                if stream and stamp <= stream[-1].observed_at:
                    continue
                stream.append(tick)
                self._valid_observations += 1
                self._healthy_since = stamp
                updated += 1
                if self.tick_sink is not None:
                    try:
                        self.tick_sink(tick)
                    except Exception:  # noqa: BLE001 - sink isolation
                        _LOG.exception(
                            "RivaL PolyBolt spot tick sink failed"
                        )
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
        return updated

    async def run(self) -> None:
        """Single authenticated stream, bounded backoff (TWAP twin)."""
        if not self.configured:
            self._last_error = "CLOB API credentials not configured"
            return
        backoff = 1.0
        while True:
            self.reset()
            self._reconnects += 1
            _LOG.info(
                "RivaL PolyBolt spot connecting attempt=%d "
                "channel=%s provider=%s credentials_configured=true",
                self._reconnects, CHANNEL, PROVIDER,
            )
            try:
                async with connect(
                    WS, max_size=65536, open_timeout=10,
                    ping_interval=None, close_timeout=4,
                ) as socket:
                    await socket.send(json.dumps(self._auth_frame()))
                    auth = json.loads(
                        await asyncio.wait_for(socket.recv(), timeout=8)
                    )
                    if not isinstance(auth, dict):
                        self._last_error = "PolyBolt invalid auth response"
                        _LOG.warning(
                            "RivaL PolyBolt spot invalid auth response"
                        )
                        return
                    if auth.get("op") != "authed":
                        code = auth.get("code")
                        if code == "auth_unavailable":
                            self._last_error = (
                                "PolyBolt auth temporarily unavailable"
                            )
                            raise _TransientAuthUnavailable
                        self._last_error = (
                            "PolyBolt authentication rejected"
                            if code == "auth_invalid" else
                            "PolyBolt authentication not confirmed"
                        )
                        _LOG.warning(
                            "RivaL PolyBolt spot authentication not "
                            "confirmed (code=%s)",
                            code if code in (
                                "auth_invalid", "auth_required"
                            ) else "unrecognized",
                        )
                        if code in ("auth_invalid", "auth_required"):
                            self.auth_rejected = True
                        return
                    self.accept(auth)
                    _LOG.info(
                        "RivaL PolyBolt spot CLOB authentication verified"
                    )
                    await socket.send(
                        json.dumps(self._subscribe_frame())
                    )
                    backoff = 1.0
                    async for raw in socket:
                        self.accept(json.loads(raw))
                        if self._last_error in (
                            "auth_invalid", "auth_required"
                        ):
                            _LOG.warning(
                                "RivaL PolyBolt spot source rejected "
                                "subscription"
                            )
                            return
                        if self._subscription_lost:
                            self._last_error = (
                                "PolyBolt subscription lost to "
                                "provider error"
                            )
                            _LOG.warning(
                                "RivaL PolyBolt spot subscription "
                                "lost to provider error; retry"
                            )
                            break
            except asyncio.CancelledError:
                raise
            except _TransientAuthUnavailable:
                _LOG.warning(
                    "RivaL PolyBolt spot authentication temporarily "
                    "unavailable; retrying without exposing credentials"
                )
            except Exception:  # noqa: BLE001
                self._last_error = "PolyBolt transport interrupted"
                _LOG.warning(
                    "RivaL PolyBolt spot disconnected; read-only retry"
                )
            await asyncio.sleep(backoff + random.uniform(0, backoff))
            backoff = min(backoff * 2, 30)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_spot_reference_ticks (
    venue TEXT NOT NULL, asset TEXT NOT NULL,
    source_at TEXT NOT NULL, received_at TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    receipt_sha256 TEXT NOT NULL,
    PRIMARY KEY (venue, asset, source_at)
);
CREATE INDEX IF NOT EXISTS idx_spot_reference_series
    ON rival_spot_reference_ticks (venue, asset, source_at);
"""

VENUE = "polybolt-pyth"
MAX_TICK_AGE = timedelta(minutes=3)
MAX_TICK_FUTURE = timedelta(seconds=3)


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("spot tick clock requires timezone")
    return value.astimezone(UTC).isoformat()


class SpotReferenceRecorder:
    """Throttled, idempotent storage for the Pyth spot stream.

    The settlement-index recorder's twin, on its own table and
    venue label so the shadow series can never be mistaken for --
    or contaminate -- the settlement series. ``note()`` is called
    on the stream's receive path and never touches the database;
    ``flush()`` runs on a bot loop thread.
    """

    def __init__(self, store, *, throttle_seconds: int = 10):
        if throttle_seconds < 1:
            raise ValueError("spot reference throttle must be positive")
        self.store = store
        self.throttle_seconds = throttle_seconds
        self._lock = threading.RLock()
        self._ready = False
        self._pending: dict[str, SpotTick] = {}
        self._persisted_at: dict[str, datetime] = {}

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(_SCHEMA)
            self._ready = True

    def note(self, tick: SpotTick) -> None:
        """Offer one received tick; only the newest is kept."""
        if tick.asset not in ASSETS:
            return
        if not math.isfinite(tick.price) or tick.price <= 0:
            return
        if tick.observed_at.utcoffset() is None \
                or tick.received_at.utcoffset() is None:
            return
        if tick.received_at - tick.observed_at > MAX_TICK_AGE \
                or tick.observed_at - tick.received_at \
                > MAX_TICK_FUTURE:
            return
        with self._lock:
            pending = self._pending.get(tick.asset)
            if pending is not None \
                    and tick.observed_at <= pending.observed_at:
                return
            self._pending[tick.asset] = tick

    def flush(self) -> int:
        """Persist due pending ticks; returns rows written."""
        self.initialize()
        written = 0
        with self._lock:
            due: list[SpotTick] = []
            for asset, tick in list(self._pending.items()):
                last = self._persisted_at.get(asset)
                if last is None or (
                    tick.observed_at - last
                ).total_seconds() >= self.throttle_seconds:
                    due.append(tick)
            if not due:
                return 0
            with self.store.connect() as conn:
                for tick in due:
                    cursor = conn.execute(
                        """INSERT INTO rival_spot_reference_ticks
                           (venue, asset, source_at, received_at,
                            value, receipt_sha256)
                           VALUES (?, ?, ?, ?, ?, ?)
                           ON CONFLICT (venue, asset, source_at)
                           DO NOTHING""",
                        (
                            VENUE, tick.asset, _iso(tick.observed_at),
                            _iso(tick.received_at), tick.price,
                            tick.receipt_sha256,
                        ),
                    )
                    written += max(cursor.rowcount or 0, 0)
                    self._persisted_at[tick.asset] = tick.observed_at
            return written
