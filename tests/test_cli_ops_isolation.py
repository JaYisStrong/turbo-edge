import io
import json
import os
import stat
import subprocess
from pathlib import Path

from turbo_edge.cli import DEFAULT_RESET_REASON, main
from turbo_edge.db import init_db

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "day_24h.jsonl"


def run_cli(*args, env=None):
    out, err = io.StringIO(), io.StringIO()
    old = os.environ.copy()
    try:
        if env:
            os.environ.update(env)
        code = main(list(args), stdout=out, stderr=err)
    finally:
        os.environ.clear()
        os.environ.update(old)
    return code, out.getvalue(), err.getvalue()


def test_init_db_report_reset_and_replay_cli(tmp_path):
    db = tmp_path / "paper.db"
    code, out, err = run_cli("init-db", "--db", str(db))
    assert code == 0, err
    payload = json.loads(out)
    assert payload["paper_mode"] is True
    assert payload["schema_version"] == "2"
    assert payload["journal_mode"].lower() == "wal"
    assert payload["total_equity_usdc"] == 40_000_000

    # report json
    code, out, err = run_cli("report", "--db", str(db), "--since-hours", "24", "--json")
    assert code == 0, err
    report = json.loads(out)
    assert report["settled_24h"] == 0
    assert report["mode"] == "paper"
    assert set(report["pnl_by_strategy_24h"]) == {"streak_fade", "fair_value_maker", "window_lock"}
    assert report["pace"]["boost_active"] is True
    assert report["pace"]["fresh_bootstrap"] is True
    assert report["pace"]["target_trades_per_hour"] == 13.5

    # human-readable report includes strategy breakdown and pace controller
    code, out, err = run_cli("report", "--db", str(db), "--since-hours", "24")
    assert code == 0, err
    assert "pace controller: BOOST" in out
    assert "fair_value_maker" in out
    assert "streak_fade" in out
    assert "window_lock" in out

    # reset-killswitch
    # force latch first
    d = init_db(db, starting_equity_usdc=40_000_000, now_ms=1)
    st = d.get_risk_state()
    st.killswitch_halted = True
    st.killswitch_reason = "daily_drawdown"
    st.day_anchor_equity_usdc = 40_000_000
    st.streak_cooldowns = {"BTC": 9_999}
    st.updated_ts = 1
    d.save_risk_state(st)
    d.close()
    code, out, err = run_cli("reset-killswitch", "--db", str(db), "--reason", "manual review")
    assert code == 0, err
    reset = json.loads(out)
    assert reset["killswitch_halted"] is False
    assert reset["previous_killswitch_halted"] is True
    assert reset["reason"] == "manual review"
    d = init_db(db, starting_equity_usdc=40_000_000, now_ms=1)
    assert d.get_risk_state().streak_cooldowns == {"BTC": 9_999}
    d.close()

    # replay requires simulation db / refuses production path
    code, out, err = run_cli("run", "--replay", str(FIXTURE), "--seed", "42")
    assert code != 0
    assert "simulation" in err.lower() or "requires --db" in err.lower()

    sim = tmp_path / "sim.db"
    code, out, err = run_cli("run", "--replay", str(FIXTURE), "--db", str(sim), "--seed", "42")
    assert code == 0, err
    result = json.loads(out)
    assert result["windows"] == 480
    assert result["settled_24h"] == 398
    assert result["reconcile_errors"] == []


def test_reset_killswitch_without_reason_clears_latch_and_audits(tmp_path):
    db_path = tmp_path / "reset.db"
    d = init_db(db_path, starting_equity_usdc=40_000_000, now_ms=1)
    st = d.get_risk_state()
    st.killswitch_halted = True
    st.killswitch_reason = "resolution_mismatch"
    st.killswitch_ts = 1
    st.updated_ts = 1
    d.save_risk_state(st)
    d.close()

    code, out, err = run_cli("reset-killswitch", "--db", str(db_path))
    assert code == 0, err
    reset = json.loads(out)
    assert reset["killswitch_halted"] is False
    assert reset["previous_killswitch_halted"] is True
    assert reset["reason"] == DEFAULT_RESET_REASON

    d = init_db(db_path, starting_equity_usdc=40_000_000, now_ms=1)
    state = d.get_risk_state()
    assert state.killswitch_halted is False
    assert state.killswitch_reason is None
    assert state.killswitch_ts is None
    events = d.list_events(limit=10)
    audit = next(e for e in events if e["kind"] == "killswitch_reset")
    assert audit["payload"]["reason"] == DEFAULT_RESET_REASON
    assert audit["payload"]["reset_id"] == reset["reset_id"]
    assert audit["payload"]["previous_halted"] is True
    d.close()


def test_dashboard_port_guard_cli(tmp_path):
    db = tmp_path / "db.db"
    init_db(db, starting_equity_usdc=40_000_000, now_ms=1).close()
    code, out, err = run_cli("dashboard", "--db", str(db), "--port", "8501")
    assert code != 0
    assert "8502" in err


def test_ops_files_and_isolation():
    bot = ROOT / "ops/launchd/com.jay.turbo-edge.bot.plist"
    ui = ROOT / "ops/launchd/com.jay.turbo-edge.ui.plist"
    for p in (bot, ui):
        text = p.read_text()
        assert "com.jay.turbo-edge" in text
        assert "<key>KeepAlive</key>" in text
        assert "<true/>" in text
        assert "8502" in text
        assert "TURBO_EDGE_PAPER_MODE" in text
    # labels
    assert "com.jay.turbo-edge.bot" in bot.read_text()
    assert "com.jay.turbo-edge.ui" in ui.read_text()
    # scripts exist and executable
    for s in (ROOT / "ops/install_launchd.sh", ROOT / "ops/uninstall_launchd.sh"):
        assert s.exists()
        mode = s.stat().st_mode
        assert mode & stat.S_IXUSR

    # plutil
    proc = subprocess.run(["plutil", "-lint", str(bot), str(ui)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # isolation scan: no forbidden ports/credential terms in source/ops
    forbidden = ["fifteen-edge", "8501", "8504", "private_key", "mnemonic", "clob_auth", "api_key"]
    for path in list((ROOT / "src").rglob("*.py")) + list((ROOT / "ops").rglob("*")) + [ROOT / "pyproject.toml"]:
        if path.is_dir():
            continue
        text = path.read_text(errors="ignore").lower()
        for token in forbidden:
            assert token.lower() not in text, f"{token} found in {path}"

    # no mutated fifteen-edge project (existence check only; we did not touch it)
    assert Path("/Users/johnpaulculala/projects/fifteen-edge").exists()
