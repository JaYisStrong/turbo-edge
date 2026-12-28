from decimal import Decimal

import pytest

from turbo_edge.domain import Role, Side, Stage, Strategy, Window
from turbo_edge.orderbook import OrderBook
from turbo_edge.strategy import (
    FAIR_VALUE_BOOST_MIN_EDGE,
    FAIR_VALUE_MIN_EDGE,
    STREAK_BOOST_MAX_BID,
    STREAK_MAX_BID,
    WINDOW_LOCK_BOOST_MIN_ASK,
    WINDOW_LOCK_BOOST_MIN_Z,
    WINDOW_LOCK_MIN_Z,
    OrderPlan,
    PaceConfig,
    StrategyInput,
    compute_pace_boost,
    evaluate_signal,
    evaluate_strategy,
    pace_config,
    pace_trades_per_hour,
    stage_for_elapsed_ms,
)

T0 = 1_700_000_100


def window(asset="BTC", t_start=T0, strike="90000"):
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
        now_ms=T0 * 1000 + 61_000,
        spot_mid=Decimal("90450"),  # +0.5%
        s0=Decimal("90000"),
        books=books("0.58", "0.60", "0.38", "0.40"),
        sigma_1m=0.002,
        prior_outcomes=(Side.UP, Side.UP, Side.UP),
        prior_zs=(0.3, 0.3, 0.3),
        streak_cooldown_active=False,
        boost=False,
        ticks=None,
    )
    defaults.update(kw)
    return StrategyInput(**defaults)


def test_strategy_enum_stage_and_timeout_contract():
    assert Stage.STAGE_EARLY.value == "stage_early"
    assert Stage.STAGE_LOCK.value == "stage_lock"
    assert Strategy.STREAK_FADE.stage is Stage.STAGE_EARLY
    assert Strategy.FAIR_VALUE_MAKER.stage is Stage.STAGE_EARLY
    assert Strategy.WINDOW_LOCK.stage is Stage.STAGE_LOCK
    assert Strategy.STREAK_FADE.timeout_ms == 60_000
    assert Strategy.FAIR_VALUE_MAKER.timeout_ms == 45_000
    assert Strategy.WINDOW_LOCK.timeout_ms == 0


def test_stage_boundaries_are_inclusive():
    assert stage_for_elapsed_ms(29_999) is None
    assert stage_for_elapsed_ms(30_000) is Stage.STAGE_EARLY
    assert stage_for_elapsed_ms(390_000) is Stage.STAGE_EARLY
    assert stage_for_elapsed_ms(390_001) is None
    assert stage_for_elapsed_ms(419_999) is None
    assert stage_for_elapsed_ms(420_000) is Stage.STAGE_LOCK
    assert stage_for_elapsed_ms(855_000) is Stage.STAGE_LOCK
    assert stage_for_elapsed_ms(855_001) is None


def test_pace_config_and_boost_helpers():
    normal = pace_config(False)
    boosted = pace_config(True)
    assert isinstance(normal, PaceConfig)
    assert normal.boost is False and boosted.boost is True
    assert normal.fair_value_min_edge == FAIR_VALUE_MIN_EDGE == Decimal("0.035")
    assert boosted.fair_value_min_edge == FAIR_VALUE_BOOST_MIN_EDGE == Decimal("0.020")
    assert normal.streak_max_bid == STREAK_MAX_BID == Decimal("0.45")
    assert boosted.streak_max_bid == STREAK_BOOST_MAX_BID == Decimal("0.47")
    assert normal.window_lock_min_z == WINDOW_LOCK_MIN_Z == 1.10
    assert boosted.window_lock_min_z == WINDOW_LOCK_BOOST_MIN_Z == 0.90
    assert normal.window_lock_min_ask == Decimal("0.78")
    assert boosted.window_lock_min_ask == WINDOW_LOCK_BOOST_MIN_ASK == Decimal("0.76")

    assert pace_trades_per_hour(0) == 0.0
    assert pace_trades_per_hour(40) == pytest.approx(13.3333333333)
    assert pace_trades_per_hour(51) == pytest.approx(17.0)

    # Fresh DB time bootstrap is always boosted.
    assert compute_pace_boost(
        initialized_ts=1_000,
        now_ms=1_000,
        total_settlements=0,
        trailing_settlements=0,
    )
    assert compute_pace_boost(
        initialized_ts=1_000,
        now_ms=1_000 + 3_599_999,
        total_settlements=1_000,
        trailing_settlements=1_000,
    )
    # Fewer than 14 lifetime settlements keeps boost active after the first hour.
    assert compute_pace_boost(
        initialized_ts=0,
        now_ms=10_000_000,
        total_settlements=13,
        trailing_settlements=13,
    )
    # At exactly one hour and 14 settlements, the trailing 3h threshold decides.
    assert compute_pace_boost(
        initialized_ts=0,
        now_ms=3_600_000,
        total_settlements=14,
        trailing_settlements=40,  # 13.33/h < 13.5
    )
    assert not compute_pace_boost(
        initialized_ts=0,
        now_ms=3_600_000,
        total_settlements=14,
        trailing_settlements=41,  # 13.67/h >= 13.5
    )


