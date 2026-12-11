"""Scripted end-to-end tests of the integration gate loop (no camera, microphone, CAN or broker)."""
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

pytest.importorskip("numpy")

from experimental.integration import scenarios  # noqa: E402
from experimental.integration.camera import (  # noqa: E402
    CamSeg, ScriptedCameraSource, StableFaceGuard, medical_signal)
from experimental.integration.gate_loop import GateLoop, LoopConfig  # noqa: E402
from experimental.integration.notify_link import NotificationLink, RecordingNotifier  # noqa: E402
from experimental.integration.stubs import (  # noqa: E402
    CanLink, ScriptedSignalSource, Segment, SimClock, SimulatedVehicle)
from experimental.integration.voice import VoiceChannel  # noqa: E402
from experimental.telemetry.telemetry import SOURCES, RunLog, read_run  # noqa: E402

# ---------------------------------------------------------------- telemetry contract (telemetry.py docstring)
CONTRACT = {
    ("system", "run_start"): {"mode", "modules"},
    ("system", "health"): {"module", "ok"},
    ("system", "run_end"): {"reason"},
    ("scenario", "marker"): {"label"},
    ("camera", "cues"): {"available", "quality", "u_cam", "cues"},
    ("ecg", "signal"): {"available", "quality", "value"},
    ("steering", "signal"): {"available", "quality", "value"},
    ("voice", "stage"): {"stage"},
    ("gate", "decision"): {"medical", "capacity", "local_warning", "oem_request", "contact_eligible",
                           "ems_eligible", "status", "rationale"},
    ("can", "frame"): {"id", "dir", "accepted"},
    ("vehicle", "state"): {"speed_kmh", "hazards", "mrm"},
    ("alert", "sent"): {"event_id", "vehicle_ref", "label", "recipients"},
    ("alert", "ack"): {"event_id", "latency_ms"},
    ("alert", "failed"): {"error"},
    ("alert", "rejected"): {"reason"},
}
VOICE_STAGES = {"calibration_start", "prompt_start", "prompt_end", "listen_start", "result"}
MRM = {"none", "warning", "decelerating", "positioning", "stopped"}
SIMULATED_SOURCES = {"ecg", "steering", "can", "vehicle"}


def check_contract(events, scripted=True):
    assert events, "empty run file"
    assert events[0]["src"] == "system" and events[0]["kind"] == "run_start"
    assert events[-1]["src"] == "system" and events[-1]["kind"] == "run_end"
    seqs = [e["seq"] for e in events]
    assert seqs == list(range(1, len(events) + 1))
    assert len({e["run"] for e in events}) == 1
    for e in events:
        assert set(e) == {"v", "run", "seq", "t_ms", "wall", "src", "kind", "data"}
        assert e["v"] == 1 and e["src"] in SOURCES
        key = (e["src"], e["kind"])
        assert key in CONTRACT, key
        missing = CONTRACT[key] - set(e["data"])
        assert not missing, (key, missing)
        d = e["data"]
        if key == ("voice", "stage"):
            assert d["stage"] in VOICE_STAGES
            if "state" in d:
                assert d["state"] in ("responded", "no_response", "unknown")
        if key == ("vehicle", "state"):
            assert d["mrm"] in MRM
        if key == ("can", "frame"):
            assert d["dir"] in ("tx", "rx")
        if e["src"] in SIMULATED_SOURCES or (scripted and e["src"] in ("camera", "voice", "alert")):
            assert d.get("simulated") is True, e
        for bad in ("frame", "audio", "samples", "image"):
            assert bad not in d, e      # privacy: scalars only


