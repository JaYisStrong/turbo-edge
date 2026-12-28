"""Contract tests for pure settlement construction and resolution helpers."""

from decimal import Decimal

import pytest

from turbo_edge.domain import Order, OrderStatus, Role, Settlement, Side, Stage, Strategy, Window


def _order(side: Side = Side.UP, *, shares: int = 5, principal: int = 3_000_000, fee: int = 16_280) -> Order:
    return Order(
        order_id="ord:w:window_lock",
        window_id="w",
        asset="BTC",
        stage=Stage.STAGE_LOCK,
        strategy=Strategy.WINDOW_LOCK,
        side=side,
        intent_role=Role.TAKER,
        limit_price=Decimal("0.60"),
        requested_shares=shares,
        order_cost_usdc=principal + fee,
        signal_ts=1,
        signal_snapshot={},
        status=OrderStatus.FILLED,
        role=Role.TAKER,
        shares=shares,
        principal_usdc=principal,
        fee_usdc=fee,
        fill_ts=2,
        terminal_ts=2,
        created_ts=1,
        updated_ts=2,
    )


def _window() -> Window:
    return Window(
        window_id="w",
        asset="BTC",
        t_start=100,
        t_end=1000,
        slug="btc-updown-15m-100",
        open_strike=Decimal("100"),
        close_price=Decimal("100"),
        outcome=None,
        created_ts=1,
        updated_ts=1,
    )


def test_tie_resolves_up_locally():
    from turbo_edge.settlement import resolve_outcome

    assert resolve_outcome(Decimal("100"), Decimal("100")) is Side.UP
    assert resolve_outcome(Decimal("100"), Decimal("100.0001")) is Side.UP
    assert resolve_outcome(Decimal("100"), Decimal("99.9999")) is Side.DOWN


def test_winning_settlement_unlocks_after_lag_and_keeps_payout_pending():
    from turbo_edge.settlement import settlement_for_order

    window = _window()
    settlement = settlement_for_order(
        _order(),
        window,
        Decimal("101"),
        outcome=Side.UP,
        source="binance_1m_kline",
        lag_sec=90,
    )
    assert isinstance(settlement, Settlement)
    assert settlement.stage is Stage.STAGE_LOCK
    assert settlement.strategy is Strategy.WINDOW_LOCK
    assert settlement.won is True
    assert settlement.payout_usdc == 5_000_000
    assert settlement.pnl_net_usdc == 5_000_000 - 3_000_000 - 16_280
    assert settlement.closed_ts == 1_000_000
    assert settlement.unlock_at == 1_090_000
    assert settlement.redeemed_ts is None
    assert settlement.settlement_lag_sec == 90
    assert settlement.resolution_status == "provisional"


def test_winning_settlement_requires_a_redemption_lag():
    from turbo_edge.settlement import settlement_for_order

    with pytest.raises(ValueError, match="lag_sec"):
        settlement_for_order(
            _order(),
            _window(),
            Decimal("101"),
            outcome=Side.UP,
            source="binance_1m_kline",
        )


def test_losing_settlement_is_immediately_terminal_with_no_lag():
    from turbo_edge.settlement import settlement_for_order

    settlement = settlement_for_order(
        _order(),
        _window(),
        Decimal("99"),
        outcome=Side.DOWN,
        source="fallback_mid",
    )
    assert settlement.won is False
    assert settlement.payout_usdc == 0
    assert settlement.pnl_net_usdc == -3_016_280
    assert settlement.unlock_at is None
    assert settlement.redeemed_ts == 1_000_000
    assert settlement.settlement_lag_sec is None


def test_losing_settlement_discards_a_supplied_lag():
    from turbo_edge.settlement import settlement_for_order

    settlement = settlement_for_order(
        _order(),
        _window(),
        Decimal("99"),
        outcome=Side.DOWN,
        source="fallback_mid",
        lag_sec=120,
    )
    assert settlement.unlock_at is None
    assert settlement.settlement_lag_sec is None


def test_gamma_verdict_detects_mismatch():
    from turbo_edge.settlement import gamma_verdict

    assert gamma_verdict(Side.UP, Side.UP) is True
    assert gamma_verdict(Side.UP, Side.DOWN) is False
