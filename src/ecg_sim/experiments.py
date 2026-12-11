"""Reproducible ECG-module experiments: detection latency, false alarms, fault-detection delay.

  python -m src.ecg_sim.experiments --runs 20

Uses the deterministic manual clock, so it runs in seconds and gives identical numbers every time.
Latency here = time from the first anomalous sample to the first alarm, including the chunk period and the
analysis window (no network or sensor-hardware delay). The live run with real hardware adds to it.
SYNTHETIC rhythms: these numbers describe the detector on the simulator, not clinical performance.
"""
from __future__ import annotations
import argparse
import csv
import json
import os
import numpy as np
from .clock import ManualClock
from .detector import RhythmDetector
from .scenarios import all_scenarios
from .sensor import ECGSensor
from .sources import RecordingSource
from .streamer import ECGStreamer

DANGEROUS = ["vt_episode", "vf_episode", "asystole_episode", "brady_episode", "vt_with_mains_hum"]
BENIGN = ["normal", "sinus_tachy", "svt_episode", "af_irregular", "pvc_ectopy", "mains_hum", "motion_artifact"]
FAULTS = {"lead_off": "lead_off", "dropout": "dropout", "noise_burst": "noisy", "stale_timestamps": "stale_timestamp"}


def _run(sc):
    st = ECGStreamer(RecordingSource(sc.recording), sc.recording.fs, faults=sc.faults, clock=ManualClock())
    se = ECGSensor(st, RhythmDetector(sc.recording.fs))
    se.run()
    return se, st


def _stats(v):
    v = np.asarray(v, float)
    return {"n": int(len(v)), "median": float(np.median(v)), "p95": float(np.percentile(v, 95)),
            "min": float(v.min()), "max": float(v.max())} if len(v) else {"n": 0}


def run(runs: int = 20, out_dir: str = "results/ecg_sim"):
    os.makedirs(out_dir, exist_ok=True)
    rows, summary = [], {"runs_per_scenario": runs, "latency_ms": {}, "missed": {}, "false_alarms": {},
                         "benign_alarm_runs": {}, "fault_detect_delay_ms": {}, "fault_false_alarms": {}}
    for name in DANGEROUS:
        lat, missed, fa = [], 0, 0
        for seed in range(runs):
            se, _ = _run(all_scenarios(seed=seed)[name])
            r = se.latency_report()
            ep = r["episodes"][0]
            missed += r["missed"]
            fa += r["false_alarms"]
            if ep["latency_ms"] is not None:
                lat.append(ep["latency_ms"])
            rows.append({"scenario": name, "seed": seed, "latency_ms": ep["latency_ms"]})
        summary["latency_ms"][name] = _stats(lat)
        summary["missed"][name], summary["false_alarms"][name] = missed, fa
    for name in BENIGN:
        bad = 0
        for seed in range(runs):
            se, _ = _run(all_scenarios(seed=seed)[name])
            bad += bool([e for e in se.events if e.kind == "alarm"])
        summary["benign_alarm_runs"][name] = bad
    for name, reason in FAULTS.items():
        delays, fa = [], 0
        for seed in range(runs):
            sc = all_scenarios(seed=seed)[name]
            se, st = _run(sc)
            t_fault = st.t0_ms + sc.faults[0].start_s * 1000
            hit = next((e for e in se.events if e.kind == "unavailable" and e.detail == reason and e.t_ms >= t_fault), None)
            if hit is not None:
                delays.append(hit.t_ms - t_fault)
            fa += len([e for e in se.events if e.kind == "alarm"])
        summary["fault_detect_delay_ms"][name] = _stats(delays)
        summary["fault_false_alarms"][name] = fa
    # how much of the time the sensor is usable under artifacts (honest availability, not just "no false alarms")
    summary["available_fraction"] = {}
    for name in ("normal", "mains_hum", "motion_artifact"):
        fr = []
        for seed in range(runs):
            sc = all_scenarios(seed=seed)[name]
            st = ECGStreamer(RecordingSource(sc.recording), sc.recording.fs, faults=sc.faults, clock=ManualClock())
            det, av, n = RhythmDetector(sc.recording.fs), 0, 0
            for t in st:
                if t.chunk is not None:
                    det.process(t.chunk, t.now_ms)
                e = det.tick(t.now_ms)
                if e is not None and (t.now_ms - st.t0_ms) > 6000:
                    n += 1
                    av += e.available
            fr.append(av / n)
        summary["available_fraction"][name] = _stats(fr)
    with open(os.path.join(out_dir, "latency_runs.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["scenario", "seed", "latency_ms"])
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--out", default="results/ecg_sim")
    a = ap.parse_args(argv)
    s = run(a.runs, a.out)
    print(f"runs per scenario: {s['runs_per_scenario']}\n\nDetection latency (ms), onset -> alarm")
    for k, v in s["latency_ms"].items():
        print(f"  {k:18s} median={v['median']:7.0f}  p95={v['p95']:7.0f}  missed={s['missed'][k]}  false_alarms={s['false_alarms'][k]}")
    print("\nBenign rhythms / artifacts: runs with an alarm (must be 0) ->", s["benign_alarm_runs"])
    print("Sensor available fraction (median):", {k: round(v["median"], 3) for k, v in s["available_fraction"].items()})
    print("\nFault -> 'unavailable' delay (ms)")
    for k, v in s["fault_detect_delay_ms"].items():
        print(f"  {k:18s} median={v['median']:7.0f}  p95={v['p95']:7.0f}  alarms during fault run={s['fault_false_alarms'][k]}")


if __name__ == "__main__":
    main()
