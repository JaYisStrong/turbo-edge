from decimal import Decimal

import pytest

from turbo_edge import ledger, risk
from turbo_edge.db import init_db
from turbo_edge.domain import Balance
from turbo_edge.ledger import LedgerError


def test_ledger_reserve_release_invariant_and_snapshots(database):
    ts = 1000
    assert database.get_balance() == Balance(40_000_000, 0, 0, 0)
    ledger.reserve_funds(database, 5_000_000, ts=ts, ref_id="o1")
    mid = database.get_balance()
    assert mid == Balance(35_000_000, 5_000_000, 0, 0)
    assert mid.total_equity_usdc == 40_000_000
    ledger.release_funds(database, 5_000_000, ts=ts + 1, ref_id="o1")
    after = database.get_balance()
    assert after == Balance(40_000_000, 0, 0, 0)
    assert [row["reason"] for row in database.list_ledger()][:3] == [
        "reserve_release",
        "reserve",
        "genesis",
    ]
    assert database.reconcile() == []


def test_ledger_fill_maker_and_taker_fee_expense(database):
    # Maker fill: fee 0, unused taker-fee reserve refunded, principal locked.
    ledger.reserve_funds(database, 3_612_570, ts=1, ref_id="m")
    ledger.fill_funds(
        database, order_cost_usdc=3_612_570, principal_usdc=3_540_000, fee_usdc=0,
        ts=2, ref_id="m",
    )
    assert database.get_balance() == Balance(36_460_000, 0, 3_540_000, 0)
    assert database.get_balance().total_equity_usdc == 40_000_000


def test_ledger_taker_fill_price_improvement_refunds_excess_and_expenses_fee():
    # 6 BTC @ limit .59, fill VWAP .58; fee .07308
    # Simulate on a fresh DB by starting from a taker order reserve.
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        db = init_db(Path(tmp) / "x.db", starting_equity_usdc=40_000_000, now_ms=1)
        try:
            ledger.reserve_funds(db, 3_612_570, ts=1, ref_id="t")
            ledger.fill_funds(
                db, order_cost_usdc=3_612_570, principal_usdc=3_480_000,
                fee_usdc=73_080, ts=2, ref_id="t",
            )
            bal = db.get_balance()
            assert bal.available_usdc == 36_446_920
            assert bal.reserved_usdc == 0
            assert bal.locked_open_usdc == 3_480_000
            assert bal.total_equity_usdc == 39_926_920
            # Reserve ends at zero; ledger snapshots reconcile bucket arithmetic.
        finally:
            db.close()


def test_settle_win_loss_and_redeem(database):
    # Win: lock 3.54, payout 6.00 -> pending 6.00; redeem at unlock -> available.
    ledger.reserve_funds(database, 3_540_000, ts=1, ref_id="w")
    ledger.fill_funds(
        database, order_cost_usdc=3_540_000, principal_usdc=3_540_000, fee_usdc=0,
        ts=2, ref_id="w",
    )
    ledger.settle_position(database, principal_usdc=3_540_000, payout_usdc=6_000_000, ts=3, ref_id="w")
    settled = database.get_balance()
    assert settled.locked_open_usdc == 0
    assert settled.pending_redemption_usdc == 6_000_000
    assert settled.available_usdc == 36_460_000
    assert settled.total_equity_usdc == 42_460_000
    ledger.redeem_payout(database, payout_usdc=6_000_000, ts=4, ref_id="w")
    redeemed = database.get_balance()
    assert redeemed == Balance(42_460_000, 0, 0, 0)
    assert redeemed.total_equity_usdc == 42_460_000
    assert database.reconcile() == []


def test_loss_settlement_removes_locked_principal():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        db = init_db(Path(tmp) / "x.db", starting_equity_usdc=40_000_000, now_ms=1)
        try:
            ledger.reserve_funds(db, 3_540_000, ts=1, ref_id="l")
            ledger.fill_funds(
                db, order_cost_usdc=3_540_000, principal_usdc=3_540_000, fee_usdc=0,
                ts=2, ref_id="l",
            )
            ledger.settle_position(db, principal_usdc=3_540_000, payout_usdc=0, ts=3, ref_id="l")
            assert db.get_balance() == Balance(36_460_000, 0, 0, 0)
            assert db.get_balance().total_equity_usdc == 36_460_000
            assert db.reconcile() == []
        finally:
            db.close()


