import json
from decimal import ROUND_DOWN, Decimal

from turbo_edge import ledger, risk
from turbo_edge.db import init_db
from turbo_edge.domain import (
    CancelReason,
    Order,
    OrderStatus,
    Role,
    Settlement,
    Side,
    Stage,
    Strategy,
    Window,
)
from turbo_edge.engine import Engine
from turbo_edge.latency import LatencyModel

T0 = 1_700_000_100
BASE = {
    "BTC": Decimal("90000"),
    "ETH": Decimal("3000"),
    "SOL": Decimal("150"),
    "XRP": Decimal("2.2"),
    "DOGE": Decimal("0.2"),
}


def make_window(asset="BTC", t_start=T0, open_strike=None):
    return Window(
        window_id=f"{asset.lower()}-updown-15m-{t_start}",
        asset=asset,
        t_start=t_start,
        t_end=t_start + 900,
        slug=f"{asset.lower()}-updown-15m-{t_start}",
        up_token_id=f"up-{asset}-{t_start}",
        down_token_id=f"down-{asset}-{t_start}",
        open_strike=open_strike,
    )


def setup_engine(tmp_path, name="t.db", equity=40_000_000, seed=42, now_ms=None):
    db = init_db(
        tmp_path / name,
        starting_equity_usdc=equity,
        now_ms=T0 * 1000 if now_ms is None else now_ms,
    )
    engine = Engine(db, latency=LatencyModel(seed), seed=seed)
    return db, engine


def make_klines(
    asset="BTC",
    t_start=T0,
    base=None,
    prior_outcomes=(Side.UP, Side.DOWN, Side.UP),
):
    """45 one-minute klines covering the three windows before ``t_start``.

    The final close is scaled to ``base`` so the next window starts continuously.
    """
    base = BASE[asset] if base is None else base
    raw = []
    price = Decimal(1)
    move = Decimal("0.0006")
    wiggle = Decimal("0.0005")
    for win_index, side in enumerate(prior_outcomes):
        win_start = t_start - (3 - win_index) * 900
        sign = 1 if side is Side.UP else -1
        trend = Decimal(sign) * move / Decimal(15)
        for minute in range(15):
            open_time = win_start + minute * 60
            open_price = price
            w = Decimal(0) if minute == 14 else (wiggle if minute % 2 == 0 else -wiggle)
            close_price = open_price * (Decimal(1) + trend + w)
            raw.append((open_time, open_price, close_price))
            price = close_price
    scale = base / price
    return [(ot, op * scale, cp * scale) for ot, op, cp in raw]


def seed_history(
    engine,
    asset="BTC",
    base=None,
    t_start=T0,
    prior_outcomes=(Side.UP, Side.DOWN, Side.UP),
):
    engine.seed_klines(asset, make_klines(asset, t_start, base, prior_outcomes))


def open_ready_window(engine, asset="BTC", base=None, t_start=T0, *, strike=True):
    base = BASE[asset] if base is None else base
    w = make_window(asset, t_start, open_strike=base if strike else None)
    engine.open_window(w, t_start * 1000)
    engine.on_kline(asset, t_start * 1000 + 60_000, w.t_start, base, base)
    return w


def _spot(engine, asset, ts, mid):
    engine.on_spot(asset, ts, mid * Decimal("0.999999"), mid * Decimal("1.000001"))


def emit_fair_signal(engine, asset="BTC", base=None, ts=None, *, side=Side.UP):
    base = BASE[asset] if base is None else base
    if ts is None:
        ts = T0 * 1000 + 61_000
    mid = base * (Decimal("1.005") if side is Side.UP else Decimal("0.995"))
    _spot(engine, asset, ts, mid)
    if side is Side.UP:
        engine.on_book(asset, Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    else:
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
        engine.on_book(asset, Side.UP, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})


def signal_fair(
    engine,
    asset="BTC",
    base=None,
    t_start=T0,
    *,
    side=Side.UP,
    elapsed_ms=61_000,
):
    base = BASE[asset] if base is None else base
    w = open_ready_window(engine, asset, base, t_start)
    ts = t_start * 1000 + elapsed_ms
    emit_fair_signal(engine, asset, base, ts, side=side)
    return w, ts


def emit_streak_signal(engine, asset="BTC", base=None, ts=None, *, streak_side=Side.UP):
    base = BASE[asset] if base is None else base
    if ts is None:
        ts = T0 * 1000 + 61_000
    _spot(engine, asset, ts, base)
    fade = streak_side.opposite
    if fade is Side.DOWN:
        engine.on_book(asset, Side.UP, ts, {Decimal("0.60"): 100}, {Decimal("0.61"): 100})
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    else:
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.60"): 100}, {Decimal("0.61"): 100})
        engine.on_book(asset, Side.UP, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})


def signal_streak(
    engine,
    asset="BTC",
    base=None,
    t_start=T0,
    *,
    streak_side=Side.UP,
    prior_outcomes=None,
    elapsed_ms=61_000,
):
    base = BASE[asset] if base is None else base
    if prior_outcomes is None:
        prior_outcomes = (streak_side, streak_side, streak_side)
    seed_history(engine, asset, base, t_start, prior_outcomes=prior_outcomes)
    w = open_ready_window(engine, asset, base, t_start)
    ts = t_start * 1000 + elapsed_ms
    emit_streak_signal(engine, asset, base, ts, streak_side=streak_side)
    return w, ts


def emit_lock_signal(engine, asset="BTC", base=None, ts=None, *, side=Side.UP):
    base = BASE[asset] if base is None else base
    if ts is None:
        ts = T0 * 1000 + 600_000
    mid = base * (Decimal("1.008") if side is Side.UP else Decimal("0.992"))
    _spot(engine, asset, ts, mid)
    if side is Side.UP:
        engine.on_book(asset, Side.UP, ts, {Decimal("0.78"): 100}, {Decimal("0.79"): 100})
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.19"): 100}, {Decimal("0.20"): 100})
    else:
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.78"): 100}, {Decimal("0.79"): 100})
        engine.on_book(asset, Side.UP, ts, {Decimal("0.19"): 100}, {Decimal("0.20"): 100})


def signal_lock(
    engine,
    asset="BTC",
    base=None,
    t_start=T0,
    *,
    side=Side.UP,
    elapsed_ms=600_000,
):
    base = BASE[asset] if base is None else base
    w = open_ready_window(engine, asset, base, t_start)
    ts = t_start * 1000 + elapsed_ms
    emit_lock_signal(engine, asset, base, ts, side=side)
    return w, ts


def settle_at_close(engine, window, close_price):
    engine.on_kline(
        window.asset,
        window.t_end_ms,
        window.t_end - 60,
        window.open_strike,
        Decimal(close_price),
        closed=True,
    )


