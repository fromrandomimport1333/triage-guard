"""Clocks, small source interfaces and the SIMULATED stand-ins for modules that are not ready.

Not ready yet (marked ``simulated: true`` in every telemetry event they produce):
- ECG: ``ScriptedSignalSource`` or ``EcgReplaySource`` (CSV trace).
- Steering corroboration: ``ScriptedSignalSource`` or ``MirrorCameraSteering``.
- CAN link: ``CanLink`` runs ``src/can_demo.py`` (SecOC sender + gateway) on its
  virtual / in-process bus. Real, but not a physical CAN controller.
- Vehicle / CARLA: ``SimulatedVehicle``, a minimum-risk-manoeuvre state machine.

Swap points: any object with ``read(now_ms) -> Signal | None`` (+ optional ``alive()`` and
``close()``) is a signal source; any object with ``step(now_ms, accepted_request, decision)``
and ``snapshot()`` is a vehicle; ``CanLink`` can be replaced by anything with ``exchange()``.
"""
from __future__ import annotations

import csv
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence

from src.triage_guard_cr01 import Signal
from src import can_demo


# --------------------------------------------------------------------------- clocks
class RealClock:
    """Monotonic ms. The gate, the voice prompt and telemetry share it."""
    realtime = True

    def now_ms(self) -> int:
        return int(time.monotonic() * 1000)

    def seconds(self) -> float:
        return time.monotonic()


class SimClock:
    """Simulated time for scripted runs and tests: advanced by the loop, not by the wall."""
    realtime = False

    def __init__(self, start_ms: int = 1_000_000):
        self._t = start_ms
        self._lock = threading.Lock()

    def now_ms(self) -> int:
        with self._lock:
            return self._t

    def seconds(self) -> float:
        return self.now_ms() / 1000.0

    def advance(self, ms: int) -> None:
        with self._lock:
            self._t += int(ms)


# --------------------------------------------------------------------------- signal sources
class SignalSource(Protocol):
    name: str
    simulated: bool

    def read(self, now_ms: int) -> Optional[Signal]: ...


@dataclass
class Segment:
    """From ``t_s`` (seconds since loop start) on, the source reports these values."""
    t_s: float
    value: float = 0.0
    quality: float = 0.9
    available: bool = True
    onset: bool = False            # stamp onset_ms at the start of this segment
    raises: bool = False           # simulate a processing failure inside the module
    silent: bool = False           # stop producing samples (stale source)


class ScriptedSignalSource:
    """Piecewise-constant Signal from a script. Stand-in for ECG / steering modules."""

    def __init__(self, name: str, source_id: str, script: Sequence[Segment], simulated: bool = True):
        self.name, self.source_id, self.simulated = name, source_id, simulated
        self.script = sorted(script, key=lambda s: s.t_s)
        self.t0_ms: Optional[int] = None
        self._last: Optional[Signal] = None

    def _segment(self, now_ms: int) -> Optional[Segment]:
        if self.t0_ms is None:
            self.t0_ms = now_ms
        t_s = (now_ms - self.t0_ms) / 1000.0
        seg = None
        for s in self.script:
            if s.t_s <= t_s:
                seg = s
        return seg

    def read(self, now_ms: int) -> Optional[Signal]:
        seg = self._segment(now_ms)
        if seg is None:
            return None
        if seg.raises:
            raise RuntimeError(f"{self.name}: simulated processing failure")
        if seg.silent:
            return self._last                       # no new sample: ages until stale
        onset = None
        if seg.onset:
            onset = self.t0_ms + int(seg.t_s * 1000)
        self._last = Signal(self.source_id, seg.value, seg.quality, now_ms,
                            available=seg.available, onset_ms=onset)
        return self._last


