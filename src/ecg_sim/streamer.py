"""Real-time ECG streamer: chunked playback at the true sampling rate, one monotonic clock."""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np
from .clock import MonotonicClock
from .faults import apply_faults


@dataclass(frozen=True)
class Chunk:
    seq: int                    # increases by 1 per chunk produced by the sensor (gaps = lost data)
    t_ms: int                   # acquisition time of the LAST sample (claimed by the sensor)
    samples: np.ndarray
    fs: float
    lead_off: bool = False      # the hardware lead-off pin
    truth_label: str | None = None   # evaluation only. The detector must never read this.

    @property
    def t_start_ms(self) -> int:
        return int(self.t_ms - len(self.samples) / self.fs * 1000)


@dataclass(frozen=True)
class Tick:
    now_ms: int
    chunk: Chunk | None         # None = nothing arrived this period (dropout)
    truth_label: str


class ECGStreamer:
    def __init__(self, source, fs: float, faults=(), chunk_s: float = 0.1, clock=None, seed: int = 0):
        self.source, self.fs, self.chunk_s = source, float(fs), chunk_s
        self.clock = clock or MonotonicClock()
        self.faults, self.live_faults = list(faults), []
        self._rng = np.random.default_rng(seed)
        self.t0_ms: int | None = None
        self._stop = False

    def set_live_fault(self, kind: str | None, amp: float = 0.6):
        """Toggle a fault from the keyboard during the demo (kind=None clears it)."""
        from .faults import Fault
        self.live_faults = [] if kind is None else [Fault(kind, 0.0, 1e9, amp)]

    def stop(self):
        self._stop = True

    def __iter__(self):
        n = max(1, int(round(self.chunk_s * self.fs)))
        self.t0_ms = self.clock.now_ms()
        seq, last_ok_t = 0, self.t0_ms
        while not self._stop:
            out = self.source.read(n)
            if out is None:
                return
            samples, label = out
            seq += 1
            dur_ms = len(samples) / self.fs * 1000
            t_ms = int(self.t0_ms + (seq - 1) * self.chunk_s * 1000 + dur_ms)
            self.clock.sleep_until(t_ms)
            a_s, b_s = (t_ms - dur_ms - self.t0_ms) / 1000, (t_ms - self.t0_ms) / 1000
            samples2, t_claim, lead_off, delivered = apply_faults(
                self.faults + self.live_faults, a_s, b_s, samples, t_ms, self._rng, last_ok_t)
            if not delivered:
                yield Tick(self.clock.now_ms(), None, label)
                continue
            if t_claim == t_ms:
                last_ok_t = t_ms
            yield Tick(self.clock.now_ms(),
                       Chunk(seq, t_claim, samples2, self.fs, lead_off, label), label)
