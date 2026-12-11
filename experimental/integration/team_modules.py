"""Adapters that plug the CAN/CARLA module and the ECG module into the gate loop.

Nothing here changes the teammates' code; it only translates between their APIs and the loop's
swap points (see stubs.py):

- ``VehicleCanLink``: the gate side of ``carla_can/can_link.py`` (AES-CMAC request frames, ACK /
  decline status frames). Drop-in for ``stubs.CanLink`` (same ``exchange()`` -> ``CanResult``).
  Requests are mapped NONE -> CMD_NONE, VERIFY -> CMD_VERIFY, EVAL_MRM -> CMD_SAFE_STOP. Status
  frames are read without blocking the 10 Hz loop. The first ACK latches EVAL_MRM for the run,
  like the vehicle node (paper invariant I8: a started stop is never cancelled).
- ``LocalVehicleNode``: the ``VehicleNode`` on an in-process virtual CAN FD bus, answering
  for the SIMULATED vehicle. Lets every scripted scenario use the real protocol without CARLA.
- ``CarlaSteeringSource``: raw ``steer`` of the CARLA ``hero`` car turned into the gate's
  steering evidence by the ECG module's ``SteeringEvidence``. Agreed meaning (2026-12-07):
  ``Signal('vehicle_steering').value`` = evidence of NO driver input, 1.0 = wheel still for 3 s.
  the CARLA module's own ``SteeringSource.read()`` uses the opposite polarity and is NOT used here.
- ``CarlaHeroReader``: reads the CARLA ``hero`` car in a separate process, so a slow CARLA server
  (one call can take ~2 s on a loaded PC, and some calls hold the GIL) never slows the 10 Hz gate
  tick. Shared by the two below.
- ``CarlaVehicle``: speed / position / hazards of the real CARLA car for telemetry and the alert.
- ``EcgDetectorSource``: the ECG module's ``ECGSensor`` (real-time streamer + rhythm detector) as a loop
  source, on the loop's clock (works with the scripted ``SimClock`` too).
"""
from __future__ import annotations

import threading
import time
import zlib
from typing import Callable, Optional

from experimental.integration import ROOT  # noqa: F401  (sets sys.path, incl. carla_can/)
from experimental.integration.stubs import CanResult, VehicleState
from src.triage_guard_cr01 import Signal

CMD_NAMES = {"NONE": 0, "VERIFY": 1, "EVAL_MRM": 2}
DECLINE_NAMES = {1: "not_capable", 2: "outside_odd", 3: "unhealthy"}


def _can_link():
    import can_link  # carla_can/can_link.py (flat import, like the carla_can scripts)
    return can_link


def event_id_for(key: Optional[str]) -> int:
    """32-bit CAN event id derived from the episode id, which is also the MQTT alert's event key."""
    return zlib.crc32(key.encode()) & 0xFFFFFFFF if key else 0


