"""Camera source for the gate loop: the vision module's ``src/vision`` pipeline + an integration-side guard.

STOP-GAP (until the vision module fixes it, see Reviews/2026-12-03 Vision Module Review):
- bug (a): head/shoulder baselines are taken while the person is still entering the frame,
  which gives false HEAD_DROP / SLUMP;
- bug (b): "no face detected", even if no face was ever seen, becomes a VALID FACE_ABSENT
  with u_cam 0.85.
``StableFaceGuard`` therefore reports the camera as UNAVAILABLE until a face has been tracked
continuously for ``stable_ms`` (2 s); at that moment it asks the monitor to re-take its head and
shoulder baselines and keeps the camera unavailable while they calibrate (1.5 s). FACE_ABSENT
before any stable face is therefore never a valid reading. ``src/vision`` itself is not edited:
the hook is a subclass of ``CameraCapacityMonitor`` injected for the duration of the run.

``medical_signal()`` is the missing adapter CameraMedicalObservation -> gate ``camera_motor_score``.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Optional, Tuple

from src.triage_guard_cr01 import Signal

STABLE_FACE_MS = 2000
REBASELINE_MS = 1500        # = capacity_cues.BASELINE_CALIBRATION_SECONDS
MODELS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "models")


def medical_signal(obs, at_ms: int) -> Signal:
    """CameraMedicalObservation -> Signal for ``CR01Observation.camera_motor_score``.

    z_s -> value; quality/available as given; onset_ms re-based from the camera clock
    (``obs.at_ms``) to the gate clock (``at_ms``).
    """
    onset = None
    if obs.available and obs.onset_ms is not None:
        onset = at_ms - (obs.at_ms - obs.onset_ms)
    return Signal("camera", float(obs.z_s), float(obs.quality), at_ms,
                  available=bool(obs.available), onset_ms=onset)


@dataclass
class CameraReading:
    """What the gate loop gets from the camera on one tick (scalars only, no frames)."""
    at_ms: int
    capacity: Signal
    motor: Signal
    cues: Tuple[str, ...]
    guard: str                         # ok | no_stable_face | calibrating
    sqi_reason: str = ""
    raw_available: bool = True
    motor_z: float = 0.0
    alarm: bool = False
    raw_u_cam: float = 0.0              # vision output before the guard (for the record only)
    raw_cues: Tuple[str, ...] = ()


class StableFaceGuard:
    """Integration-side guard; see module docstring."""

    def __init__(self, stable_ms: int = STABLE_FACE_MS, rebaseline_ms: int = REBASELINE_MS,
                 on_rebaseline: Optional[Callable[[], None]] = None):
        self.stable_ms, self.rebaseline_ms = stable_ms, rebaseline_ms
        self.on_rebaseline = on_rebaseline
        self._present_since: Optional[int] = None
        self.stable_at: Optional[int] = None

    def state(self, face_present: bool, at_ms: int) -> str:
        if face_present:
            if self._present_since is None:
                self._present_since = at_ms
            if self.stable_at is None and at_ms - self._present_since >= self.stable_ms:
                self.stable_at = at_ms
                if self.on_rebaseline:
                    self.on_rebaseline()
        else:
            self._present_since = None
        if self.stable_at is None:
            return "no_stable_face"
        if at_ms - self.stable_at < self.rebaseline_ms:
            return "calibrating"
        return "ok"

    def apply(self, out, face_present: bool, at_ms: int) -> CameraReading:
        """``out`` is a CameraVisionOutput; returns the guarded reading stamped at ``at_ms``."""
        g = self.state(face_present, at_ms)
        cap, med = out.capacity_signal, out.medical_observation
        cap = replace(cap, at_ms=at_ms)
        motor = medical_signal(med, at_ms)
        if g != "ok" and cap.available:
            cap = Signal("camera", 0.0, 0.0, at_ms, available=False)
            motor = Signal("camera", 0.0, 0.0, at_ms, available=False)
        return CameraReading(at_ms, cap, motor, tuple(out.active_cues) if g == "ok" else (), g,
                             out.sqi_reason, out.capacity_signal.available,
                             float(med.z_s), bool(med.alarm_s),
                             float(out.capacity_signal.value), tuple(out.active_cues))


class _Stop(BaseException):
    pass


class VisionCameraSource:
    """Runs ``src.vision.camera_runner.run_camera_pipeline`` on a thread (video file or webcam).

    Video files are paced to real time so the 10 Hz gate sees them as a live camera.
    Any exception in the pipeline (incl. the SystemExit it raises when the camera cannot be
    opened) ends the thread; the watchdog then reports the camera unavailable.
    """
    simulated = False
    name = "camera"

    def __init__(self, clock, video: Optional[str] = None, camera_index: int = 0,
                 preview: bool = False, face_model: Optional[str] = None,
                 pose_model: Optional[str] = None, loop_video: bool = False):
        self.clock, self.video, self.camera_index = clock, video, camera_index
        self.preview, self.loop_video = preview, loop_video
        self.face_model = face_model or os.path.join(MODELS, "face_landmarker.task")
        self.pose_model = pose_model or os.path.join(MODELS, "pose_landmarker_lite.task")
        self._latest: Optional[CameraReading] = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.error: Optional[str] = None
        self.frames = 0
        self.finished = False

    def start(self) -> "VisionCameraSource":
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()
        return self

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        try:
            from src.vision import camera_runner
            from src.vision.capacity_cues import CameraCapacityMonitor
        except BaseException as e:  # missing mediapipe/opencv
            self.error = f"import_failed:{type(e).__name__}:{e}"
            return
        holder = {}

        class GuardedMonitor(CameraCapacityMonitor):
            """Records face presence and re-takes baselines on request (no change to the vision module's code)."""
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.face_present = False
                self.rebaseline = False
                holder["mon"] = self

            def update(self, inp, t):
                if self.rebaseline:
                    self.rebaseline = False
                    self.head.reset_reference()
                    self.slump.reset_reference()
                self.face_present = bool(inp.camera_ok and inp.face_present)
                return super().update(inp, t)

        def rebaseline():
            if "mon" in holder:
                holder["mon"].rebaseline = True

        guard = StableFaceGuard(on_rebaseline=rebaseline)
        t0_wall = time.monotonic()

        def on_output(out):
            if self._stop.is_set():
                raise _Stop()
            if self.video:                                     # pace the clip to real time
                clip_s = out.capacity_signal.at_ms / 1000.0
                delay = t0_wall + clip_s - time.monotonic()
                if delay > 0:
                    self._stop.wait(delay)
            now = self.clock.now_ms()
            mon = holder.get("mon")
            reading = guard.apply(out, bool(mon and mon.face_present), now)
            with self._lock:
                self._latest = reading
                self.frames += 1

        original = camera_runner.CameraCapacityMonitor
        camera_runner.CameraCapacityMonitor = GuardedMonitor
        try:
            while True:
                camera_runner.run_camera_pipeline(
                    self.face_model, self.pose_model, camera_index=self.camera_index,
                    video_path=self.video, headless=not self.preview, on_output=on_output)
                if not (self.video and self.loop_video) or self._stop.is_set():
                    break
                t0_wall = time.monotonic()
            self.finished = True
        except _Stop:
            pass
        except BaseException as e:  # noqa: BLE001 - incl. SystemExit("Could not open camera")
            self.error = f"{type(e).__name__}:{e}"
        finally:
            camera_runner.CameraCapacityMonitor = original

    def read(self, now_ms: int) -> Optional[CameraReading]:
        with self._lock:
            return self._latest

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


@dataclass
class CamSeg:
    """Scripted camera segment (seconds since loop start)."""
    t_s: float
    face_present: bool = True
    u_cam: float = 0.0
    quality: float = 0.95
    available: bool = True
    cues: Tuple[str, ...] = ()
    z_s: float = 0.0
    motor_quality: float = 0.9
    motor_onset: bool = False
    raises: bool = False
    silent: bool = False


class ScriptedCameraSource:
    """Scripted ``CameraVisionOutput`` frames for tests and scenarios, passed through the same guard."""
    simulated = True
    name = "camera"

    def __init__(self, script, guard: Optional[StableFaceGuard] = None):
        from src.vision.camera_adapter import CameraMedicalObservation, CameraVisionOutput
        self._Med, self._Out = CameraMedicalObservation, CameraVisionOutput
        self.script = sorted(script, key=lambda s: s.t_s)
        self.guard = guard or StableFaceGuard()
        self.t0_ms: Optional[int] = None
        self._last: Optional[CameraReading] = None
        self._onset: Optional[int] = None

    def read(self, now_ms: int) -> Optional[CameraReading]:
        if self.t0_ms is None:
            self.t0_ms = now_ms
        t_s = (now_ms - self.t0_ms) / 1000.0
        seg = None
        for s in self.script:
            if s.t_s <= t_s:
                seg = s
        if seg is None:
            return None
        if seg.raises:
            raise RuntimeError("camera: simulated processing failure")
        if seg.silent:
            return self._last
        if seg.motor_onset and self._onset is None:
            self._onset = self.t0_ms + int(seg.t_s * 1000)
        if not seg.motor_onset:
            self._onset = None
        cap = Signal("camera", seg.u_cam if seg.available else 0.0,
                     seg.quality if seg.available else 0.0, now_ms, available=seg.available)
        med = self._Med("camera", seg.z_s, seg.z_s >= 0.70, self._onset, 0, 0.0,
                        seg.motor_quality if seg.available else 0.0, now_ms, seg.available)
        out = self._Out(cap, med, seg.cues, None, "ok" if seg.available else "dark")
        self._last = self.guard.apply(out, seg.face_present and seg.available, now_ms)
        return self._last
