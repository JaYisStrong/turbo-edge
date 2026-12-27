"""Rolling 1-minute volatility and lognormal signal math."""

from __future__ import annotations

import math
import statistics

RETURN_WINDOW = 30
CLOSES_REQUIRED = 31


def log_returns(closes: list[float]) -> list[float]:
    """Continuous log returns between consecutive closes."""
    result: list[float] = []
    for previous, current in zip(closes, closes[1:], strict=False):
        if previous <= 0 or current <= 0:
            return []
        result.append(math.log(current / previous))
    return result


def compute_sigma_1m(returns: list[float]) -> float | None:
    """Sample standard deviation (ddof=1) of the last 30 completed 1m log returns.

    Returns None if fewer than 30 returns are available or the result is non-finite or
    non-positive (a zero-volatility estimate cannot be used for z-scores).
    """
    if len(returns) < RETURN_WINDOW:
        return None
    window = returns[-RETURN_WINDOW:]
    if any(not math.isfinite(value) for value in window):
        return None
    sigma = statistics.stdev(window)
    if not math.isfinite(sigma) or sigma <= 0:
        return None
    return sigma


def sigma_remaining(sigma_1m: float | None, tau_seconds: float) -> float | None:
    """sigma_rem = sigma_1m * sqrt(tau / 60) for positive remaining time tau."""
    if sigma_1m is None or not math.isfinite(sigma_1m) or sigma_1m <= 0:
        return None
    if tau_seconds <= 0:
        return None
    value = sigma_1m * math.sqrt(tau_seconds / 60.0)
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def compute_signal_metrics(ratio: float, sigma_rem: float) -> dict[str, float]:
    """Return x, z, and p_model = Phi(z) for price ratio mid/S0 and residual sigma."""
    x = math.log(ratio)
    z = x / sigma_rem
    return {"x": x, "z": z, "p_model": normal_cdf(z)}


def closes_to_sigma(closes: list[float]) -> float | None:
    """Convenience: derive sigma_1m from raw closes (oldest first)."""
    return compute_sigma_1m(log_returns(closes))
