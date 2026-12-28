from __future__ import annotations

from decimal import Decimal

from turbo_edge.analytics import (
    asset_performance_rows,
    build_command_center_context,
    format_countdown_mmss,
    latency_summary,
    pending_redemption_rows,
    resolution_audit_rows,
    stage_for_elapsed,
    strategy_performance_rows,
)
from turbo_edge.dashboard import _render_tabs
from turbo_edge.db import init_db
from turbo_edge.domain import (
    Balance,
    Heartbeat,
    Order,
    OrderStatus,
    Role,
    Settlement,
    Side,
    Stage,
    Strategy,
    Window,
)


def _window(asset: str, t_start: int, *, strike: str = "100") -> Window:
    return Window(
        window_id=f"{asset.lower()}-updown-15m-{t_start}",
        asset=asset,
        t_start=t_start,
        t_end=t_start + 900,
        slug=f"{asset.lower()}-updown-15m-{t_start}",
        up_token_id=f"{asset}-up",
        down_token_id=f"{asset}-down",
        open_strike=Decimal(strike),
        created_ts=t_start * 1000,
        updated_ts=t_start * 1000,
    )


def _order(
    *,
    order_id: str,
    asset: str,
    window_id: str,
    stage: Stage,
    strategy: Strategy,
    side: Side,
    status: OrderStatus,
    signal_ts: int,
    arrival_ts: int | None = None,
    fill_ts: int | None = None,
    terminal_ts: int | None = None,
    cancel_signal_ts: int | None = None,
    cancel_arrival_ts: int | None = None,
    limit: str = "0.50",
    fill: str | None = None,
    shares: int = 5,
    principal: int = 2500000,
    fee: int = 0,
    cost: int = 2500000,
    reject_reason: str | None = None,
    queue_ahead: int | None = None,
    snapshot: dict | None = None,
) -> Order:
    return Order(
        order_id=order_id,
        window_id=window_id,
        asset=asset,
        stage=stage,
        strategy=strategy,
        side=side,
        intent_role=Role.MAKER if strategy != Strategy.WINDOW_LOCK else Role.TAKER,
        role=Role.MAKER if strategy != Strategy.WINDOW_LOCK else Role.TAKER,
        limit_price=Decimal(limit),
        fill_price=Decimal(fill) if fill else None,
        requested_shares=shares,
        shares=shares if status == OrderStatus.FILLED else 0,
        principal_usdc=principal if status == OrderStatus.FILLED else 0,
        fee_usdc=fee if status == OrderStatus.FILLED else 0,
        order_cost_usdc=cost,
        signal_ts=signal_ts,
        arrival_ts=arrival_ts,
        fill_ts=fill_ts,
        terminal_ts=terminal_ts,
        cancel_signal_ts=cancel_signal_ts,
        cancel_arrival_ts=cancel_arrival_ts,
        status=status,
        reject_reason=reject_reason,
        queue_ahead=queue_ahead,
        signal_snapshot=snapshot or {},
        created_ts=signal_ts,
        updated_ts=terminal_ts or arrival_ts or signal_ts,
    )


def _settlement(
    *,
    order_id: str,
    asset: str,
    window_id: str,
    stage: Stage,
    strategy: Strategy,
    side: Side,
    won: bool,
    payout: int,
    net: int,
    closed_ts: int,
    unlock_at: int | None,
    redeemed_ts: int | None = None,
    resolution_status: str = "verified",
    gamma_outcome: Side | None = None,
) -> Settlement:
    return Settlement(
        order_id=order_id,
        window_id=window_id,
        asset=asset,
        stage=stage,
        strategy=strategy,
        side=side,
        shares=5,
        cost_basis_usdc=2500000,
        fee_usdc=0,
        payout_usdc=payout,
        pnl_net_usdc=net,
        won=won,
        closed_ts=closed_ts,
        unlock_at=unlock_at,
        redeemed_ts=redeemed_ts,
        settlement_lag_sec=146 if won else None,
        open_strike=Decimal("100"),
        close_price=Decimal("101") if won else Decimal("99"),
        resolution_source="binance_1m_kline",
        gamma_outcome=gamma_outcome,
        gamma_verified=gamma_outcome is not None,
        resolution_status=resolution_status,
    )


def test_command_center_empty_db(tmp_path):
    db = init_db(tmp_path / "empty.db", starting_equity_usdc=40_000_000, now_ms=1_700_000_000_000)
    db.close()
    ctx = build_command_center_context(tmp_path / "empty.db", now_ms=1_700_000_000_000)
    assert ctx["total_equity_usdc"] == 40_000_000
    assert ctx["pnl_usdc"] == 0
    assert ctx["kill_buffer_usdc"] == 10_000_000
    assert ctx["redemption_rows"] == []
    assert ctx["audit_rows"] == []
    assert len(ctx["radar_rows"]) == 5
    assert all(row["slot_early"] == "FLAT" for row in ctx["radar_rows"])
    assert ctx["window_meta"]["stage"] == "NO WINDOW"


