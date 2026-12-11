"""Run the ECG sensor from the command line.

  python -m src.ecg_sim.demo --list
  python -m src.ecg_sim.demo --scenario vt_episode            # real time (60 s)
  python -m src.ecg_sim.demo --scenario vt_episode --speed 10 # 10x faster, for development
  python -m src.ecg_sim.demo --live                           # type a letter + Enter to change the rhythm
        n normal   t sinus tachy (must NOT alarm)   b brady   v VT   f VF   a asystole
        L lead off  D dropout  X noise burst  S stale timestamps   c clear the fault   q quit
"""
from __future__ import annotations
import argparse
import sys
import threading
from .clock import MonotonicClock
from .detector import RhythmDetector
from .scenarios import all_scenarios
from .sensor import ECGSensor
from .sources import RecordingSource, SwitchableSource, default_library
from .streamer import ECGStreamer

RHYTHM_KEYS = {"n": "normal", "t": "sinus_tachy", "b": "brady", "v": "vt", "f": "vf", "a": "asystole"}
FAULT_KEYS = {"L": "flat_lead", "D": "dropout", "X": "noise_burst", "S": "stale_timestamp"}


def _printer(streamer, every_ms=1000):
    state = {"last": -10**9}

    def on_tick(tick, est):
        if tick.now_ms - state["last"] < every_ms:
            return
        state["last"] = tick.now_ms
        sig = on_tick.sensor.signal(tick.now_ms)
        e = on_tick.sensor.det.latest
        t = (tick.now_ms - streamer.t0_ms) / 1000
        hr = f"{e.hr_bpm:5.0f}" if e and e.hr_bpm else "    -"
        status = "OK " if sig.available else "N/A"
        print(f"t={t:6.1f}s truth={tick.truth_label:11s} ecg={status} reason={(e.reason if e else '-'):15s} "
              f"hr={hr} score={sig.value:4.2f} q={sig.quality:4.2f} onset={sig.onset_ms}")
    return on_tick


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--fs", type=float, default=250.0)
    ap.add_argument("--events-out", help="write the event log (JSON lines) here")
    a = ap.parse_args(argv)
    scs = all_scenarios(a.fs)
    if a.list:
        for k, v in scs.items():
            print(f"{k:18s} {v.recording.duration_s:5.0f}s  {v.note}")
        return 0
    clock = MonotonicClock(a.speed)
    det = RhythmDetector(a.fs)
    if a.live:
        src = SwitchableSource(default_library(a.fs))
        st = ECGStreamer(src, a.fs, clock=clock)
        sensor = ECGSensor(st, det)

        def keys():
            for line in sys.stdin:
                k = line.strip()
                if k in RHYTHM_KEYS:
                    src.set_label(RHYTHM_KEYS[k]); print(f">>> rhythm -> {RHYTHM_KEYS[k]}")
                elif k in FAULT_KEYS:
                    st.set_live_fault(FAULT_KEYS[k]); print(f">>> fault  -> {FAULT_KEYS[k]}")
                elif k == "c":
                    st.set_live_fault(None); print(">>> fault cleared")
                elif k == "q":
                    st.stop(); return
        threading.Thread(target=keys, daemon=True).start()
    else:
        sc = scs[a.scenario or "vt_episode"]
        st = ECGStreamer(RecordingSource(sc.recording), a.fs, faults=sc.faults, clock=clock)
        sensor = ECGSensor(st, det)
        print(f"scenario: {sc.name}. {sc.note}")
    cb = _printer(st)
    cb.sensor = sensor
    sensor.run(on_tick=cb)
    print("\nlatency report:", sensor.latency_report())
    if a.events_out:
        sensor.save_events(a.events_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
