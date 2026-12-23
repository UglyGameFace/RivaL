"""Authenticated Polymarket PolyBolt TWAP stream, independent of CLOB books.

Official v2 reference channel: price.crypto.twap, 60-second Chainlink only.
Never substitute a perp candle, RTDS, ordinary price.crypto or stale snapshots.
CLOB credentials and the Data Streams Username are required. The digest is of transport-received data,
NOT a signed oracle attestation.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import math
import random
import re
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from websockets.asyncio.client import connect

from parlay_bot.perpetuals.polymarket_oracle import OracleReference

_LOG = logging.getLogger(__name__)
WS = "wss://ws-live-v2.polymarket.com/ws"
CHANNEL = "price.crypto.twap"
ASSETS = ("BTC", "ETH", "SOL", "XRP")
SYMBOLS = {asset.lower()+"usd": asset for asset in ASSETS}
_REQUEST_ASSETS = {f"rival-twap-{asset.lower()}": asset for asset in ASSETS}
_USERNAME = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
MAX_AGE = timedelta(seconds=8)
MAX_SAMPLE_AGE = timedelta(minutes=3)
# These rejections require a configuration or access change. Repeating
# the same request indefinitely can mask a feed outage behind a valid login.
_ACCESS_ERRORS = {
    "chainlink_key_required": "Check CHAINLINK_API_KEY (Data Streams Username)",
    "provider_required": "Check the deployed Chainlink subscription filter",
    "chainlink_not_entitled": "Verify Chainlink feed access for this Data Streams Username",
}
_ACCESS_STATUS = {
    4010: "chainlink_key_required",
    4011: "provider_required",
    4012: "chainlink_not_entitled",
}
# Boundary-tick strike fallback (2026-12-15, faults #1/#2 of the full
# audit): Gamma's price-to-beat is definitionally the Chainlink
# TWAP-60s at the window boundary, and it measured exactly equal to
# this stream's tick nearest the boundary (p90 |err| 0.64 bp on
# healthy BTC/ETH 5m windows, max 2.95 bp on the failed-read
# population — FIX-REPORT.md in the audit folder). Windows open on
# 300-second boundaries for every supported horizon (15m and 60m
# opens are 300-multiples too), so the accept path snapshots the
# accepted tick nearest each 300s boundary per asset, and a read
# whose notice never completes may take its strike from that tick —
# but only within the fail-closed offset bound below: a tick farther
# than this from the boundary is not the boundary value, and the
# read stays missing_features instead of inventing a strike.
BOUNDARY_INTERVAL_SECONDS = 300
BOUNDARY_TICK_MAX_OFFSET_SECONDS = 10
# Snapshots are a settled fact about a window open, not stream state:
# they survive reconnects (reset() does not clear them) and are
# pruned by age so the map stays bounded.
BOUNDARY_TICK_RETENTION_SECONDS = 2 * 3600


class _TransientAuthUnavailable(Exception):
    """The provider explicitly reported temporary auth infrastructure failure."""


@dataclass(frozen=True)
class TWAPTick:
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
    return datetime.fromtimestamp(value/1000, UTC)


class PolyBoltTWAP:
    """Read-only, bounded verified TWAP snapshots. No account/order actions."""

    def __init__(self, *, api_key: str | None, secret: str | None,
                 passphrase: str | None, chainlink_api_key: str | None = None):
        self._creds = (api_key, secret, passphrase)
        self._chainlink_api_key = (chainlink_api_key or "").strip()
        self.access_error: str | None = None
        self._ticks: dict[str, deque[TWAPTick]] = {
            asset: deque(maxlen=220) for asset in ASSETS
        }
        # Per-asset boundary snapshots: 300s-boundary epoch -> the
        # accepted tick nearest that boundary (see the constants
        # above). Separate from the deques on purpose: the deque
        # cannot be relied on to still hold the boundary tick when a
        # fire's capture budget ends (~240 s into the window).
        self._boundary_ticks: dict[str, dict[int, TWAPTick]] = {
            asset: {} for asset in ASSETS
        }
        self._sequence: int | None = None
        self._authenticated = False
        self._subscribed: set[str] = set()
        self._denied: set[str] = set()
        self._subscription_lost = False
        self._healthy_since: datetime | None = None
        self._last_error = "not connected"
        # Set when Polymarket rejects the credentials. Retrying the same
        # credentials cannot fix that, so the watchdog must not restart the
        # worker; a deploy with new credentials creates a fresh instance.
        self.auth_rejected = False
        self._auth_at: datetime | None = None
        self._first_valid_at: datetime | None = None
        self._valid_observations: int = 0
        self._reconnects: int = 0
        # Optional sink for every accepted tick (the settlement-index
        # recorder). Set by the owner after construction; None means the
        # stream behaves exactly as before, ticks held in memory only.
        # A sink fault must never break the stream, so calls are guarded.
        self.tick_sink = None

    @property
    def configuration_error(self) -> str | None:
        if not all(isinstance(x, str) and x.strip() for x in self._creds):
            return "CLOB API credentials needed"
        if not self._chainlink_api_key:
            return "CHAINLINK_API_KEY needed (Data Streams Username)"
        if not _USERNAME.fullmatch(self._chainlink_api_key):
            return "CHAINLINK_API_KEY must be the Data Streams Username (UUID)"
        return None

    @property
    def configured(self) -> bool:
        return self.configuration_error is None

    @property
    def subscription_lost(self) -> bool:
        """A provider error frame ended the subscription on this
        connection. The socket may still be open, but the venue will
        not send channel frames on it again; only a reconnect (fresh
        auth + subscribe) recovers the stream."""
        return self._subscription_lost

    def reset(self) -> None:
        self._sequence = None
        self._subscribed.clear()
        self._denied.clear()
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
            if asset in self._subscribed and self._ticks[asset]
            and timedelta(0) <= checked-self._ticks[asset][-1].observed_at <= MAX_AGE
        ]
        return {
            "configured": self.configured,
            "connected": self._authenticated and bool(self._subscribed),
            "authenticated": self._authenticated,
            "channel": CHANNEL,
            "assets_fresh": fresh,
            "assets_denied": [asset for asset in ASSETS if asset in self._denied],
            "valid_twap_live": bool(self._authenticated and self._subscribed and fresh),
            "accepted_twap_samples": self._valid_observations,
            "last_valid_twap_at": (
                self._healthy_since.isoformat() if self._healthy_since else None
            ),
            "auth_at": self._auth_at.isoformat() if self._auth_at else None,
            "auth_rejected": self.auth_rejected,
            "reconnects": self._reconnects,
            "last_error": self.access_error or self.configuration_error or self._last_error,
            "access_error": self.access_error,
            "model_approved": False,
        }

    def accept(self, message: object, *, received_at: datetime | None = None) -> int:
        """Apply server frames. A dropped/gapped stream clears old volatility."""
        received = received_at or datetime.now(UTC)
        if received.utcoffset() is None:
            raise ValueError("receipt clock must be aware")
        received = received.astimezone(UTC)
        if not isinstance(message, dict):
            raise TypeError("invalid PolyBolt frame")
        operation = message.get("op")
        rid = message.get("rid")
        requested = _REQUEST_ASSETS.get(rid) if isinstance(rid, str) else None
        if operation == "authed":
            self._authenticated = True
            self._auth_at = received
            self._last_error = None
            return 0
        if operation == "error":
            raw_code = message.get("code")
            status = message.get("status")
            access_code = (
                raw_code if isinstance(raw_code, str) and raw_code in _ACCESS_ERRORS
                else _ACCESS_STATUS.get(status) if type(status) is int else None
            )
            if access_code:
                # A feed refusal leaves the connection and other feeds intact.
                # Unattributed refusals cannot safely be assigned to one asset.
                if (access_code == "chainlink_not_entitled" and requested
                        and self._authenticated):
                    self._denied.add(requested)
                    self._subscribed.discard(requested)
                    self._ticks[requested].clear()
                    _LOG.warning("RivaL PolyBolt chainlink_not_entitled (4012) asset=%s",
                                 requested)
                    if len(self._denied) < len(ASSETS):
                        return 0
                self._subscribed.clear()
                self._subscription_lost = True
                self.access_error = f"{access_code} — {_ACCESS_ERRORS[access_code]}"
                _LOG.warning("RivaL PolyBolt stopped: %s", self.access_error)
                return 0
            code = raw_code if raw_code in (
                "auth_invalid", "auth_required", "auth_unavailable",
                "bad_filter", "bad_channel", "sub_limit", "rate_limited",
            ) else "provider_error"
            self._last_error = code
            self._subscribed.clear()
            self._subscription_lost = True
            if code in ("auth_invalid", "auth_required"):
                # Not authenticated any more: status must not say so.
                self._authenticated = False
                self.auth_rejected = True
            # The venue's own code is the only evidence that names why
            # it ended the subscription; it is an enumerated provider
            # value, not a credential or a payload. Render it bounded
            # and printable-only so an unlisted code survives into the
            # log instead of being flattened to provider_error.
            provider_code = (
                raw_code if isinstance(raw_code, str)
                and 0 < len(raw_code) <= 64
                and raw_code.isprintable()
                and not any(value and value in raw_code
                            for value in (*self._creds, self._chainlink_api_key))
                else None
            )
            _LOG.warning(
                "RivaL PolyBolt provider error code=%s provider_code=%s "
                "(no credentials logged)",
                code, provider_code,
            )
            return 0
        if operation == "subscribed":
            if message.get("channel") == CHANNEL and self._authenticated:
                if message.get("provider", "chainlink") != "chainlink":
                    self._subscribed.clear()
                    self._subscription_lost = True
                    self.access_error = "Unexpected provider for Chainlink TWAP"
                    _LOG.warning("RivaL PolyBolt stopped: %s", self.access_error)
                    return 0
                if not requested or requested in self._denied:
                    return 0
                self._subscribed.add(requested)
                _LOG.info("RivaL PolyBolt Chainlink TWAP subscription accepted for %s",
                          requested)
                self._subscription_lost = False
            return 0
        if message.get("channel") != CHANNEL or not self._authenticated:
            return 0
        seq = message.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise ValueError("missing source sequence")
        if message.get("dropped", 0) or (
            self._sequence is not None and seq != self._sequence + 1
        ):
            # Never continue volatility after an unobserved gap.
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
        if (not isinstance(symbol, str) or symbol not in SYMBOLS
                or payload.get("source") != "chainlink"
                or payload.get("window_seconds", 60) != 60):
            return 0
        asset = SYMBOLS[symbol]
        if asset not in self._subscribed:
            return 0
        batch = payload.get("data") if message.get("snapshot") else [payload]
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
                    or received-stamp > MAX_SAMPLE_AGE
                    or stamp-received > timedelta(seconds=3)
                    or stamp < received-timedelta(minutes=2, seconds=10)
                ):
                    continue
                # Hash the exact source frame fields; not a vendor signature.
                evidence = json.dumps({
                    "channel": CHANNEL, "symbol": symbol, "source": "chainlink",
                    "seq": seq, "timestamp": item["timestamp"],
                    "value": str(raw_price),
                }, sort_keys=True, separators=(",", ":")).encode()
                tick = TWAPTick(
                    asset, stamp, received, price, hashlib.sha256(evidence).hexdigest(),
                )
                stream = self._ticks[asset]
                if stream and stamp <= stream[-1].observed_at:
                    continue
                stream.append(tick)
                self._note_boundary_tick(tick)
                updated += 1
                if self.tick_sink is not None:
                    try:
                        self.tick_sink(tick)
                    except Exception:  # noqa: BLE001 - recorder is downstream
                        _LOG.warning(
                            "RivaL PolyBolt tick sink failed; stream continues",
                            exc_info=True,
                        )
            except (ValueError, TypeError, OverflowError):
                continue
        if updated:
            self._valid_observations += updated
            self._healthy_since = received
            self._last_error = None
            if self._first_valid_at is None:
                self._first_valid_at = received
                _LOG.info(
                    "RivaL PolyBolt first verified Chainlink TWAP samples "
                    "asset=%s count=%d (no keys/prices logged)", asset, updated,
                )
        return updated

    def _note_boundary_tick(self, tick: TWAPTick) -> None:
        """Keep the accepted tick nearest each 300s window boundary.

        Only ticks inside the fail-closed offset bound compete; a
        later tick replaces the snapshot only when it sits closer to
        the boundary. Entries older than the retention window (behind
        the newest boundary this tick competes for) are pruned."""
        ts = tick.observed_at.timestamp()
        boundary = round(ts / BOUNDARY_INTERVAL_SECONDS) \
            * BOUNDARY_INTERVAL_SECONDS
        offset = abs(ts - boundary)
        if offset > BOUNDARY_TICK_MAX_OFFSET_SECONDS:
            return
        snaps = self._boundary_ticks[tick.asset]
        current = snaps.get(boundary)
        if current is None or offset < abs(
                current.observed_at.timestamp() - boundary):
            snaps[boundary] = tick
        cutoff = boundary - BOUNDARY_TICK_RETENTION_SECONDS
        for old in [b for b in snaps if b < cutoff]:
            del snaps[old]

    def boundary_tick(
        self, asset: str, boundary_at: datetime, *,
        max_offset_seconds: float = BOUNDARY_TICK_MAX_OFFSET_SECONDS,
    ) -> TWAPTick | None:
        """The snapshotted stream tick nearest a window's open, or
        None — the fail-closed answer — when no accepted tick landed
        within ``max_offset_seconds`` of the boundary. The tick is
        the stream's own Chainlink TWAP-60s observation, receipt hash
        included; nothing is interpolated or carried across windows."""
        if asset not in ASSETS:
            return None
        if boundary_at.tzinfo is None or boundary_at.utcoffset() is None:
            return None
        tick = self._boundary_ticks.get(asset, {}).get(
            int(boundary_at.timestamp()))
        if tick is None:
            return None
        if abs((tick.observed_at - boundary_at).total_seconds()) \
                > max_offset_seconds:
            return None
        return tick

    def reference(self, notice, *, now: datetime | None = None) -> OracleReference | None:
        """Time-aligned original-price input only when 60s data is substantial."""
        return self._reference_outcome(notice, now=now)[0]

    def reference_diagnostic(
        self, notice, *, now: datetime | None = None,
    ) -> tuple[OracleReference | None, str | None]:
        """``reference()`` plus the specific bar that rejected the read.

        Returns ``(reference, None)`` on success and ``(None, reason)``
        on failure, where reason names the exact condition that failed
        (``stream_not_ready``, ``chainlink_not_entitled``, ``notice_scope``, ``notice_incomplete``,
        ``rules_mismatch``, ``too_few_ticks``, ``tick_stale``,
        ``tick_ahead``, ``quote_misaligned``, ``span_insufficient``,
        ``window_remaining``, ``volatility_invalid``,
        ``clock_unaware``). The bars themselves are unchanged — the
        8-second freshness bar and the 20-second quote-alignment bar
        included — this only makes a bare ``None`` say which bar it
        hit, so a failed read is measured instead of guessed at."""
        return self._reference_outcome(notice, now=now)

    def _reference_outcome(
        self, notice, *, now: datetime | None = None,
    ) -> tuple[OracleReference | None, str | None]:
        current = now or datetime.now(UTC)
        if current.utcoffset() is None:
            return None, "clock_unaware"
        current = current.astimezone(UTC)
        if notice.asset not in ASSETS or notice.horizon not in (5, 15, 60):
            return None, "notice_scope"
        if notice.asset in self._denied:
            return None, "chainlink_not_entitled"
        if not self._authenticated or notice.asset not in self._subscribed:
            return None, "stream_not_ready"
        if not notice.price_to_beat or not notice.resolution_source:
            return None, "notice_incomplete"
        source = notice.resolution_source.lower()
        rules = (notice.rules or "").lower()
        if (
            not ("chainlink" in source or "data.chain.link" in source)
            or "twap" not in rules
            or re.search(r"60[ -]?(?:second|sec|s)", rules) is None
        ):
            return None, "rules_mismatch"
        data = self._ticks[notice.asset]
        if len(data) < 8:
            return None, "too_few_ticks"
        freshest_age = (current-data[-1].observed_at).total_seconds()
        if freshest_age < 0:
            return None, "tick_ahead"
        if freshest_age > MAX_AGE.total_seconds():
            return None, "tick_stale"
        if abs((notice.quote_at-data[-1].observed_at).total_seconds()) > 20:
            return None, "quote_misaligned"
        # Use non-overlapping 10-second steps in the observed source TWAP,
        # rather than pretending 1-second, overlapping TWAP ticks independent.
        sampled: list[TWAPTick] = []
        for tick in data:
            if tick.observed_at > current or tick.observed_at < current-timedelta(seconds=120):
                continue
            if not sampled or (tick.observed_at-sampled[-1].observed_at).total_seconds() >= 10:
                sampled.append(tick)
        if len(sampled) < 7 or sampled[-1].observed_at-sampled[0].observed_at < timedelta(seconds=60):
            return None, "span_insufficient"
        squared = [
            math.log(b.price/a.price)**2
            for a, b in itertools.pairwise(sampled)
        ]
        mean_step = sum(
            (b.observed_at-a.observed_at).total_seconds()
            for a, b in itertools.pairwise(sampled)
        )/len(squared)
        remaining_seconds = (notice.expires-current).total_seconds()
        if not 5 < remaining_seconds <= 3600:
            return None, "window_remaining"
        volatility_pct = 100 * math.sqrt(
            sum(squared)/len(squared) * remaining_seconds/mean_step
        )
        if not math.isfinite(volatility_pct) or not 0 < volatility_pct <= 20:
            return None, "volatility_invalid"
        latest = data[-1]
        return OracleReference(
            asset=notice.asset,
            resolution_source=notice.resolution_source,
            observed_at=latest.observed_at,
            price=latest.price,
            horizon_volatility_pct=volatility_pct,
            source_receipt_sha256=latest.receipt_sha256,
            method="chainlink-twap-60s",
        ), None

    async def run(self) -> None:
        """Single authenticated stream with explicit reauth and bounded backoff."""
        if not self.configured or self.auth_rejected or self.access_error:
            return
        backoff = 1.
        while True:
            self.reset()
            self._reconnects += 1
            _LOG.info(
                "RivaL PolyBolt TWAP connecting attempt=%d "
                "channel=%s credentials_configured=true",
                self._reconnects, CHANNEL,
            )
            try:
                async with connect(
                    WS, max_size=65536, open_timeout=10,
                    ping_interval=None, close_timeout=4,
                ) as socket:
                    key, secret, passphrase = self._creds
                    await socket.send(json.dumps({
                        "op": "auth", "rid": "rival-auth",
                        "chainlink_api_key": self._chainlink_api_key,
                        "auth": {
                            "apiKey": key, "secret": secret,
                            "passphrase": passphrase,
                        },
                    }))
                    auth = json.loads(await asyncio.wait_for(socket.recv(), timeout=8))
                    if not isinstance(auth, dict):
                        self._last_error = "PolyBolt invalid auth response"
                        _LOG.warning("RivaL PolyBolt invalid authentication response")
                        return
                    if auth.get("op") != "authed":
                        code = auth.get("code")
                        if auth.get("op") == "error":
                            self.accept(auth)
                            if self.access_error:
                                return
                        if code == "auth_unavailable":
                            self._last_error = "PolyBolt auth temporarily unavailable"
                            raise _TransientAuthUnavailable
                        self._last_error = (
                            "PolyBolt authentication rejected"
                            if code == "auth_invalid" else
                            "PolyBolt authentication not confirmed"
                        )
                        _LOG.warning(
                            "RivaL PolyBolt authentication not confirmed; "
                            "check CLOB credentials and feed entitlement (code=%s)",
                            code if code in ("auth_invalid", "auth_required")
                            else "unrecognized",
                        )
                        if code in ("auth_invalid", "auth_required"):
                            self.auth_rejected = True
                        return  # Invalid authorization won't fix itself on retry.
                    self.accept(auth)
                    _LOG.info("RivaL PolyBolt CLOB authentication verified")
                    # PolyBolt echoes the request ID on both success and error.
                    # One request per feed lets a partial entitlement work.
                    for rid, asset in _REQUEST_ASSETS.items():
                        await socket.send(json.dumps({
                            "op": "subscribe", "rid": rid, "channel": CHANNEL,
                            "filter": {
                                "symbol": asset.lower()+"usd",
                                "provider": "chainlink",
                                "window_seconds": 60,
                            },
                        }))
                    async for raw in socket:
                        if self.accept(json.loads(raw)):
                            backoff = 1.
                        if self.access_error:
                            return
                        # Auth required/errors are not endlessly retried.
                        if self._last_error in ("auth_invalid", "auth_required"):
                            _LOG.warning("RivaL PolyBolt source rejected subscription")
                            return
                        if self._subscription_lost:
                            # A provider error frame ended the
                            # subscription on an otherwise open socket;
                            # staying on it waits forever for frames
                            # the venue will not send. Leave through
                            # the same bounded-backoff reconnect as a
                            # transport interruption, so the stream
                            # re-authenticates and re-subscribes.
                            self._last_error = (
                                "PolyBolt subscription lost to provider error"
                            )
                            _LOG.warning(
                                "RivaL PolyBolt subscription lost to "
                                "provider error; read-only retry"
                            )
                            break
            except asyncio.CancelledError:
                raise
            except _TransientAuthUnavailable:
                _LOG.warning(
                    "RivaL PolyBolt authentication temporarily unavailable; "
                    "retrying without exposing credentials"
                )
            except Exception:  # noqa: BLE001
                # Do not log request frames/credentials or remote payloads.
                self._last_error = "PolyBolt transport interrupted"
                _LOG.warning("RivaL PolyBolt TWAP disconnected; read-only retry")
            await asyncio.sleep(backoff + random.uniform(0, backoff))
            backoff = min(backoff * 2, 30)
