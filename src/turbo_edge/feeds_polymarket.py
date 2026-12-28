"""Polymarket CLOB public market feed parsing, token registry, and async client."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from turbo_edge.domain import Side, Window

CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
CLOB_REST_URL = "https://clob.polymarket.com"
PING_INTERVAL_SEC = 10.0
SILENCE_TIMEOUT_SEC = 15.0
BOOK_STALE_SEC = 5.0
log = logging.getLogger(__name__)


def _ssl_context() -> ssl.SSLContext:  # pragma: no cover - env-specific SSL plumbing
    """Prefer certifi CA bundle when available (common macOS python issue)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


@dataclass(frozen=True, slots=True)
class TokenRef:
    asset: str
    side: Side
    window_id: str


@dataclass(frozen=True, slots=True)
class PmEvent:
    kind: str
    token_id: str | None = None
    book_side: str | None = None  # "bid" | "ask" for price_change, or trade side
    price: Decimal | None = None
    size: int = 0
    bids: tuple[tuple[Decimal, int], ...] = ()
    asks: tuple[tuple[Decimal, int], ...] = ()
    tick_size: Decimal | None = None


class TokenRegistry:
    """Maps CLOB token IDs to (asset, Up/Down, window) without positional assumptions."""

    def __init__(self) -> None:
        self._refs: dict[str, TokenRef] = {}
        self._tick_sizes: dict[str, Decimal] = {}

    def register(self, window: Window) -> list[str]:
        added: list[str] = []
        for token_id, side in (
            (window.up_token_id, Side.UP),
            (window.down_token_id, Side.DOWN),
        ):
            if token_id:
                self._refs[token_id] = TokenRef(window.asset, side, window.window_id)
                added.append(token_id)
        return added

    def resolve(self, token_id: str | None) -> TokenRef | None:
        if token_id is None:
            return None
        return self._refs.get(token_id)

    def set_tick_size(self, token_id: str, tick_size: Decimal) -> None:
        if tick_size > 0:
            self._tick_sizes[token_id] = tick_size

    def active_tick_size(self, token_id: str) -> Decimal:
        return self._tick_sizes.get(token_id, Decimal("0.01"))

    def tokens(self) -> list[str]:
        return sorted(self._refs)

    def prune(self, keep_window_ids: set[str]) -> None:
        """Drop expired/currently unrelated window token mappings."""
        for token_id, ref in list(self._refs.items()):
            if ref.window_id not in keep_window_ids:
                del self._refs[token_id]

    def __len__(self) -> int:
        return len(self._refs)


def build_subscription(token_ids: list[str]) -> str:
    return json.dumps(
        {"assets_ids": list(token_ids), "type": "market", "initial_dump": True}
    )


