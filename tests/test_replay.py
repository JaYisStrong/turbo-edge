from collections import Counter
from pathlib import Path

import pytest

from turbo_edge.analytics import generate_report
from turbo_edge.db import Database
from turbo_edge.domain import Strategy
from turbo_edge.replay import (
    FixtureLine,
    ReplayError,
    build_events,
    load_fixture,
    run_replay,
    run_replay_lines,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "day_24h.jsonl"


def test_fixture_loads_and_has_expected_v2_shape():
    lines = load_fixture(FIXTURE)
    assert len(lines) == 480
    assert {line.asset for line in lines} == {"BTC", "ETH", "SOL", "XRP", "DOGE"}
    counts = Counter(line.scenario for line in lines)
    assert counts["no_signal"] == 82
    assert sum(v for k, v in counts.items() if k.startswith("streak_fade_")) == 74
    assert sum(v for k, v in counts.items() if k.startswith("fair_value_maker_")) == 168
    assert sum(v for k, v in counts.items() if k.startswith("window_lock_")) == 156
    # Realistic mixed outcomes: every strategy has both wins and losses.
    for strategy in ("streak_fade", "fair_value_maker", "window_lock"):
        assert sum(v for k, v in counts.items() if k.startswith(strategy) and k.endswith("_win")) > 0
        assert sum(v for k, v in counts.items() if k.startswith(strategy) and k.endswith("_loss")) > 0


def test_full_24h_replay_acceptance_and_determinism(tmp_path):
    db1 = tmp_path / "sim1.db"
    r1 = run_replay(db1, FIXTURE, seed=42)
    assert r1["windows"] == 480
    assert r1["orders"] == 398
    assert r1["settled_24h"] == 398
    assert r1["settled_24h"] >= 300
    assert r1["wins"] == 268
    assert r1["losses"] == 130
    assert r1["wins"] > 0 and r1["losses"] > 0
    assert r1["distinct_settled_windows"] == 398
    assert r1["conversion_24h"] == pytest.approx(398 / 480)
    assert r1["pnl_net_usdc"] == 61_043_440
    assert r1["fees_usdc"] == 2_356_560
    assert r1["equity_usdc"] == "$101.04"
    assert r1["reconcile_errors"] == []
    assert r1["end_ts"] > 0
    assert r1["by_strategy"] == {
        "streak_fade": {
            "trades": 74,
            "wins": 35,
            "losses": 39,
            "pnl_net_usdc": 27_000_000,
            "fees_usdc": 0,
        },
        "fair_value_maker": {
            "trades": 168,
            "wins": 112,
            "losses": 56,
            "pnl_net_usdc": 47_600_000,
            "fees_usdc": 0,
        },
        "window_lock": {
            "trades": 156,
            "wins": 121,
            "losses": 35,
            "pnl_net_usdc": -13_556_560,
            "fees_usdc": 2_356_560,
        },
    }

    db2 = tmp_path / "sim2.db"
    r2 = run_replay(db2, FIXTURE, seed=42)
    assert r1 == r2

    # verify DB state
    db = Database(db1, readonly=True)
    try:
        orders = db.list_orders(limit=1000)
        settlements = db.list_settlements(limit=1000)
        assert len(orders) == 398
        assert len(settlements) == 398
        assert all(o.status.value == "FILLED" for o in orders)
        assert len({o.order_id for o in orders}) == 398
        assert all(o.order_id == f"ord:{o.window_id}:{o.strategy.value}" for o in orders)
        assert all(s.stage == s.strategy.stage for s in settlements)
        assert all(s.redeemed_ts is not None for s in settlements)
        for settlement in settlements:
            if settlement.won:
                assert settlement.unlock_at is not None
                assert settlement.redeemed_ts >= settlement.unlock_at
                assert 60 <= settlement.settlement_lag_sec <= 150
            else:
                assert settlement.unlock_at is None
                assert settlement.settlement_lag_sec is None
                assert settlement.redeemed_ts == settlement.closed_ts
        assert {s.strategy for s in settlements} == set(Strategy)
        assert db.reconcile() == []
    finally:
        db.close()


def test_replay_report_matches_v2_metrics(tmp_path):
    db = tmp_path / "sim.db"
    result = run_replay(db, FIXTURE, seed=42)
    report = generate_report(db, since_hours=24, now_ms=result["end_ts"])
    assert report["settled_24h"] == 398
    assert report["window_conversion_24h"] == pytest.approx(398 / 480)
    assert report["pnl_by_strategy_24h"]["streak_fade"]["trades"] == 74
    assert report["pnl_by_strategy_24h"]["streak_fade"]["wins"] == 35
    assert report["pnl_by_strategy_24h"]["fair_value_maker"]["trades"] == 168
    assert report["pnl_by_strategy_24h"]["fair_value_maker"]["wins"] == 112
    assert report["pnl_by_strategy_24h"]["window_lock"]["trades"] == 156
    assert report["pnl_by_strategy_24h"]["window_lock"]["wins"] == 121
    assert report["cash_lag"]["count"] == 0
    assert set(report["cash_lag"]["by_strategy"]) == {
        "streak_fade",
        "fair_value_maker",
        "window_lock",
    }
    pace = report["pace"]
    assert pace["boost_active"] is False
    assert pace["fresh_bootstrap"] is False
    assert pace["initialized_ts"] == 1_798_329_600_000
    assert pace["trailing_3h_settled"] == 50
    assert pace["trailing_trades_per_hour"] == pytest.approx(50 / 3)
    assert pace["target_trades_per_hour"] == 13.5
    assert set(report["risk"]["streak_cooldowns"]) == {"BTC", "ETH", "SOL", "XRP", "DOGE"}


def test_replay_rejects_existing_nonfresh_db(tmp_path):
    db = tmp_path / "sim.db"
    db.write_text("not empty")
    with pytest.raises(ReplayError):
        run_replay(db, FIXTURE, seed=42)


def test_replay_validation_and_empty_lines(tmp_path):
    with pytest.raises(ReplayError):
        run_replay_lines(tmp_path / "empty.db", [], seed=42)
    with pytest.raises(ReplayError):
        load_fixture_lines(tmp_path, ["not json"])
    with pytest.raises(ReplayError):
        load_fixture_lines(tmp_path, ['{"asset":"NOPE","t_start":1700000100,"scenario":"no_signal"}'])
    with pytest.raises(ReplayError):
        load_fixture_lines(tmp_path, ['{"asset":"BTC","t_start":1700000101,"scenario":"no_signal"}'])
    with pytest.raises(ReplayError):
        load_fixture_lines(tmp_path, ['{"asset":"BTC","t_start":1700000100,"scenario":"legacy_scenario"}'])
    with pytest.raises(ReplayError):
        load_fixture_lines(tmp_path, ['{"asset":"BTC","t_start":"bad","scenario":"no_signal"}'])
    with pytest.raises(ReplayError):
        load_fixture_lines(
            tmp_path,
            [
                '{"asset":"BTC","t_start":1700000100,"scenario":"no_signal"}',
                '{"asset":"BTC","t_start":1700000100,"scenario":"no_signal"}',
            ],
        )


def load_fixture_lines(tmp_path, raw_lines):
    path = tmp_path / "bad.jsonl"
    path.write_text("\n".join(raw_lines) + "\n")
    return load_fixture(path)


def test_requested_strategy_scenarios_build_events():
    lines = [
        FixtureLine("BTC", 1_700_000_100, "streak_fade_up_loss"),
        FixtureLine("ETH", 1_700_000_100, "fair_value_maker_down_win"),
        FixtureLine("SOL", 1_700_000_100, "window_lock_up_win"),
        FixtureLine("XRP", 1_700_000_100, "no_signal"),
    ]
    events = build_events(lines)
    assert events
    assert {event.kind for event in events} >= {"open", "kline", "spot", "book"}


def test_insufficient_cash_lag_scenario(tmp_path):
    # Small equity means the fair-value maker order cannot be reserved.
    lines = [FixtureLine("BTC", 1_700_000_100, "fair_value_maker_up_win")]
    db_path = tmp_path / "small.db"
    result = run_replay_lines(db_path, lines, seed=42, starting_equity_usdc=1_000_000)
    assert result["orders"] == 1
    assert result["settled_24h"] == 0
    report = generate_report(db_path, since_hours=24, now_ms=result["end_ts"])
    lag = report["cash_lag"]
    assert lag["count"] == 1
    assert lag["by_strategy"]["fair_value_maker"]["count"] == 1
    assert lag["by_asset"]["BTC"]["count"] == 1
    assert lag["blocked_notional_usdc"] > 0