class EcgReplaySource:
    """Replays an ECG *rhythm-score* trace (CSV: t_s,value,quality[,available]); no raw samples.

    Stand-in for the ECG module, which will publish a ``Signal('ecg', ...)`` itself.
    """
    simulated = True

    def __init__(self, path: str, name: str = "ecg"):
        self.name = name
        rows = []
        with open(path) as f:
            for r in csv.DictReader(f):
                rows.append(Segment(float(r["t_s"]), float(r["value"]), float(r["quality"]),
                                    str(r.get("available", "1")).strip() not in ("0", "false", "False")))
        self._inner = ScriptedSignalSource(name, "ecg", rows)

    def read(self, now_ms: int) -> Optional[Signal]:
        return self._inner.read(now_ms)


class MirrorCameraSteering:
    """SIMULATED steering: reports 'no steering input' 1 s after the camera cues go bad.

    Demo only. It is derived from the camera, so it is NOT independent evidence; it exists
    so a live camera demo can reach the request path until the CARLA steering module lands.
    """
    simulated = True

    def __init__(self, camera_value: Callable[[], Optional[Signal]], delay_ms: int = 1000):
        self.name, self.source_id = "steering", "vehicle_steering"
        self.camera_value = camera_value
        self.delay_ms = delay_ms
        self._bad_since: Optional[int] = None

    def read(self, now_ms: int) -> Optional[Signal]:
        cam = self.camera_value()
        bad = cam is not None and cam.available and cam.value >= 0.80
        if not bad:
            self._bad_since = None
        elif self._bad_since is None:
            self._bad_since = now_ms
        hands_off = bad and now_ms - self._bad_since >= self.delay_ms
        return Signal(self.source_id, 0.9 if hands_off else 0.0, 0.9, now_ms)


def constant_source(name: str, source_id: str, value: float, quality: float = 0.9,
                    available: bool = True) -> ScriptedSignalSource:
    return ScriptedSignalSource(name, source_id, [Segment(0.0, value, quality, available)])


# --------------------------------------------------------------------------- CAN link
REASON_MAP = {
    "corroborated_incapacity_oem_evaluation_eligible": "corroborated_incapacity",
    "controller_unhealthy_no_new_maneuver_request": "controller_unhealthy",
    "missing_approved_capability_or_outside_odd": "capability_missing",
    "driver_responsive": "none",
    "incapacity_not_independently_corrobated": "incapacity_uncorroborated",
}


@dataclass
class CanResult:
    sent: bool
    accepted: bool
    reason: str
    request: str
    gateway_request: str
    frame_hex: str = ""


class CanLink:
    """EmergencyAssessment frame over ``src/can_demo.py``'s virtual bus, checked by its SecOC gateway.

    ``fault`` (tests/demos): None | 'tamper' (attacker flips request bits) | 'drop' (bus silent).
    """
    simulated = True

    def __init__(self, key: bytes = b"demo-key-not-for-vehicles"):
        self.bus = can_demo.make_bus()
        self.tx = can_demo.SecOCSender(key)
        self.gw = can_demo.SecOCGateway(key)
        self.fault: Optional[str] = None
        self.transport = type(self.bus).__name__

    def exchange(self, a: Optional[can_demo.Assessment]) -> CanResult:
        """Send one frame (or none if ``a`` is None: supervisor silent) and let the gateway judge it."""
        if a is None or self.fault == "drop":
            state = self.gw.tick_without_frame()
            return CanResult(False, False, "no_frame_this_cycle", "NONE", state)
        frame = bytearray(self.tx.pack(a))
        if self.fault == "tamper":
            frame[2] = (frame[2] & 0x3F) | (can_demo.REQUEST["EVAL_MRM"] << 6)
            frame[0] = can_demo.crc8(bytes(frame[1:7]) + bytes([can_demo.E2E_DATA_ID]))
        self.bus.send(can_demo.ARBITRATION_ID, bytes(frame))
        got = self.bus.recv()
        if got is None:
            state = self.gw.tick_without_frame()
            return CanResult(True, False, "not_received", a.request, state, bytes(frame).hex())
        ok, why, _ = self.gw.receive(got[1])
        if not ok:
            # A rejected frame counts as a missed cycle at the gateway.
            state = self.gw.tick_without_frame()
        else:
            state = self.gw.state_request
        return CanResult(True, ok, why, a.request, state, bytes(frame).hex())

    def close(self) -> None:
        self.bus.shutdown()


