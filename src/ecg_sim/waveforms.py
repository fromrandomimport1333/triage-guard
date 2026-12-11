"""Synthetic ECG-like waveforms for testing the pipeline.

NOT clinical: these are simple Gaussian-sum shapes chosen so that rate, regularity and
amplitude behave like the textbook rhythms. They are labelled as synthetic everywhere.
"""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np

ANOMALOUS = frozenset({"brady", "vt", "vf", "asystole"})
BENIGN = frozenset({"normal", "sinus_tachy", "svt", "af", "normal_pvc"})   # outside the target set K: must NOT alarm
DEFAULT_HR = {"normal": 72.0, "sinus_tachy": 125.0, "brady": 32.0, "vt": 185.0, "svt": 185.0, "af": 95.0, "normal_pvc": 72.0}


@dataclass(frozen=True)
class Annotation:
    start_s: float
    end_s: float
    label: str


@dataclass
class Recording:
    signal: np.ndarray
    fs: float
    annotations: list
    name: str = "recording"
    units: str = "mV"

    @property
    def duration_s(self) -> float:
        return len(self.signal) / self.fs

    def label_at(self, t_s: float) -> str:
        for a in self.annotations:
            if a.start_s <= t_s < a.end_s:
                return a.label
        return "unlabeled"

    def first_onset_s(self, labels=ANOMALOUS):
        for a in self.annotations:
            if a.label in labels:
                return a.start_s
        return None


# normal beat: (offset_s, amplitude_mV, width_s) for P, Q, R, S, T
_NORMAL = [(-0.20, 0.12, 0.025), (-0.03, -0.10, 0.010), (0.0, 1.0, 0.012),
           (0.03, -0.20, 0.012), (0.25, 0.30, 0.050)]
# ventricular-like beat: wide, large, followed by a negative lobe
_WIDE = [(0.0, 1.2, 0.040), (0.09, -0.8, 0.050)]


def _render(beat_times, n, fs, comps, scale=1.0):
    t = np.arange(n) / fs
    x = np.zeros(n)
    for bt in beat_times:
        lo, hi = max(0, int((bt - 0.5) * fs)), min(n, int((bt + 0.7) * fs))
        if hi <= lo:
            continue
        tt = t[lo:hi]
        for off, amp, w in comps:
            x[lo:hi] += amp * np.exp(-0.5 * ((tt - bt - off * scale) / (w * scale)) ** 2)
    return x


def _beat_times(hr, dur_s, rng, hrv):
    times, t = [], rng.uniform(0.2, 0.5)
    while t < dur_s + 0.5:
        times.append(t)
        t += (60.0 / hr) * max(0.5, 1.0 + hrv * rng.standard_normal())
    return times


def _finish(x, fs, rng, noise=0.01, wander=0.05):
    t = np.arange(len(x)) / fs
    return x + wander * np.sin(2 * np.pi * 0.3 * t + rng.uniform(0, 6.28)) \
        + noise * rng.standard_normal(len(x))


def make_segment(label: str, dur_s: float, fs: float, rng, hr: float | None = None):
    n = int(round(dur_s * fs))
    if label in ("normal", "sinus_tachy", "brady"):
        hr = hr or DEFAULT_HR[label]
        k = float(np.clip((60.0 / hr) / 0.85, 0.5, 1.0))      # compress the beat at fast rates
        hrv = 0.04 if label != "brady" else 0.05
        return _finish(_render(_beat_times(hr, dur_s, rng, hrv), n, fs, _NORMAL, k), fs, rng)
    if label == "svt":                                  # fast but NARROW-complex: not VT
        hr = hr or DEFAULT_HR["svt"]
        return _finish(_render(_beat_times(hr, dur_s, rng, 0.01), n, fs, _NORMAL, 0.5), fs, rng)
    if label == "af":                                   # irregularly irregular, normal-width beats
        hr = hr or DEFAULT_HR["af"]
        return _finish(_render(_beat_times(hr, dur_s, rng, 0.30), n, fs, _NORMAL, 0.9), fs, rng)
    if label == "normal_pvc":                           # every 10th beat is a wide ventricular ectopic
        hr = hr or DEFAULT_HR["normal_pvc"]
        bt = _beat_times(hr, dur_s, rng, 0.04)
        norm = [b for i, b in enumerate(bt) if i % 10 != 5]
        pvc = [b for i, b in enumerate(bt) if i % 10 == 5]
        return _finish(_render(norm, n, fs, _NORMAL, 1.0) + _render(pvc, n, fs, _WIDE, 1.0), fs, rng)
    if label == "vt":
        hr = hr or DEFAULT_HR["vt"]
        return _finish(_render(_beat_times(hr, dur_s, rng, 0.01), n, fs, _WIDE, 1.0), fs, rng,
                       noise=0.015)
    if label == "vf":
        t = np.arange(n) / fs
        x = np.zeros(n)
        for _ in range(4):
            f, ph = rng.uniform(3.5, 7.0), rng.uniform(0, 6.28)
            am = 1.0 + 0.5 * np.sin(2 * np.pi * rng.uniform(0.2, 0.6) * t + rng.uniform(0, 6.28))
            x += 0.28 * am * np.sin(2 * np.pi * f * t + ph)
        return _finish(x, fs, rng, noise=0.02, wander=0.03)
    if label == "asystole":
        # electrodes attached, no electrical activity: low noise, NOT a constant line
        return 0.012 * rng.standard_normal(n) + 0.02 * np.sin(
            2 * np.pi * 0.25 * np.arange(n) / fs + rng.uniform(0, 6.28))
    raise ValueError(f"unknown rhythm label: {label}")


def build_recording(segments, fs: float = 250.0, seed: int = 0, name: str = "synthetic"):
    """segments: list of (label, duration_s) or (label, duration_s, {'hr': 80})."""
    rng = np.random.default_rng(seed)
    parts, anns, t0 = [], [], 0.0
    for seg in segments:
        label, dur = seg[0], float(seg[1])
        opts = seg[2] if len(seg) > 2 else {}
        parts.append(make_segment(label, dur, fs, rng, opts.get("hr")))
        anns.append(Annotation(t0, t0 + dur, label))
        t0 += dur
    return Recording(np.concatenate(parts), fs, anns, name=name)
