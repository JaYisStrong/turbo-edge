"""Read-only Streamlit dashboard (localhost:8502 only) and pure display helpers.

The dashboard never writes the database and exposes no mutation controls. Kill-switch
reset and all other lifecycle actions live in the CLI.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from turbo_edge.analytics import compute_metrics
from turbo_edge.config import DEFAULT_DB_PATH, PORT
from turbo_edge.money import format_usdc

ALLOWED_PORT = PORT  # strictly 8502; isolated dashboard port

STATUS_ORDER = (
    "OFFLINE",
    "KILL_SWITCH",
    "COOLDOWN",
    "FEED_DEGRADED",
    "OPEN",
    "WORKING",
    "SCANNING",
)
STATUS_LABELS = {
    "OFFLINE": "OFFLINE — heartbeat stale or missing",
    "KILL_SWITCH": "KILL_SWITCH — entries halted (CLI reset required)",
    "COOLDOWN": "COOLDOWN — 15m pause after 4 consecutive net losses",
    "FEED_DEGRADED": "FEED_DEGRADED — one or more feeds stale",
    "OPEN": "OPEN — filled position awaiting settlement/redemption",
    "WORKING": "WORKING — order(s) in flight or resting",
    "SCANNING": "SCANNING — feeds fresh, looking for signals",
}


def validate_dashboard_port(port: int) -> int:
    """Port isolation guard: the dashboard may bind only 8502."""
    if int(port) != ALLOWED_PORT:
        raise ValueError(f"turbo-edge dashboard binds only to port {ALLOWED_PORT}; got {port}")
    return ALLOWED_PORT


def launch_dashboard(db_path: str | os.PathLike[str] | None = None, port: int = ALLOWED_PORT) -> None:
    """Replace the current process with Streamlit running this file on 127.0.0.1:8502."""
    chosen_port = validate_dashboard_port(port)
    chosen_db = str(Path(db_path).expanduser() if db_path else DEFAULT_DB_PATH)
    env = dict(os.environ)
    env["TURBO_EDGE_DB_PATH"] = chosen_db
    env["TURBO_EDGE_PAPER_MODE"] = "true"
    env["TURBO_EDGE_DASHBOARD_PORT"] = str(chosen_port)
    env.setdefault("PYTHONUNBUFFERED", "1")
    args = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(Path(__file__).resolve()),
        "--server.address",
        "127.0.0.1",
        "--server.port",
        str(chosen_port),
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
        "--client.toolbarMode",
        "minimal",
    ]
    os.execvpe(sys.executable, args, env)


def _strategy_rows(metrics: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    block = metrics.get(key, {})
    for strategy in ("streak_fade", "fair_value_maker", "window_lock"):
        item = block.get(
            strategy,
            {
                "trades": 0,
                "wins": 0,
                "win_rate": 0.0,
                "fees_usdc": 0,
                "payout_usdc": 0,
                "pnl_net_usdc": 0,
            },
        )
        rows.append(
            {
                "strategy": strategy,
                "trades": int(item.get("trades", 0)),
                "wins": int(item.get("wins", 0)),
                "win_rate": float(item.get("win_rate", 0.0)),
                "fees": format_usdc(int(item.get("fees_usdc", 0))),
                "payout": format_usdc(int(item.get("payout_usdc", 0))),
                "pnl_net": format_usdc(int(item.get("pnl_net_usdc", 0))),
            }
        )
    return rows

def build_dashboard_context(
    db_path: str | os.PathLike[str] = DEFAULT_DB_PATH,
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Pure data layer for the dashboard; reads the DB via a read-only connection."""
    metrics = compute_metrics(db_path, now_ms=now_ms)
    status = metrics["heartbeat_status"]
    pnl_rows = _strategy_rows(metrics, "pnl_by_strategy_24h")
    cash_lag = metrics["cash_lag"]
    cash_rows = [
        {
            "strategy": strategy,
            "count": int(item["count"]),
            "blocked_notional": format_usdc(int(item["blocked_notional_usdc"])),
        }
        for strategy, item in cash_lag["by_strategy"].items()
    ]
    pace = metrics["pace"]
    risk = metrics["risk"]
    if metrics["heartbeat"] is None:
        heartbeat_text = "never"
    else:
        heartbeat_text = f"{metrics['heartbeat_age_ms'] / 1000.0:.1f}s ago"
    display = {
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "mode_badge": "PAPER" if metrics["paper_mode"] else "NON-PAPER",
        "heartbeat_text": heartbeat_text,
        "available": format_usdc(metrics["balance"]["available_usdc"]),
        "reserved": format_usdc(metrics["balance"]["reserved_usdc"]),
        "locked_open": format_usdc(metrics["balance"]["locked_open_usdc"]),
        "pending": format_usdc(metrics["balance"]["pending_redemption_usdc"]),
        "equity": format_usdc(metrics["total_equity_usdc"]),
        "settled_24h": str(metrics["settled_24h"]),
        "trades_per_hour": f"{metrics['trades_per_hour']:.2f}",
        "conversion_pct": f"{metrics['window_conversion_24h'] * 100:.1f}%",
        "target_progress_pct": f"{metrics['target_progress'] * 100:.1f}%",
        "pace_boost": "BOOST" if pace["boost_active"] else "NORMAL",
        "trailing_3h_rate": f"{pace['trailing_trades_per_hour']:.2f}/h",
        "trailing_3h_settled": str(pace["trailing_3h_settled"]),
        "cash_lag_count": str(cash_lag["count"]),
        "cash_lag_notional": format_usdc(cash_lag["blocked_notional_usdc"]),
        "killswitch": "LATCHED" if risk["killswitch_halted"] else "clear",
        "killswitch_reason": risk["killswitch_reason"] or "-",
        "cooldown_remaining": (
            f"{risk['cooldown_remaining_ms'] / 1000.0:.0f}s"
            if risk["cooldown_active"]
            else "inactive"
        ),
        "feeds": "FRESH" if metrics["feeds_fresh"] else "STALE/MISSING",
    }
    return {
        "metrics": metrics,
        "display": display,
        "pnl_rows_24h": pnl_rows,
        "pnl_rows_all_time": _strategy_rows(metrics, "pnl_by_strategy_all_time"),
        "cash_lag_rows": cash_rows,
        "plot_strategies": [row["strategy"] for row in pnl_rows],
        "plot_pnl_usdc": [
            int(metrics["pnl_by_strategy_24h"][row["strategy"]]["pnl_net_usdc"]) / 1_000_000
            for row in pnl_rows
        ],
    }


