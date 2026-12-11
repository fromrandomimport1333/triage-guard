"""TRIAGE-GUARD jury dashboard: one screen that shows a whole run, from sensors to the acknowledged alert.

Reads telemetry run files (experimental/telemetry/telemetry.py) and streams them to a local page
over Server-Sent Events. Standard library only. Binds to 127.0.0.1; nothing is hosted.

Modes
  --live [PATH]        follow PATH, or the newest run in $TRIAGE_RUN_DIR (default ~/.triage-guard/runs),
                       switching to a newer run when one appears. This is the default.
  --replay FILE|NAME   play a run file, or a synthetic scenario by name (see scenarios.py), at its
                       recorded timing; the page can pause, restart, seek and play at 1x / 2x / 4x.
The page can switch between scenarios and back to live; a replay is always labelled REPLAY.

Run:  python3 server.py [--port 8095] [--live [PATH] | --replay FILE|NAME] [--speed 1|2|4]
HTTP: /  page · /events  SSE (reset, batch, status) · /api/state · POST /api/control · /healthz
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
EXPERIMENTAL = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if EXPERIMENTAL not in sys.path:
    sys.path.insert(0, EXPERIMENTAL)

import scenarios  # noqa: E402
from telemetry import telemetry  # noqa: E402

DEFAULT_PORT = int(os.environ.get("TRIAGE_JURY_PORT", "8095"))
SPEEDS = (1, 2, 4)


def scenario_list() -> list[dict]:
    return [{"name": s.name, "title": s.title, "description": s.description} for s in scenarios.SCENARIOS.values()]


class Hub:
    """What the page shows: one ordered event list (live or replay) plus playback status.

    Every change bumps `version`; a mode switch or seek bumps `generation`, which makes every
    connected page clear its state and receive the list again from the start.
    """

    def __init__(self, live_path: str | None = None, live_dir: str | None = None, follow_latest: bool = True):
        self.cond = threading.Condition()
        self.version = 0
        self.generation = 0
        self.mode = "live"
        self.view: list[dict] = []
        # live source
        self.live_dir = live_dir
        self.live_fixed = live_path
        self.follow_latest = follow_latest and live_path is None
        self.live_path: str | None = live_path
        self.live_events: list[dict] = []
        self._live_stop = threading.Event()
        # replay source
        self.replay_events: list[dict] = []
        self.replay_name: str | None = None
        self.replay_title: str | None = None
        self.file_path: str | None = None     # last run file replayed (not a built-in scenario)
        self.file_name: str | None = None
        self.file_title: str | None = None
        self.played: list[dict] = []
        self.playing = False
        self.speed = 1
        self.pos_ms = 0          # run clock at the last anchor
        self.anchor = 0.0        # monotonic time of the last anchor
        self.idx = 0             # next replay event to release
        self._stop = threading.Event()

    # ------------------------------------------------------------------ status
    def duration(self) -> int:
        return self.replay_events[-1]["t_ms"] if self.replay_events else 0

    def clock_ms(self) -> int:
        if self.mode == "live":
            return self.live_events[-1]["t_ms"] if self.live_events else 0
        if self.playing:
            return min(self.duration(), int(self.pos_ms + (time.monotonic() - self.anchor) * 1000 * self.speed))
        return self.pos_ms

    def status(self) -> dict:
        with self.cond:
            return {
                "mode": self.mode, "generation": self.generation,
                "playing": self.playing if self.mode == "replay" else True,
                "speed": self.speed, "t_ms": self.clock_ms(),
                "duration": self.duration() if self.mode == "replay" else None,
                "ended": self.mode == "replay" and self.idx >= len(self.replay_events) and not self.playing,
                "scenario": self.replay_name if self.mode == "replay" else None,
                "title": self.replay_title if self.mode == "replay" else None,
                "file": {"name": self.file_name, "title": self.file_title} if self.file_path else None,
                "live_path": self.live_path, "live_events": len(self.live_events),
                "events": len(self.view), "scenarios": scenario_list(), "speeds": list(SPEEDS),
            }

    def _bump(self, reset: bool = False):
        self.version += 1
        if reset:
            self.generation += 1
        self.cond.notify_all()

    # ------------------------------------------------------------------ live
    def start_live(self):
        threading.Thread(target=self._live_loop, name="live-follow", daemon=True).start()

    def _live_loop(self):
        while not self._stop.is_set():
            path = self.live_fixed or telemetry.latest_run(self.live_dir)
            if not path:
                time.sleep(0.5)
                continue
            with self.cond:
                if path != self.live_path or not self.live_events:
                    self.live_path = path
                    self.live_events = []
                    if self.mode == "live":
                        self.view = self.live_events
                        self._bump(reset=True)
            self._live_stop = threading.Event()
            watcher = None
            if self.follow_latest:
                watcher = threading.Thread(target=self._watch_newer, args=(path, self._live_stop), daemon=True)
                watcher.start()
            try:
                for ev in telemetry.follow(path, poll_s=0.05, stop=self._live_stop):
                    with self.cond:
                        self.live_events.append(ev)
                        if self.mode == "live":
                            self._bump()
                    if self._stop.is_set():
                        break
            except (OSError, ValueError):
                time.sleep(0.5)
            if self.live_fixed and not self._stop.is_set():
                time.sleep(0.5)

    def _watch_newer(self, path: str, stop: threading.Event):
        while not stop.is_set() and not self._stop.is_set():
            time.sleep(1.0)
            newest = telemetry.latest_run(self.live_dir)
            if newest and newest != path:
                stop.set()
                return

    def go_live(self):
        with self.cond:
            self.mode = "live"
            self.playing = False
            self.view = self.live_events
            self._bump(reset=True)

    # ------------------------------------------------------------------ replay
    def load(self, source: str, speed: int | None = None, play: bool = True):
        if source in scenarios.SCENARIOS:
            events = scenarios.load_events(source)
            name, title = source, scenarios.SCENARIOS[source].title
        else:
            events = telemetry.read_run(source)
            name = os.path.basename(source)
            title = next((e["data"].get("title") for e in events if e["kind"] == "run_start"), None) or name
            self.file_path, self.file_name, self.file_title = source, name, title
        events.sort(key=lambda e: (e["t_ms"], e["seq"]))
        with self.cond:
            self.mode = "replay"
            self.replay_events, self.replay_name, self.replay_title = events, name, title
            if speed in SPEEDS:
                self.speed = speed
            self._seek_locked(0)
            self.playing = play
            self.anchor = time.monotonic()
            self._bump(reset=True)

    def _seek_locked(self, t_ms: int):
        t_ms = max(0, min(int(t_ms), self.duration()))
        self.idx = 0
        while self.idx < len(self.replay_events) and self.replay_events[self.idx]["t_ms"] <= t_ms:
            self.idx += 1
        self.played = self.replay_events[:self.idx]
        self.view = self.played
        self.pos_ms = t_ms
        self.anchor = time.monotonic()

    def control(self, cmd: dict) -> dict:
        action = cmd.get("action")
        if action == "load":
            src = cmd.get("scenario") or ""
            if src not in scenarios.SCENARIOS:
                # the run file given on the command line can be reloaded by its name, never an arbitrary path
                if not (self.file_path and src == self.file_name):
                    raise ValueError(f"unknown scenario {src!r}")
                src = self.file_path
            self.load(src, cmd.get("speed"), play=not cmd.get("paused", False))
            if cmd.get("at") is not None:
                self.control({"action": "seek", "t_ms": cmd["at"]})
            return self.status()
        if action == "live":
            self.go_live()
            return self.status()
        with self.cond:
            if self.mode != "replay":
                raise ValueError("playback controls need a replay; pick a scenario first")
            if action == "play":
                if self.idx >= len(self.replay_events):
                    self._seek_locked(0)
                    self._bump(reset=True)
                self.pos_ms, self.anchor, self.playing = self.clock_ms(), time.monotonic(), True
            elif action == "pause":
                self.pos_ms, self.playing = self.clock_ms(), False
            elif action == "restart":
                self._seek_locked(0)
                self.playing = True
                self._bump(reset=True)
            elif action == "seek":
                was = self.playing
                self._seek_locked(int(cmd.get("t_ms", 0)))
                self.playing = was and self.idx < len(self.replay_events)
                self._bump(reset=True)
            elif action == "speed":
                sp = int(cmd.get("value", 1))
                if sp not in SPEEDS:
                    raise ValueError(f"speed must be one of {SPEEDS}")
                self.pos_ms, self.anchor = self.clock_ms(), time.monotonic()
                self.speed = sp
            else:
                raise ValueError(f"unknown action {action!r}")
            self._bump()
        return self.status()

    def start_player(self):
        threading.Thread(target=self._player_loop, name="replay", daemon=True).start()

    def _player_loop(self):
        last_status = 0.0
        while not self._stop.is_set():
            time.sleep(0.02)
            with self.cond:
                if self.mode != "replay" or not self.playing:
                    continue
                now_ms = self.clock_ms()
                released = False
                while self.idx < len(self.replay_events) and self.replay_events[self.idx]["t_ms"] <= now_ms:
                    self.played.append(self.replay_events[self.idx])
                    self.idx += 1
                    released = True
                if self.idx >= len(self.replay_events):
                    self.pos_ms, self.playing = self.duration(), False
                    released = True
                if released or time.monotonic() - last_status > 0.25:
                    last_status = time.monotonic()
                    self._bump()

    def stop(self):
        self._stop.set()
        self._live_stop.set()
        with self.cond:
            self.cond.notify_all()

    # ------------------------------------------------------------------ subscribers
    def wait(self, seen_version: int, timeout: float) -> int:
        with self.cond:
            if self.version == seen_version and not self._stop.is_set():
                self.cond.wait(timeout)
            return self.version


# ---------------------------------------------------------------------------------------------- page
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TRIAGE-GUARD · Jury console</title>
<style>
@font-face{font-family:"Barlow Condensed TG";font-weight:400;font-style:normal;font-display:block;
  src:url(data:font/woff2;base64,__FONT400__) format("woff2")}
@font-face{font-family:"Barlow Condensed TG";font-weight:700;font-style:normal;font-display:block;
  src:url(data:font/woff2;base64,__FONT700__) format("woff2")}
:root{
  --board:#16181a; --row:#1c1f22; --rule:#2c3035; --ink:#f2efe6; --dim:#a8a59c; --faint:#8c897f;
  --amber:#f5b800; --amber-ink:#16181a; --red:#e8634c; --green:#5fb27f;
  --cond:"Barlow Condensed TG","Roboto Condensed","Arial Narrow","Liberation Sans Narrow","DejaVu Sans Condensed",sans-serif;
  --mono:"DejaVu Sans Mono","Liberation Mono",ui-monospace,monospace;
  --gut:28px; --val:21px; --big:30px; --lab:13px; --sm:13px;
}
*{box-sizing:border-box}
html{background:var(--board);color:var(--ink);font-family:var(--cond);font-variant-numeric:tabular-nums lining-nums;
  -webkit-font-smoothing:antialiased;scrollbar-color:var(--rule) var(--board)}
body{margin:0;min-height:100vh;display:flex;flex-direction:column;text-transform:uppercase}
::selection{background:var(--amber);color:var(--amber-ink)}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
em{font-style:normal}
.mono{font-family:var(--mono);text-transform:none;letter-spacing:0}

/* top strip: wordmark | title | mode | clock */
.strip{display:grid;grid-template-columns:auto 1fr auto;align-items:stretch;padding:0 var(--gut);
  border-bottom:2px solid var(--ink);min-height:64px;position:relative}
.wordmark{display:flex;align-items:center;padding-right:22px;margin-right:22px;border-right:1px solid var(--rule);
  font-size:30px;font-weight:700;letter-spacing:.04em;white-space:nowrap}
.title{display:flex;flex-direction:column;justify-content:center;gap:4px;padding:10px 0;min-width:0}
h1{margin:0;font-size:30px;line-height:.95;font-weight:700;letter-spacing:.02em}
.title p{margin:0;color:var(--dim);font-size:15px;letter-spacing:.06em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.health{display:flex;align-items:stretch;border-left:1px solid var(--rule)}
.cell{position:relative;display:flex;flex-direction:column;justify-content:center;gap:3px;padding:0 18px;
  border-right:1px solid var(--rule);min-width:92px}
.cell b{font-size:var(--lab);letter-spacing:.14em;color:var(--dim);font-weight:400}
.cell span{font-size:26px;font-weight:700;letter-spacing:.03em;white-space:nowrap}
.dot{display:inline-block;width:12px;height:12px;margin-right:8px;vertical-align:2px;background:var(--faint);flex:none}
.ok .dot{background:var(--green)} .ok em{color:var(--green)}
.bad .dot{background:var(--red)} .bad em{color:var(--red)}
#mode.replay{min-width:150px}
#mode.replay::before{content:"";position:absolute;left:0;right:0;top:0;height:10px;
  background:repeating-linear-gradient(135deg,var(--dim) 0 5px,transparent 5px 10px)}
#mode.replay .dot{background:transparent;outline:2px solid var(--ink);outline-offset:-2px}
body.replay .strip{background:repeating-linear-gradient(135deg,rgba(168,165,156,.06) 0 14px,transparent 14px 28px)}

/* controls bar: standard controls, square */
.controls{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;padding:7px var(--gut);border-bottom:1px solid var(--rule)}
.controls label{font-size:var(--lab);letter-spacing:.14em;color:var(--dim)}
select,button{font:inherit;font-size:15px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--ink);
  background:var(--board);border:1px solid var(--faint);border-radius:0;height:32px;padding:0 12px;cursor:pointer}
select{padding-right:8px;max-width:310px}
button:hover,select:hover{border-color:var(--ink)}
button[aria-pressed="true"]{background:var(--ink);color:var(--board);border-color:var(--ink)}
button:disabled{color:var(--faint);border-color:var(--rule);cursor:default}
.seg{display:inline-flex} .seg button+button{border-left:0}
.prog{flex:1;min-width:160px;display:flex;align-items:center;gap:12px}
.bar{flex:1;height:10px;border:1px solid var(--faint);position:relative;cursor:pointer}
.bar i{position:absolute;left:0;top:0;bottom:0;background:var(--dim)}
.prog span{font-size:15px;font-weight:700;white-space:nowrap}

/* pipeline: the brief's five steps; the current one is the amber plate */
.pipe{display:grid;grid-template-columns:repeat(5,minmax(0,1fr)) minmax(0,1.3fr);border-bottom:1px solid var(--rule);padding:0 var(--gut)}
.step{padding:8px 14px 7px;border-right:1px solid var(--rule);min-width:0;background:var(--row)}
.step:first-child{border-left:1px solid var(--rule)}
.step span{display:block;font-size:var(--val);font-weight:700;letter-spacing:.03em;white-space:nowrap;overflow:hidden;color:var(--faint)}
.step small{display:block;margin-top:2px;font-size:var(--sm);letter-spacing:.08em;color:var(--faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.step.done span{color:var(--ink)} .step.done small{color:var(--dim)}
.step.now{background:var(--amber)} .step.now span,.step.now small{color:var(--amber-ink)}
.step.skip span{color:var(--dim)}
.outcome{padding:8px 0 7px 18px;min-width:0}
.outcome span{display:block;font-size:var(--val);font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.outcome small{display:block;margin-top:2px;font-size:var(--sm);letter-spacing:.08em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* three working columns separated by rules */
main{flex:1;display:grid;grid-template-columns:minmax(0,25fr) minmax(0,41fr) minmax(0,34fr);padding:0 var(--gut);min-height:0}
section{padding:0 20px 14px;border-right:1px solid var(--rule);min-width:0}
section:first-child{padding-left:0} section:last-child{border-right:0;padding-right:0}
h2{margin:0;padding:9px 0 6px;font-size:21px;font-weight:700;letter-spacing:.08em;border-bottom:1px solid var(--ink);
  display:flex;justify-content:space-between;align-items:baseline;gap:10px}
h2 small{font-size:var(--sm);font-weight:400;letter-spacing:.1em;color:var(--dim);white-space:nowrap}
h3{margin:0;padding:7px 0 2px;font-size:15px;font-weight:700;letter-spacing:.1em;color:var(--dim);
  display:flex;justify-content:space-between;align-items:baseline;gap:8px;position:relative}
h3 em{font-size:var(--sm);font-weight:700;letter-spacing:.1em;white-space:nowrap}
h3 .q{color:var(--dim);font-weight:400}

/* key/value rows */
.kv{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:baseline;gap:8px;padding:2px 0;border-bottom:1px solid var(--rule)}
.kv b{font-size:var(--lab);font-weight:400;letter-spacing:.14em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kv span{font-size:var(--val);font-weight:700;letter-spacing:.03em;white-space:nowrap;color:var(--dim);text-align:right}
.kv span.hot{color:var(--ink)}
.kv span.hot::before{content:"";display:inline-block;width:10px;height:10px;background:var(--ink);margin-right:8px;vertical-align:3px}
.kv span.no{color:var(--red)} .kv span.yes{color:var(--green)}
.kv small{grid-column:1/-1;font-size:var(--sm);letter-spacing:.08em;color:var(--faint);margin-top:-2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.blk{position:relative}
.blk.down::before{content:"";position:absolute;inset:0;pointer-events:none;
  background:repeating-linear-gradient(135deg,rgba(232,99,76,.16) 0 6px,transparent 6px 12px)}
.blk.down .kv span{color:var(--faint)}

/* gate */
.qs{width:100%;border-collapse:collapse;table-layout:fixed}
.qs td{padding:4px 0;border-bottom:1px solid var(--rule);vertical-align:top}
.qs td:first-child{width:34%;font-size:15px;letter-spacing:.08em;color:var(--dim);padding-top:9px}
.qs td span{display:block;font-size:26px;font-weight:700;letter-spacing:.03em;line-height:1.05}
.qs td small{display:block;margin-top:3px;font-size:var(--sm);letter-spacing:.08em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.out{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));border-bottom:1px solid var(--rule)}
.out div{padding:8px 10px 8px 0;min-width:0}
.out div+div{padding-left:10px;border-left:1px solid var(--rule)}
.out b{display:block;font-size:var(--lab);font-weight:400;letter-spacing:.12em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.out span{display:block;font-size:var(--val);font-weight:700;white-space:nowrap;color:var(--dim)}
.out span.hot{color:var(--ink)}
.why{padding:5px 0 0;font-size:15px;letter-spacing:.06em;color:var(--dim);line-height:1.25}
.why .mono{font-size:12px;color:var(--faint);display:block;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tl{width:100%;border-collapse:collapse;table-layout:fixed;margin-top:4px}
.tl th{font-size:var(--lab);font-weight:400;letter-spacing:.14em;color:var(--dim);text-align:left;padding:6px 0 3px;border-bottom:1px solid var(--rule)}
.tl th:nth-child(n+2),.tl td:nth-child(n+2){text-align:right}
.tl th:nth-child(2),.tl td:nth-child(2){width:24%} .tl th:nth-child(3),.tl td:nth-child(3){width:20%}
.tl td{padding:1px 0;border-bottom:1px solid var(--rule);font-size:18px;font-weight:700;letter-spacing:.03em;color:var(--faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tl tr.done td{color:var(--ink)} .tl tr.done td:nth-child(3){color:var(--dim)}
.tl td small{font-size:var(--sm);font-weight:400;letter-spacing:.06em;color:var(--dim);margin-left:6px}

/* CAN + alert */
.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(0,1fr));border-bottom:1px solid var(--rule)}
.pair div{position:relative;padding:4px 10px 4px 0;min-width:0}
.pair div+div{padding-left:12px;border-left:1px solid var(--rule)}
.pair b{display:block;font-size:var(--lab);font-weight:400;letter-spacing:.14em;color:var(--dim)}
.pair span{display:block;font-size:var(--big);font-weight:700;line-height:1.05;white-space:nowrap}
.pair small{display:block;font-size:var(--sm);letter-spacing:.08em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pair.veh{grid-template-columns:minmax(0,1.6fr) minmax(0,1fr) minmax(0,.6fr)} .pair .yes{color:var(--green)} .pair .no{color:var(--red)} #a-st{font-size:var(--val);line-height:1.35}
.pair .rej.hot::before{content:"";position:absolute;left:12px;right:0;top:0;height:8px;
  background:repeating-linear-gradient(135deg,var(--red) 0 5px,transparent 5px 10px)}
.pair .rej.hot{padding-top:12px} .pair .rej.hot span{color:var(--red)}
.log{list-style:none;margin:0;padding:0}
.log li{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:10px;align-items:baseline;padding:2px 0;border-bottom:1px solid var(--rule);font-size:18px;font-weight:700}
.log li>span:nth-child(2){white-space:nowrap;overflow:hidden;text-overflow:ellipsis} .log li em{color:var(--red)} .log li small{font-size:var(--sm);font-weight:400;letter-spacing:.06em;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.log li .t{color:var(--dim);font-weight:400;font-size:15px}
.log li.none{display:block;color:var(--faint);font-weight:400;font-size:15px;letter-spacing:.08em}
.ref{font-family:var(--mono);font-size:15px;font-weight:700;text-transform:none;letter-spacing:0}

footer{display:flex;justify-content:space-between;gap:24px;padding:7px var(--gut);border-top:1px solid var(--rule);
  font-size:var(--lab);letter-spacing:.1em;color:var(--faint)}
.fc{display:inline-block;text-align:center;overflow:hidden;vertical-align:top}

@media (max-height:800px){footer{display:none} .strip{min-height:58px} h1{font-size:26px} .title{padding:6px 0}}
@media (max-width:1366px){:root{--gut:20px;--val:21px;--big:26px} section{padding:0 14px 12px} h1{font-size:30px}}
@media (max-width:1100px){
  :root{--gut:12px;--val:20px;--big:26px;--lab:12px;--sm:12px}
  .wordmark{font-size:24px;padding-right:14px;margin-right:14px} h1{font-size:26px} .title p{font-size:15px}
  .cell{padding:0 12px;min-width:0} .cell span{font-size:21px} #mode.replay{min-width:118px}
  section{padding:0 10px 10px}
  .step{padding:8px 8px} .outcome{padding:8px 0 8px 10px}
  .qs td span{font-size:21px} .qs td:first-child{width:30%;font-size:13px}
  .tl td{font-size:18px} .log li{font-size:15px} .out b{letter-spacing:.06em}
  select{max-width:230px} .controls{gap:8px 10px}
}
@media (max-width:899px){
  main{grid-template-columns:1fr} section{padding:0 0 12px;border-right:0}
  .pipe{grid-template-columns:1fr 1fr} .strip{grid-template-columns:1fr} .health{border-left:0;border-top:1px solid var(--rule)}
  .wordmark{border-right:0} footer{flex-direction:column}
}
</style></head><body>
<header class="strip">
  <div class="wordmark">TRIAGE-GUARD</div>
  <div class="title"><h1 id="h1">Jury console</h1><p id="sub">Waiting for a run</p></div>
  <div class="health" aria-live="polite">
    <div class="cell" id="mode"><b>Source</b><span><i class="dot"></i><em id="modew">Connecting</em></span></div>
    <div class="cell"><b id="clockl">Run time</b><span id="clock">T+00:00.0</span></div>
  </div>
</header>
<div class="controls" role="toolbar" aria-label="Replay controls">
  <label for="pick">Source</label>
  <select id="pick" aria-label="Choose live run or a replay scenario"></select>
  <button id="play" type="button">Pause</button>
  <button id="restart" type="button">Restart</button>
  <span class="seg" role="group" aria-label="Replay speed">
    <button type="button" data-speed="1" aria-pressed="true">1x</button><button type="button" data-speed="2" aria-pressed="false">2x</button><button type="button" data-speed="4" aria-pressed="false">4x</button>
  </span>
  <div class="prog"><div class="bar" id="bar" title="Seek"><i id="barf"></i></div><span id="progt"></span></div>
</div>
<div class="pipe" aria-label="Safe-stop sequence">
  <div class="step" data-i="0"><span>Alert</span><small>Waiting</small></div>
  <div class="step" data-i="1"><span>Verification</span><small>Waiting</small></div>
  <div class="step" data-i="2"><span>Deceleration</span><small>Waiting</small></div>
  <div class="step" data-i="3"><span>Positioning</span><small>Waiting</small></div>
  <div class="step" data-i="4"><span>Safe stop</span><small>Waiting</small></div>
  <div class="outcome"><span id="outw">Monitoring</span><small id="outs">No event</small></div>
</div>
<main>
<section aria-labelledby="h-sens">
  <h2 id="h-sens">Sensors <small id="sens-sim"></small></h2>
  <div class="blk" id="b-cam">
    <h3>Camera <em id="cam-st"><i class="dot"></i><em>No data</em></em></h3>
    <div class="kv"><b>Eyes</b><span id="cam-eyes">No data</span></div>
    <div class="kv"><b>Head</b><span id="cam-head">No data</span></div>
    <div class="kv"><b>Posture</b><span id="cam-post">No data</span></div>
    <div class="kv"><b>Face</b><span id="cam-face">No data</span></div>
    <div class="kv"><b>Motion score</b><span id="cam-mot">No data</span></div>
  </div>
  <div class="blk" id="b-ecg">
    <h3>ECG <em id="ecg-st"><i class="dot"></i><em>No data</em></em></h3>
    <div class="kv"><b>Rhythm</b><span id="ecg-v">No data</span><small id="ecg-s"></small></div>
  </div>
  <div class="blk" id="b-steer">
    <h3>Steering <em id="st-st"><i class="dot"></i><em>No data</em></em></h3>
    <div class="kv"><b>Hands-off score</b><span id="st-v">No data</span></div>
  </div>
  <div class="blk" id="b-voice">
    <h3>Voice check <em id="vo-st"><i class="dot"></i><em>No data</em></em></h3>
    <div class="kv"><b>Stage</b><span id="vo-stage">Idle</span></div>
    <div class="kv"><b>Result</b><span id="vo-res">None yet</span><small id="vo-s"></small></div>
  </div>
</section>
<section aria-labelledby="h-gate">
  <h2 id="h-gate">Safety gate <small id="gate-case"></small></h2>
  <table class="qs" aria-label="The three questions">
    <tr><td>Medical event?</td><td><span id="q1">No data</span><small id="q1s"></small></td></tr>
    <tr><td>Driver response?</td><td><span id="q3">No data</span><small id="q3s"></small></td></tr>
    <tr><td>Driver capacity?</td><td><span id="q2">No data</span><small id="q2s"></small></td></tr>
  </table>
  <div class="out" aria-label="Decision">
    <div><b>Cabin warning</b><span id="o-warn">Off</span></div>
    <div><b>Safe stop</b><span id="o-req">No</span></div>
    <div><b>Contact</b><span id="o-con">No</span></div>
    <div><b>EMS</b><span id="o-ems">No</span></div>
  </div>
  <div class="why" id="why">No decision yet</div>
  <table class="tl" aria-label="Timeline">
    <thead><tr><th>Timeline</th><th id="tl-h">From onset</th><th>Step</th></tr></thead>
    <tbody id="tl"></tbody>
  </table>
</section>
<section aria-labelledby="h-veh">
  <h2 id="h-veh">Vehicle <small id="veh-sim"></small></h2>
  <div class="pair veh">
    <div><b>Manoeuvre</b><span id="v-mrm">No data</span><small id="v-mrms"></small></div>
    <div><b>Speed</b><span id="v-spd">--</span><small id="v-pos"></small></div>
    <div><b>Hazards</b><span id="v-haz">--</span><small>lights</small></div>
  </div>
  <h2>CAN link <small>SecOC · E2E</small></h2>
  <div class="pair">
    <div><b>Accepted</b><span id="c-acc" class="yes">0</span><small id="c-req">Gateway request none</small></div>
    <div class="rej" id="c-rejc"><b>Rejected</b><span id="c-rej">0</span><small id="c-rejs">No bad frames</small></div>
  </div>
  <ul class="log" id="c-log"><li class="none">No rejected frames</li></ul>
  <h2>Emergency alert <small>MQTT · mTLS</small></h2>
  <div class="pair">
    <div><b>Status</b><span id="a-st">Not needed</span><small id="a-sts"></small></div>
    <div><b>Ack latency</b><span id="a-lat">--</span><small>publish to ack</small></div>
  </div>
  <div class="kv"><b>Vehicle ref</b><span id="a-ref" class="ref">None</span></div>
  <div class="kv"><b>Recipients</b><span id="a-to">None</span></div>
  <div class="kv"><b>Signature</b><span id="a-sig">None</span></div>
</section>
</main>
<footer><span id="foot">Local console · 127.0.0.1</span><span id="simtag">No raw video, audio or ECG leaves the vehicle</span></footer>
<script>
const $=id=>document.getElementById(id);
const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
// ==== reducer (pure: no DOM; tests run this block under node) ====
const MED={seizure_like:'Seizure-like',cardiac_rhythm:'Cardiac rhythm',unknown:'Unknown',normal:'Normal'};
const CAP={corroborated_unresponsive:['Unresponsive','confirmed by an independent source'],uncertain:['Uncertain','not confirmed'],responsive:['Responsive','driver answered']};
const WHY={corroborated_incapacity_oem_evaluation_eligible:'Confirmed by two sources: request the safe stop',
  missing_approved_capability_or_outside_odd:'Vehicle cannot do a safe stop here: no request',
  controller_unhealthy_no_new_maneuver_request:'Vehicle controller unhealthy: no new request',
  driver_responsive:'Driver answered: no stop, no alert',
  incapacity_not_independently_corrobated:'Incapacity not confirmed: keep watching'};
const CANR={freshness_replay_or_out_of_window:'Replay / stale',authenticator_mismatch:'Bad MAC',e2e_crc_fail:'CRC error',
  e2e_alive_counter_repeat:'Counter repeat',bad_length:'Bad length',
  mac:'Bad MAC',freshness:'Replay / stale',replay:'Replay / stale',crc:'CRC error',counter:'Counter repeat',length:'Bad length'};
const CANQ={EVAL_MRM:'safe stop',VERIFY:'verify'};
// camera cue names: the dashboard scenarios use lower-case names, the vision module upper-case ones
const CUE={EYE_CLOSURE:'eyes_closed',HIGH_PERCLOS:'eyes_closed',HEAD_DROP:'head_drop',SLUMP:'slump',
  FACE_ABSENT:'face_lost',SEIZURE_LIKE_MOTION:'seizure_like_motion'};
function cueSet(list){return new Set((list||[]).map(x=>{const s=String(x); return CUE[s]||CUE[s.toUpperCase()]||s.toLowerCase();}));}
// first detection by a sensor (the gate's local_warning is only the fallback)
const DETECT_CAM=0.80, DETECT_ECG=0.70;
const ATT={tampered_request:'tampered request',wrong_key:'wrong key',bit_error:'bus bit error',replayed_frame:'replayed frame',
  replayed_request:'replayed request',forged_cancel:'forged cancel',delayed_frame:'delayed frame'};
const MRM={none:'Normal driving',warning:'Warning',decelerating:'Decelerating',positioning:'Positioning',stopped:'Stopped'};
const MRMS={none:'no manoeuvre',warning:'hazards on, driver warned',decelerating:'controlled, in lane',positioning:'moving to the shoulder',stopped:'safe stop reached'};
const TO={trusted_contact:'Contact',ems:'EMS'};
let S, status={mode:'live',playing:true,speed:1,t_ms:0}, statusAt=performance.now(), dirty=false;

function fresh(){return {sim:new Set(),cam:null,ecg:null,steer:null,voice:{stage:null},gate:null,gateT:null,hold:null,veh:null,
  can:{acc:0,rej:0,log:[],req:'NONE'},alert:{st:null,tries:0,fails:0},health:{},marks:{},run:null,last:0,ended:false};}
S=fresh();
function mark(k,t,extra){if(!(k in S.marks)) S.marks[k]=Object.assign({t},extra||{});}
// The decision to show. A gate may trust the voice answer only briefly, so after it requested the safe stop
// its later decisions can fall back to "uncertain / no request" while the car is stopping. The decision that
// requested the stop is held for its episode (for the rest of the run when decisions carry no episode) and
// shown whenever the latest decision has no request.
function gateView(){
  const G=S.gate, H=S.hold;
  if(!G) return {d:null,held:false};
  if(G.oem_request||!H) return {d:G,held:false,t:S.gateT};
  return {d:H.d,held:true,t:H.t};
}
function gateHmi(G){   // 'responded' | 'no_response' | 'unknown'; obs.hmi (dashboard scenarios) or hmi.state (integration)
  if(!G) return 'unknown';
  const o=G.obs||{};
  if(typeof o.hmi==='string') return o.hmi;
  if(G.hmi&&typeof G.hmi==='object') return G.hmi.state||'unknown';
  if(typeof G.hmi==='string') return G.hmi;
  return 'unknown';
}
function apply(e){
  const d=e.data||{}, t=e.t_ms; S.last=Math.max(S.last,t);
  if(d.simulated) S.sim.add(e.src);
  switch(e.src+'/'+e.kind){
    case 'system/run_start': S.run=Object.assign({id:e.run},d); break;
    case 'system/run_end': S.ended=true; break;
    case 'system/health': S.health[d.module]=d; break;
    case 'scenario/marker': if(d.onset===true) mark('onset',t,{label:d.label}); break;
    case 'camera/cues':
      S.cam=d;
      if(d.available&&((d.u_cam!=null&&d.u_cam>=DETECT_CAM)||d.alarm)) mark('detect',t,{via:d.alarm?'camera motion':'camera cues'});
      break;
    case 'ecg/signal':
      S.ecg=d;
      if(d.available&&d.value!=null&&d.value>=DETECT_ECG) mark('detect',t,{via:'ECG rhythm'});
      break;
    case 'steering/signal': S.steer=d; break;
    case 'voice/stage':
      S.voice=Object.assign({},S.voice,d,{t});
      if(d.stage==='calibration_start'||d.stage==='prompt_start') mark('vstart',t);
      if(d.stage==='result') mark('voice',t,{state:d.state});
      break;
    case 'gate/decision':
      S.gate=d; S.gateT=t;
      if(S.hold&&d.episode!=null&&S.hold.d.episode!=null&&d.episode!==S.hold.d.episode) S.hold=null;
      if(d.oem_request&&!S.hold) S.hold={d,t};
      if(d.local_warning) mark('detect',t,{medical:d.medical});
      if(d.oem_request) mark('request',t);
      break;
    case 'can/frame':
      if(d.dir==='tx') break;   // our own transmissions: only what the link received counts
      if(d.accepted){S.can.acc++; S.can.req=d.gateway_state||d.request;
        if(d.request==='EVAL_MRM'&&(d.detail==null||d.detail==='ack')) mark('canacc',t);}
      else{S.can.rej++; S.can.log.unshift({t,reason:d.reason,attack:d.attack,req:d.request,id:d.id});}
      break;
    case 'vehicle/state':
      S.veh=d;
      if(d.mrm&&d.mrm!=='none') mark('mrm',t);
      if(d.mrm==='stopped') mark('stopped',t);
      break;
    case 'alert/sent': S.alert=Object.assign({},S.alert,{st:'sent',tries:Math.max(S.alert.tries,d.attempt||1),sent:d,sentT:t}); break;
    case 'alert/ack': S.alert=Object.assign({},S.alert,{st:'acked',ack:d}); mark('ack',t,{lat:d.latency_ms}); break;
    case 'alert/failed': S.alert=Object.assign({},S.alert,{st:'failed',tries:Math.max(S.alert.tries,d.attempt||1),fails:S.alert.fails+1,err:d,failT:t}); break;
    case 'alert/rejected': S.alert=Object.assign({},S.alert,{rejected:(S.alert.rejected||0)+1}); break;
  }
}
function sigText(sent){   // alert signature line
  if(!sent) return ['None',''];
  if(sent.signed===false) return ['Not signed · local record',''];
  if(sent.sig_alg) return [sent.sig_alg+(sent.kid?' · key '+sent.kid:''),'yes'];
  return ['Signed','yes'];
}
// ==== end reducer ====
function fmt(ms,plus){if(ms==null||isNaN(ms))return '--';const neg=ms<0;ms=Math.abs(ms);
  const m=Math.floor(ms/60000), s=(ms%60000)/1000;
  return (plus?(neg?'T-':'T+'):'')+String(m).padStart(2,'0')+':'+s.toFixed(1).padStart(4,'0');}
function dur(ms){if(ms==null)return '--'; return ms<1000? Math.round(ms)+' ms' : (ms/1000).toFixed(1)+' s';}
function setT(id,txt,cls){const el=$(id); if(el.textContent!==txt) el.textContent=txt; if(cls!==undefined) el.className=cls;}
const FLAP='ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
// Signature move: a changed key value flips in per character in stepped 40 ms frames, no easing.
function flip(el,text){
  if(el.dataset.v===text) return; el.dataset.v=text; el.textContent=text;
  if(reduce||!S.primed) return;
  const chars=[...text]; el.textContent='';
  const cs=chars.map(c=>{const s=document.createElement('span'); s.className='fc'; s.textContent=c===' '?' ':c; el.append(s); return s;});
  cs.forEach(s=>{s.style.width=s.getBoundingClientRect().width+'px';});
  cs.forEach((s,i)=>{if(chars[i]!==' ') s.textContent='-';});
  let f=0; const iv=setInterval(()=>{f++;
    cs.forEach((s,i)=>{if(chars[i]===' ')return; s.textContent=i<f-2?chars[i]:(i<f?FLAP[(i*7+f)%FLAP.length]:'-');});
    if(f>chars.length+2){clearInterval(iv); if(el.dataset.v===text) el.textContent=text;}},40);
}
function status3(id,avail,q,wordOk,extra){
  const el=$(id); el.className=avail==null?'':(avail?'ok':'bad');
  el.innerHTML=''; const i=document.createElement('i'); i.className='dot'; const w=document.createElement('em');
  w.textContent=avail==null?'No data':(avail?wordOk:'Unavailable'); el.append(i,w);
  if(avail&&q!=null){const qq=document.createElement('em'); qq.className='q'; qq.textContent=' · Q '+q.toFixed(2); el.append(qq);}
}
function kv(id,txt,hot,cls){const el=$(id); el.textContent=txt; el.className=(cls||'')+(hot?' hot':'');}
function nowClock(){
  if(status.mode==='replay'&&status.playing) return Math.min(status.duration||Infinity,status.t_ms+(performance.now()-statusAt)*status.speed);
  return status.mode==='replay'?status.t_ms:S.last;
}
function render(){
  dirty=false;
  const run=S.run||{};
  // header and mode
  const live=status.mode==='live';
  document.body.classList.toggle('replay',!live);
  const m=$('mode'); m.classList.toggle('replay',!live);
  m.classList.toggle('ok',live&&!!S.run); m.classList.toggle('bad',false);
  $('modew').textContent=live?(S.run?'Live':'Waiting'):'Replay';
  $('h1').textContent=live?'Live run':(status.title||'Replay');
  const subParts=[];
  if(!live) subParts.push(status.file&&status.scenario===status.file.name?
    (run.mode==='synthetic'?'Replay of a synthetic run file, not live':'Replay of a recorded run, not live'):'Synthetic replay, not live');
  if(run.id) subParts.push(run.id);
  if(live&&!S.run) subParts.push('No run file yet: start the system or pick a scenario');
  $('sub').textContent=subParts.join(' · ');
  $('foot').textContent=live?('Live · following '+(status.live_path||'no run file')) : ('Replay of a recorded or synthetic run · '+(status.speed)+'x · not live');
  const sims=[...S.sim].filter(s=>!['system','scenario'].includes(s));
  $('simtag').textContent=(sims.length?'Simulated sources: '+sims.join(', ')+' · ':'')+'no raw video, audio or ECG leaves the vehicle';
  $('sens-sim').textContent=['camera','ecg','steering','voice'].some(x=>S.sim.has(x))?'Simulated':'';
  $('veh-sim').textContent=S.sim.has('vehicle')?'Simulated':'';

  // sensors
  const c=S.cam, camDown=c&&!c.available;
  $('b-cam').classList.toggle('down',!!camDown);
  status3('cam-st',c?c.available:null,c&&c.quality,'Online');
  const cues=cueSet(c&&c.available?c.cues:[]);
  const nd=!c||camDown;
  kv('cam-eyes',nd?'No data':cues.has('eyes_closed')?'Closed':'Open',!nd&&cues.has('eyes_closed'));
  kv('cam-head',nd?'No data':cues.has('head_drop')?'Dropped':'Up',!nd&&cues.has('head_drop'));
  kv('cam-post',nd?'No data':cues.has('slump')?'Slumped':'Upright',!nd&&cues.has('slump'));
  kv('cam-face',nd?'No data':cues.has('face_lost')?'Lost':'Found',!nd&&cues.has('face_lost'));
  // an alarm raised by the motion detector while the cue score is low: show the motion z-score instead
  const motZ=c&&c.alarm&&c.motor_z!=null&&(c.u_cam==null||c.u_cam<0.70);
  kv('cam-mot',nd?'No data':(c.alarm?'Alarm ':'')+(motZ?'z '+c.motor_z.toFixed(2):c.u_cam!=null?c.u_cam.toFixed(2):'--'),!nd&&c.alarm);
  const g=S.ecg, ecgDown=g&&!g.available;
  $('b-ecg').classList.toggle('down',!!ecgDown);
  status3('ecg-st',g?g.available:null,g&&g.quality,g&&g.source?'Replayed':'Online');
  const ecgHot=g&&g.available&&g.value>=0.7;
  kv('ecg-v',!g||ecgDown?'No data':(g.label||'Score')+' '+g.value.toFixed(2),ecgHot);
  $('ecg-s').textContent=g&&g.source?'Source: '+g.source:'';
  const st=S.steer, stDown=st&&!st.available;
  $('b-steer').classList.toggle('down',!!stDown);
  status3('st-st',st?st.available:null,st&&st.quality,'Online');
  kv('st-v',!st||stDown?'No data':(st.value>=0.8?'No input ':'Active ')+st.value.toFixed(2),st&&st.available&&st.value>=0.8);
  const v=S.voice, vh=S.health.voice;
  status3('vo-st',vh?vh.ok:(v.stage?true:null),null,'Online');
  let stage='Idle', vhot=false;
  const att=v.attempt?' '+v.attempt+'/2':'';
  if(v.stage==='calibration_start'){stage='Calibrating';vhot=true;}
  else if(v.stage==='prompt_start'){stage='Prompting'+att;vhot=true;}
  else if(v.stage==='prompt_end'||v.stage==='listen_start'){stage='Listening'+att;vhot=true;}
  else if(v.stage==='result') stage='Done';
  kv('vo-stage',stage,vhot);
  const res=S.marks.voice?S.marks.voice.state:null;
  kv('vo-res',res==='responded'?'Answered':res==='no_response'?'No answer':res==='unknown'?'Unknown':'None yet',res==='no_response');
  $('vo-s').textContent=res&&v.reason?v.reason:'';

  // gate
  const gv=gateView(), G=gv.d;
  $('gate-case').textContent=G&&G.case_ref?'CR-01 · case '+G.case_ref:'CR-01';
  if(G){
    const o=G.obs||{}, ev=G.evidence||null;
    const camv=o.camera?o.camera.value:null, ecgv=o.ecg?o.ecg.value:null, stv=o.steering?o.steering.value:null;
    const num=x=>x!=null?x.toFixed(2)+' ':'';
    flip($('q1'),MED[G.medical]||G.medical);
    let q1s='';
    if(G.medical==='seizure_like') q1s='camera motion '+num(camv)+'at or over 0.70';
    else if(G.medical==='cardiac_rhythm') q1s='ECG rhythm '+num(ecgv)+'at or over 0.70';
    else if(G.medical==='normal') q1s='no alarm and driver answered';
    else if(c&&!c.available) q1s='camera unavailable: cannot rule out';
    else if(S.marks.voice) q1s='no seizure or cardiac alarm';
    else q1s='no alarm, driver not yet checked';
    $('q1s').textContent=q1s;
    const hmi=gateHmi(G);
    flip($('q3'),hmi==='responded'?'Answered':hmi==='no_response'?'No answer':(v.stage&&v.stage!=='result'?'Asking now':'Not asked'));
    $('q3s').textContent=hmi==='no_response'?'2 voice prompts, no speech':hmi==='responded'?'speech in the listen window':(v.stage&&v.stage!=='result'?'voice check running':'no prompt yet');
    const cap=CAP[G.capacity]||[G.capacity,''];
    flip($('q2'),cap[0]);
    let q2s=cap[1];
    if(G.capacity==='corroborated_unresponsive'){
      if(stv!=null) q2s='no answer + steering '+stv.toFixed(2);
      else if(ev) q2s=['no answer'].concat(ev.camera?['camera']:[],ev.steering?['steering']:[]).join(' + ');
      else q2s='no answer + steering';
    }
    $('q2s').textContent=q2s;
    kv('o-warn',G.local_warning?'On':'Off',G.local_warning);
    flip($('o-req'),G.oem_request?'Requested':'No'); $('o-req').className=G.oem_request?'hot':'';
    kv('o-con',G.contact_eligible?'Eligible':'No',G.contact_eligible);
    kv('o-ems',G.ems_eligible?'Eligible':'No',G.ems_eligible);
    const whyT=(WHY[G.rationale]||G.rationale)+(G.status==='network_unavailable_no_delivery'?', alert queued (network down)':'');
    $('why').textContent=gv.held?'Held: the decision that started the stop, '+fmt(gv.t-(S.marks.onset?S.marks.onset.t:0),true)+' · '+whyT:whyT;
    $('why').title=G.rationale+' · '+G.status+(gv.held?' · latest decision: '+(S.gate.rationale||'')+' (shown is the request decision, held for its episode)':'');
  } else {
    ['q1','q2','q3'].forEach(i=>{$(i).textContent='No data'; $(i).dataset.v='';});
    ['q1s','q2s','q3s'].forEach(i=>$(i).textContent='');
    kv('o-warn','Off',false); $('o-req').textContent='No'; $('o-req').dataset.v=''; kv('o-con','No'); kv('o-ems','No');
    $('why').textContent='No decision yet';
  }
  // timeline
  const M=S.marks, base=M.onset?M.onset.t:0;
  $('tl-h').textContent=M.onset?'From onset':'Run time';
  const steps=[['onset','Event onset',M.onset?'ground truth':''],['detect','Detection',M.detect?(M.detect.via||MED[M.detect.medical]||''):''],
    ['voice','Voice result',M.voice?(M.voice.state==='no_response'?'no answer':M.voice.state):''],['request','Safe-stop request',''],
    ['canacc','CAN accepted','gateway'],['mrm','Manoeuvre start',''],['stopped','Stopped',''],['ack','Alert acked',M.ack?M.ack.lat.toFixed(1)+' ms':'']];
  const ordered=steps.map((x,i)=>[x,i]).sort((a,b)=>{const ma=M[a[0][0]], mb=M[b[0][0]];
    if(ma&&mb) return ma.t-mb.t||a[1]-b[1]; if(ma) return -1; if(mb) return 1; return a[1]-b[1];}).map(x=>x[0]);
  let prev=null, html='';
  for(const [k,label,note] of ordered){
    const mk=M[k]; const done=!!mk;
    const rel=done?fmt(mk.t-base,true):'--';
    const dlt=done&&prev!=null?'+'+dur(mk.t-prev):'';
    html+='<tr class="'+(done?'done':'')+'"><td>'+label+(note?'<small>'+note+'</small>':'')+'</td><td>'+rel+'</td><td>'+dlt+'</td></tr>';
    if(done) prev=mk.t;
  }
  if($('tl').dataset.h!==html){$('tl').innerHTML=html; $('tl').dataset.h=html;}

  // pipeline
  let cur=-1; const vehm=S.veh?S.veh.mrm:'none';
  const answered=res==='responded';
  if(vehm==='stopped') cur=4; else if(vehm==='positioning') cur=3; else if(vehm==='decelerating'||vehm==='warning') cur=2;
  else if(v.stage&&v.stage!=='result') cur=1; else if(G&&G.local_warning&&!answered) cur=0;
  else if(M.request&&!M.mrm) cur=2;
  const notes=['Waiting',
    M.voice?(answered?'Driver answered':'No answer'):(cur===1?'Asking driver':'Waiting'),
    cur===2?(vehm==='warning'?'Hazards on':'In lane'):(M.mrm?'Done':'Waiting'),
    cur===3?'To shoulder':(vehm==='stopped'?'Done':'Waiting'),
    vehm==='stopped'?'Reached':'Waiting'];
  if(M.detect) notes[0]='Detected '+fmt(M.detect.t-base,true);
  document.querySelectorAll('.step').forEach((el,i)=>{
    const reached=(i===0&&M.detect)||(i===1&&M.voice)||(i===2&&M.mrm)||(i===3&&(vehm==='positioning'||vehm==='stopped'))||(i===4&&vehm==='stopped');
    el.classList.toggle('now',i===cur);
    el.classList.toggle('done',!!reached&&i!==cur);
    el.classList.toggle('skip',answered&&i>=2);
    const sm=el.querySelector('small'), n=answered&&i>=2?'Not needed':notes[i];
    if(sm.textContent!==n) sm.textContent=n;
  });
  let ow='Monitoring', os='No event';
  if(vehm==='stopped'){ow='Complete'; os=S.alert.st==='acked'?'Alert acknowledged':S.alert.st==='failed'?'Alert retrying':'Vehicle stopped';}
  else if(answered){ow='No stop'; os='Driver answered the check';}
  else if(cur>=2){ow='Stopping'; os='Safe stop in progress';}
  else if(cur===1){ow='Checking'; os='Waiting for an answer';}
  else if(cur===0){ow='Event'; os='Medical alarm';}
  else if(c&&!c.available){ow='Camera down'; os='Gate uncertain, no request';}
  flip($('outw'),ow); $('outs').textContent=os;

  // vehicle
  const V=S.veh;
  flip($('v-mrm'),V?MRM[V.mrm]||V.mrm:'No data'); $('v-mrms').textContent=V?MRMS[V.mrm]||'':'';
  $('v-spd').textContent=V?Math.round(V.speed_kmh)+' km/h':'--';
  $('v-pos').textContent=V&&V.position?(V.position.lat!=null?V.position.lat.toFixed(4)+', '+V.position.lon.toFixed(4):'X '+V.position.x.toFixed(1)+'  Y '+V.position.y.toFixed(1)+' m'):'';
  $('v-haz').textContent=V?(V.hazards?'On':'Off'):'--'; $('v-haz').style.color=V&&V.hazards?'var(--ink)':'var(--dim)';
  // CAN
  $('c-acc').textContent=S.can.acc; $('c-req').textContent='Gateway request '+(CANQ[S.can.req]||'none');
  $('c-rej').textContent=S.can.rej; $('c-rejc').classList.toggle('hot',S.can.rej>0);
  $('c-rejs').textContent=S.can.rej?'Ignored by the gateway':'No bad frames';
  const logH=S.can.log.length?S.can.log.slice(0,4).map(r=>'<li><span class="t">'+fmt(r.t,true)+'</span><span><em>'+(CANR[r.reason]||r.reason)+'</em> <small>'+(r.attack?'injected: '+(ATT[r.attack]||r.attack):'claims '+r.req)+'</small></span><small>Rejected</small></li>').join(''):'<li class="none">No rejected frames</li>';
  if($('c-log').dataset.h!==logH){$('c-log').innerHTML=logH; $('c-log').dataset.h=logH;}
  // alert
  const A=S.alert, link=S.health.alert_link;
  let ast='Not needed', astc='', asts='';
  if(A.st==='acked'){ast='Acknowledged'; astc='yes'; asts=(A.ack.sig_verified?'verified · ':'')+'attempt '+A.tries+(A.fails?' ('+A.fails+' failed)':'');}
  else if(A.st==='sent'){ast='Sent'; asts='waiting for ack';}
  else if(A.st==='failed'){ast='Failed, retrying'; astc='no'; asts='attempt '+A.tries+(A.err.next_retry_ms?' · retry in '+dur(A.err.next_retry_ms):''); $('a-sts').title=A.err.error||'';}
  else if(G&&G.capacity==='corroborated_unresponsive'){ast='Queued';}
  kv('a-st',ast,false,astc); $('a-sts').textContent=asts;
  const sent=A.sent;
  $('a-ref').textContent=sent?sent.vehicle_ref:'None';
  kv('a-to',sent?sent.recipients.map(x=>TO[x]||x).join(' + '):'None',false);
  const sg=sigText(sent); kv('a-sig',sg[0],false,sg[1]);
  kv('a-lat',A.ack?A.ack.latency_ms.toFixed(1)+' ms':'--',false,A.ack?'yes':'');
  if(link&&!link.ok&&A.st!=='acked') $('a-sts').textContent='Link down'+(asts?' · '+asts:'');
  S.primed=!!S.ready;
}
function controlsUI(){
  const live=status.mode==='live', pick=$('pick');
  if(!pick.options.length&&status.scenarios){
    const o=new Option('Live run','__live__'); pick.add(o);
    status.scenarios.forEach(s=>pick.add(new Option('Replay: '+s.title,s.name)));
  }
  if(status.file&&pick.options.length){   // a replayed run file: its own entry, named by the run's title
    let fo=pick.querySelector('option[data-file]');
    if(!fo){fo=new Option('',''); fo.dataset.file='1'; pick.add(fo,1);}
    const lab='Replay file: '+(status.file.title||status.file.name);
    if(fo.value!==status.file.name||fo.text!==lab){fo.value=status.file.name; fo.text=lab; fo.title=status.file.name;}
  }
  pick.value=live?'__live__':(status.scenario||'__live__');
  if(pick.selectedIndex<0) pick.selectedIndex=0;
  $('play').disabled=live; $('restart').disabled=live;
  $('play').textContent=status.playing&&!live?'Pause':'Play';
  document.querySelectorAll('[data-speed]').forEach(b=>{b.disabled=live; b.setAttribute('aria-pressed',String(!live&&+b.dataset.speed===status.speed));});
}
function tick(){
  const t=nowClock();
  $('clockl').textContent=status.mode==='replay'?'Replay time':'Run time';
  $('clock').textContent=fmt(t,true);
  if(status.mode==='replay'&&status.duration){$('barf').style.width=Math.min(100,100*t/status.duration)+'%';
    $('progt').textContent=fmt(t)+' / '+fmt(status.duration)+(status.ended?' · end':'');}
  else{$('barf').style.width='0'; $('progt').textContent=status.mode==='live'?'Live: no seeking':'';}
  if(dirty) render();
  requestAnimationFrame(tick);
}
async function ctl(body){
  try{const r=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); if(j.mode){status=j; statusAt=performance.now(); controlsUI();}}catch(e){}
}
$('pick').addEventListener('change',e=>{const v=e.target.value; ctl(v==='__live__'?{action:'live'}:{action:'load',scenario:v,speed:status.speed});});
$('play').addEventListener('click',()=>ctl({action:status.playing?'pause':'play'}));
$('restart').addEventListener('click',()=>ctl({action:'restart'}));
document.querySelectorAll('[data-speed]').forEach(b=>b.addEventListener('click',()=>ctl({action:'speed',value:+b.dataset.speed})));
$('bar').addEventListener('click',e=>{if(status.mode!=='replay'||!status.duration)return;
  const r=e.currentTarget.getBoundingClientRect(); ctl({action:'seek',t_ms:Math.round((e.clientX-r.left)/r.width*status.duration)});});
document.addEventListener('keydown',e=>{if(e.target.tagName==='SELECT')return;
  if(e.key===' '&&status.mode==='replay'){e.preventDefault(); ctl({action:status.playing?'pause':'play'});}});

function connect(){
  const es=new EventSource('/events');
  es.addEventListener('reset',ev=>{S=fresh(); const st=JSON.parse(ev.data); status=st; statusAt=performance.now(); controlsUI(); dirty=true;});
  es.addEventListener('batch',ev=>{JSON.parse(ev.data).forEach(apply); dirty=true;});
  es.addEventListener('status',ev=>{S.ready=true; status=JSON.parse(ev.data); statusAt=performance.now(); controlsUI(); dirty=true;});
  es.onerror=()=>{$('modew').textContent='Reconnecting'; $('mode').classList.add('bad');};
}
(async()=>{
  const q=new URLSearchParams(location.search);
  if(q.get('scenario')) await ctl({action:'load',scenario:q.get('scenario'),speed:+(q.get('speed')||1),
    paused:q.get('pause')==='1',at:q.get('at')!=null?+q.get('at'):null});
  else if(q.get('live')==='1') await ctl({action:'live'});
  else if(q.get('at')!=null||q.get('pause')==='1'){   // presets on whatever replay is loaded (e.g. a run file)
    const r=await fetch('/api/state'); status=await r.json(); statusAt=performance.now();
    if(status.mode==='replay'){
      if(q.get('pause')==='1'&&status.playing) await ctl({action:'pause'});
      if(q.get('at')!=null) await ctl({action:'seek',t_ms:+q.get('at')});
      if(q.get('speed')) await ctl({action:'speed',value:+q.get('speed')});
    }
  }
  connect(); requestAnimationFrame(tick);
})();
</script></body></html>
"""


