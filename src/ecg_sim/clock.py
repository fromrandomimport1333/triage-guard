"""One clock for the whole module (team rule: monotonic time, integer milliseconds)."""
from __future__ import annotations
import time


class MonotonicClock:
    """Real clock. ``speed`` > 1 runs the simulation faster than real time (dev only)."""

    def __init__(self, speed: float = 1.0):
        self.speed = float(speed)
        self._real0 = time.monotonic()
        self._origin_ms = int(time.monotonic_ns() // 1_000_000)

    def now_ms(self) -> int:
        return self._origin_ms + int((time.monotonic() - self._real0) * 1000 * self.speed)

    def sleep_until(self, target_ms: int) -> None:
        while True:
            remaining = target_ms - self.now_ms()
            if remaining <= 0:
                return
            time.sleep(min(0.01, remaining / 1000 / self.speed))


class ManualClock:
    """Deterministic clock for tests: sleeping just advances time."""

    def __init__(self, start_ms: int = 1_000_000):
        self._now = int(start_ms)

    def now_ms(self) -> int:
        return self._now

    def sleep_until(self, target_ms: int) -> None:
        self._now = max(self._now, int(target_ms))
