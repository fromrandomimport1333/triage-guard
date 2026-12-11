"""steering_signal.py - The vehicle module's CARLA steering signal for the TRIAGE-GUARD gate.

Reads the driver's real steering input from the CARLA 'hero' vehicle every tick
and turns it into Signal('vehicle_steering', value, quality, at_ms, available).

  value     1.0 = driver is steering, 0.0 = no steering input (over a short window)
  quality   0..1, how full the time window is (low right after start)
  at_ms     time.monotonic() in milliseconds (the team's one clock)
  available False if CARLA stopped, the hero car is missing, or a read failed.
            A fault is never reported as a normal value (rule 3).

Run:  python steering_signal.py        (while manual_control.py is running)
"""
import time
from collections import deque

import carla

try:
    from src.triage_guard_cr01 import Signal  # the team's shared type
except ImportError:  # fallback so this file runs on its own
    from dataclasses import dataclass

    @dataclass
    class Signal:
        source_id: str
        value: float
        quality: float
        at_ms: int
        available: bool = True


HOST, PORT = "localhost", 2000
RATE_HZ = 20          # how often we read the control
WINDOW_S = 1.5        # decision window
DEADBAND = 0.02       # |steer| above this counts as input
RANGE_MIN = 0.01      # steer changing by more than this counts as input
MAX_GAP_S = 0.25      # a longer pause between samples halves the quality


class SteeringSource:
    def __init__(self, host=HOST, port=PORT):
        self.host, self.port = host, port
        self.vehicle = None
        self.buf = deque()  # (time, steer)

    def _connect(self):
        client = carla.Client(self.host, self.port)
        client.set_timeout(2.0)  # short, so a dead server is detected quickly
        world = client.get_world()
        for actor in world.get_actors().filter("vehicle.*"):
            if actor.attributes.get("role_name") == "hero":
                self.vehicle = actor
                return
        raise RuntimeError("no hero vehicle")

    def read(self) -> Signal:
        now = time.monotonic()
        at_ms = int(now * 1000)
        try:
            if self.vehicle is None:
                self._connect()
            steer = self.vehicle.get_control().steer
        except Exception:
            self.vehicle = None
            self.buf.clear()
            return Signal("vehicle_steering", 0.0, 0.0, at_ms, available=False)

        self.buf.append((now, steer))
        while self.buf and now - self.buf[0][0] > WINDOW_S:
            self.buf.popleft()

        vals = [s for _, s in self.buf]
        active = max(abs(v) for v in vals) > DEADBAND or (max(vals) - min(vals)) > RANGE_MIN
        times = [t for t, _ in self.buf]
        span = times[-1] - times[0]
        # coverage of the window in time (not a sample count, so it does not
        # depend on the exact loop rate); small tolerance for the sample spacing
        quality = min(1.0, (span + 2.0 / RATE_HZ) / WINDOW_S)
        max_gap = max((b - a for a, b in zip(times, times[1:])), default=0.0)
        if max_gap > MAX_GAP_S:  # the loop stalled inside the window
            quality *= 0.5
        return Signal("vehicle_steering", 1.0 if active else 0.0, quality, at_ms)


if __name__ == "__main__":
    source = SteeringSource()
    print("reading steering... (Ctrl+C to stop)")
    period = 1.0 / RATE_HZ
    next_t = time.monotonic()
    try:
        while True:
            sig = source.read()
            state = "STEERING" if sig.value else "no input"
            if not sig.available:
                state = "UNAVAILABLE"
            print(f"{state:12s} value={sig.value:.0f} quality={sig.quality:.2f} "
                  f"at_ms={sig.at_ms} available={sig.available}")
            next_t = max(next_t + period, time.monotonic())  # no catch-up burst after a stall
            time.sleep(max(0.0, next_t - time.monotonic()))
    except KeyboardInterrupt:
        pass