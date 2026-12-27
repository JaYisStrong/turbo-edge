from decimal import Decimal

from turbo_edge.domain import Phase, Role, Side, Window
from turbo_edge.orderbook import OrderBook
from turbo_edge.strategy import (
    StrategyInput,
    evaluate_signal,
    phase_for_elapsed_ms,
)


def window(asset="BTC", t_start=1_700_000_100, strike="90000"):
    return Window(
        window_id=f"{asset.lower()}-updown-15m-{t_start}",
        asset=asset,
        t_start=t_start,
        t_end=t_start + 900,
        slug=f"{asset.lower()}-updown-15m-{t_start}",
        up_token_id="up",
        down_token_id="down",
        open_strike=Decimal(strike),
    )


def books(up_bid, up_ask, down_bid, down_ask, size=100):
    up = OrderBook()
    up.set_snapshot({Decimal(str(up_bid)): size}, {Decimal(str(up_ask)): size})
    down = OrderBook()
    down.set_snapshot({Decimal(str(down_bid)): size}, {Decimal(str(down_ask)): size})
    return {Side.UP: up, Side.DOWN: down}


def inp(**kw):
    defaults = dict(
        asset="BTC",
        window=window("BTC"),
        now_ms=1_700_000_100_000 + 61_000,
        spot_mid=Decimal("90180"),  # +0.2%
        s0=Decimal("90000"),
        books=books("0.58", "0.60", "0.38", "0.40"),
        micro_ref=None,
        sigma_1m=0.002,
    )
    defaults.update(kw)
    return StrategyInput(**defaults)


def test_phase_boundaries():
    assert phase_for_elapsed_ms(59_999) is None
    assert phase_for_elapsed_ms(60_000) is Phase.EARLY_IMPULSE
    assert phase_for_elapsed_ms(270_000) is Phase.EARLY_IMPULSE
    assert phase_for_elapsed_ms(270_001) is None
    assert phase_for_elapsed_ms(300_000) is Phase.MID_MOMENTUM
    assert phase_for_elapsed_ms(570_000) is Phase.MID_MOMENTUM
    assert phase_for_elapsed_ms(600_000) is Phase.WINDOW_LOCK_AGG
    assert phase_for_elapsed_ms(825_000) is Phase.WINDOW_LOCK_AGG
    assert phase_for_elapsed_ms(825_001) is None


def test_phase_a_up_and_down_btc_threshold_and_band():
    plan = evaluate_signal(inp())
    assert plan is not None
    assert plan.phase == Phase.EARLY_IMPULSE
    assert plan.side == Side.UP
    assert plan.intent_role == Role.MAKER
    assert plan.limit_price == Decimal("0.59")
    assert plan.shares == 6

    # Down signal
    plan = evaluate_signal(inp(spot_mid=Decimal("89820"), books=books("0.38", "0.40", "0.58", "0.60")))
    assert plan is not None and plan.side == Side.DOWN and plan.limit_price == Decimal("0.59")

    # BTC threshold is 0.10%: just below fails, at passes.
    assert evaluate_signal(inp(spot_mid=Decimal("90089"))) is None  # ~0.0989%
    assert evaluate_signal(inp(spot_mid=Decimal("90090"))) is not None  # 0.10%

    # ETH threshold 0.14%
    eth_window = window("ETH", strike="3000")
    eth_books = books("0.58", "0.60", "0.38", "0.40")
    assert evaluate_signal(inp(asset="ETH", window=eth_window, s0=Decimal("3000"), spot_mid=Decimal("3004.1"), books=eth_books)) is None
    assert evaluate_signal(inp(asset="ETH", window=eth_window, s0=Decimal("3000"), spot_mid=Decimal("3004.2"), books=eth_books)) is not None

    # Ask outside band
    assert evaluate_signal(inp(books=books("0.50", "0.52", "0.46", "0.48"))) is None
    assert evaluate_signal(inp(books=books("0.64", "0.66", "0.32", "0.34"))) is None
    # Direction mismatch
    assert evaluate_signal(inp(spot_mid=Decimal("89820"))) is None
    # No favored side / tie
    assert evaluate_signal(inp(books=books("0.49", "0.50", "0.49", "0.50"))) is None


