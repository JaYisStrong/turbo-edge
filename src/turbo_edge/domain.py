"""Domain enums, dataclasses, and state-transition guards."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any


class Side(StrEnum):
    UP = "Up"
    DOWN = "Down"

    @property
    def direction(self) -> int:
        return 1 if self is Side.UP else -1

    @property
    def opposite(self) -> Side:
        return Side.DOWN if self is Side.UP else Side.UP


class Stage(StrEnum):
    STAGE_EARLY = "stage_early"
    STAGE_LOCK = "stage_lock"


class Strategy(StrEnum):
    STREAK_FADE = "streak_fade"
    FAIR_VALUE_MAKER = "fair_value_maker"
    WINDOW_LOCK = "window_lock"

    @property
    def stage(self) -> Stage:
        return {
            Strategy.STREAK_FADE: Stage.STAGE_EARLY,
            Strategy.FAIR_VALUE_MAKER: Stage.STAGE_EARLY,
            Strategy.WINDOW_LOCK: Stage.STAGE_LOCK,
        }[self]

    @property
    def timeout_ms(self) -> int:
        return {
            Strategy.STREAK_FADE: 60_000,
            Strategy.FAIR_VALUE_MAKER: 45_000,
            Strategy.WINDOW_LOCK: 0,
        }[self]


class Role(StrEnum):
    MAKER = "maker"
    TAKER = "taker"


class OrderStatus(StrEnum):
    CREATED = "CREATED"
    IN_FLIGHT = "IN_FLIGHT"
    OPEN = "OPEN"
    CANCEL_PENDING = "CANCEL_PENDING"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


NON_TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CREATED,
        OrderStatus.IN_FLIGHT,
        OrderStatus.OPEN,
        OrderStatus.CANCEL_PENDING,
    }
)
WORKING_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.CREATED, OrderStatus.IN_FLIGHT, OrderStatus.OPEN, OrderStatus.CANCEL_PENDING}
)
TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED}
)

# Allowed order state transitions. Market events win same-timestamp ties with cancel arrivals.
ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.CREATED: frozenset({OrderStatus.IN_FLIGHT, OrderStatus.CANCELED}),
    OrderStatus.IN_FLIGHT: frozenset(
        {OrderStatus.OPEN, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.CANCELED}
    ),
    OrderStatus.OPEN: frozenset(
        {
            OrderStatus.CANCEL_PENDING,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
        }
    ),
    OrderStatus.CANCEL_PENDING: frozenset(
        {OrderStatus.CANCELED, OrderStatus.FILLED, OrderStatus.REJECTED}
    ),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
}


class RejectReason(StrEnum):
    INSUFFICIENT_DEPTH = "insufficient_depth"
    INSUFFICIENT_SETTLED_CASH = "insufficient_settled_cash"
    INSUFFICIENT_SETTLED_CASH_AT_ARRIVAL = "insufficient_settled_cash_at_arrival"
    BELOW_MIN_SHARES = "below_min_shares"
    WINDOW_CLOSED = "window_closed"
    STALE_DATA = "stale_data"
    LEDGER_INTEGRITY = "ledger_integrity"


class CancelReason(StrEnum):
    TIMEOUT = "timeout"
    WINDOW_CLOSE = "window_close"
    RISK_KILLSWITCH = "risk_killswitch"
    RISK_COOLDOWN = "risk_cooldown"
    FEED_RESET = "feed_reset"
    RESTART_RECONCILE = "restart_reconcile"


class BotStatus(StrEnum):
    SCANNING = "SCANNING"
    WORKING = "WORKING"
    OPEN = "OPEN"
    COOLDOWN = "COOLDOWN"
    KILL_SWITCH = "KILL_SWITCH"
    FEED_DEGRADED = "FEED_DEGRADED"
    ERROR = "ERROR"


def can_transition(current: OrderStatus, new: OrderStatus) -> bool:
    return new in ORDER_TRANSITIONS[current]


class TransitionError(RuntimeError):
    """Attempted illegal order-state transition."""


def ensure_transition(current: OrderStatus, new: OrderStatus) -> None:
    if current == new:
        return
    if not can_transition(current, new):
        raise TransitionError(f"illegal order transition {current.value} -> {new.value}")


@dataclass(slots=True)
class Balance:
    available_usdc: int
    reserved_usdc: int
    locked_open_usdc: int
    pending_redemption_usdc: int

    @property
    def total_equity_usdc(self) -> int:
        return (
            self.available_usdc
            + self.reserved_usdc
            + self.locked_open_usdc
            + self.pending_redemption_usdc
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "available_usdc": self.available_usdc,
            "reserved_usdc": self.reserved_usdc,
            "locked_open_usdc": self.locked_open_usdc,
            "pending_redemption_usdc": self.pending_redemption_usdc,
            "total_equity_usdc": self.total_equity_usdc,
        }


@dataclass(slots=True)
class RiskState:
    day_utc: str
    day_anchor_equity_usdc: int
    killswitch_halted: bool = False
    killswitch_reason: str | None = None
    killswitch_ts: int | None = None
    loss_streak: int = 0
    cooldown_until: int = 0
    last_settlement_ts: int | None = None
    streak_cooldowns: dict[str, int] = field(default_factory=dict)
    updated_ts: int = 0


@dataclass(slots=True)
class Window:
    window_id: str
    asset: str
    t_start: int
    t_end: int
    slug: str
    up_token_id: str | None = None
    down_token_id: str | None = None
    open_strike: Decimal | None = None
    close_price: Decimal | None = None
    outcome: Side | None = None
    gamma_outcome: Side | None = None
    resolution_status: str = "pending"
    strike_source: str | None = None
    created_ts: int = 0
    updated_ts: int = 0

    @property
    def t_start_ms(self) -> int:
        return self.t_start * 1000

    @property
    def t_end_ms(self) -> int:
        return self.t_end * 1000

    @property
    def slug_expected(self) -> str:
        return f"{self.asset.lower()}-updown-15m-{self.t_start}"


@dataclass(slots=True)
class Order:
    order_id: str
    window_id: str
    asset: str
    stage: Stage
    strategy: Strategy
    side: Side
    intent_role: Role
    limit_price: Decimal
    requested_shares: int
    order_cost_usdc: int
    signal_ts: int
    signal_snapshot: dict[str, Any]
    status: OrderStatus = OrderStatus.CREATED
    role: Role | None = None
    shares: int = 0
    fill_price: Decimal | None = None
    principal_usdc: int = 0
    fee_usdc: int = 0
    arrival_ts: int | None = None
    fill_ts: int | None = None
    timeout_ts: int | None = None
    cancel_signal_ts: int | None = None
    cancel_arrival_ts: int | None = None
    terminal_ts: int | None = None
    reject_reason: str | None = None
    cancel_reason: str | None = None
    queue_ahead: int | None = None
    created_ts: int = 0
    updated_ts: int = 0


@dataclass(slots=True)
class Settlement:
    order_id: str
    window_id: str
    asset: str
    stage: Stage
    strategy: Strategy
    side: Side
    shares: int
    cost_basis_usdc: int
    fee_usdc: int
    payout_usdc: int
    pnl_net_usdc: int
    won: bool
    closed_ts: int
    unlock_at: int | None = None
    redeemed_ts: int | None = None
    settlement_lag_sec: int | None = None
    open_strike: Decimal | None = None
    close_price: Decimal | None = None
    resolution_source: str | None = None
    gamma_outcome: Side | None = None
    gamma_verified: bool = False
    resolution_status: str = "provisional"

    @property
    def locked_principal_usdc(self) -> int:
        """Cost basis is locked; taker fees were expensed at fill."""
        return self.cost_basis_usdc


@dataclass(slots=True)
class Heartbeat:
    ts: int
    pid: int
    status: str
    detail_json: str = "{}"


@dataclass(slots=True)
class FillExecution:
    vwap_price: Decimal
    principal_usdc: int
    fee_usdc: int
    levels: list[tuple[Decimal, int]] = field(default_factory=list)
    role: Role = Role.TAKER