# ---------------------------------------------------------------- helpers
def make_loop(tmp_path, camera, ecg, steering, voice_mode="no_response", notifier=None, markers=None,
              gate=None, run_id="t", config=None, vehicle=None):
    clock = SimClock()
    log = RunLog(run_id, str(tmp_path), clock=clock.seconds)
    notifier = notifier or RecordingNotifier()
    link = NotificationLink(notifier, lambda kind, **d: log.emit("alert", kind, **d))
    kw = {"gate": gate} if gate else {}
    loop = GateLoop(log, clock, camera, ecg, steering, voice=VoiceChannel(voice_mode, clock), can=CanLink(),
                    vehicle=vehicle or SimulatedVehicle(), notify=link, markers=markers or [],
                    config=config or LoopConfig(), scenario="test", **kw)
    return loop, log, notifier


def run_scenario(tmp_path, name, **kw):
    sc = scenarios.build(name)
    cam, ecg, steer = sc.sources()
    loop, log, notifier = make_loop(tmp_path, cam, ecg, steer, sc.voice, markers=list(sc.markers),
                                    run_id=name, **kw)
    loop.run(sc.duration_s)
    loop.close()
    return loop, read_run(log.path), notifier


def of(events, src, kind=None):
    return [e for e in events if e["src"] == src and (kind is None or e["kind"] == kind)]


def health(events, module, ok=None):
    return [e["data"] for e in of(events, "system", "health")
            if e["data"]["module"] == module and (ok is None or e["data"]["ok"] == ok)]


# ---------------------------------------------------------------- end-to-end scenarios
def test_unresponsive_driver_request_can_accepted_vehicle_stops_notify_once(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "unresponsive")
    check_contract(ev)
    gates = [e["data"] for e in of(ev, "gate")]
    assert any(d["oem_request"] for d in gates)
    req_t = next(e["t_ms"] for e in of(ev, "gate") if e["data"]["oem_request"])
    acc = [e for e in of(ev, "can") if e["data"]["dir"] == "rx" and e["data"]["request"] == "EVAL_MRM"]
    assert acc and all(e["data"]["accepted"] for e in acc) and acc[0]["t_ms"] == req_t
    mrm = [e["data"]["mrm"] for e in of(ev, "vehicle")]
    order = [m for i, m in enumerate(mrm) if i == 0 or mrm[i - 1] != m]
    assert order == ["none", "warning", "decelerating", "positioning", "decelerating", "stopped"]
    last = of(ev, "vehicle")[-1]["data"]
    assert last["speed_kmh"] == 0 and last["hazards"] is True
    assert len(notifier.calls) == 1                       # once per episode
    assert notifier.calls[0]["event_key"] == loop.episodes[0].id
    assert len(of(ev, "alert", "sent")) == 1 and len(of(ev, "alert", "ack")) == 1
    assert loop.prompts_started == 1
    # request only, never an actuator value: nothing in the gate/CAN data looks like one
    for e in of(ev, "gate") + of(ev, "can"):
        assert not {"brake", "torque", "steer_angle", "accel"} & set(e["data"])


def test_driver_answers_no_request(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "responsive")
    check_contract(ev)
    assert not any(e["data"]["oem_request"] for e in of(ev, "gate"))
    assert any(e["data"]["capacity"] == "responsive" for e in of(ev, "gate"))
    assert {e["data"]["mrm"] for e in of(ev, "vehicle")} == {"none"}
    assert notifier.calls == []
    res = [e["data"] for e in of(ev, "voice") if e["data"]["stage"] == "result"]
    assert [r["state"] for r in res] == ["responded"]


def test_camera_unavailable_is_uncertain_no_request_no_prompt(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "camera_unavailable")
    check_contract(ev)
    assert {e["data"]["capacity"] for e in of(ev, "gate")} == {"uncertain"}
    assert not any(e["data"]["oem_request"] for e in of(ev, "gate"))
    assert all(not e["data"]["available"] for e in of(ev, "camera"))
    assert loop.prompts_started == 0 and notifier.calls == []
    assert health(ev, "camera", ok=False)


