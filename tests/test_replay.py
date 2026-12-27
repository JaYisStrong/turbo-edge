from pathlib import Path

import pytest

from turbo_edge.analytics import generate_report
from turbo_edge.db import Database
from turbo_edge.replay import FixtureLine, ReplayError, load_fixture, run_replay, run_replay_lines

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "day_24h.jsonl"


def test_fixture_loads_and_has_expected_shape():
    lines = load_fixture(FIXTURE)
    assert len(lines) == 480
    assert {line.asset for line in lines} == {"BTC", "ETH", "SOL", "XRP", "DOGE"}
    assert sum(1 for line in lines if line.scenario == "no_signal") == 120
    assert sum(1 for line in lines if line.scenario.startswith("phase_a_")) == 360


def test_full_24h_replay_acceptance_and_determinism(tmp_path):
    db1 = tmp_path / "sim1.db"
    r1 = run_replay(db1, FIXTURE, seed=42)
    assert r1["windows"] == 480
    assert r1["orders"] == 360
    assert r1["settled_24h"] == 360
    assert r1["wins"] == 360
    assert r1["losses"] == 0
    assert r1["conversion_24h"] == 0.75
    assert r1["pnl_net_usdc"] == 885_600_000
    assert r1["fees_usdc"] == 0
    assert r1["reconcile_errors"] == []
    assert r1["end_ts"] > 0

    db2 = tmp_path / "sim2.db"
    r2 = run_replay(db2, FIXTURE, seed=42)
    assert r1 == r2

    # verify DB state
    db = Database(db1, readonly=True)
    try:
        orders = db.list_orders(limit=1000)
        settlements = db.list_settlements(limit=1000)
        assert len(orders) == 360
        assert len(settlements) == 360
        assert all(o.status.value == "FILLED" for o in orders)
        assert all(s.redeemed_ts is not None and s.redeemed_ts >= s.unlock_at for s in settlements)
        assert all(60 <= s.settlement_lag_sec <= 150 for s in settlements)
        assert db.reconcile() == []
    finally:
        db.close()


def test_replay_report_matches_metrics(tmp_path):
    db = tmp_path / "sim.db"
    result = run_replay(db, FIXTURE, seed=42)
    report = generate_report(db, since_hours=24, now_ms=result["end_ts"])
    assert report["settled_24h"] == 360
    assert report["window_conversion_24h"] == 0.75
    assert report["pnl_by_phase_24h"]["early_impulse"]["trades"] == 360
    assert report["cash_lag"]["count"] == 0


def test_replay_rejects_existing_nonfresh_db(tmp_path):
    db = tmp_path / "sim.db"
    db.write_text("not empty")
    with pytest.raises(ReplayError):
        run_replay(db, FIXTURE, seed=42)


def test_insufficient_cash_lag_scenario(tmp_path):
    # small equity means many phase A orders cannot be reserved/arrive-funded
    lines = [FixtureLine("BTC", 1_700_000_100, "phase_a_up")]
    result = run_replay_lines(tmp_path / "small.db", lines, seed=42, starting_equity_usdc=1_000_000)
    assert result["orders"] == 1
    assert result["settled_24h"] == 0
