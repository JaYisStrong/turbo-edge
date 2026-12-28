"""SQLite persistence: WAL schema, transactions, and row mapping."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from turbo_edge.domain import (
    Balance,
    Heartbeat,
    Order,
    OrderStatus,
    RiskState,
    Role,
    Settlement,
    Side,
    Stage,
    Strategy,
    Window,
)
from turbo_edge.money import price_to_ticks, ticks_to_price

SCHEMA_VERSION = "2"
NON_TERMINAL = tuple(s.value for s in OrderStatus if s.value in {"CREATED", "IN_FLIGHT", "OPEN", "CANCEL_PENDING"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    available_usdc INTEGER NOT NULL CHECK (available_usdc >= 0),
    reserved_usdc INTEGER NOT NULL CHECK (reserved_usdc >= 0),
    locked_open_usdc INTEGER NOT NULL CHECK (locked_open_usdc >= 0),
    pending_redemption_usdc INTEGER NOT NULL CHECK (pending_redemption_usdc >= 0),
    total_equity INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ref_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_ledger_ts ON account_ledger(ts);

CREATE TABLE IF NOT EXISTS windows (
    window_id TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    t_start INTEGER NOT NULL,
    t_end INTEGER NOT NULL,
    slug TEXT NOT NULL,
    up_token_id TEXT,
    down_token_id TEXT,
    open_strike TEXT,
    close_price TEXT,
    outcome TEXT,
    gamma_outcome TEXT,
    resolution_status TEXT NOT NULL DEFAULT 'pending',
    strike_source TEXT,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL,
    UNIQUE (asset, t_start)
);
CREATE INDEX IF NOT EXISTS ix_windows_asset_start ON windows(asset, t_start);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    window_id TEXT NOT NULL,
    asset TEXT NOT NULL,
    stage TEXT NOT NULL,
    strategy TEXT NOT NULL,
    side TEXT NOT NULL,
    intent_role TEXT NOT NULL,
    role TEXT,
    limit_price INTEGER NOT NULL CHECK (limit_price >= 0),
    fill_price INTEGER,
    requested_shares INTEGER NOT NULL,
    shares INTEGER NOT NULL DEFAULT 0,
    principal_usdc INTEGER NOT NULL DEFAULT 0,
    fee_usdc INTEGER NOT NULL DEFAULT 0,
    order_cost_usdc INTEGER NOT NULL CHECK (order_cost_usdc >= 0),
    signal_ts INTEGER NOT NULL,
    arrival_ts INTEGER,
    fill_ts INTEGER,
    timeout_ts INTEGER,
    cancel_signal_ts INTEGER,
    cancel_arrival_ts INTEGER,
    terminal_ts INTEGER,
    status TEXT NOT NULL,
    reject_reason TEXT,
    cancel_reason TEXT,
    queue_ahead INTEGER,
    signal_snapshot_json TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_working_asset_stage
    ON orders(asset, stage) WHERE status IN ('CREATED', 'IN_FLIGHT', 'OPEN', 'CANCEL_PENDING');
CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_filled_window_asset_stage
    ON orders(window_id, asset, stage) WHERE status = 'FILLED';
CREATE INDEX IF NOT EXISTS ix_orders_window_asset ON orders(window_id, asset);
CREATE INDEX IF NOT EXISTS ix_orders_status_timeout ON orders(status, timeout_ts);
CREATE INDEX IF NOT EXISTS ix_orders_status_cancel_arrival ON orders(status, cancel_arrival_ts);
CREATE INDEX IF NOT EXISTS ix_orders_signal_ts ON orders(signal_ts);

CREATE TABLE IF NOT EXISTS settlements (
    order_id TEXT PRIMARY KEY,
    window_id TEXT NOT NULL,
    asset TEXT NOT NULL,
    stage TEXT NOT NULL,
    strategy TEXT NOT NULL,
    side TEXT NOT NULL,
    shares INTEGER NOT NULL,
    cost_basis_usdc INTEGER NOT NULL,
    fee_usdc INTEGER NOT NULL,
    payout_usdc INTEGER NOT NULL,
    pnl_net INTEGER NOT NULL,
    won INTEGER NOT NULL CHECK (won IN (0, 1)),
    closed_ts INTEGER NOT NULL,
    unlock_at INTEGER,
    redeemed_ts INTEGER,
    settlement_lag_sec INTEGER,
    open_strike TEXT,
    close_price TEXT,
    resolution_source TEXT,
    gamma_outcome TEXT,
    gamma_verified INTEGER NOT NULL DEFAULT 0,
    resolution_status TEXT NOT NULL DEFAULT 'provisional',
    UNIQUE (window_id, asset, stage)
);
CREATE INDEX IF NOT EXISTS ix_settlements_closed_ts ON settlements(closed_ts);
CREATE INDEX IF NOT EXISTS ix_settlements_payout_redeemed_unlock
    ON settlements(payout_usdc, redeemed_ts, unlock_at);

CREATE TABLE IF NOT EXISTS risk_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    day_utc TEXT NOT NULL,
    day_anchor_equity_usdc INTEGER NOT NULL,
    killswitch_halted INTEGER NOT NULL DEFAULT 0 CHECK (killswitch_halted IN (0, 1)),
    killswitch_reason TEXT,
    killswitch_ts INTEGER,
    loss_streak INTEGER NOT NULL DEFAULT 0,
    cooldown_until INTEGER NOT NULL DEFAULT 0,
    last_settlement_ts INTEGER,
    streak_cooldowns_json TEXT NOT NULL DEFAULT '{}',
    updated_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON system_events(ts);

CREATE TABLE IF NOT EXISTS bot_heartbeat (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ts INTEGER NOT NULL,
    pid INTEGER NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
"""


