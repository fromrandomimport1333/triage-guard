"""TRIAGE-GUARD gate loop: every module -> CR01Observation -> decide() -> warning / CAN / vehicle / alert.

One fixed-rate loop (10 Hz). Each tick:
  1. read the latest output of every source (camera, ECG, steering) through the watchdog;
  2. open an *episode* when capacity cues look bad (valid camera u_cam >= 0.80) or a medical
     expert alarms; start ONE voice prompt per episode (non-blocking, polled every tick);
  3. build a CR01Observation and call the gate (``src/triage_guard_cr01.decide``, unchanged);
  4. send the EmergencyAssessment frame over the CAN link; the gateway's accepted request drives
     the (simulated) vehicle minimum-risk manoeuvre;
  5. notify contacts/EMS once per episode when the gate says they are eligible;
  6. write every stage to the run telemetry file (experimental/telemetry).

Watchdog (processing failure, brief gap G4): a source that raises, stops updating (older than
``stale_ms``) or whose thread died is UNAVAILABLE (never "normal") and a system/health event is
written on every change. A failing gate sends no CAN frame that cycle, so the gateway falls back
to NONE after 3 missed cycles. The loop itself catches everything and keeps running.

Gate work-arounds (pending team proposals, gate file not edited):
  P1 network folded into eligibility -> network_available=True is passed to decide(); the
     notifier's store-and-forward queue handles connectivity, the real link state is logged.
  P2 field names -> mapped here (oem_evaluation_request -> oem_request, etc.).
  P3 no event id -> the loop's episode id is the notifier event_key and the CAN event_id byte.
  P4 position format -> the simulated vehicle gives CARLA-style {"x","y"} metres.
"""
from __future__ import annotations

import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from experimental.integration import ROOT  # noqa: F401  (sets sys.path)
from src import can_demo
from src.triage_guard_cr01 import (
    CAPACITY_SCORE_CUTOFF, MAX_EVIDENCE_AGE_MS, MEDICAL_SCORE_CUTOFF, MIN_CAPACITY_QUALITY,
    MIN_MEDICAL_QUALITY, CR01Observation, DriverResponse, Signal, decide)
from experimental.integration.camera import CameraReading
from experimental.integration.stubs import REASON_MAP, CanLink, SimulatedVehicle

VOICE_SOURCE = "hmi_voice"


@dataclass
class LoopConfig:
    period_ms: int = 100
    stale_ms: int = 1000                 # older evidence = source stale -> unavailable
    voice_trigger_u: float = CAPACITY_SCORE_CUTOFF
    medical_trigger: float = MEDICAL_SCORE_CUTOFF
    episode_clear_ms: int = 3000         # cues normal this long -> episode closed
    voice_timeout_ms: int = 60_000       # a prompt that runs longer is cancelled (unknown)
    can_heartbeat_ticks: int = 10        # log a NONE heartbeat frame once per second
    oem_capability: bool = True
    oem_within_odd: bool = True
    oem_controller_healthy: bool = True
    trusted_contact_opt_in: bool = True
    ems_interface_authorized: bool = True


def _unavailable(source_id: str, now_ms: int) -> Signal:
    return Signal(source_id, 0.0, 0.0, now_ms, available=False)


class Watchdog:
    """Per-module health; writes system/health on every change of (ok, detail-kind)."""

    def __init__(self, emit):
        self.emit = emit
        self.state: dict[str, tuple[bool, str]] = {}
        self.events = 0

    def report(self, module: str, ok: bool, detail: str = "") -> None:
        kind = detail.split(":")[0]
        prev = self.state.get(module)
        if prev is not None and prev[0] == ok and prev[1].split(":")[0] == kind:
            return
        self.state[module] = (ok, detail)
        self.events += 1
        data = {"module": module, "ok": ok}
        if detail:
            data["detail"] = detail[:300]
        self.emit("system", "health", **data)

    def ok(self, module: str) -> bool:
        return self.state.get(module, (True, ""))[0]


