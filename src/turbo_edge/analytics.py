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
    HARD_CUTOFF_SECONDS,
    PACE_FRESH_MIN_SETTLEMENTS,
    PACE_FRESH_MS,
    PACE_TARGET_TRADES_PER_HOUR,
    STAGE_EARLY_MS,
    STAGE_LOCK_MS,
    WINDOW_LOCK_MIN_Z,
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
        "gamma_outcome": settlement.gamma_outcome.value if settlement.gamma_outcome else None,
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


STARTING_EQUITY_USDC = 40_000_000
KILL_SWITCH_FLOOR_USDC = 30_000_000


def _fmt_usdc_micro(value: int) -> str:
    sign = "-" if value < 0 else ""
    abs_value = abs(int(value))
    whole, frac = divmod(abs_value, 1_000_000)
    return f"{sign}${whole}.{frac:06d}"


def window_countdown_ms(now_ms: int, t_end_ms: int) -> int:
    return max(0, int(t_end_ms) - int(now_ms))


def format_countdown_mmss(ms: int) -> str:
    total = max(0, int(ms) // 1000)
    minutes, seconds = divmod(total, 60)
    return f"{minutes:02d}:{seconds:02d}"


def stage_for_elapsed(elapsed_ms: int) -> str:
    if elapsed_ms < 0:
        return "PRE-WINDOW"
    if STAGE_EARLY_MS[0] <= elapsed_ms <= STAGE_EARLY_MS[1]:
        return "STAGE 1: EARLY [30s–390s]"
    if STAGE_LOCK_MS[0] <= elapsed_ms <= STAGE_LOCK_MS[1]:
        return "STAGE 2: LOCK [420s–855s]"
    if elapsed_ms >= HARD_CUTOFF_SECONDS * 1000:
        return "HARD CUTOFF [870s+]"
    if elapsed_ms < STAGE_EARLY_MS[0]:
        return "WARMUP [0s–30s]"
    return "MID-GAP [390s–420s]"


def active_window_map(windows: list[Any], now_ms: int) -> dict[str, Any]:
    by_asset: dict[str, Any] = {}
    for window in windows:
        if window.t_start_ms <= now_ms < window.t_end_ms:
            current = by_asset.get(window.asset)
            if current is None or window.t_start > current.t_start:
                by_asset[window.asset] = window
    if by_asset:
        return by_asset
    # fallback: latest window per asset
    for window in windows:
        current = by_asset.get(window.asset)
        if current is None or window.t_start > current.t_start:
            by_asset[window.asset] = window
    return by_asset


def _latest_snapshot_for_asset_window(orders: list[Any], asset: str, window_id: str | None) -> dict[str, Any]:
    for order in orders:
        if order.asset != asset:
            continue
        if window_id is not None and order.window_id != window_id:
            continue
        snap = getattr(order, "signal_snapshot", None)
        if isinstance(snap, dict) and snap:
            return snap
    for order in orders:
        if order.asset == asset and isinstance(getattr(order, "signal_snapshot", None), dict):
            return order.signal_snapshot
    return {}


def _streak_for_asset(recent_windows: list[Any], asset: str) -> tuple[int, str]:
    outcomes: list[str] = []
    for window in recent_windows:
        if window.asset != asset or window.outcome is None:
            continue
        outcomes.append(window.outcome.value)
    if not outcomes:
        return 0, "FLAT"
    direction = outcomes[0]
    count = 0
    for outcome in outcomes:
        if outcome == direction:
            count += 1
        else:
            break
    return count, direction


def _slot_status(asset: str, stage: str, working_orders: list[dict[str, Any]], open_positions: list[dict[str, Any]]) -> str:
    for order in open_positions:
        if order.get("asset") == asset and order.get("stage") == stage:
            return "OPEN"
    for order in working_orders:
        if order.get("asset") == asset and order.get("stage") == stage:
            status = order.get("status")
            if status in {"CREATED", "IN_FLIGHT", "OPEN", "CANCEL_PENDING"}:
                return "WORKING"
    return "FLAT"


def _safe_decimal_text(value: Any) -> str | None:
    if value is None:
        return None
    try:
        from decimal import Decimal
        return str(Decimal(str(value)))
    except Exception:
        return str(value)


def _pct_delta(spot: Any, strike: Any) -> float | None:
    try:
        from decimal import Decimal
        s = Decimal(str(spot))
        k = Decimal(str(strike))
        if k == 0:
            return None
        return float(((s / k) - Decimal("1")) * Decimal("100"))
    except Exception:
        return None


def _z_score_from_snapshot(snapshot: dict[str, Any]) -> float | None:
    for key in ("z",):
        value = snapshot.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except Exception:
            return None
    return None


def _spread_from_snapshot(snapshot: dict[str, Any]) -> str:
    bid = snapshot.get("best_bid")
    ask = snapshot.get("favored_ask")
    if bid is None or ask is None:
        return "—"
    try:
        from decimal import Decimal
        return str(Decimal(str(ask)) - Decimal(str(bid)))
    except Exception:
        return "—"


def build_asset_radar(
    *,
    windows: list[Any],
    orders: list[Any],
    working_orders: list[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    now_ms: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    active = active_window_map(windows, now_ms)
    # Use recent resolved windows for streaks (most recent first)
    recent = sorted(
        [w for w in windows if w.outcome is not None],
        key=lambda w: (w.t_end, w.asset),
        reverse=True,
    )
    reference = None
    for asset in ASSETS:
        if asset in active:
            reference = active[asset]
            break
    if reference is None and windows:
        reference = sorted(windows, key=lambda w: w.t_end, reverse=True)[0]

    if reference is None:
        window_meta = {
            "window_id": None,
            "countdown_ms": 0,
            "countdown": "00:00",
            "stage": "NO WINDOW",
            "t_start": None,
            "t_end": None,
        }
    else:
        countdown = window_countdown_ms(now_ms, reference.t_end_ms)
        elapsed = now_ms - reference.t_start_ms
        window_meta = {
            "window_id": reference.window_id,
            "countdown_ms": countdown,
            "countdown": format_countdown_mmss(countdown),
            "stage": stage_for_elapsed(elapsed),
            "t_start": reference.t_start,
            "t_end": reference.t_end,
        }

    rows: list[dict[str, Any]] = []
    for asset in ASSETS:
        window = active.get(asset)
        snap = _latest_snapshot_for_asset_window(orders, asset, window.window_id if window else None)
        spot = snap.get("mid") or snap.get("s0")
        strike = window.open_strike if window else None
        delta = _pct_delta(spot, strike) if spot is not None and strike is not None else None
        z = _z_score_from_snapshot(snap)
        streak_count, streak_dir = _streak_for_asset(recent, asset)
        rows.append({
            "asset": asset,
            "window_id": window.window_id if window else None,
            "spot": _safe_decimal_text(spot),
            "strike": _safe_decimal_text(strike),
            "delta_pct": delta,
            "z": z,
            "z_threshold": WINDOW_LOCK_MIN_Z,
            "streak_count": streak_count,
            "streak_dir": streak_dir,
            "up_bid": _safe_decimal_text(snap.get("best_bid")) if snap.get("side") == "Up" else None,
            "up_ask": _safe_decimal_text(snap.get("favored_ask")) if snap.get("side") == "Up" else None,
            "down_bid": _safe_decimal_text(snap.get("best_bid")) if snap.get("side") == "Down" else None,
            "down_ask": _safe_decimal_text(snap.get("favored_ask")) if snap.get("side") == "Down" else None,
            "spread": _spread_from_snapshot(snap),
            "slot_early": _slot_status(asset, "stage_early", working_orders, open_positions),
            "slot_lock": _slot_status(asset, "stage_lock", working_orders, open_positions),
            "snapshot_ts": snap.get("elapsed_sec"),
        })
    return window_meta, rows


def pending_redemption_rows(settlements: list[Any], now_ms: int) -> list[dict[str, Any]]:
    rows = []
    for s in settlements:
        if s.payout_usdc <= 0 or s.redeemed_ts is not None or s.unlock_at is None:
            continue
        remaining_ms = max(0, int(s.unlock_at) - now_ms)
        rows.append({
            "order_id": s.order_id,
            "asset": s.asset,
            "window_id": s.window_id,
            "strategy": s.strategy.value,
            "side": s.side.value,
            "shares": s.shares,
            "payout_usdc": s.payout_usdc,
            "payout": _fmt_usdc_micro(s.payout_usdc),
            "unlock_at": s.unlock_at,
            "remaining_ms": remaining_ms,
            "remaining_sec": int(remaining_ms // 1000),
            "resolution_status": s.resolution_status,
        })
    rows.sort(key=lambda r: (r["unlock_at"], r["order_id"]))
    return rows


def strategy_performance_rows(settlements: list[Any]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for name in STRATEGIES:
        buckets[name] = {"strategy": name, "trades": 0, "wins": 0, "losses": 0, "gross_pnl_usdc": 0, "fees_usdc": 0, "net_pnl_usdc": 0}
    for s in settlements:
        b = buckets.setdefault(s.strategy.value, {"strategy": s.strategy.value, "trades": 0, "wins": 0, "losses": 0, "gross_pnl_usdc": 0, "fees_usdc": 0, "net_pnl_usdc": 0})
        b["trades"] += 1
        b["wins"] += 1 if s.won else 0
        b["losses"] += 0 if s.won else 1
        b["gross_pnl_usdc"] += int(s.payout_usdc) - int(s.cost_basis_usdc)
        b["fees_usdc"] += int(s.fee_usdc)
        b["net_pnl_usdc"] += int(s.pnl_net_usdc)
    rows = []
    for name in STRATEGIES:
        b = buckets[name]
        trades = b["trades"]
        rows.append({
            **b,
            "win_rate": (b["wins"] / trades) if trades else 0.0,
            "gross_pnl": _fmt_usdc_micro(b["gross_pnl_usdc"]),
            "fees": _fmt_usdc_micro(b["fees_usdc"]),
            "net_pnl": _fmt_usdc_micro(b["net_pnl_usdc"]),
        })
    return rows


def asset_performance_rows(settlements: list[Any]) -> list[dict[str, Any]]:
    buckets = {asset: {"asset": asset, "trades": 0, "wins": 0, "losses": 0, "gross_pnl_usdc": 0, "fees_usdc": 0, "net_pnl_usdc": 0} for asset in ASSETS}
    for s in settlements:
        b = buckets.setdefault(s.asset, {"asset": s.asset, "trades": 0, "wins": 0, "losses": 0, "gross_pnl_usdc": 0, "fees_usdc": 0, "net_pnl_usdc": 0})
        b["trades"] += 1
        b["wins"] += 1 if s.won else 0
        b["losses"] += 0 if s.won else 1
        b["gross_pnl_usdc"] += int(s.payout_usdc) - int(s.cost_basis_usdc)
        b["fees_usdc"] += int(s.fee_usdc)
        b["net_pnl_usdc"] += int(s.pnl_net_usdc)
    rows = []
    for asset in ASSETS:
        b = buckets[asset]
        trades = b["trades"]
        rows.append({
            **b,
            "win_rate": (b["wins"] / trades) if trades else 0.0,
            "gross_pnl": _fmt_usdc_micro(b["gross_pnl_usdc"]),
            "fees": _fmt_usdc_micro(b["fees_usdc"]),
            "net_pnl": _fmt_usdc_micro(b["net_pnl_usdc"]),
        })
    return rows


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * pct
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return int(round(ordered[f] + (ordered[c] - ordered[f]) * (k - f)))


def latency_summary(orders: list[Any]) -> dict[str, Any]:
    submit: list[int] = []
    cancel: list[int] = []
    for o in orders:
        if o.arrival_ts is not None and o.signal_ts is not None and o.arrival_ts >= o.signal_ts:
            submit.append(int(o.arrival_ts - o.signal_ts))
        if o.cancel_arrival_ts is not None and o.cancel_signal_ts is not None and o.cancel_arrival_ts >= o.cancel_signal_ts:
            cancel.append(int(o.cancel_arrival_ts - o.cancel_signal_ts))
    return {
        "submit_count": len(submit),
        "cancel_count": len(cancel),
        "submit_p50_ms": _percentile(submit, 0.50),
        "submit_p95_ms": _percentile(submit, 0.95),
        "cancel_p50_ms": _percentile(cancel, 0.50),
        "cancel_p95_ms": _percentile(cancel, 0.95),
        "submit_target_p95_ms": 260,
        "cancel_target_p95_ms": 220,
    }


def resolution_audit_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for event in events:
        if event.get("kind") != "resolution_reconciled":
            continue
        payload = event.get("payload") or {}
        rows.append({
            "ts": event.get("ts"),
            "asset": payload.get("asset"),
            "window_id": payload.get("window_id"),
            "local_outcome": payload.get("local_outcome"),
            "gamma_outcome": payload.get("gamma_outcome"),
            "abs_log_move": payload.get("abs_log_move"),
            "threshold": payload.get("threshold"),
            "severity": payload.get("severity"),
        })
    return rows


def build_command_center_context(
    db_path: str | Path | Database,
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    owns_db = not isinstance(db_path, Database)
    db = Database(db_path, readonly=True) if owns_db else db_path
    try:
        metrics = compute_metrics(db, now_ms=now)
        windows = db.list_windows(limit=500)
        all_orders = db.list_orders(limit=500)
        all_settlements = db.list_settlements(limit=1000)
        events = db.list_events(limit=200)
        reconcile_errors = db.reconcile()
        window_meta, radar_rows = build_asset_radar(
            windows=windows,
            orders=all_orders,
            working_orders=metrics["working_orders"],
            open_positions=metrics["open_positions"],
            now_ms=now,
        )
        redemption_rows = pending_redemption_rows(all_settlements, now)
        strat_rows = strategy_performance_rows(all_settlements)
        asset_rows = asset_performance_rows(all_settlements)
        latency = latency_summary(all_orders)
        audit_rows = resolution_audit_rows(events)
        balance = metrics["balance"]
        total = int(balance["total_equity_usdc"])
        pnl = total - STARTING_EQUITY_USDC
        pnl_pct = (pnl / STARTING_EQUITY_USDC * 100.0) if STARTING_EQUITY_USDC else 0.0
        kill_buffer = total - KILL_SWITCH_FLOOR_USDC
        feed_detail = metrics.get("feed_detail") or {}
        binance_fresh = bool(feed_detail) and all(bool(v.get("spot_fresh")) for v in feed_detail.values() if isinstance(v, dict))
        pm_fresh = bool(feed_detail) and all(bool(v.get("pm_fresh")) for v in feed_detail.values() if isinstance(v, dict))
        gamma_errors_recent = [e for e in events if e.get("kind") == "gamma_resolution_error"]
        gamma_fresh = len(gamma_errors_recent) == 0
        # also consider heartbeat freshness
        if metrics.get("heartbeat") is None:
            binance_fresh = False
            pm_fresh = False
            gamma_fresh = False
        context = {
            "metrics": metrics,
            "now_ms": now,
            "window_meta": window_meta,
            "radar_rows": radar_rows,
            "redemption_rows": redemption_rows,
            "strategy_rows": strat_rows,
            "asset_rows": asset_rows,
            "latency": latency,
            "audit_rows": audit_rows,
            "reconcile_errors": reconcile_errors,
            "events": events,
            "balance": balance,
            "total_equity_usdc": total,
            "pnl_usdc": pnl,
            "pnl_pct": pnl_pct,
            "kill_buffer_usdc": kill_buffer,
            "feed_health": {
                "binance_ws": binance_fresh,
                "polymarket_clob": pm_fresh,
                "gamma_api": gamma_fresh,
            },
        }
        return context
    finally:
        if owns_db:
            db.close()