def test_stage_and_countdown_helpers():
    assert format_countdown_mmss(65_000) == "01:05"
    assert stage_for_elapsed(10_000) == "WARMUP [0s–30s]"
    assert stage_for_elapsed(60_000) == "STAGE 1: EARLY [30s–390s]"
    assert stage_for_elapsed(500_000) == "STAGE 2: LOCK [420s–855s]"
    assert stage_for_elapsed(880_000) == "HARD CUTOFF [870s+]"


def test_pending_redemption_rows_filters_and_sorts():
    now = 1_700_000_000_000
    rows = pending_redemption_rows(
        [
            _settlement(order_id="b", asset="ETH", window_id="w2", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, won=True, payout=5_000_000, net=200_000, closed_ts=now, unlock_at=now + 5_000),
            _settlement(order_id="a", asset="BTC", window_id="w1", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.UP, won=True, payout=5_000_000, net=100_000, closed_ts=now, unlock_at=now + 5_000),
            _settlement(order_id="c", asset="SOL", window_id="w3", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.DOWN, won=False, payout=0, net=-100_000, closed_ts=now, unlock_at=None),
            _settlement(order_id="d", asset="XRP", window_id="w4", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, won=True, payout=5_000_000, net=100_000, closed_ts=now, unlock_at=now - 1000, redeemed_ts=now),
        ],
        now,
    )
    assert [r["order_id"] for r in rows] == ["a", "b"]
    assert rows[0]["remaining_sec"] == 5
    assert rows[0]["payout_usdc"] == 5_000_000


def test_strategy_and_asset_breakdowns():
    settlements = [
        _settlement(order_id="1", asset="BTC", window_id="w1", stage=Stage.STAGE_EARLY, strategy=Strategy.STREAK_FADE, side=Side.UP, won=True, payout=5_000_000, net=2_500_000, closed_ts=1, unlock_at=2),
        _settlement(order_id="2", asset="BTC", window_id="w2", stage=Stage.STAGE_EARLY, strategy=Strategy.STREAK_FADE, side=Side.DOWN, won=False, payout=0, net=-2_500_000, closed_ts=2, unlock_at=None),
        _settlement(order_id="3", asset="ETH", window_id="w3", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, won=True, payout=5_000_000, net=200_000, closed_ts=3, unlock_at=4),
    ]
    strat = {r["strategy"]: r for r in strategy_performance_rows(settlements)}
    assert strat["streak_fade"]["trades"] == 2
    assert strat["streak_fade"]["wins"] == 1
    assert strat["streak_fade"]["losses"] == 1
    assert strat["window_lock"]["net_pnl_usdc"] == 200_000
    assets = {r["asset"]: r for r in asset_performance_rows(settlements)}
    assert assets["BTC"]["trades"] == 2
    assert assets["ETH"]["wins"] == 1
    assert assets["SOL"]["trades"] == 0


def test_resolution_audit_rows_extract_reconciled_events():
    rows = resolution_audit_rows([
        {"kind": "heartbeat", "payload": {}},
        {"kind": "resolution_reconciled", "ts": 123, "payload": {"asset": "BTC", "window_id": "w", "local_outcome": "Up", "gamma_outcome": "Down", "abs_log_move": "0.001", "threshold": "0.0025", "severity": "warning"}},
    ])
    assert len(rows) == 1
    assert rows[0]["asset"] == "BTC"
    assert rows[0]["gamma_outcome"] == "Down"


def test_latency_summary_percentiles():
    orders = [
        _order(order_id="o1", asset="BTC", window_id="w", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.UP, status=OrderStatus.CANCELED, signal_ts=1000, arrival_ts=1100, terminal_ts=1200, cancel_signal_ts=1200, cancel_arrival_ts=1300),
        _order(order_id="o2", asset="ETH", window_id="w", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.UP, status=OrderStatus.CANCELED, signal_ts=1000, arrival_ts=1200, terminal_ts=1300, cancel_signal_ts=1300, cancel_arrival_ts=1500),
    ]
    lat = latency_summary(orders)
    assert lat["submit_count"] == 2
    assert lat["submit_p50_ms"] == 150
    assert lat["submit_p95_ms"] == 195
    assert lat["cancel_p95_ms"] == 195


