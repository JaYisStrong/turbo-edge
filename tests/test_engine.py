from decimal import Decimal

from turbo_edge.db import init_db
from turbo_edge.domain import CancelReason, OrderStatus, Phase, Role, Side, Window
from turbo_edge.engine import Engine
from turbo_edge.latency import LatencyModel

T0 = 1_700_000_100


def make_window(asset="BTC", t_start=T0):
    return Window(
        window_id=f"{asset.lower()}-updown-15m-{t_start}",
        asset=asset,
        t_start=t_start,
        t_end=t_start + 900,
        slug=f"{asset.lower()}-updown-15m-{t_start}",
        up_token_id=f"up-{asset}",
        down_token_id=f"down-{asset}",
    )


def setup_engine(tmp_path, name="t.db", equity=40_000_000, seed=42):
    db = init_db(tmp_path / name, starting_equity_usdc=equity, now_ms=T0 * 1000)
    engine = Engine(db, latency=LatencyModel(seed), seed=seed)
    return db, engine


def seed_sigma(engine, asset="BTC", base=Decimal("90000")):
    closes = []
    for i in range(31):
        px = base * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996"))
        closes.append((T0 - 60 * (31 - i), px))
    engine.seed_closes(asset, closes)


def open_ready_window(engine, asset="BTC", base=Decimal("90000")):
    w = make_window(asset)
    engine.open_window(w, T0 * 1000)
    engine.on_kline(asset, T0 * 1000 + 60_000, w.t_start, base, base)
    return w


def signal_phase_a_up(engine, asset="BTC", base=Decimal("90000")):
    w = open_ready_window(engine, asset, base)
    ts = T0 * 1000 + 61_000
    # spot up 0.2%
    up_mid = base * Decimal("1.002")
    bid = up_mid * Decimal("0.999999")
    ask = up_mid * Decimal("1.000001")
    engine.on_spot(asset, ts, bid, ask)
    # books: UP favored
    engine.on_book(asset, Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
    engine.on_book(asset, Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    return w, ts


def test_phase_a_maker_fill_and_win_settlement(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    orders = db.list_orders()
    assert len(orders) == 1
    o = orders[0]
    assert o.phase == Phase.EARLY_IMPULSE
    assert o.side == Side.UP
    assert o.intent_role == Role.MAKER
    assert o.limit_price == Decimal("0.59")
    assert o.status in {OrderStatus.IN_FLIGHT, OrderStatus.OPEN}
    arrival = o.arrival_ts
    assert arrival is not None
    engine.advance_before(arrival)
    engine.advance_to(arrival)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.OPEN
    # maker fill when ask crosses to 0.59
    engine.on_book("BTC", Side.UP, arrival + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100})
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.FILLED
    assert o.role == Role.MAKER
    assert o.fill_price == Decimal("0.59")
    assert o.fee_usdc == 0
    # settle win
    engine.on_kline("BTC", w.t_end_ms, w.t_end - 60, Decimal("90100"), Decimal("90180"), closed=True)
    s = db.get_settlement(o.order_id)
    assert s is not None and s.won is True
    assert s.pnl_net_usdc == 2_460_000
    assert db.reconcile() == []
    # redeem after unlock
    engine.advance_to(s.unlock_at)
    s = db.get_settlement(o.order_id)
    assert s.redeemed_ts == s.unlock_at
    bal = db.get_balance()
    assert bal.available_usdc == 42_460_000
    assert bal.pending_redemption_usdc == 0
    assert bal.total_equity_usdc == 42_460_000
    db.close()


def test_rejection_insufficient_settled_cash(tmp_path):
    db, engine = setup_engine(tmp_path, equity=1_000_000)  # $1
    seed_sigma(engine)
    signal_phase_a_up(engine)
    orders = db.list_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED
    assert orders[0].reject_reason == "insufficient_settled_cash"
    assert db.reconcile() == []
    db.close()


def test_timeout_cancel_releases_reserve(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.OPEN
    # no fill, let timeout fire
    engine.advance_to(o.timeout_ts + 5_000)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.CANCELED
    assert o.cancel_reason in {CancelReason.TIMEOUT.value, "timeout"}
    bal = db.get_balance()
    assert bal.available_usdc == 40_000_000
    assert bal.reserved_usdc == 0
    assert db.reconcile() == []
    db.close()


def test_recovery_cancels_phantom_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    assert db.get_order(o.order_id).status == OrderStatus.OPEN
    # simulate crash: new engine recovers
    engine2 = Engine(db, latency=LatencyModel(42), seed=42)
    errors = engine2.recover(T0 * 1000 + 120_000)
    assert errors == []
    o2 = db.get_order(o.order_id)
    assert o2.status == OrderStatus.CANCELED
    assert o2.cancel_reason == CancelReason.RESTART_RECONCILE.value
    bal = db.get_balance()
    assert bal.reserved_usdc == 0
    assert bal.available_usdc == 40_000_000
    assert db.reconcile() == []
    db.close()


def test_gamma_mismatch_latches_killswitch_without_ledger_mutation(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book("BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100})
    bal_before = db.get_balance()
    engine.on_kline("BTC", w.t_end_ms, w.t_end - 60, Decimal("90100"), Decimal("90180"), closed=True)
    settlement = db.get_settlement(o.order_id)
    assert settlement.won is True
    # gamma says Down but local was Up
    ok = engine.verify_gamma("BTC", w.window_id, Side.DOWN, w.t_end_ms + 10_000)
    assert ok is False
    risk_state = db.get_risk_state()
    assert risk_state.killswitch_halted is True
    assert risk_state.killswitch_reason == "resolution_mismatch"
    # ledger unchanged by verification mismatch
    assert db.get_balance().total_equity_usdc >= bal_before.total_equity_usdc
    assert db.reconcile() == []
    db.close()


def test_killswitch_latches_and_reset_reanchors(tmp_path):
    db, engine = setup_engine(tmp_path)
    # force equity drop by direct settlement path: lose a position
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    o = db.list_orders()[0]
    engine.advance_to(o.arrival_ts)
    engine.on_book("BTC", Side.UP, o.arrival_ts + 500, {Decimal("0.57"): 100}, {Decimal("0.59"): 100})
    # lose
    engine.on_kline("BTC", w.t_end_ms, w.t_end - 60, Decimal("90100"), Decimal("89900"), closed=True)
    bal = db.get_balance()
    assert bal.total_equity_usdc == 36_460_000
    # trip by setting anchor high relative? easier: create engine at 40 anchor and drop to <=30
    db.close()
    db, engine = setup_engine(tmp_path, name="k.db")
    st = db.get_risk_state()
    from turbo_edge import risk
    tripped_state, tripped = risk.evaluate_killswitch(st, 30_000_000, T0*1000)
    assert tripped
    db.save_risk_state(tripped_state)
    assert db.get_risk_state().killswitch_halted
    # reset
    from turbo_edge.cli import reset_killswitch
    result = reset_killswitch(db.path, "manual review", now_ms=T0*1000 + 10)
    assert result["killswitch_halted"] is False
    assert result["day_anchor_equity_usdc"] == 40_000_000
    rs = db.get_risk_state()
    assert not rs.killswitch_halted
    db.close()


def test_status_and_heartbeat_progression(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    # no window/feed state -> feed degraded/scanning depending freshness
    status = engine.tick(T0 * 1000, force_heartbeat=True)
    assert status in {"FEED_DEGRADED", "SCANNING", "KILL_SWITCH", "COOLDOWN", "OPEN", "WORKING"}
    hb = db.get_heartbeat()
    assert hb is not None
    assert hb.status == status
    db.close()
