"""Pure execution helpers used by the engine and contract tests."""

from __future__ import annotations

from decimal import Decimal

from turbo_edge.domain import FillExecution, Order, Role
from turbo_edge.money import principal_usdc, taker_fee_usdc, vwap
from turbo_edge.orderbook import OrderBook

MIN_SHARES = 5


def taker_execution(
    book: OrderBook, limit_price: Decimal, shares: int, asset: str
) -> FillExecution | None:
    levels = book.walk_asks(limit_price, shares)
    if levels is None:
        return None
    principal = sum(principal_usdc(size, price) for price, size in levels)
    fee = sum(taker_fee_usdc(size, price, asset) for price, size in levels)
    return FillExecution(
        vwap_price=vwap(levels),
        principal_usdc=int(principal),
        fee_usdc=int(fee),
        levels=levels,
        role=Role.TAKER,
    )


def maker_execution(order: Order) -> FillExecution:
    return FillExecution(
        vwap_price=order.limit_price,
        principal_usdc=principal_usdc(order.requested_shares, order.limit_price),
        fee_usdc=0,
        levels=[(order.limit_price, order.requested_shares)],
        role=Role.MAKER,
    )