def test_pending_cash_is_never_spendable_early_or_overspent(database):
    # Open and win a position so pending=6.00 while available=36.46.
    ledger.reserve_funds(database, 3_540_000, ts=1, ref_id="w")
    ledger.fill_funds(
        database, order_cost_usdc=3_540_000, principal_usdc=3_540_000, fee_usdc=0,
        ts=2, ref_id="w",
    )
    ledger.settle_position(database, principal_usdc=3_540_000, payout_usdc=6_000_000, ts=3, ref_id="w")
    with pytest.raises(LedgerError, match="insufficient settled cash"):
        ledger.reserve_funds(database, 36_460_001, ts=4, ref_id="too-big")
    # Even though total equity is 42.46, only 36.46 available is spendable.
    ledger.reserve_funds(database, 36_460_000, ts=4, ref_id="all-available")
    assert database.get_balance().available_usdc == 0
    assert database.get_balance().pending_redemption_usdc == 6_000_000
    # A second concurrent signal cannot double-spend the reserved amount.
    with pytest.raises(LedgerError):
        ledger.reserve_funds(database, 1, ts=5, ref_id="double")
    # Pending cannot be redeemed twice.
    ledger.redeem_payout(database, payout_usdc=6_000_000, ts=6, ref_id="w")
    with pytest.raises(LedgerError):
        ledger.redeem_payout(database, payout_usdc=1, ts=7, ref_id="w")


def test_ledger_underflow_validation(database):
    with pytest.raises(LedgerError):
        ledger.reserve_funds(database, 0, ts=1, ref_id="0")
    with pytest.raises(LedgerError):
        ledger.reserve_funds(database, 40_000_001, ts=1, ref_id="big")
    with pytest.raises(LedgerError):
        ledger.release_funds(database, 1, ts=1, ref_id="r")
    with pytest.raises(LedgerError):
        ledger.fill_funds(
            database, order_cost_usdc=1_000, principal_usdc=900, fee_usdc=100, ts=1, ref_id="noreserve"
        )
    with pytest.raises(LedgerError):
        ledger.fill_funds(
            database, order_cost_usdc=1_000, principal_usdc=1_001, fee_usdc=0, ts=1, ref_id="bad"
        )
    with pytest.raises(LedgerError):
        ledger.settle_position(database, principal_usdc=1, payout_usdc=0, ts=1, ref_id="n")
    with pytest.raises(LedgerError):
        ledger.redeem_payout(database, payout_usdc=1, ts=1, ref_id="n")
    with pytest.raises(LedgerError):
        ledger.fill_funds(
            database, order_cost_usdc=0, principal_usdc=1, fee_usdc=0, ts=1, ref_id="z"
        )


def test_resolution_mismatch_threshold_and_malformed_prices():
    open_price = Decimal("90000")
    assert not risk.resolution_mismatch_requires_latch(open_price, Decimal("90180"))
    assert not risk.resolution_mismatch_requires_latch(open_price, Decimal("90225"))
    assert risk.resolution_mismatch_requires_latch(open_price, Decimal("90240"))
    assert risk.resolution_mismatch_requires_latch(None, Decimal("90000"))
    assert risk.resolution_mismatch_requires_latch(open_price, None)
    assert risk.resolution_mismatch_requires_latch(Decimal("0"), Decimal("90000"))
    assert risk.abs_log_move(Decimal("-1"), Decimal("1")) == Decimal("Infinity")

    state = risk.new_risk_state(0, 40_000_000)
    latched = risk.latch_resolution_mismatch(state, 1234)
    assert latched.killswitch_halted
    assert latched.killswitch_reason == risk.RESOLUTION_MISMATCH
    assert latched.killswitch_ts == 1234
    assert latched.updated_ts == 1234


