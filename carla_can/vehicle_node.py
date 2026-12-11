"""vehicle_node.py - The vehicle module's vehicle node: secured CAN link -> safe stop in CARLA.

    python vehicle_node.py            spawns its own car on autopilot and waits for requests
    python vehicle_node.py --hero     attaches to the manual_control.py car instead

Needs: the CARLA server running, a CAN key (python can_link.py genkey), and
pip install "python-can>=4.3" cryptography msgpack

What it does
  * every valid SAFE_STOP request starts SafeStop (once) and is answered with an ACK
  * a request while the vehicle is not capable / outside its domain / unhealthy is
    declined and the car does not stop
  * every rejected frame is printed live with its reason (replay, crc, mac, stale, ...)
  * the vehicle status (with x, y) goes back to the gate 5 times a second
  * every event is written to logs/vehicle_<time>.csv  (monotonic ns, kind, detail)

Known limit of --hero: manual_control.py re-applies the keyboard every frame, so
the keyboard can fight the stop. Use the default (own car) until drive.py exists.
"""
import argparse
import os
import time

import carla

import can_link as L
from safe_stop import SafeStop


def find_hero(world):
    for actor in world.get_actors().filter("vehicle.*"):
        if actor.attributes.get("role_name") == "hero":
            return actor
    return None


def spawn_demo_car(world):
    bp = world.get_blueprint_library().find("vehicle.mercedes.coupe_2020")
    for sp in world.get_map().get_spawn_points():
        car = world.try_spawn_actor(bp, sp)
        if car is not None:
            return car
    raise SystemExit("could not spawn a car (close manual_control.py first)")


def ms(ns):
    return f"{ns / 1e6:.1f} ms"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hero", action="store_true", help="use the manual_control.py car")
    args = ap.parse_args()

    key = L.load_key()
    client = carla.Client("localhost", 2000)
    client.set_timeout(10.0)
    world = client.get_world()
    tm = client.get_trafficmanager(8000)

    spawned = None
    if args.hero:
        vehicle = find_hero(world)
        if vehicle is None:
            raise SystemExit("no 'hero' car found: start manual_control.py first")
        print("attached to the hero car (the keyboard can fight the stop, see the notes)")
    else:
        vehicle = spawned = spawn_demo_car(world)
        vehicle.set_autopilot(True, tm.get_port())
        tm.ignore_lights_percentage(vehicle, 100)
        tm.ignore_signs_percentage(vehicle, 100)
        print("spawned a demo car on autopilot")

    stopper = SafeStop(client, vehicle)

    def get_status():
        try:
            loc = vehicle.get_location()
            alive = vehicle.is_alive
            return L.VehicleStatus(capable=alive, in_odd=True,
                                   healthy=alive and stopper.error is None,
                                   x=loc.x, y=loc.y)
        except Exception:  # CARLA gone: never report a healthy car
            return L.VehicleStatus(False, False, False, 0.0, 0.0)

    os.makedirs("logs", exist_ok=True)
    log_path = os.path.join("logs", time.strftime("vehicle_%Y%m%d_%H%M%S.csv"))
    bus = L.open_bus()
    node = L.VehicleNode(bus, key, on_stop=lambda event_id: stopper.trigger(),
                         get_status=get_status, log_path=log_path)

    spectator = world.get_spectator()

    def follow():
        t = vehicle.get_transform()
        fv = t.get_forward_vector()
        spectator.set_transform(carla.Transform(
            carla.Location(x=t.location.x - 9 * fv.x, y=t.location.y - 9 * fv.y,
                           z=t.location.z + 4.5),
            carla.Rotation(pitch=-15, yaw=t.rotation.yaw)))

    print(f"waiting for requests on CAN. log: {log_path}  (Ctrl+C to stop)")
    reported = False
    last_status = 0.0
    names = {L.CMD_NONE: "NONE", L.CMD_VERIFY: "VERIFY", L.CMD_SAFE_STOP: "SAFE_STOP"}
    last_cmd = L.CMD_NONE
    try:
        while True:
            node.poll(0.05)
            cmd = node.command()  # falls back to NONE after 300 ms of silence
            if cmd != last_cmd:
                node.log("command", f"{names.get(last_cmd, last_cmd)} -> {names.get(cmd, cmd)}")
                last_cmd = cmd
            now = time.monotonic()
            if now - last_status > 0.2:
                node.send_status()
                if spawned is not None:
                    follow()
                last_status = now
            if stopper.state == "STOPPED" and not reported:
                reported = True
                text = (f"request received -> accepted {ms(node.t_accept_ns - node.t_rx_ns)}, "
                        f"accepted -> stop starts {ms(stopper.t_start_ns - node.t_accept_ns)}, "
                        f"stop starts -> stopped {ms(stopper.t_stopped_ns - stopper.t_start_ns)}")
                node.log("timestamps", text)
                node.log("positioning", f"{stopper.position_result}, {stopper.lane_changes} lane change(s)"
                         + (f", error {stopper.position_error}" if stopper.position_error else ""))
                print(f"positioning: {stopper.position_result} ({stopper.lane_changes} lane changes)")
    except KeyboardInterrupt:
        pass
    finally:
        bus.shutdown()
        if spawned is not None:
            spawned.destroy()


if __name__ == "__main__":
    main()
