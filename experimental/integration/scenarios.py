"""Scripted end-to-end scenarios (no camera, microphone, ECG, CAN hardware or broker needed).

Every scripted source is marked simulated in telemetry. Times are seconds since loop start.
Camera scripts go through the same StableFaceGuard as the real vision pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from experimental.integration.camera import CamSeg, ScriptedCameraSource
from experimental.integration.stubs import ScriptedSignalSource, Segment

NORMAL = CamSeg(0.0, face_present=True, u_cam=0.0)
HEAD_DROP = ("HEAD_DROP",)
FAINT = ("HEAD_DROP", "EYE_CLOSURE")


@dataclass
class Scenario:
    name: str
    description: str
    camera: list
    ecg: list
    steering: list
    voice: str                      # scripted voice mode: responded | no_response | unknown
    duration_s: float
    markers: list = field(default_factory=list)   # (t_s, label[, fn(loop)])
    expect_request: bool = False
    detector_ecg: Optional[str] = None   # start the real ECG module on this rhythm instead of a script

    def sources(self, clock=None):
        if self.detector_ecg:
            from experimental.integration.team_modules import EcgDetectorSource
            ecg = EcgDetectorSource(clock, rhythm=self.detector_ecg)
        else:
            ecg = ScriptedSignalSource("ecg", "ecg", self.ecg)
        return (ScriptedCameraSource(self.camera), ecg,
                ScriptedSignalSource("steering", "vehicle_steering", self.steering))


def _faint_camera(t_drop: float = 9.5, z_s: float = 0.0, motor_onset: bool = False):
    return [NORMAL,
            CamSeg(t_drop, u_cam=0.85, cues=HEAD_DROP, z_s=z_s, motor_onset=motor_onset),
            CamSeg(t_drop + 1.5, u_cam=0.95, cues=FAINT, z_s=z_s, motor_onset=motor_onset)]


ECG_NORMAL = [Segment(0.0, 0.10, 0.90)]
HANDS_OFF_AT = 10.5
STEER_HANDS_OFF = [Segment(0.0, 0.0, 0.9), Segment(HANDS_OFF_AT, 0.9, 0.9)]
FAINT_MARKERS = [(8.0, "acted faint begins", None, True)]   # (t_s, label, fn, onset)


def _set_can_fault(fault: Optional[str]) -> Callable:
    def f(loop):
        loop.can.fault = fault
    return f


def _set_rhythm(rhythm: str) -> Callable:
    def f(loop):
        loop.ecg.set_rhythm(rhythm)
    return f


def build(name: str) -> Scenario:
    s = {
        "unresponsive": Scenario(
            "unresponsive", "Driver faints, does not answer the voice check, steering corroborates: "
            "request -> CAN accepted -> controlled stop -> contacts/EMS notified once.",
            _faint_camera(), ECG_NORMAL, STEER_HANDS_OFF, "no_response", 50.0, FAINT_MARKERS,
            expect_request=True),
        "responsive": Scenario(
            "responsive", "Head drops (e.g. looking down) but the driver answers: no request.",
            _faint_camera(), ECG_NORMAL, STEER_HANDS_OFF, "responded", 30.0,
            [(8.0, "driver looks down (acted)", None, True)]),
        "seizure": Scenario(
            "seizure", "Seizure-like rhythmic motion then incapacity, no answer: seizure_like + request.",
            [NORMAL, CamSeg(8.5, u_cam=0.0, z_s=0.85, motor_onset=True),
             CamSeg(9.5, u_cam=0.85, cues=HEAD_DROP, z_s=0.90, motor_onset=True),
             CamSeg(11.0, u_cam=0.95, cues=FAINT, z_s=0.90, motor_onset=True)],
            ECG_NORMAL, STEER_HANDS_OFF, "no_response", 50.0, [(8.0, "acted seizure begins", None, True)],
            expect_request=True),
        "cardiac": Scenario(
            "cardiac", "ECG rhythm alarm (replayed score) then collapse, no answer: cardiac_rhythm + request.",
            _faint_camera(), [Segment(0.0, 0.10, 0.90), Segment(6.0, 0.92, 0.85, onset=True)],
            STEER_HANDS_OFF, "no_response", 50.0, [(6.0, "replayed arrhythmia begins", None, True)],
            expect_request=True),
        "cardiac_ecg": Scenario(
            "cardiac_ecg", "The ECG module's real ECG detector on a replayed VT rhythm (switched at 10 s, "
            "after its warm-up), then collapse at 14 s, no answer: cardiac_rhythm + request.",
            _faint_camera(t_drop=14.0), [], [Segment(0.0, 0.0, 0.9), Segment(15.0, 0.9, 0.9)],
            "no_response", 55.0, [(10.0, "replayed VT rhythm begins", _set_rhythm("vt"), True)],
            expect_request=True, detector_ecg="normal"),
        "voice_unknown": Scenario(
            "voice_unknown", "Microphone stalls during the check: voice unknown -> uncertain, no request.",
            _faint_camera(), ECG_NORMAL, STEER_HANDS_OFF, "unknown", 30.0, FAINT_MARKERS),
        "camera_unavailable": Scenario(
            "camera_unavailable", "Camera dark/covered the whole run: no valid cues -> uncertain, no request.",
            [CamSeg(0.0, face_present=False, available=False, quality=0.0)],
            ECG_NORMAL, STEER_HANDS_OFF, "no_response", 25.0, FAINT_MARKERS),
        "no_face_start": Scenario(
            "no_face_start", "Vision bug (b): nobody ever detected -> FACE_ABSENT u_cam 0.85; the "
            "integration guard keeps the camera unavailable -> no prompt, no request.",
            [CamSeg(0.0, face_present=False, u_cam=0.0),
             CamSeg(1.5, face_present=False, u_cam=0.85, cues=("FACE_ABSENT",))],
            ECG_NORMAL, STEER_HANDS_OFF, "no_response", 25.0),
        "camera_crash": Scenario(
            "camera_crash", "Camera module raises from 9.5 s (processing failure): unavailable + "
            "health event, loop survives, no request.",
            [NORMAL, CamSeg(9.5, raises=True)], ECG_NORMAL, STEER_HANDS_OFF, "no_response", 25.0,
            FAINT_MARKERS),
        "ecg_stale": Scenario(
            "ecg_stale", "ECG module stops publishing at 5 s (stale): unavailable + health event; "
            "the capacity path still works (request), medical stays unknown.",
            _faint_camera(), [Segment(0.0, 0.10, 0.90), Segment(5.0, silent=True)],
            STEER_HANDS_OFF, "no_response", 50.0, FAINT_MARKERS, expect_request=True),
        "can_attack": Scenario(
            "can_attack", "Unresponsive driver; an attacker tampers CAN frames for 1 s at 3 s (a NONE "
            "frame turned into SAFE_STOP: rejected by the vehicle's MAC check), the link recovers and the "
            "genuine request is acknowledged later.",
            _faint_camera(), ECG_NORMAL, STEER_HANDS_OFF, "no_response", 50.0,
            FAINT_MARKERS + [(3.0, "CAN tamper attack starts", _set_can_fault("tamper")),
                             (4.0, "CAN tamper attack ends", _set_can_fault(None))],
            expect_request=True),
    }
    if name not in s:
        raise KeyError(f"unknown scenario {name!r}; choose from {', '.join(s)}")
    return s[name]


NAMES = ("unresponsive", "responsive", "seizure", "cardiac", "cardiac_ecg", "voice_unknown", "camera_unavailable",
         "no_face_start", "camera_crash", "ecg_stale", "can_attack")