def parse_levels(value: Any) -> tuple[tuple[Decimal, int], ...]:
    if not isinstance(value, list):
        return ()
    levels: list[tuple[Decimal, int]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            price = Decimal(str(item["price"]))
            size_dec = Decimal(str(item.get("size", "0")))
        except (KeyError, InvalidOperation, ValueError, TypeError):
            continue
        if price <= 0 or size_dec < 0:
            continue
        size = int(size_dec)
        if size > 0:
            levels.append((price, size))
    return tuple(levels)


def _parse_one(event: dict[str, Any]) -> list[PmEvent]:
    event_type = event.get("event_type") or event.get("type")
    if event_type == "book":
        token_id = event.get("asset_id") or event.get("token_id")
        if not isinstance(token_id, str) or not token_id:
            return []
        return [
            PmEvent(
                kind="book",
                token_id=token_id,
                bids=parse_levels(event.get("bids") or event.get("b")),
                asks=parse_levels(event.get("asks") or event.get("a")),
            )
        ]
    if event_type == "price_change":
        top_token = event.get("asset_id") or event.get("token_id")
        changes = event.get("price_changes")
        if changes is None:
            changes = event.get("changes")
        if not isinstance(changes, list):
            return []
        parsed: list[PmEvent] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            token_id = change.get("asset_id") or change.get("token_id") or top_token
            if not isinstance(token_id, str) or not token_id:
                continue
            try:
                price = Decimal(str(change["price"]))
                size_dec = Decimal(str(change["size"]))
            except (KeyError, InvalidOperation, ValueError, TypeError):
                continue
            if price <= 0 or size_dec < 0:
                continue
            raw_side = str(change.get("side") or "").upper()
            book_side = "bid" if raw_side == "BUY" else "ask" if raw_side == "SELL" else None
            if book_side is None:
                continue
            parsed.append(
                PmEvent(
                    kind="price_change",
                    token_id=token_id,
                    book_side=book_side,
                    price=price,
                    size=int(size_dec),
                )
            )
        return parsed
    if event_type == "last_trade_price":
        token_id = event.get("asset_id") or event.get("token_id")
        if not isinstance(token_id, str) or not token_id:
            return []
        try:
            price = Decimal(str(event["price"]))
            size = int(Decimal(str(event.get("size", "0"))))
        except (KeyError, InvalidOperation, ValueError, TypeError):
            return []
        if price <= 0:
            return []
        side = str(event.get("side")) if event.get("side") is not None else None
        return [
            PmEvent(
                kind="last_trade_price",
                token_id=token_id,
                book_side=side,
                price=price,
                size=max(0, size),
            )
        ]
    if event_type == "tick_size_change":
        token_id = event.get("asset_id") or event.get("token_id")
        if not isinstance(token_id, str) or not token_id:
            return []
        try:
            tick_size = Decimal(str(event.get("new_tick_size") or event.get("tick_size")))
        except (InvalidOperation, ValueError, TypeError):
            return []
        if tick_size <= 0:
            return []
        return [PmEvent(kind="tick_size_change", token_id=token_id, tick_size=tick_size)]
    return []


def parse_polymarket_message(raw: str | bytes, recv_ts_ms: int | None = None) -> list[PmEvent]:
    """Parse raw CLOB WS text. Intercept literal PONG before JSON; unknown frames are ignored."""
    _ = recv_ts_ms
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return []
    else:
        text = raw
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.upper() == "PONG":
        return [PmEvent(kind="pong")]
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    items = payload if isinstance(payload, list) else [payload]
    events: list[PmEvent] = []
    for item in items:
        if isinstance(item, dict):
            events.extend(_parse_one(item))
    return events


def book_url(token_id: str, base_url: str = CLOB_REST_URL) -> str:
    return f"{base_url.rstrip('/')}/book?token_id={token_id}"


def is_feed_silent(
    last_data_monotonic: float, now_monotonic: float, threshold: float = SILENCE_TIMEOUT_SEC
) -> bool:
    """Silence watchdog: reconnect when zero data frames arrived for > threshold seconds."""
    return (now_monotonic - last_data_monotonic) > threshold


class PolymarketFeed:
    """Public CLOB market WebSocket: dynamic token list, PING/PONG, 15s silence watchdog."""

    def __init__(
        self,
        token_provider: Callable[[], list[str]],
        on_book: Callable,
        on_price_change: Callable,
        on_trade: Callable,
        on_connect: Callable,
        on_disconnect: Callable,
        on_tick_size_change: Callable | None = None,
        on_invalid_book: Callable | None = None,
        *,
        ws_url: str = CLOB_WS_URL,
        rest_url: str = CLOB_REST_URL,
    ) -> None:
        self.token_provider = token_provider
        self.on_book = on_book
        self.on_price_change = on_price_change
        self.on_trade = on_trade
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self.on_tick_size_change = on_tick_size_change
        self.on_invalid_book = on_invalid_book
        self.ws_url = ws_url
        self.rest_url = rest_url

    def _dispatch(
        self,
        event: PmEvent,
        ref: TokenRef,
        ts_ms: int,
        registry: TokenRegistry,
    ) -> bool:
        if event.kind == "book":
            self.on_book(ref.asset, ref.side, ts_ms, list(event.bids), list(event.asks))
            return True
        if event.kind == "price_change" and event.book_side and event.price is not None:
            self.on_price_change(
                ref.asset, ref.side, ts_ms, event.book_side, event.price, event.size
            )
            return True
        if event.kind == "last_trade_price" and event.price is not None:
            self.on_trade(ref.asset, ref.side, ts_ms, event.price, event.size)
            return True
        if event.kind == "tick_size_change":
            if event.tick_size is not None and ref is not None:
                if event.token_id:
                    registry.set_tick_size(event.token_id, event.tick_size)
                if self.on_tick_size_change is not None:
                    self.on_tick_size_change(
                        ref.asset,
                        ref.side,
                        event.tick_size,
                        ts_ms,
                    )
            return True
        return False

    async def _seed_books(self, ws: Any, registry: TokenRegistry, ts_ms: int) -> None:  # pragma: no cover
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            for token_id in self.token_provider():
                ref = registry.resolve(token_id)
                if ref is None:
                    continue
                try:
                    response = await client.get(book_url(token_id, self.rest_url))
                    response.raise_for_status()
                    payload = response.json()
                    if isinstance(payload, dict):
                        payload = {"event_type": "book", "asset_id": token_id, **payload}
                        got_book = False
                        for event in parse_polymarket_message(json.dumps(payload)):
                            if event.kind == "book":
                                got_book = True
                                self._dispatch(event, ref, ts_ms, registry)
                        if not got_book:
                            raise ValueError("REST book response has no valid book snapshot")
                except Exception as exc:
                    if self.on_invalid_book is not None:
                        self.on_invalid_book(
                            ref.asset,
                            ts_ms,
                            token_id,
                            str(exc),
                        )

    async def run(self, registry: TokenRegistry) -> None:  # pragma: no cover - network boundary
        import websockets

        backoff = 1.0
        while True:
            token_ids = self.token_provider()
            if not token_ids:
                await asyncio.sleep(1.0)
                continue
            ping_task: asyncio.Task[None] | None = None
            subscription_task: asyncio.Task[None] | None = None
            watchdog_task: asyncio.Task[None] | None = None
            try:
                async with websockets.connect(
                    self.ws_url,
                    open_timeout=10,
                    close_timeout=5,
                    ssl=_ssl_context(),
                ) as ws:
                    await ws.send(build_subscription(token_ids))
                    connected_ms = int(time.time() * 1000)
                    self.on_connect(connected_ms)
                    await self._seed_books(ws, registry, connected_ms)

                    async def _ping() -> None:
                        while True:
                            await asyncio.sleep(PING_INTERVAL_SEC)
                            await ws.send("PING")

                    ping_task = asyncio.create_task(_ping())
                    subscribed_ids = set(token_ids)

                    async def _subscription_updates() -> None:
                        nonlocal subscribed_ids
                        while True:
                            await asyncio.sleep(1.0)
                            current_ids = set(self.token_provider())
                            if current_ids and current_ids != subscribed_ids:
                                await ws.send(build_subscription(sorted(current_ids)))
                                subscribed_ids = current_ids

                    subscription_task = asyncio.create_task(_subscription_updates())
                    last_data = [time.monotonic()]

                    async def _watchdog(last_data: list[float] = last_data) -> None:
                        while True:
                            await asyncio.sleep(1.0)
                            if is_feed_silent(
                                last_data[0],
                                time.monotonic(),
                                threshold=SILENCE_TIMEOUT_SEC,
                            ):
                                await ws.close()
                                return

                    watchdog_task = asyncio.create_task(_watchdog())
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=SILENCE_TIMEOUT_SEC)
                        now_mono = time.monotonic()
                        if is_feed_silent(last_data[0], now_mono):
                            break
                        events = parse_polymarket_message(raw)
                        if not events or events[0].kind == "pong":
                            continue
                        ts_ms = int(time.time() * 1000)
                        got_data = False
                        for event in events:
                            ref = registry.resolve(event.token_id)
                            if ref is not None and self._dispatch(event, ref, ts_ms, registry):
                                got_data = True
                        if got_data:
                            last_data[0] = now_mono
                    backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("polymarket ws disconnected (%s); retrying in %.1fs", exc, backoff)
                self.on_disconnect(int(time.time() * 1000))
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 2.0)
            finally:
                if ping_task is not None:
                    ping_task.cancel()
                if subscription_task is not None:
                    subscription_task.cancel()
                if watchdog_task is not None:
                    watchdog_task.cancel()