def test_camera_raises_becomes_unavailable_health_event_loop_survives(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "camera_crash")
    check_contract(ev)
    assert loop.ticks == 250                              # every tick ran
    bad = health(ev, "camera", ok=False)
    assert any(h["detail"].startswith("raised:RuntimeError") for h in bad)
    after = [e["data"] for e in of(ev, "camera") if e["t_ms"] >= 9500]
    assert after and all(not d["available"] for d in after)
    assert not any(e["data"]["oem_request"] for e in of(ev, "gate"))


def test_stale_source_is_unavailable_never_normal(tmp_path):
    loop, ev, _ = run_scenario(tmp_path, "ecg_stale")
    check_contract(ev)
    assert any(h["detail"].startswith("stale:") for h in health(ev, "ecg", ok=False))
    late = [e["data"] for e in of(ev, "ecg") if e["t_ms"] >= 6500]
    assert late and all(not d["available"] for d in late)
    assert "normal" not in {e["data"]["medical"] for e in of(ev, "gate") if e["t_ms"] >= 6500}


def test_vision_guard_face_absent_without_prior_face_is_unavailable(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "no_face_start")
    check_contract(ev)
    assert all(not e["data"]["available"] for e in of(ev, "camera"))
    assert loop.prompts_started == 0 and notifier.calls == []


def test_gate_raises_fail_safe_and_can_falls_back_to_none(tmp_path):
    from src.triage_guard_cr01 import decide
    state = {"n": 0}

    def flaky_gate(obs):
        state["n"] += 1
        if 100 <= state["n"] < 120:
            raise ZeroDivisionError("boom")
        return decide(obs)

    sc = scenarios.build("unresponsive")
    loop, log, _ = make_loop(tmp_path, *sc.sources(), gate=flaky_gate)
    loop.run(20.0)
    loop.close()
    ev = read_run(log.path)
    check_contract(ev)
    assert loop.ticks == 200
    assert any("ZeroDivisionError" in h["detail"] for h in health(ev, "gate", ok=False))
    assert health(ev, "gate", ok=True)                    # recovered
    failed = [e["data"] for e in of(ev, "gate") if e["data"]["rationale"] == "processing_failure_fail_safe"]
    assert len(failed) == 20 and not any(d["oem_request"] for d in failed)
    # no frame while the gate is down: the gateway drops the last request (VERIFY) after 3 missed cycles
    rx = [e for e in of(ev, "can") if e["data"]["dir"] == "rx" and 9900 <= e["t_ms"] <= 11800]
    assert rx[0]["data"]["request"] == "VERIFY"                       # last frame before the failure
    first_none = next(e for e in rx if e["data"]["request"] == "NONE")
    assert first_none["t_ms"] == 10100                                  # 9.9 s fail + 3 missed cycles
    assert all(e["data"]["request"] == "NONE" for e in rx if 10100 <= e["t_ms"] < 11900)


def test_vehicle_module_raises_loop_survives(tmp_path):
    class Broken(SimulatedVehicle):
        def step(self, *a, **k):
            raise RuntimeError("vehicle bridge down")

    sc = scenarios.build("responsive")
    loop, log, _ = make_loop(tmp_path, *sc.sources(), vehicle=Broken())
    loop.run(5.0)
    loop.close()
    ev = read_run(log.path)
    check_contract(ev)
    assert loop.ticks == 50
    assert any(h["detail"].startswith("raised:RuntimeError") for h in health(ev, "vehicle", ok=False))


def test_dead_camera_thread_is_reported(tmp_path):
    class DeadCamera:
        simulated = True
        name = "camera"
        error = "SystemExit:Could not open camera or video source."
        finished = False

        def read(self, now):
            return None

        def alive(self):
            return False

    sc = scenarios.build("responsive")
    _, ecg, steer = sc.sources()
    loop, log, _ = make_loop(tmp_path, DeadCamera(), ecg, steer)
    loop.run(2.0)
    loop.close()
    ev = read_run(log.path)
    assert any(h["detail"].startswith("thread_dead:SystemExit") for h in health(ev, "camera", ok=False))


