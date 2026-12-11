"""Integration adapters for the CAN/CARLA module and the ECG module (no CARLA, no hardware)."""
import json
import os
import secrets
import time

import pytest

pytest.importorskip("can")
pytest.importorskip("numpy")

from experimental.integration import team_modules as T  # noqa: E402  (also puts carla_can on sys.path)
from experimental.integration.stubs import SimulatedVehicle  # noqa: E402
from src import can_demo  # noqa: E402

import can  # noqa: E402
import can_link as L  # noqa: E402


class _A:  # minimal Assessment stand-in: the link only reads .request
    def __init__(self, request):
        self.request = request


def _pair():
    v = SimulatedVehicle()
    v.x, v.y = 12.5, -3.25
    return T.local_can_pair(v), v


def _until(pred, link, request, timeout=1.0):
    end = time.monotonic() + timeout
    r = None
    while time.monotonic() < end:
        r = link.exchange(_A(request))
        if pred(r):
            return r
        time.sleep(0.02)
    return r


def test_link_is_up_and_heartbeats_are_accepted():
    link, _ = _pair()
    try:
        r = link.exchange(_A("VERIFY"))
        assert r.sent and r.accepted and r.gateway_request == "VERIFY"
        assert link.node.stops == [] and link.node.rejects == []
    finally:
        link.close()


def test_safe_stop_is_acked_latched_and_carries_position_and_event_id():
    link, _ = _pair()
    try:
        link.set_event("run-ep1")
        r = _until(lambda r: r.gateway_request == "EVAL_MRM", link, "EVAL_MRM")
        assert r.accepted and r.reason == "ack"
        assert link.node.stops == [T.event_id_for("run-ep1")]
        assert link.position == {"x": 12.5, "y": -3.25}
        # latched: later NONE requests do not cancel the stop (invariant I8)
        assert link.exchange(_A("NONE")).gateway_request == "EVAL_MRM"
    finally:
        link.close()


def test_tampered_frame_is_rejected_by_the_vehicle_mac_check():
    link, _ = _pair()
    try:
        link.fault = "tamper"
        for _ in range(5):
            r = link.exchange(_A("NONE"))
            assert not r.accepted and r.gateway_request == "NONE"
        time.sleep(0.1)
        assert link.node.rejects.count("mac") == 5
        assert link.node.stops == []
        link.fault = None                       # attack over: the link recovers (no desync)
        link.set_event("run-ep1")
        r = _until(lambda r: r.gateway_request == "EVAL_MRM", link, "EVAL_MRM")
        assert r.reason == "ack"
    finally:
        link.close()


def test_no_vehicle_means_no_accepted_request():
    channel = f"lonely-{time.time_ns()}"
    link = T.VehicleCanLink(can.Bus(interface="virtual", channel=channel, fd=True), secrets.token_bytes(16))
    try:
        r = link.exchange(_A("EVAL_MRM"))
        assert r.sent and not r.accepted and r.reason == "no_vehicle_status" and r.gateway_request == "NONE"
    finally:
        link.close()


def test_vehicle_decline_is_reported():
    key, channel = secrets.token_bytes(16), f"decl-{time.time_ns()}"
    veh_bus = can.Bus(interface="virtual", channel=channel, fd=True)
    node = L.VehicleNode(veh_bus, key, on_stop=lambda e: None,
                         get_status=lambda: L.VehicleStatus(True, False, True, 0.0, 0.0), verbose=False)
    link = T.VehicleCanLink(can.Bus(interface="virtual", channel=channel, fd=True), key)
    try:
        link.set_event("ep")
        link.exchange(_A("EVAL_MRM"))
        assert node.poll(0.5) == "accepted"
        time.sleep(0.05)
        r = link.exchange(_A("NONE"))
        assert not r.accepted and r.reason == "declined:outside_odd" and r.gateway_request == "NONE"
    finally:
        link.close()
        veh_bus.shutdown()


# ---------------------------------------------------------------- steering polarity (agreed 2026-12-07)
def _steer_signal(values, dt_ms=50):
    it = iter(values)
    src = T.CarlaSteeringSource(read_raw=lambda: next(it))
    s, t = None, 1_000_000
    for _ in values:
        s = src.read(t)
        t += dt_ms
    return s


def test_still_wheel_is_evidence_of_no_input():
    s = _steer_signal([0.0] * 80)               # 4 s, wheel perfectly still
    assert s.available and s.source_id == "vehicle_steering" and s.value >= 0.95


def test_active_steering_is_not_evidence():
    import math
    s = _steer_signal([0.05 * math.sin(i / 3) for i in range(80)])
    assert s.available and s.value <= 0.05


def test_carla_gone_is_unavailable_never_normal():
    s = _steer_signal([0.0] * 40 + [None] * 30)
    assert not s.available and s.value == 0.0


def test_not_enough_history_is_unavailable():
    s = _steer_signal([0.0] * 10)
    assert not s.available