# --------------------------------------------------------------------------- CAN (gate side)
class VehicleCanLink:
    """Gate side of the secured CAN link. ``fault``: None | 'tamper' | 'drop' (scenarios)."""
    simulated = False
    link_timeout_ms = 600          # no valid status frame for this long -> link down
    request_id, status_id = "0x100", "0x101"

    def __init__(self, bus=None, key: Optional[bytes] = None, transport: Optional[str] = None):
        L = _can_link()
        self.L = L
        self.key = key if key is not None else L.load_key()
        self.bus = bus if bus is not None else L.open_bus()
        self.gate = L.GateSender(self.bus, self.key)
        self.transport = transport or f"can_link:{type(self.bus).__name__}"
        self.fault: Optional[str] = None
        self.event_key: Optional[str] = None
        self.acked_event: Optional[int] = None     # latched after the first ACK
        self.declined: Optional[str] = None
        self.position: Optional[dict] = None       # from the vehicle's status / ACK frames
        self.last_status_ms: Optional[int] = None
        self.bad_status = 0

    def set_event(self, key: Optional[str]) -> None:
        self.event_key = key

    def _drain(self) -> None:
        while True:
            msg = self.bus.recv(0.0)
            if msg is None:
                return
            if msg.arbitration_id != self.L.CAN_ID_STATUS:
                continue
            info, why = self.L.parse_status(self.key, bytes(msg.data))
            if info is None:
                self.bad_status += 1
                continue
            self.last_status_ms = int(time.monotonic() * 1000)
            self.position = {"x": round(info.x, 1), "y": round(info.y, 2)}
            mine = info.event_id == event_id_for(self.event_key)
            if info.ack and mine and self.acked_event is None:
                self.acked_event = info.event_id
            if info.decline and mine:
                self.declined = DECLINE_NAMES.get(info.reason, f"reason_{info.reason}")

    def link_up(self) -> bool:
        return (self.last_status_ms is not None
                and int(time.monotonic() * 1000) - self.last_status_ms <= self.link_timeout_ms)

    def exchange(self, a) -> CanResult:
        L = self.L
        request = a.request if a is not None else "NONE"
        sent, frame_hex = False, ""
        if a is not None and self.fault != "drop":
            cmd = CMD_NAMES.get(request, L.CMD_NONE)
            eid = event_id_for(self.event_key)
            if self.fault == "tamper":
                # attacker: a NONE frame turned into SAFE_STOP with a recomputed CRC (MAC breaks)
                import binascii
                import struct
                self.gate.counter = L.next_counter(self.gate.counter)
                data = bytearray(L.build_request(self.key, self.gate.counter, L.CMD_NONE, eid))
                data[1] = L.CMD_SAFE_STOP
                n = L.REQ_HEADER_LEN
                data[n:n + 2] = struct.pack(">H", binascii.crc_hqx(bytes(data[:n]), 0xFFFF))
                L.send_frame(self.bus, L.CAN_ID_REQUEST, bytes(data))
                data = bytes(data)
            else:
                data = self.gate.send(cmd, eid)
            sent, frame_hex = True, data.hex()
        self._drain()
        if self.acked_event is not None:
            return CanResult(sent, True, "ack", request, "EVAL_MRM", frame_hex)
        if self.declined:
            return CanResult(sent, False, f"declined:{self.declined}", request, "NONE", frame_hex)
        if not self.link_up():
            return CanResult(sent, False, "no_vehicle_status", request, "NONE", frame_hex)
        if self.fault == "tamper" and sent:
            # the vehicle node rejects it (mac); from the gate side we see no ACK and no state change
            return CanResult(sent, False, "mac", request, "NONE", frame_hex)
        if request == "EVAL_MRM":
            return CanResult(sent, True, "awaiting_ack", request, "NONE", frame_hex)
        return CanResult(sent, True, "ok", request, request, frame_hex)

    def close(self) -> None:
        try:
            self.bus.shutdown()
        except Exception:  # noqa: BLE001
            pass


class LocalVehicleNode:
    """The vehicle module's VehicleNode on a virtual CAN FD bus, in a thread, for the SIMULATED vehicle.

    Answers SAFE_STOP with an ACK carrying the simulated car's position and sends a status frame
    5 times a second, like ``drive.py``. ``get_position`` returns (x, y).
    """

    def __init__(self, key: bytes, channel: str, get_position: Callable[[], tuple] = lambda: (0.0, 0.0)):
        import can
        L = _can_link()
        self.L = L
        self.stops: list[int] = []
        self.bus = can.Bus(interface="virtual", channel=channel, fd=True)
        self.get_position = get_position
        self.node = L.VehicleNode(self.bus, key, on_stop=self.stops.append,
                                  get_status=self._status, verbose=False)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="vehicle-node", daemon=True)

    def _status(self):
        x, y = self.get_position()
        return self.L.VehicleStatus(True, True, True, float(x), float(y))

    def _run(self) -> None:
        next_status = 0.0
        while not self._stop.is_set():
            self.node.poll(0.02)
            now = time.monotonic()
            if now >= next_status:
                self.node.send_status()
                next_status = now + 0.2

    def start(self) -> "LocalVehicleNode":
        self._thread.start()
        return self

    @property
    def rejects(self) -> list:
        return list(self.node.rejects)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        try:
            self.bus.shutdown()
        except Exception:  # noqa: BLE001
            pass


def local_can_pair(vehicle) -> VehicleCanLink:
    """A VehicleCanLink wired to an in-process LocalVehicleNode answering for ``vehicle``."""
    import secrets
    import can
    channel = f"triage-{time.time_ns()}"
    key = secrets.token_bytes(16)            # per-run demo key, never written to disk
    node = LocalVehicleNode(key, channel, lambda: (vehicle.x, vehicle.y)).start()
    link = VehicleCanLink(can.Bus(interface="virtual", channel=channel, fd=True), key,
                        transport="can_link:virtual (in-process vehicle node)")
    link.simulated = True                    # the answering vehicle is simulated
    link.node = node
    close = link.close

    def _close():
        node.close()
        close()
    link.close = _close
    # wait for the first status frame so the link is up from the first tick
    end = time.monotonic() + 1.0
    while time.monotonic() < end and not link.link_up():
        link._drain()
        time.sleep(0.01)
    return link