def _render_body(st: Any, ctx: dict[str, Any]) -> None:  # pragma: no cover - Streamlit UI
    display = ctx["display"]
    metrics = ctx["metrics"]
    st.title("turbo-edge")
    top = st.columns([1, 1, 1, 2])
    top[0].markdown(f"### `{display['mode_badge']}`")
    top[1].metric("Status", display["status"])
    top[2].metric("Heartbeat", display["heartbeat_text"])
    top[3].info(display["status_label"])

    st.subheader("Balances & equity")
    cols = st.columns(5)
    cols[0].metric("Available", display["available"])
    cols[1].metric("Reserved", display["reserved"])
    cols[2].metric("Locked open", display["locked_open"])
    cols[3].metric("Pending redemption", display["pending"])
    cols[4].metric("Total equity", display["equity"])
    risk = metrics["risk"]
    st.caption(
        f"Kill-switch: {display['killswitch']} ({display['killswitch_reason']}) · "
        f"Cooldown remaining: {display['cooldown_remaining']} · Feeds: {display['feeds']} · "
        f"Day anchor: {format_usdc(risk['day_anchor_equity_usdc'])} · "
        f"Floor: {format_usdc(risk['floor_equity_usdc'])}"
    )
    if metrics["equity_curve"]:
        st.line_chart(
            {
                "equity_usdc": [
                    row["total_equity_usdc"] / 1_000_000 for row in metrics["equity_curve"]
                ]
            }
        )

    st.subheader("24h trade pace")
    pace_cols = st.columns(5)
    pace_cols[0].metric("Settled 24h", display["settled_24h"], "target 300")
    pace_cols[1].metric("Trades / hour", display["trades_per_hour"], "target 13.5")
    pace_cols[2].metric("Window conversion", display["conversion_pct"], "target 62.5%")
    pace_cols[3].metric("Target progress", display["target_progress_pct"])
    pace_cols[4].metric(
        "Pace controller",
        display["pace_boost"],
        f"{display['trailing_3h_rate']} trailing 3h",
    )
    st.progress(min(1.0, max(0.0, float(metrics["target_progress"]))))

    st.subheader("Cash-lag bottleneck rejections (trailing window)")
    lag_cols = st.columns(3)
    lag_cols[0].metric("Rejected count", display["cash_lag_count"])
    lag_cols[1].metric("Blocked notional", display["cash_lag_notional"])
    lag_cols[2].metric("Pending redemption", display["pending"])
    st.dataframe(ctx["cash_lag_rows"], use_container_width=True)

    st.subheader("Net PnL by strategy")
    left, right = st.columns(2)
    left.caption("Trailing window")
    left.dataframe(ctx["pnl_rows_24h"], use_container_width=True)
    right.caption("All time")
    right.dataframe(ctx["pnl_rows_all_time"], use_container_width=True)
    try:
        import plotly.graph_objects as go

        figure = go.Figure(
            data=[
                go.Bar(
                    x=ctx["plot_strategies"],
                    y=ctx["plot_pnl_usdc"],
                    marker_color=["#2e7d32" if value >= 0 else "#c62828" for value in ctx["plot_pnl_usdc"]],
                )
            ]
        )
        figure.update_layout(
            title="Net PnL (USDC) by strategy — trailing window",
            yaxis_title="USDC",
            margin={"l": 40, "r": 20, "t": 50, "b": 40},
            height=320,
        )
        st.plotly_chart(figure, use_container_width=True)
    except Exception:  # pragma: no cover - chart is optional if plotly unavailable
        st.info("Plotly chart unavailable; see tables above.")

    st.subheader("Working orders / open positions / recent orders")
    st.dataframe(metrics["working_orders"], use_container_width=True)
    st.dataframe(metrics["open_positions"], use_container_width=True)
    st.dataframe(metrics["recent_orders"], use_container_width=True)
    st.subheader("Recent settlements")
    st.dataframe(metrics["recent_settlements"], use_container_width=True)
    st.subheader("System events")
    st.dataframe(metrics["recent_events"], use_container_width=True)
    st.caption("Read-only paper dashboard · localhost:8502 · no mutation controls")


