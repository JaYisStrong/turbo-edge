"""Read-only analytics and metric SQL shared by the dashboard and report CLI."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from turbo_edge.db import Database
from turbo_edge.domain import Strategy
from turbo_edge.money import ASSETS
from turbo_edge.strategy import (
    PACE_FRESH_MIN_SETTLEMENTS,
    PACE_FRESH_MS,
    PACE_TARGET_TRADES_PER_HOUR,
    compute_pace_boost,
    pace_trades_per_hour,
)

TRAILING_MS = 86_400_000
TARGET_SETTLED_24H = 300
TARGET_TRADES_PER_HOUR = 13.5
TARGET_WINDOWS_24H = 480
CASH_LAG_REASONS = ("insufficient_settled_cash", "insufficient_settled_cash_at_arrival")
HEARTBEAT_OFFLINE_MS = 10_000
STRATEGIES = tuple(strategy.value for strategy in Strategy)


def _strategy_defaults() -> dict[str, dict[str, float | int]]:
    return {
        strategy: {
            "trades": 0,
            "wins": 0,
            "win_rate": 0.0,
            "fees_usdc": 0,
            "payout_usdc": 0,
            "cost_basis_usdc": 0,
            "pnl_net_usdc": 0,
        }
        for strategy in STRATEGIES
    }


def _pnl_by_strategy(
    conn: Any, *, since: int | None, now_ms: int | None
) -> dict[str, dict[str, float | int]]:
    result = _strategy_defaults()
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("closed_ts > ?")
        params.append(since)
    if now_ms is not None:
        clauses.append("closed_ts <= ?")
        params.append(now_ms)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT strategy,
               COUNT(*) AS trades,
               COALESCE(SUM(won), 0) AS wins,
               COALESCE(SUM(fee_usdc), 0) AS fees_usdc,
               COALESCE(SUM(payout_usdc), 0) AS payout_usdc,
               COALESCE(SUM(cost_basis_usdc), 0) AS cost_basis_usdc,
               COALESCE(SUM(pnl_net), 0) AS pnl_net_usdc
        FROM settlements{where}
        GROUP BY strategy
        """,
        tuple(params),
    ).fetchall()
    for row in rows:
        strategy = row["strategy"]
        trades = int(row["trades"])
        wins = int(row["wins"])
        result[strategy] = {
            "trades": trades,
            "wins": wins,
            "win_rate": (wins / trades) if trades else 0.0,
            "fees_usdc": int(row["fees_usdc"]),
            "payout_usdc": int(row["payout_usdc"]),
            "cost_basis_usdc": int(row["cost_basis_usdc"]),
            "pnl_net_usdc": int(row["pnl_net_usdc"]),
        }
    return result


def _cash_lag(conn: Any, since: int, now_ms: int) -> dict[str, Any]:
    in_clause = ",".join("?" for _ in CASH_LAG_REASONS)
    rows = conn.execute(
        f"""
        SELECT strategy, asset, COUNT(*) AS count, COALESCE(SUM(order_cost_usdc), 0) AS notional
        FROM orders
        WHERE status = 'REJECTED' AND reject_reason IN ({in_clause})
          AND signal_ts > ? AND signal_ts <= ?
        GROUP BY strategy, asset
        """,
        (*CASH_LAG_REASONS, since, now_ms),
    ).fetchall()
    by_strategy = {
        strategy: {"count": 0, "blocked_notional_usdc": 0} for strategy in STRATEGIES
    }
    by_asset = {asset: {"count": 0, "blocked_notional_usdc": 0} for asset in ASSETS}
    total_count = 0
    total_notional = 0
    for row in rows:
        count = int(row["count"])
        notional = int(row["notional"])
        total_count += count
        total_notional += notional
        if row["strategy"] in by_strategy:
            by_strategy[row["strategy"]]["count"] += count
            by_strategy[row["strategy"]]["blocked_notional_usdc"] += notional
        if row["asset"] in by_asset:
            by_asset[row["asset"]]["count"] += count
            by_asset[row["asset"]]["blocked_notional_usdc"] += notional
    return {
        "count": total_count,
        "blocked_notional_usdc": total_notional,
        "by_strategy": by_strategy,
        "by_asset": by_asset,
    }


