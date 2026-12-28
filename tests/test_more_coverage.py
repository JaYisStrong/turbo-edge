import io
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from turbo_edge.cli import main
from turbo_edge.clock import RealClock, VirtualClock
from turbo_edge.config import ConfigError, load_settings
from turbo_edge.db import Database, init_db
from turbo_edge.domain import OrderStatus, Role, Side, Stage, Strategy, Window
from turbo_edge.engine import Engine
from turbo_edge.latency import LatencyModel
from turbo_edge.live import BotLock, parse_sntp_offset_ms

T0 = 1_700_000_100


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(args), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_clocks():
    rc = RealClock()
    assert isinstance(rc.now_ms(), int)
    vc = VirtualClock(1000)
    assert vc.now_ms() == 1000
    vc.set(1005)
    assert vc.now_ms() == 1005
    vc.advance(5)
    assert vc.now_ms() == 1010
    with pytest.raises(ValueError):
        vc.set(1)
    with pytest.raises(ValueError):
        vc.advance(-1)


def test_config_validation(tmp_path):
    s = load_settings({"TURBO_EDGE_PAPER_MODE": "true", "TURBO_EDGE_DB_PATH": str(tmp_path / "x.db")})
    assert s.paper_mode is True
    assert s.dashboard_port == 8502
    with pytest.raises(ConfigError):
        load_settings({"TURBO_EDGE_PAPER_MODE": "false"})
    for invalid_paper_mode in ("True", "1", "yes", "on", " true"):
        with pytest.raises(ConfigError):
            load_settings({"TURBO_EDGE_PAPER_MODE": invalid_paper_mode})
    with pytest.raises(ConfigError):
        load_settings({"TURBO_EDGE_DASHBOARD_PORT": "9999"})
    with pytest.raises(ConfigError):
        load_settings({"TURBO_EDGE_STARTING_EQUITY_USDC": "nope"})
    with pytest.raises(ConfigError):
        load_settings({"TURBO_EDGE_STARTING_EQUITY_USDC": "-1"})
    with pytest.raises(ConfigError):
        load_settings({"TURBO_EDGE_SEED": "x"})


def test_bot_lock(tmp_path):
    lock = BotLock(tmp_path / "bot.lock")
    assert lock.acquire() is True
    lock2 = BotLock(tmp_path / "bot.lock")
    assert lock2.acquire() is False
    lock.release()
    assert lock2.acquire() is True
    lock2.release()


def test_parse_sntp_offset():
    assert parse_sntp_offset_ms("+0.012345 +/- 0.001") == pytest.approx(12.345)
    assert parse_sntp_offset_ms("-0.500000 foo") == pytest.approx(-500.0)
    assert parse_sntp_offset_ms("no offset") is None


def test_db_readonly_and_reconcile_empty(tmp_path):
    db_path = tmp_path / "d.db"
    db = init_db(db_path, starting_equity_usdc=40_000_000, now_ms=T0*1000)
    db.close()
    ro = Database(db_path, readonly=True)
    assert ro.get_balance().total_equity_usdc == 40_000_000
    assert ro.reconcile() == []
    ro.close()
    with pytest.raises(FileNotFoundError):
        Database(tmp_path / "missing.db", readonly=True)


def test_cli_help_and_bad_command():
    proc = subprocess.run([str(Path('.venv/bin/python')), '-m', 'turbo_edge', '--help'], cwd='.', capture_output=True, text=True)
    assert proc.returncode == 0
    assert 'init-db' in proc.stdout
    proc = subprocess.run([str(Path('.venv/bin/python')), '-m', 'turbo_edge', 'run', '--replay', 'x.jsonl', '--db', 'data/turbo_edge.db'], cwd='.', capture_output=True, text=True)
    assert proc.returncode != 0


def test_report_text_output(tmp_path):
    db = tmp_path / "db.db"
    init_db(db, starting_equity_usdc=40_000_000, now_ms=1).close()
    code, out, err = run_cli("report", "--db", str(db), "--since-hours", "24")
    assert code == 0
    assert "turbo-edge report" in out
    assert "SCANNING" in out or "OFFLINE" in out


def test_discovery_more(tmp_path):
    from turbo_edge.discovery import align_window_start, slug_for, to_prefetch, window_bounds
    assert align_window_start(1700000999) == 1700000100
    assert slug_for("BTC", 1700000100) == "btc-updown-15m-1700000100"
    assert window_bounds(1700000101) == (1700000100, 1700001000)
    assert to_prefetch(1700000100) == [1700000100, 1700001000]


