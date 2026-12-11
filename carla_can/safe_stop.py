"""safe_stop.py - The vehicle module's safe stop for the TRIAGE-GUARD demo (Block 3).

The car decides how to stop; the gate only asks. When trigger() is called:
  1. hazards on (both blinkers)
  2. CARLA's Traffic Manager slows the car to about half the speed limit
     (the lane keeping is not ours: the car does it)
  3. safe positioning: while there is a driving lane on its right (same
     direction), the car is asked to change lane to the right, one lane at a
     time, then it eases toward the shoulder inside the rightmost lane. If
     traffic blocks the change for POSITION_TIMEOUT_S, it stops where it is
     and says so (position_result)
  4. it slows down further in steps; the car never comes to a full stop
     inside a junction: it creeps through the junction first
  5. when the car is almost stopped (or after a time limit), autopilot off,
     full brake + hand brake, hazards stay on

trigger() returns immediately (the stop runs in a thread) and is safe to call
many times: only the first call starts a stop.

Timestamps for the experiments (time.monotonic_ns()):
  t_start_ns       = stop starts
  t_positioned_ns  = car is in the rightmost lane (or positioning gave up)
  t_stopped_ns     = car is held stopped

Test it alone (close manual_control.py first; it spawns its own car):
    python safe_stop.py
"""
import math
import threading
import time

import carla

HAZARDS = carla.VehicleLightState(
    carla.VehicleLightState.LeftBlinker | carla.VehicleLightState.RightBlinker
)

RAMP_PCT = (50, 70, 85, 100)  # % below the speed limit, one step per RAMP_STEP_S
RAMP_STEP_S = 1.0
STOP_SPEED_MS = 0.3           # below this speed the car counts as stopped
MAX_STOP_TIME_S = 20.0        # after the ramp, brake hard anyway after this time

POSITION_PCT = 50             # speed during positioning: lane changes need the car moving
POSITION_TIMEOUT_S = 20.0     # give up on reaching the rightmost lane after this
LANE_CHANGE_RETRY_S = 2.0     # ask the Traffic Manager again if the change has not happened
SHOULDER_OFFSET_M = 0.8       # in the rightmost lane, drive this far right of the lane centre
                              # when the lane on the right is a shoulder/parking/border lane


def _right_driving_lane(wp):
    """The driving lane right of wp going the same way, or None if wp is the rightmost."""
    right = wp.get_right_lane()
    if right is None or right.lane_type != carla.LaneType.Driving:
        return None
    if right.lane_id * wp.lane_id <= 0:  # opposite direction
        return None
    return right


def lanes_to_right(wp) -> int:
    """How many same-direction driving lanes are right of wp (0 = rightmost lane)."""
    n = 0
    while n < 10:
        wp = _right_driving_lane(wp)
        if wp is None:
            break
        n += 1
    return n


def _has_shoulder(wp) -> bool:
    right = wp.get_right_lane()
    if right is None:
        return False
    return right.lane_type in (carla.LaneType.Shoulder, carla.LaneType.Parking,
                               carla.LaneType.Border)


def _speed(vehicle) -> float:
    v = vehicle.get_velocity()
    return math.sqrt(v.x ** 2 + v.y ** 2 + v.z ** 2)


