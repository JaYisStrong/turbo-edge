"""Pure settlement/resolution helpers."""

from __future__ import annotations

from decimal import Decimal

from turbo_edge.domain import Order, Settlement, Side, Window


def resolve_outcome(open_strike: Decimal, close_price: Decimal) -> Side:
    # Tie resolves to Up per SPEC.
    return Side.UP if close_price >= open_strike else Side.DOWN


def settlement_for_order(
    order: Order,
    window: Window,
    close_price: Decimal,
    *,
    outcome: Side,
    source: str,
    lag_sec: int | None = None,
) -> Settlement:
    won = order.side is outcome
    if won and lag_sec is None:
        raise ValueError("winning settlement requires lag_sec")
    closed_ts = window.t_end_ms
    payout = order.shares * 1_000_000 if won else 0
    unlock_at = closed_ts + lag_sec * 1000 if won else None
    redeemed_ts = None if won else closed_ts
    pnl_net = payout - order.principal_usdc - order.fee_usdc
    return Settlement(
        order_id=order.order_id,
        window_id=window.window_id,
        asset=order.asset,
        stage=order.stage,
        strategy=order.strategy,
        side=order.side,
        shares=order.shares,
        cost_basis_usdc=order.principal_usdc,
        fee_usdc=order.fee_usdc,
        payout_usdc=payout,
        pnl_net_usdc=pnl_net,
        won=won,
        closed_ts=closed_ts,
        unlock_at=unlock_at,
        redeemed_ts=redeemed_ts,
        settlement_lag_sec=lag_sec if won else None,
        open_strike=window.open_strike,
        close_price=close_price,
        resolution_source=source,
        resolution_status="provisional",
    )


def gamma_verdict(local: Side, gamma: Side) -> bool:
    return local is gamma