def _streamlit_main() -> None:  # pragma: no cover - Streamlit UI
    import streamlit as st

    st.set_page_config(page_title="turbo-edge", page_icon="⚡", layout="wide")
    db_path = os.environ.get("TURBO_EDGE_DB_PATH", str(DEFAULT_DB_PATH))

    def _load_and_render() -> None:
        try:
            ctx = build_dashboard_context(db_path, now_ms=int(time.time() * 1000))
        except Exception as exc:  # noqa: BLE001 - display read-only failures without mutating
            st.title("turbo-edge")
            st.error(f"Read-only dashboard could not read the database: {exc}")
            st.caption(f"Database path: {db_path}")
            return
        _render_body(st, ctx)

    fragment = getattr(st, "fragment", None)
    if fragment is not None:
        @fragment(run_every="5s")
        def _fragment_body() -> None:
            _load_and_render()

        _fragment_body()
    else:
        st.markdown('<meta http-equiv="refresh" content="5">', unsafe_allow_html=True)
        _load_and_render()


def _health_payload() -> str:
    """Small pure payload helper so tests can assert the dashboard is read-only."""
    return json.dumps({"service": "turbo-edge-dashboard", "port": ALLOWED_PORT, "mode": "paper"})


if __name__ == "__main__":  # pragma: no cover - Streamlit entry point
    _streamlit_main()
