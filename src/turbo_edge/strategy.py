"""Pure three-phase signal evaluation for 15-minute Up/Down windows.

Phase A (early_impulse, 60-270s):
  |r_spot| >= 0.0010 (BTC) or 0.0014 (others); favored ask in [0.53, 0.64];
  spot direction must match favored side; limit = ask - 0.01; 6 shares; maker intent.
Phase B (mid_momentum, 300-570s):
  signed r_spot >= 0.0018; favored ask in [0.65, 0.79]; strict 60s micro-trend aligned;
  spread >= 0.02 => maker at bid + 0.01, 5 shares;
  spread == 0.01 and asset != BTC => taker only if p_model - ask - fee_per_share > 0.025.
Phase C (window_lock_agg, 600-825s):
  favored ask in [0.80, 0.93]; |ln(mid/S0)| > 1.25 * sigma_rem; taker limit
  min(ask + 0.01, 0.93); 5 shares; all assets.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from turbo_edge.domain import Phase, Role, Side, Window
from turbo_edge.money import CENT, ONE, asset_fee_rate
from turbo_edge.orderbook import OrderBook, favored_side
from turbo_edge.volatility import normal_cdf, sigma_remaining

PHASE_A_MS = (60_000, 270_000)
PHASE_B_MS = (300_000, 570_000)
PHASE_C_MS = (600_000, 825_000)
PHASE_A_THRESHOLD = {"BTC": Decimal("0.0010")}
PHASE_A_THRESHOLD_OTHER = Decimal("0.0014")
PHASE_A_ASK = (Decimal("0.53"), Decimal("0.64"))
PHASE_B_ASK = (Decimal("0.65"), Decimal("0.79"))
PHASE_C_ASK = (Decimal("0.80"), Decimal("0.93"))
PHASE_B_MAKER_SPREAD = Decimal("0.02")
PHASE_B_TAKER_SPREAD = Decimal("0.01")
PHASE_B_SIGNED_RETURN = 0.0018
PHASE_B_EDGE_THRESHOLD = Decimal("0.025")
PHASE_C_X_MULT = 1.25
WINDOW_SECONDS = 900
HARD_CUTOFF_SECONDS = 870
PHASE_A_SHARES = 6
PHASE_B_SHARES = 5
PHASE_C_SHARES = 5


@dataclass(frozen=True, slots=True)
class StrategyInput:
    asset: str
    window: Window
    now_ms: int
    spot_mid: Decimal
    s0: Decimal
    books: dict[Side, OrderBook]
    micro_ref: Decimal | None
    sigma_1m: float | None


@dataclass(frozen=True, slots=True)
class OrderPlan:
    phase: Phase
    side: Side
    limit_price: Decimal
    shares: int
    intent_role: Role
    snapshot: dict[str, object]


def phase_for_elapsed_ms(elapsed_ms: int) -> Phase | None:
    """Map window elapsed milliseconds to a phase, with inclusive phase bounds."""
    if PHASE_A_MS[0] <= elapsed_ms <= PHASE_A_MS[1]:
        return Phase.EARLY_IMPULSE
    if PHASE_B_MS[0] <= elapsed_ms <= PHASE_B_MS[1]:
        return Phase.MID_MOMENTUM
    if PHASE_C_MS[0] <= elapsed_ms <= PHASE_C_MS[1]:
        return Phase.WINDOW_LOCK_AGG
    return None


def phase_elapsed_seconds(phase: Phase, window: Window, now_ms: int) -> float:
    _ = phase
    return (now_ms - window.t_start_ms) / 1000.0


def _in_range(value: Decimal, bounds: tuple[Decimal, Decimal]) -> bool:
    return bounds[0] <= value <= bounds[1]


def _base_snapshot(
    inp: StrategyInput,
    phase: Phase,
    side: Side,
    ask: Decimal,
    favored_ask: Decimal,
    shares: int,
    intent_role: Role,
    limit_price: Decimal,
) -> dict[str, object]:
    elapsed_sec = (inp.now_ms - inp.window.t_start_ms) / 1000.0
    r_spot = (inp.spot_mid - inp.s0) / inp.s0
    return {
        "phase": phase.value,
        "asset": inp.asset,
        "window_id": inp.window.window_id,
        "side": side.value,
        "mid": str(inp.spot_mid),
        "s0": str(inp.s0),
        "r_spot": float(r_spot),
        "ask": str(ask),
        "favored_ask": str(favored_ask),
        "shares": shares,
        "intent_role": intent_role.value,
        "limit_price": str(limit_price),
        "elapsed_sec": elapsed_sec,
    }


def _evaluate_phase_a(
    inp: StrategyInput, favored: Side, favored_ask: Decimal
) -> OrderPlan | None:
    r_spot = (inp.spot_mid - inp.s0) / inp.s0
    if r_spot == 0:
        return None
    threshold = PHASE_A_THRESHOLD.get(inp.asset, PHASE_A_THRESHOLD_OTHER)
    if abs(r_spot) < threshold:
        return None
    direction = Side.UP if r_spot > 0 else Side.DOWN
    if favored is not direction:
        return None
    if not _in_range(favored_ask, PHASE_A_ASK):
        return None
    limit = favored_ask - CENT
    snapshot = _base_snapshot(
        inp,
        Phase.EARLY_IMPULSE,
        favored,
        favored_ask,
        favored_ask,
        PHASE_A_SHARES,
        Role.MAKER,
        limit,
    )
    return OrderPlan(
        Phase.EARLY_IMPULSE, favored, limit, PHASE_A_SHARES, Role.MAKER, snapshot
    )


def _evaluate_phase_b(
    inp: StrategyInput, favored: Side, favored_ask: Decimal
) -> OrderPlan | None:
    if not _in_range(favored_ask, PHASE_B_ASK):
        return None
    r_spot = (inp.spot_mid - inp.s0) / inp.s0
    if r_spot == 0:
        return None
    direction = Side.UP if r_spot > 0 else Side.DOWN
    if favored is not direction:
        return None
    if direction.direction * float(r_spot) < PHASE_B_SIGNED_RETURN:
        return None
    if inp.micro_ref is None:
        return None
    if (inp.spot_mid - inp.micro_ref) * direction.direction <= 0:
        return None
    book = inp.books[direction]
    best_bid = book.best_bid()
    if best_bid is None:
        return None
    spread = favored_ask - best_bid
    elapsed_sec = (inp.now_ms - inp.window.t_start_ms) / 1000.0
    tau = WINDOW_SECONDS - elapsed_sec

    if spread >= PHASE_B_MAKER_SPREAD:
        limit = best_bid + CENT
        if limit >= favored_ask or limit <= 0:
            return None
        snapshot = _base_snapshot(
            inp,
            Phase.MID_MOMENTUM,
            direction,
            favored_ask,
            favored_ask,
            PHASE_B_SHARES,
            Role.MAKER,
            limit,
        )
        snapshot.update(
            {"best_bid": str(best_bid), "spread": str(spread), "micro_ref": str(inp.micro_ref)}
        )
        return OrderPlan(
            Phase.MID_MOMENTUM, direction, limit, PHASE_B_SHARES, Role.MAKER, snapshot
        )

    if spread != PHASE_B_TAKER_SPREAD or inp.asset == "BTC":
        return None

    sigma_rem = sigma_remaining(inp.sigma_1m, tau)
    if sigma_rem is None or sigma_rem <= 0:
        return None
    ratio = float(inp.spot_mid / inp.s0)
    if ratio <= 0:
        return None
    x = math.log(ratio)
    z = direction.direction * x / sigma_rem
    p_model = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    fee_rate = asset_fee_rate(inp.asset)
    fee_per_share = fee_rate * favored_ask * (ONE - favored_ask)
    p_model_decimal = Decimal(str(p_model))
    edge = p_model_decimal - favored_ask - fee_per_share
    if edge <= PHASE_B_EDGE_THRESHOLD:
        return None
    snapshot = _base_snapshot(
        inp,
        Phase.MID_MOMENTUM,
        direction,
        favored_ask,
        favored_ask,
        PHASE_B_SHARES,
        Role.TAKER,
        favored_ask,
    )
    snapshot.update(
        {
            "best_bid": str(best_bid),
            "spread": str(spread),
            "micro_ref": str(inp.micro_ref),
            "sigma_1m": inp.sigma_1m,
            "sigma_rem": sigma_rem,
            "x": x,
            "z": z,
            "p_model": p_model,
            "fee_per_share": float(fee_per_share),
            "edge": edge,
        }
    )
    return OrderPlan(Phase.MID_MOMENTUM, direction, favored_ask, PHASE_B_SHARES, Role.TAKER, snapshot)


def _evaluate_phase_c(
    inp: StrategyInput, favored: Side, favored_ask: Decimal
) -> OrderPlan | None:
    if not _in_range(favored_ask, PHASE_C_ASK):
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
    if abs(x) <= PHASE_C_X_MULT * sigma_rem:
        return None
    limit = min(favored_ask + CENT, PHASE_C_ASK[1])
    snapshot = _base_snapshot(
        inp,
        Phase.WINDOW_LOCK_AGG,
        direction,
        favored_ask,
        favored_ask,
        PHASE_C_SHARES,
        Role.TAKER,
        limit,
    )
    snapshot.update({"sigma_1m": inp.sigma_1m, "sigma_rem": sigma_rem, "x": x})
    return OrderPlan(
        Phase.WINDOW_LOCK_AGG, direction, limit, PHASE_C_SHARES, Role.TAKER, snapshot
    )


def evaluate_signal(inp: StrategyInput) -> OrderPlan | None:
    """Evaluate all gates for the current elapsed time. Pure and side-effect free."""
    if inp.s0 <= 0 or inp.spot_mid <= 0:
        return None
    elapsed_ms = inp.now_ms - inp.window.t_start_ms
    phase = phase_for_elapsed_ms(elapsed_ms)
    if phase is None:
        return None
    up_book = inp.books.get(Side.UP)
    down_book = inp.books.get(Side.DOWN)
    if up_book is None or down_book is None or not up_book.is_two_sided() or not down_book.is_two_sided():
        return None
    favored = favored_side(up_book, down_book)
    if favored is None:
        return None
    favored_side_value, favored_ask = favored
    if phase is Phase.EARLY_IMPULSE:
        return _evaluate_phase_a(inp, favored_side_value, favored_ask)
    if phase is Phase.MID_MOMENTUM:
        return _evaluate_phase_b(inp, favored_side_value, favored_ask)
    if phase is Phase.WINDOW_LOCK_AGG:
        return _evaluate_phase_c(inp, favored_side_value, favored_ask)
    return None  # pragma: no cover - exhaustive enum guard


def compute_phase_b_edge(
    asset: str, ask: Decimal, sigma_1m: float, tau_seconds: float, ratio: float
) -> dict[str, float | Decimal | None]:
    """Expose Phase-B model diagnostics for tests and analytics."""
    sigma_rem = sigma_remaining(sigma_1m, tau_seconds)
    if sigma_rem is None or sigma_rem <= 0 or ratio <= 0:
        return {"sigma_rem": sigma_rem, "x": None, "z": None, "p_model": None, "edge": None}
    x = math.log(ratio)
    direction = -1 if ratio < 1.0 else 1
    z = direction * x / sigma_rem
    p_model = normal_cdf(z)
    metrics = {"x": x, "z": z, "p_model": p_model}
    fee_per_share = asset_fee_rate(asset) * ask * (ONE - ask)
    p_model_decimal = Decimal(str(metrics["p_model"]))
    edge = p_model_decimal - ask - fee_per_share
    return {
        "sigma_rem": sigma_rem,
        "fee_per_share": fee_per_share,
        "edge": edge,
        **metrics,
    }
