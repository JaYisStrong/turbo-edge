"""Deterministic event-driven paper execution engine.

The engine is pure orchestration around SQLite and injected clock data: feeds and replay
call event methods with explicit timestamps, while timers (arrival, timeout, cancel arrival,
cutoffs, fallbacks, redemptions) are driven by a heap and ``advance_before``/``advance_to``.
Market events are applied by the caller at timestamp T between ``advance_before(T)`` and
``advance_to(T)`` so fills win same-timestamp ties against cancel arrivals.
"""

from __future__ import annotations

import heapq
import json
import os
from collections import deque
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any

from turbo_edge import ledger, risk
from turbo_edge.db import Database
from turbo_edge.domain import (
    TERMINAL_STATUSES,
    CancelReason,
    FillExecution,
    Heartbeat,
    Order,
    OrderStatus,
    Phase,
    RejectReason,
    Role,
    Settlement,
    Side,
    Window,
    ensure_transition,
)
from turbo_edge.execution import (
    MIN_SHARES,
    is_retraced,
    maker_execution,
    taker_execution,
)
from turbo_edge.latency import LatencyModel
from turbo_edge.money import ASSETS, principal_usdc, taker_fee_usdc
from turbo_edge.orderbook import OrderBook
from turbo_edge.settlement import gamma_verdict, resolve_outcome, settlement_for_order
from turbo_edge.strategy import (
    HARD_CUTOFF_SECONDS,
    StrategyInput,
    evaluate_signal,
    phase_for_elapsed_ms,
)
from turbo_edge.volatility import compute_sigma_1m, log_returns

SPOT_STALE_MS = 5_000
PM_STALE_MS = 5_000
MICRO_REF_TOLERANCE_MS = 5_000
SPOT_BUFFER_MS = 120_000
KLINE_CACHE_LIMIT = 64


@dataclass(slots=True)
class AssetState:
    asset: str
    window: Window | None = None
    books: dict[Side, OrderBook] = field(
        default_factory=lambda: {Side.UP: OrderBook(), Side.DOWN: OrderBook()}
    )
    pm_last_ts: dict[Side, int] = field(default_factory=lambda: {Side.UP: 0, Side.DOWN: 0})
    spot_bid: Decimal | None = None
    spot_ask: Decimal | None = None
    spot_mid: Decimal | None = None
    spot_last_ts: int = 0
    spot_buffer: deque[tuple[int, Decimal]] = field(default_factory=deque)
    closes: dict[int, Decimal] = field(default_factory=dict)
    sigma_1m: float | None = None
    first_mid_after_start: tuple[int, Decimal] | None = None


@dataclass(slots=True)
class OrderRuntime:
    print_volume: int = 0
    extreme: Decimal | None = None


