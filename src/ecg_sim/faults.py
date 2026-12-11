"""Sensor-fault injection. A fault changes what the *sensor link* delivers, never the truth label."""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np

KINDS = ("dropout", "flat_lead", "noise_burst", "stale_timestamp", "mains_hum", "motion_artifact")


@dataclass(frozen=True)
class Fault:
    kind: str
    start_s: float
    duration_s: float
    amp: float = 0.6            # noise_burst: noise std | mains_hum: hum amplitude | motion_artifact: step size
    hz: float = 50.0            # mains_hum frequency

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"fault kind must be one of {KINDS}")

    def active(self, a_s: float, b_s: float) -> bool:
        return a_s < self.start_s + self.duration_s and b_s > self.start_s


def apply_faults(faults, a_s, b_s, samples, t_ms, rng, last_ok_t_ms):
    """Return (samples, t_ms, lead_off, delivered). ``a_s``/``b_s`` = chunk span in stream time."""
    lead_off, delivered = False, True
    for f in faults:
        if not f.active(a_s, b_s):
            continue
        if f.kind == "dropout":
            delivered = False
        elif f.kind == "flat_lead":
            samples, lead_off = np.zeros_like(samples), True
        elif f.kind == "noise_burst":
            samples = samples + f.amp * rng.standard_normal(len(samples))
        elif f.kind == "mains_hum":
            tt = a_s + np.arange(len(samples)) / (len(samples) / (b_s - a_s))
            samples = samples + f.amp * np.sin(2 * np.pi * f.hz * tt)
        elif f.kind == "motion_artifact":
            samples = samples + _motion_artifact(a_s, b_s, len(samples), f)
        elif f.kind == "stale_timestamp":
            t_ms = last_ok_t_ms          # replayed / frozen timestamps
    return samples, t_ms, lead_off, delivered


def _motion_artifact(a_s, b_s, n, f):
    """Wheel-contact motion: a baseline step every 7 s (decays in ~1.2 s) and a 30 ms spike 3 s later.
    Deterministic function of stream time, so chunk boundaries do not matter."""
    t = a_s + np.arange(n) / (n / (b_s - a_s))
    out = np.zeros(n)
    for k in range(int((a_s - f.start_s) // 7) - 1, int((b_s - f.start_s) // 7) + 1):
        if k < 0:
            continue
        t0 = f.start_s + 7.0 * k
        amp = f.amp * (1 if np.random.default_rng(k).random() < 0.5 else -1)
        m = t >= t0
        out[m] += amp * np.exp(-(t[m] - t0) / 1.2)
        sp = (t >= t0 + 3.0) & (t < t0 + 3.03)
        out[sp] += 3.0 * f.amp
    return out
