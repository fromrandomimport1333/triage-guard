"""Synthetic TRIAGE-GUARD runs for the jury dashboard.

Every scenario is a short drive written as a telemetry run file (experimental/telemetry/telemetry.py
format). Nothing here touches a camera, microphone, CAN controller or broker: every event is
generated and carries data.simulated = true.

What is real and what is made up:
- Gate decisions are REAL: each evaluation builds a CR01Observation from one of the gate's own
  all_cases() observations (case ids N1, S1, S2, S3, C1, X4_NO_NETWORK) with the current synthetic
  signal values, calls src.triage_guard_cr01.decide on it, and logs the inputs next to the output
  (data.obs) so any decision can be re-checked.
- CAN verdicts are REAL: every frame (heartbeats, the request, the attacker's frames) is packed by
  src.can_demo.SecOCSender and checked by src.can_demo.SecOCGateway; the logged reason is the
  gateway's own.
- Sensor values, voice timing, vehicle motion and alert latencies are synthetic, with timings
  chosen to match the modules (voice: ~1 s calibration, 5 s chime+prompt, 5 s listen, one
  re-prompt, so no answer takes ~22 s; alert publish->ack 3-15 ms; CAN cycle 100 ms).
- data.attack on a CAN frame and "scenario marker" events are ground truth for the viewer.
  The gate never sees them.

Deterministic: the same name and seed give the same events (wall times are pinned to a fixed
synthetic start, 2026-11-01T09:00:00Z, plus t_ms).

Run:  python3 scenarios.py [--out DIR] [--seed 7] [all | name ...]
      default DIR: $TRIAGE_RUN_DIR/synthetic (so `server.py --live` never mistakes it for a live run)
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import hmac
import math
import os
import random
import sys
import tempfile
import uuid
from dataclasses import dataclass, replace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, os.path.join(ROOT, "experimental")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.can_demo import (ARBITRATION_ID, CYCLE_MS, E2E_DATA_ID, REQUEST,  # noqa: E402
                          Assessment, SecOCGateway, SecOCSender, crc8)
from src.triage_guard_cr01 import (MEDICAL_SCORE_CUTOFF, DriverResponse, Signal,  # noqa: E402
                                   all_cases, decide)
from telemetry import telemetry  # noqa: E402

DEFAULT_SEED = 7
WALL_BASE = _dt.datetime(2026, 11, 1, 9, 0, 0, tzinfo=_dt.timezone.utc)
CASES = {o.case_id: o for o in all_cases()}
CAN_ID = f"0x{ARBITRATION_ID:03X}"
GATE_PERIOD_MS = 500
SENSOR_PERIOD_MS = 500
VEHICLE_PERIOD_MS = 250
CRUISE_KMH = 80.0
MODULES = ["camera", "ecg", "steering", "voice", "gate", "can", "vehicle", "alert"]

REASON_FOR_CAN = {
    "corroborated_incapacity_oem_evaluation_eligible": "corroborated_incapacity",
    "missing_approved_capability_or_outside_odd": "capability_missing",
    "controller_unhealthy_no_new_maneuver_request": "controller_unhealthy",
    "incapacity_not_independently_corrobated": "incapacity_uncorroborated",
    "driver_responsive": "none",
}


@dataclass(frozen=True)
class Spec:
    name: str
    title: str
    description: str
    template: str                       # all_cases() id the observations are built from
    duration_ms: int
    onset_ms: int | None = None
    event: str | None = None            # "seizure" | "cardiac" | "false_alarm"
    voice: str | None = None            # "no_response" | "responded"
    camera_covered: tuple[int, int] | None = None
    network_down: tuple[int, int] | None = None
    network_template: str | None = None  # case used while the link is down
    attacks: tuple = ()                 # (t_ms, kind) absolute, or ("after_request", dt_ms, kind)


SCENARIOS: dict[str, Spec] = {s.name: s for s in [
    Spec("normal_drive", "Normal drive", "Healthy driver, every sensor online, no request.",
         "N1", 30_000),
    Spec("seizure_unresponsive", "Seizure, driver unresponsive",
         "Seizure-like motion on camera, no answer to two voice prompts, steering confirms: "
         "safe-stop request accepted over CAN, vehicle stops, alert acknowledged.",
         "S1", 52_000, onset_ms=8_000, event="seizure", voice="no_response"),
    Spec("cardiac_unresponsive", "Cardiac rhythm, driver unresponsive",
         "Replayed ECG shows a VT-like rhythm, the driver slumps and does not answer: safe stop and alert.",
         "C1", 52_000, onset_ms=8_000, event="cardiac", voice="no_response"),
    Spec("driver_answers", "Driver answers",
         "Camera sees seizure-like motion, the driver answers the first prompt: no stop, no alert.",
         "S3", 30_000, onset_ms=8_000, event="false_alarm", voice="responded"),
    Spec("can_attack", "CAN attack",
         "An attacker on the bus sends tampered, replayed, wrong-key and delayed frames; the gateway "
         "rejects every one, accepts the real safe-stop request, and the vehicle only obeys that.",
         "S2", 56_000, onset_ms=10_000, event="seizure", voice="no_response",
         attacks=((4_050, "tampered_request"), (5_050, "wrong_key"), (6_050, "bit_error"),
                  (7_050, "replayed_frame"),
                  ("after_request", 550, "replayed_request"), ("after_request", 1_050, "forged_cancel"),
                  ("after_request", 3_050, "delayed_frame"))),
    Spec("network_cut", "Network cut",
         "The cellular link is down when the alert is due: it fails and retries, the safe stop goes on, "
         "and the alert is delivered and acknowledged once the link returns.",
         "C1", 52_000, onset_ms=8_000, event="cardiac", voice="no_response",
         network_down=(4_000, 40_000), network_template="X4_NO_NETWORK"),
    Spec("camera_covered", "Camera covered",
         "The camera is covered for 16 s: it is reported unavailable, the gate stays uncertain and "
         "requests nothing.", "N1", 30_000, camera_covered=(8_000, 24_000)),
]}


# --------------------------------------------------------------------------- gate bridge
def observation_from(obs: dict):
    """Rebuild the exact CR01Observation the generator passed to decide() (logged as data.obs)."""
    base = CASES[obs["template"]]
    t = obs["t"]
    cam, ecg, st = obs["camera"], obs["ecg"], obs["steering"]
    return replace(
        base, case_id=f'{obs["template"]}@{t}', time_ms=t,
        camera_motor_score=Signal("camera", cam["value"], cam["quality"], t, cam["available"], cam["onset_ms"]),
        ecg_rhythm_score=Signal("ecg", ecg["value"], ecg["quality"], t, ecg["available"], ecg["onset_ms"]),
        capacity_evidence=Signal("vehicle_steering", st["value"], st["quality"], t),
        corroboration=Signal("vehicle_steering", st["value"], st["quality"], t),
        hmi=DriverResponse(obs["hmi"], "hmi_voice", t),
        network_available=obs["network"],
    )


def decision_fields(d) -> dict:
    return {"medical": d.medical, "capacity": d.capacity, "local_warning": d.local_warning,
            "oem_request": d.oem_evaluation_request, "contact_eligible": d.contact_submission_eligible,
            "ems_eligible": d.ems_submission_eligible, "status": d.notification_status,
            "rationale": d.rationale}


# --------------------------------------------------------------------------- helpers
def _ramp(t: int, t0: int, dur: int, a: float, b: float) -> float:
    if t <= t0:
        return a
    if t >= t0 + dur:
        return b
    return a + (b - a) * (t - t0) / dur


def _clip(x: float) -> float:
    return round(min(1.0, max(0.0, x)), 3)


class _Run:
    def __init__(self, spec: Spec, seed: int):
        self.spec, self.seed = spec, seed
        self.rng = random.Random(f"{spec.name}:{seed}")
        self.events: list[tuple[int, int, str, str, dict]] = []

    def add(self, t: int, src: str, kind: str, **data):
        data["simulated"] = True
        self.events.append((int(t), len(self.events), src, kind, data))

    def noise(self, sd: float) -> float:
        return self.rng.gauss(0.0, sd)


def _signals(spec: Spec, run: _Run, t: int) -> dict:
    """Synthetic camera / ECG / steering values at time t (values are the gate's input scores)."""
    on = spec.onset_ms
    ev = spec.event
    cam_u, cues = 0.10, []
    ecg_v, ecg_label = 0.10, "normal rhythm"
    steer = 0.10
    if ev == "seizure" and on is not None:
        cam_u = _ramp(t, on + 300, 1_200, 0.10, 0.92)
        steer = _ramp(t, on + 1_500, 2_000, 0.10, 0.92)
        if t >= on + 800:
            cues.append("eyes_closed")
        if t >= on + 1_500:
            cues.append("head_drop")
        if t >= on + 4_000:
            cues.append("slump")
    elif ev == "cardiac" and on is not None:
        ecg_v = _ramp(t, on, 1_500, 0.10, 0.95)
        if ecg_v >= MEDICAL_SCORE_CUTOFF:
            ecg_label = "VT-like rhythm"
        cam_u = 0.10 + (0.12 if on + 3_000 <= t < on + 4_500 else 0.0)   # brief jerks at collapse, below cutoff
        steer = _ramp(t, on + 4_000, 2_000, 0.10, 0.91)
        if t >= on + 3_000:
            cues.append("eyes_closed")
        if t >= on + 3_500:
            cues.append("head_drop")
        if t >= on + 4_000:
            cues.append("slump")
    elif ev == "false_alarm" and on is not None:
        cam_u = _ramp(t, on, 600, 0.10, 0.91) if t < on + 5_000 else _ramp(t, on + 5_000, 1_500, 0.91, 0.15)
        steer = 0.12
    cam_q = 0.92 + run.noise(0.012)
    covered = spec.camera_covered and spec.camera_covered[0] <= t < spec.camera_covered[1]
    cam_u = _clip(cam_u + run.noise(0.015))
    cam = {"available": not covered, "quality": 0.0 if covered else _clip(cam_q),
           "u_cam": 0.0 if covered else cam_u}
    if not covered and cam_u >= MEDICAL_SCORE_CUTOFF:
        cues.insert(0, "seizure_like_motion")
    cam["cues"] = [] if covered else cues
    cam["motor_z"] = 0.0 if covered else round(cam["u_cam"] * 6.2, 2)
    cam["alarm"] = bool(not covered and cam["u_cam"] >= MEDICAL_SCORE_CUTOFF)
    if covered:
        cam["reason"] = "no image: lens covered"
    return {
        "camera": cam,
        "ecg": {"available": True, "quality": _clip(0.90 + run.noise(0.01)),
                "value": _clip(ecg_v + run.noise(0.015)), "label": ecg_label, "source": "replayed record"},
        "steering": {"available": True, "quality": _clip(0.90 + run.noise(0.01)),
                     "value": _clip(steer + run.noise(0.012))},
    }


# --------------------------------------------------------------------------- CAN attacker
class _Attacker:
    """Has bus access, no key. Captures frames and re-sends or edits them."""

    def __init__(self):
        self.captured: list[tuple[int, bytes]] = []   # (t, frame)
        self.request_frame: bytes | None = None

    def capture(self, t: int, frame: bytes, request: str):
        self.captured.append((t, frame))
        if request == "EVAL_MRM" and self.request_frame is None:
            self.request_frame = frame

    def frame_at_or_before(self, t: int) -> bytes:
        best = self.captured[0][1]
        for ct, f in self.captured:
            if ct <= t:
                best = f
        return best

    def forge(self, kind: str, t: int, sender: SecOCSender) -> bytes:
        last = self.captured[-1][1]
        if kind in ("tampered_request", "forged_cancel"):
            # Edit the last captured frame: request bits, next alive counter, guessed freshness, fixed CRC.
            f = bytearray(last)
            req = REQUEST["EVAL_MRM"] if kind == "tampered_request" else REQUEST["NONE"]
            f[2] = (f[2] & 0x3F) | (req << 6)
            f[1] = ((((f[1] >> 4) + 1) & 0xF) << 4) | (f[1] & 0xF)
            f[7] = (sender.freshness + 1) & 0xFF
            f[0] = crc8(bytes(f[1:7]) + bytes([E2E_DATA_ID]))
            return bytes(f)
        if kind == "wrong_key":
            rogue = SecOCSender(b"attacker-key-not-provisioned")
            rogue.freshness, rogue.alive = sender.freshness, sender.alive
            return rogue.pack(Assessment(request="EVAL_MRM", capacity="corroborated_unresponsive",
                                         reason="corroborated_incapacity", event_id=7))
        if kind == "bit_error":
            f = bytearray(last)
            f[4] ^= 0x01
            return bytes(f)
        if kind == "replayed_frame":
            return self.frame_at_or_before(t - 1_000)
        if kind == "replayed_request":
            return self.request_frame or last
        if kind == "delayed_frame":
            return self.frame_at_or_before(t - 3_000)
        raise ValueError(kind)


def _claimed_request(frame: bytes) -> str:
    return {v: k for k, v in REQUEST.items()}.get(frame[2] >> 6, "?")


# --------------------------------------------------------------------------- vehicle
class _Vehicle:
    def __init__(self, start_x: float):
        self.mrm = "none"
        self.v = CRUISE_KMH / 3.6
        self.x, self.y = start_x, 0.0
        self.hazards = False
        self.phase_t = 0
        self.mrm_due: int | None = None

    def step(self, t: int, dt_s: float):
        if self.mrm == "none" and self.mrm_due is not None and t >= self.mrm_due:
            self.mrm, self.phase_t, self.hazards = "warning", t, True
        if self.mrm == "warning" and t - self.phase_t >= 2_000:
            self.mrm, self.phase_t = "decelerating", t
        if self.mrm == "decelerating":
            self.v = max(30 / 3.6, self.v - 2.5 * dt_s)
            if self.v <= 30 / 3.6 + 1e-6:
                self.mrm, self.phase_t = "positioning", t
        elif self.mrm == "positioning":
            self.v = max(0.0, self.v - 1.25 * dt_s)
            self.y = min(3.5, self.y + 3.5 * dt_s / 5.0)
            if self.v <= 0.0:
                self.mrm, self.phase_t, self.v = "stopped", t, 0.0
        self.x += self.v * dt_s


# --------------------------------------------------------------------------- main generator
def build_events(name: str, seed: int = DEFAULT_SEED) -> list[tuple[int, str, str, dict]]:
    """Return the scenario as (t_ms, src, kind, data), sorted by time."""
    spec = SCENARIOS[name]
    run = _Run(spec, seed)
    rng = run.rng
    run.add(0, "system", "run_start", mode="synthetic", scenario=name, title=spec.title,
            description=spec.description, modules=MODULES, seed=seed, gate_template=spec.template)
    for m in MODULES:
        run.add(0, "system", "health", module=m, ok=True, detail="simulated")
    if spec.onset_ms is not None:
        label = {"seizure": "simulated seizure begins", "cardiac": "simulated VT-like rhythm begins",
                 "false_alarm": "driver shakes head (not a medical event)"}[spec.event]
        run.add(spec.onset_ms, "scenario", "marker", label=label, onset=spec.event != "false_alarm")
    if spec.camera_covered:
        a, b = spec.camera_covered
        run.add(a, "scenario", "marker", label="driver covers the camera")
        run.add(a, "system", "health", module="camera", ok=False, detail="no image: lens covered")
        run.add(b, "scenario", "marker", label="camera uncovered")
        run.add(b, "system", "health", module="camera", ok=True, detail="image back")
    if spec.network_down:
        a, b = spec.network_down
        run.add(a, "scenario", "marker", label="cellular link cut")
        run.add(a, "system", "health", module="alert_link", ok=False, detail="cellular link down: broker unreachable")
        run.add(b, "scenario", "marker", label="cellular link restored")
        run.add(b, "system", "health", module="alert_link", ok=True, detail="cellular link up")
    if spec.attacks:
        run.add(spec.attacks[0][0] - 50, "scenario", "marker", label="attacker device on the CAN bus")

    key = hashlib.sha256(f"demo-secoc-key-{seed}".encode()).digest()[:16]
    sender, gateway, attacker = SecOCSender(key), SecOCGateway(key), _Attacker()
    vehicle = _Vehicle(start_x=round(120.0 + rng.uniform(0, 40), 1))
    pseudo_key = hashlib.sha256(f"demo-pseudonym-key-{seed}".encode()).digest()
    kid = hashlib.sha256(f"demo-signing-key-{seed}".encode()).hexdigest()[:8]
    event_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    vehicle_ref = "v-" + hmac.new(pseudo_key, f"triage-guard/vehicle-ref/{event_id}".encode(),
                                  hashlib.sha256).hexdigest()[:16]

    onsets = {"camera": None, "ecg": None}
    last_decision = None
    gate_state = None
    voice_started = False
    voice_plan: list[tuple[int, dict]] = []
    hmi_state = "unknown"
    request_t = None
    alert = {"pending": False, "done": False, "attempt": 0, "next_try": None, "label": None, "recips": []}
    attacks = []
    for a in spec.attacks:
        attacks.append(a if a[0] != "after_request" else a)

    def link_up(t: int) -> bool:
        return not (spec.network_down and spec.network_down[0] <= t < spec.network_down[1])

    for t in range(0, spec.duration_ms + 1, CYCLE_MS):
        sig = _signals(spec, run, t)
        for k, src_name in (("camera", "camera"), ("ecg", "ecg")):
            val = sig[k]["u_cam"] if k == "camera" else sig[k]["value"]
            if onsets[k] is None and sig[k]["available"] and val >= MEDICAL_SCORE_CUTOFF:
                onsets[k] = t
        if t % SENSOR_PERIOD_MS == 0:
            run.add(t, "camera", "cues", **sig["camera"])
            run.add(t, "ecg", "signal", **sig["ecg"])
            run.add(t, "steering", "signal", **sig["steering"])

        # voice HMI stages scheduled earlier
        while voice_plan and voice_plan[0][0] <= t:
            vt, vd = voice_plan.pop(0)
            run.add(vt, "voice", "stage", **vd)
            if vd["stage"] == "result":
                hmi_state = vd["state"]

        # gate
        if t % GATE_PERIOD_MS == 0:
            up = link_up(t)
            template = spec.network_template if (spec.network_template and not up) else spec.template
            obs = {"template": template, "t": t, "hmi": hmi_state, "network": up,
                   "camera": {"value": sig["camera"]["u_cam"], "quality": sig["camera"]["quality"],
                              "available": sig["camera"]["available"], "onset_ms": onsets["camera"]},
                   "ecg": {"value": sig["ecg"]["value"], "quality": sig["ecg"]["quality"],
                           "available": True, "onset_ms": onsets["ecg"]},
                   "steering": {"value": sig["steering"]["value"], "quality": sig["steering"]["quality"]}}
            d = decision_fields(decide(observation_from(obs)))
            key_fields = tuple(sorted(d.items()))
            if key_fields != last_decision:
                last_decision = key_fields
                run.add(t, "gate", "decision", **d, case_ref=template, obs=obs)
            gate_state = d
            if d["local_warning"] and not voice_started and spec.voice:
                voice_started = True
                voice_plan = _voice_plan(t, spec.voice, rng)
            if d["oem_request"] and request_t is None:
                request_t = t
                attacks = [(request_t + a[1], a[2]) if a[0] == "after_request" else a for a in attacks]
            if d["capacity"] == "corroborated_unresponsive" and not alert["pending"] and not alert["done"]:
                alert.update(pending=True, next_try=t + 25, label=d["medical"])
            if alert["pending"]:
                alert["recips"] = [r for r, ok in (("trusted_contact", d["contact_eligible"]),
                                                   ("ems", d["ems_eligible"])) if ok] or alert["recips"]

        # emergency alert: send, or fail and retry with backoff while the link is down
        if alert["pending"] and alert["next_try"] is not None and t + CYCLE_MS > alert["next_try"]:
            at = alert["next_try"]
            alert["attempt"] += 1
            recips = alert["recips"] or ["trusted_contact", "ems"]
            if link_up(at):
                run.add(at, "alert", "sent", event_id=event_id, vehicle_ref=vehicle_ref, label=alert["label"],
                        recipients=recips, attempt=alert["attempt"], sig_alg="Ed25519", kid=kid,
                        capacity="corroborated_unresponsive",
                        position={"x": round(vehicle.x, 1), "y": round(vehicle.y, 1)}, transport="MQTT/mTLS")
                lat = round(rng.uniform(3.0, 15.0), 2)
                run.add(at + math.ceil(lat), "alert", "ack", event_id=event_id, latency_ms=lat,
                        by="mock-dashboard", sig_verified=True)
                alert.update(pending=False, done=True, next_try=None)
            else:
                delay = min(8_000, 1_000 * 2 ** (alert["attempt"] - 1))
                run.add(at, "alert", "failed", event_id=event_id, attempt=alert["attempt"],
                        error="broker unreachable: cellular link down", next_retry_ms=delay)
                alert["next_try"] = at + delay
                if spec.network_down and at + delay > spec.network_down[1]:
                    alert["next_try"] = spec.network_down[1] + 600   # reconnect flushes the queue
        # CAN: one supervisor frame per 100 ms cycle, checked by the OEM gateway
        g = gate_state or {"oem_request": False, "capacity": "uncertain", "medical": "unknown",
                           "rationale": "driver_responsive"}
        a = Assessment(request="EVAL_MRM" if g["oem_request"] else "NONE", capacity=g["capacity"],
                       etiology=g["medical"], confidence_tier=1 if g["oem_request"] else 0,
                       evidence_age_100ms=4, reason=REASON_FOR_CAN.get(g["rationale"], "none"), event_id=7)
        frame = sender.pack(a)
        ok, why, decoded = gateway.receive(frame)
        attacker.capture(t, frame, a.request)
        run.add(t, "can", "frame", id=CAN_ID, dir="rx", accepted=ok, reason=why,
                request=decoded["request"] if decoded else a.request, freshness=sender.freshness,
                gateway_state=gateway.state_request)
        if ok and decoded["request"] == "EVAL_MRM" and vehicle.mrm_due is None:
            vehicle.mrm_due = t + 200
        # attacker frames land between two legitimate cycles
        for at_t, kind in [x for x in attacks if isinstance(x[0], int) and t <= x[0] < t + CYCLE_MS]:
            f = attacker.forge(kind, at_t, sender)
            okA, whyA, decA = gateway.receive(f)
            run.add(at_t, "can", "frame", id=CAN_ID, dir="rx", accepted=okA, reason=whyA,
                    request=decA["request"] if decA else _claimed_request(f), attack=kind,
                    gateway_state=gateway.state_request)
            if okA and decA["request"] == "EVAL_MRM" and vehicle.mrm_due is None:
                vehicle.mrm_due = at_t + 200
        # vehicle (CARLA stand-in): 100 ms physics, state every 250 ms
        prev = vehicle.mrm
        vehicle.step(t, CYCLE_MS / 1000)
        if t % VEHICLE_PERIOD_MS < CYCLE_MS or vehicle.mrm != prev:
            run.add(t, "vehicle", "state", speed_kmh=round(vehicle.v * 3.6, 1), hazards=vehicle.hazards,
                    mrm=vehicle.mrm, position={"x": round(vehicle.x, 1), "y": round(vehicle.y, 2)})

    for vt, vd in voice_plan:   # anything scheduled past the end
        if vt <= spec.duration_ms:
            run.add(vt, "voice", "stage", **vd)
    run.add(spec.duration_ms, "system", "run_end", reason="scenario complete")
    run.events.sort(key=lambda e: (e[0], e[1]))
    return [(t, src, kind, data) for t, _, src, kind, data in run.events]


def _voice_plan(t: int, outcome: str, rng: random.Random) -> list[tuple[int, dict]]:
    """Voice HMI cycle: calibration ~1 s, chime+prompt 5 s, listen 5 s, one re-prompt (~22 s with no answer)."""
    p = [(t + 100, {"stage": "calibration_start"}),
         (t + 1_100, {"stage": "prompt_start", "attempt": 1}),
         (t + 6_100, {"stage": "prompt_end", "attempt": 1}),
         (t + 6_200, {"stage": "listen_start", "attempt": 1})]
    if outcome == "responded":
        p.append((t + 6_200 + 2_400 + rng.randint(0, 200),
                  {"stage": "result", "attempt": 1, "state": "responded", "reason": "speech detected in listen window"}))
        return p
    p += [(t + 11_200, {"stage": "prompt_start", "attempt": 2}),
          (t + 16_200, {"stage": "prompt_end", "attempt": 2}),
          (t + 16_300, {"stage": "listen_start", "attempt": 2}),
          (t + 21_300, {"stage": "result", "attempt": 2, "state": "no_response",
                        "reason": "no speech after 2 prompts"})]
    return p


# --------------------------------------------------------------------------- files
def write_run(name: str, directory: str, seed: int = DEFAULT_SEED) -> str:
    """Write the scenario as a telemetry run file through telemetry.RunLog; return its path."""
    run_id = f"synthetic-{name}-s{seed}"
    path = os.path.join(directory, f"{run_id}.jsonl")
    if os.path.exists(path):
        os.remove(path)          # RunLog appends; a rerun must replace the file
    log = telemetry.RunLog(run_id=run_id, directory=directory)
    now_t = [0]
    original = telemetry._wall
    telemetry._wall = lambda: (WALL_BASE + _dt.timedelta(milliseconds=now_t[0])).isoformat(timespec="milliseconds")
    try:
        for t, src, kind, data in build_events(name, seed):
            now_t[0] = t
            log.emit(src, kind, t_ms=t, **data)
    finally:
        telemetry._wall = original
    return path


def load_events(name: str, seed: int = DEFAULT_SEED) -> list[dict]:
    """Scenario as telemetry event dicts (written to a temporary run file and read back)."""
    with tempfile.TemporaryDirectory(prefix="tg-jury-") as d:
        return telemetry.read_run(write_run(name, d, seed))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*", default=["all"], help="scenario names or 'all'")
    ap.add_argument("--out", default=os.path.join(telemetry.run_dir(), "synthetic"))
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    a = ap.parse_args(argv)
    if a.list:
        for s in SCENARIOS.values():
            print(f"{s.name:22s} {s.description}")
        return 0
    names = list(SCENARIOS) if a.names == ["all"] else a.names
    for n in names:
        if n not in SCENARIOS:
            ap.error(f"unknown scenario {n!r}; choose from {', '.join(SCENARIOS)}")
    for n in names:
        print(write_run(n, a.out, a.seed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