class Engine:
    """Single-writer paper trading engine for all five assets."""

    def __init__(
        self,
        db: Database,
        *,
        latency: LatencyModel | None = None,
        seed: int = 42,
        pid: int | None = None,
    ) -> None:
        self.db = db
        self.latency = latency or LatencyModel(seed)
        self.pid = os.getpid() if pid is None else int(pid)
        self.states: dict[str, AssetState] = {asset: AssetState(asset) for asset in _universe()}
        self._timers: list[tuple[int, int, str, Any]] = []
        self._seq = 0
        self.working_by_asset: dict[str, Order] = {}
        self.working_orders: dict[str, Order] = {}
        self.filled_unsettled: dict[str, Order] = {}
        self.runtime: dict[str, OrderRuntime] = {}
        self.active_tick_sizes: dict[tuple[str, Side], Decimal] = {}
        self.integrity_ok = True
        self._last_heartbeat_ts: int | None = None

    # -- timers --------------------------------------------------------------------
    def _schedule(self, ts_ms: int, kind: str, payload: Any) -> None:
        self._seq += 1
        heapq.heappush(self._timers, (int(ts_ms), self._seq, kind, payload))

    def advance_before(self, ts_ms: int) -> None:
        """Process timers with due time strictly less than ts_ms."""
        self._drain(int(ts_ms), inclusive=False)

    def advance_to(self, ts_ms: int) -> None:
        """Process timers with due time <= ts_ms."""
        self._drain(int(ts_ms), inclusive=True)

    def _drain(self, ts_ms: int, *, inclusive: bool) -> None:
        while self._timers:
            due, _, kind, payload = self._timers[0]
            if due > ts_ms or (not inclusive and due == ts_ms):
                break
            heapq.heappop(self._timers)
            self._dispatch_timer(kind, payload, due)

    def _dispatch_timer(self, kind: str, payload: Any, ts_ms: int) -> None:
        if kind == "order_arrival":
            self._on_arrival(str(payload), ts_ms)
        elif kind == "timeout":
            self.trigger_cancel(str(payload), ts_ms, CancelReason.TIMEOUT.value)
        elif kind == "cancel_arrival":
            self._on_cancel_arrival(str(payload), ts_ms)
        elif kind == "strike_fallback":
            asset, window_id = payload
            self._strike_fallback(asset, window_id, ts_ms)
        elif kind == "hard_cutoff":
            asset, window_id = payload
            self._hard_cutoff(asset, window_id, ts_ms)
        elif kind == "close_fallback":
            asset, window_id = payload
            self._close_fallback(asset, window_id, ts_ms)
        elif kind == "redeem":
            self._redeem_order(str(payload), ts_ms)
        else:  # pragma: no cover - programming error guard
            raise RuntimeError(f"unknown timer kind: {kind}")

    # -- market data input ---------------------------------------------------------
    def seed_closes(self, asset: str, closes: list[tuple[int, Decimal | str]]) -> None:
        """Seed completed 1m closes (open_time_sec, close) from REST/replay history."""
        state = self.states[asset]
        for open_time_sec, close in closes:
            state.closes[int(open_time_sec)] = Decimal(close)
        self._trim_and_recompute_sigma(state)

    def _append_close(self, state: AssetState, open_time_sec: int, close: Decimal) -> None:
        state.closes[int(open_time_sec)] = close
        self._trim_and_recompute_sigma(state)

    def _trim_and_recompute_sigma(self, state: AssetState) -> None:
        keys = sorted(state.closes)
        if len(keys) > KLINE_CACHE_LIMIT:
            for key in keys[: len(keys) - KLINE_CACHE_LIMIT]:
                state.closes.pop(key, None)
            keys = keys[-KLINE_CACHE_LIMIT:]
        recent = keys[-31:]
        if len(recent) < 31:
            state.sigma_1m = None
            return
        closes = [float(state.closes[key]) for key in recent]
        returns = log_returns(closes)[-30:]
        state.sigma_1m = compute_sigma_1m(returns)

    def open_window(self, window: Window, now_ms: int) -> None:
        """Register and activate a discovered 15-minute window."""
        state = self.states[window.asset]
        if state.window is not None and state.window.window_id == window.window_id:
            return
        window.created_ts = window.created_ts or now_ms
        window.updated_ts = now_ms
        self.db.save_window(window)
        state.window = window
        state.books = {Side.UP: OrderBook(), Side.DOWN: OrderBook()}
        state.pm_last_ts = {Side.UP: 0, Side.DOWN: 0}
        state.first_mid_after_start = None
        self._schedule(window.t_start_ms + 62_000, "strike_fallback", (window.asset, window.window_id))
        self._schedule(
            window.t_start_ms + HARD_CUTOFF_SECONDS * 1000,
            "hard_cutoff",
            (window.asset, window.window_id),
        )
        self._schedule(window.t_end_ms + 2_000, "close_fallback", (window.asset, window.window_id))
        self.db.add_event(
            "window_opened",
            {"asset": window.asset, "window_id": window.window_id, "t_start": window.t_start},
            now_ms,
        )

    def _store_window(self, window: Window) -> None:
        self.db.save_window(window)
        state = self.states.get(window.asset)
        if state is not None and state.window is not None:
            if state.window.window_id == window.window_id:
                state.window = window

    def on_spot(self, asset: str, ts_ms: int, bid: Decimal | str, ask: Decimal | str) -> None:
        """Apply a Binance bookTicker update and update the 120s mid ring buffer."""
        bid_dec, ask_dec = Decimal(bid), Decimal(ask)
        if bid_dec <= 0 or ask_dec < bid_dec:
            return
        mid = (bid_dec + ask_dec) / 2
        state = self.states[asset]
        state.spot_bid = bid_dec
        state.spot_ask = ask_dec
        state.spot_mid = mid
        state.spot_last_ts = int(ts_ms)
        state.spot_buffer.append((int(ts_ms), mid))
        cutoff = int(ts_ms) - SPOT_BUFFER_MS
        while state.spot_buffer and state.spot_buffer[0][0] < cutoff:
            state.spot_buffer.popleft()
        window = state.window
        if (
            window is not None
            and window.open_strike is None
            and int(ts_ms) >= window.t_start_ms
            and state.first_mid_after_start is None
        ):
            state.first_mid_after_start = (int(ts_ms), mid)
        self._update_retrace(asset, int(ts_ms))
        self.evaluate_asset(asset, int(ts_ms))

    def on_book(
        self,
        asset: str,
        side: Side,
        ts_ms: int,
        bids: dict[Decimal, int] | list[tuple[Decimal, int]],
        asks: dict[Decimal, int] | list[tuple[Decimal, int]],
    ) -> None:
        """Replace one outcome token's book snapshot and evaluate fills/signals."""
        state = self.states[asset]
        state.books[side].set_snapshot(bids, asks)
        state.pm_last_ts[side] = int(ts_ms)
        self._after_book_change(asset, int(ts_ms))

    def on_price_change(
        self,
        asset: str,
        side: Side,
        ts_ms: int,
        book_side: str,
        price: Decimal | str,
        size: int,
    ) -> None:
        """Apply a CLOB price_change aggregate level update (size 0 removes)."""
        if book_side not in {"bid", "ask"}:
            return
        state = self.states[asset]
        state.books[side].set_level(book_side, Decimal(price), int(size))
        state.pm_last_ts[side] = int(ts_ms)
        self._after_book_change(asset, int(ts_ms))

    def on_tick_size_change(
        self,
        asset: str,
        side: Side,
        tick_size: Decimal | str,
        ts_ms: int,
    ) -> None:
        """Apply a live CLOB tick-size update for a specific outcome token."""
        tick = Decimal(tick_size)
        if tick <= 0:
            return
        self.active_tick_sizes[(asset, side)] = tick
        self.db.add_event(
            "tick_size_change",
            {"asset": asset, "side": side.value, "tick_size": str(tick)},
            ts_ms,
        )

    def _after_book_change(self, asset: str, ts_ms: int) -> None:
        order = self.working_by_asset.get(asset)
        if order is not None and order.status in {OrderStatus.OPEN, OrderStatus.CANCEL_PENDING}:
            if order.role is Role.MAKER:
                ask = self.states[asset].books[order.side].best_ask()
                if ask is not None and ask <= order.limit_price:
                    self._fill_order(order, ts_ms, maker_execution(order))
        self.evaluate_asset(asset, ts_ms)

    def on_trade(self, asset: str, side: Side, ts_ms: int, price: Decimal | str, size: int) -> None:
        """Apply a public last_trade_price print for maker queue clearance."""
        if size <= 0:
            return
        order = self.working_by_asset.get(asset)
        if order is None or order.side is not side:
            return
        if order.status not in {OrderStatus.OPEN, OrderStatus.CANCEL_PENDING}:
            return
        if order.role is not Role.MAKER:
            return
        if Decimal(price) > order.limit_price:
            return
        runtime = self.runtime.setdefault(order.order_id, OrderRuntime())
        runtime.print_volume += int(size)
        if runtime.print_volume > (order.queue_ahead or 0):
            self._fill_order(order, int(ts_ms), maker_execution(order))

    def on_kline(
        self,
        asset: str,
        ts_ms: int,
        open_time_sec: int,
        open_price: Decimal | str,
        close_price: Decimal | str,
        *,
        closed: bool = True,
    ) -> None:
        """Apply a completed 1m kline. Updates sigma, S0, or settles S_end as applicable."""
        if not closed:
            return
        state = self.states[asset]
        self._append_close(state, int(open_time_sec), Decimal(close_price))

        strike_window = self.db.get_window_by_start(asset, int(open_time_sec))
        if strike_window is not None and strike_window.open_strike is None:
            strike_window.open_strike = Decimal(open_price)
            strike_window.strike_source = "binance_1m_open"
            strike_window.updated_ts = int(ts_ms)
            self._store_window(strike_window)

        close_window = self.db.get_window_by_start(
            asset, int(open_time_sec) + 60 - 900
        )
        if close_window is not None:
            close_window.close_price = Decimal(close_price)
            close_window.updated_ts = int(ts_ms)
            self._store_window(close_window)
            self.settle_window(
                asset, close_window.window_id, int(ts_ms), Decimal(close_price), "binance_1m_kline"
            )

    def _strike_fallback(self, asset: str, window_id: str, ts_ms: int) -> None:
        window = self.db.get_window(window_id)
        if window is None or window.open_strike is not None:
            return
        state = self.states[asset]
        if state.first_mid_after_start is None:
            return
        window.open_strike = state.first_mid_after_start[1]
        window.strike_source = "fallback_mid"
        window.updated_ts = ts_ms
        self._store_window(window)

    def _hard_cutoff(self, asset: str, window_id: str, ts_ms: int) -> None:
        order = self.working_by_asset.get(asset)
        if order is not None and order.window_id == window_id:
            self._force_cancel(order, ts_ms, CancelReason.WINDOW_CLOSE.value)

    def _close_fallback(self, asset: str, window_id: str, ts_ms: int) -> None:
        window = self.db.get_window(window_id)
        if window is None or window.outcome is not None:
            return
        state = self.states[asset]
        close_price = window.close_price
        if close_price is None:
            close_price = self._mid_at_or_before(state, window.t_end_ms)
        if close_price is not None and window.open_strike is not None:
            self.settle_window(asset, window_id, ts_ms, close_price, "fallback_mid")

    # -- time helpers --------------------------------------------------------------
    @staticmethod
    def _mid_at_or_before(state: AssetState, target_ms: int) -> Decimal | None:
        for ts_ms, mid in reversed(state.spot_buffer):
            if ts_ms <= target_ms:
                return mid
        return None

    def _micro_ref(self, state: AssetState, now_ms: int) -> Decimal | None:
        target = now_ms - 60_000
        for ts_ms, mid in reversed(state.spot_buffer):
            if ts_ms <= target:
                if ts_ms >= target - MICRO_REF_TOLERANCE_MS:
                    return mid
                return None
        return None

    @staticmethod
    def _fresh_spot(state: AssetState, now_ms: int) -> bool:
        return (
            state.spot_mid is not None
            and state.spot_last_ts > 0
            and 0 <= now_ms - state.spot_last_ts <= SPOT_STALE_MS
        )

    @staticmethod
    def _fresh_side(state: AssetState, side: Side, now_ms: int) -> bool:
        last = state.pm_last_ts.get(side, 0)
        return last > 0 and 0 <= now_ms - last <= PM_STALE_MS

    def _feeds_fresh(self, state: AssetState, now_ms: int) -> bool:
        return (
            self._fresh_spot(state, now_ms)
            and self._fresh_side(state, Side.UP, now_ms)
            and self._fresh_side(state, Side.DOWN, now_ms)
        )

    # -- entry evaluation ----------------------------------------------------------
    def evaluate_asset(self, asset: str, now_ms: int) -> bool:
        """Evaluate entry gates for one asset. Returns True iff a new order row was written."""
        if not self.integrity_ok:
            return False
        state = self.states[asset]
        window = state.window
        if window is None or window.open_strike is None:
            return False
        if asset in self.working_by_asset or asset in self.filled_unsettled:
            return False
        if len(self.filled_unsettled) >= 5:
            return False
        if now_ms >= window.t_end_ms:
            return False
        if not self._feeds_fresh(state, now_ms):
            return False
        elapsed_ms = now_ms - window.t_start_ms
        if phase_for_elapsed_ms(elapsed_ms) is None:
            return False
        probe_order_id = self._order_id(window.window_id, phase_for_elapsed_ms(elapsed_ms))
        if probe_order_id is not None and self.db.get_order(probe_order_id) is not None:
            return False
        self._refresh_risk(now_ms)
        state_risk = self.db.get_risk_state()
        if risk.entry_block_reason(state_risk, now_ms) is not None:
            return False

        plan = evaluate_signal(
            StrategyInput(
                asset=asset,
                window=window,
                now_ms=now_ms,
                spot_mid=state.spot_mid,  # type: ignore[arg-type]
                s0=window.open_strike,
                books=state.books,
                micro_ref=self._micro_ref(state, now_ms),
                sigma_1m=state.sigma_1m,
            )
        )
        if plan is None:
            return False
        return self._submit_plan(asset, window, plan, now_ms)

    @staticmethod
    def _order_id(window_id: str, phase: Phase | None) -> str | None:
        if phase is None:
            return None
        return f"ord:{window_id}:{phase.value}"

    def _make_runtime(self, order: Order) -> OrderRuntime:
        extreme = None
        if order.phase is Phase.EARLY_IMPULSE:
            raw = order.signal_snapshot.get("mid")
            if raw is not None:
                extreme = Decimal(str(raw))
        return OrderRuntime(print_volume=0, extreme=extreme)

    def _submit_plan(self, asset: str, window: Window, plan: Any, now_ms: int) -> bool:
        order_id = f"ord:{window.window_id}:{plan.phase.value}"
        tick_size = self.active_tick_sizes.get((asset, plan.side), Decimal("0.01"))
        limit_price = plan.limit_price.quantize(tick_size, rounding=ROUND_DOWN)
        cost = _order_cost(plan.shares, limit_price, asset)
        snapshot = dict(plan.snapshot)
        snapshot["limit_price"] = str(limit_price)
        below_minimum = plan.shares < MIN_SHARES
        if below_minimum or cost > self.db.get_balance().available_usdc:
            reject_reason = (
                RejectReason.BELOW_MIN_SHARES.value
                if below_minimum
                else RejectReason.INSUFFICIENT_SETTLED_CASH.value
            )
            order = Order(
                order_id=order_id,
                window_id=window.window_id,
                asset=asset,
                phase=plan.phase,
                side=plan.side,
                intent_role=plan.intent_role,
                limit_price=limit_price,
                requested_shares=plan.shares,
                order_cost_usdc=cost,
                signal_ts=now_ms,
                signal_snapshot=snapshot,
                status=OrderStatus.REJECTED,
                reject_reason=reject_reason,
                terminal_ts=now_ms,
                created_ts=now_ms,
                updated_ts=now_ms,
            )
            self.db.save_order(order)
            self.db.add_event(
                "order_rejected",
                {
                    "order_id": order_id,
                    "asset": asset,
                    "reason": order.reject_reason,
                    "shares": plan.shares,
                    "order_cost_usdc": cost,
                    "available_usdc": self.db.get_balance().available_usdc,
                },
                now_ms,
            )
            return True

        arrival_ts = now_ms + self.latency.submit_ms(order_id)
        order = Order(
            order_id=order_id,
            window_id=window.window_id,
            asset=asset,
            phase=plan.phase,
            side=plan.side,
            intent_role=plan.intent_role,
            limit_price=limit_price,
            requested_shares=plan.shares,
            order_cost_usdc=cost,
            signal_ts=now_ms,
            signal_snapshot=snapshot,
            status=OrderStatus.CREATED,
            arrival_ts=arrival_ts,
            created_ts=now_ms,
            updated_ts=now_ms,
        )
        with self.db.transaction():
            ledger.reserve_funds(self.db, cost, ts=now_ms, ref_id=order_id)
            self.db.save_order(order)
            ensure_transition(order.status, OrderStatus.IN_FLIGHT)
            order.status = OrderStatus.IN_FLIGHT
            order.updated_ts = now_ms
            self.db.save_order(order)
            self.db.add_event(
                "order_submitted",
                {
                    "order_id": order_id,
                    "asset": asset,
                    "phase": plan.phase.value,
                    "side": plan.side.value,
                    "intent_role": plan.intent_role.value,
                    "limit_price": str(limit_price),
                    "shares": plan.shares,
                    "arrival_ts": arrival_ts,
                },
                now_ms,
            )
        self.working_by_asset[asset] = order
        self.working_orders[order_id] = order
        self.runtime[order_id] = self._make_runtime(order)
        self._schedule(arrival_ts, "order_arrival", order_id)
        return True

    def _on_arrival(self, order_id: str, ts_ms: int) -> None:
        order = self.working_orders.get(order_id)
        if order is None or order.status is not OrderStatus.IN_FLIGHT:
            return
        state = self.states[order.asset]
        window = state.window
        if window is None or window.window_id != order.window_id or ts_ms >= window.t_end_ms:
            self._reject_order(order, ts_ms, RejectReason.WINDOW_CLOSED.value)
            return
        if ts_ms >= window.t_start_ms + HARD_CUTOFF_SECONDS * 1000:
            self._reject_order(order, ts_ms, RejectReason.WINDOW_CLOSED.value)
            return
        balance = self.db.get_balance()
        if balance.reserved_usdc < order.order_cost_usdc:
            self._reject_order(
                order,
                ts_ms,
                RejectReason.INSUFFICIENT_SETTLED_CASH_AT_ARRIVAL.value,
                release_reservation=False,
            )
            return
        self._refresh_risk(ts_ms)
        if risk.entry_block_reason(self.db.get_risk_state(), ts_ms) is not None:
            reason = (
                CancelReason.RISK_KILLSWITCH.value
                if self.db.get_risk_state().killswitch_halted
                else CancelReason.RISK_COOLDOWN.value
            )
            self._reject_order(order, ts_ms, reason)
            return
        if not self._fresh_side(state, order.side, ts_ms):
            self._reject_order(order, ts_ms, RejectReason.STALE_DATA.value)
            return
        book = state.books[order.side]
        ask, bid = book.best_ask(), book.best_bid()
        if ask is None or bid is None:
            self._reject_order(order, ts_ms, RejectReason.STALE_DATA.value)
            return

        if order.intent_role is Role.TAKER:
            execution = taker_execution(
                book, order.limit_price, order.requested_shares, order.asset
            )
            if execution is None:
                self._reject_order(order, ts_ms, RejectReason.INSUFFICIENT_DEPTH.value)
            elif execution.principal_usdc + execution.fee_usdc > order.order_cost_usdc:
                self._reject_order(
                    order,
                    ts_ms,
                    RejectReason.INSUFFICIENT_SETTLED_CASH_AT_ARRIVAL.value,
                )
            else:
                self._fill_order(order, ts_ms, execution)
            return

        if ask <= order.limit_price:
            execution = taker_execution(
                book, order.limit_price, order.requested_shares, order.asset
            )
            if execution is None:
                self._reject_order(order, ts_ms, RejectReason.INSUFFICIENT_DEPTH.value)
            elif execution.principal_usdc + execution.fee_usdc > order.order_cost_usdc:
                self._reject_order(
                    order,
                    ts_ms,
                    RejectReason.INSUFFICIENT_SETTLED_CASH_AT_ARRIVAL.value,
                )
            else:
                self._fill_order(order, ts_ms, execution)
            return

        ensure_transition(order.status, OrderStatus.OPEN)
        order.status = OrderStatus.OPEN
        order.role = Role.MAKER
        order.timeout_ts = ts_ms + order.phase.timeout_ms
        order.queue_ahead = book.queue_ahead(order.limit_price)
        order.updated_ts = ts_ms
        self.db.save_order(order)
        self.runtime[order_id] = self._make_runtime(order)
        self.db.add_event(
            "order_open",
            {
                "order_id": order_id,
                "asset": order.asset,
                "queue_ahead": order.queue_ahead,
                "timeout_ts": order.timeout_ts,
            },
            ts_ms,
        )
        self._schedule(order.timeout_ts, "timeout", order_id)

    def _fill_order(self, order: Order, ts_ms: int, execution: FillExecution) -> bool:
        if order.status in TERMINAL_STATUSES:
            return False
        ensure_transition(order.status, OrderStatus.FILLED)
        with self.db.transaction():
            ledger.fill_funds(
                self.db,
                order_cost_usdc=order.order_cost_usdc,
                principal_usdc=execution.principal_usdc,
                fee_usdc=execution.fee_usdc,
                ts=ts_ms,
                ref_id=order.order_id,
            )
            order.status = OrderStatus.FILLED
            order.role = execution.role
            order.shares = order.requested_shares
            order.fill_price = execution.vwap_price
            order.principal_usdc = execution.principal_usdc
            order.fee_usdc = execution.fee_usdc
            order.fill_ts = ts_ms
            order.terminal_ts = ts_ms
            order.updated_ts = ts_ms
            self.db.save_order(order)
            self.db.add_event(
                "order_filled",
                {
                    "order_id": order.order_id,
                    "asset": order.asset,
                    "role": execution.role.value,
                    "fill_price": str(execution.vwap_price),
                    "principal_usdc": execution.principal_usdc,
                    "fee_usdc": execution.fee_usdc,
                },
                ts_ms,
            )
        self.working_by_asset.pop(order.asset, None)
        self.working_orders.pop(order.order_id, None)
        self.runtime.pop(order.order_id, None)
        self.filled_unsettled[order.asset] = order
        self._refresh_risk(ts_ms)
        return True

    def _reject_order(
        self,
        order: Order,
        ts_ms: int,
        reason: str,
        *,
        release_reservation: bool = True,
    ) -> None:
        if order.status in TERMINAL_STATUSES:
            return
        ensure_transition(order.status, OrderStatus.REJECTED)
        reserved = release_reservation and order.status in {
            OrderStatus.CREATED,
            OrderStatus.IN_FLIGHT,
            OrderStatus.OPEN,
            OrderStatus.CANCEL_PENDING,
        }
        with self.db.transaction():
            if reserved:
                ledger.release_funds(
                    self.db, order.order_cost_usdc, ts=ts_ms, ref_id=order.order_id,
                    reason="reject_release",
                )
            order.status = OrderStatus.REJECTED
            order.reject_reason = reason
            order.terminal_ts = ts_ms
            order.updated_ts = ts_ms
            self.db.save_order(order)
            self.db.add_event(
                "order_rejected",
                {"order_id": order.order_id, "asset": order.asset, "reason": reason},
                ts_ms,
            )
        self.working_by_asset.pop(order.asset, None)
        self.working_orders.pop(order.order_id, None)
        self.runtime.pop(order.order_id, None)

    # -- cancels and fills while working ------------------------------------------
    def trigger_cancel(self, order_id: str, ts_ms: int, reason: str) -> bool:
        """Move an OPEN maker order to CANCEL_PENDING; it stays fillable until arrival."""
        order = self.working_orders.get(order_id)
        if order is None or order.status is not OrderStatus.OPEN:
            return False
        ensure_transition(order.status, OrderStatus.CANCEL_PENDING)
        cancel_ms = self.latency.cancel_ms(order_id, reason)
        order.status = OrderStatus.CANCEL_PENDING
        order.cancel_signal_ts = ts_ms
        order.cancel_arrival_ts = ts_ms + cancel_ms
        order.cancel_reason = reason
        order.updated_ts = ts_ms
        self.db.save_order(order)
        self.db.add_event(
            "cancel_requested",
            {
                "order_id": order_id,
                "asset": order.asset,
                "reason": reason,
                "cancel_arrival_ts": order.cancel_arrival_ts,
            },
            ts_ms,
        )
        self._schedule(order.cancel_arrival_ts, "cancel_arrival", order_id)
        return True

    def _on_cancel_arrival(self, order_id: str, ts_ms: int) -> None:
        order = self.working_orders.get(order_id)
        if order is None or order.status is not OrderStatus.CANCEL_PENDING:
            return
        state = self.states[order.asset]
        ask = state.books[order.side].best_ask()
        if ask is not None and ask <= order.limit_price:
            self._fill_order(order, ts_ms, maker_execution(order))
            return
        runtime = self.runtime.get(order_id)
        if (
            runtime is not None
            and order.queue_ahead is not None
            and runtime.print_volume > order.queue_ahead
        ):
            self._fill_order(order, ts_ms, maker_execution(order))
            return
        ensure_transition(order.status, OrderStatus.CANCELED)
        with self.db.transaction():
            ledger.release_funds(
                self.db,
                order.order_cost_usdc,
                ts=ts_ms,
                ref_id=order_id,
                reason="cancel_release",
            )
            order.status = OrderStatus.CANCELED
            order.terminal_ts = ts_ms
            order.updated_ts = ts_ms
            self.db.save_order(order)
            self.db.add_event(
                "order_canceled",
                {
                    "order_id": order_id,
                    "asset": order.asset,
                    "reason": order.cancel_reason,
                },
                ts_ms,
            )
        self.working_by_asset.pop(order.asset, None)
        self.working_orders.pop(order_id, None)
        self.runtime.pop(order_id, None)

    def _force_cancel(self, order: Order, ts_ms: int, reason: str) -> bool:
        """Immediately cancel a non-terminal order at window close/recovery, releasing reserve."""
        if order.status in TERMINAL_STATUSES:
            return False
        ensure_transition(order.status, OrderStatus.CANCELED)
        with self.db.transaction():
            ledger.release_funds(
                self.db,
                order.order_cost_usdc,
                ts=ts_ms,
                ref_id=order.order_id,
                reason="force_cancel_release",
            )
            order.status = OrderStatus.CANCELED
            order.cancel_reason = reason
            order.terminal_ts = ts_ms
            order.updated_ts = ts_ms
            self.db.save_order(order)
            self.db.add_event(
                "order_canceled",
                {"order_id": order.order_id, "asset": order.asset, "reason": reason},
                ts_ms,
            )
        self.working_by_asset.pop(order.asset, None)
        self.working_orders.pop(order.order_id, None)
        self.runtime.pop(order.order_id, None)
        return True

    def _cancel_open_working(self, ts_ms: int, reason: str) -> None:
        for order in list(self.working_by_asset.values()):
            if order.status in {
                OrderStatus.CREATED,
                OrderStatus.IN_FLIGHT,
                OrderStatus.OPEN,
                OrderStatus.CANCEL_PENDING,
            }:
                self._force_cancel(order, ts_ms, reason)

    def _update_retrace(self, asset: str, ts_ms: int) -> None:
        order = self.working_by_asset.get(asset)
        if order is None or order.phase is not Phase.EARLY_IMPULSE:
            return
        if order.status is not OrderStatus.OPEN or order.role is not Role.MAKER:
            return
        window = self.states[asset].window
        mid = self.states[asset].spot_mid
        if window is None or window.open_strike is None or mid is None:
            return
        runtime = self.runtime.setdefault(order.order_id, self._make_runtime(order))
        extreme = runtime.extreme if runtime.extreme is not None else mid
        s0 = window.open_strike
        if order.side is Side.UP:
            extreme = max(extreme, mid)
        else:
            extreme = min(extreme, mid)
        runtime.extreme = extreme
        if is_retraced(order.side, s0, extreme, mid):
            self.trigger_cancel(order.order_id, ts_ms, CancelReason.RETRACE_45PCT.value)

    # -- risk ----------------------------------------------------------------------
    def _refresh_risk(self, now_ms: int) -> Any:
        """Check kill-switch latch against the current anchor, then roll UTC day if flat/unlatched."""
        balance = self.db.get_balance()
        total = balance.total_equity_usdc
        original = self.db.get_risk_state()
        state, rolled = risk.roll_day(original, total, now_ms)
        state, tripped = risk.evaluate_killswitch(state, total, now_ms)
        if state != original:
            self.db.save_risk_state(state)
        if rolled:
            self.db.add_event(
                "day_rollover",
                {
                    "day_utc": state.day_utc,
                    "day_anchor_equity_usdc": state.day_anchor_equity_usdc,
                    "killswitch_halted": state.killswitch_halted,
                    "total_equity_usdc": total,
                },
                now_ms,
            )
        if tripped:
            self.db.add_event(
                "kill_switch_tripped",
                {
                    "total_equity_usdc": total,
                    "day_anchor_equity_usdc": state.day_anchor_equity_usdc,
                    "floor_usdc": state.day_anchor_equity_usdc - risk.DAILY_LOSS_LIMIT_USDC,
                },
                now_ms,
            )
            self._cancel_open_working(now_ms, CancelReason.RISK_KILLSWITCH.value)
        return state

    # -- settlement and redemption -------------------------------------------------
    def settle_window(
        self,
        asset: str,
        window_id: str,
        ts_ms: int,
        close_price: Decimal | str,
        source: str = "binance_1m_kline",
    ) -> Settlement | None:
        """Resolve a closed window locally and book exactly one settlement per filled position."""
        window = self.db.get_window(window_id)
        if window is None or window.outcome is not None:
            return self.db.get_settlement_for_window(window_id, asset) if window else None
        if window.open_strike is None:
            return None
        close_dec = Decimal(close_price)
        outcome = resolve_outcome(window.open_strike, close_dec)

        working = self.working_by_asset.get(asset)
        if working is not None and working.window_id == window_id and working.status not in TERMINAL_STATUSES:
            self._force_cancel(working, ts_ms, CancelReason.WINDOW_CLOSE.value)

        window.close_price = close_dec
        window.outcome = outcome
        window.resolution_status = "provisional"
        window.updated_ts = ts_ms
        order = self.filled_unsettled.get(asset)
        if order is None or order.window_id != window_id:
            self._store_window(window)
            return None

        closed_ms = window.t_end_ms
        lag: int | None = None
        won = order.side is outcome
        if won:
            lag = self.latency.settlement_lag_sec(window_id, asset)
        settlement = settlement_for_order(
            order,
            window,
            close_dec,
            outcome=outcome,
            source=source,
            lag_sec=lag,
        )
        payout = settlement.payout_usdc
        pnl_net = settlement.pnl_net_usdc
        unlock_at = settlement.unlock_at
        with self.db.transaction():
            ledger.settle_position(
                self.db,
                principal_usdc=order.principal_usdc,
                payout_usdc=payout,
                ts=ts_ms,
                ref_id=order.order_id,
            )
            self.db.save_settlement(settlement)
            self._store_window(window)
            state = self.db.get_risk_state()
            state, cooldown = risk.on_settlement(state, pnl_net, closed_ms)
            self.db.save_risk_state(state)
            self.db.add_event(
                "window_settled",
                {
                    "asset": asset,
                    "window_id": window_id,
                    "order_id": order.order_id,
                    "won": won,
                    "outcome": outcome.value,
                    "payout_usdc": payout,
                    "pnl_net_usdc": pnl_net,
                    "unlock_at": unlock_at,
                    "resolution_source": source,
                },
                ts_ms,
            )
        self.filled_unsettled.pop(asset, None)
        if won and unlock_at is not None:
            self._schedule(unlock_at, "redeem", order.order_id)

        if cooldown:
            self.db.add_event(
                "cooldown_triggered",
                {"cooldown_until": state.cooldown_until, "closed_ts": closed_ms},
                ts_ms,
            )
            self._cancel_open_working(ts_ms, CancelReason.RISK_COOLDOWN.value)
        self._refresh_risk(ts_ms)
        return settlement

    def settle_windows(
        self,
        entries: list[tuple[str, str, int, Decimal | str, str]],
    ) -> list[Settlement]:
        """Settle simultaneous closes deterministically by close time and asset priority."""
        priority = {asset: index for index, asset in enumerate(ASSETS)}
        ordered = sorted(
            entries,
            key=lambda item: (
                item[2],
                priority.get(item[0], len(priority)),
                item[1],
            ),
        )
        settled: list[Settlement] = []
        for asset, window_id, ts_ms, close_price, source in ordered:
            settlement = self.settle_window(
                asset,
                window_id,
                ts_ms,
                close_price,
                source,
            )
            if settlement is not None:
                settled.append(settlement)
        return settled

    def _redeem_order(self, order_id: str, ts_ms: int) -> bool:
        settlement = self.db.get_settlement(order_id)
        if settlement is None or settlement.payout_usdc <= 0 or settlement.redeemed_ts is not None:
            return False
        if settlement.unlock_at is None or ts_ms < settlement.unlock_at:
            return False
        with self.db.transaction():
            ledger.redeem_payout(
                self.db,
                payout_usdc=settlement.payout_usdc,
                ts=ts_ms,
                ref_id=order_id,
            )
            settlement.redeemed_ts = ts_ms
            self.db.save_settlement(settlement)
            self.db.add_event(
                "redemption",
                {
                    "order_id": order_id,
                    "asset": settlement.asset,
                    "payout_usdc": settlement.payout_usdc,
                    "unlock_at": settlement.unlock_at,
                },
                ts_ms,
            )
        return True

    def _process_matured_redemptions(self, now_ms: int) -> int:
        count = 0
        for settlement in self.db.pending_redemptions(now_ms):
            if self._redeem_order(settlement.order_id, now_ms):
                count += 1
        return count

    def verify_gamma(
        self, asset: str, window_id: str, gamma_outcome: Side, ts_ms: int
    ) -> bool | None:
        """Cross-check local outcome against Gamma; mismatch latches halt without ledger edits."""
        window = self.db.get_window(window_id)
        if window is None:
            return None
        window.gamma_outcome = gamma_outcome
        if window.outcome is None:
            window.updated_ts = ts_ms
            self._store_window(window)
            return None
        match = gamma_verdict(window.outcome, gamma_outcome)
        settlement = self.db.get_settlement_for_window(window_id, asset)
        if match:
            window.resolution_status = "verified"
            window.updated_ts = ts_ms
            self._store_window(window)
            if settlement is not None:
                settlement.gamma_outcome = gamma_outcome
                settlement.gamma_verified = True
                settlement.resolution_status = "verified"
                self.db.save_settlement(settlement)
            return True

        window.resolution_status = "mismatch"
        window.updated_ts = ts_ms
        self._store_window(window)
        if settlement is not None:
            settlement.gamma_outcome = gamma_outcome
            settlement.gamma_verified = False
            settlement.resolution_status = "mismatch"
            self.db.save_settlement(settlement)
        state = self.db.get_risk_state()
        state.killswitch_halted = True
        state.killswitch_reason = "resolution_mismatch"
        state.killswitch_ts = ts_ms
        state.updated_ts = ts_ms
        self.db.save_risk_state(state)
        self.db.add_event(
            "resolution_mismatch",
            {
                "asset": asset,
                "window_id": window_id,
                "local_outcome": window.outcome.value,
                "gamma_outcome": gamma_outcome.value,
            },
            ts_ms,
        )
        self._cancel_open_working(ts_ms, CancelReason.RISK_KILLSWITCH.value)
        return False

    # -- feed reset / recovery -----------------------------------------------------
    def handle_pm_disconnect(self, ts_ms: int, asset: str | None = None) -> None:
        """Mark Polymarket books stale and cancel working maker orders (feed_reset)."""
        assets = [asset] if asset is not None else list(self.states)
        for name in assets:
            state = self.states[name]
            state.pm_last_ts = {Side.UP: 0, Side.DOWN: 0}
        self.db.add_event(
            "feed_reset",
            {"asset": asset, "reason": "polymarket_disconnect", "ts": ts_ms},
            ts_ms,
        )
        for name in assets:
            order = self.working_by_asset.get(name)
            if order is not None and order.status is OrderStatus.OPEN:
                self.trigger_cancel(order.order_id, ts_ms, CancelReason.FEED_RESET.value)

    def handle_invalid_pm_book(
        self,
        asset: str,
        ts_ms: int,
        token_id: str,
        error: str,
    ) -> None:
        """Mark a failed REST reseed as invalid and fail closed for that asset."""
        state = self.states[asset]
        state.pm_last_ts = {Side.UP: 0, Side.DOWN: 0}
        self.db.add_event(
            "invalid_book",
            {
                "asset": asset,
                "token_id": token_id,
                "error": error,
                "reason": "polymarket_rest_reseed_failed",
            },
            ts_ms,
        )
        order = self.working_by_asset.get(asset)
        if order is not None:
            self._force_cancel(order, ts_ms, CancelReason.FEED_RESET.value)

    def _fetch_recovery_close(self, asset: str, window: Window) -> Decimal | None:
        """Fetch S_end from Binance REST, with a last-known-bookTicker fallback."""
        import httpx

        from turbo_edge.feeds_binance import SYMBOLS

        symbol = SYMBOLS.get(asset)
        if symbol is None:
            return None
        try:
            with httpx.Client(timeout=10.0) as client:
                response = client.get(
                    "https://api.binance.com/api/v3/klines",
                    params={
                        "symbol": symbol,
                        "interval": "1m",
                        "startTime": (window.t_end_ms - 60_000),
                        "limit": 2,
                    },
                )
                response.raise_for_status()
                rows = response.json()
                if isinstance(rows, list):
                    target_open_ms = window.t_end_ms - 60_000
                    for row in rows:
                        if not isinstance(row, list) or len(row) < 5:
                            continue
                        if int(row[0]) == target_open_ms:
                            return Decimal(str(row[4]))
        except Exception as exc:  # noqa: BLE001 - recovery fallback must fail closed
            self.db.add_event(
                "binance_recovery_fetch_error",
                {"asset": asset, "window_id": window.window_id, "error": str(exc)},
                window.t_end_ms,
            )

        try:
            with httpx.Client(timeout=10.0) as client:
                response = client.get(
                    "https://api.binance.com/api/v3/ticker/bookTicker",
                    params={"symbol": symbol},
                )
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict):
                    bid = Decimal(str(payload["bidPrice"]))
                    ask = Decimal(str(payload["askPrice"]))
                    if bid > 0 and ask >= bid:
                        return (bid + ask) / 2
        except Exception:
            pass

        state = self.states[asset]
        return self._mid_at_or_before(state, window.t_end_ms)

    def recover(self, now_ms: int) -> list[str]:
        """Startup reconciliation: preserve latch/positions, cancel phantoms, redeem matured."""
        errors = self.db.reconcile()
        if errors:
            self.integrity_ok = False
            self.db.add_event("ledger_integrity", {"errors": errors}, now_ms)
            return errors
        self.integrity_ok = True
        for order in self.db.working_orders():
            self._force_cancel(order, now_ms, CancelReason.RESTART_RECONCILE.value)
        for order in self.db.unsettled_filled_orders():
            self.filled_unsettled[order.asset] = order
        state = self.db.get_risk_state()
        total = self.db.get_balance().total_equity_usdc
        state, rolled, was_halted = risk.recover(state, total, now_ms)
        self.db.save_risk_state(state)
        self.db.add_event(
            "recovery",
            {
                "was_halted": was_halted,
                "rolled_day": rolled,
                "open_positions": sorted(self.filled_unsettled),
                "total_equity_usdc": total,
            },
            now_ms,
        )
        self._process_matured_redemptions(now_ms)
        for asset, order in list(self.filled_unsettled.items()):
            window = self.db.get_window(order.window_id)
            if window is not None and window.t_end_ms <= now_ms:
                close_price = window.close_price
                recovery_source = "recovery_stored_close"
                if close_price is None:
                    close_price = self._fetch_recovery_close(asset, window)
                    if close_price is not None:
                        window.close_price = close_price
                        window.updated_ts = now_ms
                        self._store_window(window)
                        recovery_source = "recovery_binance_close"
                if window.open_strike is not None and close_price is not None:
                    self.settle_window(
                        asset,
                        window.window_id,
                        now_ms,
                        close_price,
                        recovery_source,
                    )
        return []

    # -- heartbeat and status ------------------------------------------------------
    def status(self, now_ms: int) -> str:
        state = self.db.get_risk_state()
        if state.killswitch_halted:
            return "KILL_SWITCH"
        if now_ms < state.cooldown_until:
            return "COOLDOWN"
        if any(not self._feeds_fresh(self.states[asset], now_ms) for asset in self.states):
            return "FEED_DEGRADED"
        if self.filled_unsettled:
            return "OPEN"
        if self.working_by_asset:
            return "WORKING"
        return "SCANNING"

    def tick(self, now_ms: int, *, force_heartbeat: bool = False) -> str:
        """Runtime tick: drain timers, redeem matured payouts, refresh risk, heartbeat."""
        self.advance_to(now_ms)
        self._process_matured_redemptions(now_ms)
        self._refresh_risk(now_ms)
        status = self.status(now_ms)
        if (
            force_heartbeat
            or self._last_heartbeat_ts is None
            or now_ms - self._last_heartbeat_ts >= 1_000
        ):
            state = self.db.get_risk_state()
            detail = {
                "asset_states": {
                    asset: {
                        "window_id": st.window.window_id if st.window else None,
                        "sigma_ready": st.sigma_1m is not None,
                        "spot_fresh": self._fresh_spot(st, now_ms),
                        "pm_fresh": all(
                            self._fresh_side(st, side, now_ms) for side in (Side.UP, Side.DOWN)
                        ),
                    }
                    for asset, st in self.states.items()
                },
                "cooldown_until": state.cooldown_until,
                "open_positions": sorted(self.filled_unsettled),
                "working_orders": sorted(self.working_by_asset),
                "integrity_ok": self.integrity_ok,
            }
            self.db.set_heartbeat(
                Heartbeat(
                    ts=now_ms,
                    pid=self.pid,
                    status=status,
                    detail_json=json.dumps(detail, sort_keys=True),
                )
            )
            self._last_heartbeat_ts = now_ms
        return status


def _universe() -> tuple[str, ...]:
    from turbo_edge.money import ASSETS

    return ASSETS


def _order_cost(shares: int, limit_price: Decimal, asset: str) -> int:
    return principal_usdc(shares, limit_price) + taker_fee_usdc(shares, limit_price, asset)
