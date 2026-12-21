"""Bybit V5 linear perpetual live candles from the documented public API.

Bybit kline rows report base-asset volume but no trade count, so trades
are stored as -1 (unknown), never synthesised. Bybit answers HTTP 403
(CloudFront country block) to hosts in restricted locations; the
collector's failure handling pauses the venue instead of retrying it
every cycle. When a geo relay is configured (see geo_relay.py) requests
route through it and the venue collects normally.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx

from parlay_bot.http_heal import SelfHealingTransport, healing_transport
from parlay_bot.perpetuals.geo_relay import GeoRelayPool, GeoRelayTransport
from parlay_bot.perpetuals.hyperliquid import (
    MarketBatch,
    MarketCandle,
    MarketDataError,
)

_ASSET = re.compile(r"^[A-Z][A-Z0-9]{1,14}$")
_INTERVAL = {5: "5", 15: "15", 60: "60", 240: "240"}
_BASE = "https://api.bybit.com"


def _number(value: Any, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise MarketDataError("invalid source numeric value")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise MarketDataError("invalid source numeric value") from exc
    if not math.isfinite(number) or (positive and number <= 0) or (not positive and number < 0):
        raise MarketDataError("invalid source numeric value")
    return number


def _validate(assets: tuple[str, ...], interval: int, bars: int) -> None:
    if (
        not 1 <= len(assets) <= 10 or len(set(assets)) != len(assets)
        or any(_ASSET.fullmatch(x) is None for x in assets)
        or interval not in _INTERVAL or not 1 <= bars <= 48
    ):
        raise ValueError("invalid public futures request")


def _candle(
    contract: str, opened_ms: int, start_ms: int, cutoff_ms: int,
    interval_minutes: int, observed: datetime, o: Any, h: Any,
    low: Any, c: Any, base_volume: Any,
) -> MarketCandle | None:
    duration = interval_minutes * 60_000
    if opened_ms % duration or opened_ms < start_ms or opened_ms > cutoff_ms:
        raise MarketDataError("outside requested candle boundaries")
    if opened_ms == cutoff_ms:
        return None  # Still-forming bar.
    op, high, lo, close = (
        _number(v, positive=True) for v in (o, h, low, c)
    )
    if lo > min(op, close) or high < max(op, close):
        raise MarketDataError("invalid source OHLC")
    return MarketCandle(
        venue="bybit", contract=contract, quote="USDT",
        interval_minutes=interval_minutes,
        opened_at=datetime.fromtimestamp(opened_ms / 1000, UTC),
        closed_at=datetime.fromtimestamp((opened_ms + duration - 1) / 1000, UTC),
        observed_at=observed, open_price=op, high_price=high,
        low_price=lo, close_price=close,
        volume_base=_number(base_volume),
        trades=-1,  # Bybit klines report no trade count; never invent one.
    )


class BybitMarketClient:
    """Official Bybit V5 public linear perpetual instrument + kline endpoints."""

    # Same reasoning as the Binance client: the instruments request is
    # repeated for every five-minute candle otherwise. Fail closed on
    # refresh; never cache an unverified instrument.
    CONTRACT_TTL_SECONDS = 900.0

    def __init__(
        self, client: httpx.AsyncClient | None = None,
        *, relay: GeoRelayPool | None = None,
    ) -> None:
        self._owned = client is None
        if client is not None:
            self._client = client
        elif relay is not None:
            self._client = httpx.AsyncClient(
                transport=SelfHealingTransport(
                    lambda: GeoRelayTransport(relay),
                    owner="perp Bybit relay feed"),
                timeout=15, follow_redirects=False, trust_env=False,
            )
        else:
            self._client = httpx.AsyncClient(
                timeout=15, follow_redirects=False,
                transport=healing_transport("perp Bybit feed"))
        self._verified_contracts: dict[str, float] = {}

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()

    async def _get(self, url: str, params: dict[str, Any]) -> Any:
        try:
            result = await self._client.get(url, params=params, follow_redirects=False)
            result.raise_for_status()
            return result.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MarketDataError("public futures request failed") from exc

    async def _verify_instrument(self, asset: str, symbol: str) -> None:
        saved = self._verified_contracts.get(symbol)
        now = time.monotonic()
        if saved is not None and now - saved < self.CONTRACT_TTL_SECONDS:
            return
        result = await self._get(
            f"{_BASE}/v5/market/instruments-info",
            {"category": "linear", "symbol": symbol},
        )
        payload = result.get("result") if isinstance(result, dict) else None
        rows = payload.get("list") if isinstance(payload, dict) else None
        if (
            not isinstance(result, dict) or result.get("retCode") != 0
            or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], dict)
            or rows[0].get("symbol") != symbol
            or rows[0].get("status") != "Trading"
            or rows[0].get("contractType") != "LinearPerpetual"
            or rows[0].get("baseCoin") != asset
            or rows[0].get("quoteCoin") != "USDT"
            or rows[0].get("settleCoin") != "USDT"
        ):
            raise MarketDataError("Bybit active linear perpetual unavailable")
        self._verified_contracts[symbol] = now

    async def collect(
        self, *, assets: tuple[str, ...] = ("BTC", "ETH", "SOL"),
        interval_minutes: int = 5, bars: int = 48,
    ) -> MarketBatch:
        _validate(assets, interval_minutes, bars)
        started = datetime.now(UTC)
        duration = interval_minutes * 60_000
        cutoff = int(started.timestamp() * 1000) // duration * duration
        earliest = cutoff - bars * duration
        candles: list[MarketCandle] = []
        for asset in assets:
            symbol = f"{asset}USDT"
            await self._verify_instrument(asset, symbol)
            result = await self._get(
                f"{_BASE}/v5/market/kline",
                {"category": "linear", "symbol": symbol,
                 "interval": _INTERVAL[interval_minutes],
                 "start": earliest, "end": cutoff,
                 "limit": bars + 1},
            )
            payload = result.get("result") if isinstance(result, dict) else None
            rows = payload.get("list") if isinstance(payload, dict) else None
            if (
                not isinstance(result, dict) or result.get("retCode") != 0
                or not isinstance(payload, dict)
                or payload.get("symbol") != symbol
                or payload.get("category") != "linear"
                or not isinstance(rows, list) or len(rows) > bars + 1
            ):
                raise MarketDataError("invalid Bybit candle response")
            parsed: list[tuple[int, list]] = []
            for row in rows:
                if not isinstance(row, list) or len(row) < 7:
                    raise MarketDataError("invalid Bybit candle row")
                if isinstance(row[0], bool) or not isinstance(row[0], (str, int)):
                    raise MarketDataError("invalid Bybit candle timestamp")
                try:
                    opened = int(row[0])
                except (TypeError, ValueError) as exc:
                    raise MarketDataError("invalid Bybit candle timestamp") from exc
                parsed.append((opened, row))
            previous = -1
            added = 0
            for opened, row in sorted(parsed, key=lambda x: x[0]):
                if opened <= previous:
                    raise MarketDataError("duplicate Bybit candle")
                previous = opened
                candle = _candle(
                    symbol, opened, earliest, cutoff,
                    interval_minutes, started,
                    row[1], row[2], row[3], row[4], row[5],
                )
                if candle is not None:
                    candles.append(candle)
                    added += 1
            if added == 0:
                raise MarketDataError("Bybit returned no completed candles")
        observed = datetime.now(UTC)
        return MarketBatch((), tuple(replace(c, observed_at=observed) for c in candles), interval_minutes, observed)