class Database:
    """Thin SQLite repository. One connection per process (or per test)."""

    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        self.path = Path(path).expanduser()
        self.readonly = readonly
        if readonly:
            if not self.path.exists():
                raise FileNotFoundError(f"database does not exist: {self.path}")
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.row_factory = sqlite3.Row

    # -- lifecycle -----------------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Explicit write transaction (BEGIN IMMEDIATE ... COMMIT/ROLLBACK)."""
        if self.readonly:
            raise sqlite3.OperationalError("database is opened read-only")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    # -- ledger / risk -------------------------------------------------------------
    def append_ledger(
        self,
        balance: Balance,
        *,
        ts: int,
        reason: str,
        ref_id: str | None = None,
    ) -> None:
        total = balance.total_equity_usdc
        computed = (
            balance.available_usdc
            + balance.reserved_usdc
            + balance.locked_open_usdc
            + balance.pending_redemption_usdc
        )
        if total != computed:
            raise ValueError("ledger total does not equal bucket sum")
        self._execute(
            """
            INSERT INTO account_ledger(
                ts, available_usdc, reserved_usdc, locked_open_usdc,
                pending_redemption_usdc, total_equity, reason, ref_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                balance.available_usdc,
                balance.reserved_usdc,
                balance.locked_open_usdc,
                balance.pending_redemption_usdc,
                total,
                reason,
                ref_id,
            ),
        )

    def get_balance(self) -> Balance:
        row = self._execute(
            "SELECT available_usdc, reserved_usdc, locked_open_usdc, pending_redemption_usdc "
            "FROM account_ledger ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return Balance(0, 0, 0, 0)
        return Balance(
            int(row["available_usdc"]),
            int(row["reserved_usdc"]),
            int(row["locked_open_usdc"]),
            int(row["pending_redemption_usdc"]),
        )

    def list_ledger(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM account_ledger ORDER BY seq DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    def get_risk_state(self) -> RiskState:
        row = self._execute("SELECT * FROM risk_state WHERE id = 1").fetchone()
        if row is None:
            raise LookupError("risk_state is not initialized; run init-db first")
        raw_cooldowns = row["streak_cooldowns_json"] or "{}"
        cooldowns = {
            str(asset): int(until)
            for asset, until in json.loads(raw_cooldowns).items()
        }
        return RiskState(
            day_utc=row["day_utc"],
            day_anchor_equity_usdc=int(row["day_anchor_equity_usdc"]),
            killswitch_halted=bool(row["killswitch_halted"]),
            killswitch_reason=row["killswitch_reason"],
            killswitch_ts=row["killswitch_ts"],
            loss_streak=int(row["loss_streak"]),
            cooldown_until=int(row["cooldown_until"]),
            last_settlement_ts=row["last_settlement_ts"],
            streak_cooldowns=cooldowns,
            updated_ts=int(row["updated_ts"]),
        )

    def save_risk_state(self, state: RiskState) -> None:
        self._execute(
            """
            INSERT INTO risk_state(
                id, day_utc, day_anchor_equity_usdc, killswitch_halted, killswitch_reason,
                killswitch_ts, loss_streak, cooldown_until, last_settlement_ts,
                streak_cooldowns_json, updated_ts
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                day_utc = excluded.day_utc,
                day_anchor_equity_usdc = excluded.day_anchor_equity_usdc,
                killswitch_halted = excluded.killswitch_halted,
                killswitch_reason = excluded.killswitch_reason,
                killswitch_ts = excluded.killswitch_ts,
                loss_streak = excluded.loss_streak,
                cooldown_until = excluded.cooldown_until,
                last_settlement_ts = excluded.last_settlement_ts,
                streak_cooldowns_json = excluded.streak_cooldowns_json,
                updated_ts = excluded.updated_ts
            """,
            (
                state.day_utc,
                state.day_anchor_equity_usdc,
                int(state.killswitch_halted),
                state.killswitch_reason,
                state.killswitch_ts,
                state.loss_streak,
                state.cooldown_until,
                state.last_settlement_ts,
                json.dumps(state.streak_cooldowns, sort_keys=True),
                state.updated_ts,
            ),
        )

    # -- windows -------------------------------------------------------------------
    def save_window(self, window: Window) -> None:
        self._execute(
            """
            INSERT INTO windows(
                window_id, asset, t_start, t_end, slug, up_token_id, down_token_id,
                open_strike, close_price, outcome, gamma_outcome, resolution_status,
                strike_source, created_ts, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(window_id) DO UPDATE SET
                slug = excluded.slug,
                up_token_id = excluded.up_token_id,
                down_token_id = excluded.down_token_id,
                open_strike = excluded.open_strike,
                close_price = excluded.close_price,
                outcome = excluded.outcome,
                gamma_outcome = excluded.gamma_outcome,
                resolution_status = excluded.resolution_status,
                strike_source = excluded.strike_source,
                updated_ts = excluded.updated_ts
            """,
            (
                window.window_id,
                window.asset,
                window.t_start,
                window.t_end,
                window.slug,
                window.up_token_id,
                window.down_token_id,
                _dec_to_text(window.open_strike),
                _dec_to_text(window.close_price),
                window.outcome.value if window.outcome else None,
                window.gamma_outcome.value if window.gamma_outcome else None,
                window.resolution_status,
                window.strike_source,
                window.created_ts,
                window.updated_ts,
            ),
        )

    def get_window(self, window_id: str) -> Window | None:
        row = self._execute("SELECT * FROM windows WHERE window_id = ?", (window_id,)).fetchone()
        return _window_from_row(row) if row else None

    def get_window_by_start(self, asset: str, t_start: int) -> Window | None:
        row = self._execute(
            "SELECT * FROM windows WHERE asset = ? AND t_start = ?", (asset, int(t_start))
        ).fetchone()
        return _window_from_row(row) if row else None

    def list_windows(self, limit: int = 100) -> list[Window]:
        rows = self._execute(
            "SELECT * FROM windows ORDER BY t_start DESC, asset ASC LIMIT ?", (limit,)
        ).fetchall()
        return [_window_from_row(row) for row in rows]

    def get_current_windows(self, asset: str, now_ms: int) -> Window | None:
        row = self._execute(
            "SELECT * FROM windows WHERE asset = ? AND t_start <= ? AND t_end >= ? "
            "ORDER BY t_start DESC LIMIT 1",
            (asset, now_ms // 1000, now_ms // 1000),
        ).fetchone()
        return _window_from_row(row) if row else None

    # -- orders --------------------------------------------------------------------
    def save_order(self, order: Order) -> None:
        self._execute(
            """
            INSERT INTO orders(
                order_id, window_id, asset, stage, strategy, side, intent_role, role,
                limit_price, fill_price, requested_shares, shares,
                principal_usdc, fee_usdc, order_cost_usdc, signal_ts, arrival_ts,
                fill_ts, timeout_ts, cancel_signal_ts, cancel_arrival_ts, terminal_ts,
                status, reject_reason, cancel_reason, queue_ahead, signal_snapshot_json,
                created_ts, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                role = excluded.role,
                fill_price = excluded.fill_price,
                shares = excluded.shares,
                principal_usdc = excluded.principal_usdc,
                fee_usdc = excluded.fee_usdc,
                arrival_ts = excluded.arrival_ts,
                fill_ts = excluded.fill_ts,
                timeout_ts = excluded.timeout_ts,
                cancel_signal_ts = excluded.cancel_signal_ts,
                cancel_arrival_ts = excluded.cancel_arrival_ts,
                terminal_ts = excluded.terminal_ts,
                status = excluded.status,
                reject_reason = excluded.reject_reason,
                cancel_reason = excluded.cancel_reason,
                queue_ahead = excluded.queue_ahead,
                updated_ts = excluded.updated_ts
            """,
            (
                order.order_id,
                order.window_id,
                order.asset,
                order.stage.value,
                order.strategy.value,
                order.side.value,
                order.intent_role.value,
                order.role.value if order.role else None,
                price_to_ticks(order.limit_price),
                price_to_ticks(order.fill_price) if order.fill_price is not None else None,
                order.requested_shares,
                order.shares,
                order.principal_usdc,
                order.fee_usdc,
                order.order_cost_usdc,
                order.signal_ts,
                order.arrival_ts,
                order.fill_ts,
                order.timeout_ts,
                order.cancel_signal_ts,
                order.cancel_arrival_ts,
                order.terminal_ts,
                order.status.value,
                order.reject_reason,
                order.cancel_reason,
                order.queue_ahead,
                json.dumps(order.signal_snapshot, sort_keys=True, default=str),
                order.created_ts,
                order.updated_ts,
            ),
        )

    def get_order(self, order_id: str) -> Order | None:
        row = self._execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return _order_from_row(row) if row else None

    def list_orders(self, limit: int = 100) -> list[Order]:
        rows = self._execute(
            "SELECT * FROM orders ORDER BY signal_ts DESC, order_id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_order_from_row(row) for row in rows]

    def working_orders(self, asset: str | None = None) -> list[Order]:
        placeholders = ",".join("?" for _ in NON_TERMINAL)
        params: list[Any] = list(NON_TERMINAL)
        sql = f"SELECT * FROM orders WHERE status IN ({placeholders})"
        if asset is not None:
            sql += " AND asset = ?"
            params.append(asset)
        sql += " ORDER BY signal_ts ASC, order_id ASC"
        rows = self._execute(sql, tuple(params)).fetchall()
        return [_order_from_row(row) for row in rows]

    def unsettled_filled_orders(self, asset: str | None = None) -> list[Order]:
        sql = (
            "SELECT o.* FROM orders o LEFT JOIN settlements s ON s.order_id = o.order_id "
            "WHERE o.status = 'FILLED' AND s.order_id IS NULL"
        )
        params: tuple[Any, ...] = ()
        if asset is not None:
            sql += " AND o.asset = ?"
            params = (asset,)
        sql += " ORDER BY o.fill_ts ASC, o.order_id ASC"
        rows = self._execute(sql, params).fetchall()
        return [_order_from_row(row) for row in rows]

    # -- settlements ---------------------------------------------------------------
    def save_settlement(self, settlement: Settlement) -> None:
        self._execute(
            """
            INSERT INTO settlements(
                order_id, window_id, asset, stage, strategy, side, shares, cost_basis_usdc,
                fee_usdc, payout_usdc, pnl_net, won, closed_ts, unlock_at, redeemed_ts,
                settlement_lag_sec, open_strike, close_price, resolution_source,
                gamma_outcome, gamma_verified, resolution_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                won = excluded.won,
                payout_usdc = excluded.payout_usdc,
                pnl_net = excluded.pnl_net,
                unlock_at = excluded.unlock_at,
                redeemed_ts = excluded.redeemed_ts,
                settlement_lag_sec = excluded.settlement_lag_sec,
                gamma_outcome = excluded.gamma_outcome,
                gamma_verified = excluded.gamma_verified,
                resolution_status = excluded.resolution_status
            """,
            (
                settlement.order_id,
                settlement.window_id,
                settlement.asset,
                settlement.stage.value,
                settlement.strategy.value,
                settlement.side.value,
                settlement.shares,
                settlement.cost_basis_usdc,
                settlement.fee_usdc,
                settlement.payout_usdc,
                settlement.pnl_net_usdc,
                int(settlement.won),
                settlement.closed_ts,
                settlement.unlock_at,
                settlement.redeemed_ts,
                settlement.settlement_lag_sec,
                _dec_to_text(settlement.open_strike),
                _dec_to_text(settlement.close_price),
                settlement.resolution_source,
                settlement.gamma_outcome.value if settlement.gamma_outcome else None,
                int(settlement.gamma_verified),
                settlement.resolution_status,
            ),
        )

    def get_settlement(self, order_id: str) -> Settlement | None:
        row = self._execute(
            "SELECT * FROM settlements WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _settlement_from_row(row) if row else None

    def get_settlements_for_window(self, window_id: str, asset: str) -> list[Settlement]:
        rows = self._execute(
            "SELECT * FROM settlements WHERE window_id = ? AND asset = ? "
            "ORDER BY closed_ts ASC, stage ASC, order_id ASC",
            (window_id, asset),
        ).fetchall()
        return [_settlement_from_row(row) for row in rows]

    def pending_redemptions(self, now_ms: int) -> list[Settlement]:
        rows = self._execute(
            """
            SELECT * FROM settlements
            WHERE payout_usdc > 0 AND redeemed_ts IS NULL AND unlock_at IS NOT NULL
              AND unlock_at <= ?
            ORDER BY unlock_at ASC, order_id ASC
            """,
            (now_ms,),
        ).fetchall()
        return [_settlement_from_row(row) for row in rows]

    def list_settlements(self, limit: int = 100, since_ts: int | None = None) -> list[Settlement]:
        params: list[Any] = []
        sql = "SELECT * FROM settlements"
        if since_ts is not None:
            sql += " WHERE closed_ts >= ?"
            params.append(since_ts)
        sql += " ORDER BY closed_ts DESC, order_id DESC LIMIT ?"
        params.append(limit)
        rows = self._execute(sql, tuple(params)).fetchall()
        return [_settlement_from_row(row) for row in rows]

    def has_filled_order(self, window_id: str, asset: str, stage: Stage) -> bool:
        row = self._execute(
            "SELECT 1 FROM orders WHERE window_id = ? AND asset = ? AND stage = ? "
            "AND status = 'FILLED' LIMIT 1",
            (window_id, asset, stage.value),
        ).fetchone()
        return row is not None

    # -- pace / schema helpers -----------------------------------------------------
    def get_initialized_ts(self) -> int | None:
        row = self._execute(
            "SELECT value FROM schema_meta WHERE key = 'initialized_ts'"
        ).fetchone()
        return int(row["value"]) if row is not None else None

    def pace_counts(self, now_ms: int, trailing_ms: int = 10_800_000) -> tuple[int, int]:
        row = self._execute(
            "SELECT COUNT(*) AS n FROM settlements WHERE closed_ts <= ?", (now_ms,)
        ).fetchone()
        total = int(row["n"]) if row is not None else 0
        row = self._execute(
            "SELECT COUNT(*) AS n FROM settlements WHERE closed_ts > ? AND closed_ts <= ?",
            (now_ms - trailing_ms, now_ms),
        ).fetchone()
        trailing = int(row["n"]) if row is not None else 0
        return total, trailing

    # -- events / heartbeat --------------------------------------------------------
    def add_event(self, kind: str, payload: dict[str, Any], ts: int) -> None:
        self._execute(
            "INSERT INTO system_events(ts, kind, payload_json) VALUES (?, ?, ?)",
            (ts, kind, json.dumps(payload, sort_keys=True, default=str)),
        )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM system_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def set_heartbeat(self, heartbeat: Heartbeat) -> None:
        self._execute(
            """
            INSERT INTO bot_heartbeat(id, ts, pid, status, detail_json) VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                ts = excluded.ts, pid = excluded.pid, status = excluded.status,
                detail_json = excluded.detail_json
            """,
            (heartbeat.ts, heartbeat.pid, heartbeat.status, heartbeat.detail_json),
        )

    def get_heartbeat(self) -> Heartbeat | None:
        row = self._execute("SELECT * FROM bot_heartbeat WHERE id = 1").fetchone()
        if row is None:
            return None
        return Heartbeat(
            ts=int(row["ts"]),
            pid=int(row["pid"]),
            status=row["status"],
            detail_json=row["detail_json"],
        )

    # -- diagnostics ---------------------------------------------------------------
    def reconcile(self) -> list[str]:
        """Return bucket mismatches between the latest ledger snapshot and order/settlement state."""
        errors: list[str] = []
        try:
            balance = self.get_balance()
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            return [f"ledger unreadable: {exc}"]
        if balance.available_usdc < 0:
            errors.append("available bucket is negative")
        row = self._execute(
            "SELECT total_equity, available_usdc, reserved_usdc, "
            "locked_open_usdc, pending_redemption_usdc "
            "FROM account_ledger ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            bucket_sum = (
                int(row["available_usdc"])
                + int(row["reserved_usdc"])
                + int(row["locked_open_usdc"])
                + int(row["pending_redemption_usdc"])
            )
            if int(row["total_equity"]) != bucket_sum:
                errors.append(
                    "total_equity mismatch: "
                    f"ledger={row['total_equity']} buckets={bucket_sum}"
                )
        placeholders = ",".join("?" for _ in NON_TERMINAL)
        row = self._execute(
            f"SELECT COALESCE(SUM(order_cost_usdc), 0) AS total FROM orders WHERE status IN ({placeholders})",
            NON_TERMINAL,
        ).fetchone()
        expected_reserved = int(row["total"])
        if balance.reserved_usdc != expected_reserved:
            errors.append(
                f"reserved mismatch: ledger={balance.reserved_usdc} orders={expected_reserved}"
            )
        row = self._execute(
            """
            SELECT COALESCE(SUM(o.principal_usdc), 0) AS total
            FROM orders o LEFT JOIN settlements s ON s.order_id = o.order_id
            WHERE o.status = 'FILLED' AND s.order_id IS NULL
            """
        ).fetchone()
        expected_locked = int(row["total"])
        if balance.locked_open_usdc != expected_locked:
            errors.append(
                f"locked mismatch: ledger={balance.locked_open_usdc} positions={expected_locked}"
            )
        row = self._execute(
            "SELECT COALESCE(SUM(payout_usdc), 0) AS total FROM settlements "
            "WHERE payout_usdc > 0 AND redeemed_ts IS NULL"
        ).fetchone()
        expected_pending = int(row["total"])
        if balance.pending_redemption_usdc != expected_pending:
            errors.append(
                f"pending mismatch: ledger={balance.pending_redemption_usdc} "
                f"settlements={expected_pending}"
            )
        return errors


def init_db(
    path: str | Path,
    *,
    starting_equity_usdc: int = 40_000_000,
    now_ms: int | None = None,
) -> Database:
    """Create or validate the schema and seed the initial ledger/risk rows idempotently."""
    if starting_equity_usdc <= 0:
        raise ValueError("starting_equity_usdc must be positive")
    db = Database(path)
    try:
        has_meta = db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
        ).fetchone()
        if has_meta is not None:
            version_row = db.conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if version_row is not None and version_row["value"] != SCHEMA_VERSION:
                raise RuntimeError(
                    f"unsupported schema version {version_row['value']!r}; expected {SCHEMA_VERSION}"
                )
        db.conn.executescript(SCHEMA_SQL)
        db.conn.execute("PRAGMA journal_mode=WAL")
        ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with db.transaction():
            db._execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            db._execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('mode', 'paper')"
            )
            db._execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('initialized_ts', ?)",
                (str(ts),),
            )
        ledger_row = db._execute("SELECT COUNT(*) AS n FROM account_ledger").fetchone()
        risk_row = db._execute("SELECT COUNT(*) AS n FROM risk_state").fetchone()
        if int(ledger_row["n"]) == 0 or int(risk_row["n"]) == 0:
            from turbo_edge.risk import new_risk_state

            with db.transaction():
                if int(ledger_row["n"]) == 0:
                    db.append_ledger(
                        Balance(starting_equity_usdc, 0, 0, 0),
                        ts=ts,
                        reason="genesis",
                        ref_id="init-db",
                    )
                if int(risk_row["n"]) == 0:
                    db.save_risk_state(new_risk_state(ts, starting_equity_usdc))
        return db
    except BaseException:
        db.close()
        raise


def _dec_to_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _text_to_dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _window_from_row(row: sqlite3.Row) -> Window:
    return Window(
        window_id=row["window_id"],
        asset=row["asset"],
        t_start=int(row["t_start"]),
        t_end=int(row["t_end"]),
        slug=row["slug"],
        up_token_id=row["up_token_id"],
        down_token_id=row["down_token_id"],
        open_strike=_text_to_dec(row["open_strike"]),
        close_price=_text_to_dec(row["close_price"]),
        outcome=Side(row["outcome"]) if row["outcome"] else None,
        gamma_outcome=Side(row["gamma_outcome"]) if row["gamma_outcome"] else None,
        resolution_status=row["resolution_status"],
        strike_source=row["strike_source"],
        created_ts=int(row["created_ts"]),
        updated_ts=int(row["updated_ts"]),
    )


def _order_from_row(row: sqlite3.Row) -> Order:
    return Order(
        order_id=row["order_id"],
        window_id=row["window_id"],
        asset=row["asset"],
        stage=Stage(row["stage"]),
        strategy=Strategy(row["strategy"]),
        side=Side(row["side"]),
        intent_role=Role(row["intent_role"]),
        limit_price=ticks_to_price(int(row["limit_price"])),
        requested_shares=int(row["requested_shares"]),
        order_cost_usdc=int(row["order_cost_usdc"]),
        signal_ts=int(row["signal_ts"]),
        signal_snapshot=json.loads(row["signal_snapshot_json"]),
        status=OrderStatus(row["status"]),
        role=Role(row["role"]) if row["role"] else None,
        shares=int(row["shares"]),
        fill_price=(
            ticks_to_price(int(row["fill_price"]))
            if row["fill_price"] is not None
            else None
        ),
        principal_usdc=int(row["principal_usdc"]),
        fee_usdc=int(row["fee_usdc"]),
        arrival_ts=row["arrival_ts"],
        fill_ts=row["fill_ts"],
        timeout_ts=row["timeout_ts"],
        cancel_signal_ts=row["cancel_signal_ts"],
        cancel_arrival_ts=row["cancel_arrival_ts"],
        terminal_ts=row["terminal_ts"],
        reject_reason=row["reject_reason"],
        cancel_reason=row["cancel_reason"],
        queue_ahead=row["queue_ahead"],
        created_ts=int(row["created_ts"]),
        updated_ts=int(row["updated_ts"]),
    )


def _settlement_from_row(row: sqlite3.Row) -> Settlement:
    return Settlement(
        order_id=row["order_id"],
        window_id=row["window_id"],
        asset=row["asset"],
        stage=Stage(row["stage"]),
        strategy=Strategy(row["strategy"]),
        side=Side(row["side"]),
        shares=int(row["shares"]),
        cost_basis_usdc=int(row["cost_basis_usdc"]),
        fee_usdc=int(row["fee_usdc"]),
        payout_usdc=int(row["payout_usdc"]),
        pnl_net_usdc=int(row["pnl_net"]),
        won=bool(row["won"]),
        closed_ts=int(row["closed_ts"]),
        unlock_at=row["unlock_at"],
        redeemed_ts=row["redeemed_ts"],
        settlement_lag_sec=row["settlement_lag_sec"],
        open_strike=_text_to_dec(row["open_strike"]),
        close_price=_text_to_dec(row["close_price"]),
        resolution_source=row["resolution_source"],
        gamma_outcome=Side(row["gamma_outcome"]) if row["gamma_outcome"] else None,
        gamma_verified=bool(row["gamma_verified"]),
        resolution_status=row["resolution_status"],
    )