def test_reconcile_settlement_payout_adjusts_pending_and_available():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        db = init_db(Path(tmp) / "reconcile.db", starting_equity_usdc=40_000_000, now_ms=1)
        try:
            # Provisional win (payout booked to pending) reconciled to a loss.
            ledger.reserve_funds(db, 3_000_000, ts=1, ref_id="w")
            ledger.fill_funds(
                db, order_cost_usdc=3_000_000, principal_usdc=3_000_000, fee_usdc=0,
                ts=2, ref_id="w",
            )
            ledger.settle_position(
                db, principal_usdc=3_000_000, payout_usdc=5_000_000, ts=3, ref_id="w"
            )
            ledger.reconcile_settlement_payout(
                db,
                previous_payout_usdc=5_000_000,
                previous_redeemed=False,
                new_payout_usdc=0,
                ts=4,
                ref_id="w",
            )
            assert db.get_balance() == Balance(37_000_000, 0, 0, 0)

            # Provisional loss reconciled to a win after the old payout was already redeemed.
            ledger.reserve_funds(db, 3_000_000, ts=5, ref_id="w2")
            ledger.fill_funds(
                db, order_cost_usdc=3_000_000, principal_usdc=3_000_000, fee_usdc=0,
                ts=6, ref_id="w2",
            )
            ledger.settle_position(
                db, principal_usdc=3_000_000, payout_usdc=0, ts=7, ref_id="w2"
            )
            ledger.reconcile_settlement_payout(
                db,
                previous_payout_usdc=0,
                previous_redeemed=False,
                new_payout_usdc=5_000_000,
                ts=8,
                ref_id="w2",
            )
            assert db.get_balance() == Balance(34_000_000, 0, 0, 5_000_000)
            ledger.redeem_payout(db, payout_usdc=5_000_000, ts=9, ref_id="w2")
            assert db.get_balance() == Balance(39_000_000, 0, 0, 0)
            ledger.reconcile_settlement_payout(
                db,
                previous_payout_usdc=5_000_000,
                previous_redeemed=True,
                new_payout_usdc=0,
                ts=10,
                ref_id="w2",
            )
            assert db.get_balance() == Balance(34_000_000, 0, 0, 0)
            assert db.reconcile() == []
            with pytest.raises(LedgerError):
                ledger.reconcile_settlement_payout(
                    db,
                    previous_payout_usdc=-1,
                    previous_redeemed=False,
                    new_payout_usdc=0,
                    ts=11,
                    ref_id="bad",
                )
            with pytest.raises(LedgerError):
                ledger.reconcile_settlement_payout(
                    db,
                    previous_payout_usdc=0,
                    previous_redeemed=False,
                    new_payout_usdc=-1,
                    ts=11,
                    ref_id="bad",
                )
            with pytest.raises(LedgerError, match="available underflow"):
                ledger.reconcile_settlement_payout(
                    db,
                    previous_payout_usdc=100_000_000,
                    previous_redeemed=True,
                    new_payout_usdc=0,
                    ts=11,
                    ref_id="bad",
                )
            with pytest.raises(LedgerError, match="pending underflow"):
                ledger.reconcile_settlement_payout(
                    db,
                    previous_payout_usdc=1_000_000,
                    previous_redeemed=False,
                    new_payout_usdc=0,
                    ts=11,
                    ref_id="bad",
                )
        finally:
            db.close()


def test_utc_day_rolls_at_midnight_utc():
    assert risk.utc_day(0) == "1970-01-01"
    assert risk.utc_day(86_399_999) == "1970-01-01"
    assert risk.utc_day(86_400_000) == "1970-01-02"


def test_killswitch_exact_threshold_and_latch():
    state = risk.new_risk_state(1_700_000_000_000, 40_000_000)
    state, tripped = risk.evaluate_killswitch(state, 30_000_001, 1000)
    assert not tripped and not state.killswitch_halted
    state, tripped = risk.evaluate_killswitch(state, 30_000_000, 2000)
    assert tripped and state.killswitch_halted
    assert state.killswitch_ts == 2000 and state.killswitch_reason == risk.RISK_KILLSWITCH
    # Idempotent latch; no second trip event.
    state2, tripped2 = risk.evaluate_killswitch(state, 20_000_000, 3000)
    assert not tripped2 and state2 == state
    assert risk.entry_block_reason(state, 3000) == "killswitch"


def test_utc_rollover_reanchors_unlatched_but_not_latched():
    day1 = 1_700_006_400_000  # 2023-11-14 24:00 UTC boundary region
    state = risk.new_risk_state(day1, 40_000_000)
    rolled_state, did_roll = risk.roll_day(state, 35_000_000, day1 + 86_400_000)
    assert did_roll
    assert rolled_state.day_anchor_equity_usdc == 35_000_000
    assert rolled_state.day_utc != state.day_utc
    same, did_roll_same = risk.roll_day(rolled_state, 1, day1 + 86_400_001)
    assert not did_roll_same and same == rolled_state
    latched = risk.new_risk_state(day1, 40_000_000)
    latched, _ = risk.evaluate_killswitch(latched, 30_000_000, day1)
    latched_roll, did_roll_latched = risk.roll_day(latched, 10_000_000, day1 + 86_400_000)
    assert did_roll_latched
    assert latched_roll.killswitch_halted
    assert latched_roll.day_anchor_equity_usdc == 40_000_000


