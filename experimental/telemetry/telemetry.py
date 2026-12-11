"""TRIAGE-GUARD run telemetry: one JSON line per event, shared by every module.

The gate loop and each module APPEND events to one run file; the jury
dashboard READS it, live (tailing the file) or as a replay. The same file is
the per-run log the paper's latency and timeline numbers come from.

File:  $TRIAGE_RUN_DIR/<run_id>.jsonl   (default ~/.triage-guard/runs/, outside the repo)
Line:  {"v":1,"run":str,"seq":int,"t_ms":int,"wall":str,"src":str,"kind":str,"data":{...}}
       t_ms = ms since run start on time.monotonic(); wall = UTC ISO-8601 (ms).

Sources and kinds (data fields; extra fields allowed, these are the minimum):
  system   run_start   {mode:"live"|"replay"|"synthetic", scenario?:str, modules:[str]}
           health      {module:str, ok:bool, detail?:str}
           run_end     {reason:str}
  scenario marker      {label:str}            ground truth for synthetic/acted runs only
                                               (e.g. "acted faint begins"); never fed to the gate
  camera   cues        {available:bool, quality:float, u_cam:float, cues:[str], motor_z?:float, alarm?:bool}
  ecg      signal      {available:bool, quality:float, value:float, label?:str}
  steering signal      {available:bool, quality:float, value:float}
  voice    stage       {stage:"calibration_start"|"prompt_start"|"prompt_end"|"listen_start"|"result",
                        attempt?:int, state?:"responded"|"no_response"|"unknown", reason?:str}
  gate     decision    {medical:str, capacity:str, local_warning:bool, oem_request:bool,
                        contact_eligible:bool, ems_eligible:bool, status:str, rationale:str}
  can      frame       {id:str, dir:"tx"|"rx", accepted:bool, reason?:str, request?:str}
  vehicle  state       {speed_kmh:float, hazards:bool,
                        mrm:"none"|"warning"|"decelerating"|"positioning"|"stopped",
                        position?:{x,y}|{lat,lon}, simulated?:bool}
  alert    sent        {event_id, vehicle_ref, label, recipients:[str]}
           ack         {event_id, latency_ms:float}
           failed      {event_id?, error:str}
           rejected    {reason:str}             (seen by the receiving dashboard)

Privacy: never put raw frames, audio, ECG samples or personal data in an event.
Any module that is stubbed or simulated says so: data.simulated = true.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
import uuid
from typing import Iterator, Optional

SCHEMA_VERSION = 1
SOURCES = ("system", "scenario", "camera", "ecg", "steering", "voice", "gate", "can", "vehicle", "alert")


def run_dir() -> str:
    return os.path.expanduser(os.environ.get("TRIAGE_RUN_DIR", "~/.triage-guard/runs"))


def _wall() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


class RunLog:
    """Thread-safe append-only writer for one run."""

    def __init__(self, run_id: Optional[str] = None, directory: Optional[str] = None,
                 clock=time.monotonic):
        self.run_id = run_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        d = directory or run_dir()
        os.makedirs(d, exist_ok=True)
        self.path = os.path.join(d, f"{self.run_id}.jsonl")
        self._clock = clock
        self._t0 = clock()
        self._seq = 0
        self._lock = threading.Lock()

    def t_ms(self) -> int:
        return int((self._clock() - self._t0) * 1000)

    def emit(self, src: str, kind: str, t_ms: Optional[int] = None, **data) -> dict:
        if src not in SOURCES:
            raise ValueError(f"unknown telemetry source {src!r}")
        with self._lock:
            self._seq += 1
            ev = {"v": SCHEMA_VERSION, "run": self.run_id, "seq": self._seq,
                  "t_ms": self.t_ms() if t_ms is None else int(t_ms), "wall": _wall(),
                  "src": src, "kind": kind, "data": data}
            with open(self.path, "a") as f:
                f.write(json.dumps(ev, separators=(",", ":")) + "\n")
            return ev


def read_run(path: str) -> list[dict]:
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def follow(path: str, poll_s: float = 0.1, stop: Optional[threading.Event] = None) -> Iterator[dict]:
    """Yield events as they are appended (live mode). Starts from the beginning of the file."""
    pos = 0
    buf = ""
    while not (stop and stop.is_set()):
        try:
            with open(path) as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except FileNotFoundError:
            chunk = ""
        if chunk:
            buf += chunk
            *lines, buf = buf.split("\n")
            for line in lines:
                if line.strip():
                    yield json.loads(line)
        else:
            time.sleep(poll_s)


def latest_run(directory: Optional[str] = None) -> Optional[str]:
    d = directory or run_dir()
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".jsonl")]
    except FileNotFoundError:
        return None
    return max(files, key=os.path.getmtime) if files else None
