"""ECGSensor: streamer + detector + event log. Gives the gate a Signal('ecg', ...) and latency numbers."""
from __future__ import annotations
import json
import threading
from dataclasses import dataclass, asdict
from src.triage_guard_cr01 import Signal
from .waveforms import ANOMALOUS


@dataclass
class Event:
    t_ms: int
    kind: str          # truth_onset | truth_end | alarm | alarm_clear | unavailable | available
    detail: str = ""


class ECGSensor:
    def __init__(self, streamer, detector):
        self.streamer, self.det, self.clock = streamer, detector, streamer.clock
        self.events: list[Event] = []
        self._lock = threading.Lock()
        self._truth_on = False
        self._alarmed = False
        self._available: bool | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ main loop
    def run(self, on_tick=None):
        chunk_ms = int(self.streamer.chunk_s * 1000)
        for tick in self.streamer:
            with self._lock:
                if tick.chunk is not None:
                    self.det.process(tick.chunk, tick.now_ms)
                est = self.det.tick(tick.now_ms)
                self._track_truth(tick, chunk_ms)
                if est is not None:
                    self._track_estimate(tick.now_ms, est)
            if on_tick:
                on_tick(tick, est)

    def start(self, on_tick=None):
        self._thread = threading.Thread(target=self.run, args=(on_tick,), daemon=True)
        self._thread.start()

    def stop(self):
        self.streamer.stop()
        if self._thread:
            self._thread.join(timeout=2)

    def signal(self, now_ms: int | None = None) -> Signal:
        """What the gate reads (thread-safe). Fresh data or available=False, never a silent 'normal'."""
        with self._lock:
            return self.det.signal(self.clock.now_ms() if now_ms is None else now_ms)

    # ------------------------------------------------------------ event log
    def _log(self, t, kind, detail=""):
        self.events.append(Event(int(t), kind, detail))

    def _track_truth(self, tick, chunk_ms):
        anomalous = tick.truth_label in ANOMALOUS
        t_start = tick.chunk.t_start_ms if tick.chunk is not None else tick.now_ms - chunk_ms
        if anomalous and not self._truth_on:
            self._log(t_start, "truth_onset", tick.truth_label)
        elif not anomalous and self._truth_on:
            self._log(t_start, "truth_end", tick.truth_label)
        self._truth_on = anomalous

    def _track_estimate(self, now_ms, e):
        if self._available is None or e.available != self._available:
            self._log(now_ms, "available" if e.available else "unavailable", e.reason)
            self._available = e.available
        hot = e.available and self.det.alarm_active
        if hot and not self._alarmed:
            self._log(now_ms, "alarm", e.reason)
        elif self._alarmed and not hot:
            self._log(now_ms, "alarm_clear", e.reason)
        self._alarmed = hot

    # ------------------------------------------------------------ results
    def latency_report(self) -> dict:
        ev = self.events
        onsets = [e for e in ev if e.kind == "truth_onset"]
        ends = [e for e in ev if e.kind == "truth_end"]
        alarms = [e for e in ev if e.kind == "alarm"]
        spans, rows = [], []
        for o in onsets:
            end = next((x.t_ms for x in ends if x.t_ms > o.t_ms), float("inf"))
            spans.append((o.t_ms, end))
            hit = next((a for a in alarms if o.t_ms <= a.t_ms <= end), None)
            rows.append({"truth": o.detail, "onset_ms": o.t_ms,
                         "alarm_ms": hit.t_ms if hit else None,
                         "latency_ms": (hit.t_ms - o.t_ms) if hit else None})
        false_alarms = sum(1 for a in alarms if not any(s <= a.t_ms <= e for s, e in spans))
        return {"episodes": rows, "missed": sum(r["alarm_ms"] is None for r in rows),
                "false_alarms": false_alarms}

    def save_events(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            for e in self.events:
                f.write(json.dumps(asdict(e)) + "\n")
