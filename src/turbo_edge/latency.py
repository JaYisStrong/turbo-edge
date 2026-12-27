"""Deterministic seeded latency and settlement-lag models.

Submit latency: shifted log-normal with min=190ms, p50=260ms, p95=440ms.
Cancel latency: shifted log-normal with min=170ms, p50=220ms, p95=380ms.
Settlement redemption lag: integer uniform 60..150 seconds inclusive.
"""

from __future__ import annotations

import hashlib
import math
import random
import statistics

LatencyParams = tuple[float, float, float]

SUBMIT_LATENCY: LatencyParams = (190.0, 260.0, 440.0)
CANCEL_LATENCY: LatencyParams = (170.0, 220.0, 380.0)
SETTLEMENT_LAG_MIN_SEC = 60
SETTLEMENT_LAG_MAX_SEC = 150
_NORMAL_95 = 1.6448536269514722
_NORMAL_50 = 0.0


def shifted_lognormal_params(p_min: float, p50: float, p95: float) -> tuple[float, float, float]:
    """Derive (min, mu, sigma) for min + LogNormal(mu, sigma) from p50/p95 quantiles."""
    if not (0.0 <= p_min < p50 < p95):
        raise ValueError("latency quantiles must satisfy 0 <= min < p50 < p95")
    mu = math.log(p50 - p_min)
    sigma = (math.log(p95 - p_min) - mu) / (_NORMAL_95 - _NORMAL_50)
    if sigma <= 0:
        raise ValueError("latency sigma must be positive")
    return p_min, mu, sigma


def sample_latency(params: LatencyParams, rng: random.Random) -> int:
    """Sample an integer millisecond latency from shifted log-normal parameters."""
    p_min, mu, sigma = params
    return int(round(p_min + math.exp(rng.normalvariate(mu, sigma))))


def derive_seed(seed: int, purpose: str, key: str) -> int:
    """Derive an independent deterministic 64-bit seed for one stochastic draw."""
    digest = hashlib.blake2b(
        f"{seed}:{purpose}:{key}".encode(), digest_size=8, person=b"turboedge"
    ).digest()
    return int.from_bytes(digest, "big", signed=False)


class LatencyModel:
    """Seeded latency draws keyed by order and trigger so paths do not share RNG state."""

    def __init__(
        self,
        seed: int,
        *,
        submit_params: LatencyParams | None = None,
        cancel_params: LatencyParams | None = None,
    ) -> None:
        self.seed = int(seed)
        self.submit_params = submit_params or shifted_lognormal_params(*SUBMIT_LATENCY)
        self.cancel_params = cancel_params or shifted_lognormal_params(*CANCEL_LATENCY)

    def _rng(self, purpose: str, key: str) -> random.Random:
        return random.Random(derive_seed(self.seed, purpose, key))

    def draw(self, purpose: str, key: str) -> float:
        rng = self._rng(purpose, key)
        return rng.random()

    def submit_ms(self, order_id: str) -> int:
        return sample_latency(self.submit_params, self._rng("submit", order_id))

    def cancel_ms(self, order_id: str, trigger: str) -> int:
        return sample_latency(self.cancel_params, self._rng("cancel", f"{order_id}:{trigger}"))

    def settlement_lag_sec(self, window_id: str, asset: str) -> int:
        rng = self._rng("settlement_lag", f"{window_id}:{asset}")
        return rng.randint(SETTLEMENT_LAG_MIN_SEC, SETTLEMENT_LAG_MAX_SEC)


def historical_summary(values: list[int]) -> dict[str, float]:
    """Small stats helper used by tests and diagnostics."""
    if not values:
        return {"count": 0.0, "min": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "count": float(len(ordered)),
        "min": float(ordered[0]),
        "median": float(statistics.median(ordered)),
        "p95": float(ordered[idx]),
        "max": float(ordered[-1]),
    }
