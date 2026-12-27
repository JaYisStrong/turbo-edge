"""In-memory price-level order book for one outcome token."""

from __future__ import annotations

from decimal import Decimal

from turbo_edge.domain import Side


class OrderBook:
    """Mutable bids/asks keyed by Decimal price with integer share sizes."""

    __slots__ = ("bids", "asks")

    def __init__(self) -> None:
        self.bids: dict[Decimal, int] = {}
        self.asks: dict[Decimal, int] = {}

    def clear(self) -> None:
        self.bids.clear()
        self.asks.clear()

    def set_snapshot(
        self, bids: dict[Decimal, int] | list[tuple[Decimal, int]],
        asks: dict[Decimal, int] | list[tuple[Decimal, int]],
    ) -> None:
        self.bids = self._normalize(bids)
        self.asks = self._normalize(asks)

    @staticmethod
    def _normalize(levels: dict[Decimal, int] | list[tuple[Decimal, int]]) -> dict[Decimal, int]:
        items = levels.items() if isinstance(levels, dict) else levels
        result: dict[Decimal, int] = {}
        for price, size in items:
            if size > 0 and price > 0:
                result[Decimal(price)] = int(size)
        return result

    def set_level(self, book_side: str, price: Decimal, size: int) -> None:
        """Apply an incremental level update; size 0 removes the level."""
        levels = self.bids if book_side == "bid" else self.asks
        if size <= 0:
            levels.pop(price, None)
        else:
            levels[price] = int(size)

    def best_bid(self) -> Decimal | None:
        return max(self.bids) if self.bids else None

    def best_ask(self) -> Decimal | None:
        return min(self.asks) if self.asks else None

    def best_bid_size(self) -> int:
        bid = self.best_bid()
        return 0 if bid is None else self.bids[bid]

    def best_ask_size(self) -> int:
        ask = self.best_ask()
        return 0 if ask is None else self.asks[ask]

    def mid(self) -> Decimal | None:
        bid, ask = self.best_bid(), self.best_ask()
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    def spread(self) -> Decimal | None:
        bid, ask = self.best_bid(), self.best_ask()
        if bid is None or ask is None:
            return None
        return ask - bid

    def is_two_sided(self) -> bool:
        return self.best_bid() is not None and self.best_ask() is not None

    def queue_ahead(self, limit_price: Decimal) -> int:
        """Shares already resting at or above our maker buy limit."""
        return sum(size for price, size in self.bids.items() if price >= limit_price and size > 0)

    def walk_asks(self, limit_price: Decimal, shares: int) -> list[tuple[Decimal, int]] | None:
        """All-or-nothing sweep of ask levels at or below limit_price."""
        if shares <= 0:
            return None
        remaining = shares
        fills: list[tuple[Decimal, int]] = []
        for price in sorted(self.asks):
            if price > limit_price:
                break
            size = self.asks[price]
            if size <= 0:
                continue
            take = min(remaining, size)
            fills.append((price, take))
            remaining -= take
            if remaining == 0:
                return fills
        return None

    def depth_at_or_below(self, limit_price: Decimal) -> int:
        return sum(size for price, size in self.asks.items() if price <= limit_price and size > 0)


def favored_side(up_book: OrderBook, down_book: OrderBook) -> tuple[Side, Decimal] | None:
    """The favored side is the one whose best ask is strictly higher; a tie is no signal."""
    up_ask, down_ask = up_book.best_ask(), down_book.best_ask()
    if up_ask is None or down_ask is None or up_ask == down_ask:
        return None
    if up_ask > down_ask:
        return Side.UP, up_ask
    return Side.DOWN, down_ask