def _heartbeat_metrics(heartbeat: dict[str, Any] | None, now_ms: int) -> dict[str, Any]:
    if heartbeat is None:
        return {
            "heartbeat": None,
            "heartbeat_age_ms": None,
            "heartbeat_status": "OFFLINE",
            "heartbeat_status_raw": None,
            "feeds_fresh": False,
            "feed_detail": {},
        }
    age = max(0, now_ms - int(heartbeat["ts"]))
    raw_status = heartbeat["status"]
    offline = age > HEARTBEAT_OFFLINE_MS
    try:
        detail = json.loads(heartbeat.get("detail_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        detail = {}
    asset_states = detail.get("asset_states") if isinstance(detail, dict) else None
    feeds_fresh = False
    if isinstance(asset_states, dict) and asset_states:
        feeds_fresh = all(
            bool(state.get("spot_fresh")) and bool(state.get("pm_fresh"))
            for state in asset_states.values()
            if isinstance(state, dict)
        )
    return {
        "heartbeat": heartbeat,
        "heartbeat_age_ms": age,
        "heartbeat_status": "OFFLINE" if offline else raw_status,
        "heartbeat_status_raw": raw_status,
        "feeds_fresh": feeds_fresh and not offline,
        "feed_detail": asset_states if isinstance(asset_states, dict) else {},
    }


def _heartbeat_row(db: Database) -> dict[str, Any] | None:
    heartbeat = db.get_heartbeat()
    if heartbeat is None:
        return None
    return {
        "ts": heartbeat.ts,
        "pid": heartbeat.pid,
        "status": heartbeat.status,
        "detail_json": heartbeat.detail_json,
    }


def _order_dict(order: Any) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "window_id": order.window_id,
        "asset": order.asset,
        "stage": order.stage.value,
        "strategy": order.strategy.value,
        "side": order.side.value,
        "intent_role": order.intent_role.value,
        "role": order.role.value if order.role else None,
        "limit_price": str(order.limit_price),
        "fill_price": str(order.fill_price) if order.fill_price is not None else None,
        "shares": order.shares,
        "requested_shares": order.requested_shares,
        "principal_usdc": order.principal_usdc,
        "fee_usdc": order.fee_usdc,
        "order_cost_usdc": order.order_cost_usdc,
        "signal_ts": order.signal_ts,
        "arrival_ts": order.arrival_ts,
        "fill_ts": order.fill_ts,
        "terminal_ts": order.terminal_ts,
        "status": order.status.value,
        "reject_reason": order.reject_reason,
        "cancel_reason": order.cancel_reason,
        "queue_ahead": order.queue_ahead,
        "timeout_ts": order.timeout_ts,
    }


def _settlement_dict(settlement: Any) -> dict[str, Any]:
    return {
        "order_id": settlement.order_id,
        "window_id": settlement.window_id,
        "asset": settlement.asset,
        "stage": settlement.stage.value,
        "strategy": settlement.strategy.value,
        "side": settlement.side.value,
        "shares": settlement.shares,
        "cost_basis_usdc": settlement.cost_basis_usdc,
        "fee_usdc": settlement.fee_usdc,
        "payout_usdc": settlement.payout_usdc,
        "pnl_net_usdc": settlement.pnl_net_usdc,
        "won": settlement.won,
        "closed_ts": settlement.closed_ts,
        "unlock_at": settlement.unlock_at,
        "redeemed_ts": settlement.redeemed_ts,
        "settlement_lag_sec": settlement.settlement_lag_sec,
        "resolution_source": settlement.resolution_source,
        "gamma_verified": settlement.gamma_verified,
        "resolution_status": settlement.resolution_status,
    }


def compute_metrics(
    db_path: str | Path | Database,
    *,
    now_ms: int | None = None,
    window_ms: int = TRAILING_MS,
) -> dict[str, Any]:
    """Compute dashboard/report metrics using a read-only connection."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    since = now - int(window_ms)
    owns_db = not isinstance(db_path, Database)
    db = Database(db_path, readonly=True) if owns_db else db_path
    try:
        conn = db.conn
        balance = db.get_balance()
        risk_state = db.get_risk_state()
        heartbeat_raw = _heartbeat_row(db)
        heartbeat = _heartbeat_metrics(heartbeat_raw, now)
        settled_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM settlements WHERE closed_ts > ? AND closed_ts <= ?",
            (since, now),
        ).fetchone()
        settled_in_window = int(settled_rows["n"])
        distinct_row = conn.execute(
            "SELECT COUNT(*) AS n FROM ("
            " SELECT DISTINCT window_id, asset FROM settlements"
            " WHERE closed_ts > ? AND closed_ts <= ?)",
            (since, now),
        ).fetchone()
        distinct_windows = int(distinct_row["n"])
        hours = max(window_ms / 3_600_000.0, 1e-9)
        trades_per_hour = settled_in_window / hours
        target_progress = settled_in_window / TARGET_SETTLED_24H
        conversion = distinct_windows / TARGET_WINDOWS_24H
        cash_lag = _cash_lag(conn, since, now)
        pnl_24h = _pnl_by_strategy(conn, since=since, now_ms=now)
        pnl_all = _pnl_by_strategy(conn, since=None, now_ms=None)
        initialized_ts = db.get_initialized_ts()
        if initialized_ts is None:
            initialized_ts = now
        pace_total, pace_trailing = db.pace_counts(now)
        pace_boost = compute_pace_boost(
            initialized_ts=initialized_ts,
            now_ms=now,
            total_settlements=pace_total,
            trailing_settlements=pace_trailing,
        )
        pace_status = {
            "boost_active": pace_boost,
            "initialized_ts": initialized_ts,
            "trailing_3h_settled": pace_trailing,
            "trailing_trades_per_hour": pace_trades_per_hour(pace_trailing),
            "target_trades_per_hour": PACE_TARGET_TRADES_PER_HOUR,
            "fresh_bootstrap": (
                now - initialized_ts < PACE_FRESH_MS
                or pace_total < PACE_FRESH_MIN_SETTLEMENTS
            ),
        }
        ledger_rows = [
            {
                "seq": int(row["seq"]),
                "ts": int(row["ts"]),
                "available_usdc": int(row["available_usdc"]),
                "reserved_usdc": int(row["reserved_usdc"]),
                "locked_open_usdc": int(row["locked_open_usdc"]),
                "pending_redemption_usdc": int(row["pending_redemption_usdc"]),
                "total_equity_usdc": int(row["total_equity"]),
                "reason": row["reason"],
            }
            for row in conn.execute(
                "SELECT * FROM account_ledger ORDER BY seq DESC LIMIT 120"
            ).fetchall()
        ]
        ledger_rows.reverse()
        events = []
        for row in conn.execute(
            "SELECT * FROM system_events ORDER BY id DESC LIMIT 30"
        ).fetchall():
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError):
                payload = {}
            events.append({"id": int(row["id"]), "ts": int(row["ts"]), "kind": row["kind"], "payload": payload})
        mode_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'mode'"
        ).fetchone()
        open_orders = db.unsettled_filled_orders()
        working_orders = db.working_orders()
        recent_orders = db.list_orders(limit=25)
        recent_settlements = db.list_settlements(limit=25)
        all_rows = [s for s in db.list_settlements(limit=1_000_000) if s.closed_ts <= now]
        metrics: dict[str, Any] = {
            "now_ms": now,
            "window_ms": int(window_ms),
            "since_ms": since,
            "mode": mode_row["value"] if mode_row else "paper",
            "paper_mode": (mode_row["value"] if mode_row else "paper") == "paper",
            "balance": balance.as_dict(),
            "total_equity_usdc": balance.total_equity_usdc,
            "equity_curve": ledger_rows,
            "risk": {
                "day_utc": risk_state.day_utc,
                "day_anchor_equity_usdc": risk_state.day_anchor_equity_usdc,
                "floor_equity_usdc": risk_state.day_anchor_equity_usdc - 10_000_000,
                "killswitch_halted": risk_state.killswitch_halted,
                "killswitch_reason": risk_state.killswitch_reason,
                "killswitch_ts": risk_state.killswitch_ts,
                "loss_streak": risk_state.loss_streak,
                "cooldown_until": risk_state.cooldown_until,
                "cooldown_remaining_ms": max(0, risk_state.cooldown_until - now),
                "cooldown_active": now < risk_state.cooldown_until,
                "last_settlement_ts": risk_state.last_settlement_ts,
                "streak_cooldowns": dict(risk_state.streak_cooldowns),
            },
            **heartbeat,
            "settled_24h": settled_in_window,
            "settled_in_window": settled_in_window,
            "all_time_settled": len(all_rows),
            "trades_per_hour": trades_per_hour,
            "target_trades_per_hour": TARGET_TRADES_PER_HOUR,
            "target_settled_24h": TARGET_SETTLED_24H,
            "target_progress": target_progress,
            "distinct_settled_windows_24h": distinct_windows,
            "window_conversion_24h": conversion,
            "cash_lag": cash_lag,
            "pace": pace_status,
            "pnl_by_strategy_24h": pnl_24h,
            "pnl_by_strategy_all_time": pnl_all,
            "recent_orders": [_order_dict(order) for order in recent_orders],
            "working_orders": [_order_dict(order) for order in working_orders],
            "open_positions": [_order_dict(order) for order in open_orders],
            "recent_settlements": [_settlement_dict(item) for item in recent_settlements],
            "recent_events": events,
            "counts": {
                "orders": len(db.list_orders(limit=1_000_000)),
                "settlements": len(all_rows),
                "working_orders": len(working_orders),
                "open_positions": len(open_orders),
            },
        }
        return metrics
    finally:
        if owns_db:
            db.close()


def generate_report(
    db_path: str | Path, *, since_hours: float = 24.0, now_ms: int | None = None
) -> dict[str, Any]:
    if since_hours <= 0:
        raise ValueError("since_hours must be positive")
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    metrics = compute_metrics(db_path, now_ms=now, window_ms=int(since_hours * 3_600_000))
    metrics["since_hours"] = float(since_hours)
    return metrics