def test_engine_window_lock_taker_fills_at_favored_ask(tmp_path):
    db = init_db(tmp_path / "b.db", starting_equity_usdc=40_000_000, now_ms=T0 * 1000)
    engine = Engine(db, latency=LatencyModel(42), seed=42)
    closes = [
        (
            T0 - 60 * (31 - i),
            Decimal("3000") * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996")),
        )
        for i in range(31)
    ]
    engine.seed_closes("ETH", closes)
    w = Window(
        window_id="eth-updown-15m-1700000100",
        asset="ETH",
        t_start=T0,
        t_end=T0 + 900,
        slug="eth-updown-15m-1700000100",
        up_token_id="u",
        down_token_id="d",
        open_strike=Decimal("3000"),
    )
    engine.open_window(w, T0 * 1000)
    engine.on_kline("ETH", T0 * 1000 + 60_000, w.t_start, Decimal("3000"), Decimal("3000"))
    ts = T0 * 1000 + 601_000
    mid = Decimal("3030")  # +1.0%
    engine.on_spot("ETH", ts, mid * Decimal("0.999999"), mid * Decimal("1.000001"))
    engine.on_book("ETH", Side.UP, ts, {Decimal("0.78"): 100}, {Decimal("0.79"): 100})
    engine.on_book("ETH", Side.DOWN, ts, {Decimal("0.19"): 100}, {Decimal("0.20"): 100})
    orders = db.list_orders()
    assert len(orders) == 1
    o = orders[0]
    assert o.order_id == f"ord:{w.window_id}:window_lock"
    assert o.stage is Stage.STAGE_LOCK
    assert o.strategy is Strategy.WINDOW_LOCK
    assert o.intent_role is Role.TAKER
    assert o.limit_price == Decimal("0.80")
    engine.advance_to(o.arrival_ts)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.FILLED
    assert o.role is Role.TAKER
    assert o.fill_price == Decimal("0.79")
    assert o.shares == 5
    assert o.principal_usdc == 3_950_000
    assert o.fee_usdc == 8_300
    assert db.reconcile() == []
    db.close()


def test_engine_risk_block_prevents_entries(tmp_path):
    db = init_db(tmp_path / "risk.db", starting_equity_usdc=40_000_000, now_ms=T0 * 1000)
    engine = Engine(db, latency=LatencyModel(42), seed=42)
    closes = [
        (T0 - 60 * (31 - i), Decimal("90000") * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996")))
        for i in range(31)
    ]
    engine.seed_closes("BTC", closes)
    w = Window(
        window_id="btc-updown-15m-1700000100",
        asset="BTC",
        t_start=T0,
        t_end=T0 + 900,
        slug="btc-updown-15m-1700000100",
        up_token_id="u",
        down_token_id="d",
        open_strike=Decimal("90000"),
    )
    engine.open_window(w, T0 * 1000)
    engine.on_kline("BTC", T0 * 1000 + 60_000, w.t_start, Decimal("90000"), Decimal("90000"))
    state = db.get_risk_state()
    state.killswitch_halted = True
    state.killswitch_reason = "daily_drawdown"
    db.save_risk_state(state)
    ts = T0 * 1000 + 61_000
    mid = Decimal("90450")
    engine.on_spot("BTC", ts, mid * Decimal("0.999999"), mid * Decimal("1.000001"))
    engine.on_book("BTC", Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
    engine.on_book("BTC", Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    assert db.list_orders() == []
    status = engine.tick(ts)
    assert status == "KILL_SWITCH"
    db.close()


def test_main_module_entrypoint():
    proc = subprocess.run([str(Path('.venv/bin/python')), '-m', 'turbo_edge', 'report', '--help'], cwd='.', capture_output=True, text=True)
    assert proc.returncode == 0
    assert '--json' in proc.stdout

def test_bot_lock_context_manager(tmp_path):
    from turbo_edge.live import BotLock
    l1 = BotLock(tmp_path / "b.lock")
    l2 = BotLock(tmp_path / "b.lock")
    with l1:
        with pytest.raises(RuntimeError):
            l2.__enter__()
    # release when not acquired is no-op
    l3 = BotLock(tmp_path / "c.lock")
    l3.release()