class SafeStop:
    def __init__(self, client, vehicle, tm_port=8000):
        self.vehicle = vehicle
        self.tm = client.get_trafficmanager(tm_port)
        self.state = "IDLE"  # IDLE -> SLOWING -> POSITIONING -> SLOWING -> STOPPED
        self.error = None
        self.t_start_ns = None
        self.t_positioned_ns = None
        self.t_stopped_ns = None
        # how positioning ended: already_rightmost | rightmost_lane | timeout_in_lane | error
        self.position_result = None
        self.lane_changes = 0
        self.position_error = None  # kept apart from error: the car can still stop safely
        self._lock = threading.Lock()

    def trigger(self) -> bool:
        """Start the safe stop. Returns False if one is already running or done."""
        with self._lock:
            if self.state != "IDLE":
                return False
            self.state = "SLOWING"
            self.t_start_ns = time.monotonic_ns()
        threading.Thread(target=self._run, daemon=True).start()
        return True

    @property
    def stop_duration_s(self):
        if self.t_start_ns is None or self.t_stopped_ns is None:
            return None
        return (self.t_stopped_ns - self.t_start_ns) / 1e9

    def _in_junction(self, road_map) -> bool:
        wp = road_map.get_waypoint(self.vehicle.get_location())
        rear = wp.previous(5.0)  # the back of the car may still be in the junction
        return wp.is_junction or any(w.is_junction for w in rear)

    def _position(self, road_map):
        """Move to the rightmost same-direction lane, then ease toward the shoulder."""
        v, tm = self.vehicle, self.tm
        self.state = "POSITIONING"
        tm.vehicle_percentage_speed_difference(v, POSITION_PCT)
        if hasattr(tm, "keep_right_rule_percentage"):
            tm.keep_right_rule_percentage(v, 100)
        if hasattr(tm, "random_left_lanechange_percentage"):
            tm.random_left_lanechange_percentage(v, 0)
        wp = road_map.get_waypoint(v.get_location())
        start_lanes = lanes_to_right(wp)
        if start_lanes == 0:
            self.position_result = "already_rightmost"
        else:
            t0 = time.monotonic()
            last_ask = None
            last_lane = wp.lane_id
            while True:
                wp = road_map.get_waypoint(v.get_location())
                if wp.lane_id != last_lane:
                    self.lane_changes += 1
                    last_lane = wp.lane_id
                    last_ask = None  # ask for the next change right away
                if lanes_to_right(wp) == 0:
                    self.position_result = "rightmost_lane"
                    break
                if time.monotonic() - t0 > POSITION_TIMEOUT_S:
                    self.position_result = "timeout_in_lane"
                    break
                # no lane change inside a junction: wait until we are out of it
                if not wp.is_junction and (last_ask is None
                                           or time.monotonic() - last_ask > LANE_CHANGE_RETRY_S):
                    tm.force_lane_change(v, True)  # True = to the right
                    last_ask = time.monotonic()
                time.sleep(0.1)
        tm.auto_lane_change(v, False)  # from now on stay in this lane
        if self.position_result != "timeout_in_lane" and _has_shoulder(wp) \
                and hasattr(tm, "vehicle_lane_offset"):
            tm.vehicle_lane_offset(v, SHOULDER_OFFSET_M)  # positive = right of centre
        self.t_positioned_ns = time.monotonic_ns()

    def _run(self):
        v = self.vehicle
        try:
            v.set_light_state(HAZARDS)
            v.set_autopilot(True, self.tm.get_port())
            road_map = v.get_world().get_map()
            try:
                self._position(road_map)
            except Exception as exc:  # positioning is best effort: a fault must not block the stop
                self.position_result = "error"
                self.position_error = repr(exc)
                self.tm.auto_lane_change(v, False)
                self.t_positioned_ns = time.monotonic_ns()
            self.state = "SLOWING"
            for pct in RAMP_PCT[1:-1]:  # 70, 85 % below the speed limit
                self.tm.vehicle_percentage_speed_difference(v, pct)
                time.sleep(RAMP_STEP_S)
            # Never come to a full stop inside a junction: creep through it, then
            # do the last step (100 % = stop) once the whole car is clear of it.
            t0 = time.monotonic()
            while time.monotonic() - t0 < MAX_STOP_TIME_S:
                in_junction = self._in_junction(road_map)
                self.tm.vehicle_percentage_speed_difference(
                    v, RAMP_PCT[-2] if in_junction else RAMP_PCT[-1])
                if not in_junction and _speed(v) <= STOP_SPEED_MS:
                    break
                time.sleep(0.1)
        except Exception as exc:  # a fault must still end in a stopped car
            self.error = repr(exc)
        finally:
            try:
                v.set_autopilot(False, self.tm.get_port())
                v.apply_control(carla.VehicleControl(throttle=0.0, brake=1.0, hand_brake=True))
            except Exception as exc:
                self.error = (self.error or "") + " | " + repr(exc)
            self.t_stopped_ns = time.monotonic_ns()
            self.state = "STOPPED"


def _demo():
    client = carla.Client("localhost", 2000)
    client.set_timeout(20.0)
    world = client.get_world()

    bp = world.get_blueprint_library().find("vehicle.mercedes.coupe_2020")
    vehicle = None
    for sp in world.get_map().get_spawn_points():
        vehicle = world.try_spawn_actor(bp, sp)
        if vehicle is not None:
            break
    if vehicle is None:
        raise SystemExit("could not spawn a car (close manual_control.py first)")

    tm = client.get_trafficmanager(8000)
    spectator = world.get_spectator()

    def follow():  # put the server window's camera behind the car
        t = vehicle.get_transform()
        fv = t.get_forward_vector()
        spectator.set_transform(carla.Transform(
            carla.Location(x=t.location.x - 9 * fv.x, y=t.location.y - 9 * fv.y, z=t.location.z + 4.5),
            carla.Rotation(pitch=-15, yaw=t.rotation.yaw)))

    try:
        vehicle.set_autopilot(True, tm.get_port())
        tm.ignore_lights_percentage(vehicle, 100)  # test only: do not stop at red lights
        tm.ignore_signs_percentage(vehicle, 100)
        print("driving on autopilot until cruising speed...")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 40:
            follow()
            kmh = _speed(vehicle) * 3.6
            print(f"  speed {kmh:5.1f} km/h")
            if time.monotonic() - t0 > 6 and kmh > 20:
                break
            time.sleep(0.5)
        else:
            raise SystemExit("the car never reached 20 km/h: this test is not valid")

        stopper = SafeStop(client, vehicle)
        print(">>> TRIGGER safe stop")
        stopper.trigger()
        while stopper.state != "STOPPED":
            follow()
            print(f"  speed {_speed(vehicle) * 3.6:5.1f} km/h  [{stopper.state}]")
            time.sleep(0.5)

        print(f"stopped. speed {_speed(vehicle) * 3.6:.1f} km/h, "
              f"stop took {stopper.stop_duration_s:.1f} s, positioning={stopper.position_result} "
              f"({stopper.lane_changes} lane changes), error={stopper.error}")
        print("holding 5 s so you can see the hazards...")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 5:
            follow()
            time.sleep(0.2)
    finally:
        vehicle.destroy()


if __name__ == "__main__":
    _demo()