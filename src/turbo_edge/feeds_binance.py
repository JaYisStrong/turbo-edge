"""Binance spot feed parsing and public WebSocket/REST client.

Streams: 5 assets x (@bookTicker + @kline_1m) = 10 streams on
wss://stream.binance.com:9443/stream. REST klines seed ~120 completed 1m
opens/closes (discard still-open candle) so sigma_1m and 3-window 15m streak
history are ready immediately.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

BINANCE_WS_URL = "wss://stream.binance.com:9443/stream"
BINANCE_REST_URL = "https://api.binance.com"
SYMBOLS: dict[str, str] = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
    "DOGE": "DOGEUSDT",
}
SYMBOL_TO_ASSET: dict[str, str] = {symbol: asset for asset, symbol in SYMBOLS.items()}
KLINE_LIMIT = 120
WS_SILENCE_TIMEOUT_SEC = 10.0
log = logging.getLogger(__name__)


def _ssl_context() -> ssl.SSLContext:  # pragma: no cover - env-specific SSL plumbing
    """Prefer certifi CA bundle when available (common macOS python issue)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


@dataclass(frozen=True, slots=True)
class BinanceEvent:
    kind: str  # "spot" | "kline"
    asset: str
    ts_ms: int
    bid: Decimal | None = None
    ask: Decimal | None = None
    open_time_sec: int | None = None
    open_price: Decimal | None = None
    close_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class KlineSeed:
    asset: str
    open_time_sec: int
    open_price: Decimal
    close_price: Decimal
    close_time_ms: int


def stream_names(symbols: dict[str, str] | None = None) -> list[str]:
    table = symbols or SYMBOLS
    names: list[str] = []
    for symbol in table.values():
        lower = symbol.lower()
        names.extend([f"{lower}@bookTicker", f"{lower}@kline_1m"])
    return names


def subscription_message(streams: list[str] | None = None, request_id: int = 1) -> str:
    return json.dumps({"method": "SUBSCRIBE", "params": streams or stream_names(), "id": request_id})


def _unwrap(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


def parse_binance_message(raw: str | bytes | dict[str, Any], recv_ts_ms: int) -> BinanceEvent | None:
    """Parse one Binance combined/raw WS frame; non-market frames return None."""
    if isinstance(raw, (str, bytes)):
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
    else:
        payload = raw
    data = _unwrap(payload)
    if data is None:
        return None
    symbol = data.get("s")
    asset = SYMBOL_TO_ASSET.get(str(symbol).upper()) if symbol else None
    if asset is None:
        return None
    event_type = data.get("e")
    ts_ms = int(data.get("E") or recv_ts_ms)
    if event_type == "kline":
        kline = data.get("k")
        if not isinstance(kline, dict):
            return None
        if kline.get("i") not in (None, "1m") or kline.get("x") is not True:
            return None
        try:
            open_time_ms = int(kline["t"])
            open_price = Decimal(str(kline["o"]))
            close_price = Decimal(str(kline["c"]))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return None
        return BinanceEvent(
            kind="kline",
            asset=asset,
            ts_ms=ts_ms,
            open_time_sec=open_time_ms // 1000,
            open_price=open_price,
            close_price=close_price,
        )

    # bookTicker payloads carry no "e" field on the spot stream; accept b/a presence.
    if "b" in data and "a" in data:
        try:
            bid, ask = Decimal(str(data["b"])), Decimal(str(data["a"]))
        except (TypeError, ValueError, ArithmeticError):
            return None
        if bid <= 0 or ask < bid:
            return None
        return BinanceEvent(kind="spot", asset=asset, ts_ms=ts_ms, bid=bid, ask=ask)
    return None


def parse_klines_rest(payload: Any, asset: str, now_ms: int) -> list[KlineSeed]:
    """Parse /api/v3/klines rows and keep only candles already closed at now_ms."""
    if not isinstance(payload, list):
        return []
    seeds: list[KlineSeed] = []
    for row in payload:
        if not isinstance(row, list) or len(row) < 7:
            continue
        try:
            open_time_ms = int(row[0])
            open_price = Decimal(str(row[1]))
            close_price = Decimal(str(row[4]))
            close_time_ms = int(row[6])
        except (TypeError, ValueError, ArithmeticError):
            continue
        if close_time_ms > now_ms:
            continue
        seeds.append(
            KlineSeed(
                asset=asset,
                open_time_sec=open_time_ms // 1000,
                open_price=open_price,
                close_price=close_price,
                close_time_ms=close_time_ms,
            )
        )
    return seeds[-KLINE_LIMIT:]


def klines_url(asset: str, base_url: str = BINANCE_REST_URL) -> str:
    symbol = SYMBOLS[asset]
    return f"{base_url.rstrip('/')}/api/v3/klines?symbol={symbol}&interval=1m&limit={KLINE_LIMIT}"


class BinanceFeed:
    """Async public Binance feed. Reconnects with bounded backoff; no credentials."""

    def __init__(
        self,
        on_spot: Callable[[str, int, Decimal, Decimal], None],
        on_kline: Callable[[str, int, int, Decimal, Decimal], None],
        *,
        ws_url: str = BINANCE_WS_URL,
        rest_url: str = BINANCE_REST_URL,
        on_connect: Callable[[int], None] | None = None,
    ) -> None:
        self.on_spot = on_spot
        self.on_kline = on_kline
        self.on_connect = on_connect
        self.ws_url = ws_url
        self.rest_url = rest_url

    async def seed(self, engine: Any, now_ms: int) -> int:  # pragma: no cover - network boundary
        import httpx

        count = 0
        async with httpx.AsyncClient(timeout=10.0) as client:
            for asset in SYMBOLS:
                try:
                    response = await client.get(klines_url(asset, self.rest_url))
                    response.raise_for_status()
                    entries = [
                        (seed.open_time_sec, seed.open_price, seed.close_price)
                        for seed in parse_klines_rest(response.json(), asset, now_ms)
                    ]
                    engine.seed_klines(asset, entries)
                    count += len(entries)
                except Exception as exc:  # noqa: BLE001 - one asset failure must not break others
                    engine.db.add_event(
                        "binance_rest_error",
                        {"asset": asset, "error": str(exc)},
                        now_ms,
                    )
        return count

    async def run(self) -> None:  # pragma: no cover - network boundary
        import websockets

        backoff = 1.0
        while True:
            try:
                async with websockets.connect(
                    self.ws_url,
                    open_timeout=10,
                    close_timeout=5,
                    ssl=_ssl_context(),
                ) as ws:
                    await ws.send(subscription_message())
                    if self.on_connect is not None:
                        self.on_connect(int(time.time() * 1000))
                    backoff = 1.0
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=WS_SILENCE_TIMEOUT_SEC)
                        now_ms = int(time.time() * 1000)
                        event = parse_binance_message(raw, now_ms)
                        if event is None:
                            continue
                        if event.kind == "spot":
                            self.on_spot(event.asset, event.ts_ms, event.bid, event.ask)
                        elif event.kind == "kline" and event.open_time_sec is not None:
                            self.on_kline(
                                event.asset,
                                event.ts_ms,
                                event.open_time_sec,
                                event.open_price,
                                event.close_price,
                            )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("binance ws disconnected (%s); retrying in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 2.0)
