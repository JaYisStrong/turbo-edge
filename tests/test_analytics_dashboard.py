
from pathlib import Path

import pytest

from turbo_edge.analytics import compute_metrics, generate_report
from turbo_edge.dashboard import ALLOWED_PORT, build_dashboard_context, validate_dashboard_port
from turbo_edge.db import init_db
from turbo_edge.replay import run_replay

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "day_24h.jsonl"


def test_empty_db_metrics_and_report(tmp_path):
    db_path = tmp_path / "empty.db"
    db = init_db(db_path, starting_equity_usdc=40_000_000, now_ms=1_700_000_100_000)
    db.close()
    metrics = compute_metrics(db_path, now_ms=1_700_000_100_000)
    assert metrics["total_equity_usdc"] == 40_000_000
    assert metrics["settled_24h"] == 0
    assert metrics["heartbeat_status"] == "OFFLINE"
    assert metrics["cash_lag"]["count"] == 0
    assert set(metrics["pnl_by_phase_24h"]) == {"early_impulse", "mid_momentum", "window_lock_agg"}
    report = generate_report(db_path, since_hours=24, now_ms=1_700_000_100_000)
    assert report["since_hours"] == 24.0
    assert "balance" in report


def test_dashboard_context_after_replay(tmp_path):
    db_path = tmp_path / "sim.db"
    result = run_replay(db_path, FIXTURE, seed=42)
    ctx = build_dashboard_context(db_path, now_ms=result["end_ts"])
    d = ctx["display"]
    assert d["mode_badge"] == "PAPER"
    assert d["equity"] == "$925.60"
    assert d["settled_24h"] == "360"
    assert d["cash_lag_count"] == "0"
    assert len(ctx["pnl_rows_24h"]) == 3
    assert ctx["metrics"]["window_conversion_24h"] == 0.75


def test_dashboard_port_guard():
    assert validate_dashboard_port(8502) == 8502
    for bad in (8501, 8503, 8504, 0, 80):
        with pytest.raises(ValueError):
            validate_dashboard_port(bad)
    assert ALLOWED_PORT == 8502


def test_launch_dashboard_builds_exec_command(tmp_path, monkeypatch):
    from turbo_edge import dashboard
    captured = {}
    def fake_execvpe(file, args, env):
        captured["file"] = file
        captured["args"] = args
        captured["env"] = env
        raise RuntimeError("exec")
    monkeypatch.setattr(dashboard.os, "execvpe", fake_execvpe)
    with pytest.raises(RuntimeError):
        dashboard.launch_dashboard(tmp_path / "sim.db", port=8502)
    assert captured["args"][0] == captured["file"]
    assert "-m" in captured["args"]
    assert "streamlit" in captured["args"]
    assert "8502" in captured["args"]
    assert "127.0.0.1" in captured["args"]
    assert captured["env"]["TURBO_EDGE_PAPER_MODE"] == "true"
    assert str(tmp_path / "sim.db") in captured["env"]["TURBO_EDGE_DB_PATH"]


def test_read_only_metrics_cannot_open_missing_db(tmp_path):
    with pytest.raises((OSError, ValueError, RuntimeError, Exception)):  # noqa: B017
        compute_metrics(tmp_path / "missing.db", now_ms=0)
