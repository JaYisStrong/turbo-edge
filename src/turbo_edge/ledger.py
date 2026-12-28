"""Append-only balance transitions over integer micro-USDC buckets.

Callers wrap each high-level transition in ``db.transaction()``. Every transition
validates bucket non-negativity, appends a ledger snapshot, and lets callers reconcile
against open orders and unsettled positions via ``db.reconcile()``.

Buckets: available + reserved + locked_open + pending_redemption = total_equity.
Fees are expensed at fill (total equity drops when a taker fee is paid).
"""

from __future__ import annotations

from turbo_edge.db import Database
from turbo_edge.domain import Balance


class LedgerError(RuntimeError):
    """Invalid balance transition."""


def _check_positive(amount: int, name: str) -> None:
    if amount <= 0:
        raise LedgerError(f"{name} must be positive")


def reserve_funds(
    db: Database,
    amount_usdc: int,
    *,
    ts: int,
    ref_id: str,
    reason: str = "reserve",
) -> Balance:
    """Move settled cash into the reserved bucket for a newly created order."""
    _check_positive(amount_usdc, "reserve amount")
    before = db.get_balance()
    if before.available_usdc < amount_usdc:
        raise LedgerError(
            f"insufficient settled cash: need {amount_usdc}, available {before.available_usdc}"
        )
    after = Balance(
        before.available_usdc - amount_usdc,
        before.reserved_usdc + amount_usdc,
        before.locked_open_usdc,
        before.pending_redemption_usdc,
    )
    db.append_ledger(after, ts=ts, reason=reason, ref_id=ref_id)
    return after


def release_funds(
    db: Database,
    amount_usdc: int,
    *,
    ts: int,
    ref_id: str,
    reason: str = "reserve_release",
) -> Balance:
    """Return an unfilled order's reserve to available cash."""
    _check_positive(amount_usdc, "release amount")
    before = db.get_balance()
    if before.reserved_usdc < amount_usdc:
        raise LedgerError(
            f"reserved underflow: release {amount_usdc}, reserved {before.reserved_usdc}"
        )
    after = Balance(
        before.available_usdc + amount_usdc,
        before.reserved_usdc - amount_usdc,
        before.locked_open_usdc,
        before.pending_redemption_usdc,
    )
    db.append_ledger(after, ts=ts, reason=reason, ref_id=ref_id)
    return after


def fill_funds(
    db: Database,
    *,
    order_cost_usdc: int,
    principal_usdc: int,
    fee_usdc: int,
    ts: int,
    ref_id: str,
) -> Balance:
    """Settle a fill: consume reserve, lock cost basis, expense fees, release excess."""
    _check_positive(order_cost_usdc, "order cost")
    if principal_usdc <= 0:
        raise LedgerError("fill principal must be positive")
    if fee_usdc < 0:
        raise LedgerError("fee cannot be negative")
    excess = order_cost_usdc - principal_usdc - fee_usdc
    if excess < 0:
        raise LedgerError(
            f"fill exceeds order reserve: principal={principal_usdc} fee={fee_usdc} "
            f"reserve={order_cost_usdc}"
        )
    before = db.get_balance()
    if before.reserved_usdc < order_cost_usdc:
        raise LedgerError(
            f"reserved underflow at fill: need {order_cost_usdc}, reserved {before.reserved_usdc}"
        )
    after = Balance(
        before.available_usdc + excess,
        before.reserved_usdc - order_cost_usdc,
        before.locked_open_usdc + principal_usdc,
        before.pending_redemption_usdc,
    )
    db.append_ledger(after, ts=ts, reason="fill", ref_id=ref_id)
    return after


def settle_position(
    db: Database,
    *,
    principal_usdc: int,
    payout_usdc: int,
    ts: int,
    ref_id: str,
) -> Balance:
    """Close an open position: remove locked principal and credit win payout to pending."""
    _check_positive(principal_usdc, "principal")
    if payout_usdc < 0:
        raise LedgerError("payout cannot be negative")
    before = db.get_balance()
    if before.locked_open_usdc < principal_usdc:
        raise LedgerError(
            f"locked underflow at settlement: need {principal_usdc}, locked {before.locked_open_usdc}"
        )
    after = Balance(
        before.available_usdc,
        before.reserved_usdc,
        before.locked_open_usdc - principal_usdc,
        before.pending_redemption_usdc + payout_usdc,
    )
    db.append_ledger(after, ts=ts, reason="settlement", ref_id=ref_id)
    return after


def reconcile_settlement_payout(
    db: Database,
    *,
    previous_payout_usdc: int,
    previous_redeemed: bool,
    new_payout_usdc: int,
    ts: int,
    ref_id: str,
) -> Balance:
    """Replace a provisional settlement payout after Gamma reconciliation.

    Removes the previous payout from pending (or available if already redeemed) and
    credits the corrected payout to pending redemption.
    """
    if previous_payout_usdc < 0:
        raise LedgerError("previous payout cannot be negative")
    if new_payout_usdc < 0:
        raise LedgerError("payout cannot be negative")
    before = db.get_balance()
    available = before.available_usdc
    pending = before.pending_redemption_usdc
    if previous_payout_usdc > 0:
        if previous_redeemed:
            if available < previous_payout_usdc:
                raise LedgerError(
                    f"available underflow at reconciliation: need {previous_payout_usdc}, "
                    f"available {available}"
                )
            available -= previous_payout_usdc
        else:
            if pending < previous_payout_usdc:
                raise LedgerError(
                    f"pending underflow at reconciliation: need {previous_payout_usdc}, "
                    f"pending {pending}"
                )
            pending -= previous_payout_usdc
    pending += new_payout_usdc
    after = Balance(available, before.reserved_usdc, before.locked_open_usdc, pending)
    db.append_ledger(after, ts=ts, reason="resolution_reconcile", ref_id=ref_id)
    return after


def redeem_payout(
    db: Database,
    *,
    payout_usdc: int,
    ts: int,
    ref_id: str,
    reason: str = "redemption",
) -> Balance:
    """Move matured pending winnings into available settled cash."""
    _check_positive(payout_usdc, "payout")
    before = db.get_balance()
    if before.pending_redemption_usdc < payout_usdc:
        raise LedgerError(
            f"pending underflow at redemption: need {payout_usdc}, "
            f"pending {before.pending_redemption_usdc}"
        )
    after = Balance(
        before.available_usdc + payout_usdc,
        before.reserved_usdc,
        before.locked_open_usdc,
        before.pending_redemption_usdc - payout_usdc,
    )
    db.append_ledger(after, ts=ts, reason=reason, ref_id=ref_id)
    return after


def snapshot_after_reset(
    db: Database,
    balance: Balance,
    *,
    ts: int,
    ref_id: str,
    reason: str = "killswitch_reset",
) -> None:
    """Append an unchanged balance snapshot to timestamp the operator reset."""
    db.append_ledger(balance, ts=ts, reason=reason, ref_id=ref_id)
