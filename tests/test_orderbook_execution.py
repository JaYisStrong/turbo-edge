"""Contract tests for pure order-book and execution helpers."""

from decimal import Decimal

import pytest

from turbo_edge.domain import Order, OrderStatus, Phase, Role, Side
from turbo_edge.money import MICRO
from turbo_edge.orderbook import OrderBook, favored_side


def _order(*, shares: int = 5, limit: str = "0.59") -> Order:
    return Order(
        order_id="ord:test:early_impulse",
        window_id="test",
        asset="BTC",
        phase=Phase.EARLY_IMPULSE,
        side=Side.UP,
        intent_role=Role.MAKER,
        limit_price=Decimal(limit),
        requested_shares=shares,
        order_cost_usdc=0,
        signal_ts=1,
        signal_snapshot={},
        status=OrderStatus.OPEN,
        role=Role.MAKER,
        shares=0,
        created_ts=1,
        updated_ts=1,
    )


def test_taker_execution_walks_levels_and_charges_exact_level_fees():
    from turbo_edge.execution import taker_execution

    book = OrderBook()
    book.set_snapshot({}, {Decimal("0.50"): 2, Decimal("0.55"): 3, Decimal("0.60"): 20})
    fill = taker_execution(book, Decimal("0.55"), 5, "BTC")

    assert fill is not None
    assert fill.role is Role.TAKER
    assert fill.levels == [(Decimal("0.50"), 2), (Decimal("0.55"), 3)]
    assert fill.vwap_price == Decimal("0.5300")
    assert fill.principal_usdc == (Decimal("2") * Decimal("0.50") + Decimal("3") * Decimal("0.55")) * MICRO
    # Each level's fee is rounded half-up to 5dp before summing.
    assert fill.fee_usdc == 25_000 + 37_130


def test_taker_execution_is_all_or_nothing_when_depth_is_short():
    from turbo_edge.execution import taker_execution

    book = OrderBook()
    book.set_snapshot({}, {Decimal("0.50"): 2, Decimal("0.60"): 10})
    assert taker_execution(book, Decimal("0.55"), 5, "ETH") is None


def test_maker_execution_fills_limit_with_zero_fee():
    from turbo_edge.execution import maker_execution

    fill = maker_execution(_order())
    assert fill.role is Role.MAKER
    assert fill.fee_usdc == 0
    assert fill.vwap_price == Decimal("0.59")
    assert fill.principal_usdc == 2_950_000
    assert fill.levels == [(Decimal("0.59"), 5)]


def test_minimum_order_size_contract():
    from turbo_edge.execution import MIN_SHARES

    assert MIN_SHARES == 5


@pytest.mark.parametrize(
    ("side", "extreme", "mid", "fraction"),
    [
        (Side.UP, Decimal("101"), Decimal("100.55"), Decimal("0.45")),
        (Side.UP, Decimal("101"), Decimal("100.54"), Decimal("0.46")),
        (Side.DOWN, Decimal("99"), Decimal("99.45"), Decimal("0.45")),
        (Side.DOWN, Decimal("99"), Decimal("99.46"), Decimal("0.46")),
    ],
)
def test_retrace_fraction_matches_phase_a_formula(side, extreme, mid, fraction):
    from turbo_edge.execution import retrace_fraction

    s0 = Decimal("100")
    assert retrace_fraction(side, s0, extreme, mid) == pytest.approx(fraction, abs=Decimal("0.0001"))


def test_orderbook_empty_state_and_clear():
    book = OrderBook()
    assert book.best_bid() is None
    assert book.best_ask() is None
    assert book.best_bid_size() == 0
    assert book.best_ask_size() == 0
    assert book.mid() is None
    assert book.spread() is None
    assert not book.is_two_sided()
    assert book.queue_ahead(Decimal("0.5")) == 0
    assert book.depth_at_or_below(Decimal("0.5")) == 0
    book.set_snapshot({Decimal("0.49"): 3}, {Decimal("0.51"): 4})
    assert book.is_two_sided()
    book.clear()
    assert book.bids == {} and book.asks == {}