def test_cooldown_after_fourth_consecutive_loss_and_boundaries():
    state = risk.new_risk_state(0, 40_000_000)
    closed = 10_000
    for i in range(3):
        state, cooling = risk.on_settlement(state, -100, closed + i)
        assert not cooling and state.loss_streak == i + 1
        assert risk.entry_block_reason(state, closed + i) is None
    state, cooling = risk.on_settlement(state, -100, closed + 3)
    assert cooling
    assert state.loss_streak == 0
    assert state.cooldown_until == closed + 3 + 900_000
    assert risk.entry_block_reason(state, state.cooldown_until - 1) == "cooldown"
    assert risk.entry_block_reason(state, state.cooldown_until) is None
    # Any non-loss resets the streak.
    state, _ = risk.on_settlement(risk.new_risk_state(0, 40_000_000), -1, 1)
    state, _ = risk.on_settlement(state, -1, 2)
    state, cooling = risk.on_settlement(state, 0, 3)
    assert state.loss_streak == 0 and not cooling
    state, _ = risk.on_settlement(state, 100, 4)
    assert state.loss_streak == 0 and not cooling


def test_manual_reset_reanchors_and_preserves_cooldown():
    anchor = risk.new_risk_state(0, 40_000_000)
    halted = risk.RiskState(
        day_utc=anchor.day_utc,
        day_anchor_equity_usdc=40_000_000,
        killswitch_halted=True,
        killswitch_reason="daily_drawdown",
        killswitch_ts=123,
        loss_streak=3,
        cooldown_until=900_000,
        updated_ts=123,
    )
    reset = risk.reset_killswitch(halted, 31_500_000, 500_000, reason="reviewed")
    assert reset.day_anchor_equity_usdc == 31_500_000
    assert not reset.killswitch_halted
    assert reset.killswitch_reason is None and reset.killswitch_ts is None
    assert reset.loss_streak == 0
    assert reset.cooldown_until == 900_000
    assert risk.entry_block_reason(reset, 500_000) == "cooldown"
    assert risk.entry_block_reason(reset, 900_000) is None


def test_recover_preserves_latch_clears_streak_and_rolls_day():
    day = risk.utc_day(0)
    state = risk.RiskState(
        day_utc=day,
        day_anchor_equity_usdc=40_000_000,
        killswitch_halted=True,
        killswitch_reason="daily_drawdown",
        loss_streak=3,
        cooldown_until=50,
        updated_ts=1,
    )
    future = 86_400_000
    recovered, rolled, was_halted = risk.recover(state, 25_000_000, future)
    assert was_halted and rolled and recovered.killswitch_halted
    assert recovered.day_anchor_equity_usdc == 40_000_000
    assert recovered.loss_streak == 0 and recovered.cooldown_until == 50
    day_state = risk.new_risk_state(1_000, 40_000_000)
    recovered2, rolled2, was_halted2 = risk.recover(day_state, 35_000_000, 86_401_000)
    assert rolled2 and not was_halted2
    assert recovered2.day_anchor_equity_usdc == 35_000_000


def test_reconcile_detects_total_equity_bucket_mismatch(database):
    database.conn.execute(
        "UPDATE account_ledger SET total_equity = 39_000_000 "
        "WHERE seq = (SELECT MAX(seq) FROM account_ledger)"
    )
    database.conn.commit()
    errors = database.reconcile()
    assert any("total_equity mismatch" in error for error in errors)


def test_schema_v1_is_rejected_and_fresh_db_is_v2(tmp_path):
    import sqlite3

    import turbo_edge.db as db_module

    old_path = tmp_path / "old.db"
    conn = sqlite3.connect(old_path)
    conn.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1')")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="unsupported schema version"):
        init_db(old_path)

    fresh = init_db(tmp_path / "fresh.db", now_ms=12345)
    try:
        assert db_module.SCHEMA_VERSION == "2"
        assert fresh.get_initialized_ts() == 12345
        version = fresh.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()["value"]
        assert version == "2"
        assert fresh.pace_counts(12345) == (0, 0)
        state = fresh.get_risk_state()
        state.streak_cooldowns = {"BTC": 999, "ETH": 2_701_000}
        state.loss_streak = 2
        fresh.save_risk_state(state)
        loaded = fresh.get_risk_state()
        assert loaded.streak_cooldowns == {"BTC": 999, "ETH": 2_701_000}
        assert loaded.loss_streak == 2
    finally:
        fresh.close()