def test_phase_b_maker_taker_and_edge_rules():
    base = dict(
        asset="ETH",
        window=window("ETH", strike="3000"),
        now_ms=1_700_000_100_000 + 301_000,
        s0=Decimal("3000"),
        spot_mid=Decimal("3030"),  # +1.0%, strong enough for B-taker edge
        micro_ref=Decimal("3005"),  # aligned micro-trend
        sigma_1m=0.002,
    )
    # Maker when spread >= 0.02
    plan = evaluate_signal(inp(**base, books=books("0.68", "0.70", "0.28", "0.30")))
    assert plan is not None
    assert plan.phase == Phase.MID_MOMENTUM
    assert plan.intent_role == Role.MAKER
    assert plan.limit_price == Decimal("0.69")
    assert plan.shares == 5

    # Taker when spread == 0.01 and edge > 0.025 (non-BTC)
    plan = evaluate_signal(inp(**base, books=books("0.69", "0.70", "0.29", "0.30")))
    assert plan is not None
    assert plan.intent_role == Role.TAKER
    assert plan.limit_price == Decimal("0.70")
    assert plan.shares == 5

    # BTC can never take Phase B taker path
    btc_base = dict(base, asset="BTC", window=window("BTC", strike="90000"), s0=Decimal("90000"), spot_mid=Decimal("90900"), micro_ref=Decimal("90050"))
    assert evaluate_signal(inp(**btc_base, books=books("0.69", "0.70", "0.29", "0.30"))) is None

    # Edge below threshold rejects
    weak = dict(base, spot_mid=Decimal("3005.4"), micro_ref=Decimal("3001"))  # smaller move => smaller p_model
    assert evaluate_signal(inp(**weak, books=books("0.69", "0.70", "0.29", "0.30"))) is None

    # Micro-trend misaligned rejects
    bad_micro = dict(base, micro_ref=Decimal("3035"))  # above current spot for UP
    assert evaluate_signal(inp(**bad_micro, books=books("0.68", "0.70", "0.28", "0.30"))) is None

    # Outside ask band rejects
    assert evaluate_signal(inp(**base, books=books("0.60", "0.62", "0.36", "0.38"))) is None
    # Sigma missing rejects taker
    no_vol2 = dict(base)
    no_vol2['sigma_1m'] = None
    no_vol2['books'] = books("0.69", "0.70", "0.29", "0.30")
    assert evaluate_signal(inp(**no_vol2)) is None


def test_phase_c_gate_and_limit():
    base = dict(
        asset="BTC",
        window=window("BTC", strike="90000"),
        now_ms=1_700_000_100_000 + 601_000,
        s0=Decimal("90000"),
        spot_mid=Decimal("90450"),  # strong move
        sigma_1m=0.001,
        books=books("0.83", "0.84", "0.15", "0.16"),
    )
    plan = evaluate_signal(inp(**base))
    assert plan is not None
    assert plan.phase == Phase.WINDOW_LOCK_AGG
    assert plan.intent_role == Role.TAKER
    assert plan.side == Side.UP
    assert plan.limit_price == Decimal("0.85")
    assert plan.shares == 5

    # Limit capped at 0.93
    capped = dict(base)
    capped["books"] = books("0.92", "0.93", "0.06", "0.07")
    plan = evaluate_signal(inp(**capped))
    assert plan is not None and plan.limit_price == Decimal("0.93")

    # Vol not ready rejects
    no_vol = dict(base)
    no_vol['sigma_1m'] = None
    assert evaluate_signal(inp(**no_vol)) is None
    # abs(x) <= 1.25*sigma_rem rejects
    small = dict(base)
    small['spot_mid'] = Decimal("90020")
    assert evaluate_signal(inp(**small)) is None
    # Ask out of band rejects
    oob = dict(base)
    oob['books'] = books("0.78", "0.79", "0.20", "0.21")
    assert evaluate_signal(inp(**oob)) is None
    # Direction mismatch: spot says DOWN but favored ask is UP
    mismatch = dict(base)
    mismatch['spot_mid'] = Decimal("89550")
    mismatch['books'] = books("0.83", "0.84", "0.15", "0.16")
    assert evaluate_signal(inp(**mismatch)) is None


def test_phase_b_down_probability_uses_negative_direction_sign():
    down_window = window("ETH", strike="3000")
    down_books = books("0.28", "0.30", "0.69", "0.70")
    plan = evaluate_signal(
        inp(
            asset="ETH",
            window=down_window,
            now_ms=1_700_000_100_000 + 301_000,
            s0=Decimal("3000"),
            spot_mid=Decimal("2970"),
            micro_ref=Decimal("2995"),
            sigma_1m=0.002,
            books=down_books,
        )
    )
    assert plan is not None
    assert plan.side == Side.DOWN
    assert plan.intent_role == Role.TAKER
    assert plan.shares == 5

    from turbo_edge.strategy import compute_phase_b_edge

    metrics = compute_phase_b_edge(
        "ETH",
        Decimal("0.70"),
        0.002,
        599.0,
        2970 / 3000,
    )
    assert isinstance(metrics["edge"], Decimal)
    assert metrics["p_model"] > 0.50
