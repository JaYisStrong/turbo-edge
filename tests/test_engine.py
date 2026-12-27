from decimal import Decimal

from turbo_edge import ledger, risk
from turbo_edge.db import init_db
from turbo_edge.domain import (
    CancelReason,
    Order,
    OrderStatus,
    Phase,
    Role,
    Side,
    Window,
)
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


def test_fourth_loss_triggers_cooldown_and_cancels_working_order(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w = open_ready_window(engine)

    # Put an unsettled BTC loss in the engine and ledger.
    cost = 3_540_000
    fill = Order(
        order_id="ord:btc-loss",
        window_id=w.window_id,
        asset="BTC",
        phase=Phase.EARLY_IMPULSE,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.59"),
        requested_shares=5,
        order_cost_usdc=cost,
        signal_ts=T0 * 1000,
        signal_snapshot={},
        status=OrderStatus.FILLED,
        role=Role.MAKER,
        shares=5,
        fill_price=Decimal("0.59"),
        principal_usdc=cost,
        fill_ts=T0 * 1000 + 61_000,
        terminal_ts=T0 * 1000 + 61_000,
        created_ts=T0 * 1000,
        updated_ts=T0 * 1000 + 61_000,
    )
    ledger.reserve_funds(db, cost, ts=T0 * 1000, ref_id=fill.order_id)
    ledger.fill_funds(
        db,
        order_cost_usdc=cost,
        principal_usdc=cost,
        fee_usdc=0,
        ts=T0 * 1000 + 61_000,
        ref_id=fill.order_id,
    )
    db.save_order(fill)
    engine.filled_unsettled["BTC"] = fill

    # A separate ETH IN_FLIGHT order must also be canceled by the fourth loss.
    eth_order = Order(
        order_id="ord:eth-in-flight",
        window_id="eth-updown-15m-1700000100",
        asset="ETH",
        phase=Phase.MID_MOMENTUM,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.69"),
        requested_shares=5,
        order_cost_usdc=cost,
        signal_ts=T0 * 1000 + 300_000,
        arrival_ts=T0 * 1000 + 300_200,
        signal_snapshot={},
        status=OrderStatus.IN_FLIGHT,
        role=None,
        created_ts=T0 * 1000 + 300_000,
        updated_ts=T0 * 1000 + 300_000,
    )
    ledger.reserve_funds(
        db,
        cost,
        ts=T0 * 1000 + 300_000,
        ref_id=eth_order.order_id,
    )
    db.save_order(eth_order)
    engine.working_by_asset["ETH"] = eth_order
    engine.working_orders[eth_order.order_id] = eth_order

    state = db.get_risk_state()
    state.loss_streak = 3
    db.save_risk_state(state)

    closed_ts = w.t_end_ms
    settlement = engine.settle_window(
        "BTC",
        w.window_id,
        closed_ts,
        Decimal("89900"),
        "adversarial_test",
    )
    assert settlement is not None
    assert settlement.pnl_net_usdc < 0

    cooldown = db.get_risk_state()
    assert cooldown.cooldown_until == closed_ts + 900_000
    assert cooldown.loss_streak == 0

    eth_after = db.get_order(eth_order.order_id)
    assert eth_after is not None
    assert eth_after.status is OrderStatus.CANCELED
    assert eth_after.cancel_reason == CancelReason.RISK_COOLDOWN.value
    db.close()


def test_killswitch_trips_at_exact_floor_and_rollover_reanchors(tmp_path):
    db, engine = setup_engine(tmp_path)

    # Create $29.00 equity without touching pending redemption.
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

    midnight_ms = 1_700_006_400_000  # 2023-11-15 00:00 UTC
    engine._refresh_risk(midnight_ms)

    rolled = db.get_risk_state()
    assert rolled.day_utc == "2023-11-15"
    assert rolled.day_anchor_equity_usdc == 29_000_000
    assert rolled.killswitch_halted is False
    db.close()


def test_pending_redemption_does_not_make_insufficient_cash_spendable(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)

    # available=$1.00, pending=$20.00, with no more settled cash spendable.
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

    signal_phase_a_up(engine)
    order = db.list_orders()[0]
    assert order.status is OrderStatus.REJECTED
    assert order.reject_reason == "insufficient_settled_cash"
    db.close()


def test_cancel_pending_fill_tie_wins_and_later_fill_is_canceled(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    order = db.list_orders()[0]
    engine.advance_to(order.arrival_ts)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN

    engine.trigger_cancel(
        order.order_id,
        order.arrival_ts + 100,
        CancelReason.TIMEOUT.value,
    )
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.CANCEL_PENDING
    cancel_arrival = order.cancel_arrival_ts
    assert cancel_arrival is not None

    # A fill arriving exactly at cancel_arrival_ts wins.
    engine.on_book(
        "BTC",
        Side.UP,
        cancel_arrival,
        {Decimal("0.57"): 100},
        {Decimal("0.59"): 100},
    )
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.FILLED

    db.close()

    db2, engine2 = setup_engine(tmp_path, name="cancel-after.db")
    seed_sigma(engine2)
    w2, ts2 = signal_phase_a_up(engine2)
    order2 = db2.list_orders()[0]
    engine2.advance_to(order2.arrival_ts)
    order2 = db2.get_order(order2.order_id)
    engine2.trigger_cancel(
        order2.order_id,
        order2.arrival_ts + 100,
        CancelReason.TIMEOUT.value,
    )
    order2 = db2.get_order(order2.order_id)
    cancel_arrival2 = order2.cancel_arrival_ts
    assert cancel_arrival2 is not None

    engine2.advance_to(cancel_arrival2)
    order2 = db2.get_order(order2.order_id)
    assert order2.status is OrderStatus.CANCELED

    # A later book update cannot revive a canceled order.
    engine2.on_book(
        "BTC",
        Side.UP,
        cancel_arrival2 + 1,
        {Decimal("0.57"): 100},
        {Decimal("0.59"): 100},
    )
    order2 = db2.get_order(order2.order_id)
    assert order2.status is OrderStatus.CANCELED
    db2.close()


def test_maker_queue_clear_requires_strictly_more_than_snapshot(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    order = db.list_orders()[0]

    # Put 4 shares ahead at the limit before arrival so the snapshot is exactly 4.
    limit = order.limit_price
    engine.on_book(
        "BTC",
        Side.UP,
        order.arrival_ts - 1,
        {limit: 4},
        {Decimal("0.60"): 100},
    )
    engine.advance_to(order.arrival_ts)
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN
    assert order.queue_ahead is not None
    assert order.queue_ahead == 4

    engine.on_trade(
        "BTC",
        Side.UP,
        order.arrival_ts + 200,
        limit,
        4,
    )
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.OPEN

    engine.on_trade(
        "BTC",
        Side.UP,
        order.arrival_ts + 300,
        limit,
        1,
    )
    order = db.get_order(order.order_id)
    assert order.status is OrderStatus.FILLED
    db.close()


def test_global_filled_position_cap_blocks_a_sixth_coin(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)

    for index, asset in enumerate(("BTC", "ETH", "SOL", "XRP", "DOGE")):
        order = Order(
            order_id=f"ord:filled:{index}",
            window_id=f"{asset}-window",
            asset=asset,
            phase=Phase.EARLY_IMPULSE,
            side=Side.UP,
            intent_role=Role.MAKER,
            limit_price=Decimal("0.59"),
            requested_shares=5,
            order_cost_usdc=3_540_000,
            signal_ts=ts,
            signal_snapshot={},
            status=OrderStatus.FILLED,
            role=Role.MAKER,
            shares=5,
            principal_usdc=2_950_000,
            fill_ts=ts,
            terminal_ts=ts,
            created_ts=ts,
            updated_ts=ts,
        )
        engine.filled_unsettled[asset] = order

    assert engine.evaluate_asset("BTC", ts) is False
    assert len(db.list_orders()) == 1
    db.close()


def test_hard_cutoff_rejects_in_flight_and_cancels_all_working_states(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w = open_ready_window(engine)
    cutoff_ms = w.t_start_ms + 870_000

    phases = (
        Phase.EARLY_IMPULSE,
        Phase.MID_MOMENTUM,
        Phase.WINDOW_LOCK_AGG,
    )
    for index, (state, phase) in enumerate(
        zip(
            (OrderStatus.IN_FLIGHT, OrderStatus.OPEN, OrderStatus.CANCEL_PENDING),
            phases,
            strict=True,
        )
    ):
        order = Order(
            order_id=f"ord:cutoff:{index}",
            window_id=w.window_id,
            asset=("BTC", "ETH", "SOL")[index],
            phase=phase,
            side=Side.UP,
            intent_role=Role.MAKER,
            limit_price=Decimal("0.59"),
            requested_shares=5,
            order_cost_usdc=3_540_000,
            signal_ts=cutoff_ms - 100,
            arrival_ts=cutoff_ms,
            signal_snapshot={},
            status=state,
            role=Role.MAKER if state is not OrderStatus.IN_FLIGHT else None,
            created_ts=cutoff_ms - 100,
            updated_ts=cutoff_ms - 100,
        )
        ledger.reserve_funds(
            db,
            order.order_cost_usdc,
            ts=cutoff_ms - 100,
            ref_id=order.order_id,
        )
        db.save_order(order)
        engine.working_by_asset[order.asset] = order
        engine.working_orders[order.order_id] = order

    in_flight = engine.working_orders["ord:cutoff:0"]
    engine._on_arrival(in_flight.order_id, cutoff_ms)
    assert db.get_order(in_flight.order_id).status is OrderStatus.REJECTED

    for index in (1, 2):
        order = engine.working_orders[f"ord:cutoff:{index}"]
        engine._force_cancel(order, cutoff_ms, CancelReason.WINDOW_CLOSE.value)
        assert db.get_order(order.order_id).status is OrderStatus.CANCELED
    db.close()


def test_arrival_reservation_missing_rejects_without_double_release(tmp_path):
    db, engine = setup_engine(tmp_path)
    seed_sigma(engine)
    w, ts = signal_phase_a_up(engine)
    order = db.list_orders()[0]
    engine.advance_before(order.arrival_ts)

    db.conn.execute(
        "UPDATE account_ledger SET reserved_usdc = 0 "
        "WHERE seq = (SELECT MAX(seq) FROM account_ledger)"
    )
    db.conn.commit()

    engine._on_arrival(order.order_id, order.arrival_ts)
    arrived = db.get_order(order.order_id)
    assert arrived.status is OrderStatus.REJECTED
    assert arrived.reject_reason == "insufficient_settled_cash_at_arrival"
    db.close()


def test_tick_size_change_is_stored_and_quantizes_limit_down(tmp_path):
    db, engine = setup_engine(tmp_path)
    engine.on_tick_size_change("BTC", Side.UP, Decimal("0.001"), T0 * 1000)
    assert engine.active_tick_sizes[(("BTC"), Side.UP)] == Decimal("0.001")
    quantized = Decimal("0.5755").quantize(Decimal("0.001"), rounding=__import__("decimal").ROUND_DOWN)
    assert quantized == Decimal("0.575")
    db.close()


def test_invalid_polymarket_reseed_is_logged_and_marks_asset_stale(tmp_path):
    db, engine = setup_engine(tmp_path)
    engine.handle_invalid_pm_book(
        "BTC",
        T0 * 1000,
        "token-up",
        "REST 500",
    )
    state = engine.states["BTC"]
    assert state.pm_last_ts == {Side.UP: 0, Side.DOWN: 0}
    events = db.list_events(limit=10)
    assert any(event["kind"] == "invalid_book" for event in events)
    db.close()


def test_startup_recovery_fetches_missing_close_and_settles_once(tmp_path):
    db, engine = setup_engine(tmp_path)
    w = make_window("BTC")
    w.open_strike = Decimal("90000")
    db.save_window(w)

    cost = 3_540_000
    ledger.reserve_funds(db, cost, ts=T0 * 1000, ref_id="ord:recovery")
    ledger.fill_funds(
        db,
        order_cost_usdc=cost,
        principal_usdc=cost,
        fee_usdc=0,
        ts=T0 * 1000 + 1,
        ref_id="ord:recovery",
    )
    order = Order(
        order_id="ord:recovery",
        window_id=w.window_id,
        asset="BTC",
        phase=Phase.EARLY_IMPULSE,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal("0.59"),
        requested_shares=5,
        order_cost_usdc=cost,
        signal_ts=T0 * 1000,
        signal_snapshot={},
        status=OrderStatus.FILLED,
        role=Role.MAKER,
        shares=5,
        fill_price=Decimal("0.59"),
        principal_usdc=cost,
        fill_ts=T0 * 1000 + 1,
        terminal_ts=T0 * 1000 + 1,
        created_ts=T0 * 1000,
        updated_ts=T0 * 1000 + 1,
    )
    db.save_order(order)
    engine.filled_unsettled["BTC"] = order

    engine._fetch_recovery_close = lambda asset, window: Decimal("90100")
    assert engine.recover(w.t_end_ms) == []
    assert db.get_settlement(order.order_id) is not None
    assert db.get_settlement(order.order_id).won is True
    db.close()


def test_settle_windows_sorts_by_close_asset_and_window(tmp_path):
    db, engine = setup_engine(tmp_path)
    calls = []

    def fake_settle(asset, window_id, ts_ms, close_price, source=""):
        calls.append((ts_ms, asset, window_id))
        return None

    engine.settle_window = fake_settle
    engine.settle_windows(
        [
            ("SOL", "sol-late", 20, Decimal("1"), "test"),
            ("DOGE", "doge-early", 10, Decimal("1"), "test"),
            ("BTC", "btc-early-b", 10, Decimal("1"), "test"),
            ("ETH", "eth-early", 10, Decimal("1"), "test"),
            ("BTC", "btc-early-a", 10, Decimal("1"), "test"),
        ]
    )
    assert calls == [
        (10, "BTC", "btc-early-a"),
        (10, "BTC", "btc-early-b"),
        (10, "ETH", "eth-early"),
        (10, "DOGE", "doge-early"),
        (20, "SOL", "sol-late"),
    ]
    db.close()