# ---------------------------------------------------------------- end to end
def _run(tmp_path, *args):
    from experimental.integration import run
    out = tmp_path / "summary.json"
    rc = run.main(["--run-dir", str(tmp_path), "--summary-out", str(out), *args])
    assert rc == 0
    return json.loads(out.read_text())


def test_unresponsive_over_vehicle_can_link(tmp_path):
    j = _run(tmp_path, "--scenario", "unresponsive")
    ep = j["summary"]["episodes"][0]
    assert ep["voice"] == "no_response" and "can_accepted" in ep["marks_ms"] and "stopped" in ep["marks_ms"]
    events = [json.loads(x) for x in open(j["telemetry"])]
    start = next(e for e in events if e["kind"] == "run_start")["data"]
    assert start["can_transport"].startswith("can_link:virtual")
    acks = [e for e in events if e["src"] == "can" and e["data"].get("detail") == "ack"]
    assert acks and acks[0]["data"]["id"] == "0x101"


def test_cardiac_with_ecg_detector(tmp_path):
    j = _run(tmp_path, "--scenario", "cardiac_ecg")
    ep = j["summary"]["episodes"][0]
    assert ep["trigger"] == "ecg" and ep["voice"] == "no_response" and "can_accepted" in ep["marks_ms"]
    events = [json.loads(x) for x in open(j["telemetry"])]
    req = next(e for e in events if e["src"] == "gate" and e["data"].get("oem_request"))
    assert req["data"]["medical"] == "cardiac_rhythm"
    ecg = [e for e in events if e["src"] == "ecg"]
    assert not ecg[0]["data"]["available"]                       # warm-up is unavailable, never normal
    alarm = next(e for e in ecg if e["data"]["available"] and e["data"]["value"] >= 0.70)
    switch = next(e for e in events if e["kind"] == "marker" and "VT" in e["data"]["label"])
    assert 0 < alarm["t_ms"] - switch["t_ms"] <= 3000                # ECG module: 1.6 s median


def test_old_can_demo_link_still_selectable(tmp_path):
    j = _run(tmp_path, "--scenario", "unresponsive", "--can", "demo")
    events = [json.loads(x) for x in open(j["telemetry"])]
    assert any(e["src"] == "can" and e["data"]["id"] == f"0x{can_demo.ARBITRATION_ID:03X}" for e in events)


# ---------------------------------------------------------------- slow CARLA never slows the gate (2026-12-08)
class _Vec:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = x, y, z


class _FakeWorld:
    def __init__(self):
        self.frame, self.frozen = 0, False

    def get_snapshot(self):
        if not self.frozen:
            self.frame += 1
        return type("Snap", (), {"frame": self.frame})()


class _FakeHero:
    """Snapshot reads are fast; get_light_state is a slow server call, as on the CARLA PC."""
    def __init__(self, light_delay_s=2.0, speed_ms=10.0, steer=0.0):
        self.light_delay_s, self.speed_ms, self.steer = light_delay_s, speed_ms, steer

    def get_velocity(self):
        return _Vec(self.speed_ms)

    def get_location(self):
        return _Vec(12.5, -3.25)

    def get_control(self):
        return type("Ctl", (), {"steer": self.steer})()

    def get_light_state(self):
        time.sleep(self.light_delay_s)
        return 0x10 | 0x20            # both blinkers = hazards


def _reader(find, **kw):
    r = T.CarlaHeroReader(find=find, start=False)
    r.poll_s, r.retry_s = 0.01, 0.05
    for k, v in kw.items():
        setattr(r, k, v)
    return r.start()


def _wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_slow_carla_server_never_blocks_vehicle_step():
    world, hero = _FakeWorld(), _FakeHero(light_delay_s=2.0)

    def slow_find():
        time.sleep(2.0)               # connecting / get_world on a loaded PC
        return world, hero
    r = _reader(slow_find)
    v = T.CarlaVehicle(reader=r)
    try:
        worst = 0.0
        for _ in range(30):           # 3 s of gate ticks while CARLA is slow
            t = time.perf_counter()
            v.step(0, "NONE")
            worst = max(worst, (time.perf_counter() - t) * 1000)
            time.sleep(0.1)
        assert worst < 20, f"step took {worst:.1f} ms"
        s = v.step(0, "NONE")
        assert s.speed_kmh == 36.0 and s.position == {"x": 12.5, "y": -3.25}
    finally:
        v.reader.close()


def test_hazards_read_in_background():
    r = _reader(lambda: (_FakeWorld(), _FakeHero(light_delay_s=0.05)))
    v = T.CarlaVehicle(reader=r)
    try:
        assert _wait(lambda: v.step(0, "NONE").hazards)
    finally:
        v.reader.close()


