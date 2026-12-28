"""Pure V2 two-stage signal evaluation for 15-minute Up/Down windows.

Stage 1 (stage_early, 30-390s):
  Priority 1 ``streak_fade``: after at least two consecutive same-direction prior
  15m closes, fade the streak only when the cumulative 3-window ``|z_3w|`` is
  <= 3.2. The per-asset 45-minute streak-fade loss cooldown is supplied by the
  caller. Place a 5-share GTC maker bid at
  ``min(best_ask - tick, best_bid + tick)`` in [0.35, 0.45] (boost allows 0.47).
  Priority 2 ``fair_value_maker``: favored ask in [0.52, 0.75], spread >= 0.02,
  and model edge over ``best_bid + tick`` >= 0.035 (boost relaxes to 0.020).
  Place a 5-share GTC maker bid at ``best_bid + tick``.

Stage 2 (stage_lock, 420-855s):
  ``window_lock``: favored side matches spot direction, ``z >= 1.10`` (boost
  relaxes to 0.90), favored ask in [0.78, 0.95] (boost lowers the floor to
  0.76). Place a 5-share FAK taker at ``min(best_ask + tick, 0.95)``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from turbo_edge.domain import Role, Side, Stage, Strategy, Window
from turbo_edge.money import CENT
from turbo_edge.orderbook import OrderBook, favored_side
from turbo_edge.volatility import normal_cdf, sigma_remaining

STAGE_EARLY_MS = (30_000, 390_000)
STAGE_LOCK_MS = (420_000, 855_000)
WINDOW_SECONDS = 900
HARD_CUTOFF_SECONDS = 870
SHARES = 5

STREAK_MIN_BID = Decimal("0.35")
STREAK_MAX_BID = Decimal("0.45")
STREAK_BOOST_MAX_BID = Decimal("0.47")
STREAK_MIN_PRIOR_CONSECUTIVE = 2
STREAK_Z3W_MAX = 3.2

FAIR_VALUE_ASK = (Decimal("0.52"), Decimal("0.75"))
FAIR_VALUE_BOOST_MIN_EDGE = Decimal("0.020")
FAIR_VALUE_MIN_EDGE = Decimal("0.035")
FAIR_VALUE_MIN_SPREAD = Decimal("0.02")

WINDOW_LOCK_ASK = (Decimal("0.78"), Decimal("0.95"))
WINDOW_LOCK_BOOST_MIN_ASK = Decimal("0.76")
WINDOW_LOCK_BOOST_MIN_Z = 0.90
WINDOW_LOCK_MAX_LIMIT = Decimal("0.95")
WINDOW_LOCK_MIN_Z = 1.10

PACE_FRESH_MS = 3_600_000
PACE_FRESH_MIN_SETTLEMENTS = 14
PACE_TARGET_TRADES_PER_HOUR = 13.5
PACE_TRAILING_HOURS = 3


@dataclass(frozen=True, slots=True)
class PaceConfig:
    boost: bool
    fair_value_min_edge: Decimal
    streak_max_bid: Decimal
    window_lock_min_z: float
    window_lock_min_ask: Decimal


def pace_config(boost: bool) -> PaceConfig:
    return PaceConfig(
        boost=boost,
        fair_value_min_edge=(
            FAIR_VALUE_BOOST_MIN_EDGE if boost else FAIR_VALUE_MIN_EDGE
        ),
        streak_max_bid=STREAK_BOOST_MAX_BID if boost else STREAK_MAX_BID,
        window_lock_min_z=WINDOW_LOCK_BOOST_MIN_Z if boost else WINDOW_LOCK_MIN_Z,
        window_lock_min_ask=(
            WINDOW_LOCK_BOOST_MIN_ASK if boost else WINDOW_LOCK_ASK[0]
        ),
    )


def pace_trades_per_hour(trailing_settlements: int) -> float:
    return trailing_settlements / float(PACE_TRAILING_HOURS)


def compute_pace_boost(
    *,
    initialized_ts: int,
    now_ms: int,
    total_settlements: int,
    trailing_settlements: int,
) -> bool:
    """Whether the adaptive pace controller should relax entry gates."""
    if now_ms - initialized_ts < PACE_FRESH_MS:
        return True
    if total_settlements < PACE_FRESH_MIN_SETTLEMENTS:
        return True
    return pace_trades_per_hour(trailing_settlements) < PACE_TARGET_TRADES_PER_HOUR


@dataclass(frozen=True, slots=True)
class StrategyInput:
    asset: str
    window: Window
    now_ms: int
    spot_mid: Decimal
    s0: Decimal
    books: dict[Side, OrderBook]
    sigma_1m: float | None
    prior_outcomes: tuple[Side | None, ...] = ()
    prior_zs: tuple[float | None, ...] = ()
    streak_cooldown_active: bool = False
    boost: bool = False
    ticks: dict[Side, Decimal] | None = None


@dataclass(frozen=True, slots=True)
class OrderPlan:
    stage: Stage
    strategy: Strategy
    side: Side
    limit_price: Decimal
    shares: int
    intent_role: Role
    snapshot: dict[str, object]

    @property
    def timeout_ms(self) -> int:
        return self.strategy.timeout_ms


def stage_for_elapsed_ms(elapsed_ms: int) -> Stage | None:
    """Map window elapsed milliseconds to a stage, with inclusive bounds."""
    if STAGE_EARLY_MS[0] <= elapsed_ms <= STAGE_EARLY_MS[1]:
        return Stage.STAGE_EARLY
    if STAGE_LOCK_MS[0] <= elapsed_ms <= STAGE_LOCK_MS[1]:
        return Stage.STAGE_LOCK
    return None


def _tick(inp: StrategyInput, side: Side) -> Decimal:
    if inp.ticks is not None:
        tick = inp.ticks.get(side)
        if tick is not None and tick > 0:
            return tick
    return CENT


def _in_range(value: Decimal, bounds: tuple[Decimal, Decimal]) -> bool:
    return bounds[0] <= value <= bounds[1]


def _base_snapshot(
    inp: StrategyInput,
    strategy: Strategy,
    side: Side,
    favored_ask: Decimal | None,
    limit_price: Decimal,
    intent_role: Role,
) -> dict[str, object]:
    elapsed_sec = (inp.now_ms - inp.window.t_start_ms) / 1000.0
    r_spot = float((inp.spot_mid - inp.s0) / inp.s0) if inp.s0 > 0 else 0.0
    return {
        "strategy": strategy.value,
        "stage": strategy.stage.value,
        "asset": inp.asset,
        "window_id": inp.window.window_id,
        "side": side.value,
        "mid": str(inp.spot_mid),
        "s0": str(inp.s0),
        "r_spot": r_spot,
        "favored_ask": str(favored_ask) if favored_ask is not None else None,
        "shares": SHARES,
        "intent_role": intent_role.value,
        "limit_price": str(limit_price),
        "elapsed_sec": elapsed_sec,
    }


def _evaluate_streak_fade(inp: StrategyInput, cfg: PaceConfig) -> OrderPlan | None:
    if inp.streak_cooldown_active:
        return None
    if len(inp.prior_outcomes) < 3 or len(inp.prior_zs) < 3:
        return None
    outcomes = inp.prior_outcomes[-3:]
    zs = inp.prior_zs[-3:]
    last_two = outcomes[-STREAK_MIN_PRIOR_CONSECUTIVE:]
    if any(side is None for side in last_two):
        return None
    streak_side = last_two[-1]
    if last_two[0] is not streak_side:
        return None
    if any(z is None or not math.isfinite(z) for z in zs):
        return None
    z_3w = sum(float(z) for z in zs if z is not None)
    if abs(z_3w) > STREAK_Z3W_MAX:
        return None

    fade_side = streak_side.opposite
    book = inp.books.get(fade_side)
    if book is None:
        return None
    best_bid = book.best_bid()
    best_ask = book.best_ask()
    if best_bid is None or best_ask is None:
        return None
    tick = _tick(inp, fade_side)
    limit = min(best_ask - tick, best_bid + tick)
    if limit < STREAK_MIN_BID or limit > cfg.streak_max_bid:
        return None
    snapshot = _base_snapshot(
        inp,
        Strategy.STREAK_FADE,
        fade_side,
        None,
        limit,
        Role.MAKER,
    )
    snapshot.update(
        {
            "streak_side": streak_side.value,
            "prior_outcomes": [side.value if side else None for side in outcomes],
            "prior_zs": [float(z) if z is not None else None for z in zs],
            "z_3w": z_3w,
            "best_bid": str(best_bid),
            "best_ask": str(best_ask),
            "tick": str(tick),
        }
    )
    return OrderPlan(
        Strategy.STREAK_FADE.stage,
        Strategy.STREAK_FADE,
        fade_side,
        limit,
        SHARES,
        Role.MAKER,
        snapshot,
    )


def _evaluate_fair_value(
    inp: StrategyInput,
    favored: Side,
    favored_ask: Decimal,
    cfg: PaceConfig,
) -> OrderPlan | None:
    if not _in_range(favored_ask, FAIR_VALUE_ASK):
        return None
    if inp.sigma_1m is None or inp.sigma_1m <= 0 or inp.s0 <= 0 or inp.spot_mid <= 0:
        return None
    book = inp.books[favored]
    best_bid = book.best_bid()
    if best_bid is None:
        return None
    spread = favored_ask - best_bid
    if spread < FAIR_VALUE_MIN_SPREAD:
        return None
    tick = _tick(inp, favored)
    limit = best_bid + tick
    if limit <= 0 or limit >= favored_ask:
        return None
    elapsed_sec = (inp.now_ms - inp.window.t_start_ms) / 1000.0
    tau = WINDOW_SECONDS - elapsed_sec
    sigma_rem = sigma_remaining(inp.sigma_1m, tau)
    if sigma_rem is None or sigma_rem <= 0:
        return None
    ratio = float(inp.spot_mid / inp.s0)
    if ratio <= 0:
        return None
    x = math.log(ratio)
    z = favored.direction * x / sigma_rem
    p_model = normal_cdf(z)
    edge = Decimal(str(p_model)) - limit
    if edge < cfg.fair_value_min_edge:
        return None
    snapshot = _base_snapshot(
        inp,
        Strategy.FAIR_VALUE_MAKER,
        favored,
        favored_ask,
        limit,
        Role.MAKER,
    )
    snapshot.update(
        {
            "best_bid": str(best_bid),
            "spread": str(spread),
            "tick": str(tick),
            "sigma_1m": inp.sigma_1m,
            "sigma_rem": sigma_rem,
            "x": x,
            "z": z,
            "p_model": p_model,
            "edge": str(edge),
            "min_edge": str(cfg.fair_value_min_edge),
        }
    )
    return OrderPlan(
        Strategy.FAIR_VALUE_MAKER.stage,
        Strategy.FAIR_VALUE_MAKER,
        favored,
        limit,
        SHARES,
        Role.MAKER,
        snapshot,
    )


def _evaluate_window_lock(
    inp: StrategyInput,
    favored: Side,
    favored_ask: Decimal,
    cfg: PaceConfig,
) -> OrderPlan | None:
    if favored_ask < cfg.window_lock_min_ask or favored_ask > WINDOW_LOCK_ASK[1]:
        return None
    if inp.sigma_1m is None or inp.sigma_1m <= 0 or inp.s0 <= 0 or inp.spot_mid <= 0:
        return None
    ratio = float(inp.spot_mid / inp.s0)
    if ratio <= 0:
        return None
    x = math.log(ratio)
    if x == 0:
        return None
    direction = Side.UP if x > 0 else Side.DOWN
    if favored is not direction:
        return None
    elapsed_sec = (inp.now_ms - inp.window.t_start_ms) / 1000.0
    tau = WINDOW_SECONDS - elapsed_sec
    sigma_rem = sigma_remaining(inp.sigma_1m, tau)
    if sigma_rem is None or sigma_rem <= 0:
        return None
    z = direction.direction * x / sigma_rem
    if z < cfg.window_lock_min_z:
        return None
    tick = _tick(inp, direction)
    limit = min(favored_ask + tick, WINDOW_LOCK_MAX_LIMIT)
    snapshot = _base_snapshot(
        inp,
        Strategy.WINDOW_LOCK,
        direction,
        favored_ask,
        limit,
        Role.TAKER,
    )
    snapshot.update(
        {
            "tick": str(tick),
            "sigma_1m": inp.sigma_1m,
            "sigma_rem": sigma_rem,
            "x": x,
            "z": z,
            "min_z": cfg.window_lock_min_z,
            "min_ask": str(cfg.window_lock_min_ask),
        }
    )
    return OrderPlan(
        Strategy.WINDOW_LOCK.stage,
        Strategy.WINDOW_LOCK,
        direction,
        limit,
        SHARES,
        Role.TAKER,
        snapshot,
    )


def evaluate_strategy(inp: StrategyInput, strategy: Strategy) -> OrderPlan | None:
    """Evaluate one named V2 strategy, checking stage bounds and book readiness."""
    if inp.s0 <= 0 or inp.spot_mid <= 0:
        return None
    elapsed_ms = inp.now_ms - inp.window.t_start_ms
    active_stage = stage_for_elapsed_ms(elapsed_ms)
    if active_stage is None or active_stage is not strategy.stage:
        return None
    up_book = inp.books.get(Side.UP)
    down_book = inp.books.get(Side.DOWN)
    if (
        up_book is None
        or down_book is None
        or not up_book.is_two_sided()
        or not down_book.is_two_sided()
    ):
        return None
    cfg = pace_config(inp.boost)
    if strategy is Strategy.STREAK_FADE:
        return _evaluate_streak_fade(inp, cfg)
    favored = favored_side(up_book, down_book)
    if favored is None:
        return None
    favored_side_value, favored_ask = favored
    if strategy is Strategy.FAIR_VALUE_MAKER:
        return _evaluate_fair_value(inp, favored_side_value, favored_ask, cfg)
    if strategy is Strategy.WINDOW_LOCK:
        return _evaluate_window_lock(inp, favored_side_value, favored_ask, cfg)
    return None  # pragma: no cover - exhaustive enum guard


def evaluate_signal(inp: StrategyInput) -> OrderPlan | None:
    """Evaluate the active stage's strategies in priority order."""
    elapsed_ms = inp.now_ms - inp.window.t_start_ms
    stage = stage_for_elapsed_ms(elapsed_ms)
    if stage is Stage.STAGE_EARLY:
        for strategy in (Strategy.STREAK_FADE, Strategy.FAIR_VALUE_MAKER):
            plan = evaluate_strategy(inp, strategy)
            if plan is not None:
                return plan
        return None
    if stage is Stage.STAGE_LOCK:
        return evaluate_strategy(inp, Strategy.WINDOW_LOCK)
    return None
