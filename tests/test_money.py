from decimal import Decimal

import pytest

from turbo_edge.money import (
    FEE_RATES,
    MoneyError,
    asset_fee_rate,
    format_usdc,
    maker_fee_usdc,
    micro_to_decimal,
    order_cost_usdc,
    price_to_ticks,
    principal_usdc,
    quantize_cent,
    taker_fee_usdc,
    ticks_to_price,
    usd_to_micro,
    vwap,
)


def test_fee_formula_spec_examples_window_lock():
    assert taker_fee_usdc(5, Decimal("0.80"), "BTC") == 40_000
    assert taker_fee_usdc(5, Decimal("0.93"), "BTC") == 16_280
    for asset in ("ETH", "SOL", "XRP", "DOGE"):
        assert FEE_RATES[asset] == Decimal("0.01")
    # ETH 1%: 10 * 0.01 * 0.60 * 0.40 = 0.024 exactly
    assert taker_fee_usdc(10, Decimal("0.60"), "ETH") == 24_000


def test_fee_half_up_five_decimals_and_maker_zero():
    # 1 * 0.01 * 0.50 * 0.50 = 0.0025 exactly
    assert taker_fee_usdc(1, Decimal("0.5"), "ETH") == 2_500
    # 1 * 0.01 * 0.49995 * 0.50005 => 0.002499... rounds half-up 5dp to 0.00250
    fee = taker_fee_usdc(1, Decimal("0.49995"), "ETH")
    assert fee == 2_500
    # exact half at 6th decimal: choose 0.012345? use fee raw halfway 0.000005 USD
    # shares=1, rate=.01, p=.5 -> .0025 not half. For BTC 5%: p=.50 -> .0125.
    # Construct value whose 5dp half-up is straightforward: 1*0.01*0.10*0.90=0.0009
    assert taker_fee_usdc(1, Decimal("0.10"), "SOL") == 900
    for asset in FEE_RATES:
        assert maker_fee_usdc(999, Decimal("0.5"), asset) == 0


def test_fee_validation():
    with pytest.raises(MoneyError):
        taker_fee_usdc(-1, Decimal("0.5"), "BTC")
    with pytest.raises(MoneyError):
        taker_fee_usdc(1, Decimal("1.1"), "BTC")
    with pytest.raises(MoneyError):
        asset_fee_rate("NOPE")
    with pytest.raises(MoneyError):
        maker_fee_usdc(-1, Decimal("0.5"), "BTC")


def test_micro_conversion_and_formatting():
    assert usd_to_micro(Decimal("40.00")) == 40_000_000
    assert usd_to_micro("0.0000005") == 1  # half-up at micro
    assert usd_to_micro("0.0000004") == 0
    assert usd_to_micro(-Decimal("0.000001")) == -1
    assert micro_to_decimal(40_000_000) == Decimal("40")
    assert format_usdc(40_000_000) == "$40.00"
    assert format_usdc(-3_540_000) == "-$3.54"
    assert format_usdc(1_234_567_890_000) == "$1,234,567.89"
    with pytest.raises(MoneyError):
        usd_to_micro("nan")


def test_price_ticks_principal_and_vwap():
    assert price_to_ticks(Decimal("0.93")) == 9300
    assert price_to_ticks(Decimal("0.58005")) == 5801
    assert ticks_to_price(5800) == Decimal("0.5800")
    assert quantize_cent(Decimal("0.575")) == Decimal("0.58")
    assert principal_usdc(6, Decimal("0.59")) == 3_540_000
    assert principal_usdc(5, Decimal("0.84")) == 4_200_000
    with pytest.raises(MoneyError):
        price_to_ticks(Decimal("-0.1"))
    with pytest.raises(MoneyError):
        principal_usdc(-1, Decimal("0.5"))
    levels = [(Decimal("0.6000"), 2), (Decimal("0.6200"), 3)]
    assert vwap(levels) == Decimal("0.6120")
    with pytest.raises(MoneyError):
        vwap([])


def test_order_cost_includes_taker_fee_reserve():
    # 5 shares @ .85 BTC: 4.25 + round_half_up_5dp(5*.05*.85*.15=.031875)=.03188 => 4.28188
    assert order_cost_usdc(5, Decimal("0.85"), "BTC") == 4_281_880
    # Plans fixed >= 5 shares; below-5 is upstream policy.
    assert order_cost_usdc(5, Decimal("0.70"), "ETH") == 3_510_500