# --------------------------------------------------------------------------- CARLA
# CARLA VehicleLightState bits (carla/rpc/VehicleLightState.h); plain ints so tests need no carla.
_RIGHT_BLINKER, _LEFT_BLINKER = 0x10, 0x20


CARLA_TIMEOUT_S = 20.0   # per CARLA call. Long on purpose: the reader runs in its own process, so
                         # a slow server cannot slow the gate; 2 s was too short on the CARLA PC
                         # (get_world took 2.1 s, every reconnect failed with RuntimeError).


def _carla_connect(host: str, port: int, timeout_s: float = CARLA_TIMEOUT_S):
    """One client; returns a ``find()`` that gives (world, hero) or raises."""
    import carla
    client = carla.Client(host, port)
    client.set_timeout(timeout_s)

    def find():
        world = client.get_world()
        for actor in world.get_actors().filter("vehicle.*"):
            if actor.attributes.get("role_name") == "hero":
                return world, actor
        raise RuntimeError("no hero vehicle (start carla_can/drive.py or vehicle_node.py first)")
    return find


class CarlaHeroReader:
    """Reads the CARLA ``hero`` car in background threads; the 10 Hz gate tick never waits on CARLA.

    On a loaded CARLA PC one server call can take ~2 s (the CARLA PC, 2026-12-08: the gate fell to
    0.5 Hz). So:
    - speed, position and steering come from the client's world snapshot (local, fast), polled
      every ``poll_s`` by one thread;
    - the light state (hazards) is a server call: its own thread, at most once per ``lights_every_s``;
    - connecting and finding the car run in the poll thread, retried every ``retry_s``.
    ``latest()`` returns the newest reading only if the simulation frame advanced within
    ``stale_ms``: a frozen or lost CARLA is UNAVAILABLE, never "normal".

    Isolation (default for the real CARLA): some CARLA 0.9.15 calls hold Python's GIL while they
    wait on the server (``Client(...)``, ``Client.get_world``). A 2 s ``get_world`` on reconnect
    froze the WHOLE gate process (the CARLA PC, Test D 2026-12-08), threads or not. So the reader
    runs in a child process and only sends its readings back over a pipe; the gate process never
    calls CARLA. ``find`` given (tests) -> in-process threads, unless ``find_factory`` is used.
    """
    poll_s = 0.05
    lights_every_s = 1.0
    retry_s = 1.0
    stale_ms = 1000

    def __init__(self, host: str = "localhost", port: int = 2000, find: Optional[Callable] = None,
                 start: bool = True, isolate: Optional[bool] = None,
                 find_factory: Optional[Callable] = None):
        self.host, self.port = host, port
        self._find = find
        self.find_factory = find_factory          # picklable () -> find, built in the child (tests)
        self.isolate = (find is None) if isolate is None else isolate
        self._proc = self._conn = None
        self._lock = threading.Lock()
        self._hero = None
        self._world = None
        self._state: Optional[dict] = None       # speed_kmh, x, y, steer
        self._fresh_at: Optional[float] = None   # monotonic s when the frame last advanced
        self._frame = None
        self.hazards = False
        self.error: Optional[str] = None
        self._stop = threading.Event()
        self._threads = []
        if start:
            self.start()

    def start(self) -> "CarlaHeroReader":
        if self.isolate:
            return self._start_process()
        for target, name in ((self._poll, "carla-hero"), (self._lights, "carla-lights")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        return self

    # -- threads
    def _poll(self) -> None:
        while not self._stop.is_set():
            wait = self.poll_s
            try:
                if self._hero is None:
                    if self._find is None:
                        self._find = _carla_connect(self.host, self.port)
                    world, hero = self._find()
                    with self._lock:
                        self._world, self._hero = world, hero
                self._read_once()
            except Exception as e:  # noqa: BLE001 - CARLA or the car is gone: retry later
                with self._lock:
                    self._hero = self._world = None
                    self.error = f"{type(e).__name__}: {e}"
                wait = self.retry_s
            self._stop.wait(wait)

    def _read_once(self) -> None:
        hero, world = self._hero, self._world
        frame = world.get_snapshot().frame if world is not None else None
        v, loc = hero.get_velocity(), hero.get_location()
        steer = float(hero.get_control().steer)
        now = time.monotonic()
        with self._lock:
            if frame is None or frame != self._frame or self._fresh_at is None:
                self._frame, self._fresh_at = frame, now
            self._state = {"speed_kmh": 3.6 * (v.x ** 2 + v.y ** 2 + v.z ** 2) ** 0.5,
                           "x": loc.x, "y": loc.y, "steer": steer}
            self.error = None

    def _lights(self) -> None:
        while not self._stop.is_set():
            hero = self._hero
            if hero is not None:
                try:
                    ls = int(hero.get_light_state())
                    self.hazards = bool(ls & _LEFT_BLINKER and ls & _RIGHT_BLINKER)
                except Exception:  # noqa: BLE001 - hazards are telemetry only
                    pass
            self._stop.wait(self.lights_every_s)

    # -- gate side (never blocks on CARLA)
    def latest(self) -> Optional[dict]:
        with self._lock:
            if self._state is None or self._fresh_at is None:
                return None
            if (time.monotonic() - self._fresh_at) * 1000 > self.stale_ms:
                if self.error is None:
                    self.error = "stale: CARLA frame not advancing"
                return None
            return dict(self._state, hazards=self.hazards)

    # -- isolated mode: CARLA runs in a child process
    def _start_process(self) -> "CarlaHeroReader":
        import multiprocessing as mp
        ctx = mp.get_context("spawn")             # same on Windows and Linux; no forked CARLA state
        self._conn, child = ctx.Pipe(duplex=True)
        cfg = {"poll_s": self.poll_s, "lights_every_s": self.lights_every_s, "retry_s": self.retry_s}
        self._proc = ctx.Process(target=_reader_child, name="carla-reader", daemon=True,
                                 args=(child, self.host, self.port, cfg, self.find_factory))
        self._proc.start()
        child.close()
        t = threading.Thread(target=self._receive, name="carla-receive", daemon=True)
        t.start()
        self._threads.append(t)
        return self

    def _receive(self) -> None:
        conn = self._conn
        while not self._stop.is_set():
            try:
                if not conn.poll(0.2):
                    continue
                msg = conn.recv()
            except (EOFError, OSError):
                with self._lock:
                    self.error = "carla reader process ended"
                return
            now = time.monotonic()
            with self._lock:
                self.error, self.hazards = msg["error"], msg["hazards"]
                if msg["state"] is not None:
                    self._state = msg["state"]
                    frame = msg["frame"]
                    if frame is None or frame != self._frame or self._fresh_at is None:
                        self._frame, self._fresh_at = frame, now

    def close(self) -> None:
        self._stop.set()
        if self._conn is not None:
            try:
                self._conn.send("stop")
            except Exception:  # noqa: BLE001
                pass
        if self._proc is not None:
            self._proc.join(timeout=1.0)
            if self._proc.is_alive():
                self._proc.terminate()
                self._proc.join(timeout=1.0)
        for t in self._threads:
            t.join(timeout=0.5)
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass


def _reader_child(conn, host: str, port: int, cfg: dict, find_factory=None) -> None:
    """Child process: an in-process reader, its readings sent to the gate every ``poll_s``."""
    r = CarlaHeroReader(host, port, find=find_factory() if find_factory else None, start=False,
                        isolate=False)
    for k, v in cfg.items():
        setattr(r, k, v)
    r.start()
    import sys
    last_error = None
    try:
        while True:
            if conn.poll(r.poll_s) and conn.recv() == "stop":
                break
            with r._lock:
                msg = {"state": r._state, "frame": r._frame, "error": r.error, "hazards": r.hazards}
            if msg["error"] != last_error:
                last_error = msg["error"]
                print(f"[carla-reader] {last_error or 'connected to the hero car'}", file=sys.stderr, flush=True)
            conn.send(msg)
    except (EOFError, OSError):        # the gate process is gone
        pass
    finally:
        r.close()


class CarlaSteeringSource:
    """the raw CARLA steering -> the ECG module's SteeringEvidence -> Signal (1.0 = no input)."""
    simulated = False
    name, source_id = "steering", "vehicle_steering"

    def __init__(self, host: str = "localhost", port: int = 2000, read_raw: Optional[Callable] = None,
                 window_s: float = 3.0, reader: Optional[CarlaHeroReader] = None):
        from src.ecg_sim.steering import SteeringEvidence
        self.host, self.port = host, port
        self.evidence = SteeringEvidence(window_s=window_s, source_id=self.source_id)
        self._read_raw = read_raw          # tests: () -> float | None
        self._own_reader = read_raw is None and reader is None
        self.reader = reader if reader is not None or read_raw is not None else CarlaHeroReader(host, port)

    @property
    def error(self) -> Optional[str]:
        return self.reader.error if self.reader is not None else None

    def _raw(self) -> Optional[float]:
        if self._read_raw is not None:
            return self._read_raw()
        s = self.reader.latest()
        return None if s is None else s["steer"]

    def read(self, now_ms: int) -> Signal:
        steer = self._raw()
        self.evidence.push(now_ms, steer if steer is not None else float("nan"), steer is not None)
        return self.evidence.signal(now_ms)

    def close(self) -> None:
        if self._own_reader and self.reader is not None:
            self.reader.close()


class CarlaVehicle:
    """The real CARLA car (drive.py stops it after an accepted SAFE_STOP).

    Reads speed, position and light state for telemetry; the stop itself is the car's job.
    The reading comes from a ``CarlaHeroReader`` (background threads), so ``step`` never blocks.
    mrm: none -> decelerating (ACK received) -> stopped (speed < 0.5 km/h), latched.
    """
    simulated = False

    def __init__(self, host: str = "localhost", port: int = 2000, link: Optional[VehicleCanLink] = None,
                 reader: Optional[CarlaHeroReader] = None):
        self.host, self.port, self.link = host, port, link
        self._own_reader = reader is None
        self.reader = reader if reader is not None else CarlaHeroReader(host, port)
        self.mrm, self.detail = "none", ""
        self.speed_kmh, self.hazards = 0.0, False
        self.x = self.y = 0.0

    def _read(self) -> bool:
        s = self.reader.latest()
        if s is None:
            err = self.reader.error or "connecting"
            self.detail = f"carla_unavailable:{err[:160]}"
            if self.link is not None and self.link.position:
                self.x, self.y = self.link.position["x"], self.link.position["y"]
            return False
        self.speed_kmh, self.x, self.y, self.hazards = s["speed_kmh"], s["x"], s["y"], s["hazards"]
        if self.detail.startswith("carla_unavailable"):
            self.detail = ""
        return True

    def step(self, now_ms: int, accepted_request: str, decision=None) -> VehicleState:
        ok = self._read()
        if self.mrm == "none" and accepted_request == "EVAL_MRM":
            self.mrm, self.detail = "decelerating", "safe_stop_acked_by_vehicle"
        if self.mrm == "decelerating" and ok and self.speed_kmh < 0.5:
            self.mrm = "stopped"
        return self.snapshot()

    def snapshot(self) -> VehicleState:
        return VehicleState(round(self.speed_kmh, 2), self.hazards, self.mrm, self.position(), False,
                            self.detail)

    def position(self) -> dict:
        return {"x": round(self.x, 1), "y": round(self.y, 2)}

    def close(self) -> None:
        if self._own_reader:
            self.reader.close()

# --------------------------------------------------------------------------- ECG
class LoopClock:
    """The ECG module's clock interface (now_ms, sleep_until) on top of the loop's clock."""

    def __init__(self, clock):
        self.clock = clock

    def now_ms(self) -> int:
        return self.clock.now_ms()

    def sleep_until(self, target_ms: int) -> None:
        while self.clock.now_ms() < target_ms:
            remaining = target_ms - self.clock.now_ms()
            time.sleep(min(0.01, remaining / 1000) if self.clock.realtime else 0.0005)


class EcgDetectorSource:
    """The ECG module's ECGSensor as a loop source. Rhythms are synthetic replays (simulated=True);
    ``hardware(port)`` reads the ESP32 + AD8232 board instead (simulated=False)."""
    name, source_id = "ecg", "ecg"

    def __init__(self, clock, rhythm: str = "normal", fs: float = 250.0, streamer=None,
                 simulated: bool = True):
        from src.ecg_sim import ECGSensor, ECGStreamer, RhythmDetector, SwitchableSource, default_library
        self.simulated = simulated
        self.source = None
        if streamer is None:
            self.source = SwitchableSource(default_library(fs), initial=rhythm)
            streamer = ECGStreamer(self.source, fs, clock=LoopClock(clock))
        self.sensor = ECGSensor(streamer, RhythmDetector(fs))
        self.sensor.start()
        self.error: Optional[str] = None

    @classmethod
    def hardware(cls, clock, port: str, fs: float = 250.0) -> "EcgDetectorSource":
        from src.ecg_sim import HardwareStreamer, SerialLineSource
        st = HardwareStreamer(fs, line_source=SerialLineSource(port), clock=LoopClock(clock))
        return cls(clock, fs=fs, streamer=st, simulated=False)

    def set_rhythm(self, rhythm: str) -> None:
        """Switch the replayed rhythm live (scenario markers / demo)."""
        if self.source is None:
            raise RuntimeError("hardware ECG: the rhythm comes from the person")
        self.source.set_label(rhythm)

    def alive(self) -> bool:
        t = self.sensor._thread
        return t is not None and t.is_alive()

    def read(self, now_ms: int) -> Signal:
        return self.sensor.signal(now_ms)

    def close(self) -> None:
        self.sensor.stop()
