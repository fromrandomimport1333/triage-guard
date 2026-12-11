"""TRIAGE-GUARD integration runner.

  # scripted end-to-end run, no hardware (simulated time, a few seconds of wall time)
  python -m experimental.integration.run --scenario unresponsive
  # same in real time, with the real notification path (broker + dashboard must run)
  python -m experimental.integration.run --scenario unresponsive --notify
  # vision on a video file (paced to real time), scripted voice answer
  python -m experimental.integration.run --video clip.mp4 --voice scripted:no_response --steering mirror-camera
  # live: webcam + microphone (opens real devices)
  python -m experimental.integration.run --webcam --voice mic --duration 120
  # full team demo on the CARLA PC: drive.py running, same can_key.hex, same machine
  python -m experimental.integration.run --webcam --voice mic --can vehicle --vehicle carla \
      --steering carla --ecg detector:normal --notify --duration 300

CAN: --can vehicle-local (default) runs the secured CAN link against its VehicleNode in-process for
the simulated car; --can vehicle uses the real bus (TRIAGE_CAN_IFACE / TRIAGE_CAN_KEY or can_key.hex);
--can demo is the older src/can_demo.py SecOC frame.

Prints the telemetry file path and a summary. Exit code 0 unless the runner itself fails.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from experimental.integration import scenarios                       # noqa: E402
from experimental.integration.gate_loop import GateLoop, LoopConfig   # noqa: E402
from experimental.integration.notify_link import NotificationLink, RecordingNotifier  # noqa: E402
from experimental.integration.stubs import (                         # noqa: E402
    CanLink, EcgReplaySource, MirrorCameraSteering, RealClock, SimClock, SimulatedVehicle,
    constant_source)
from experimental.integration.voice import VoiceChannel              # noqa: E402
from experimental.telemetry.telemetry import RunLog, read_run         # noqa: E402


def parse(argv=None):
    ap = argparse.ArgumentParser(description="TRIAGE-GUARD gate loop (integration)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--scenario", choices=scenarios.NAMES, help="scripted end-to-end run, no hardware")
    src.add_argument("--video", help="video file for the vision module")
    src.add_argument("--webcam", action="store_true", help="live webcam (index --camera)")
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--preview", action="store_true", help="show the vision preview window")
    ap.add_argument("--loop-video", action="store_true")
    ap.add_argument("--voice", default=None,
                    help="scripted:<responded|no_response|unknown> or mic (default: scenario's, else scripted:no_response)")
    ap.add_argument("--lang", default="en", choices=["en", "fr", "fr+en"])
    ap.add_argument("--mic-device", default=None,
                    help="--voice mic: ALSA device for arecord, or a sounddevice index / name part (Windows)")
    ap.add_argument("--mic-backend", default=None, choices=["auto", "arecord", "sounddevice"],
                    help="microphone backend (default: $TRIAGE_MIC_BACKEND, else arecord if installed)")
    ap.add_argument("--ecg", default=None,
                    help="detector:<rhythm> (the ECG module's detector on a replayed rhythm: normal, sinus_tachy, brady, vt, "
                         "vf, asystole), detector-hw:<port> (ESP32 + AD8232), or a CSV rhythm-score trace "
                         "t_s,value,quality[,available] (default: scripted normal)")
    ap.add_argument("--steering", default="hands-on", choices=["hands-on", "hands-off", "mirror-camera", "carla"],
                    help="carla = the real CARLA steering through the ECG module's SteeringEvidence; the others are "
                         "SIMULATED (scenarios script their own unless carla)")
    ap.add_argument("--can", default="vehicle-local", choices=["vehicle-local", "vehicle", "demo"],
                    help="CAN link (see the module docstring)")
    ap.add_argument("--vehicle", default="sim", choices=["sim", "carla"],
                    help="sim = simulated minimum-risk manoeuvre; carla = read the real CARLA hero car")
    ap.add_argument("--carla-host", default="localhost")
    ap.add_argument("--carla-port", type=int, default=2000)
    ap.add_argument("--notify", action="store_true",
                    help="real notification path (MQTT/mTLS broker + dashboard must be running)")
    ap.add_argument("--duration", type=float, default=None, help="seconds (default: scenario length, else 60)")
    ap.add_argument("--realtime", action="store_true", help="scenario in real time (forced by --notify)")
    ap.add_argument("--run-dir", default=None, help="telemetry dir (default $TRIAGE_RUN_DIR or ~/.triage-guard/runs)")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--summary-out", default=None,
                    help="also write the JSON summary here (the vision runner prints debug lines on stdout)")
    return ap.parse_args(argv)


def make_ecg(spec: str, clock):
    if spec.startswith("detector:"):
        from experimental.integration.team_modules import EcgDetectorSource
        return EcgDetectorSource(clock, rhythm=spec.split(":", 1)[1] or "normal")
    if spec.startswith("detector-hw:"):
        from experimental.integration.team_modules import EcgDetectorSource
        return EcgDetectorSource.hardware(clock, spec.split(":", 1)[1])
    return EcgReplaySource(spec)


def make_can(kind: str, vehicle):
    if kind == "demo":
        return CanLink()
    from experimental.integration import team_modules
    if kind == "vehicle":
        return team_modules.VehicleCanLink()
    return team_modules.local_can_pair(vehicle)


def run_title(a, sc) -> str:
    what = sc.name.replace("_", " ").capitalize() if sc else ("Video " + os.path.basename(a.video) if a.video else "Webcam")
    parts = [what]
    if a.can == "vehicle":
        parts.append("real CAN")
    if a.vehicle == "carla":
        parts.append("CARLA")
    return " · ".join(parts)


def build_loop(a):
    sc = scenarios.build(a.scenario) if a.scenario else None
    realtime = (not sc) or a.realtime or a.notify
    clock = RealClock() if realtime else SimClock()
    log = RunLog(a.run_id, a.run_dir, clock=clock.seconds)
    voice_arg = a.voice or (f"scripted:{sc.voice}" if sc else "scripted:no_response")
    vmode = "mic" if voice_arg == "mic" else voice_arg.split(":", 1)[1]
    voice = VoiceChannel(vmode, clock, lang=a.lang, device=a.mic_device, mic_backend=a.mic_backend)

    markers = []
    if sc:
        camera, ecg, steering = sc.sources(clock)
        markers = list(sc.markers)
        mode = "synthetic"
    else:
        from experimental.integration.camera import VisionCameraSource
        camera = VisionCameraSource(clock, video=a.video, camera_index=a.camera,
                                    preview=a.preview, loop_video=a.loop_video).start()
        ecg = constant_source("ecg", "ecg", 0.10, 0.90)
        if a.steering == "carla":
            steering = None                      # set below
        elif a.steering == "mirror-camera":
            steering = MirrorCameraSteering(
                lambda: (camera.read(0).capacity if camera.read(0) else None))
        else:
            steering = constant_source("steering", "vehicle_steering",
                                       0.9 if a.steering == "hands-off" else 0.0, 0.9)
        mode = "replay" if a.video else "live"
    if a.ecg:
        close = getattr(ecg, "close", None)
        if close:
            close()
        ecg = make_ecg(a.ecg, clock)
    carla_reader = None
    if a.steering == "carla" or a.vehicle == "carla":
        # one background reader for the hero car, shared: the gate tick never waits on CARLA
        from experimental.integration.team_modules import CarlaHeroReader
        carla_reader = CarlaHeroReader(a.carla_host, a.carla_port)
    if a.steering == "carla":
        from experimental.integration.team_modules import CarlaSteeringSource
        steering = CarlaSteeringSource(a.carla_host, a.carla_port, reader=carla_reader)
    vehicle = SimulatedVehicle()
    can = make_can(a.can, vehicle)
    if a.vehicle == "carla":
        from experimental.integration.team_modules import CarlaVehicle
        vehicle = CarlaVehicle(a.carla_host, a.carla_port, link=can if a.can != "demo" else None,
                               reader=carla_reader)

    emit_alert = lambda kind, **d: log.emit("alert", kind, **d)  # noqa: E731
    notify = NotificationLink.from_env(emit_alert) if a.notify else NotificationLink(RecordingNotifier(), emit_alert)
    loop = GateLoop(log, clock, camera, ecg, steering, voice=voice, can=can, vehicle=vehicle,
                    notify=notify, config=LoopConfig(), markers=markers, mode=mode,
                    scenario=a.scenario or (os.path.basename(a.video) if a.video else "webcam"),
                    title=run_title(a, sc))
    if carla_reader is not None:
        loop.extra_close.append(carla_reader.close)
    duration = a.duration or (sc.duration_s if sc else 60.0)
    return loop, log, duration


def main(argv=None) -> int:
    a = parse(argv)
    loop, log, duration = build_loop(a)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    print(f"[integration] run {log.run_id} -> {log.path}", file=sys.stderr)
    reason = "duration_elapsed"
    try:
        loop.run(duration, stop=stop)
        if stop.is_set():
            reason = "stopped_by_user"
    finally:
        summary = loop.close(reason)
    events = read_run(log.path)
    per_src = Counter(e["src"] for e in events)
    per_kind = Counter(f'{e["src"]}/{e["kind"]}' for e in events)
    text = json.dumps({"telemetry": log.path, "events": len(events), "per_source": dict(per_src),
                       "per_kind": dict(per_kind), "summary": summary}, indent=2)
    print(text)
    if a.summary_out:
        with open(a.summary_out, "w") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