def make_filled_order(
    order_id,
    asset,
    window_id,
    *,
    stage=Stage.STAGE_EARLY,
    strategy=Strategy.FAIR_VALUE_MAKER,
    side=Side.UP,
    limit_price=Decimal("0.59"),
    fill_price=None,
    shares=5,
    principal=2_950_000,
    fee=0,
    cost=None,
    fill_ts=T0 * 1000 + 61_500,
):
    fill_price = limit_price if fill_price is None else fill_price
    cost = principal + fee if cost is None else cost
    return Order(
        order_id=order_id,
        window_id=window_id,
        asset=asset,
        stage=stage,
        strategy=strategy,
        side=side,
        intent_role=Role.TAKER if strategy is Strategy.WINDOW_LOCK else Role.MAKER,
        limit_price=limit_price,
        requested_shares=shares,
        order_cost_usdc=cost,
        signal_ts=fill_ts - 500,
        signal_snapshot={},
        status=OrderStatus.FILLED,
        role=Role.TAKER if strategy is Strategy.WINDOW_LOCK else Role.MAKER,
        shares=shares,
        fill_price=fill_price,
        principal_usdc=principal,
        fee_usdc=fee,
        fill_ts=fill_ts,
        terminal_ts=fill_ts,
        created_ts=fill_ts - 500,
        updated_ts=fill_ts,
    )


def reserve_and_fill(db, order):
    ledger.reserve_funds(db, order.order_cost_usdc, ts=order.signal_ts, ref_id=order.order_id)
    ledger.fill_funds(
        db,
        order_cost_usdc=order.order_cost_usdc,
        principal_usdc=order.principal_usdc,
        fee_usdc=order.fee_usdc,
        ts=order.fill_ts,
        ref_id=order.order_id,
    )
    db.save_order(order)


