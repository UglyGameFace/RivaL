"""Binance USD-M perpetual live candles from the documented public API.

Binance kline rows report base-asset volume and a real trade count; both
are stored as reported (no fake counts). Binance was excluded from the
live candle store by a standing design decision, reversed by the owner on
2026-11-30. Hosts in restricted locations receive HTTP 451 from this API;
the collector's failure handling pauses the venue instead of retrying it
every cycle, and the Binance Vision archive recovery keeps the stored
history advancing meanwhile. When a geo relay is configured (see
geo_relay.py) requests route through it and the venue collects normally;
the venue pause is in-memory only, so a restart with a working relay
resumes collection on the first cycle and no new pause is recorded.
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
_INTERVAL = {5: "5m", 15: "15m", 60: "1h", 240: "4h"}
_BASE = "https://fapi.binance.com"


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
    low: Any, c: Any, base_volume: Any, trades: Any,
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
    if isinstance(trades, bool) or not isinstance(trades, int) or trades < 0:
        raise MarketDataError("invalid source trade count")
    return MarketCandle(
        venue="binance", contract=contract, quote="USDT",
        interval_minutes=interval_minutes,
        opened_at=datetime.fromtimestamp(opened_ms / 1000, UTC),
        closed_at=datetime.fromtimestamp((opened_ms + duration - 1) / 1000, UTC),
        observed_at=observed, open_price=op, high_price=high,
        low_price=lo, close_price=close,
        volume_base=_number(base_volume),
        trades=trades,  # Reported by the venue; never synthesised.
    )


class BinanceMarketClient:
    """Official Binance USD-M Futures public instrument + kline endpoints."""

    # The exchangeInfo request is repeated for every five-minute candle
    # otherwise and can consume much of the collector's 12-second provider
    # budget. Fail closed on refresh; never cache an unverified instrument.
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
                    owner="perp Binance relay feed"),
                timeout=15, follow_redirects=False, trust_env=False,
            )
        else:
            self._client = httpx.AsyncClient(
                timeout=15, follow_redirects=False,
                transport=healing_transport("perp Binance feed"))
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
            f"{_BASE}/fapi/v1/exchangeInfo", {"symbol": symbol},
        )
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("symbols"), list)
            or not any(
                isinstance(x, dict) and x.get("symbol") == symbol
                and x.get("status") == "TRADING"
                and x.get("contractType") == "PERPETUAL"
                and x.get("baseAsset") == asset and x.get("quoteAsset") == "USDT"
                for x in result["symbols"]
            )
        ):
            raise MarketDataError("Binance active perpetual instrument unavailable")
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
                f"{_BASE}/fapi/v1/klines",
                {"symbol": symbol, "interval": _INTERVAL[interval_minutes],
                 "startTime": earliest, "endTime": cutoff - 1,
                 "limit": bars + 1},
            )
            if not isinstance(result, list) or len(result) > bars + 1:
                raise MarketDataError("invalid Binance candle response")
            previous = -1
            added = 0
            for row in sorted(result, key=lambda x: x[0] if isinstance(x, list) and x else -1):
                if not isinstance(row, list) or len(row) < 9:
                    raise MarketDataError("invalid Binance candle row")
                if isinstance(row[0], bool) or not isinstance(row[0], int):
                    raise MarketDataError("invalid Binance candle timestamp")
                if row[0] <= previous:
                    raise MarketDataError("duplicate Binance candle")
                previous = row[0]
                candle = _candle(
                    symbol, row[0], earliest, cutoff,
                    interval_minutes, started,
                    row[1], row[2], row[3], row[4], row[5], row[8],
                )
                if candle is not None:
                    candles.append(candle)
                    added += 1
            if added == 0:
                raise MarketDataError("Binance returned no completed candles")
        observed = datetime.now(UTC)
        return MarketBatch((), tuple(replace(c, observed_at=observed) for c in candles), interval_minutes, observed)