def test_orderbook_snapshot_filters_invalid_levels_and_accepts_lists():
    book = OrderBook()
    book.set_snapshot(
        {Decimal("0"): 10, Decimal("-0.1"): 4, Decimal("0.40"): 0, Decimal("0.48"): 7},
        [(Decimal("0.52"), 8), (Decimal("0.53"), -1)],
    )
    assert book.bids == {Decimal("0.48"): 7}
    assert book.asks == {Decimal("0.52"): 8}
    assert book.best_bid_size() == 7
    assert book.best_ask_size() == 8
    assert book.mid() == Decimal("0.50")
    assert book.spread() == Decimal("0.04")


def test_orderbook_level_updates_remove_at_zero_for_both_sides():
    book = OrderBook()
    book.set_level("bid", Decimal("0.49"), 12)
    book.set_level("ask", Decimal("0.51"), 9)
    book.set_level("bid", Decimal("0.50"), 5)
    assert book.best_bid() == Decimal("0.50")
    assert book.best_ask() == Decimal("0.51")
    book.set_level("bid", Decimal("0.50"), 0)
    book.set_level("ask", Decimal("0.51"), 0)
    assert book.best_bid() == Decimal("0.49")
    assert book.best_ask() is None
    assert not book.is_two_sided()


def test_queue_ahead_sums_all_bids_at_or_above_limit():
    book = OrderBook()
    book.set_snapshot(
        {Decimal("0.50"): 4, Decimal("0.49"): 3, Decimal("0.48"): 5},
        {Decimal("0.52"): 10},
    )
    assert book.queue_ahead(Decimal("0.50")) == 4
    assert book.queue_ahead(Decimal("0.49")) == 7
    assert book.queue_ahead(Decimal("0.51")) == 0


def test_walk_asks_is_all_or_nothing_and_ignores_zero_sizes():
    book = OrderBook()
    book.set_snapshot(
        {},
        {
            Decimal("0.50"): 2,
            Decimal("0.51"): 0,
            Decimal("0.52"): 4,
            Decimal("0.55"): 9,
        },
    )
    assert book.walk_asks(Decimal("0.52"), 0) is None
    assert book.walk_asks(Decimal("0.52"), 3) == [
        (Decimal("0.50"), 2),
        (Decimal("0.52"), 1),
    ]
    assert book.walk_asks(Decimal("0.52"), 7) is None
    assert book.walk_asks(Decimal("0.55"), 6) == [
        (Decimal("0.50"), 2),
        (Decimal("0.52"), 4),
    ]
    assert book.depth_at_or_below(Decimal("0.52")) == 6
    assert book.depth_at_or_below(Decimal("0.54")) == 6


def test_favored_side_is_higher_ask_and_ties_are_no_signal():
    up, down = OrderBook(), OrderBook()
    up.set_snapshot({Decimal("0.58"): 1}, {Decimal("0.60"): 1})
    down.set_snapshot({Decimal("0.38"): 1}, {Decimal("0.40"): 1})
    assert favored_side(up, down) == (Side.UP, Decimal("0.60"))

    up.set_snapshot({Decimal("0.68"): 1}, {Decimal("0.70"): 1})
    down.set_snapshot({Decimal("0.28"): 1}, {Decimal("0.30"): 1})
    # Higher ask is favored per SPEC.
    assert favored_side(up, down) == (Side.UP, Decimal("0.70"))

    up.set_snapshot({Decimal("0.48"): 1}, {Decimal("0.50"): 1})
    down.set_snapshot({Decimal("0.48"): 1}, {Decimal("0.50"): 1})
    assert favored_side(up, down) is None
    missing = OrderBook()
    assert favored_side(up, missing) is None