def test_command_center_context_active_windows_redemptions_and_audit(tmp_path):
    now = 1_700_000_000_000
    t_start = (now // 1000 // 900) * 900
    now = t_start * 1000 + 30_000  # 30s into window
    db = init_db(tmp_path / "hud.db", starting_equity_usdc=40_000_000, now_ms=now - 10_000)

    # Active windows for all assets
    for i, asset in enumerate(["BTC", "ETH", "SOL", "XRP", "DOGE"]):
        w = _window(asset, t_start, strike=str(100 + i))
        db.save_window(w)

    # Working and open orders with snapshots
    snap = {"mid": "101.2", "z": 1.25, "best_bid": "0.66", "favored_ask": "0.68", "side": "Up", "min_z": 0.9}
    working = _order(order_id="ord-work", asset="BTC", window_id=f"btc-updown-15m-{t_start}", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.UP, status=OrderStatus.OPEN, signal_ts=now - 5_000, arrival_ts=now - 4_800, snapshot=snap, queue_ahead=12)
    db.save_order(working)
    db.append_ledger(Balance(37_500_000, 2_500_000, 0, 0), ts=now - 4_800, reason="reserve", ref_id="ord-work")

    # Filled order + pending redemption
    filled = _order(order_id="ord-fill", asset="ETH", window_id=f"eth-updown-15m-{t_start}", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, status=OrderStatus.FILLED, signal_ts=now - 60_000, arrival_ts=now - 59_800, fill_ts=now - 59_800, terminal_ts=now - 59_800, fill="0.94", shares=5, principal=4_700_000, cost=4_727_300, snapshot={"mid": "101", "z": 1.1, "side": "Up"})
    # Adjust filled fields manually for realism
    filled.shares = 5
    filled.principal_usdc = 4_700_000
    filled.fee_usdc = 27_300
    filled.order_cost_usdc = 4_727_300
    db.save_order(filled)
    settlement = _settlement(order_id="ord-fill", asset="ETH", window_id=f"eth-updown-15m-{t_start}", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, won=True, payout=5_000_000, net=272_700, closed_ts=now - 10_000, unlock_at=now + 120_000, resolution_status="reconciled", gamma_outcome=Side.UP)
    db.save_settlement(settlement)
    # Final consistent balance: working reserve + pending redemption
    db.append_ledger(Balance(32_500_000, 2_500_000, 0, 5_000_000), ts=now - 9_500, reason="test_state", ref_id="state")

    db.add_event("resolution_reconciled", {
        "asset": "ETH", "window_id": f"eth-updown-15m-{t_start}", "local_outcome": "Down", "gamma_outcome": "Up", "abs_log_move": "0.001", "threshold": "0.0025", "severity": "warning"
    }, now - 9_000)
    db.set_heartbeat(Heartbeat(ts=now - 500, pid=56172, status="SCANNING", detail_json='{"asset_states":{"BTC":{"pm_fresh":true,"spot_fresh":true},"ETH":{"pm_fresh":true,"spot_fresh":true},"SOL":{"pm_fresh":true,"spot_fresh":true},"XRP":{"pm_fresh":true,"spot_fresh":true},"DOGE":{"pm_fresh":true,"spot_fresh":true}},"cooldown_until":0,"open_positions":[],"working_orders":["BTC"],"pace_boost":false,"integrity_ok":true}'))
    db.close()

    ctx = build_command_center_context(tmp_path / "hud.db", now_ms=now)
    assert ctx["window_meta"]["window_id"] == f"btc-updown-15m-{t_start}"
    assert ctx["window_meta"]["countdown"] == "14:30"
    assert ctx["window_meta"]["stage"] == "STAGE 1: EARLY [30s–390s]"
    btc = next(r for r in ctx["radar_rows"] if r["asset"] == "BTC")
    assert btc["slot_early"] == "WORKING"
    assert btc["strike"] is not None
    assert ctx["redemption_rows"][0]["order_id"] == "ord-fill"
    assert ctx["redemption_rows"][0]["remaining_sec"] == 120
    assert ctx["audit_rows"][0]["gamma_outcome"] == "Up"
    assert ctx["feed_health"]["binance_ws"] is True
    assert ctx["feed_health"]["polymarket_clob"] is True
    assert ctx["reconcile_errors"] == []


class _FakeTab:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeStreamlit:
    def __init__(self):
        self.dataframes = []
        self.metrics = []
        self.messages = []

    def tabs(self, names):
        return [_FakeTab() for _ in names]

    def caption(self, *args, **kwargs):
        self.messages.append(("caption", args))

    def dataframe(self, data, **kwargs):
        self.dataframes.append(data)

    def selectbox(self, label, options, index=0, **kwargs):
        return options[index]

    def text_input(self, label, value="", **kwargs):
        return value

    def columns(self, n):
        return [self for _ in range(n)]

    def metric(self, *args, **kwargs):
        self.metrics.append(args)

    def error(self, *args, **kwargs):
        self.messages.append(("error", args))

    def success(self, *args, **kwargs):
        self.messages.append(("success", args))

    def plotly_chart(self, *args, **kwargs):
        self.messages.append(("plotly", args))


def test_render_tabs_uses_real_db_rows_and_handles_missing_gamma(tmp_path):
    now = 1_700_000_000_000
    t_start = (now // 1000 // 900) * 900
    now = t_start * 1000 + 30_000
    db = init_db(tmp_path / "hud_render.db", starting_equity_usdc=40_000_000, now_ms=now - 10_000)

    for i, asset in enumerate(["BTC", "ETH", "SOL", "XRP", "DOGE"]):
        db.save_window(_window(asset, t_start, strike=str(100 + i)))

    # Working order (real row -> real analytics dict)
    working = _order(order_id="ord-work", asset="BTC", window_id=f"btc-updown-15m-{t_start}", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.UP, status=OrderStatus.OPEN, signal_ts=now - 5_000, arrival_ts=now - 4_800, snapshot={"mid": "101", "z": 0.5}, queue_ahead=3)
    db.save_order(working)
    db.append_ledger(Balance(37_500_000, 2_500_000, 0, 0), ts=now - 4_800, reason="reserve", ref_id="ord-work")

    # Populated settled row (has gamma_outcome)
    filled = _order(order_id="ord-fill", asset="ETH", window_id=f"eth-updown-15m-{t_start}", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, status=OrderStatus.FILLED, signal_ts=now - 60_000, arrival_ts=now - 59_800, fill_ts=now - 59_800, terminal_ts=now - 59_800, fill="0.94")
    filled.shares = 5
    filled.principal_usdc = 4_700_000
    filled.fee_usdc = 27_300
    filled.order_cost_usdc = 4_727_300
    db.save_order(filled)
    settled = _settlement(order_id="ord-fill", asset="ETH", window_id=f"eth-updown-15m-{t_start}", stage=Stage.STAGE_LOCK, strategy=Strategy.WINDOW_LOCK, side=Side.UP, won=True, payout=5_000_000, net=272_700, closed_ts=now - 10_000, unlock_at=now + 120_000, resolution_status="reconciled", gamma_outcome=Side.UP)
    db.save_settlement(settled)

    # Partially-settled / missing gamma row (real DB row with gamma_outcome NULL)
    filled2 = _order(order_id="ord-fill2", asset="SOL", window_id=f"sol-updown-15m-{t_start}", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.DOWN, status=OrderStatus.FILLED, signal_ts=now - 50_000, arrival_ts=now - 49_800, fill_ts=now - 49_800, terminal_ts=now - 49_800, fill="0.40")
    filled2.shares = 5
    filled2.principal_usdc = 2_000_000
    filled2.order_cost_usdc = 2_000_000
    db.save_order(filled2)
    partial = _settlement(order_id="ord-fill2", asset="SOL", window_id=f"sol-updown-15m-{t_start}", stage=Stage.STAGE_EARLY, strategy=Strategy.FAIR_VALUE_MAKER, side=Side.DOWN, won=False, payout=0, net=-2_000_000, closed_ts=now - 9_000, unlock_at=None, resolution_status="provisional", gamma_outcome=None)
    db.save_settlement(partial)
    db.append_ledger(Balance(32_500_000, 2_500_000, 0, 5_000_000), ts=now - 9_000, reason="test_state", ref_id="state")
    db.add_event("resolution_reconciled", {"asset": "ETH", "window_id": f"eth-updown-15m-{t_start}", "local_outcome": "Down", "gamma_outcome": "Up"}, now - 9_000)
    db.close()

    ctx = build_command_center_context(tmp_path / "hud_render.db", now_ms=now)
    # Inputs come from real analytics/db output (not hand-built dicts)
    settlements = ctx["metrics"]["recent_settlements"]
    assert any(s.get("gamma_outcome") == "Up" for s in settlements)
    assert any(s.get("gamma_outcome") is None for s in settlements)

    fake = _FakeStreamlit()
    _render_tabs(fake, ctx)  # must not raise on missing/None gamma_outcome

    # Ensure tape was rendered and missing gamma rendered as dash
    rendered = [row for df in fake.dataframes for row in (df if isinstance(df, list) else []) if isinstance(row, dict)]
    gamma_values = [row.get("Gamma") for row in rendered if "Gamma" in row]
    assert "Up" in gamma_values
    assert "—" in gamma_values
