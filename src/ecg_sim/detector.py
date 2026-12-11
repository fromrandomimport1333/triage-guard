"""Streaming dangerous-rhythm detector (rules + signal-quality gate).

Output convention (shared with the gate):
    Signal('ecg', value=dangerous-rhythm score in [0, 1], quality in [0, 1], at_ms, available, onset_ms)
The score is a MEDICAL LABEL input only: it shapes the warning / notification and never triggers the car.
A sensor problem (dropout, flat lead, noise, stale data, warm-up) is ALWAYS reported as
available=False, never as a calm rhythm.

Honest limits: rate/regularity rules cannot separate VT from fast supraventricular rhythms, and the
thresholds are engineering placeholders, not clinically validated. See README.md.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi, find_peaks, iirnotch, tf2sos
from src.triage_guard_cr01 import Signal


@dataclass
class Estimate:
    time_ms: int
    score: float = 0.0
    quality: float = 0.0
    available: bool = False
    reason: str = "no_data"
    hr_bpm: float | None = None
    parts: dict = field(default_factory=dict)
    qrs_ratio: float | None = None      # recent QRS width / this wearer's normal QRS width (None = unknown)


OCC_LO, OCC_HI = 0.40, 0.55   # fraction of a 4 s window that is 'busy' (VT/VF busy, normal sparse)


def _clip01(x):
    return float(np.clip(x, 0.0, 1.0))


class RhythmDetector:
    def __init__(self, fs: float, *, source_id: str = "ecg", band=(3.0, 25.0), window_s: float = 8.0,
                 warmup_s: float = 4.0, update_s: float = 0.5, min_qrs_amp: float = 0.25,
                 min_quality: float = 0.55, alarm_cut: float = 0.70, release_cut: float = 0.50,
                 dropout_ms: int = 1000, max_age_ms: int = 1500, hf_from_hz: float = 60.0,
                 mains_hz: float | None = 50.0, rewarm_s: float = 2.5,
                 require_wide_qrs: bool = True, wide_ratio: float = 1.3, onset_hold_ms: int = 3000,
                 max_bridge_chunks: int = 2, lossy_fraction: float = 0.15, lossy_hard_gaps: int = 2,
                 lossy_window_ms: int = 10_000):
        self.fs, self.source_id = float(fs), source_id
        self.window_s, self.warmup_s, self.update_ms = window_s, warmup_s, int(update_s * 1000)
        self.min_qrs_amp = min_qrs_amp
        self.floor_sq = (min_qrs_amp / 4.0) ** 2
        self._recent: list[float] = []
        self.min_quality, self.alarm_cut, self.release_cut = min_quality, alarm_cut, release_cut
        self.dropout_ms, self.max_age_ms, self.hf_from_hz = dropout_ms, max_age_ms, hf_from_hz
        self._sos = butter(2, band, btype="bandpass", fs=fs, output="sos")
        hf_from = min(hf_from_hz, 0.7 * fs / 2.0)             # keep the high-pass below Nyquist
        self._hf_sos = butter(2, hf_from, btype="highpass", fs=fs, output="sos")
        self.hf_window_s = 2.0
        self.rewarm_s, self.require_wide_qrs, self.wide_ratio = rewarm_s, require_wide_qrs, wide_ratio
        self.onset_hold_ms, self._below_since = onset_hold_ms, None
        self.max_bridge_chunks, self.lossy_window_ms = max_bridge_chunks, lossy_window_ms
        self.lossy_fraction, self.lossy_hard_gaps = lossy_fraction, lossy_hard_gaps
        self._gap_log: list[tuple] = []         # (recv_ms, chunks_lost, was_hard_reset)
        self._chunk_ms = 100.0
        # mains notch (50 Hz in Tunisia, 60 Hz in US data) and its 2nd harmonic: hobby ECGs pick this up constantly
        self._notch_sos = None
        if mains_hz:
            secs = [tf2sos(*iirnotch(f0, 30.0, fs)) for f0 in (mains_hz, 2 * mains_hz) if f0 < 0.9 * fs / 2.0]
            self._notch_sos = np.vstack(secs) if secs else None
        self._wid_hist: list[float] = []
        self._ref_hist: list[float] = []
        self._last_recv_ms: int | None = None
        self._last_seq: int | None = None
        self._last_est_ms = -10**12
        self.latest: Estimate | None = None
        self._onset: int | None = None
        self._lead_off = False
        self._stale = False
        self._reset()

    # ---------------------------------------------------------------- buffers
    def _reset(self, hard: bool = True):
        """Forget the signal buffers. ``hard`` (data gap, lead-off, stale) also restarts the filters and the
        noise history; a ``soft`` reset (noise burst) keeps the filters running, so recovery is faster."""
        if hard:
            self._hf: list = []                 # (n_samples, mean_square) of the >60 Hz component
            self._hf_zi = None
            self._hf_skip = int(0.5 * self.fs)   # ignore the filters' start-up transient
            self._zi = None
            self._notch_zi = None
            self._warm_need_s, self._settle_s = self.warmup_s, 1.0
        else:
            self._warm_need_s, self._settle_s = self.rewarm_s, 0.0
        self._raw = np.zeros(0)
        self._filt = np.zeros(0)
        self._since_reset = 0
        self._onset = None
        self._below_since = None
        self._recent = []

    def _append(self, samples):
        if self._notch_sos is not None:
            if self._notch_zi is None:
                self._notch_zi = sosfilt_zi(self._notch_sos) * float(samples[0])
            samples, self._notch_zi = sosfilt(self._notch_sos, samples, zi=self._notch_zi)
        if self._zi is None:
            self._zi = sosfilt_zi(self._sos) * float(samples[0])
        y, self._zi = sosfilt(self._sos, samples, zi=self._zi)
        keep = int(self.window_s * self.fs) + 1
        self._raw = np.concatenate([self._raw, samples])[-keep:]
        self._filt = np.concatenate([self._filt, y])[-keep:]
        self._since_reset += len(samples)
        # high-frequency noise monitor (time domain: reacts within one chunk, unlike a windowed spectrum)
        if self._hf_zi is None:
            self._hf_zi = sosfilt_zi(self._hf_sos) * float(samples[0])
        h, self._hf_zi = sosfilt(self._hf_sos, samples, zi=self._hf_zi)
        if self._hf_skip > 0:
            self._hf_skip -= len(samples)
        else:
            self._hf.append((len(samples), float(np.mean(h ** 2))))
        keep_n, tot = int(self.hf_window_s * self.fs), 0
        for i in range(len(self._hf) - 1, -1, -1):
            tot += self._hf[i][0]
            if tot >= keep_n:
                self._hf = self._hf[i:]
                break

    # ---------------------------------------------------------------- inputs
    def process(self, chunk, recv_ms: int):
        """Feed one chunk as received at ``recv_ms``. Returns nothing; call tick() for estimates."""
        self._last_recv_ms = recv_ms
        missing = 0 if self._last_seq is None else chunk.seq - self._last_seq - 1
        if missing > 0:
            self._chunk_ms = len(chunk.samples) / self.fs * 1000.0
            if missing <= self.max_bridge_chunks and len(self._raw) and not self._lead_off:
                # a short loss (<= 200 ms) is bridged by holding the last value, so one lost line does not cost
                # 4 s of warm-up. A high loss RATE is reported as 'lossy_link' (see _analyze): never hidden.
                self._gap_log.append((recv_ms, missing, False))
                self._append(np.full(missing * len(chunk.samples), self._raw[-1]))
            else:
                self._gap_log.append((recv_ms, missing, True))
                self._reset()                               # long loss: do not stitch across it
        self._last_seq = chunk.seq
        if recv_ms - chunk.t_ms > self.max_age_ms:          # stale / replayed timestamps
            self._stale = True
            self._reset()
            return
        self._stale = False
        if chunk.lead_off:
            self._lead_off = True
            self._reset()
            return
        self._lead_off = False
        self._append(np.asarray(chunk.samples, dtype=float))

    def tick(self, now_ms: int):
        """Call regularly (every chunk period, even when nothing arrived). Returns Estimate or None."""
        if now_ms - self._last_est_ms < self.update_ms:
            return None
        self._last_est_ms = now_ms
        self.latest = self._analyze(now_ms)
        e = self.latest
        # One alarm EPISODE per abnormal rhythm: onset_ms is the first crossing and survives short dips, so the
        # gate's "rhythm led motor" comparison is not reset mid-episode. Sensor loss always ends the episode.
        if e.available and e.score >= self.alarm_cut:
            if self._onset is None:
                self._onset = now_ms
            self._below_since = None
        elif not e.available:
            self._onset, self._below_since = None, None
        elif e.score < self.release_cut and self._onset is not None:
            self._below_since = self._below_since if self._below_since is not None else now_ms
            if now_ms - self._below_since >= self.onset_hold_ms:
                self._onset, self._below_since = None, None
        else:
            self._below_since = None
        return e

    @property
    def alarm_active(self) -> bool:
        """True from the first threshold crossing until the rhythm has stayed normal for ``onset_hold_ms``."""
        return self._onset is not None

    # ---------------------------------------------------------------- analysis
    def _unavailable(self, now_ms, reason, quality=0.0):
        return Estimate(now_ms, 0.0, quality, False, reason)

    def _analyze(self, now_ms: int) -> Estimate:
        fs = self.fs
        if self._last_recv_ms is None or now_ms - self._last_recv_ms > self.dropout_ms:
            return self._unavailable(now_ms, "dropout")
        if self._stale:
            return self._unavailable(now_ms, "stale_timestamp")
        if self._lead_off:
            return self._unavailable(now_ms, "lead_off")
        self._gap_log = [g for g in self._gap_log if now_ms - g[0] <= self.lossy_window_ms]
        bridged = sum(g[1] for g in self._gap_log if not g[2])
        hard = sum(1 for g in self._gap_log if g[2])
        window_chunks = self.lossy_window_ms / self._chunk_ms
        if bridged / window_chunks >= self.lossy_fraction or hard >= self.lossy_hard_gaps:
            return self._unavailable(now_ms, "lossy_link")
        # ---- signal quality: high-frequency noise first (so noise can never look like a rhythm)
        n_hf = sum(n for n, _ in self._hf)
        hf_rms = float(np.sqrt(sum(n * m for n, m in self._hf) / n_hf)) if n_hf else 0.0
        quality = _clip01(1.0 - hf_rms / (0.5 * self.min_qrs_amp))
        if quality < self.min_quality:
            self._reset(hard=False)            # do not keep, or learn from, noisy samples: re-warm on clean data
            return self._unavailable(now_ms, "noisy", quality)
        settle = int(self._settle_s * fs)
        if self._since_reset < int(self._warm_need_s * fs):
            return self._unavailable(now_ms, "warmup", quality)
        raw = self._raw[-min(len(self._raw), self._since_reset - settle):]
        filt = self._filt[-len(raw):]
        if np.std(self._raw[-int(fs):]) < 1e-4:
            return self._unavailable(now_ms, "flat_lead")
        r4 = raw[-int(4 * fs):]
        if float(np.mean(r4 == r4.max()) + np.mean(r4 == r4.min())) > 0.03:
            self._reset(hard=False)
            return self._unavailable(now_ms, "clipping", 0.0)

        # ---- amplitude reference (what a normal beat looks like for this wearer)
        w = max(1, int(0.1 * fs))
        c = np.cumsum(np.insert(filt ** 2, 0, 0.0))
        sm = np.empty(len(filt))
        sm[w - 1:] = (c[w:] - c[:-w]) / w
        sm[:w - 1] = sm[w - 1]
        win_p = float(np.percentile(sm, 98))
        ref = float(np.median(self._ref_hist[-40:])) if self._ref_hist else None
        if (ref is None and win_p >= self.floor_sq) or (ref is not None and win_p >= 0.25 * ref):
            self._ref_hist.append(win_p)
            ref = float(np.median(self._ref_hist[-40:]))
        if ref is None:
            return self._unavailable(now_ms, "no_reference", quality)

        # ---- beats, rate, pauses
        peaks, _ = find_peaks(sm, height=0.25 * ref, distance=max(1, int(0.2 * fs)))
        hr = None
        if len(peaks) >= 3:
            hr = 60.0 / float(np.median(np.diff(peaks)[-4:]) / fs)
        gap = (len(sm) - 1 - peaks[-1]) / fs if len(peaks) else len(sm) / fs
        s_asys = _clip01((gap - 1.5) / 2.5)                              # 0.7 at about 3.3 s without a beat
        s_brady = _clip01((44.0 - hr) / 14.0) if hr is not None else 0.0   # 0.7 at about 34 bpm
        s_tachy = _clip01((hr - 145.0) / 45.0) if (hr is not None and len(peaks) >= 4) else 0.0

        # ---- QRS width relative to this wearer's normal beat: a fast NARROW rhythm is not VT (paper: rate alone is not VT)
        qrs_ratio, s_tachy_narrow = None, 0.0
        if len(peaks) >= 3:
            wd = self._qrs_widths_ms(filt, peaks)
            if len(wd) >= 3:
                recent_w = float(np.median(wd[-4:]))
                ref_w = float(np.median(self._wid_hist[-40:])) if self._wid_hist else None
                if ref_w is not None:
                    qrs_ratio = recent_w / ref_w
                calm_rate = hr is not None and 45.0 <= hr <= 115.0
                consistent = ref_w is None or max(wd[-4:]) <= 1.25 * ref_w     # never learn from wide beats
                if calm_rate and consistent and self._recent_ok_to_learn(s_asys, s_brady, s_tachy):
                    self._wid_hist.append(float(np.median(wd)))
        if self.require_wide_qrs and s_tachy > 0 and qrs_ratio is not None and (hr or 0) < 220:
            cap = 0.6 + 0.4 * _clip01((qrs_ratio - self.wide_ratio) / 0.3)    # narrow: stays below the alarm cutoff
            if s_tachy > cap:
                s_tachy_narrow, s_tachy = s_tachy, cap
        s_vf = 0.0
        if win_p >= 0.25 * ref:
            a4 = np.abs(filt[-int(4 * fs):])
            occ = float(np.mean(a4 > 0.25 * np.percentile(a4, 99)))
            s_vf = _clip01((occ - OCC_LO) / (OCC_HI - OCC_LO))
        parts = {"asystole": s_asys, "brady": s_brady, "tachy": s_tachy, "vf": s_vf}
        if s_tachy_narrow:
            parts["tachy_narrow"] = 0.0     # informational: capped by QRS width, reported in reason below
        top = "tachy" if parts["tachy"] >= self.alarm_cut else max(parts, key=parts.get)
        self._recent = (self._recent + [parts[top]])[-3:]      # 1.5 s max-hold: no flicker around the cutoff
        score = max(self._recent)
        reason = top if score >= self.release_cut else "none"
        if s_tachy_narrow and reason in ("none", "tachy"):
            reason = "tachy_narrow" if score < self.alarm_cut else reason
        return Estimate(now_ms, score, quality, True, reason, hr, parts, qrs_ratio)

    def _recent_ok_to_learn(self, s_asys, s_brady, s_tachy) -> bool:
        """Learn the normal QRS width only from windows that look unremarkable."""
        return max(s_asys, s_brady, s_tachy) < self.release_cut and not self._recent_alarm()

    def _recent_alarm(self) -> bool:
        return bool(self._recent) and max(self._recent) >= self.release_cut

    def _qrs_widths_ms(self, filt, peaks):
        """Width (ms) of each detected beat: contiguous span of the 30 ms-smoothed energy above 25 % of its peak."""
        fs = self.fs
        w = max(1, int(0.03 * fs))
        c = np.cumsum(np.insert(filt ** 2, 0, 0.0))
        e = np.empty(len(filt))
        e[w - 1:] = (c[w:] - c[:-w]) / w
        e[:w - 1] = e[w - 1]
        out = []
        for p in peaks:
            lo, hi = max(0, int(p - 0.18 * fs)), min(len(e), int(p + 0.04 * fs) + 1)
            if hi - lo < 3:
                continue
            m = lo + int(np.argmax(e[lo:hi]))
            thr = 0.25 * e[m]
            gap, lim = int(0.06 * fs), int(0.25 * fs)       # bridge notches / lobes shorter than 60 ms
            a = b = m
            i = m - 1
            while i >= 0 and m - i <= lim and a - i <= gap:
                if e[i] >= thr:
                    a = i
                i -= 1
            i = m + 1
            while i < len(e) and i - m <= lim and i - b <= gap:
                if e[i] >= thr:
                    b = i
                i += 1
            out.append((b - a + 1) / fs * 1000.0)
        return out

    # ---------------------------------------------------------------- output
    def signal(self, now_ms: int) -> Signal:
        e = self.latest
        if e is None:
            return Signal(self.source_id, 0.0, 0.0, now_ms, available=False)
        if self._last_recv_ms is None or now_ms - self._last_recv_ms > self.dropout_ms:
            return Signal(self.source_id, 0.0, 0.0, now_ms, available=False)
        if not e.available:
            return Signal(self.source_id, 0.0, e.quality, e.time_ms, available=False)
        return Signal(self.source_id, e.score, e.quality, e.time_ms, available=True,
                      onset_ms=self._onset)
