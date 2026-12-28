"""Pure daily-drawdown, cooldown, and UTC rollover risk rules.

Semantics:
- Kill-switch trips once when total_equity <= day_anchor_equity - $10. It latches and
  never auto-clears; reset-killswitch or a new process is required to clear it.
- 00:00 UTC rollover re-anchors day_anchor_equity to current total equity only if the
  latch is not set. A latched kill-switch survives rollover.
- Four consecutive net-losing settlements trigger a 15-minute cooldown anchored at the
  4th settlement's close timestamp and reset the streak to zero.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from turbo_edge.domain import RiskState, Strategy

DAILY_LOSS_LIMIT_USDC = 10_000_000
KILL_FLOOR_USDC = 30_000_000
LOSS_STREAK_LIMIT = 4
COOLDOWN_MS = 900_000
STREAK_FADE_COOLDOWN_MS = 2_700_000
RISK_KILLSWITCH = "daily_drawdown"
RESOLUTION_MISMATCH = "resolution_mismatch"
RESOLUTION_SPOT_MOVE_LIMIT = Decimal("0.0025")


def utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def abs_log_move(open_strike: Decimal, close_price: Decimal) -> Decimal:
    """Return |ln(close / open)|, or +Infinity when prices are unusable."""
    if (
        not open_strike.is_finite()
        or not close_price.is_finite()
        or open_strike <= 0
        or close_price <= 0
    ):
        return Decimal("Infinity")
    try:
        return abs((close_price / open_strike).ln())
    except (InvalidOperation, ValueError, ZeroDivisionError):
        return Decimal("Infinity")


def resolution_mismatch_requires_latch(
    open_strike: Decimal | None, close_price: Decimal | None
) -> bool:
    """Latch only on missing/invalid prices or a move above the spot-move limit."""
    if open_strike is None or close_price is None:
        return True
    return abs_log_move(open_strike, close_price) > RESOLUTION_SPOT_MOVE_LIMIT


def latch_resolution_mismatch(state: RiskState, ts_ms: int) -> RiskState:
    """Latch the kill-switch with the resolution-mismatch reason."""
    return replace(
        state,
        killswitch_halted=True,
        killswitch_reason=RESOLUTION_MISMATCH,
        killswitch_ts=ts_ms,
        updated_ts=ts_ms,
    )


def new_risk_state(ts_ms: int, anchor_equity_usdc: int) -> RiskState:
    return RiskState(
        day_utc=utc_day(ts_ms),
        day_anchor_equity_usdc=anchor_equity_usdc,
        updated_ts=ts_ms,
    )


def evaluate_killswitch(state: RiskState, total_equity_usdc: int, now_ms: int) -> tuple[RiskState, bool]:
    """Latch the kill-switch if equity is at/below anchor minus the daily loss limit."""
    if state.killswitch_halted:
        return state, False
    floor = state.day_anchor_equity_usdc - DAILY_LOSS_LIMIT_USDC
    if total_equity_usdc <= floor:
        return (
            replace(
                state,
                killswitch_halted=True,
                killswitch_reason=RISK_KILLSWITCH,
                killswitch_ts=now_ms,
                updated_ts=now_ms,
            ),
            True,
        )
    return state, False


def roll_day(state: RiskState, total_equity_usdc: int, now_ms: int) -> tuple[RiskState, bool]:
    """Re-anchor on UTC day change without clearing a latched kill-switch."""
    day = utc_day(now_ms)
    if day == state.day_utc:
        return state, False
    updated = replace(state, day_utc=day, updated_ts=now_ms)
    if not state.killswitch_halted:
        updated = replace(updated, day_anchor_equity_usdc=total_equity_usdc)
    return updated, True


def on_settlement(
    state: RiskState,
    pnl_net_usdc: int,
    closed_ts_ms: int,
    *,
    asset: str | None = None,
    strategy: Strategy | str | None = None,
) -> tuple[RiskState, bool]:
    """Update loss streak and trigger cooldown on the 4th consecutive losing settlement.

    A losing ``streak_fade`` settlement also starts a per-asset 45-minute entry cooldown
    for that strategy only; other strategies and assets are unaffected.
    """
    strategy_value = strategy.value if isinstance(strategy, Strategy) else strategy
    streak_cooldowns = dict(state.streak_cooldowns)
    if (
        pnl_net_usdc < 0
        and asset is not None
        and strategy_value == Strategy.STREAK_FADE.value
    ):
        until = closed_ts_ms + STREAK_FADE_COOLDOWN_MS
        streak_cooldowns[asset] = max(streak_cooldowns.get(asset, 0), until)
    if pnl_net_usdc < 0:
        streak = state.loss_streak + 1
        if streak >= LOSS_STREAK_LIMIT:
            return (
                replace(
                    state,
                    loss_streak=0,
                    cooldown_until=closed_ts_ms + COOLDOWN_MS,
                    last_settlement_ts=closed_ts_ms,
                    streak_cooldowns=streak_cooldowns,
                    updated_ts=closed_ts_ms,
                ),
                True,
            )
        return (
            replace(
                state,
                loss_streak=streak,
                last_settlement_ts=closed_ts_ms,
                streak_cooldowns=streak_cooldowns,
                updated_ts=closed_ts_ms,
            ),
            False,
        )
    return (
        replace(
            state,
            loss_streak=0,
            last_settlement_ts=closed_ts_ms,
            updated_ts=closed_ts_ms,
        ),
        False,
    )


def streak_fade_cooldown_until(state: RiskState, asset: str) -> int:
    return int(state.streak_cooldowns.get(asset, 0))


def streak_fade_blocked(state: RiskState, asset: str, now_ms: int) -> bool:
    return now_ms < streak_fade_cooldown_until(state, asset)


def entry_block_reason(state: RiskState, now_ms: int) -> str | None:
    """Return why new entries are blocked, or None when entries are allowed."""
    if state.killswitch_halted:
        return "killswitch"
    if now_ms < state.cooldown_until:
        return "cooldown"
    return None


def reset_killswitch(
    state: RiskState, total_equity_usdc: int, now_ms: int, reason: str | None = None
) -> RiskState:
    """Clear latch and streak, re-anchor to current equity, preserve active cooldown."""
    _ = reason  # reason is persisted in the audit event by the caller
    return replace(
        state,
        day_anchor_equity_usdc=total_equity_usdc,
        killswitch_halted=False,
        killswitch_reason=None,
        killswitch_ts=None,
        loss_streak=0,
        updated_ts=now_ms,
    )


def recover(
    state: RiskState, total_equity_usdc: int, now_ms: int
) -> tuple[RiskState, bool, bool]:
    """Startup/crash recovery: preserve latch/cooldown, clear stale loss streak.

    Returns (new_state, did_roll_day, was_halted_on_entry). A persisted latch can only be
    cleared explicitly through reset_killswitch.
    """
    was_halted = state.killswitch_halted
    updated = replace(state, loss_streak=0, updated_ts=now_ms)
    updated, rolled = roll_day(updated, total_equity_usdc, now_ms)
    return updated, rolled, was_halted
