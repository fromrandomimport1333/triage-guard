"""Named ECG scenarios for tests, experiments and the demo. All synthetic unless noted."""
from __future__ import annotations
from dataclasses import dataclass, field
from .faults import Fault
from .waveforms import build_recording, Recording


@dataclass
class Scenario:
    name: str
    recording: Recording
    faults: list = field(default_factory=list)
    expect_alarm: bool = False          # a correct detector alarms during the anomaly
    expect_unavailable: bool = False    # a correct detector reports a sensor problem
    note: str = ""


def _s(name, segs, fs, seed, faults=None, **kw):
    return Scenario(name, build_recording(segs, fs=fs, seed=seed, name=name), list(faults or []), **kw)


def all_scenarios(fs: float = 250.0, seed: int = 0) -> dict:
    n = lambda d: ("normal", d)
    sc = [
        _s("normal", [n(60)], fs, seed, note="normal driving, no event"),
        _s("sinus_tachy", [n(20), ("sinus_tachy", 40)], fs, seed, note="125 bpm sinus: must NOT alarm"),
        _s("vt_episode", [n(25), ("vt", 35)], fs, seed, expect_alarm=True, note="185 bpm wide-complex rhythm at 25 s"),
        _s("vf_episode", [n(25), ("vf", 35)], fs, seed, expect_alarm=True, note="chaotic 4-7 Hz activity at 25 s"),
        _s("asystole_episode", [n(25), ("asystole", 35)], fs, seed, expect_alarm=True, note="no beats, electrodes still attached, from 25 s"),
        _s("brady_episode", [n(25), ("brady", 35)], fs, seed, expect_alarm=True, note="32 bpm from 25 s"),
        _s("lead_off", [n(60)], fs, seed, [Fault("flat_lead", 30, 10)], expect_unavailable=True,
           note="electrode peeled: unavailable, never normal, never an alarm"),
        _s("dropout", [n(60)], fs, seed, [Fault("dropout", 30, 6)], expect_unavailable=True,
           note="link cut: unavailable within about 1 s"),
        _s("noise_burst", [n(60)], fs, seed, [Fault("noise_burst", 30, 6, amp=0.6)], expect_unavailable=True,
           note="EMG / loose electrode: unavailable, no false rhythm alarm"),
        _s("stale_timestamps", [n(60)], fs, seed, [Fault("stale_timestamp", 30, 8)], expect_unavailable=True,
           note="frozen / replayed timestamps (data-integrity fault)"),
        _s("svt_episode", [n(25), ("svt", 35)], fs, seed, note="185 bpm NARROW-complex: outside VT/VF, must NOT alarm (QRS-width rule)"),
        _s("af_irregular", [n(20), ("af", 40)], fs, seed, note="irregularly irregular 95 bpm: must NOT alarm"),
        _s("pvc_ectopy", [("normal_pvc", 60)], fs, seed, note="10 % wide ectopic beats: must NOT alarm"),
        _s("mains_hum", [n(60)], fs, seed, [Fault("mains_hum", 0, 60, amp=0.5, hz=50.0)],
           note="50 Hz hum, half an R-wave: must stay available, no alarm"),
        _s("vt_with_mains_hum", [n(25), ("vt", 35)], fs, seed, [Fault("mains_hum", 0, 60, amp=0.5, hz=50.0)],
           expect_alarm=True, note="VT must still be detected through strong 50 Hz hum"),
        _s("motion_artifact", [n(60)], fs, seed, [Fault("motion_artifact", 10, 50, amp=1.0)],
           note="wheel-contact motion: no false rhythm alarm (may be briefly unavailable)"),
        _s("vt_then_lead_off", [n(25), ("vt", 35)], fs, seed, [Fault("flat_lead", 45, 10)],
           expect_alarm=True, expect_unavailable=True, note="dangerous rhythm, then the sensor is lost"),
    ]
    return {s.name: s for s in sc}