def test_early_fair_value_maker_up_and_down_with_edge_gate():
    plan = evaluate_signal(inp(streak_cooldown_active=True))
    assert isinstance(plan, OrderPlan)
    assert plan.stage is Stage.STAGE_EARLY
    assert plan.strategy is Strategy.FAIR_VALUE_MAKER
    assert plan.side is Side.UP
    assert plan.intent_role is Role.MAKER
    assert plan.limit_price == Decimal("0.59")
    assert plan.shares == 5
    assert plan.timeout_ms == 45_000
    assert plan.snapshot["strategy"] == "fair_value_maker"
    assert plan.snapshot["min_edge"] == "0.035"

    # Down side computes z with the negative direction sign.
    plan = evaluate_signal(
        inp(
            streak_cooldown_active=True,
            spot_mid=Decimal("89550"),  # -0.5%
            books=books("0.38", "0.40", "0.58", "0.60"),
        )
    )
    assert plan is not None
    assert plan.side is Side.DOWN
    assert plan.limit_price == Decimal("0.59")
    assert plan.snapshot["z"] > 0

    # Normal mode requires edge >= 0.035; the same signal fails just below it.
    weak_normal = inp(
        streak_cooldown_active=True,
        spot_mid=Decimal("90210"),  # edge ~0.0323 over 0.59
    )
    assert evaluate_strategy(weak_normal, Strategy.FAIR_VALUE_MAKER) is None
    # Boost relaxes the edge floor to 0.020, so the same input now passes.
    boosted = inp(
        streak_cooldown_active=True,
        spot_mid=Decimal("90210"),
        boost=True,
    )
    plan = evaluate_strategy(boosted, Strategy.FAIR_VALUE_MAKER)
    assert plan is not None and plan.snapshot["min_edge"] == "0.020"
    assert float(plan.snapshot["edge"]) == pytest.approx(0.032, abs=0.001)


def test_fair_value_gate_rejections_and_stage_guards():
    base = dict(streak_cooldown_active=True)
    # Ask outside [0.52, 0.75].
    assert evaluate_signal(inp(**base, books=books("0.48", "0.50", "0.47", "0.49"))) is None
    assert evaluate_signal(inp(**base, books=books("0.73", "0.76", "0.20", "0.21"))) is None
    # Spread below 0.02.
    assert evaluate_signal(inp(**base, books=books("0.59", "0.60", "0.38", "0.40"))) is None
    # No favored side / tie.
    assert evaluate_signal(inp(**base, books=books("0.49", "0.50", "0.49", "0.50"))) is None
    # Missing sigma, bad prices, missing book, or one-sided book reject.
    assert evaluate_signal(inp(**base, sigma_1m=None)) is None
    assert evaluate_signal(inp(**base, sigma_1m=0.0)) is None
    assert evaluate_signal(inp(**base, s0=Decimal("0"), spot_mid=Decimal("1"))) is None
    assert evaluate_signal(inp(**base, s0=Decimal("90000"), spot_mid=Decimal("0"))) is None
    assert evaluate_strategy(inp(**base, books={}), Strategy.FAIR_VALUE_MAKER) is None
    one_sided = books("0.58", "0.60", "0.38", "0.40")
    one_sided[Side.DOWN].clear()
    assert evaluate_strategy(inp(**base, books=one_sided), Strategy.FAIR_VALUE_MAKER) is None
    # Custom tick makes limit equal to ask, which is rejected.
    assert (
        evaluate_strategy(
            inp(**base, ticks={Side.UP: Decimal("0.02")}),
            Strategy.FAIR_VALUE_MAKER,
        )
        is None
    )
    # Strategy evaluated outside its active stage or at invalid elapsed time.
    assert evaluate_strategy(inp(**base, now_ms=T0 * 1000 + 10_000), Strategy.FAIR_VALUE_MAKER) is None
    assert evaluate_strategy(inp(**base, now_ms=T0 * 1000 + 600_000), Strategy.FAIR_VALUE_MAKER) is None
    assert evaluate_strategy(inp(**base, now_ms=T0 * 1000 + 400_000), Strategy.FAIR_VALUE_MAKER) is None
    assert evaluate_signal(inp(**base, now_ms=T0 * 1000 + 10_000)) is None
    assert evaluate_signal(inp(**base, now_ms=T0 * 1000 + 400_000)) is None
    assert evaluate_signal(inp(**base, now_ms=T0 * 1000 + 860_000)) is None


