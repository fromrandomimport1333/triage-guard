"""Steering test traces + evidence (so the gate can be tested without CARLA).

The live steering signal comes from the CARLA module. This file gives (1) recorded-style traces in the
same Signal format and (2) a reference converter so both sides agree on what `value` means:
    Signal('vehicle_steering').value = evidence of NO driver input, in [0, 1]  (1 = no input at all)
Driving straight with hands on the wheel still produces micro-corrections; a perfectly still wheel for
several seconds is the evidence. It is one corroborating source and never decides alone.
"""
from __future__ import annotations
from collections import deque
import numpy as np
from src.triage_guard_cr01 import Signal


def generate_trace(segments, rate_hz: float = 20.0, seed: int = 0):
    """segments: list of (kind, duration_s); kind in normal | no_input | dropout.
    Returns (t_s, steer, available, label) as numpy arrays. 'dropout' = no data at all."""
    rng = np.random.default_rng(seed)
    t, steer, avail, labels = [], [], [], []
    x, now, bump, bump_left = 0.0, 0.0, 0.0, 0
    for kind, dur in segments:
        for _ in range(int(dur * rate_hz)):
            if kind == "normal":
                if bump_left == 0 and rng.random() < 1.0 / (4.0 * rate_hz):
                    bump, bump_left = rng.uniform(-0.12, 0.12), int(rate_hz)
                x += -0.08 * x + 0.004 * rng.standard_normal()
                u = x + (bump * np.sin(np.pi * (1 - bump_left / rate_hz)) if bump_left else 0.0)
                bump_left = max(0, bump_left - 1)
                val = u
            else:                                    # no_input / dropout: the wheel is held still
                val = steer[-1] if steer else 0.0
            t.append(now)
            steer.append(val)
            avail.append(kind != "dropout")
            labels.append(kind)
            now += 1.0 / rate_hz
    return np.array(t), np.array(steer), np.array(avail), labels


class SteeringEvidence:
    def __init__(self, window_s: float = 3.0, activity_ref: float = 0.003, source_id: str = "vehicle_steering",
                 max_gap_ms: int = 1000):
        self.window_ms, self.ref, self.source_id, self.max_gap_ms = int(window_s * 1000), activity_ref, source_id, max_gap_ms
        self._buf: deque = deque()

    def push(self, t_ms: int, steer: float, available: bool = True):
        if available and np.isfinite(steer):
            self._buf.append((int(t_ms), float(steer)))
        while self._buf and self._buf[0][0] < t_ms - self.window_ms - 1000:
            self._buf.popleft()

    def signal(self, now_ms: int) -> Signal:
        if not self._buf or now_ms - self._buf[-1][0] > self.max_gap_ms:
            return Signal(self.source_id, 0.0, 0.0, now_ms, available=False)
        pts = [(t, s) for t, s in self._buf if t >= now_ms - self.window_ms]
        if len(pts) < 5 or pts[-1][0] - pts[0][0] < 0.8 * self.window_ms:
            return Signal(self.source_id, 0.0, 0.0, now_ms, available=False)      # not enough history yet
        v = np.array([s for _, s in pts])
        activity = float(np.mean(np.abs(np.diff(v))))
        evidence = float(np.clip(1.0 - activity / self.ref, 0.0, 1.0))
        return Signal(self.source_id, evidence, 1.0, pts[-1][0], available=True)
