"""Command-line interface for turbo-edge.

Subcommands: init-db, run, dashboard, reset-killswitch, report. Every command is
paper-only; there is no live trading flag. ``run --replay`` is fully offline.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

from turbo_edge import ledger, risk
from turbo_edge.analytics import generate_report
from turbo_edge.config import (
    DEFAULT_DB_PATH,
    PROJECT_ROOT,
    ConfigError,
    Settings,
    load_settings,
)
from turbo_edge.db import Database, init_db
from turbo_edge.money import format_usdc

DEFAULT_RESET_REASON = "manual reset"


class CliError(RuntimeError):
    """Expected user-facing CLI failure (exit code 2)."""


def _emit(payload: Any, stream: TextIO) -> None:
    stream.write(json.dumps(payload, sort_keys=True, indent=2, default=str) + "\n")


def _write_error(message: str, stream: TextIO) -> None:
    stream.write(f"error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="turbo-edge",
        description="Aggressive 15-minute crypto paper-trading bot (paper-only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_parser = sub.add_parser("init-db", help="Create/migrate DB schema and seed balances")
    init_parser.add_argument("--db", default=None, help="SQLite DB path (default: env or data/turbo_edge.db)")

    run_parser = sub.add_parser("run", help="Run live-paper engine or deterministic replay")
    run_parser.add_argument("--db", default=None, help="SQLite DB path")
    run_parser.add_argument("--replay", default=None, metavar="PATH", help="24h fixture JSONL path (offline)")
    run_parser.add_argument("--seed", type=int, default=None, help="RNG seed (default 42)")

    dash_parser = sub.add_parser("dashboard", help="Launch read-only dashboard (port 8502 only)")
    dash_parser.add_argument("--db", default=None, help="SQLite DB path")
    dash_parser.add_argument("--port", type=int, default=8502, help="Dashboard port (must be 8502)")

    reset_parser = sub.add_parser("reset-killswitch", help="Audited manual kill-switch reset")
    reset_parser.add_argument("--db", default=None, help="SQLite DB path")
    reset_parser.add_argument(
        "--reason",
        default=DEFAULT_RESET_REASON,
        help=f"Audit reason for the reset (default: {DEFAULT_RESET_REASON!r})",
    )

    report_parser = sub.add_parser("report", help="Read-only metrics report")
    report_parser.add_argument("--db", default=None, help="SQLite DB path")
    report_parser.add_argument("--since-hours", type=float, default=24.0, help="Trailing window hours")
    report_parser.add_argument("--json", action="store_true", help="Emit JSON")
    return parser


def _settings_for(args: argparse.Namespace, *, require_explicit_db: bool = False) -> Settings:
    env_db = os.environ.get("TURBO_EDGE_DB_PATH")
    raw_db = args.db or env_db
    if require_explicit_db and not raw_db:
        raise CliError(
            "run --replay requires --db (or TURBO_EDGE_DB_PATH) pointing to a simulation database"
        )
    return load_settings(os.environ, db_path=raw_db)


def reset_killswitch(
    db_path: str | os.PathLike[str],
    reason: str = DEFAULT_RESET_REASON,
    *,
    now_ms: int | None = None,
    reset_id: str | None = None,
) -> dict[str, Any]:
    """Clear the latch in one transaction, re-anchor to current equity, and audit it."""
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise CliError("--reason must not be empty")
    path = Path(db_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"database does not exist: {path}")
    ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    rid = reset_id or uuid.uuid4().hex
    with Database(path) as db:
        previous = db.get_risk_state()
        balance = db.get_balance()
        state = risk.reset_killswitch(
            previous, balance.total_equity_usdc, ts, reason=cleaned_reason
        )
        with db.transaction():
            db.save_risk_state(state)
            ledger.snapshot_after_reset(
                db, balance, ts=ts, ref_id=rid, reason="killswitch_reset"
            )
            db.add_event(
                "killswitch_reset",
                {
                    "reset_id": rid,
                    "reason": cleaned_reason,
                    "previous_halted": previous.killswitch_halted,
                    "previous_day_anchor_equity_usdc": previous.day_anchor_equity_usdc,
                    "new_day_anchor_equity_usdc": state.day_anchor_equity_usdc,
                    "cooldown_until": state.cooldown_until,
                    "total_equity_usdc": balance.total_equity_usdc,
                },
                ts,
            )
    return {
        "reset_id": rid,
        "reason": cleaned_reason,
        "previous_killswitch_halted": previous.killswitch_halted,
        "killswitch_halted": state.killswitch_halted,
        "day_anchor_equity_usdc": state.day_anchor_equity_usdc,
        "total_equity_usdc": balance.total_equity_usdc,
        "cooldown_until": state.cooldown_until,
        "cooldown_preserved": ts < state.cooldown_until,
        "ts": ts,
    }


def _cmd_init_db(args: argparse.Namespace, out: TextIO) -> int:
    settings = _settings_for(args)
    with init_db(
        settings.db_path,
        starting_equity_usdc=settings.starting_equity_usdc,
    ) as db:
        journal_mode = db.conn.execute("PRAGMA journal_mode").fetchone()[0]
        version_row = db.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        balance = db.get_balance()
        payload = {
            "db": str(settings.db_path),
            "paper_mode": settings.paper_mode,
            "mode": "paper",
            "schema_version": version_row["value"] if version_row else None,
            "journal_mode": journal_mode,
            "balance": balance.as_dict(),
            "total_equity_usdc": balance.total_equity_usdc,
            "equity_display": format_usdc(balance.total_equity_usdc),
        }
    _emit(payload, out)
    return 0


def _cmd_run(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    if args.replay:
        settings = _settings_for(args, require_explicit_db=True)
        resolved = Path(settings.db_path).expanduser().resolve()
        if resolved == DEFAULT_DB_PATH.resolve() or resolved == (PROJECT_ROOT / "data" / "turbo_edge.db").resolve():
            raise CliError(
                "run --replay refuses the production database path; use a simulation DB such as data/sim.db"
            )
        seed = 42 if args.seed is None else int(args.seed)
        from turbo_edge.replay import run_replay

        result = run_replay(settings.db_path, args.replay, seed=seed)
        _emit(result, out)
        return 0

    settings = _settings_for(args)
    seed = settings.seed if args.seed is None else int(args.seed)
    from dataclasses import replace

    from turbo_edge.live import run_live

    run_live(replace(settings, seed=seed))
    return 0


def _cmd_dashboard(args: argparse.Namespace, err: TextIO) -> int:
    settings = _settings_for(args)
    if args.port != 8502:
        raise CliError(f"dashboard binds only to port 8502, got {args.port}")
    from turbo_edge.dashboard import launch_dashboard

    launch_dashboard(settings.db_path, port=args.port)
    return 0


def _cmd_reset(args: argparse.Namespace, out: TextIO) -> int:
    settings = _settings_for(args)
    result = reset_killswitch(settings.db_path, args.reason)
    _emit(result, out)
    return 0


def _format_report_text(report: dict[str, Any]) -> str:
    pnl = report["pnl_by_strategy_24h"]
    pace = report["pace"]
    lines = [
        f"turbo-edge report (since {report['since_hours']:g}h, read-only, mode={report['mode']})",
        f"status: {report['heartbeat_status']} | heartbeat age: {report['heartbeat_age_ms']}ms",
        f"equity: {format_usdc(report['total_equity_usdc'])} | available: {format_usdc(report['balance']['available_usdc'])} | reserved: {format_usdc(report['balance']['reserved_usdc'])}",
        f"settled: {report['settled_24h']} (target 300) | trades/hour: {report['trades_per_hour']:.2f} (target 13.5)",
        f"window conversion: {report['window_conversion_24h'] * 100:.1f}% (target 62.5%)",
        (
            f"pace controller: {'BOOST' if pace['boost_active'] else 'NORMAL'} "
            f"(trailing 3h: {pace['trailing_3h_settled']} settled, "
            f"{pace['trailing_trades_per_hour']:.2f}/h; target {pace['target_trades_per_hour']:.1f}/h)"
        ),
        f"cash-lag rejections: {report['cash_lag']['count']} | blocked notional: {format_usdc(report['cash_lag']['blocked_notional_usdc'])}",
        "pnl by strategy (trailing window):",
    ]
    for strategy, values in pnl.items():
        lines.append(
            f"  {strategy}: trades={values['trades']} wins={values['wins']} "
            f"pnl_net={format_usdc(int(values['pnl_net_usdc']))}"
        )
    risk_block = report["risk"]
    lines.append(
        "risk: "
        f"killswitch={'LATCHED' if risk_block['killswitch_halted'] else 'clear'} "
        f"anchor={format_usdc(risk_block['day_anchor_equity_usdc'])} "
        f"floor={format_usdc(risk_block['floor_equity_usdc'])} "
        f"cooldown_remaining={risk_block['cooldown_remaining_ms']}ms"
    )
    return "\n".join(lines) + "\n"


def _cmd_report(args: argparse.Namespace, out: TextIO) -> int:
    settings = _settings_for(args)
    report = generate_report(settings.db_path, since_hours=args.since_hours)
    if args.json:
        _emit(report, out)
    else:
        out.write(_format_report_text(report))
    return 0


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init-db":
            return _cmd_init_db(args, out)
        if args.command == "run":
            return _cmd_run(args, out, err)
        if args.command == "dashboard":
            return _cmd_dashboard(args, err)
        if args.command == "reset-killswitch":
            return _cmd_reset(args, out)
        if args.command == "report":
            return _cmd_report(args, out)
        raise CliError(f"unknown command: {args.command}")
    except KeyboardInterrupt:
        _write_error("interrupted", err)
        return 130
    except (CliError, ConfigError, FileNotFoundError, ValueError, RuntimeError) as exc:
        _write_error(str(exc), err)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