def test_fair_value_maker_fill_and_win_settlement(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    orders = db.list_orders()
    assert len(orders) == 1
    o = orders[0]
    assert o.order_id == f"ord:{w.window_id}:fair_value_maker"
    assert o.stage is Stage.STAGE_EARLY
    assert o.strategy is Strategy.FAIR_VALUE_MAKER
    assert o.side is Side.UP
    assert o.intent_role is Role.MAKER
    assert o.limit_price == Decimal("0.59")
    assert o.order_cost_usdc == 3_010_480
    assert o.status in {OrderStatus.IN_FLIGHT, OrderStatus.OPEN}
    arrival = o.arrival_ts
    assert arrival is not None and arrival > ts
    engine.advance_before(arrival)
    assert db.get_order(o.order_id).status is OrderStatus.IN_FLIGHT
    engine.advance_to(arrival)
    o = db.get_order(o.order_id)
    assert o.status is OrderStatus.OPEN
    assert o.role is Role.MAKER
    assert o.timeout_ts == arrival + 45_000
    assert o.queue_ahead == 0
    engine.on_book(
        "BTC", Side.UP, arrival + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    o = db.get_order(o.order_id)
    assert o.status is OrderStatus.FILLED
    assert o.role is Role.MAKER
    assert o.fill_price == Decimal("0.59")
    assert o.principal_usdc == 2_950_000
    assert o.fee_usdc == 0
    assert db.get_balance().locked_open_usdc == 2_950_000

    settle_at_close(engine, w, Decimal("90180"))
    s = db.get_settlement(o.order_id)
    assert s is not None
    assert s.won is True
    assert s.stage is Stage.STAGE_EARLY
    assert s.strategy is Strategy.FAIR_VALUE_MAKER
    assert s.payout_usdc == 5_000_000
    assert s.pnl_net_usdc == 2_050_000
    assert s.settlement_lag_sec is not None and 60 <= s.settlement_lag_sec <= 150
    assert s.unlock_at is not None
    assert s.unlock_at == w.t_end_ms + s.settlement_lag_sec * 1000
    assert db.get_balance().pending_redemption_usdc == 5_000_000
    assert db.reconcile() == []

    engine.advance_to(s.unlock_at)
    s = db.get_settlement(o.order_id)
    assert s is not None and s.redeemed_ts == s.unlock_at
    bal = db.get_balance()
    assert bal.available_usdc == 42_050_000
    assert bal.pending_redemption_usdc == 0
    assert bal.total_equity_usdc == 42_050_000
    assert db.reconcile() == []
    db.close()


def test_rejection_insufficient_settled_cash(tmp_path):
    db, engine = setup_engine(tmp_path, equity=1_000_000)
    seed_history(engine)
    w, ts = signal_fair(engine)
    orders = db.list_orders()
    assert len(orders) == 1
    order = orders[0]
    assert order.status is OrderStatus.REJECTED
    assert order.reject_reason == "insufficient_settled_cash"
    assert order.stage is Stage.STAGE_EARLY
    assert order.strategy is Strategy.FAIR_VALUE_MAKER
    assert order.terminal_ts == ts
    assert db.reconcile() == []
    db.close()


def test_timeout_cancel_releases_reserve(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    o = db.get_order(o.order_id)
    assert o.status is OrderStatus.OPEN
    timeout_ts = o.timeout_ts
    assert timeout_ts == o.arrival_ts + 45_000
    engine.advance_to(timeout_ts + 5_000)
    o = db.get_order(o.order_id)
    assert o.status is OrderStatus.CANCELED
    assert o.cancel_reason == CancelReason.TIMEOUT.value
    assert o.cancel_signal_ts == timeout_ts
    bal = db.get_balance()
    assert bal.available_usdc == 40_000_000
    assert bal.reserved_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_recovery_cancels_phantom_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    assert db.get_order(o.order_id).status == OrderStatus.OPEN
    engine2 = Engine(db, latency=LatencyModel(42), seed=42)
    errors = engine2.recover(T0 * 1000 + 120_000)
    assert errors == []
    assert engine2.integrity_ok is True
    o2 = db.get_order(o.order_id)
    assert o2.status is OrderStatus.CANCELED
    assert o2.cancel_reason == CancelReason.RESTART_RECONCILE.value
    bal = db.get_balance()
    assert bal.reserved_usdc == 0
    assert bal.available_usdc == 40_000_000
    assert db.reconcile() == []
    db.close()


def test_gamma_boundary_mismatch_reconciles_to_gamma_without_killswitch(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, _ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book(
        "BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    settle_at_close(engine, w, Decimal("90180"))
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None and settlement.won is True
    assert db.get_balance().pending_redemption_usdc == 5_000_000
    ok = engine.verify_gamma("BTC", w.window_id, Side.DOWN, w.t_end_ms + 10_000)
    assert ok is True
    risk_state = db.get_risk_state()
    assert risk_state.killswitch_halted is False
    assert risk_state.killswitch_reason is None
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None
    assert settlement.gamma_outcome is Side.DOWN
    assert settlement.gamma_verified is True
    assert settlement.resolution_status == "reconciled"
    assert settlement.won is False
    assert settlement.payout_usdc == 0
    assert settlement.pnl_net_usdc == -2_950_000
    assert settlement.unlock_at is None
    assert settlement.redeemed_ts == settlement.closed_ts
    window = db.get_window(w.window_id)
    assert window is not None
    assert window.outcome is Side.DOWN
    assert window.gamma_outcome is Side.DOWN
    assert window.resolution_status == "reconciled"
    bal = db.get_balance()
    assert bal.available_usdc == 37_050_000
    assert bal.pending_redemption_usdc == 0
    assert bal.total_equity_usdc == 37_050_000
    assert db.reconcile() == []
    events = db.list_events(limit=20)
    reconciled = next(e for e in events if e["kind"] == "resolution_reconciled")
    assert reconciled["payload"]["asset"] == "BTC"
    assert reconciled["payload"]["window_id"] == w.window_id
    assert reconciled["payload"]["local_outcome"] == "Up"
    assert reconciled["payload"]["gamma_outcome"] == "Down"
    assert reconciled["payload"]["severity"] == "warning"
    assert not any(e["kind"] == "resolution_mismatch" for e in events)
    db.close()


def test_gamma_boundary_mismatch_reconciles_provisional_loss_to_win_and_redeems(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, _ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book(
        "BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    settle_at_close(engine, w, Decimal("89900"))
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None and settlement.won is False
    assert settlement.payout_usdc == 0
    assert db.get_balance().total_equity_usdc == 37_050_000
    assert engine.verify_gamma("BTC", w.window_id, Side.UP, w.t_end_ms + 10_000) is True
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None
    assert settlement.won is True
    assert settlement.payout_usdc == 5_000_000
    assert settlement.pnl_net_usdc == 2_050_000
    assert settlement.unlock_at is not None
    assert settlement.redeemed_ts is None
    assert settlement.gamma_outcome is Side.UP
    assert settlement.gamma_verified is True
    assert settlement.resolution_status == "reconciled"
    bal = db.get_balance()
    assert bal.pending_redemption_usdc == 5_000_000
    assert bal.total_equity_usdc == 42_050_000
    assert db.reconcile() == []
    engine.advance_to(settlement.unlock_at)
    redeemed = db.get_settlement(o.order_id)
    assert redeemed is not None and redeemed.redeemed_ts == redeemed.unlock_at
    bal = db.get_balance()
    assert bal.pending_redemption_usdc == 0
    assert bal.available_usdc == 42_050_000
    assert db.reconcile() == []
    db.close()


def test_gamma_mismatch_beyond_threshold_latches_killswitch_without_ledger_mutation(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, _ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book(
        "BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    settle_at_close(engine, w, Decimal("90500"))
    bal_before = db.get_balance()
    ts = w.t_end_ms + 10_000
    ok = engine.verify_gamma("BTC", w.window_id, Side.DOWN, ts)
    assert ok is False
    risk_state = db.get_risk_state()
    assert risk_state.killswitch_halted is True
    assert risk_state.killswitch_reason == "resolution_mismatch"
    assert risk_state.killswitch_ts == ts
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None
    assert settlement.gamma_outcome is Side.DOWN
    assert settlement.gamma_verified is False
    assert settlement.resolution_status == "mismatch"
    assert settlement.won is True
    window = db.get_window(w.window_id)
    assert window is not None
    assert window.outcome is Side.UP
    assert window.gamma_outcome is Side.DOWN
    assert window.resolution_status == "mismatch"
    assert db.get_balance() == bal_before
    assert db.reconcile() == []
    events = db.list_events(limit=20)
    mismatch = next(e for e in events if e["kind"] == "resolution_mismatch")
    assert mismatch["payload"]["reason"] == "spot_move_exceeds_threshold"
    assert "abs_log_move" in mismatch["payload"]
    assert not any(e["kind"] == "resolution_reconciled" for e in events)
    db.close()


def test_gamma_malformed_outcome_latches_killswitch_without_ledger_mutation(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, _ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book(
        "BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    settle_at_close(engine, w, Decimal("90180"))
    bal_before = db.get_balance()
    ts = w.t_end_ms + 10_000
    ok = engine.verify_gamma("BTC", w.window_id, None, ts)
    assert ok is False
    risk_state = db.get_risk_state()
    assert risk_state.killswitch_halted is True
    assert risk_state.killswitch_reason == "resolution_mismatch"
    settlement = db.get_settlement(o.order_id)
    assert settlement is not None
    assert settlement.gamma_outcome is None
    assert settlement.gamma_verified is False
    assert settlement.resolution_status == "mismatch"
    assert settlement.won is True
    window = db.get_window(w.window_id)
    assert window is not None
    assert window.gamma_outcome is None
    assert window.resolution_status == "mismatch"
    assert db.get_balance() == bal_before
    assert db.reconcile() == []
    events = db.list_events(limit=20)
    mismatch = next(e for e in events if e["kind"] == "resolution_mismatch")
    assert mismatch["payload"]["reason"] == "malformed_outcome_prices"
    assert mismatch["payload"]["gamma_outcome"] is None
    assert not any(e["kind"] == "resolution_reconciled" for e in events)
    db.close()


def test_killswitch_latches_and_reset_reanchors(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book(
        "BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    settle_at_close(engine, w, Decimal("89900"))
    bal = db.get_balance()
    assert bal.total_equity_usdc == 37_050_000
    db.close()

    db, engine = setup_engine(tmp_path, name="k.db")
    st = db.get_risk_state()
    tripped_state, tripped = risk.evaluate_killswitch(st, 30_000_000, T0 * 1000)
    assert tripped
    db.save_risk_state(tripped_state)
    assert db.get_risk_state().killswitch_halted

    from turbo_edge.cli import reset_killswitch

    result = reset_killswitch(db.path, "manual review", now_ms=T0 * 1000 + 10)
    assert result["killswitch_halted"] is False
    assert result["day_anchor_equity_usdc"] == 40_000_000
    assert result["reason"] == "manual review"
    rs = db.get_risk_state()
    assert not rs.killswitch_halted
    db.close()


def test_status_and_heartbeat_all_states(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    ts = T0 * 1000 + 61_000
    status = engine.tick(ts, force_heartbeat=True)
    assert status == "FEED_DEGRADED"
    hb = db.get_heartbeat()
    assert hb is not None
    assert hb.status == "FEED_DEGRADED"
    detail = json.loads(hb.detail_json)
    assert detail["pace_boost"] is True
    assert detail["integrity_ok"] is True
    assert detail["asset_states"]["BTC"]["sigma_ready"] is True
    assert detail["asset_states"]["BTC"]["spot_fresh"] is False

    # Fresh feeds for every asset produce SCANNING.
    for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        _spot(engine, asset, ts, BASE[asset])
        engine.on_book(asset, Side.UP, ts, {Decimal("0.49"): 100}, {Decimal("0.50"): 100})
        engine.on_book(asset, Side.DOWN, ts, {Decimal("0.49"): 100}, {Decimal("0.50"): 100})
    assert engine.status(ts + 1) == "SCANNING"

    state = db.get_risk_state()
    state.cooldown_until = ts + 900_000
    db.save_risk_state(state)
    assert engine.status(ts + 1) == "COOLDOWN"

    state = db.get_risk_state()
    state.cooldown_until = 0
    state.killswitch_halted = True
    state.killswitch_reason = "test"
    db.save_risk_state(state)
    assert engine.status(ts + 1) == "KILL_SWITCH"

    state = db.get_risk_state()
    state.killswitch_halted = False
    state.killswitch_reason = None
    db.save_risk_state(state)
    filled = make_filled_order("ord:open", "BTC", "btc-open-window")
    engine.filled_unsettled[filled.order_id] = filled
    assert engine.status(ts + 2) == "OPEN"

    engine.filled_unsettled.clear()
    working = Order(
        order_id="ord:working",
        window_id="btc-working-window",
        asset="BTC",
        stage=Stage.STAGE_EARLY,
        strategy=Strategy.FAIR_VALUE_MAKER,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.59"),
        requested_shares=5,
        order_cost_usdc=3_010_480,
        signal_ts=ts,
        signal_snapshot={},
        status=OrderStatus.IN_FLIGHT,
        arrival_ts=ts + 300,
        created_ts=ts,
        updated_ts=ts,
    )
    engine.working_orders[working.order_id] = working
    assert engine.status(ts + 2) == "WORKING"
    engine.working_orders.clear()
    assert engine.status(ts + 2) == "SCANNING"
    db.close()


def test_fourth_loss_triggers_cooldown_and_cancels_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = open_ready_window(engine)

    fill = make_filled_order("ord:btc-loss", "BTC", w.window_id)
    reserve_and_fill(db, fill)
    engine.filled_unsettled[fill.order_id] = fill

    eth_order = Order(
        order_id="ord:eth-in-flight",
        window_id="eth-updown-15m-1700000100",
        asset="ETH",
        stage=Stage.STAGE_EARLY,
        strategy=Strategy.FAIR_VALUE_MAKER,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.59"),
        requested_shares=5,
        order_cost_usdc=3_010_480,
        signal_ts=T0 * 1000 + 300_000,
        arrival_ts=T0 * 1000 + 300_200,
        signal_snapshot={},
        status=OrderStatus.IN_FLIGHT,
        role=None,
        created_ts=T0 * 1000 + 300_000,
        updated_ts=T0 * 1000 + 300_000,
    )
    ledger.reserve_funds(db, eth_order.order_cost_usdc, ts=eth_order.signal_ts, ref_id=eth_order.order_id)
    db.save_order(eth_order)
    engine.working_orders[eth_order.order_id] = eth_order

    state = db.get_risk_state()
    state.loss_streak = 3
    db.save_risk_state(state)

    closed_ts = w.t_end_ms
    settlements = engine.settle_window(
        "BTC", w.window_id, closed_ts, Decimal("89900"), "adversarial_test"
    )
    assert len(settlements) == 1
    settlement = settlements[0]
    assert settlement.pnl_net_usdc == -2_950_000
    assert settlement.stage is Stage.STAGE_EARLY
    assert settlement.strategy is Strategy.FAIR_VALUE_MAKER

    cooldown = db.get_risk_state()
    assert cooldown.cooldown_until == closed_ts + 900_000
    assert cooldown.loss_streak == 0

    eth_after = db.get_order(eth_order.order_id)
    assert eth_after is not None
    assert eth_after.status is OrderStatus.CANCELED
    assert eth_after.cancel_reason == CancelReason.RISK_COOLDOWN.value
    assert engine.working_orders == {}
    bal = db.get_balance()
    assert bal.available_usdc == 37_050_000
    assert bal.reserved_usdc == 0
    assert bal.locked_open_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_killswitch_trips_at_exact_floor_and_rollover_reanchors(tmp_path):
    db, engine = setup_engine(tmp_path)

    principal = 11_000_000
    ledger.reserve_funds(db, principal, ts=T0 * 1000, ref_id="drop")
    ledger.fill_funds(
        db,
        order_cost_usdc=principal,
        principal_usdc=principal,
        fee_usdc=0,
        ts=T0 * 1000 + 1,
        ref_id="drop",
    )
    ledger.settle_position(
        db,
        principal_usdc=principal,
        payout_usdc=0,
        ts=T0 * 1000 + 2,
        ref_id="drop",
    )
    assert db.get_balance().total_equity_usdc == 29_000_000

    state = db.get_risk_state()
    state.day_utc = "2023-11-14"
    db.save_risk_state(state)

    midnight_ms = 1_700_006_400_000
    engine._refresh_risk(midnight_ms)

    rolled = db.get_risk_state()
    assert rolled.day_utc == "2023-11-15"
    assert rolled.day_anchor_equity_usdc == 29_000_000
    assert rolled.killswitch_halted is False
    assert any(event["kind"] == "day_rollover" for event in db.list_events(limit=10))
    db.close()


def test_killswitch_trips_at_exact_floor(tmp_path):
    db, engine = setup_engine(tmp_path)
    principal = 10_000_000
    ledger.reserve_funds(db, principal, ts=T0 * 1000, ref_id="drop")
    ledger.fill_funds(
        db,
        order_cost_usdc=principal,
        principal_usdc=principal,
        fee_usdc=0,
        ts=T0 * 1000 + 1,
        ref_id="drop",
    )
    ledger.settle_position(
        db, principal_usdc=principal, payout_usdc=0, ts=T0 * 1000 + 2, ref_id="drop"
    )
    assert db.get_balance().total_equity_usdc == 30_000_000
    now_ms = T0 * 1000 + 3
    engine._refresh_risk(now_ms)
    state = db.get_risk_state()
    assert state.killswitch_halted is True
    assert state.killswitch_reason == "daily_drawdown"
    assert state.killswitch_ts == now_ms
    events = db.list_events(limit=10)
    trip = next(event for event in events if event["kind"] == "kill_switch_tripped")
    assert trip["payload"]["floor_usdc"] == 30_000_000
    assert risk.entry_block_reason(state, now_ms) == "killswitch"
    db.close()


def test_pending_redemption_does_not_make_insufficient_cash_spendable(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)

    principal = 39_000_000
    ledger.reserve_funds(db, principal, ts=T0 * 1000, ref_id="pending-position")
    ledger.fill_funds(
        db,
        order_cost_usdc=principal,
        principal_usdc=principal,
        fee_usdc=0,
        ts=T0 * 1000 + 1,
        ref_id="pending-position",
    )
    ledger.settle_position(
        db,
        principal_usdc=29_000_000,
        payout_usdc=20_000_000,
        ts=T0 * 1000 + 2,
        ref_id="pending-position",
    )
    balance = db.get_balance()
    assert balance.available_usdc == 1_000_000
    assert balance.pending_redemption_usdc == 20_000_000

    signal_fair(engine)
    order = db.list_orders()[0]
    assert order.status is OrderStatus.REJECTED
    assert order.reject_reason == "insufficient_settled_cash"
    db.close()


def test_cancel_pending_fill_tie_wins_and_later_fill_is_canceled(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    order = db.list_orders()[0]
    engine.advance_to(order.arrival_ts)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN

    engine.trigger_cancel(order.order_id, order.arrival_ts + 100, CancelReason.TIMEOUT.value)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.CANCEL_PENDING
    cancel_arrival = order.cancel_arrival_ts
    assert cancel_arrival is not None

    # A fill arriving exactly at cancel_arrival_ts wins.
    engine.advance_before(cancel_arrival)
    engine.on_book(
        "BTC", Side.UP, cancel_arrival, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    engine.advance_to(cancel_arrival)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.FILLED
    db.close()

    db2, engine2 = setup_engine(tmp_path, name="cancel-after.db")
    seed_history(engine2)
    w2, ts2 = signal_fair(engine2)
    order2 = db2.list_orders()[0]
    engine2.advance_to(order2.arrival_ts)
    order2 = db2.get_order(order2.order_id)
    assert order2.status is OrderStatus.OPEN
    engine2.trigger_cancel(
        order2.order_id, order2.arrival_ts + 100, CancelReason.TIMEOUT.value
    )
    order2 = db2.get_order(order2.order_id)
    cancel_arrival2 = order2.cancel_arrival_ts
    assert cancel_arrival2 is not None

    engine2.advance_to(cancel_arrival2)
    order2 = db2.get_order(order2.order_id)
    assert order2.status is OrderStatus.CANCELED

    engine2.on_book(
        "BTC", Side.UP, cancel_arrival2 + 1, {Decimal("0.57"): 100}, {Decimal("0.59"): 100}
    )
    order2 = db2.get_order(order2.order_id)
    assert order2.status is OrderStatus.CANCELED
    db2.close()


def test_maker_queue_clear_requires_strictly_more_than_snapshot(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    order = db.list_orders()[0]

    limit = order.limit_price
    engine.on_book(
        "BTC", Side.UP, order.arrival_ts - 1, {limit: 4}, {Decimal("0.60"): 100}
    )
    engine.advance_to(order.arrival_ts)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN
    assert order.queue_ahead == 4

    engine.on_trade("BTC", Side.UP, order.arrival_ts + 200, limit, 4)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN

    engine.on_trade("BTC", Side.UP, order.arrival_ts + 300, limit, 1)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.FILLED
    db.close()


def test_global_position_cap_counts_working_and_inflight_orders(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w = open_ready_window(engine)
    ts = T0 * 1000 + 61_000

    for index, asset in enumerate(("ETH", "ETH", "SOL", "SOL", "XRP", "XRP", "DOGE")):
        stage = Stage.STAGE_EARLY if index % 2 == 0 else Stage.STAGE_LOCK
        strategy = (
            Strategy.FAIR_VALUE_MAKER if stage is Stage.STAGE_EARLY else Strategy.WINDOW_LOCK
        )
        order = make_filled_order(
            f"ord:syn:{index}",
            asset,
            f"{asset}-window-{index}",
            stage=stage,
            strategy=strategy,
        )
        engine.filled_unsettled[order.order_id] = order

    by_cap = Order(
        order_id="ord:syn:working",
        window_id="doge-working-window",
        asset="DOGE",
        stage=Stage.STAGE_EARLY,
        strategy=Strategy.FAIR_VALUE_MAKER,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.59"),
        requested_shares=5,
        order_cost_usdc=3_010_480,
        signal_ts=ts,
        signal_snapshot={},
        status=OrderStatus.IN_FLIGHT,
        arrival_ts=ts + 300,
        created_ts=ts,
        updated_ts=ts,
    )
    engine.working_orders[by_cap.order_id] = by_cap
    assert engine._active_exposure_count() == 8
    assert engine._active_exposure_count("BTC") == 0

    emit_fair_signal(engine, "BTC", None, ts)
    assert db.list_orders() == []

    engine.working_orders.pop(by_cap.order_id)
    assert engine._active_exposure_count() == 7
    emit_fair_signal(engine, "BTC", None, ts + 500)
    assert len(db.list_orders()) == 1
    assert db.list_orders()[0].order_id == f"ord:{w.window_id}:fair_value_maker"
    assert db.list_orders()[0].status is OrderStatus.IN_FLIGHT
    db.close()


def test_per_asset_cap_counts_filled_and_working_orders(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w = open_ready_window(engine)
    ts = T0 * 1000 + 61_000

    filled = make_filled_order("ord:btc-old", "BTC", "btc-old-window-1")
    engine.filled_unsettled[filled.order_id] = filled
    working = Order(
        order_id="ord:btc-working",
        window_id="btc-old-window-2",
        asset="BTC",
        stage=Stage.STAGE_LOCK,
        strategy=Strategy.WINDOW_LOCK,
        side=Side.UP,
        intent_role=Role.TAKER,
        limit_price=Decimal("0.80"),
        requested_shares=5,
        order_cost_usdc=4_040_000,
        signal_ts=ts,
        signal_snapshot={},
        status=OrderStatus.IN_FLIGHT,
        arrival_ts=ts + 300,
        created_ts=ts,
        updated_ts=ts,
    )
    engine.working_orders[working.order_id] = working
    assert engine._active_exposure_count("BTC") == 2
    assert engine._active_exposure_count() == 2

    emit_fair_signal(engine, "BTC", None, ts)
    assert db.list_orders() == []

    engine.working_orders.pop(working.order_id)
    assert engine._active_exposure_count("BTC") == 1
    emit_fair_signal(engine, "BTC", None, ts + 500)
    orders = db.list_orders()
    assert len(orders) == 1
    assert orders[0].order_id == f"ord:{w.window_id}:fair_value_maker"
    db.close()


def test_hard_cutoff_rejects_in_flight_and_cancels_all_working_states(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = open_ready_window(engine)
    cutoff_ms = w.t_start_ms + 870_000
    cost = 3_010_480
    specs = (
        (OrderStatus.IN_FLIGHT, Stage.STAGE_EARLY, Strategy.FAIR_VALUE_MAKER, "BTC", w.window_id),
        (OrderStatus.OPEN, Stage.STAGE_EARLY, Strategy.STREAK_FADE, "ETH", "eth-window"),
        (OrderStatus.CANCEL_PENDING, Stage.STAGE_LOCK, Strategy.WINDOW_LOCK, "SOL", "sol-window"),
    )
    for index, (state, stage, strategy, asset, window_id) in enumerate(specs):
        order = Order(
            order_id=f"ord:cutoff:{index}",
            window_id=window_id,
            asset=asset,
            stage=stage,
            strategy=strategy,
            side=Side.UP,
            intent_role=Role.MAKER,
            limit_price=Decimal("0.59"),
            requested_shares=5,
            order_cost_usdc=cost,
            signal_ts=cutoff_ms - 100,
            arrival_ts=cutoff_ms,
            signal_snapshot={},
            status=state,
            role=Role.MAKER if state is not OrderStatus.IN_FLIGHT else None,
            created_ts=cutoff_ms - 100,
            updated_ts=cutoff_ms - 100,
        )
        ledger.reserve_funds(db, cost, ts=cutoff_ms - 100, ref_id=order.order_id)
        db.save_order(order)
        engine.working_orders[order.order_id] = order

    in_flight = engine.working_orders["ord:cutoff:0"]
    engine._on_arrival(in_flight.order_id, cutoff_ms)
    rejected = db.get_order(in_flight.order_id)
    assert rejected.status is OrderStatus.REJECTED
    assert rejected.reject_reason == "window_closed"

    for index in (1, 2):
        order = engine.working_orders[f"ord:cutoff:{index}"]
        assert engine._force_cancel(order, cutoff_ms, CancelReason.WINDOW_CLOSE.value)
        assert db.get_order(order.order_id).status is OrderStatus.CANCELED
        assert engine._force_cancel(order, cutoff_ms, CancelReason.WINDOW_CLOSE.value) is False
    assert engine.working_orders == {}
    bal = db.get_balance()
    assert bal.available_usdc == 40_000_000
    assert bal.reserved_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_hard_cutoff_timer_cancels_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = open_ready_window(engine)
    cost = 2_950_000
    order = Order(
        order_id="ord:cutoff:timer",
        window_id=w.window_id,
        asset="BTC",
        stage=Stage.STAGE_EARLY,
        strategy=Strategy.STREAK_FADE,
        side=Side.DOWN,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.39"),
        requested_shares=5,
        order_cost_usdc=cost,
        signal_ts=T0 * 1000,
        signal_snapshot={},
        status=OrderStatus.OPEN,
        role=Role.MAKER,
        created_ts=T0 * 1000,
        updated_ts=T0 * 1000,
    )
    ledger.reserve_funds(db, cost, ts=T0 * 1000, ref_id=order.order_id)
    db.save_order(order)
    engine.working_orders[order.order_id] = order

    engine.advance_to(w.t_start_ms + 870_000)
    after = db.get_order(order.order_id)
    assert after.status is OrderStatus.CANCELED
    assert after.cancel_reason == CancelReason.WINDOW_CLOSE.value
    assert engine.working_orders == {}
    assert db.get_balance().reserved_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_arrival_reservation_missing_rejects_without_double_release(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    order = db.list_orders()[0]
    engine.advance_before(order.arrival_ts)

    ledger_rows_before = len(db.list_ledger(limit=1000))
    db.conn.execute(
        "UPDATE account_ledger SET reserved_usdc = 0 "
        "WHERE seq = (SELECT MAX(seq) FROM account_ledger)"
    )
    engine._on_arrival(order.order_id, order.arrival_ts)
    arrived = db.get_order(order.order_id)
    assert arrived.status is OrderStatus.REJECTED
    assert arrived.reject_reason == "insufficient_settled_cash_at_arrival"
    assert db.get_balance().reserved_usdc == 0
    assert len(db.list_ledger(limit=1000)) == ledger_rows_before
    db.close()


def test_tick_size_change_is_stored_and_quantizes_limit_down(tmp_path):
    db, engine = setup_engine(tmp_path)
    engine.on_tick_size_change("BTC", Side.UP, Decimal("0.001"), T0 * 1000)
    assert engine.active_tick_sizes[("BTC", Side.UP)] == Decimal("0.001")
    engine.on_tick_size_change("BTC", Side.UP, Decimal("0"), T0 * 1000 + 1)
    assert engine.active_tick_sizes[("BTC", Side.UP)] == Decimal("0.001")
    quantized = Decimal("0.5755").quantize(Decimal("0.001"), rounding=ROUND_DOWN)
    assert quantized == Decimal("0.575")
    assert any(event["kind"] == "tick_size_change" for event in db.list_events(limit=10))
    db.close()


def test_invalid_polymarket_reseed_is_logged_and_cancels_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_history(engine)
    w, ts = signal_fair(engine)
    order = db.list_orders()[0]
    engine.advance_to(order.arrival_ts)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN

    engine.handle_invalid_pm_book("BTC", order.arrival_ts + 100, "token-up", "REST 500")
    state = engine.states["BTC"]
    assert state.pm_last_ts == {Side.UP: 0, Side.DOWN: 0}
    canceled = db.get_order(order.order_id)
    assert canceled.status is OrderStatus.CANCELED
    assert canceled.cancel_reason == CancelReason.FEED_RESET.value
    events = db.list_events(limit=10)
    assert any(event["kind"] == "invalid_book" for event in events)
    assert db.get_balance().available_usdc == 40_000_000
    assert db.reconcile() == []
    db.close()


def test_startup_recovery_fetches_missing_close_and_settles_once(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = make_window("BTC", open_strike=Decimal("90000"))
    db.save_window(w)

    order = make_filled_order(
        "ord:recovery",
        "BTC",
        w.window_id,
        fill_price=Decimal("0.59"),
        principal=2_950_000,
    )
    reserve_and_fill(db, order)
    engine.filled_unsettled[order.order_id] = order

    engine._fetch_recovery_close = lambda asset, window: Decimal("90100")
    assert engine.recover(w.t_end_ms) == []
    settlement = db.get_settlement(order.order_id)
    assert settlement is not None
    assert settlement.won is True
    assert settlement.stage is Stage.STAGE_EARLY
    assert settlement.strategy is Strategy.FAIR_VALUE_MAKER
    assert settlement.resolution_source == "recovery_binance_close"
    stored = db.get_window(w.window_id)
    assert stored.close_price == Decimal("90100")
    assert stored.outcome is Side.UP
    assert db.get_balance().pending_redemption_usdc == 5_000_000
    assert db.reconcile() == []

    assert engine.recover(w.t_end_ms + 1_000) == []
    assert len(db.list_settlements(limit=10)) == 1
    assert db.get_balance().pending_redemption_usdc == 5_000_000
    db.close()


def test_settle_windows_sorts_by_close_asset_and_window(tmp_path):
    db, engine = setup_engine(tmp_path)
    calls = []

    def fake_settle(asset, window_id, ts_ms, close_price, source=""):
        calls.append((ts_ms, asset, window_id))
        return []

    engine.settle_window = fake_settle
    result = engine.settle_windows(
        [
            ("SOL", "sol-late", 20, Decimal("1"), "test"),
            ("DOGE", "doge-early", 10, Decimal("1"), "test"),
            ("BTC", "btc-early-b", 10, Decimal("1"), "test"),
            ("ETH", "eth-early", 10, Decimal("1"), "test"),
            ("BTC", "btc-early-a", 10, Decimal("1"), "test"),
        ]
    )
    assert result == []
    assert calls == [
        (10, "BTC", "btc-early-a"),
        (10, "BTC", "btc-early-b"),
        (10, "ETH", "eth-early"),
        (10, "DOGE", "doge-early"),
        (20, "SOL", "sol-late"),
    ]
    db.close()


def test_strike_fallback_uses_current_spot_when_first_mid_missing(tmp_path):
    db, engine = setup_engine(tmp_path, "strike_mid.db")
    base = Decimal("90000")
    seed_history(engine, "BTC", base)
    ts_mid = T0 * 1000 + 120_000
    engine.on_spot("BTC", ts_mid, base * Decimal("0.999999"), base * Decimal("1.000001"))

    w = make_window("BTC", T0)
    engine.open_window(w, T0 * 1000)
    engine.tick(ts_mid)

    stored = db.get_window(w.window_id)
    assert stored is not None
    assert stored.open_strike == base
    assert stored.strike_source == "fallback_mid"
    db.close()


def test_on_spot_sets_fallback_strike_when_fallback_timer_already_missed(tmp_path):
    db, engine = setup_engine(tmp_path, "strike_late.db")
    base = Decimal("90000")
    seed_history(engine, "BTC", base)
    w = make_window("BTC", T0)
    engine.open_window(w, T0 * 1000)
    engine.tick(T0 * 1000 + 20_000)
    stored = db.get_window(w.window_id)
    assert stored is not None
    assert stored.open_strike is None

    ts_mid = T0 * 1000 + 30_000
    engine.on_spot("BTC", ts_mid, base * Decimal("0.999999"), base * Decimal("1.000001"))
    stored = db.get_window(w.window_id)
    assert stored is not None
    assert stored.open_strike == base
    assert stored.strike_source == "fallback_mid"
    db.close()


def test_streak_fade_timeout_then_fair_fallback_same_window(tmp_path):
    db, engine = setup_engine(tmp_path)
    w, ts = signal_streak(
        engine,
        "BTC",
        BASE["BTC"],
        T0,
        streak_side=Side.UP,
        prior_outcomes=(Side.UP, Side.UP, Side.UP),
    )
    orders = db.list_orders()
    assert len(orders) == 1
    streak = orders[0]
    assert streak.order_id == f"ord:{w.window_id}:streak_fade"
    assert streak.stage is Stage.STAGE_EARLY
    assert streak.strategy is Strategy.STREAK_FADE
    assert streak.side is Side.DOWN
    assert streak.limit_price == Decimal("0.39")
    assert streak.order_cost_usdc == 2_009_480

    engine.advance_to(streak.arrival_ts)
    streak = db.get_order(streak.order_id)
    assert streak.status is OrderStatus.OPEN
    assert streak.timeout_ts == streak.arrival_ts + 60_000
    engine.advance_to(streak.timeout_ts + 5_000)
    streak = db.get_order(streak.order_id)
    assert streak.status is OrderStatus.CANCELED
    assert streak.cancel_reason == CancelReason.TIMEOUT.value
    assert streak.cancel_arrival_ts is not None
    assert db.get_balance().available_usdc == 40_000_000
    assert db.reconcile() == []

    fallback_ts = streak.cancel_arrival_ts + 1_000
    assert fallback_ts < w.t_start_ms + 390_000
    emit_fair_signal(engine, "BTC", BASE["BTC"], fallback_ts, side=Side.UP)
    assert len(db.list_orders()) == 2
    fair = db.get_order(f"ord:{w.window_id}:fair_value_maker")
    assert fair is not None
    assert fair.status is OrderStatus.IN_FLIGHT
    assert fair.stage is Stage.STAGE_EARLY
    assert fair.strategy is Strategy.FAIR_VALUE_MAKER
    assert fair.side is Side.UP
    assert fair.limit_price == Decimal("0.59")

    # A repeated evaluation cannot create a third order for the same early stage.
    emit_fair_signal(engine, "BTC", BASE["BTC"], fallback_ts + 100, side=Side.UP)
    assert len(db.list_orders()) == 2
    db.close()


def test_streak_fade_loss_sets_per_asset_cooldown_and_blocks_next_window(tmp_path):
    db, engine = setup_engine(tmp_path)
    base = BASE["BTC"]
    w, ts = signal_streak(
        engine,
        "BTC",
        base,
        T0,
        streak_side=Side.UP,
        prior_outcomes=(Side.UP, Side.UP, Side.UP),
    )
    streak = db.list_orders()[0]
    engine.advance_to(streak.arrival_ts)
    streak = db.get_order(streak.order_id)
    assert streak.status is OrderStatus.OPEN
    engine.on_book(
        "BTC",
        Side.DOWN,
        streak.arrival_ts + 500,
        {Decimal("0.38"): 100},
        {Decimal("0.39"): 100},
    )
    streak = db.get_order(streak.order_id)
    assert streak.status is OrderStatus.FILLED
    assert streak.role is Role.MAKER
    assert streak.fill_price == Decimal("0.39")
    assert streak.principal_usdc == 1_950_000

    settle_at_close(engine, w, Decimal("90180"))
    settlement = db.get_settlement(streak.order_id)
    assert settlement is not None
    assert settlement.won is False
    assert settlement.pnl_net_usdc == -1_950_000
    state = db.get_risk_state()
    assert state.streak_cooldowns["BTC"] == w.t_end_ms + 2_700_000
    assert state.loss_streak == 1

    t2 = T0 + 900
    w2 = open_ready_window(engine, "BTC", base, t2)
    outcomes, zs = engine._prior_stats("BTC", w2)
    assert outcomes[-2:] == (Side.UP, Side.UP)
    assert all(z is not None for z in zs)
    assert abs(sum(z for z in zs if z is not None)) <= 3.2
    ts2 = t2 * 1000 + 61_000
    emit_streak_signal(engine, "BTC", base, ts2, streak_side=Side.UP)
    assert len(db.list_orders()) == 1
    assert db.get_order(f"ord:{w2.window_id}:streak_fade") is None

    # Per-asset cooldown does not block another asset's streak_fade entry.
    eth_base = BASE["ETH"]
    seed_history(
        engine,
        "ETH",
        eth_base,
        t2,
        prior_outcomes=(Side.UP, Side.UP, Side.UP),
    )
    eth_w = open_ready_window(engine, "ETH", eth_base, t2)
    emit_streak_signal(engine, "ETH", eth_base, ts2, streak_side=Side.UP)
    eth_order = db.get_order(f"ord:{eth_w.window_id}:streak_fade")
    assert eth_order is not None
    assert eth_order.status is OrderStatus.IN_FLIGHT
    assert eth_order.side is Side.DOWN
    db.close()


def test_same_window_early_and_lock_fill_settle_verify_and_redeem(tmp_path):
    db, engine = setup_engine(tmp_path)
    base = BASE["BTC"]
    seed_history(engine, "BTC", base)
    w = open_ready_window(engine, "BTC", base)

    ts1 = w.t_start_ms + 61_000
    emit_fair_signal(engine, "BTC", base, ts1, side=Side.UP)
    early = db.get_order(f"ord:{w.window_id}:fair_value_maker")
    assert early is not None
    engine.advance_to(early.arrival_ts)
    early = db.get_order(early.order_id)
    assert early.status is OrderStatus.OPEN
    engine.on_book(
        "BTC",
        Side.UP,
        early.arrival_ts + 500,
        {Decimal("0.57"): 100},
        {Decimal("0.59"): 100},
    )
    early = db.get_order(early.order_id)
    assert early.status is OrderStatus.FILLED
    assert early.fee_usdc == 0

    ts2 = w.t_start_ms + 600_000
    engine.advance_to(ts2)
    emit_lock_signal(engine, "BTC", base, ts2, side=Side.UP)
    lock = db.get_order(f"ord:{w.window_id}:window_lock")
    assert lock is not None
    assert lock.stage is Stage.STAGE_LOCK
    assert lock.strategy is Strategy.WINDOW_LOCK
    assert lock.side is Side.UP
    assert lock.intent_role is Role.TAKER
    assert lock.limit_price == Decimal("0.80")
    assert lock.order_cost_usdc == 4_040_000
    engine.advance_before(lock.arrival_ts)
    engine.advance_to(lock.arrival_ts)
    lock = db.get_order(lock.order_id)
    assert lock.status is OrderStatus.FILLED
    assert lock.role is Role.TAKER
    assert lock.fill_price == Decimal("0.79")
    assert lock.principal_usdc == 3_950_000
    assert lock.fee_usdc == 41_480
    assert db.get_balance().total_equity_usdc == 39_958_520

    settle_at_close(engine, w, Decimal("90720"))
    s_early = db.get_settlement(early.order_id)
    s_lock = db.get_settlement(lock.order_id)
    assert s_early is not None and s_lock is not None
    assert s_early.won is True and s_lock.won is True
    assert s_early.stage is Stage.STAGE_EARLY
    assert s_early.strategy is Strategy.FAIR_VALUE_MAKER
    assert s_lock.stage is Stage.STAGE_LOCK
    assert s_lock.strategy is Strategy.WINDOW_LOCK
    assert s_early.pnl_net_usdc == 2_050_000
    assert s_lock.pnl_net_usdc == 1_008_520
    assert len(db.get_settlements_for_window(w.window_id, "BTC")) == 2
    window = db.get_window(w.window_id)
    assert window is not None and window.outcome is Side.UP
    assert db.get_balance().pending_redemption_usdc == 10_000_000
    assert db.reconcile() == []

    assert engine.verify_gamma("BTC", w.window_id, Side.UP, w.t_end_ms + 10_000) is True
    for sid in (early.order_id, lock.order_id):
        verified = db.get_settlement(sid)
        assert verified is not None
        assert verified.gamma_verified is True
        assert verified.gamma_outcome is Side.UP
        assert verified.resolution_status == "verified"
    window = db.get_window(w.window_id)
    assert window is not None and window.resolution_status == "verified"
    assert db.reconcile() == []

    unlocks = [s_early.unlock_at, s_lock.unlock_at]
    assert all(unlock is not None for unlock in unlocks)
    engine.advance_to(max(unlock for unlock in unlocks if unlock is not None))
    for sid in (early.order_id, lock.order_id):
        redeemed = db.get_settlement(sid)
        assert redeemed is not None
        assert redeemed.redeemed_ts == redeemed.unlock_at
    bal = db.get_balance()
    assert bal.available_usdc == 43_058_520
    assert bal.total_equity_usdc == 43_058_520
    assert bal.pending_redemption_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_recovery_settles_multiple_positions_per_window(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = make_window("BTC", open_strike=Decimal("90000"))
    w.close_price = Decimal("89900")
    db.save_window(w)

    early = make_filled_order(
        "ord:multi:early",
        "BTC",
        w.window_id,
        stage=Stage.STAGE_EARLY,
        strategy=Strategy.FAIR_VALUE_MAKER,
        side=Side.UP,
        fill_price=Decimal("0.59"),
        principal=2_950_000,
        fill_ts=T0 * 1000 + 1000,
    )
    lock = make_filled_order(
        "ord:multi:lock",
        "BTC",
        w.window_id,
        stage=Stage.STAGE_LOCK,
        strategy=Strategy.WINDOW_LOCK,
        side=Side.DOWN,
        limit_price=Decimal("0.79"),
        fill_price=Decimal("0.79"),
        principal=3_950_000,
        fill_ts=T0 * 1000 + 2000,
    )
    reserve_and_fill(db, early)
    reserve_and_fill(db, lock)

    engine2 = Engine(db, latency=LatencyModel(42), seed=42)
    assert engine2.recover(w.t_end_ms + 1_000) == []
    settlements = db.get_settlements_for_window(w.window_id, "BTC")
    assert len(settlements) == 2
    by_stage = {s.stage: s for s in settlements}
    s_early = by_stage[Stage.STAGE_EARLY]
    s_lock = by_stage[Stage.STAGE_LOCK]
    assert s_early.won is False
    assert s_early.pnl_net_usdc == -2_950_000
    assert s_early.resolution_source == "recovery_stored_close"
    assert s_lock.won is True
    assert s_lock.pnl_net_usdc == 1_050_000
    assert s_lock.resolution_source == "recovery_stored_close"
    stored = db.get_window(w.window_id)
    assert stored.outcome is Side.DOWN
    assert db.get_risk_state().loss_streak == 0
    bal = db.get_balance()
    assert bal.locked_open_usdc == 0
    assert bal.pending_redemption_usdc == 5_000_000
    assert bal.total_equity_usdc == 38_100_000
    assert db.reconcile() == []

    assert engine2.recover(w.t_end_ms + 2_000) == []
    assert len(db.get_settlements_for_window(w.window_id, "BTC")) == 2
    assert db.get_balance().total_equity_usdc == 38_100_000

    again = engine2.settle_window(
        "BTC", w.window_id, w.t_end_ms + 3_000, Decimal("99999"), "late"
    )
    assert len(again) == 2
    stored = db.get_window(w.window_id)
    assert stored.outcome is Side.DOWN
    assert db.get_balance().total_equity_usdc == 38_100_000
    assert s_lock.unlock_at is not None
    engine2.advance_to(s_lock.unlock_at)
    redeemed = db.get_balance()
    assert redeemed.pending_redemption_usdc == 0
    assert redeemed.available_usdc == 38_100_000
    assert db.reconcile() == []
    db.close()


def test_pace_boost_fresh_and_trailing_transition(tmp_path):
    db, engine = setup_engine(tmp_path)
    init = T0 * 1000
    assert engine.pace_boost(init) is True
    assert engine.pace_boost(init + 3_599_999) is True
    assert engine.pace_boost(init + 3_600_000) is True
    assert db.pace_counts(init + 3_600_000) == (0, 0)

    now_ms = init + 3_600_000
    for index in range(14):
        db.save_settlement(
            Settlement(
                order_id=f"ord:pace:{index}",
                window_id=f"pace-window-{index}",
                asset="BTC",
                stage=Stage.STAGE_EARLY,
                strategy=Strategy.FAIR_VALUE_MAKER,
                side=Side.UP,
                shares=5,
                cost_basis_usdc=2_950_000,
                fee_usdc=0,
                payout_usdc=5_000_000,
                pnl_net_usdc=2_050_000,
                won=True,
                closed_ts=now_ms - 1000,
                unlock_at=now_ms + 59_000,
                redeemed_ts=now_ms + 59_000,
                settlement_lag_sec=60,
                open_strike=Decimal("90000"),
                close_price=Decimal("90180"),
                resolution_source="test",
            )
        )
    assert db.pace_counts(now_ms) == (14, 14)
    assert engine.pace_boost(now_ms) is True
    for index in range(14, 40):
        db.save_settlement(
            Settlement(
                order_id=f"ord:pace:{index}",
                window_id=f"pace-window-{index}",
                asset="BTC",
                stage=Stage.STAGE_EARLY,
                strategy=Strategy.FAIR_VALUE_MAKER,
                side=Side.UP,
                shares=5,
                cost_basis_usdc=2_950_000,
                fee_usdc=0,
                payout_usdc=5_000_000,
                pnl_net_usdc=2_050_000,
                won=True,
                closed_ts=now_ms - 1000,
                unlock_at=now_ms + 59_000,
                redeemed_ts=now_ms + 59_000,
                settlement_lag_sec=60,
            )
        )
    assert db.pace_counts(now_ms) == (40, 40)
    assert engine.pace_boost(now_ms) is True
    db.save_settlement(
        Settlement(
            order_id="ord:pace:40",
            window_id="pace-window-40",
            asset="BTC",
            stage=Stage.STAGE_EARLY,
            strategy=Strategy.FAIR_VALUE_MAKER,
            side=Side.UP,
            shares=5,
            cost_basis_usdc=2_950_000,
            fee_usdc=0,
            payout_usdc=5_000_000,
            pnl_net_usdc=2_050_000,
            won=True,
            closed_ts=now_ms - 1000,
            unlock_at=now_ms + 59_000,
            redeemed_ts=now_ms + 59_000,
            settlement_lag_sec=60,
        )
    )
    assert db.pace_counts(now_ms) == (41, 41)
    assert engine.pace_boost(now_ms) is False

    late = now_ms + 10_800_001
    assert db.pace_counts(late) == (41, 0)
    assert engine.pace_boost(late) is True
    db.close()


def test_open_window_preserves_existing_fields_and_ignores_duplicate(tmp_path):
    db, engine = setup_engine(tmp_path)
    existing = make_window("BTC", T0, open_strike=Decimal("90000"))
    existing.close_price = Decimal("90180")
    existing.outcome = Side.UP
    existing.gamma_outcome = Side.UP
    existing.resolution_status = "verified"
    existing.gamma_outcome = Side.UP
    existing.strike_source = "binance_1m_open"
    existing.created_ts = 555
    db.save_window(existing)

    fresh = make_window("BTC", T0)
    engine.open_window(fresh, 1_000)
    assert fresh.open_strike == Decimal("90000")
    assert fresh.close_price == Decimal("90180")
    assert fresh.outcome is Side.UP
    assert fresh.gamma_outcome is Side.UP
    assert fresh.resolution_status == "verified"
    assert fresh.strike_source == "binance_1m_open"
    assert fresh.created_ts == 555
    events_before = len(db.list_events(limit=100))
    engine.open_window(make_window("BTC", T0), 2_000)
    assert len(db.list_events(limit=100)) == events_before
    db.close()