def test_voice_prompt_once_per_episode(tmp_path):
    # cues bad 5-9 s, clear 9-15 s (episode closes after 3 s), bad again 15-20 s: two episodes, two prompts.
    cam = ScriptedCameraSource([CamSeg(0.0), CamSeg(5.0, u_cam=0.95, cues=("HEAD_DROP", "EYE_CLOSURE")),
                                CamSeg(9.0), CamSeg(15.0, u_cam=0.95, cues=("HEAD_DROP", "EYE_CLOSURE"))])
    ecg = ScriptedSignalSource("ecg", "ecg", [Segment(0.0, 0.1, 0.9)])
    steer = ScriptedSignalSource("steering", "vehicle_steering", [Segment(0.0, 0.0, 0.9)])
    loop, log, _ = make_loop(tmp_path, cam, ecg, steer, voice_mode="responded")
    loop.run(25.0)
    loop.close()
    ev = read_run(log.path)
    check_contract(ev)
    assert [ep.number for ep in loop.episodes] == [1, 2]
    assert loop.prompts_started == 2
    assert len([e for e in of(ev, "voice") if e["data"]["stage"] == "calibration_start"]) == 2


def test_voice_unknown_never_counts_as_no_response(tmp_path):
    loop, ev, notifier = run_scenario(tmp_path, "voice_unknown")
    check_contract(ev)
    assert not any(e["data"]["oem_request"] for e in of(ev, "gate"))
    assert any(h["detail"].startswith("unknown:mic_stalled") for h in health(ev, "voice", ok=False))
    assert notifier.calls == []


def test_can_tamper_rejected_then_genuine_request_accepted(tmp_path):
    loop, ev, _ = run_scenario(tmp_path, "can_attack")
    check_contract(ev)
    rej = [e for e in of(ev, "can") if not e["data"]["accepted"]]
    assert rej and all(3000 <= e["t_ms"] < 4000 for e in rej)
    assert of(ev, "vehicle")[-1]["data"]["mrm"] == "stopped"


@pytest.mark.parametrize("name,label", [("seizure", "seizure_like"), ("cardiac", "cardiac_rhythm")])
def test_medical_label_reaches_gate_and_alert(tmp_path, name, label):
    loop, ev, notifier = run_scenario(tmp_path, name)
    check_contract(ev)
    req = [e["data"] for e in of(ev, "gate") if e["data"]["oem_request"]]
    assert req and req[0]["medical"] == label
    assert of(ev, "alert", "sent")[0]["data"]["label"] == label


# ---------------------------------------------------------------- units
def test_stable_face_guard_rebaselines_once_and_blocks_until_calibrated():
    from types import SimpleNamespace
    from src.triage_guard_cr01 import Signal
    calls = []
    g = StableFaceGuard(on_rebaseline=lambda: calls.append(1))
    med = SimpleNamespace(z_s=0.0, alarm_s=False, onset_ms=None, quality=0.9, at_ms=0, available=True)

    def out(u, cues=()):
        return SimpleNamespace(capacity_signal=Signal("camera", u, 1.0, 0), medical_observation=med,
                               active_cues=cues, sqi_reason="ok")
    # empty frame 0-3 s: FACE_ABSENT u_cam 0.85 is reported by vision (bug b) -> unavailable
    for t in range(0, 3000, 100):
        assert not g.apply(out(0.85, ("FACE_ABSENT",)), False, t).capacity.available
    # walks in at 3 s: unavailable until 2 s stable + 1.5 s re-baseline
    for t in range(3000, 6500, 100):
        r = g.apply(out(0.95, ("HEAD_DROP", "SLUMP")), True, t)
        assert not r.capacity.available and r.cues == ()
    assert calls == [1]
    r = g.apply(out(0.0), True, 6500)
    assert r.capacity.available and r.guard == "ok"
    # after a stable face, FACE_ABSENT is a valid reading
    assert g.apply(out(0.85, ("FACE_ABSENT",)), False, 9000).capacity.available
    assert calls == [1]


