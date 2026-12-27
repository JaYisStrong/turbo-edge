"""Injectable wall clock."""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now_ms(self) -> int: ...  # pragma: no cover


class RealClock:
    """UTC epoch milliseconds from the system clock."""

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class VirtualClock:
    """Deterministic clock advanced explicitly by tests and replay."""

    def __init__(self, start_ms: int) -> None:
        self._now = int(start_ms)

    def now_ms(self) -> int:
        return self._now

    def set(self, ts_ms: int) -> None:
        if ts_ms < self._now:
            raise ValueError("virtual clock cannot move backwards")
        self._now = int(ts_ms)

    def advance(self, delta_ms: int) -> int:
        if delta_ms < 0:
            raise ValueError("virtual clock cannot move backwards")
        self._now += int(delta_ms)
        return self._now