def test_streak_fade_priority_gate_and_limits():
    # Default history is UP,UP,UP -> fade DOWN at .39/.40 = .39.
    plan = evaluate_signal(inp())
    assert plan is not None
    assert plan.stage is Stage.STAGE_EARLY
    assert plan.strategy is Strategy.STREAK_FADE
    assert plan.side is Side.DOWN
    assert plan.intent_role is Role.MAKER
    assert plan.limit_price == Decimal("0.39")
    assert plan.timeout_ms == 60_000
    assert plan.snapshot["streak_side"] == "Up"
    assert plan.snapshot["z_3w"] == pytest.approx(0.9)

    # Bid .45 / ask .47 -> limit .46: boost-only range (max .45 normal, .47 boost).
    streak_books = books("0.60", "0.61", "0.45", "0.47")
    assert (
        evaluate_strategy(
            inp(books=streak_books, boost=False),
            Strategy.STREAK_FADE,
        )
        is None
    )
    plan = evaluate_strategy(
        inp(books=streak_books, boost=True),
        Strategy.STREAK_FADE,
    )
    assert plan is not None and plan.limit_price == Decimal("0.46")
    # Limit .47 is the exact boosted ceiling.
    plan = evaluate_strategy(
        inp(books=books("0.60", "0.61", "0.46", "0.48"), boost=True),
        Strategy.STREAK_FADE,
    )
    assert plan is not None and plan.limit_price == Decimal("0.47")
    # Below .35 and above .47 reject.
    assert (
        evaluate_strategy(
            inp(books=books("0.60", "0.61", "0.33", "0.35"), boost=True),
            Strategy.STREAK_FADE,
        )
        is None
    )
    assert (
        evaluate_strategy(
            inp(books=books("0.60", "0.61", "0.47", "0.49"), boost=True),
            Strategy.STREAK_FADE,
        )
        is None
    )

    # Fade side UP when latest two prior closes are DOWN; negative z sum is allowed.
    plan = evaluate_strategy(
        inp(
            prior_outcomes=(Side.UP, Side.DOWN, Side.DOWN),
            prior_zs=(-1.2, -1.0, -1.0),
            books=books("0.39", "0.41", "0.60", "0.61"),
        ),
        Strategy.STREAK_FADE,
    )
    assert plan is not None
    assert plan.side is Side.UP
    assert plan.snapshot["z_3w"] == pytest.approx(-3.2)


def test_streak_fade_rejections_cooldown_and_fair_fallback():
    # Prior two not matching, too short, or None in last two reject.
    assert evaluate_strategy(inp(prior_outcomes=(Side.UP, Side.DOWN, Side.UP)), Strategy.STREAK_FADE) is None
    assert evaluate_strategy(inp(prior_outcomes=(Side.UP, Side.UP)), Strategy.STREAK_FADE) is None
    assert evaluate_strategy(inp(prior_outcomes=(Side.DOWN, None, Side.UP)), Strategy.STREAK_FADE) is None
    assert evaluate_strategy(inp(prior_outcomes=(Side.UP, None, None)), Strategy.STREAK_FADE) is None
    # An older None outside the last two is permitted.
    older_none = evaluate_strategy(inp(prior_outcomes=(None, Side.UP, Side.UP)), Strategy.STREAK_FADE)
    assert older_none is not None
    # Fewer than three prior z values or non-finite/missing z reject.
    assert evaluate_strategy(inp(prior_zs=(0.1, 0.2)), Strategy.STREAK_FADE) is None
    assert evaluate_strategy(inp(prior_zs=(None, 0.1, 0.2)), Strategy.STREAK_FADE) is None
    assert evaluate_strategy(inp(prior_zs=(float("inf"), 0.1, 0.2)), Strategy.STREAK_FADE) is None
    # Cumulative |z_3w| above 3.2 rejects.
    assert evaluate_strategy(inp(prior_zs=(1.1, 1.1, 1.1)), Strategy.STREAK_FADE) is None
    # Per-asset cooldown suppresses streak_fade and falls through to fair_value_maker.
    plan = evaluate_signal(inp(streak_cooldown_active=True))
    assert plan is not None
    assert plan.strategy is Strategy.FAIR_VALUE_MAKER
    assert plan.side is Side.UP
    # If fair value also fails, cooldown yields no signal.
    assert (
        evaluate_signal(
            inp(
                streak_cooldown_active=True,
                spot_mid=Decimal("90210"),
                boost=False,
            )
        )
        is None
    )


