"""TRIAGE-GUARD: load a lighter CARLA map (default Town04) into the running server.
Usage:  python load_map.py [Town04|Town02|...] [--light]
--light also unloads buildings, foliage, parked cars, props and particles (Opt maps only) to save GPU memory."""
import sys, time, carla
args = [a for a in sys.argv[1:] if not a.startswith("--")]
name = args[0] if args else "Town04"
light = "--light" in sys.argv
c = carla.Client("localhost", 2000); c.set_timeout(120.0)
if light and not name.endswith("_Opt"):
    name += "_Opt"
cur = c.get_world().get_map().name.split("/")[-1]
if cur != name:
    print(f"loading {name} (was {cur}) ...", flush=True)
    w = c.load_world(name)
else:
    w = c.get_world()
if light:
    L = carla.MapLayer
    w.unload_map_layer(L.Buildings | L.Foliage | L.ParkedVehicles | L.Props | L.Particles | L.Decals | L.StreetLights)
    print("unloaded heavy layers", flush=True)
time.sleep(2)
print("map now:", w.get_map().name, "| spawn points:", len(w.get_map().get_spawn_points()), flush=True)
