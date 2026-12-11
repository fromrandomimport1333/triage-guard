"""Jury dashboard: scenario files, gate truthfulness, replay engine and HTTP endpoints."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, PKG)
sys.path.insert(0, os.path.dirname(PKG))

import scenarios  # noqa: E402
import server  # noqa: E402
from src.triage_guard_cr01 import decide  # noqa: E402
from telemetry import telemetry  # noqa: E402

KINDS = {
    "system": {"run_start", "health", "run_end"}, "scenario": {"marker"}, "camera": {"cues"},
    "ecg": {"signal"}, "steering": {"signal"}, "voice": {"stage"}, "gate": {"decision"},
    "can": {"frame"}, "vehicle": {"state"}, "alert": {"sent", "ack", "failed", "rejected"},
}
MIN_FIELDS = {
    ("camera", "cues"): {"available", "quality", "u_cam", "cues"},
    ("ecg", "signal"): {"available", "quality", "value"},
    ("steering", "signal"): {"available", "quality", "value"},
    ("voice", "stage"): {"stage"},
    ("gate", "decision"): {"medical", "capacity", "local_warning", "oem_request", "contact_eligible",
                           "ems_eligible", "status", "rationale"},
    ("can", "frame"): {"id", "dir", "accepted"},
    ("vehicle", "state"): {"speed_kmh", "hazards", "mrm"},
    ("alert", "sent"): {"event_id", "vehicle_ref", "label", "recipients"},
    ("alert", "ack"): {"event_id", "latency_ms"},
    ("alert", "failed"): {"error"},
    ("scenario", "marker"): {"label"},
    ("system", "run_start"): {"mode", "modules"},
}


@pytest.fixture(scope="module")
def runs():
    return {n: scenarios.load_events(n) for n in scenarios.SCENARIOS}


def _of(evs, src, kind=None):
    return [e for e in evs if e["src"] == src and (kind is None or e["kind"] == kind)]


def test_files_are_valid_telemetry(runs, tmp_path):
    path = scenarios.write_run("seizure_unresponsive", str(tmp_path))
    assert telemetry.read_run(path) == runs["seizure_unresponsive"]
    for name, evs in runs.items():
        assert evs[0]["kind"] == "run_start" and evs[-1]["kind"] == "run_end"
        assert [e["seq"] for e in evs] == list(range(1, len(evs) + 1))
        assert all(a["t_ms"] <= b["t_ms"] for a, b in zip(evs, evs[1:])), name
        for e in evs:
            assert e["v"] == telemetry.SCHEMA_VERSION and e["run"] == f"synthetic-{name}-s7"
            assert e["src"] in telemetry.SOURCES and e["kind"] in KINDS[e["src"]], e
            assert MIN_FIELDS.get((e["src"], e["kind"]), set()) <= set(e["data"]), e
            if e["src"] == "voice":
                assert e["data"]["stage"] in {"calibration_start", "prompt_start", "prompt_end", "listen_start", "result"}
            if e["src"] == "vehicle":
                assert e["data"]["mrm"] in {"none", "warning", "decelerating", "positioning", "stopped"}


def test_deterministic():
    a = scenarios.load_events("can_attack")
    b = scenarios.load_events("can_attack")
    assert a == b                       # wall times are pinned too
    assert scenarios.load_events("can_attack", seed=8) != a


def test_every_event_is_flagged_simulated(runs):
    for evs in runs.values():
        assert all(e["data"].get("simulated") is True for e in evs)


def test_gate_decisions_match_decide(runs):
    for evs in runs.values():
        for e in _of(evs, "gate", "decision"):
            d = e["data"]
            assert d["case_ref"] in scenarios.CASES
            ref = scenarios.decision_fields(decide(scenarios.observation_from(d["obs"])))
            assert ref == {k: d[k] for k in ref}


def test_final_decisions_match_the_template_cases(runs):
    # with the incident fully developed, the synthetic run ends where the gate's own case does
    for name, case in (("seizure_unresponsive", "S1"), ("cardiac_unresponsive", "C1"), ("can_attack", "S2")):
        last = _of(runs[name], "gate", "decision")[-1]["data"]
        ref = decide(scenarios.CASES[case])
        assert (last["medical"], last["capacity"], last["oem_request"]) == \
               (ref.medical, ref.capacity, ref.oem_evaluation_request)


def test_scenario_outcomes(runs):
    def final_mrm(n):
        return _of(runs[n], "vehicle")[-1]["data"]["mrm"]
    for n in ("seizure_unresponsive", "cardiac_unresponsive", "can_attack", "network_cut"):
        assert final_mrm(n) == "stopped", n
        assert _of(runs[n], "alert", "ack"), n
        assert any(e["data"]["oem_request"] for e in _of(runs[n], "gate"))
    for n in ("normal_drive", "driver_answers", "camera_covered"):
        assert final_mrm(n) == "none", n
        assert not any(e["data"]["oem_request"] for e in _of(runs[n], "gate")), n
        assert not _of(runs[n], "alert"), n
    res = [e["data"]["state"] for e in _of(runs["driver_answers"], "voice") if e["data"]["stage"] == "result"]
    assert res == ["responded"]
    cam = _of(runs["camera_covered"], "camera")
    assert any(not e["data"]["available"] for e in cam)
    assert {e["data"]["capacity"] for e in _of(runs["camera_covered"], "gate")} == {"uncertain"}


def test_voice_timing_no_answer_is_about_22s(runs):
    v = _of(runs["seizure_unresponsive"], "voice")
    assert v[0]["data"]["stage"] == "calibration_start" and v[-1]["data"]["state"] == "no_response"
    assert 20_000 <= v[-1]["t_ms"] - v[0]["t_ms"] <= 23_000
    assert sum(e["data"]["stage"] == "prompt_start" for e in v) == 2


def test_can_attack_rejects_every_injected_frame(runs):
    frames = _of(runs["can_attack"], "can")
    injected = [f for f in frames if "attack" in f["data"]]
    assert len(injected) == 7 and not any(f["data"]["accepted"] for f in injected)
    reasons = {f["data"]["reason"] for f in injected}
    assert {"authenticator_mismatch", "freshness_replay_or_out_of_window", "e2e_crc_fail"} <= reasons
    legit = [f for f in frames if "attack" not in f["data"]]
    assert all(f["data"]["accepted"] for f in legit)
    assert any(f["data"]["request"] == "EVAL_MRM" for f in legit)
    # the vehicle never moved before the real request was accepted
    first_req = next(f["t_ms"] for f in legit if f["data"]["request"] == "EVAL_MRM")
    first_mrm = next(e["t_ms"] for e in _of(runs["can_attack"], "vehicle") if e["data"]["mrm"] != "none")
    assert first_mrm > first_req
    # CAN cycle is 100 ms
    ts = [f["t_ms"] for f in legit]
    assert set(b - a for a, b in zip(ts, ts[1:])) == {100}


def test_network_cut_fails_then_delivers(runs):
    al = _of(runs["network_cut"], "alert")
    kinds = [e["kind"] for e in al]
    assert kinds[0] == "failed" and kinds[-2:] == ["sent", "ack"] and kinds.count("failed") >= 2
    down = next(e for e in _of(runs["network_cut"], "system", "health") if e["data"]["module"] == "alert_link" and e["data"]["ok"])
    assert al[-2]["t_ms"] >= down["t_ms"]
    for n in ("seizure_unresponsive", "network_cut"):
        ack = _of(runs[n], "alert", "ack")[0]["data"]["latency_ms"]
        assert 3 <= ack <= 15


def test_onset_marker_is_ground_truth_only(runs):
    marks = _of(runs["seizure_unresponsive"], "scenario")
    assert any(m["data"].get("onset") for m in marks)
    for e in _of(runs["seizure_unresponsive"], "gate"):
        assert "marker" not in json.dumps(e["data"]["obs"])


# ------------------------------------------------------------------ replay engine
def test_replay_order_and_speed():
    hub = server.Hub(live_dir="/nonexistent-dir-for-test")
    hub.start_player()
    try:
        hub.load("driver_answers", speed=4)
        time.sleep(0.6)
        with hub.cond:
            played = list(hub.played)
            clock = hub.clock_ms()
        assert played and all(a["seq"] < b["seq"] for a, b in zip(played, played[1:]))
        assert 1_800 <= clock <= 3_200            # ~0.6 s at 4x
        assert played[-1]["t_ms"] <= clock
        hub.control({"action": "pause"})
        c1 = hub.status()["t_ms"]
        time.sleep(0.2)
        assert hub.status()["t_ms"] == c1
        st = hub.control({"action": "seek", "t_ms": 20_000})
        assert st["t_ms"] == 20_000 and not st["playing"]
        assert all(e["t_ms"] <= 20_000 for e in hub.view) and hub.view[-1]["t_ms"] > 19_000
        hub.control({"action": "speed", "value": 2})
        assert hub.status()["speed"] == 2
        with pytest.raises(ValueError):
            hub.control({"action": "speed", "value": 3})
        hub.control({"action": "seek", "t_ms": 10 ** 9})
        assert hub.status()["ended"]
        g = hub.status()["generation"]
        hub.control({"action": "restart"})
        assert hub.status()["generation"] == g + 1 and hub.status()["t_ms"] < 500
        hub.control({"action": "live"})
        assert hub.status()["mode"] == "live"
        with pytest.raises(ValueError):
            hub.control({"action": "pause"})   # no playback controls in live mode
    finally:
        hub.stop()


def test_live_follows_newest_run(tmp_path):
    hub = server.Hub(live_dir=str(tmp_path))
    hub.start_live()
    try:
        log = telemetry.RunLog(run_id="live-a", directory=str(tmp_path))
        log.emit("system", "run_start", mode="live", modules=["gate"])
        log.emit("gate", "decision", medical="unknown", capacity="uncertain", local_warning=False, oem_request=False,
                 contact_eligible=False, ems_eligible=False, status="no_notification_request", rationale="x")
        for _ in range(40):
            if len(hub.view) == 2:
                break
            time.sleep(0.05)
        assert [e["kind"] for e in hub.view] == ["run_start", "decision"]
        assert hub.status()["mode"] == "live" and hub.status()["live_path"].endswith("live-a.jsonl")
    finally:
        hub.stop()


# ------------------------------------------------------------------ HTTP
@pytest.fixture()
def http():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    hub = server.Hub(live_dir="/nonexistent-dir-for-test")
    hub.start_player()
    hub.load("seizure_unresponsive", speed=4, play=False)
    httpd = server.serve(hub, port)
    yield f"http://127.0.0.1:{port}", hub
    hub.stop()
    httpd.shutdown()


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, r.headers.get("Content-Type"), r.read()


def _post(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_endpoints(http):
    base, hub = http
    code, ctype, body = _get(base + "/")
    assert code == 200 and ctype.startswith("text/html")
    page = body.decode()
    assert "Barlow Condensed TG" in page and "__FONT" not in page
    for ext in ("http://", "https://"):
        assert ext not in page.replace("http://127.0.0.1", "")     # no external assets
    code, _, body = _get(base + "/api/state")
    st = json.loads(body)
    assert code == 200 and st["mode"] == "replay" and st["scenario"] == "seizure_unresponsive"
    assert {s["name"] for s in st["scenarios"]} == set(scenarios.SCENARIOS)
    assert json.loads(_get(base + "/healthz")[2])["ok"] is True
    code, st = _post(base + "/api/control", {"action": "seek", "t_ms": 31_500})
    assert code == 200 and st["t_ms"] == 31_500
    code, err = _post(base + "/api/control", {"action": "nope"})
    assert code == 400 and "error" in err
    code, err = _post(base + "/api/control", {"action": "load", "scenario": "../../etc/passwd"})
    assert code == 400
    assert _get(base + "/api/state")[0] == 200


def test_sse_stream(http):
    base, hub = http
    _post(base + "/api/control", {"action": "seek", "t_ms": 31_500})
    with urllib.request.urlopen(base + "/events", timeout=5) as r:
        assert r.headers.get("Content-Type") == "text/event-stream"
        buf = b""
        while b"event: status" not in buf:
            buf += r.read1(65536)
    text = buf.decode()
    assert text.startswith("event: reset")
    events = []
    for block in text.split("\n\n"):
        if block.startswith("event: batch"):
            events += json.loads(block.split("data: ", 1)[1])
    assert events and events[-1]["t_ms"] <= 31_500
    assert any(e["src"] == "gate" and e["data"]["oem_request"] for e in events)


# ------------------------------------------------------------------ page reducer (JS, run under node)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed: the page reducer is JavaScript")
REDUCER_HARNESS = r"""
const events = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = [];
for (const e of events) {
  if (e === 'snap') {
    const gv = gateView();
    out.push(JSON.parse(JSON.stringify({marks: S.marks, can: S.can, gate: gv.d, held: gv.held, held_t: gv.t, hmi: gateHmi(gv.d),
              cues: [...cueSet(S.cam ? S.cam.cues : [])].sort(), sig: sigText(S.alert.sent),
              can_reason: S.can.log.map(r => CANR[r.reason] || null)})));   // copy: S keeps changing
  } else apply(e);
}
process.stdout.write(JSON.stringify(out));
"""


def _reducer_js() -> str:
    page = server.PAGE
    a = page.index("// ==== reducer")
    b = page.index("// ==== end reducer ====")
    return page[a:b]


def _run_reducer(events, tmp_path):
    """Feed events (dicts, or the string 'snap' to take a snapshot) through the page's own apply()."""
    script = tmp_path / "reducer.js"
    script.write_text(_reducer_js() + REDUCER_HARNESS)
    r = subprocess.run([NODE, str(script)], input=json.dumps(events), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _ev(t, src, kind, **data):
    return {"v": 1, "run": "t", "seq": 0, "t_ms": t, "wall": 0, "src": src, "kind": kind, "data": data}


def _decision(t, req, episode=None, hmi="no_response", trusted=True, **kw):
    d = dict(medical="unknown", capacity="corroborated_unresponsive" if req else "uncertain", local_warning=req,
             oem_request=req, contact_eligible=req, ems_eligible=req, status="s",
             rationale="corroborated_incapacity_oem_evaluation_eligible" if req else "incapacity_not_independently_corrobated",
             hmi={"state": hmi if req else "unknown", "trusted": trusted and req}, **kw)
    if episode is not None:
        d["episode"] = episode
    return _ev(t, "gate", "decision", **d)


def test_page_script_parses():
    if NODE is None:
        pytest.skip("node not installed")
    page = server.PAGE
    js = page[page.index("<script>") + 8:page.index("</script>")]
    r = subprocess.run([NODE, "--check", "-"], input=js, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


@needs_node
def test_gate_holds_the_stop_decision_for_its_episode(tmp_path):
    evs = [_decision(1000, False, "ep1"), _decision(2000, True, "ep1"), _decision(2100, True, "ep1"), "snap",
           _decision(3600, False, "ep1"), "snap",                       # voice answer no longer trusted
           _decision(9000, False), "snap",                              # no episode: still held
           _decision(10000, False, "ep2"), "snap"]                      # another episode: released
    live, fallback, no_ep, released = _run_reducer(evs, tmp_path)
    assert live["gate"]["oem_request"] and not live["held"]
    assert fallback["held"] and fallback["gate"]["oem_request"] and fallback["held_t"] == 2000
    assert fallback["hmi"] == "no_response"                              # integration shape: hmi.state
    assert no_ep["held"]
    assert not released["held"] and released["gate"]["oem_request"] is False


@needs_node
def test_gate_hold_without_episodes_lasts_the_run(tmp_path):
    d1 = _decision(2000, True); d1["data"]["obs"] = {"hmi": "no_response"}
    out = _run_reducer([d1, _decision(3000, False), _decision(50000, False), "snap"], tmp_path)[0]
    assert out["held"] and out["hmi"] == "no_response"                   # dashboard shape: obs.hmi


@needs_node
def test_detection_is_the_first_sensor_detection(tmp_path):
    cam = lambda t, u, alarm=False, avail=True: _ev(t, "camera", "cues", available=avail, quality=0.9, u_cam=u,
                                                     cues=["HEAD_DROP"], alarm=alarm)
    ecg = lambda t, v, avail=True: _ev(t, "ecg", "signal", available=avail, quality=0.9, value=v)
    unresp = _run_reducer([_ev(8000, "scenario", "marker", label="acted faint begins", onset=True),
                           cam(9000, 0.85, avail=False), cam(9400, 0.79), cam(9500, 0.85),
                           _decision(31200, True), "snap"], tmp_path)[0]["marks"]
    assert unresp["onset"]["t"] == 8000 and unresp["detect"] == {"t": 9500, "via": "camera cues"}
    seiz = _run_reducer([cam(8500, 0.0, alarm=True), "snap"], tmp_path)[0]["marks"]
    assert seiz["detect"]["via"] == "camera motion"
    card = _run_reducer([ecg(11000, 0.9, avail=False), ecg(11500, 0.69), ecg(11600, 0.89), cam(14000, 0.85), "snap"],
                        tmp_path)[0]["marks"]
    assert card["detect"] == {"t": 11600, "via": "ECG rhythm"}
    gate_only = _run_reducer([_decision(5000, True), "snap"], tmp_path)[0]["marks"]
    assert gate_only["detect"]["t"] == 5000 and "via" not in gate_only["detect"]   # fallback


@needs_node
def test_onset_is_never_invented(tmp_path):
    out = _run_reducer([_ev(3000, "scenario", "marker", label="CAN tamper attack starts"),
                        _ev(4000, "scenario", "marker", label="x", onset=False), "snap",
                        _ev(8000, "scenario", "marker", label="acted faint begins", onset=True), "snap"], tmp_path)
    assert "onset" not in out[0]["marks"] and out[1]["marks"]["onset"]["t"] == 8000


@needs_node
def test_can_counts_received_frames_only(tmp_path):
    f = lambda t, **d: _ev(t, "can", "frame", **d)
    evs = [f(100, id="0x100", dir="tx", accepted=True, request="VERIFY"),
           f(100, id="0x101", dir="rx", accepted=True, request="VERIFY"),
           f(3000, id="0x101", dir="rx", accepted=False, request="NONE", reason="mac"),
           f(31200, id="0x100", dir="tx", accepted=True, request="EVAL_MRM"),          # our request: not accepted yet
           f(31200, id="0x101", dir="rx", accepted=True, request="NONE", detail="awaiting_ack"),
           f(31299, id="0x101", dir="rx", accepted=True, request="EVAL_MRM", detail="ack"), "snap"]
    out = _run_reducer(evs, tmp_path)[0]
    assert out["can"]["acc"] == 3 and out["can"]["rej"] == 1
    assert out["marks"]["canacc"]["t"] == 31299
    assert out["can_reason"] == ["Bad MAC"]
    legacy = _run_reducer([f(5000, id="0x18DAF110", dir="rx", accepted=True, request="EVAL_MRM"), "snap"], tmp_path)[0]
    assert legacy["marks"]["canacc"]["t"] == 5000                          # dashboard scenarios: rx, no detail


@needs_node
def test_cue_names_from_both_vocabularies(tmp_path):
    cam = lambda cues: _ev(0, "camera", "cues", available=True, quality=0.9, u_cam=0.5, cues=cues)
    out = _run_reducer([cam(["HEAD_DROP", "EYE_CLOSURE"]), "snap", cam(["HIGH_PERCLOS", "FACE_ABSENT", "SLUMP"]), "snap",
                        cam(["eyes_closed", "head_drop", "slump", "face_lost", "seizure_like_motion"]), "snap"], tmp_path)
    assert out[0]["cues"] == ["eyes_closed", "head_drop"]
    assert out[1]["cues"] == ["eyes_closed", "face_lost", "slump"]
    assert out[2]["cues"] == ["eyes_closed", "face_lost", "head_drop", "seizure_like_motion", "slump"]


@needs_node
def test_alert_signature_text(tmp_path):
    sent = lambda **d: _ev(1, "alert", "sent", event_id="e", vehicle_ref="r", label="x", recipients=["ems"], **d)
    out = _run_reducer([sent(signed=False), "snap", sent(sig_alg="Ed25519", kid="ab12cd34"), "snap",
                        sent(sig_alg="Ed25519"), "snap"], tmp_path)
    assert out[0]["sig"] == ["Not signed · local record", ""]
    assert out[1]["sig"] == ["Ed25519 · key ab12cd34", "yes"]
    assert out[2]["sig"] == ["Ed25519", "yes"]


def test_file_replay_title_and_reload(tmp_path):
    log = telemetry.RunLog(run_id="int-x", directory=str(tmp_path))
    log.emit("system", "run_start", mode="synthetic", modules=["gate"], title="Cardiac ecg")
    log.emit("scenario", "marker", label="replayed VT rhythm begins", onset=True)
    path = telemetry.latest_run(str(tmp_path))
    hub = server.Hub(live_dir="/nonexistent-dir-for-test")
    try:
        hub.load(path, play=False)
        st = hub.status()
        assert st["title"] == "Cardiac ecg" and st["file"] == {"name": os.path.basename(path), "title": "Cardiac ecg"}
        hub.load("driver_answers", play=False)
        st = hub.control({"action": "load", "scenario": os.path.basename(path), "paused": True, "at": 0})
        assert st["scenario"] == os.path.basename(path) and st["title"] == "Cardiac ecg"
        with pytest.raises(ValueError):
            hub.control({"action": "load", "scenario": path})            # only by name, never a path
    finally:
        hub.stop()