def test_streak_fade_loss_sets_per_asset_45m_cooldown_only():
    from turbo_edge.domain import Strategy

    state = risk.new_risk_state(0, 40_000_000)
    closed = 1_000_000
    state, cooling = risk.on_settlement(
        state,
        -500,
        closed,
        asset="BTC",
        strategy=Strategy.STREAK_FADE,
    )
    assert not cooling
    assert state.loss_streak == 1
    assert state.streak_cooldowns["BTC"] == closed + risk.STREAK_FADE_COOLDOWN_MS
    assert risk.streak_fade_cooldown_until(state, "BTC") == closed + 2_700_000
    assert risk.streak_fade_blocked(state, "BTC", closed)
    assert risk.streak_fade_blocked(state, "BTC", closed + 2_699_999)
    assert not risk.streak_fade_blocked(state, "BTC", closed + 2_700_000)
    assert not risk.streak_fade_blocked(state, "ETH", closed)

    # Non-streak losses on another asset do not create a per-asset streak cooldown.
    state, _ = risk.on_settlement(
        state,
        -500,
        closed + 10,
        asset="ETH",
        strategy=Strategy.FAIR_VALUE_MAKER,
    )
    assert "ETH" not in state.streak_cooldowns
    assert state.loss_streak == 2

    # Older timestamps never shorten an existing cooldown; newer ones extend it.
    state, _ = risk.on_settlement(
        state,
        -500,
        closed - 50_000,
        asset="BTC",
        strategy="streak_fade",
    )
    assert state.streak_cooldowns["BTC"] == closed + 2_700_000
    state, cooling = risk.on_settlement(
        state,
        -500,
        closed + 20_000,
        asset="BTC",
        strategy="streak_fade",
    )
    assert state.streak_cooldowns["BTC"] == closed + 20_000 + 2_700_000
    # This was the fourth consecutive loss, so the global cooldown also tripped.
    assert cooling is True
    assert state.loss_streak == 0
    assert state.cooldown_until == closed + 20_000 + risk.COOLDOWN_MS

    # A win clears the global loss streak but preserves per-asset streak cooldowns.
    before = dict(state.streak_cooldowns)
    state, cooling = risk.on_settlement(
        state,
        1_000,
        closed + 30_000,
        asset="BTC",
        strategy=Strategy.STREAK_FADE,
    )
    assert not cooling and state.loss_streak == 0
    assert state.streak_cooldowns == before


def test_fourth_loss_with_streak_fade_persists_both_cooldowns():
    from turbo_edge.domain import Strategy

    state = risk.new_risk_state(0, 40_000_000)
    state.loss_streak = 3
    closed = 200_000
    state, cooling = risk.on_settlement(
        state,
        -1,
        closed,
        asset="SOL",
        strategy=Strategy.STREAK_FADE,
    )
    assert cooling
    assert state.loss_streak == 0
    assert state.cooldown_until == closed + risk.COOLDOWN_MS
    assert state.streak_cooldowns["SOL"] == closed + risk.STREAK_FADE_COOLDOWN_MS


def test_reset_and_recover_preserve_streak_cooldowns():
    state = risk.RiskState(
        day_utc=risk.utc_day(0),
        day_anchor_equity_usdc=40_000_000,
        killswitch_halted=True,
        killswitch_reason="daily_drawdown",
        loss_streak=2,
        cooldown_until=900_000,
        streak_cooldowns={"BTC": 2_700_000, "SOL": 3_000_000},
        updated_ts=1,
    )
    reset = risk.reset_killswitch(state, 35_000_000, 100)
    assert reset.streak_cooldowns == {"BTC": 2_700_000, "SOL": 3_000_000}
    recovered, rolled, was_halted = risk.recover(state, 35_000_000, 86_500_000)
    assert was_halted and rolled
    assert recovered.streak_cooldowns == {"BTC": 2_700_000, "SOL": 3_000_000}