def test_window_lock_gate_limit_cap_boost_and_down_direction():
    lock_base = dict(
        now_ms=T0 * 1000 + 600_000,
        sigma_1m=0.001,
        spot_mid=Decimal("90450"),  # x=0.499%, z=2.23
        books=books("0.78", "0.79", "0.19", "0.21"),
    )
    plan = evaluate_strategy(inp(**lock_base), Strategy.WINDOW_LOCK)
    assert plan is not None
    assert plan.stage is Stage.STAGE_LOCK
    assert plan.strategy is Strategy.WINDOW_LOCK
    assert plan.side is Side.UP
    assert plan.intent_role is Role.TAKER
    assert plan.limit_price == Decimal("0.80")
    assert plan.shares == 5
    assert plan.timeout_ms == 0
    assert plan.snapshot["min_z"] == 1.10
    assert plan.snapshot["min_ask"] == "0.78"
    assert evaluate_signal(inp(**lock_base)) == plan

    # Limit is capped at .95 when ask + tick exceeds the cap.
    capped = dict(lock_base, books=books("0.94", "0.95", "0.04", "0.06"))
    plan = evaluate_strategy(inp(**capped), Strategy.WINDOW_LOCK)
    assert plan is not None and plan.limit_price == Decimal("0.95")

    # Ask .77 fails normal but passes boost (floor .76); limit .78.
    low_ask = dict(lock_base, books=books("0.76", "0.77", "0.22", "0.24"))
    assert evaluate_strategy(inp(**low_ask, boost=False), Strategy.WINDOW_LOCK) is None
    plan = evaluate_strategy(inp(**low_ask, boost=True), Strategy.WINDOW_LOCK)
    assert plan is not None and plan.limit_price == Decimal("0.78")
    assert plan.snapshot["min_ask"] == "0.76"

    # z ~0.98 passes boost (>=0.90) but fails normal (>=1.10).
    mid_z = dict(lock_base, spot_mid=Decimal("90198"))
    assert evaluate_strategy(inp(**mid_z, boost=False), Strategy.WINDOW_LOCK) is None
    plan = evaluate_strategy(inp(**mid_z, boost=True), Strategy.WINDOW_LOCK)
    assert plan is not None and plan.snapshot["min_z"] == 0.90

    # DOWN direction works symmetrically.
    down_lock = dict(
        lock_base,
        spot_mid=Decimal("89550"),
        books=books("0.19", "0.21", "0.78", "0.79"),
    )
    plan = evaluate_strategy(inp(**down_lock), Strategy.WINDOW_LOCK)
    assert plan is not None and plan.side is Side.DOWN
    assert plan.limit_price == Decimal("0.80")

    # Custom tick changes limit.
    custom_tick = dict(lock_base, ticks={Side.UP: Decimal("0.02")})
    plan = evaluate_strategy(inp(**custom_tick), Strategy.WINDOW_LOCK)
    assert plan is not None and plan.limit_price == Decimal("0.81")
    assert plan.snapshot["tick"] == "0.02"


def test_window_lock_rejections_and_stage_guards():
    lock_base = dict(
        now_ms=T0 * 1000 + 600_000,
        sigma_1m=0.001,
        spot_mid=Decimal("90450"),
        books=books("0.78", "0.79", "0.19", "0.21"),
    )
    def lock(**kw):
        return evaluate_strategy(inp(**{**lock_base, **kw}), Strategy.WINDOW_LOCK)

    assert lock(sigma_1m=None) is None
    assert lock(sigma_1m=0.0) is None
    assert lock(spot_mid=Decimal("90000")) is None  # x == 0
    assert lock(spot_mid=Decimal("89550")) is None  # favored UP mismatches down spot
    assert lock(books=books("0.94", "0.96", "0.03", "0.04")) is None  # ask > .95
    assert lock(books=books("0.75", "0.76", "0.23", "0.25")) is None  # ask below even boost floor
    assert lock(books=books("0.49", "0.50", "0.49", "0.50")) is None  # favored tie
    assert lock(spot_mid=Decimal("90010")) is None  # z below even boost threshold
    assert lock(now_ms=T0 * 1000 + 60_000) is None  # wrong stage
    assert lock(now_ms=T0 * 1000 + 400_000) is None  # gap between stages
    assert lock(now_ms=T0 * 1000 + 860_000) is None  # past lock stage
    assert evaluate_strategy(inp(**lock_base), Strategy.STREAK_FADE) is None
    assert evaluate_signal(inp(**{**lock_base, "books": books("0.49", "0.50", "0.49", "0.50")})) is None
