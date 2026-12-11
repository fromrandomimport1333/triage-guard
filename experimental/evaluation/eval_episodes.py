"""Per-class evaluation of the integrated gate on randomised episodes (brief gap G6).

    python -m experimental.evaluation.eval_episodes                 # 40 episodes per class, seed 2026
    python -m experimental.evaluation.eval_episodes --n 10 --seed 1 --out results/eval_episodes

What this measures: the real integration loop (gate_loop.GateLoop with CR-01 decide(), the
StableFaceGuard, the watchdog, the voice-check flow, the authenticated CAN exchange and the
simulated vehicle) on scripted sensor streams whose timing, amplitude, quality and faults are
drawn at random per episode. It evaluates the fusion and decision layer under perturbation.
It does NOT measure perception on real faces or real ECG (see the ECG simulator benchmark and
the PhysioNet benchmark for the rhythm expert); every input here is synthetic.

Ground-truth classes (5) and what a correct system does:
  normal          healthy driving with benign blips (glance down, talking, gestures): no request
  responsive      head drop / eyes closed briefly, the driver answers the voice check: no request
  loc_unknown     loss of consciousness, no rhythm alarm, no motor pattern: request, label unknown
  seizure_like    rhythmic motor pattern then incapacity, no answer: request, label seizure_like
  cardiac         dangerous-rhythm score precedes collapse, no answer: request, label cardiac_rhythm
A random 20 % of episodes in every class also lose one sensor (ECG silent, or camera quality
low for part of the event) to test that missing data never becomes normal evidence.

Outputs (in --out): episodes.csv (one row per episode), summary.json (confusion matrices,
sensitivity/specificity of the stop request, latency distributions).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import statistics
import sys
import tempfile
from multiprocessing import Pool

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from experimental.integration import run as runmod  # noqa: E402
from experimental.integration.camera import CamSeg  # noqa: E402
from experimental.integration.scenarios import Scenario  # noqa: E402
from experimental.integration.stubs import Segment  # noqa: E402

CLASSES = ["normal", "responsive", "loc_unknown", "seizure_like", "cardiac"]
EXPECT_REQUEST = {"normal": False, "responsive": False, "loc_unknown": True, "seizure_like": True,
                  "cardiac": True}
# No-event classes: "normal" needs a verified answer (Eq. 1), so without a prompt the gate says
# "unknown"; for them a correct output is any label that is not seizure_like / cardiac_rhythm.
NO_EVENT = ("normal", "unknown")
EXPECT_LABEL = {"normal": "normal", "responsive": "normal", "loc_unknown": "unknown",
                "seizure_like": "seizure_like", "cardiac": "cardiac_rhythm"}
LABELS = ["normal", "seizure_like", "cardiac_rhythm", "unknown"]
DURATION_S = 55.0


def _u(r, a, b):
    return r.uniform(a, b)


def make_episode(cls: str, seed: int):
    """A randomised Scenario for one ground-truth class, plus its onset time and fault tag."""
    r = random.Random(seed)
    onset = _u(r, 6.0, 14.0)
    q = _u(r, 0.80, 1.0)                      # camera quality (normal conditions)
    ecg_q = _u(r, 0.6, 0.95)
    fault = r.random() < 0.20
    fault_kind = r.choice(["ecg_silent", "camera_low_quality"]) if fault else ""
    base_ecg = _u(r, 0.0, 0.35)               # benign rhythm score (sinus, artefacts)
    ecg = [Segment(0.0, base_ecg, ecg_q)]
    cam = [CamSeg(0.0, face_present=True, u_cam=0.0, quality=q)]
    steer = [Segment(0.0, _u(r, 0.0, 0.3), 0.9)]
    voice = "no_response"
    markers = [(onset, f"{cls} onset", None, True)]

    def faint(t0, z_s=0.0, motor=False):
        u1, u2 = _u(r, 0.82, 0.92), _u(r, 0.90, 1.0)
        return [CamSeg(t0, u_cam=u1, quality=q, cues=("HEAD_DROP",), z_s=z_s, motor_onset=motor),
                CamSeg(t0 + _u(r, 0.8, 2.5), u_cam=u2, quality=q, cues=("HEAD_DROP", "EYE_CLOSURE"),
                       z_s=z_s, motor_onset=motor)]

    def hands_off(t0):
        return [Segment(t0 + _u(r, 0.3, 3.0), _u(r, 0.82, 1.0), 0.9)]   # no steering input at all

    if cls == "normal":
        voice = "responded"
        t = onset
        for _ in range(r.randint(1, 3)):     # benign blips: glance down, talking, gesturing
            kind = r.choice(["glance", "talk", "gesture"])
            dur = _u(r, 0.5, 2.5)
            if kind == "glance":
                cam.append(CamSeg(t, u_cam=_u(r, 0.4, 0.75), quality=q, cues=("HEAD_DROP",)))
            elif kind == "talk":
                cam.append(CamSeg(t, u_cam=0.0, quality=q, z_s=_u(r, 0.2, 0.6)))
            else:
                cam.append(CamSeg(t, u_cam=_u(r, 0.0, 0.3), quality=q, z_s=_u(r, 0.3, 0.65)))
            cam.append(CamSeg(t + dur, u_cam=0.0, quality=q))
            t += dur + _u(r, 3.0, 10.0)
    elif cls == "responsive":
        voice = "responded"
        cam += faint(onset)
        cam.append(CamSeg(onset + _u(r, 4.0, 8.0), u_cam=0.0, quality=q))   # recovers
        steer += hands_off(onset)
        steer.append(Segment(onset + _u(r, 6.0, 10.0), _u(r, 0.0, 0.3), 0.9))
    elif cls == "loc_unknown":
        cam += faint(onset)
        steer += hands_off(onset)
    elif cls == "seizure_like":
        z = _u(r, 0.75, 0.95)
        cam.append(CamSeg(onset, u_cam=0.0, quality=q, z_s=z, motor_onset=True))
        cam += faint(onset + _u(r, 1.0, 3.0), z_s=z, motor=True)
        steer += hands_off(onset + 1.0)
    elif cls == "cardiac":
        lead = _u(r, 2.0, 8.0)                # rhythm disturbance precedes the collapse
        ecg.append(Segment(onset, _u(r, 0.75, 1.0), ecg_q, onset=True))
        cam += faint(onset + lead)
        steer += hands_off(onset + lead)
    else:
        raise ValueError(cls)

    if fault_kind == "ecg_silent":   # the ECG stops before the event and never comes back
        t_off = onset - _u(r, 0.5, 3.0)
        ecg = [seg for seg in ecg if seg.t_s < t_off] + [Segment(t_off, silent=True)]
    elif fault_kind == "camera_low_quality":
        t_bad = onset + _u(r, 0.0, 2.0)
        cam.append(CamSeg(t_bad, available=True, quality=0.3, face_present=True))
        cam.append(CamSeg(t_bad + _u(r, 1.0, 3.0), u_cam=0.95, quality=q, cues=("HEAD_DROP", "EYE_CLOSURE"))
                   if EXPECT_REQUEST[cls] else CamSeg(t_bad + 2.0, u_cam=0.0, quality=q))
        cam.sort(key=lambda s: s.t_s)
    sc = Scenario(f"eval_{cls}", f"randomised {cls} episode", cam, ecg, steer, voice, DURATION_S, markers,
                  expect_request=EXPECT_REQUEST[cls])
    return sc, onset, fault_kind


def _run_scenario(sc, run_id: str, run_dir: str) -> str:
    """Run one Scenario through the real loop; returns the telemetry path.
    build_loop() looks scenarios up by name, so the lookup is swapped for this run only."""
    original = runmod.scenarios.build
    runmod.scenarios.build = lambda _name: sc
    try:
        a = runmod.parse(["--scenario", "unresponsive", "--run-dir", run_dir, "--run-id", run_id])
        loop, log, duration = runmod.build_loop(a)
    finally:
        runmod.scenarios.build = original
    loop.run(duration)
    loop.close("duration_elapsed")
    return log.path


def run_episode(job):
    cls, seed, run_dir = job
    sc, onset, fault_kind = make_episode(cls, seed)
    path = _run_scenario(sc, f"{cls}-{seed}", run_dir)
    onset_ms = onset * 1000.0
    first_warn = first_req = None
    label_at_req = None
    labels = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            e = json.loads(line)
            if e["src"] == "voice" and e["kind"] == "stage" and first_warn is None \
                    and e["t_ms"] >= onset_ms - 500:
                first_warn = e["t_ms"]          # the voice check started: the event was detected
                continue
            if e["src"] != "gate" or e["kind"] != "decision":
                continue
            d, t = e["data"], e["t_ms"]
            labels.append(d.get("medical"))
            if d.get("local_warning") and first_warn is None and t >= onset_ms - 500:
                first_warn = t
            if d.get("oem_request") and first_req is None:
                first_req, label_at_req = t, d.get("medical")
    os.remove(path)
    if label_at_req is None:   # no request: the most frequent non-normal label after onset, else normal
        post = [x for x in labels if x and x != "normal"]
        label_at_req = max(set(post), key=post.count) if post else "normal"
    return {"class": cls, "seed": seed, "fault": fault_kind, "onset_s": round(onset, 2),
            "request": first_req is not None, "label": label_at_req,
            "detection_latency_s": round((first_warn - onset_ms) / 1000, 2) if first_warn else "",
            "request_latency_s": round((first_req - onset_ms) / 1000, 2) if first_req else ""}


def dist(xs):
    xs = sorted(xs)
    if not xs:
        return None
    p95 = xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]
    return {"n": len(xs), "median": round(statistics.median(xs), 2), "p95": round(p95, 2),
            "min": round(xs[0], 2), "max": round(xs[-1], 2)}


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / den
    return (round(100 * max(0, c - h), 1), round(100 * min(1, c + h), 1))


def expected_label(cls: str, fault: str) -> str:
    """With the ECG lost, a cardiac event cannot be named: the gate must say unknown (I2)."""
    if cls == "cardiac" and fault == "ecg_silent":
        return "unknown"
    return EXPECT_LABEL[cls]


def _label_ok(x) -> bool:
    exp = expected_label(x["class"], x["fault"])
    if exp == "normal":
        return x["label"] in NO_EVENT
    return x["label"] == exp


def summarize(rows):
    tp = sum(1 for x in rows if EXPECT_REQUEST[x["class"]] and x["request"])
    fn = sum(1 for x in rows if EXPECT_REQUEST[x["class"]] and not x["request"])
    tn = sum(1 for x in rows if not EXPECT_REQUEST[x["class"]] and not x["request"])
    fp = sum(1 for x in rows if not EXPECT_REQUEST[x["class"]] and x["request"])
    conf = {c: {l: 0 for l in LABELS} for c in CLASSES}
    for x in rows:
        conf[x["class"]][x["label"] if x["label"] in LABELS else "unknown"] += 1
    per_class = {}
    for c in CLASSES:
        rs = [x for x in rows if x["class"] == c]
        ok_req = sum(1 for x in rs if x["request"] == EXPECT_REQUEST[c])
        ok_lab = sum(1 for x in rs if _label_ok(x))
        # one-vs-rest on the medical label
        tp_c = ok_lab
        fp_c = sum(1 for x in rows if x["class"] != c and x["label"] == EXPECT_LABEL[c]
                   and EXPECT_LABEL[x["class"]] != EXPECT_LABEL[c])
        neg_c = sum(1 for x in rows if EXPECT_LABEL[x["class"]] != EXPECT_LABEL[c])
        per_class[c] = {
            "n": len(rs), "faults": sum(1 for x in rs if x["fault"]),
            "request_correct": ok_req, "label_correct": ok_lab,
            "label_sensitivity_pct": round(100 * tp_c / len(rs), 1) if rs else None,
            "label_specificity_pct": round(100 * (neg_c - fp_c) / neg_c, 1) if neg_c else None,
            "detection_latency_s": dist([x["detection_latency_s"] for x in rs if x["detection_latency_s"] != ""]),
            "request_latency_s": dist([x["request_latency_s"] for x in rs if x["request_latency_s"] != ""]),
        }
    return {
        "episodes": len(rows),
        "stop_request": {"tp": tp, "fn": fn, "tn": tn, "fp": fp,
                         "sensitivity_pct": round(100 * tp / (tp + fn), 1) if tp + fn else None,
                         "sensitivity_ci95": wilson(tp, tp + fn),
                         "specificity_pct": round(100 * tn / (tn + fp), 1) if tn + fp else None,
                         "specificity_ci95": wilson(tn, tn + fp)},
        "label_confusion": conf,
        "per_class": per_class,
        "faulted_episodes": {"n": sum(1 for x in rows if x["fault"]),
                             "request_correct": sum(1 for x in rows if x["fault"]
                                                    and x["request"] == EXPECT_REQUEST[x["class"]]),
                             "faulted_labelled_normal_while_event": sum(
                                 1 for x in rows if x["fault"] and EXPECT_REQUEST[x["class"]]
                                 and x["label"] == "normal")},
    }


def run_sweep_job(job):
    level, seed, run_dir = job
    sc, onset, _ = make_episode("loc_unknown", seed)
    sc.steering = [seg if seg.t_s == 0.0 else Segment(seg.t_s, level, 0.9) for seg in sc.steering]
    path = _run_scenario(sc, f"sw-{level}-{seed}", run_dir)
    req = False
    with open(path, encoding="utf-8") as f:
        for line in f:
            if '"oem_request":true' in line:
                req = True
                break
    os.remove(path)
    return level, req


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=40, help="episodes per class (default %(default)s)")
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--out", default=os.path.join(ROOT, "results", "eval_episodes"))
    ap.add_argument("--sweep", type=int, default=10, metavar="N",
                    help="evidence-strength sweep: N loss-of-consciousness episodes per hands-off level "
                         "0.50..1.00 (0 = skip; default %(default)s)")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="triage-eval-")
    jobs = [(c, a.seed * 1000 + i * 10 + k, tmp) for k, c in enumerate(CLASSES) for i in range(a.n)]
    with Pool(a.jobs) as pool:
        rows = pool.map(run_episode, jobs, chunksize=4)
    with open(os.path.join(a.out, "episodes.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    s = summarize(rows)
    s["config"] = {"n_per_class": a.n, "seed": a.seed, "duration_s": DURATION_S,
                   "note": "synthetic sensor streams through the real integration loop; not perception on real data"}
    if a.sweep:
        levels = [round(0.50 + 0.05 * i, 2) for i in range(11)]
        sj = [(lv, a.seed * 7 + i, tmp) for lv in levels for i in range(a.sweep)]
        with Pool(a.jobs) as pool:
            res = pool.map(run_sweep_job, sj, chunksize=4)
        s["steering_sweep"] = {str(lv): round(100 * sum(1 for l, q in res if l == lv and q) / a.sweep, 1)
                               for lv in levels}
        print("request rate vs hands-off evidence (loss of consciousness):", s["steering_sweep"])
    with open(os.path.join(a.out, "summary.json"), "w") as f:
        json.dump(s, f, indent=2)
    sr = s["stop_request"]
    print(f"{s['episodes']} episodes. Stop request: sensitivity {sr['sensitivity_pct']} % {sr['sensitivity_ci95']}, "
          f"specificity {sr['specificity_pct']} % {sr['specificity_ci95']} (TP {sr['tp']} FN {sr['fn']} "
          f"TN {sr['tn']} FP {sr['fp']})")
    print("label confusion (rows = truth):", "  ".join(LABELS))
    for c in CLASSES:
        print(f"  {c:<13}", "  ".join(f"{s['label_confusion'][c][l]:>4}" for l in LABELS),
              f"  req latency {s['per_class'][c]['request_latency_s']}")
    print("faulted:", s["faulted_episodes"])
    print(f"wrote {a.out}/episodes.csv and summary.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
