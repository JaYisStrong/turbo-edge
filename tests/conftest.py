import json
from decimal import Decimal
from pathlib import Path

import pytest

from turbo_edge.db import Database, init_db
from turbo_edge.domain import Side, Window
from turbo_edge.money import ASSETS, format_usdc, usd_to_micro

T0 = 1_700_000_100  # aligned to 900s
T0_MS = T0 * 1000
BASE_PRICES = {
    "BTC": Decimal("90000"),
    "ETH": Decimal("3000"),
    "SOL": Decimal("150"),
    "XRP": Decimal("2.2"),
    "DOGE": Decimal("0.2"),
}


@pytest.fixture
def database(tmp_path: Path):
    db = init_db(tmp_path / "test.db", starting_equity_usdc=40_000_000, now_ms=T0_MS)
    try:
        yield db
    finally:
        db.close()


def make_window(
    asset: str = "BTC",
    t_start: int = T0,
    *,
    open_strike: Decimal | None = Decimal("100"),
    window_id: str | None = None,
    slug: str | None = None,
) -> Window:
    slug_value = slug or f"{asset.lower()}-updown-15m-{t_start}"
    w_id = window_id or slug_value
    return Window(
        window_id=w_id,
        asset=asset,
        t_start=t_start,
        t_end=t_start + 900,
        slug=slug_value,
        up_token_id=f"up-{asset}-{t_start}",
        down_token_id=f"down-{asset}-{t_start}",
        open_strike=open_strike,
        created_ts=t_start * 1000,
        updated_ts=t_start * 1000,
    )


def seed_close_history(engine, asset: str = "BTC", t_start: int = T0) -> None:
    """Seed 120 continuous one-minute klines ending at ``base`` with stable sigma.

    The last three completed 15m candles are all UP with moderate cumulative z, which
    makes this helper suitable for both fair-value and streak-fade entry tests.
    """
    base = BASE_PRICES.get(asset, Decimal("100"))
    drift = Decimal("0.00008")
    wiggle = Decimal("0.0008")
    price = Decimal(1)
    raw = []
    for index in range(120):
        open_time = t_start - 60 * (120 - index)
        open_price = price
        ret = drift + (wiggle if index % 2 == 0 else -wiggle)
        close_price = open_price * (Decimal(1) + ret)
        raw.append((open_time, open_price, close_price))
        price = close_price
    scale = base / price
    engine.seed_klines(
        asset,
        [(open_time, open_price * scale, close_price * scale) for open_time, open_price, close_price in raw],
    )


def book(asks: dict[str, int], bids: dict[str, int] | None = None):
    bid_map = {Decimal(k): v for k, v in (bids or {}).items()}
    ask_map = {Decimal(k): v for k, v in asks.items()}
    return bid_map, ask_map


def snapshot_rows(db: Database, limit: int = 100) -> dict[str, list[dict]]:
    orders = [
        {
            "order_id": o.order_id,
            "window_id": o.window_id,
            "asset": o.asset,
            "stage": o.stage.value,
            "strategy": o.strategy.value,
            "side": o.side.value,
            "intent_role": o.intent_role.value,
            "role": o.role.value if o.role else None,
            "limit_price": str(o.limit_price),
            "fill_price": str(o.fill_price) if o.fill_price is not None else None,
            "shares": o.shares,
            "principal_usdc": o.principal_usdc,
            "fee_usdc": o.fee_usdc,
            "order_cost_usdc": o.order_cost_usdc,
            "status": o.status.value,
            "reject_reason": o.reject_reason,
            "cancel_reason": o.cancel_reason,
            "signal_ts": o.signal_ts,
            "arrival_ts": o.arrival_ts,
            "fill_ts": o.fill_ts,
            "terminal_ts": o.terminal_ts,
        }
        for o in db.list_orders(limit)
    ]
    settlements = [
        {
            "order_id": s.order_id,
            "window_id": s.window_id,
            "asset": s.asset,
            "stage": s.stage.value,
            "strategy": s.strategy.value,
            "side": s.side.value,
            "shares": s.shares,
            "cost_basis_usdc": s.cost_basis_usdc,
            "fee_usdc": s.fee_usdc,
            "payout_usdc": s.payout_usdc,
            "pnl_net_usdc": s.pnl_net_usdc,
            "won": s.won,
            "closed_ts": s.closed_ts,
            "unlock_at": s.unlock_at,
            "redeemed_ts": s.redeemed_ts,
            "settlement_lag_sec": s.settlement_lag_sec,
            "resolution_status": s.resolution_status,
        }
        for s in db.list_settlements(limit)
    ]
    return {"orders": orders, "settlements": settlements}


def insert_window(db: Database, window: Window) -> None:
    db.save_window(window)


def dump_rows(rows: list[dict]) -> str:
    return json.dumps(rows, sort_keys=True, default=str)


def make_side(value: str) -> Side:
    return Side(value)


def usd(value: str) -> int:
    return usd_to_micro(value)


def fmt_ok(micro: int) -> str:
    return format_usdc(micro)


ALL_ASSETS = ASSETS


def strategy_books(up_bid, up_ask, down_bid, down_ask, size=100):
    return {
        Side.UP: (Decimal(str(up_bid)), Decimal(str(up_ask)), size),
        Side.DOWN: (Decimal(str(down_bid)), Decimal(str(down_ask)), size),
    }