def _inline_fonts(page: str) -> str:
    """Inline the bundled Barlow Condensed (SIL OFL 1.1, experimental/notification/fonts/OFL.txt) so the page
    renders the same on any machine with no external request. Missing files fall back to system fonts."""
    d = os.path.join(EXPERIMENTAL, "notification", "fonts")
    for w in ("400", "700"):
        try:
            with open(os.path.join(d, f"barlow-condensed-{w}.woff2"), "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            data = ""
        page = page.replace(f"__FONT{w}__", data)
    return page


PAGE = _inline_fonts(PAGE)


def make_handler(hub: Hub):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, ctype: str, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, "application/json", json.dumps(obj).encode())

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE.encode())
            elif path == "/api/state":
                self._json(200, hub.status())
            elif path == "/healthz":
                st = hub.status()
                self._json(200, {"ok": True, "mode": st["mode"], "events": st["events"], "live_path": st["live_path"]})
            elif path == "/events":
                self._sse()
            else:
                self._send(404, "text/plain", b"not found")

        def do_POST(self):
            if self.path.split("?", 1)[0] != "/api/control":
                self._send(404, "text/plain", b"not found")
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    raise ValueError("body too large")
                cmd = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(cmd, dict):
                    raise ValueError("expected a JSON object")
                self._json(200, hub.control(cmd))
            except (ValueError, KeyError, TypeError, OSError) as exc:
                self._json(400, {"error": str(exc)})

        def _sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            gen, sent, version = -1, 0, -1
            try:
                while not hub._stop.is_set():
                    new_version = hub.wait(version, 15)
                    if new_version == version:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        continue
                    version = new_version
                    with hub.cond:
                        if hub.generation != gen:
                            gen, sent = hub.generation, 0
                            reset = True
                        else:
                            reset = False
                        batch = list(hub.view[sent:])
                        sent += len(batch)
                    st = hub.status()
                    out = []
                    if reset:
                        out.append(f"event: reset\ndata: {json.dumps(st)}\n\n")
                    for i in range(0, len(batch), 400):
                        out.append(f"event: batch\ndata: {json.dumps(batch[i:i + 400], separators=(',', ':'))}\n\n")
                    out.append(f"event: status\ndata: {json.dumps(st)}\n\n")
                    self.wfile.write("".join(out).encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    return Handler


def serve(hub: Hub, port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(hub))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="jury-http", daemon=True).start()
    return httpd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--live", nargs="?", const="", default=None, metavar="PATH",
                   help="follow PATH, or the newest run in $TRIAGE_RUN_DIR (default mode)")
    g.add_argument("--replay", metavar="FILE|NAME", help="replay a run file or a scenario: " + ", ".join(scenarios.SCENARIOS))
    ap.add_argument("--speed", type=int, choices=SPEEDS, default=1)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--run-dir", default=None, help="default: $TRIAGE_RUN_DIR or ~/.triage-guard/runs")
    a = ap.parse_args(argv)
    if a.replay and a.replay not in scenarios.SCENARIOS and not os.path.isfile(a.replay):
        ap.error(f"--replay: {a.replay!r} is neither a file nor a scenario ({', '.join(scenarios.SCENARIOS)})")
    live_path = a.live or None
    hub = Hub(live_path=live_path, live_dir=a.run_dir)
    hub.speed = a.speed
    hub.start_live()
    hub.start_player()
    if a.replay:
        hub.load(a.replay, a.speed)
    httpd = serve(hub, a.port)
    src = f"replay {a.replay} at {a.speed}x" if a.replay else \
        f"live {live_path or (a.run_dir or telemetry.run_dir()) + ' (newest run)'}"
    print(f"jury dashboard: http://127.0.0.1:{a.port}/  ({src})", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    hub.stop()
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
