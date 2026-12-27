"""Pure execution helpers used by the engine and contract tests."""

from __future__ import annotations

from decimal import Decimal

from turbo_edge.domain import FillExecution, Order, Role, Side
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


def retrace_fraction(side: Side, s0: Decimal, extreme: Decimal, mid: Decimal) -> Decimal:
    """Phase A retrace fraction from the impulse extreme back toward S0."""
    if side is Side.UP:
        impulse = extreme - s0
        if impulse <= 0:
            return Decimal("0")
        return (extreme - mid) / impulse
    impulse = s0 - extreme
    if impulse <= 0:
        return Decimal("0")
    return (mid - extreme) / impulse


RETRACE_LIMIT = Decimal("0.45")


def is_retraced(side: Side, s0: Decimal, extreme: Decimal, mid: Decimal) -> bool:
    """True when Phase A retrace from impulse extreme exceeds 45%."""
    if side is Side.UP:
        impulse = extreme - s0
        if impulse <= 0:
            return False
        return (extreme - mid) / impulse > RETRACE_LIMIT
    impulse = s0 - extreme
    if impulse <= 0:
        return False
    return (mid - extreme) / impulse > RETRACE_LIMIT
