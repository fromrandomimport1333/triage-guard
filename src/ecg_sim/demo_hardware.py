"""Hardware path demo.

  python -m src.ecg_sim.demo_hardware --emulate vt_episode          # no hardware: an emulated ESP32 on a thread
  python -m src.ecg_sim.demo_hardware --emulate vt_episode --drop 15 --corrupt 23    # damaged serial link
  python -m src.ecg_sim.demo_hardware --port COM5                   # the real board (Windows); /dev/ttyUSB0 on Linux

Needs `pip install pyserial` only for --port. Wait ~6 s for warm-up before judging the output.
"""
from __future__ import annotations
import argparse
import queue
import threading
import time
from .clock import MonotonicClock
from .detector import RhythmDetector
from .hardware import HardwareStreamer, SerialLineSource, emulate_device
from .scenarios import all_scenarios
from .sensor import ECGSensor


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--port")
    g.add_argument("--emulate", metavar="SCENARIO")
    ap.add_argument("--speed", type=float, default=1.0, help="emulation only")
    ap.add_argument("--drop", type=int); ap.add_argument("--corrupt", type=int)
    ap.add_argument("--fs", type=float, default=250.0)
    ap.add_argument("--min-qrs-mv", type=float, default=0.25, help="about a quarter of your R-wave height, in mV")
    a = ap.parse_args(argv)
    clock = MonotonicClock(a.speed if a.emulate else 1.0)
    if a.port:
        st = HardwareStreamer(a.fs, clock=clock, line_source=SerialLineSource(a.port))
    else:
        sc = all_scenarios(a.fs)[a.emulate]
        lines = emulate_device(sc.recording, drop_every=a.drop, corrupt_every=a.corrupt,
                               lead_off_spans=[(f.start_s, f.start_s + f.duration_s) for f in sc.faults if f.kind == "flat_lead"])
        q: queue.Queue = queue.Queue()
        st = HardwareStreamer(a.fs, clock=clock, line_source=lambda: q.get(timeout=0.2) if True else None)

        def device():
            t0 = clock.now_ms()
            for t, line in lines:
                clock.sleep_until(t0 + int(t * 1000) + 40)           # 40 ms link delay
                q.put(line)
        threading.Thread(target=device, daemon=True).start()
        print(f"emulating an ESP32 playing '{sc.name}': {sc.note}")
    sensor = ECGSensor(st, RhythmDetector(a.fs, min_qrs_amp=a.min_qrs_mv))
    last = [0]

    def on_tick(tick, est):
        if tick.now_ms - last[0] < 1000:
            return
        last[0] = tick.now_ms
        sig = sensor.signal(tick.now_ms)
        e = sensor.det.latest
        print(f"t={(tick.now_ms - st.t0_ms) / 1000:6.1f}s ecg={'OK ' if sig.available else 'N/A'} "
              f"reason={(e.reason if e else '-'):15s} hr={(round(e.hr_bpm) if e and e.hr_bpm else '-')!s:>4} "
              f"score={sig.value:4.2f} q={sig.quality:4.2f} onset={sig.onset_ms}  link={st.stats}")
    try:
        sensor.run(on_tick=on_tick)
    except KeyboardInterrupt:
        st.stop()
    print("\nevents:", [(e.kind, e.detail) for e in sensor.events if e.detail != "warmup"][:12])


if __name__ == "__main__":
    main()