# --------------------------------------------------------------------------- vehicle
@dataclass
class VehicleState:
    speed_kmh: float
    hazards: bool
    mrm: str
    position: dict
    simulated: bool = True
    detail: str = ""


@dataclass
class SimulatedVehicle:
    """SIMULATED OEM minimum-risk manoeuvre, started only by an accepted EVAL_MRM request.

    none -> warning (hazards on, 1.5 s) -> decelerating (to 30 km/h) -> positioning (lane change
    to the shoulder, 3 s) -> decelerating -> stopped. The OEM owns the manoeuvre: once started it
    is latched until stopped, unless the driver answers (``capacity == 'responsive'``) before the
    stop, which counts as a driver override. Stand-in for the CARLA vehicle.
    """
    speed_kmh: float = 80.0
    decel_kmh_s: float = 9.0              # ~2.5 m/s^2, comfortable controlled braking
    warning_ms: int = 1500
    positioning_ms: int = 3000
    positioning_speed_kmh: float = 30.0
    lane_width_m: float = 3.5
    x: float = 0.0
    y: float = 0.0
    mrm: str = "none"
    hazards: bool = False
    detail: str = ""
    _phase_since: int = 0
    _last_ms: Optional[int] = None
    _pos_from_speed: Optional[float] = None

    def _enter(self, phase: str, now_ms: int) -> None:
        self.mrm, self._phase_since = phase, now_ms

    def step(self, now_ms: int, accepted_request: str, decision=None) -> VehicleState:
        dt = 0.0 if self._last_ms is None else (now_ms - self._last_ms) / 1000.0
        self._last_ms = now_ms
        in_phase = now_ms - self._phase_since
        if self.mrm == "none":
            if accepted_request == "EVAL_MRM":
                self.hazards, self.detail = True, "mrm_started_by_accepted_request"
                self._enter("warning", now_ms)
        elif self.mrm != "stopped" and decision is not None and decision.capacity == "responsive":
            self.hazards, self.detail = False, "driver_override"
            self._enter("none", now_ms)
        elif self.mrm == "warning" and in_phase >= self.warning_ms:
            self._enter("decelerating", now_ms)
        elif self.mrm == "decelerating":
            if self._pos_from_speed is None and self.speed_kmh <= self.positioning_speed_kmh:
                self._pos_from_speed = self.speed_kmh
                self._enter("positioning", now_ms)
            elif self.speed_kmh <= 0.0:
                self._enter("stopped", now_ms)
        elif self.mrm == "positioning":
            self.y = self.lane_width_m * min(1.0, in_phase / self.positioning_ms)
            if in_phase >= self.positioning_ms:
                self._enter("decelerating", now_ms)
        if self.mrm in ("decelerating", "positioning"):
            rate = self.decel_kmh_s * (0.3 if self.mrm == "positioning" else 1.0)
            self.speed_kmh = max(0.0, self.speed_kmh - rate * dt)
            if self.speed_kmh == 0.0 and self.mrm == "decelerating":
                self._enter("stopped", now_ms)
        if self.mrm == "stopped":
            self.speed_kmh = 0.0
        self.x += self.speed_kmh / 3.6 * dt
        return self.snapshot()

    def snapshot(self) -> VehicleState:
        return VehicleState(round(self.speed_kmh, 2), self.hazards, self.mrm,
                            {"x": round(self.x, 1), "y": round(self.y, 2)}, True, self.detail)

    def position(self) -> dict:
        return {"x": round(self.x, 1), "y": round(self.y, 2)}