def test_medical_observation_adapter():
    from src.vision.camera_adapter import CameraMedicalObservation
    obs = CameraMedicalObservation("camera", 0.9, True, 4000, 7, 3.5, 0.8, 5000, True)
    s = medical_signal(obs, 100_000)
    assert (s.source_id, s.value, s.quality, s.at_ms, s.available, s.onset_ms) == \
        ("camera", 0.9, 0.8, 100_000, True, 99_000)
    off = medical_signal(CameraMedicalObservation("camera", 0.0, False, None, 0, 0.0, 0.0, 5000, False), 7)
    assert not off.available and off.onset_ms is None


def test_notification_link_reports_failure_and_deadline(tmp_path):
    from types import SimpleNamespace

    class Queued:
        simulated = False

        def __init__(self):
            self.store = self

        def notify(self, decision, position=None, at_ms=None, event_key=None):
            return "e1"

        def status(self, eid):
            return {"state": "queued", "last_error": "broker_unreachable: connection refused"}

        def get(self, eid):
            return SimpleNamespace(payload={"vehicle_ref": "v-1", "event_label": "unknown", "recipients": ["ems"]})

    got = []
    link = NotificationLink(Queued(), lambda kind, **d: got.append((kind, d)), ack_deadline_s=0.0)
    d = SimpleNamespace(contact_submission_eligible=True, ems_submission_eligible=True)
    assert link.notify_once("ep1", d, {"x": 1, "y": 2}) == "e1"
    assert link.notify_once("ep1", d, {"x": 1, "y": 2}) == "e1" and link.calls == 1
    link.poll()
    link.poll()
    kinds = [k for k, _ in got]
    assert kinds == ["failed", "failed"]          # transport error once, ack deadline once
    assert "broker_unreachable" in got[0][1]["error"] and "no_ack" in got[1][1]["error"]


def test_vehicle_driver_override_aborts_mrm():
    from types import SimpleNamespace
    v = SimulatedVehicle()
    v.step(0, "EVAL_MRM", None)
    assert v.mrm == "warning"
    v.step(100, "NONE", SimpleNamespace(capacity="responsive"))
    assert v.mrm == "none" and not v.hazards and v.detail == "driver_override"


def test_gate_keeps_10hz_and_stops_with_slow_carla(tmp_path):
    """The vehicle module's PC, 2026-12-08: CARLA calls took ~2 s and the gate fell to 0.5 Hz (no stop request)."""
    pytest.importorskip("can")
    from tests.test_team_modules import _FakeHero, _FakeWorld, _reader, _wait
    from experimental.integration import team_modules as T
    world, hero = _FakeWorld(), _FakeHero(light_delay_s=2.0, speed_ms=0.0)

    def slow_find():
        time.sleep(2.0)
        return world, hero
    reader = _reader(slow_find)
    vehicle = T.CarlaVehicle(reader=reader)
    # scripted time runs ~50x faster than wall time: let the 2 s connect finish first. The slow
    # light-state call (2 s) keeps running in the background during the whole run.
    assert _wait(lambda: reader.latest() is not None)
    sc = scenarios.build("unresponsive")
    cam, ecg, steer = sc.sources()
    loop, log, _ = make_loop(tmp_path, cam, ecg, steer, sc.voice, markers=list(sc.markers),
                             run_id="slow_carla", vehicle=vehicle)
    try:
        loop.run(sc.duration_s)
        loop.close()
    finally:
        reader.close()
    assert loop.max_tick_ms < 100, loop.max_tick_ms
    assert loop.ticks >= sc.duration_s * 10 - 1
    marks = loop.summary()["episodes"][0]["marks_ms"]
    assert "oem_request" in marks and "can_accepted" in marks and "stopped" in marks, marks