def test_no_hero_is_unavailable_then_recovers():
    calls = {"n": 0}
    world, hero = _FakeWorld(), _FakeHero(light_delay_s=0.0, speed_ms=0.0)

    def find():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("no hero vehicle")
        return world, hero
    r = _reader(find)
    v = T.CarlaVehicle(reader=r)
    try:
        s = v.step(0, "NONE")
        assert s.detail.startswith("carla_unavailable")
        assert _wait(lambda: v.step(0, "NONE").detail == "")
        v.step(0, "EVAL_MRM")                     # ACK, car already at 0 km/h
        assert v.step(0, "EVAL_MRM").mrm == "stopped"
    finally:
        v.reader.close()


def test_frozen_carla_frame_is_unavailable_never_normal():
    world = _FakeWorld()
    r = _reader(lambda: (world, _FakeHero(light_delay_s=0.0)), stale_ms=150)
    src = T.CarlaSteeringSource(reader=r)
    try:
        assert _wait(lambda: r.latest() is not None)
        world.frozen = True
        assert _wait(lambda: r.latest() is None)
        assert src._raw() is None
        assert T.CarlaVehicle(reader=r).step(0, "NONE").detail.startswith("carla_unavailable")
    finally:
        r.close()


# ---------------------------------------------------------------- CARLA calls that hold the GIL (2026-12-08)
# CARLA 0.9.15 binds Client(...) and Client.get_world without releasing the GIL. On the CARLA PC
# get_world took ~2 s, so every reconnect froze the whole gate process (Test D: 179 ticks / 50 s).
# usleep through ctypes.PyDLL keeps the GIL, like those bindings.
import ctypes  # noqa: E402
import sys  # noqa: E402

needs_pydll = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GIL-holding sleep via libc")


def _gil_sleep(s):
    ctypes.PyDLL(None).usleep(int(s * 1_000_000))


def _no_hero_gil_find():
    """find() that holds the GIL for 1 s (get_world) and then finds no car, forever."""
    def find():
        _gil_sleep(1.0)
        raise RuntimeError("no hero vehicle")
    return find


def _hero_after_gil_connect():
    world, hero = _FakeWorld(), _FakeHero(light_delay_s=0.0)

    def find():
        _gil_sleep(1.0)
        return world, hero
    return find


def _worst_step_ms(vehicle, seconds=3.0):
    worst, end = 0.0, time.monotonic() + seconds
    while time.monotonic() < end:
        t = time.perf_counter()
        vehicle.step(0, "NONE")
        time.sleep(0.1)                           # one gate tick
        worst = max(worst, (time.perf_counter() - t) * 1000 - 100)
    return worst


@needs_pydll
def test_gil_holding_carla_freezes_in_process_reader():
    """Reproduces the bug: in the same process, a GIL-holding reconnect blocks the gate tick."""
    r = _reader(_no_hero_gil_find())
    v = T.CarlaVehicle(reader=r)
    try:
        assert _worst_step_ms(v) > 500
    finally:
        v.reader.close()


@needs_pydll
def test_isolated_reader_keeps_gate_responsive_while_carla_reconnects():
    r = T.CarlaHeroReader(start=False, isolate=True, find_factory=_no_hero_gil_find)
    r.poll_s, r.retry_s = 0.01, 0.05
    v = T.CarlaVehicle(reader=r.start())
    try:
        assert _worst_step_ms(v) < 50
        detail = v.step(0, "NONE").detail
        assert detail.startswith("carla_unavailable:") and "no hero vehicle" in detail   # full message
        assert "no hero" in (r.error or "")
    finally:
        r.close()
    assert not r._proc.is_alive()


@needs_pydll
def test_isolated_reader_delivers_car_state():
    r = T.CarlaHeroReader(start=False, isolate=True, find_factory=_hero_after_gil_connect)
    r.poll_s = 0.01
    v = T.CarlaVehicle(reader=r.start())
    try:
        assert _wait(lambda: v.step(0, "NONE").detail == "", timeout=10.0)
        s = v.step(0, "NONE")
        assert s.speed_kmh == 36.0 and s.position == {"x": 12.5, "y": -3.25}
        src = T.CarlaSteeringSource(reader=r)
        assert src._raw() == 0.0
    finally:
        r.close()
    assert not r._proc.is_alive()


def test_carla_client_timeout_is_long(monkeypatch):
    """The vehicle module's get_world takes ~2.1 s: a 2 s timeout failed every reconnect (Test D, 2026-12-08)."""
    import types
    seen = {}

    class Client:
        def __init__(self, host, port):
            seen["addr"] = (host, port)

        def set_timeout(self, s):
            seen["timeout"] = s
    monkeypatch.setitem(sys.modules, "carla", types.SimpleNamespace(Client=Client))
    T._carla_connect("localhost", 2000)
    assert seen == {"addr": ("localhost", 2000), "timeout": T.CARLA_TIMEOUT_S} and T.CARLA_TIMEOUT_S >= 10
