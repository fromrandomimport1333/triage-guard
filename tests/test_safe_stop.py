"""Safe positioning in carla_can/safe_stop.py, tested with a fake `carla` module.

The fake road has lanes with ids 1..N going the same way (1 = leftmost) and lane -1
going the other way; the car's location x is its lane id. CARLA itself is not needed.
"""
import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class LaneType:
    Driving, Shoulder, Parking, Border, Sidewalk = "driving", "shoulder", "parking", "border", "sidewalk"


class Waypoint:
    def __init__(self, road, lane_id):
        self.road, self.lane_id = road, lane_id
        self.lane_type = road.lane_types.get(lane_id, LaneType.Driving)
        self.is_junction = False

    def get_right_lane(self):
        nxt = self.lane_id + 1 if self.lane_id > 0 else None
        if nxt is None or nxt not in self.road.lane_types:
            return None
        return Waypoint(self.road, nxt)

    def previous(self, _d):
        return []


class Road:
    def __init__(self, driving_lanes, right_edge=LaneType.Shoulder):
        self.lane_types = {i: LaneType.Driving for i in range(1, driving_lanes + 1)}
        self.lane_types[-1] = LaneType.Driving  # opposite direction
        if right_edge:
            self.lane_types[driving_lanes + 1] = right_edge

    def get_waypoint(self, loc):
        return Waypoint(self, loc.x)


class Loc:
    def __init__(self, x):
        self.x = x


class Car:
    def __init__(self, road, lane):
        self.road, self.lane, self.speed = road, lane, 10.0
        self.controls = []

    def get_location(self):
        return Loc(self.lane)

    def get_velocity(self):
        return types.SimpleNamespace(x=self.speed, y=0.0, z=0.0)

    def get_world(self):
        return types.SimpleNamespace(get_map=lambda: self.road)

    def set_light_state(self, _s):
        pass

    def set_autopilot(self, *_a):
        pass

    def apply_control(self, c):
        self.controls.append(c)


class TM:
    def __init__(self, car, blocked=False):
        self.car, self.blocked = car, blocked
        self.offset = None
        self.lane_change_calls = 0

    def get_port(self):
        return 8000

    def force_lane_change(self, _v, right):
        assert right is True
        self.lane_change_calls += 1
        if not self.blocked:
            self.car.lane += 1

    def vehicle_percentage_speed_difference(self, _v, pct):
        if pct >= 100:
            self.car.speed = 0.0

    def vehicle_lane_offset(self, _v, off):
        self.offset = off

    def auto_lane_change(self, *_a):
        pass

    def keep_right_rule_percentage(self, *_a):
        pass

    def random_left_lanechange_percentage(self, *_a):
        pass


@pytest.fixture
def ss(monkeypatch):
    fake = types.ModuleType("carla")
    fake.LaneType = LaneType
    fake.VehicleLightState = lambda x: x
    fake.VehicleLightState.LeftBlinker = 1
    fake.VehicleLightState.RightBlinker = 2
    fake.VehicleControl = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "carla", fake)
    monkeypatch.syspath_prepend(str(ROOT / "carla_can"))
    sys.modules.pop("safe_stop", None)
    mod = importlib.import_module("safe_stop")
    monkeypatch.setattr(mod, "RAMP_STEP_S", 0.0)
    monkeypatch.setattr(mod, "LANE_CHANGE_RETRY_S", 0.0)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    yield mod
    sys.modules.pop("safe_stop", None)


def make(ss, road, lane, blocked=False):
    car = Car(road, lane)
    stopper = ss.SafeStop.__new__(ss.SafeStop)
    ss.SafeStop.__init__(stopper, types.SimpleNamespace(get_trafficmanager=lambda p: TM(car, blocked)), car)
    stopper.t_start_ns = ss.time.monotonic_ns()  # set by trigger(); the tests call _run() directly
    return stopper, car


def test_lanes_to_right_counts_same_direction_driving_lanes_only(ss):
    road = Road(3)
    assert ss.lanes_to_right(road.get_waypoint(Loc(1))) == 2
    assert ss.lanes_to_right(road.get_waypoint(Loc(3))) == 0  # shoulder on the right
    assert ss.lanes_to_right(road.get_waypoint(Loc(-1))) == 0  # never cross to the other side


def test_moves_from_left_lane_to_rightmost_then_offsets_toward_shoulder_and_stops(ss):
    stopper, car = make(ss, Road(3), lane=1)
    stopper._run()
    assert car.lane == 3
    assert stopper.position_result == "rightmost_lane"
    assert stopper.lane_changes == 2
    assert stopper.tm.offset == ss.SHOULDER_OFFSET_M
    assert stopper.state == "STOPPED" and stopper.error is None
    assert car.controls[-1]["brake"] == 1.0 and car.controls[-1]["hand_brake"] is True
    assert stopper.t_start_ns <= stopper.t_positioned_ns <= stopper.t_stopped_ns


def test_already_rightmost_does_not_change_lane(ss):
    stopper, car = make(ss, Road(2), lane=2)
    stopper._run()
    assert car.lane == 2 and stopper.position_result == "already_rightmost"
    assert stopper.tm.lane_change_calls == 0


def test_no_shoulder_means_no_offset(ss):
    stopper, _ = make(ss, Road(2, right_edge=LaneType.Sidewalk), lane=2)
    stopper._run()
    assert stopper.tm.offset is None


def test_blocked_lane_change_times_out_and_still_stops_in_lane(ss, monkeypatch):
    monkeypatch.setattr(ss, "POSITION_TIMEOUT_S", 0.05)
    stopper, car = make(ss, Road(3), lane=1, blocked=True)
    stopper._run()
    assert car.lane == 1 and stopper.position_result == "timeout_in_lane"
    assert stopper.tm.offset is None
    assert stopper.state == "STOPPED" and car.controls[-1]["brake"] == 1.0


def test_positioning_fault_still_stops_and_keeps_vehicle_healthy(ss):
    stopper, car = make(ss, Road(3), lane=1)

    def boom(*_a):
        raise RuntimeError("tm gone")

    stopper.tm.force_lane_change = boom
    stopper._run()
    assert stopper.position_result == "error" and "tm gone" in stopper.position_error
    assert stopper.error is None  # positioning is best effort; the stop itself worked
    assert stopper.state == "STOPPED" and car.controls[-1]["brake"] == 1.0
