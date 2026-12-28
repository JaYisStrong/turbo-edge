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

from turbo_edge.analytics import (
    KILL_SWITCH_FLOOR_USDC,
    STARTING_EQUITY_USDC,
    build_command_center_context,
    compute_metrics,
)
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


def _pill(label: str, tone: str = "cyan") -> str:
    return f"<span class='pill {tone}'>{label}</span>"


def _tone_for_status(status: str) -> str:
    mapping = {
        "SCANNING": "cyan",
        "OPEN": "green",
        "FRESH": "green",
        "WORKING": "cyan",
        "PENDING": "amber",
        "BOOST": "amber",
        "NORMAL": "cyan",
        "KILL_SWITCH": "crimson",
        "STALE": "crimson",
        "OFFLINE": "crimson",
        "FEED_DEGRADED": "crimson",
        "COOLDOWN": "amber",
    }
    return mapping.get(status.upper(), "cyan")


def _inject_css(st: Any) -> None:
    st.markdown(
        """
        <style>
        html, body, [class*="css"] { font-variant-numeric: tabular-nums; }
        .stApp { background: #06090F; }
        .block-container { padding-top: 1rem; padding-bottom: 1rem; max-width: 100%; }
        [data-testid="stMetric"] {
            border: 1px solid rgba(0, 240, 255, 0.22);
            background: linear-gradient(180deg, rgba(13,19,31,0.95), rgba(8,12,20,0.95));
            padding: 0.6rem 0.75rem;
            border-radius: 6px;
            box-shadow: 0 0 0 1px rgba(0,240,255,0.04), 0 0 18px rgba(0,240,255,0.04);
        }
        [data-testid="stMetricLabel"] { color: #8EA2B8 !important; font-size: 0.72rem; letter-spacing: 0.06em; text-transform: uppercase; }
        [data-testid="stMetricValue"] { color: #E6EDF3 !important; font-size: 1.35rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
        [data-testid="stMetricDelta"] { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
        .hud-card {
            border: 1px solid rgba(0, 240, 255, 0.22);
            background: rgba(13,19,31,0.88);
            border-radius: 6px;
            padding: 0.65rem 0.8rem;
            margin-bottom: 0.6rem;
            box-shadow: 0 0 0 1px rgba(0,240,255,0.04), 0 0 16px rgba(0,240,255,0.03);
        }
        .hud-title { color: #8EA2B8; font-size: 0.68rem; letter-spacing: 0.08em; text-transform: uppercase; margin-bottom: 0.2rem; }
        .hud-value { color: #E6EDF3; font-size: 1.05rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
        .hud-sub { color: #7D91A8; font-size: 0.72rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-top: 0.15rem; }
        .pill {
            display: inline-block; padding: 0.18rem 0.55rem; border-radius: 999px;
            font-size: 0.72rem; font-weight: 700; letter-spacing: 0.04em;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            border: 1px solid rgba(255,255,255,0.12); margin-right: 0.35rem; margin-bottom: 0.25rem;
        }
        .pill.cyan { color: #9FF9FF; background: rgba(0,240,255,0.08); border-color: rgba(0,240,255,0.45); box-shadow: 0 0 10px rgba(0,240,255,0.18); }
        .pill.green { color: #A7F3C2; background: rgba(46,213,115,0.08); border-color: rgba(46,213,115,0.45); box-shadow: 0 0 10px rgba(46,213,115,0.16); }
        .pill.amber { color: #FFD98A; background: rgba(255,176,32,0.08); border-color: rgba(255,176,32,0.45); box-shadow: 0 0 10px rgba(255,176,32,0.14); }
        .pill.crimson { color: #FFB3B8; background: rgba(255,71,87,0.08); border-color: rgba(255,71,87,0.45); box-shadow: 0 0 10px rgba(255,71,87,0.14); }
        .small-muted { color:#7D91A8; font-size:0.72rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
        div[data-testid="stDataFrame"] { border: 1px solid rgba(0, 240, 255, 0.16); border-radius: 6px; }
        .stTabs [data-baseweb="tab-list"] { gap: 0.25rem; }
        .stTabs [data-baseweb="tab"] { background: #0D131F; border: 1px solid rgba(0,240,255,0.12); color: #A9BCD0; }
        .stTabs [aria-selected="true"] { color: #00F0FF !important; border-color: rgba(0,240,255,0.4) !important; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _status_pill(status: str) -> str:
    return _pill(status, _tone_for_status(status))


def _feed_matrix(ctx: dict[str, Any]) -> str:
    feed = ctx["feed_health"]
    items = [
        ("Binance WS", "FRESH" if feed["binance_ws"] else "STALE"),
        ("Polymarket CLOB", "FRESH" if feed["polymarket_clob"] else "STALE"),
        ("Gamma API", "FRESH" if feed["gamma_api"] else "STALE"),
    ]
    return " ".join(_pill(f"{name}: {state}", "green" if state == "FRESH" else "crimson") for name, state in items)


def _cooldown_badges(ctx: dict[str, Any]) -> str:
    risk = ctx["metrics"]["risk"]
    badges = []
    if risk["cooldown_active"]:
        badges.append(_pill(f"GLOBAL COOLDOWN {risk['cooldown_remaining_ms']//1000}s", "amber"))
    now = ctx["now_ms"]
    for asset, until in sorted((risk.get("streak_cooldowns") or {}).items()):
        if int(until) > now:
            badges.append(_pill(f"{asset} STREAK_FADE {max(0,(int(until)-now)//1000)}s", "amber"))
    if not badges:
        badges.append(_pill("NO ACTIVE COOLDOWNS", "green"))
    return " ".join(badges)


def _render_legacy_body(st: Any, ctx: dict[str, Any]) -> None:  # pragma: no cover
    # Backward-compatible simplified renderer (kept for tests/older callers).
    display = ctx["display"]
    st.title("turbo-edge")
    st.metric("Status", display["status"])


def _plotly_dark_layout(fig: Any, title: str, height: int = 320) -> Any:
    fig.update_layout(
        title=title,
        paper_bgcolor="#0D131F",
        plot_bgcolor="#0D131F",
        font={"color": "#D7E3F0", "family": "ui-monospace, SFMono-Regular, Menlo, monospace"},
        margin={"l": 40, "r": 20, "t": 45, "b": 35},
        height=height,
        legend={"orientation": "h", "y": 1.02, "x": 1, "xanchor": "right"},
    )
    fig.update_xaxes(gridcolor="rgba(255,255,255,0.06)", zerolinecolor="rgba(255,255,255,0.08)")
    fig.update_yaxes(gridcolor="rgba(255,255,255,0.06)", zerolinecolor="rgba(255,255,255,0.08)")
    return fig


def _load_db_path() -> str:
    return os.environ.get("TURBO_EDGE_DB_PATH", str(DEFAULT_DB_PATH))


def _render_top_bar(st: Any, ctx: dict[str, Any]) -> None:
    metrics = ctx["metrics"]
    display_status = metrics["heartbeat_status"]
    hb_age = metrics.get("heartbeat_age_ms")
    hb_text = "never" if hb_age is None else f"{hb_age / 1000:.1f}s ago"
    pace = metrics["pace"]
    total = ctx["total_equity_usdc"]
    kill_buffer = ctx["kill_buffer_usdc"]
    cols = st.columns([1.2, 1.0, 2.2, 1.3, 1.3, 2.0])
    cols[0].markdown(
        f"<div class='hud-card'><div class='hud-title'>Engine Status</div><div>{_status_pill(display_status)}</div><div class='hud-sub'>{STATUS_LABELS.get(display_status, display_status)}</div></div>",
        unsafe_allow_html=True,
    )
    cols[1].markdown(
        f"<div class='hud-card'><div class='hud-title'>Heartbeat Age</div><div class='hud-value'>{hb_text}</div><div class='hud-sub'>pid {metrics.get('heartbeat',{}).get('pid','—') if metrics.get('heartbeat') else '—'}</div></div>",
        unsafe_allow_html=True,
    )
    cols[2].markdown(
        f"<div class='hud-card'><div class='hud-title'>Feed Health Matrix</div><div>{_feed_matrix(ctx)}</div><div class='hud-sub'>RO telemetry · no DB writes</div></div>",
        unsafe_allow_html=True,
    )
    pace_tone = "amber" if pace["boost_active"] else "cyan"
    cols[3].markdown(
        f"<div class='hud-card'><div class='hud-title'>Pace Controller</div><div>{_pill('BOOST' if pace['boost_active'] else 'NORMAL', pace_tone)}</div><div class='hud-sub'>{pace['trailing_trades_per_hour']:.2f}/h rolling 3h · target 13.5/h</div></div>",
        unsafe_allow_html=True,
    )
    cols[4].markdown(
        f"<div class='hud-card'><div class='hud-title'>Kill-Switch Buffer</div><div class='hud-value'>{format_usdc(total)}</div><div class='hud-sub'>floor {format_usdc(KILL_SWITCH_FLOOR_USDC)} · buffer {format_usdc(kill_buffer)}</div></div>",
        unsafe_allow_html=True,
    )
    cols[5].markdown(
        f"<div class='hud-card'><div class='hud-title'>Cooldowns</div><div>{_cooldown_badges(ctx)}</div><div class='hud-sub'>global 15m / streak_fade 45m per coin</div></div>",
        unsafe_allow_html=True,
    )


def _render_window_radar(st: Any, ctx: dict[str, Any]) -> None:
    meta = ctx["window_meta"]
    st.subheader("5-Asset Live Window Radar")
    left, right = st.columns([1, 3])
    left.markdown(
        f"<div class='hud-card'><div class='hud-title'>Global 15m Countdown</div><div class='hud-value'>{meta['countdown']}</div><div class='hud-sub'>{meta['stage']}</div><div class='hud-sub'>window: {meta.get('window_id') or '—'}</div></div>",
        unsafe_allow_html=True,
    )
    with right:
        rows = []
        for row in ctx["radar_rows"]:
            delta = row["delta_pct"]
            delta_text = "—" if delta is None else f"{delta:+.4f}%"
            z = row["z"]
            z_text = "—" if z is None else f"{z:+.3f}"
            rows.append({
                "Asset": row["asset"],
                "Spot(mid)": row["spot"] or "—",
                "S0 Strike": row["strike"] or "—",
                "Δ vs S0": delta_text,
                "z / thr": f"{z_text} / {row['z_threshold']:.2f}",
                "Streak": f"{row['streak_count']} {row['streak_dir']}",
                "UP bid/ask": f"{row['up_bid'] or '—'} / {row['up_ask'] or '—'}",
                "DOWN bid/ask": f"{row['down_bid'] or '—'} / {row['down_ask'] or '—'}",
                "Spread": row["spread"],
                "Early slot": row["slot_early"],
                "Lock slot": row["slot_lock"],
            })
        st.dataframe(rows, use_container_width=True, hide_index=True)


def _render_capital(st: Any, ctx: dict[str, Any]) -> None:
    b = ctx["balance"]
    total = ctx["total_equity_usdc"]
    pnl = ctx["pnl_usdc"]
    pnl_pct = ctx["pnl_pct"]
    st.subheader("Capital Telemetry & Polygon Redemption Queue")
    c = st.columns(5)
    c[0].metric("Available USDC", format_usdc(b["available_usdc"]))
    c[1].metric("Reserved USDC", format_usdc(b["reserved_usdc"]))
    c[2].metric("Locked Open USDC", format_usdc(b["locked_open_usdc"]))
    c[3].metric("Pending Redemption USDC", format_usdc(b["pending_redemption_usdc"]))
    c[4].metric("Total Equity", format_usdc(total), f"{format_usdc(pnl)} ({pnl_pct:+.2f}%)")

    chart_left, chart_right = st.columns(2)
    try:
        import plotly.graph_objects as go

        eq = ctx["metrics"].get("equity_curve", [])
        xs = list(range(len(eq)))
        ys = [row["total_equity_usdc"] / 1_000_000 for row in eq] or [STARTING_EQUITY_USDC / 1_000_000]
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=xs or [0], y=ys, mode="lines+markers", name="Total equity", line={"color": "#00F0FF", "width": 2}, marker={"size": 4}))
        fig.add_hline(y=STARTING_EQUITY_USDC / 1_000_000, line_dash="dot", line_color="#7D91A8", annotation_text="$40.00 baseline")
        fig.add_hline(y=KILL_SWITCH_FLOOR_USDC / 1_000_000, line_dash="dash", line_color="#FF4757", annotation_text="$30.00 kill-switch floor")
        fig.update_yaxes(title_text="USDC")
        fig.update_xaxes(title_text="Ledger seq (sample)")
        chart_left.plotly_chart(_plotly_dark_layout(fig, "Equity Curve", 320), use_container_width=True)

        fig2 = go.Figure()
        fig2.add_trace(go.Bar(name="Available", x=["Capital buckets"], y=[b["available_usdc"] / 1_000_000], marker_color="#2ED573"))
        fig2.add_trace(go.Bar(name="Reserved", x=["Capital buckets"], y=[b["reserved_usdc"] / 1_000_000], marker_color="#00F0FF"))
        fig2.add_trace(go.Bar(name="Locked open", x=["Capital buckets"], y=[b["locked_open_usdc"] / 1_000_000], marker_color="#FFB020"))
        fig2.add_trace(go.Bar(name="Pending redemption", x=["Capital buckets"], y=[b["pending_redemption_usdc"] / 1_000_000], marker_color="#A78BFA"))
        fig2.update_layout(barmode="stack")
        fig2.update_yaxes(title_text="USDC")
        # pace overlay as separate figure below would be crowded; add a small pace chart
        chart_right.plotly_chart(_plotly_dark_layout(fig2, "Capital Buckets (Stacked)", 320), use_container_width=True)

        pace = ctx["metrics"]["pace"]
        fig3 = go.Figure()
        fig3.add_trace(go.Bar(x=["Trailing 3h", "Target"], y=[pace["trailing_trades_per_hour"], pace["target_trades_per_hour"]], marker_color=["#00F0FF", "#7D91A8"], name="Trades/hr"))
        fig3.add_hline(y=13.5, line_dash="dash", line_color="#FFB020", annotation_text="13.5/hr target")
        fig3.update_yaxes(title_text="Trades / hour")
        chart_right.plotly_chart(_plotly_dark_layout(fig3, "Hourly Trade Pace", 260), use_container_width=True)
    except Exception:
        st.info("Plotly unavailable; showing tables only.")

    cash_lag = ctx["metrics"]["cash_lag"]
    st.markdown(
        f"<div class='small-muted'>Cash-lag rejections (trailing 24h): count={cash_lag['count']} · blocked notional={format_usdc(cash_lag['blocked_notional_usdc'])}</div>",
        unsafe_allow_html=True,
    )
    st.caption("Live redemption queue (winning settlements locked in pending redemption)")
    red_rows = []
    for row in ctx["redemption_rows"]:
        red_rows.append({
            "Order": row["order_id"],
            "Asset": row["asset"],
            "Strategy": row["strategy"],
            "Shares": row["shares"],
            "Payout": row["payout"],
            "Unlock at (ms)": row["unlock_at"],
            "Seconds remaining": row["remaining_sec"],
            "Resolution": row["resolution_status"],
            "Window": row["window_id"],
        })
    st.dataframe(red_rows or [{"info": "No pending redemptions"}], use_container_width=True, hide_index=True)


def _render_tabs(st: Any, ctx: dict[str, Any]) -> None:
    tab1, tab2, tab3 = st.tabs(["Strategy & Asset Performance", "Live Order Book & Execution Tape", "Chainlink Audit & System Events"])

    with tab1:
        strat_rows = ctx.get("strategy_rows", [])
        asset_rows = ctx.get("asset_rows", [])
        try:
            import plotly.graph_objects as go

            names = [r.get("strategy", "—") for r in strat_rows]
            fig = go.Figure()
            fig.add_trace(go.Bar(name="Win rate %", x=names, y=[float(r.get("win_rate", 0.0)) * 100 for r in strat_rows], marker_color="#00F0FF", yaxis="y"))
            fig.add_trace(go.Bar(name="Net PnL (USDC)", x=names, y=[int(r.get("net_pnl_usdc", 0)) / 1_000_000 for r in strat_rows], marker_color="#2ED573", yaxis="y2"))
            fig.update_layout(
                yaxis={"title": "Win rate %", "gridcolor": "rgba(255,255,255,0.06)"},
                yaxis2={"title": "Net PnL (USDC)", "overlaying": "y", "side": "right", "gridcolor": "rgba(255,255,255,0.0)"},
                barmode="group",
            )
            st.plotly_chart(_plotly_dark_layout(fig, "Strategy Win Rate & Net PnL", 340), use_container_width=True)
        except Exception:
            pass
        st.caption("Strategy comparison (all settled trades)")
        st.dataframe([{**r, "win_rate": f"{float(r.get('win_rate', 0.0)) * 100:.1f}%"} for r in strat_rows], use_container_width=True, hide_index=True)
        st.caption("Per-asset breakdown")
        st.dataframe([{**r, "win_rate": f"{float(r.get('win_rate', 0.0)) * 100:.1f}%"} for r in asset_rows], use_container_width=True, hide_index=True)

    with tab2:
        metrics = ctx.get("metrics", {})
        st.caption("Working orders")
        working = []
        now = int(ctx.get("now_ms") or 0)
        for o in metrics.get("working_orders", []):
            age_s = None
            signal_ts = o.get("signal_ts")
            if signal_ts is not None:
                age_s = max(0, (now - int(signal_ts)) // 1000)
            working.append({
                "Order": o.get("order_id", "—"),
                "Asset": o.get("asset", "—"),
                "Stage": o.get("stage", "—"),
                "Strategy": o.get("strategy", "—"),
                "Side": o.get("side", "—"),
                "Status": o.get("status", "—"),
                "Limit": o.get("limit_price", "—"),
                "Shares req": o.get("requested_shares", "—"),
                "Queue ahead": o.get("queue_ahead"),
                "Age (s)": age_s,
                "Timeout ts": o.get("timeout_ts"),
            })
        st.dataframe(working or [{"info": "No working orders"}], use_container_width=True, hide_index=True)

        lat = ctx.get("latency", {})
        l1, l2, l3, l4 = st.columns(4)
        l1.metric("Submit p50 (ms)", "—" if lat.get("submit_p50_ms") is None else str(lat.get("submit_p50_ms")))
        l2.metric("Submit p95 (ms)", "—" if lat.get("submit_p95_ms") is None else str(lat.get("submit_p95_ms")), f"target {lat.get('submit_target_p95_ms', 260)}ms")
        l3.metric("Cancel p50 (ms)", "—" if lat.get("cancel_p50_ms") is None else str(lat.get("cancel_p50_ms")))
        l4.metric("Cancel p95 (ms)", "—" if lat.get("cancel_p95_ms") is None else str(lat.get("cancel_p95_ms")), f"target {lat.get('cancel_target_p95_ms', 220)}ms")

        st.caption("Settled trades tape (filterable)")
        settlements = metrics.get("recent_settlements", [])
        f1, f2, f3 = st.columns(3)
        asset_filter = f1.selectbox("Asset", ["ALL", "BTC", "ETH", "SOL", "XRP", "DOGE"], index=0)
        strat_filter = f2.selectbox("Strategy", ["ALL", "streak_fade", "fair_value_maker", "window_lock"], index=0)
        search = f3.text_input("Search order/window", "")
        tape = []
        for s in settlements:
            asset = s.get("asset", "")
            strategy = s.get("strategy", "")
            if asset_filter != "ALL" and asset != asset_filter:
                continue
            if strat_filter != "ALL" and strategy != strat_filter:
                continue
            order_id = s.get("order_id", "")
            window_id = s.get("window_id", "")
            hay = f"{order_id} {window_id} {asset} {strategy}".lower()
            if search and search.lower() not in hay:
                continue
            pnl_net = s.get("pnl_net_usdc")
            fee = s.get("fee_usdc")
            tape.append({
                "Closed ts": s.get("closed_ts"),
                "Asset": asset or "—",
                "Strategy": strategy or "—",
                "Side": s.get("side", "—"),
                "Shares": s.get("shares", "—"),
                "Won": s.get("won"),
                "PnL net": format_usdc(int(pnl_net)) if pnl_net is not None else "—",
                "Fee": format_usdc(int(fee)) if fee is not None else "—",
                "Resolution": s.get("resolution_status", "—"),
                "Gamma": s.get("gamma_outcome") or "—",
                "Order": order_id or "—",
                "Window": window_id or "—",
            })
        st.dataframe(tape or [{"info": "No matching settlements"}], use_container_width=True, hide_index=True)

    with tab3:
        errs = ctx.get("reconcile_errors", [])
        if errs:
            st.error("Integrity: FAIL — " + " | ".join(errs))
        else:
            st.success("Integrity: PASS — db.reconcile() returned no errors")
        st.caption("Resolution reconciled (Gamma authoritative vs provisional)")
        st.dataframe(ctx.get("audit_rows") or [{"info": "No resolution_reconciled events"}], use_container_width=True, hide_index=True)
        st.caption("Live system events")
        events = []
        for e in ctx.get("events", [])[:80]:
            payload = e.get("payload", {})
            events.append({"id": e.get("id"), "ts": e.get("ts"), "kind": e.get("kind"), "payload": json.dumps(payload, sort_keys=True)[:300]})
        st.dataframe(events, use_container_width=True, hide_index=True)


def _render_live(st: Any, db_path: str) -> None:
    ctx = build_command_center_context(db_path)
    _render_top_bar(st, ctx)
    _render_window_radar(st, ctx)
    _render_capital(st, ctx)
    _render_tabs(st, ctx)
    st.caption(f"Read-only HUD · refreshed {time.strftime('%H:%M:%S')} local · DB={db_path} · port {ALLOWED_PORT} only")


def main() -> None:  # pragma: no cover - Streamlit UI
    import streamlit as st

    st.set_page_config(page_title="turbo-edge // JARVIS HUD", layout="wide", page_icon="◉")
    _inject_css(st)
    st.markdown("<div class='small-muted'>TURBO-EDGE // JARVIS QUANT COMMAND CENTER · PAPER MODE · LOCALHOST:8502</div>", unsafe_allow_html=True)
    db_path = _load_db_path()
    fragment = getattr(st, "fragment", None)
    if fragment is not None:
        @fragment(run_every=2)
        def _live() -> None:
            _render_live(st, db_path)

        _live()
    else:
        _render_live(st, db_path)
        st.caption("Auto-refresh requires Streamlit fragment support; refresh manually.")


if __name__ == "__main__":  # pragma: no cover - Streamlit entrypoint
    main()