@dataclass
class Episode:
    id: str
    number: int
    opened_ms: int
    trigger: str
    prompt: Any = None
    prompt_started_ms: Optional[int] = None
    response: Optional[DriverResponse] = None
    response_ms: Optional[int] = None
    clear_since: Optional[int] = None
    marks: dict = field(default_factory=dict)


class GateLoop:
    def __init__(self, runlog, clock, camera, ecg, steering, voice=None, can: Optional[CanLink] = None,
                 vehicle=None, notify=None, config: Optional[LoopConfig] = None,
                 markers: Optional[list] = None, mode: str = "synthetic", scenario: Optional[str] = None,
                 gate: Callable = decide, title: Optional[str] = None):
        self.log, self.clock = runlog, clock
        self.camera, self.ecg, self.steering = camera, ecg, steering
        self.voice, self.notify = voice, notify
        self.can = can or CanLink()
        self.vehicle = vehicle or SimulatedVehicle()
        self.cfg = config or LoopConfig()
        self.gate = gate
        self.markers = sorted(markers or [], key=lambda m: m[0])
        self.mode, self.scenario, self.title = mode, scenario, title
        self.wd = Watchdog(self._emit)
        self.episode: Optional[Episode] = None
        self.episodes: list[Episode] = []
        self.t0_ms: Optional[int] = None
        self.ticks = 0
        self.max_tick_ms = 0.0
        self.extra_close: list = []      # callables run by close() (e.g. a shared CARLA reader)
        self.last_decision = None
        self.last_vehicle = None
        self._last_can_state = None
        self.prompts_started = 0

    # ------------------------------------------------------------------ telemetry
    def _emit(self, src: str, kind: str, **data) -> None:
        try:
            self.log.emit(src, kind, **data)
        except Exception:  # noqa: BLE001 - telemetry must never stop the loop
            pass

    def start(self) -> None:
        self.t0_ms = self.clock.now_ms()
        sim = {"camera": bool(getattr(self.camera, "simulated", True)),
               "ecg": bool(getattr(self.ecg, "simulated", True)),
               "steering": bool(getattr(self.steering, "simulated", True)),
               "voice": bool(getattr(self.voice, "simulated", True)) if self.voice else None,
               "can": bool(getattr(self.can, "simulated", True)),
               "vehicle": bool(getattr(self.vehicle, "simulated", True)),
               "alert": bool(getattr(self.notify, "simulated", True)) if self.notify else None}
        data = {"mode": self.mode, "modules": [m for m, v in sim.items() if v is not None],
                "simulated": sim, "period_ms": self.cfg.period_ms, "can_transport": self.can.transport}
        if self.scenario:
            data["scenario"] = self.scenario
            data["title"] = self.title or self.scenario
        self._emit("system", "run_start", **data)

    # ------------------------------------------------------------------ sources
    def _read(self, name: str, source, now: int):
        """Read one source through the watchdog. Returns its value or None (unavailable)."""
        if source is None:
            self.wd.report(name, False, "absent")
            return None
        try:
            v = source.read(now)
        except Exception as e:  # noqa: BLE001 - processing failure inside the module
            self.wd.report(name, False, f"raised:{type(e).__name__}: {e}")
            return None
        alive = getattr(source, "alive", None)
        if v is None:
            if alive is not None and not alive():
                err = getattr(source, "error", None)
                fin = getattr(source, "finished", False)
                self.wd.report(name, False, "video_ended" if fin else f"thread_dead:{err or 'no output'}")
            else:
                self.wd.report(name, False, "no_data")
            return None
        if now - v.at_ms > self.cfg.stale_ms:
            dead = alive is not None and not alive()
            err = getattr(source, "error", None)
            if dead and getattr(source, "finished", False):
                self.wd.report(name, False, "video_ended")
            else:
                self.wd.report(name, False, f"thread_dead:{err}" if dead else f"stale:{now - v.at_ms}ms")
            return None
        return v

    def _camera(self, now: int):
        r: Optional[CameraReading] = self._read("camera", self.camera, now)
        if r is None:
            cap, motor = _unavailable("camera", now), _unavailable("camera", now)
            self._emit("camera", "cues", available=False, quality=0.0, u_cam=0.0, cues=[],
                       motor_z=0.0, alarm=False, guard="unavailable", **self._sim(self.camera))
            return cap, motor
        if r.guard != "ok":
            self.wd.report("camera", False, f"guard:{r.guard}")
        elif not r.capacity.available:
            self.wd.report("camera", False, f"sensor_unavailable:{r.sqi_reason}")
        else:
            self.wd.report("camera", True)
        self._emit("camera", "cues", available=r.capacity.available, quality=round(r.capacity.quality, 3),
                   u_cam=round(r.capacity.value, 3), cues=list(r.cues), motor_z=round(r.motor.value, 3),
                   alarm=bool(r.motor.available and r.motor.value >= MEDICAL_SCORE_CUTOFF),
                   guard=r.guard, age_ms=now - r.at_ms, raw_available=r.raw_available,
                   raw_u_cam=round(r.raw_u_cam, 3), raw_cues=list(r.raw_cues), **self._sim(self.camera))
        return r.capacity, r.motor

    def _signal(self, name: str, source, source_id: str, now: int) -> Signal:
        s = self._read(name, source, now)
        if s is None:
            s = _unavailable(source_id, now)
        elif s.available:
            self.wd.report(name, True)
        else:
            self.wd.report(name, False, "sensor_unavailable")
        self._emit(name, "signal", available=s.available, quality=round(s.quality, 3),
                   value=round(s.value, 3), **self._sim(source))
        return s

    @staticmethod
    def _sim(source) -> dict:
        return {"simulated": True} if getattr(source, "simulated", True) else {}

    # ------------------------------------------------------------------ episode / voice
    def _episode(self, now: int, cap: Signal, motor: Signal, ecg: Signal) -> None:
        cap_bad = cap.trusted(now, MIN_CAPACITY_QUALITY) and cap.value >= self.cfg.voice_trigger_u
        med = [n for n, s in (("camera_motor", motor), ("ecg", ecg))
               if s.trusted(now, MIN_MEDICAL_QUALITY) and s.value >= self.cfg.medical_trigger]
        trigger = "camera_capacity" if cap_bad else (med[0] if med else None)
        ep = self.episode
        if ep is None:
            if trigger:
                n = len(self.episodes) + 1
                ep = Episode(f"{self.log.run_id}-ep{n}", n, now, trigger)
                ep.marks["opened"] = now
                self.episode = ep
                self.episodes.append(ep)
                self._start_prompt(ep, now)
            return
        if trigger:
            ep.clear_since = None
        else:
            ep.clear_since = ep.clear_since or now
            vehicle_busy = self.last_vehicle is not None and self.last_vehicle.mrm not in ("none", "stopped")
            if now - ep.clear_since >= self.cfg.episode_clear_ms and not vehicle_busy:
                if ep.prompt is not None and not ep.prompt.done:
                    ep.prompt.cancel()
                ep.marks["closed"] = now
                self.episode = None

    def _start_prompt(self, ep: Episode, now: int) -> None:
        if self.voice is None:
            self.wd.report("voice", False, "absent")
            return
        try:
            ep.prompt = self.voice.new_prompt(lambda **d: self._emit("voice", "stage", **d)).start()
            ep.prompt_started_ms = now
            ep.marks["prompt_triggered"] = now
            self.prompts_started += 1
        except Exception as e:  # noqa: BLE001
            ep.prompt = None
            self.wd.report("voice", False, f"raised:{type(e).__name__}: {e}")

    def _hmi(self, now: int) -> DriverResponse:
        ep = self.episode
        idle = DriverResponse("unknown", VOICE_SOURCE, now, valid=False)
        if ep is None or ep.prompt is None:
            return idle
        if ep.response is None:
            try:
                r = ep.prompt.poll()
            except Exception as e:  # noqa: BLE001
                self.wd.report("voice", False, f"raised:{type(e).__name__}: {e}")
                r = DriverResponse("unknown", VOICE_SOURCE, now, valid=False)
            if r is None:
                if now - ep.prompt_started_ms > self.cfg.voice_timeout_ms:
                    ep.prompt.cancel()
                    self.wd.report("voice", False, "timeout")
                    r = DriverResponse("unknown", VOICE_SOURCE, now, valid=False)
                else:
                    self.wd.report("voice", True, "prompting")
                    return idle
            ep.response, ep.response_ms = r, now
            ep.marks["voice_result"] = now
            reason = getattr(getattr(ep.prompt, "result", None), "reason", "") or ""
            if r.state == "unknown":
                self.wd.report("voice", False, f"unknown:{reason}")
            else:
                self.wd.report("voice", True, f"result:{r.state}")
        return ep.response  # trusted by the gate for 1.5 s after at_ms only

    # ------------------------------------------------------------------ CAN
    def _assessment(self, d, now: int, sigs: dict, tier: int) -> Optional[can_demo.Assessment]:
        if d is None:
            return None
        ep = self.episode
        prompting = ep is not None and ep.prompt is not None and ep.response is None
        request = "EVAL_MRM" if d.oem_evaluation_request else ("VERIFY" if prompting else "NONE")
        reason = REASON_MAP.get(d.rationale, "none")
        if reason == "incapacity_uncorroborated" and ep is None:
            reason = "none"
        if reason == "capability_missing" and not self.cfg.oem_within_odd:
            reason = "outside_odd"
        used = [sigs["cap"], sigs["steer"]]
        if any(not s.available for s in used):
            age = 0xFF
        else:
            age = min(0xFE, max(0, max(now - s.at_ms for s in used + [sigs["hmi"]])) // 100)
        health = {"camera": self.wd.ok("camera"), "ecg": self.wd.ok("ecg"), "hmi": self.wd.ok("voice"),
                  "steering_grip": self.wd.ok("steering"), "vehicle_bus": True,
                  "watchdog": self.wd.ok("gate"), "clock_sync": True}
        return can_demo.Assessment(request=request, capacity=d.capacity, etiology=d.medical,
                                   confidence_tier=tier, health=health, evidence_age_100ms=int(age),
                                   reason=reason, event_id=(ep.number if ep else 0) & 0xFF)

    def _can(self, a) -> str:
        set_event = getattr(self.can, "set_event", None)
        if set_event is not None:          # CAN link: 32-bit event id from the episode id
            set_event(self.episode.id if self.episode else None)
        try:
            r = self.can.exchange(a)
        except Exception as e:  # noqa: BLE001
            self.wd.report("can", False, f"raised:{type(e).__name__}: {e}")
            return "NONE"
        self.wd.report("can", r.accepted or (not r.sent and a is None), "" if r.accepted else f"rejected:{r.reason}")
        interesting = (r.request != "NONE" or not r.accepted or r.gateway_request != self._last_can_state
                       or self.ticks % self.cfg.can_heartbeat_ticks == 0)
        self._last_can_state = r.gateway_request
        if interesting:
            fid = getattr(self.can, "request_id", f"0x{can_demo.ARBITRATION_ID:03X}")
            sim = bool(getattr(self.can, "simulated", True))
            if r.sent:
                self._emit("can", "frame", id=fid, dir="tx", accepted=True, request=r.request,
                           frame_hex=r.frame_hex, simulated=sim)
            rx = {"id": getattr(self.can, "status_id", fid), "dir": "rx", "accepted": r.accepted,
                  "request": r.gateway_request, "simulated": sim}
            if r.accepted and r.reason not in ("", "ok"):
                rx["detail"] = r.reason
            if not r.accepted:
                rx["reason"] = r.reason
            self._emit("can", "frame", **rx)
        return r.gateway_request

    # ------------------------------------------------------------------ one tick
    def step(self, now: Optional[int] = None) -> None:
        now = self.clock.now_ms() if now is None else now
        if self.t0_ms is None:
            self.start()
        t_s = (now - self.t0_ms) / 1000.0
        while self.markers and self.markers[0][0] <= t_s:
            m = self.markers.pop(0)
            if m[1]:
                extra = {"onset": True} if len(m) > 3 and m[3] else {}
                self._emit("scenario", "marker", label=m[1], **extra)
            if len(m) > 2 and m[2] is not None:       # scripted fault injection (scenarios only)
                try:
                    m[2](self)
                except Exception as e:  # noqa: BLE001
                    self.wd.report("scenario", False, f"raised:{type(e).__name__}: {e}")

        cap, motor = self._camera(now)
        ecg = self._signal("ecg", self.ecg, "ecg", now)
        steer = self._signal("steering", self.steering, "vehicle_steering", now)
        self._episode(now, cap, motor, ecg)
        hmi = self._hmi(now)
        ep = self.episode

        obs = CR01Observation(
            case_id=ep.id if ep else "idle", time_ms=now, truth_medical="not_provided",
            truth_incapacity=False, camera_motor_score=motor, ecg_rhythm_score=ecg,
            capacity_evidence=cap, hmi=hmi, corroboration=steer,
            oem_capability=self.cfg.oem_capability, oem_within_odd=self.cfg.oem_within_odd,
            oem_controller_healthy=self.cfg.oem_controller_healthy,
            trusted_contact_opt_in=self.cfg.trusted_contact_opt_in,
            ems_interface_authorized=self.cfg.ems_interface_authorized,
            network_available=True)  # P1 work-around, see module docstring
        evidence = {
            "camera": cap.trusted(now, MIN_CAPACITY_QUALITY) and cap.value >= CAPACITY_SCORE_CUTOFF,
            "steering": steer.trusted(now, MIN_CAPACITY_QUALITY) and steer.value >= CAPACITY_SCORE_CUTOFF,
            "hmi_no_response": hmi.trusted(now) and hmi.state == "no_response",
        }
        tier = sum(evidence.values())
        try:
            d = self.gate(obs)
            self.wd.report("gate", True)
        except Exception as e:  # noqa: BLE001 - processing failure in the gate itself
            d = None
            self.wd.report("gate", False, f"raised:{type(e).__name__}: {e}")
        self.last_decision = d
        if d is not None:
            data = {"medical": d.medical, "capacity": d.capacity, "local_warning": d.local_warning,
                    "oem_request": d.oem_evaluation_request, "contact_eligible": d.contact_submission_eligible,
                    "ems_eligible": d.ems_submission_eligible, "status": d.notification_status,
                    "rationale": d.rationale, "confidence_tier": tier, "evidence": evidence,
                    "hmi": {"state": hmi.state, "trusted": hmi.trusted(now)}}
            if ep:
                data["episode"] = ep.id
                data["since_episode_ms"] = now - ep.opened_ms
                if d.oem_evaluation_request:
                    ep.marks.setdefault("oem_request", now)
                if d.local_warning:
                    ep.marks.setdefault("local_warning", now)
            self._emit("gate", "decision", **data)
        else:
            self._emit("gate", "decision", medical="unknown", capacity="uncertain", local_warning=True,
                       oem_request=False, contact_eligible=False, ems_eligible=False,
                       status="gate_failed_no_request", rationale="processing_failure_fail_safe",
                       confidence_tier=0)

        sigs = {"cap": cap, "steer": steer, "hmi": hmi}
        accepted = self._can(self._assessment(d, now, sigs, tier))
        if ep and accepted == "EVAL_MRM":
            ep.marks.setdefault("can_accepted", now)

        try:
            v = self.vehicle.step(now, accepted, d)
            self.last_vehicle = v
            self.wd.report("vehicle", True)
            vd = {"speed_kmh": v.speed_kmh, "hazards": v.hazards, "mrm": v.mrm, "position": v.position,
                  "simulated": bool(v.simulated)}
            if v.detail:
                vd["detail"] = v.detail
            self._emit("vehicle", "state", **vd)
            if ep:
                if v.mrm == "decelerating":
                    ep.marks.setdefault("decelerating", now)
                if v.mrm == "positioning":
                    ep.marks.setdefault("positioning", now)
                if v.mrm == "stopped":
                    ep.marks.setdefault("stopped", now)
        except Exception as e:  # noqa: BLE001
            self.wd.report("vehicle", False, f"raised:{type(e).__name__}: {e}")

        if self.notify is not None:
            try:
                if d is not None and ep is not None and (d.contact_submission_eligible or d.ems_submission_eligible):
                    if ep.id not in self.notify.sent:
                        ep.marks["notify_called"] = now
                    pos = self.vehicle.position() if hasattr(self.vehicle, "position") else None
                    self.notify.notify_once(ep.id, d, pos)
                self.notify.poll()
                s = self.notify.sent.get(ep.id) if ep else None
                if s and s.get("acked"):
                    ep.marks.setdefault("alert_acked", now)
                self.wd.report("alert", True)
            except Exception as e:  # noqa: BLE001
                self.wd.report("alert", False, f"raised:{type(e).__name__}: {e}")
        self.ticks += 1

    # ------------------------------------------------------------------ run
    def run(self, duration_s: float, stop=None) -> None:
        if self.t0_ms is None:
            self.start()
        period = self.cfg.period_ms
        end = self.t0_ms + int(duration_s * 1000)
        next_t = self.clock.now_ms()
        while self.clock.now_ms() < end and not (stop is not None and stop.is_set()):
            w0 = time.perf_counter()
            try:
                self.step()
            except Exception as e:  # noqa: BLE001 - the loop must never crash
                self.wd.report("gate_loop", False, f"raised:{type(e).__name__}: {e} "
                               + traceback.format_exc(limit=2).replace("\n", " | "))
            took = (time.perf_counter() - w0) * 1000
            self.max_tick_ms = max(self.max_tick_ms, took)
            if self.clock.realtime:
                next_t += period
                delay = next_t - self.clock.now_ms()
                if delay > 0:
                    time.sleep(delay / 1000.0)
                elif delay < -period:
                    self.wd.report("gate_loop", False, f"overrun:{-delay}ms")
                    next_t = self.clock.now_ms()
            else:
                self.clock.advance(period)
                time.sleep(0.002)      # let module threads (voice) see the new time

    def summary(self) -> dict:
        eps = []
        for ep in self.episodes:
            m = ep.marks
            rel = {k: v - ep.opened_ms for k, v in sorted(m.items(), key=lambda kv: kv[1])}
            eps.append({"episode": ep.id, "trigger": ep.trigger,
                        "voice": ep.response.state if ep.response else None, "marks_ms": rel})
        return {"ticks": self.ticks, "episodes": eps, "prompts_started": self.prompts_started,
                "notify_calls": getattr(self.notify, "calls", 0) if self.notify else 0,
                "health_events": self.wd.events, "max_tick_ms": round(self.max_tick_ms, 2)}

    def close(self, reason: str = "duration_elapsed") -> dict:
        for ep in self.episodes:
            if ep.prompt is not None and not ep.prompt.done:
                ep.prompt.cancel()
                ep.prompt.wait(3.0)     # its last stage (result: cancelled) lands before run_end
        closers = [getattr(o, "close", None) for o in (self.camera, self.ecg, self.steering, self.can,
                                                        self.vehicle, self.notify)]
        for c in closers + list(self.extra_close):
            if c:
                try:
                    c()
                except Exception:  # noqa: BLE001
                    pass
        s = self.summary()
        self._emit("system", "run_end", reason=reason, **s)
        return s
