"""Where the samples come from: scripted recordings, a live-switchable library, real files."""
from __future__ import annotations
import numpy as np
from .waveforms import Recording, Annotation, build_recording


class RecordingSource:
    """Plays a Recording once, in order. ``read`` returns (samples, truth_label) or None at the end."""

    def __init__(self, recording: Recording):
        self.recording, self.fs, self._i = recording, recording.fs, 0

    def read(self, n: int):
        if self._i >= len(self.recording.signal):
            return None
        a, b = self._i, min(len(self.recording.signal), self._i + n)
        self._i = b
        mid_s = ((a + b) / 2) / self.fs
        return self.recording.signal[a:b], self.recording.label_at(mid_s)

    def truth_onset_ms(self, t0_ms: int, labels=None):
        s = self.recording.first_onset_s() if labels is None else self.recording.first_onset_s(labels)
        return None if s is None else int(t0_ms + s * 1000)


class SwitchableSource:
    """Several looping recordings; the rhythm can be switched live (for the one-take demo)."""

    def __init__(self, library: dict, initial: str = "normal"):
        fs = {r.fs for r in library.values()}
        if len(fs) != 1:
            raise ValueError("all recordings in the library must share one sampling rate")
        self.library, self.fs, self.label = library, fs.pop(), initial
        self._pos = {k: 0 for k in library}

    def set_label(self, label: str) -> None:
        if label not in self.library:
            raise KeyError(label)
        self.label = label

    def read(self, n: int):
        sig = self.library[self.label].signal
        p = self._pos[self.label]
        idx = (np.arange(n) + p) % len(sig)
        self._pos[self.label] = int((p + n) % len(sig))
        return sig[idx], self.label


def default_library(fs: float = 250.0, seed: int = 0, dur_s: float = 120.0) -> dict:
    labels = ["normal", "sinus_tachy", "brady", "vt", "vf", "asystole"]
    return {lab: build_recording([(lab, dur_s)], fs=fs, seed=seed + i, name=lab)
            for i, lab in enumerate(labels)}


def scipy_excerpt() -> Recording:
    """5 min of a REAL recording (MIT-BIH record 208 excerpt shipped with scipy, 360 Hz).
    It has ectopic beats, so it is a good realism check for false alarms. Needs `pooch`."""
    from scipy.datasets import electrocardiogram
    x = np.asarray(electrocardiogram(), dtype=float)
    return Recording(x, 360.0, [Annotation(0, len(x) / 360.0, "normal")], name="mitdb208_excerpt")


_RHYTHM_MAP = {"(N": "normal", "(SBR": "normal", "(B": "normal", "(T": "normal", "(SVTA": "sinus_tachy",
               "(VT": "vt", "(VFL": "vf", "(VF": "vf", "(ASYS": "asystole", "(BRAD": "brady"}


def load_wfdb(record: str, pn_dir: str | None = None, channel: int = 0,
              start_s: float = 0.0, dur_s: float | None = None, ann_ext: str = "atr") -> Recording:
    """Load a PhysioNet record (local path, or ``pn_dir='mitdb'`` to download) as a Recording.
    Rhythm annotations ('(VT', '(VF', '(N', ...) become labels; others become 'other'."""
    import wfdb
    import warnings
    # legacy names work on every wfdb version (3.x-5.x); 5.x only warns that they are deprecated
    warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"wfdb.*|src\.ecg_sim.*")
    rec = wfdb.rdrecord(record, pn_dir=pn_dir, channels=[channel])
    fs = float(rec.fs)
    sig = rec.p_signal[:, 0]
    a0 = int(start_s * fs)
    a1 = len(sig) if dur_s is None else min(len(sig), a0 + int(dur_s * fs))
    sig = sig[a0:a1]
    anns = []
    try:
        ann = wfdb.rdann(record, ann_ext, pn_dir=pn_dir)
        marks = [(s, a) for s, a in zip(ann.sample, ann.aux_note) if a]
    except Exception:
        marks = []
    if marks:
        pts = [(max(0, s - a0), _RHYTHM_MAP.get(a.strip("\x00"), "other")) for s, a in marks]
        pts = [(s, lab) for s, lab in pts if s < len(sig)] or [(0, "other")]
        if pts[0][0] > 0:
            pts.insert(0, (0, "other"))
        for (s, lab), nxt in zip(pts, pts[1:] + [(len(sig), None)]):
            anns.append(Annotation(s / fs, nxt[0] / fs, lab))
    else:
        anns = [Annotation(0.0, len(sig) / fs, "other")]
    return Recording(sig, fs, anns, name=f"{pn_dir or ''}/{record}".strip("/"), units=rec.units[0])
