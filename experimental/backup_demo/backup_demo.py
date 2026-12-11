"""Backup demo for the pitch: the whole TRIAGE-GUARD chain with no CARLA, webcam or microphone.

Use it if the live demo (CARLA + webcam + mic) is not stable on the day. One command:

    python experimental/backup_demo/backup_demo.py                 # broker + 2 dashboards + 3 scenarios
    python experimental/backup_demo/backup_demo.py --auto          # no Enter between scenarios
    python experimental/backup_demo/backup_demo.py --scenarios can_attack
    python experimental/backup_demo/backup_demo.py --no-notify     # no MQTT broker / alert dashboard
    python experimental/backup_demo/backup_demo.py --replay        # last resort: synthetic replay only

What is real and what is scripted (say it on stage):
  real      the safety gate (decisions, thresholds, watchdog), the authenticated CAN link
            (AES-CMAC, counter, freshness: the attack frames really go through the MAC check),
            the signed alert over MQTT with mutual TLS, the acknowledgement, the telemetry
  scripted  the sensor inputs (camera cues, ECG score, steering), the voice-check answer and
            the vehicle motion (simulated safe stop instead of CARLA)

It starts, all on 127.0.0.1:
  8884  private Mosquitto broker (TLS)             (not with --no-notify)
  8090  mock EMS / contact dashboard (the alert)   (not with --no-notify)
  8095  jury dashboard, following the runs of this demo live
and then runs the gate scenarios one after the other in real time. Each run writes its own
telemetry file to the demo run folder; the jury dashboard switches to the newest run by itself.
Ctrl+C stops everything.
"""
import argparse
import os
import subprocess
import sys
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
NOTIF = os.path.join(ROOT, "experimental", "notification")
sys.path.insert(0, NOTIF)
sys.path.insert(0, ROOT)

JURY_PORT = int(os.environ.get("TRIAGE_JURY_PORT", "8095"))
ALERT_PORT = int(os.environ.get("TRIAGE_DASHBOARD_PORT", "8090"))

# The 2-minute story, in order. Each entry: scenario, what to say while it runs.
DEFAULT_SCENARIOS = ["can_attack", "responsive", "camera_crash"]
TALK = {
    "can_attack": "Driver loses consciousness and does not answer the voice check. At 3 s an attacker "
                  "injects forged CAN frames: the vehicle rejects them (bad MAC). The genuine stop request "
                  "is accepted, the car stops with hazards on, and one signed, pseudonymised alert is "
                  "acknowledged by the EMS dashboard.",
    "unresponsive": "Driver loses consciousness, no answer: stop request, controlled stop, alert acknowledged.",
    "responsive": "Same head drop, but the driver answers the voice check: no stop, no alert "
                  "(the verification step avoids false alarms).",
    "camera_crash": "Processing failure: the camera module crashes at 9.5 s. The watchdog marks it "
                    "unavailable, the gate keeps running and does not act on missing data.",
    "seizure": "Seizure-like motion then incapacity, no answer: seizure-like event, stop and alert.",
    "cardiac_ecg": "Replayed VT rhythm through the ECG module's detector, then collapse, no answer: cardiac event, "
                   "stop and alert.",
    "ecg_stale": "The ECG module stops sending: it is marked unavailable; the capacity path still works.",
    "voice_unknown": "The microphone stalls during the check: the answer is unknown, so no request.",
}


def say(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


def start(cmd, log_name, run_dir):
    out = open(os.path.join(run_dir, log_name), "ab")
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, **kw)
    out.close()
    return p


def summarize(path: str) -> str:
    """One line for the presenter, read back from the run's telemetry file."""
    import json
    rejected, reasons, req_ms, stop_ms, ack, alerts, health = 0, set(), None, None, None, 0, 0
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                e = json.loads(line)
                src, kind, d, t = e.get("src"), e.get("kind"), e.get("data", {}), e.get("t_ms", 0)
                if src == "can" and kind == "frame" and d.get("dir") == "rx":
                    if d.get("accepted") is False:
                        rejected += 1
                        reasons.add(d.get("reason", "?"))
                    elif d.get("request") == "EVAL_MRM" and req_ms is None:
                        req_ms = t
                elif src == "vehicle" and d.get("mrm") == "stopped" and stop_ms is None:
                    stop_ms = t
                elif src == "alert" and kind == "sent":
                    alerts += 1
                elif src == "alert" and kind == "ack" and ack is None:
                    ack = d.get("latency_ms")
                elif src == "system" and kind == "health":
                    health += 1
    except OSError as exc:
        return f"no telemetry ({exc})"
    parts = []
    if rejected:
        parts.append(f"{rejected} forged CAN frames rejected ({', '.join(sorted(reasons))})")
    parts.append(f"stop request accepted at {req_ms / 1000:.1f} s" if req_ms is not None else "no stop request")
    if stop_ms is not None:
        parts.append(f"car stopped at {stop_ms / 1000:.1f} s")
    if alerts:
        parts.append(f"{alerts} signed alert, ack in {ack:.0f} ms" if ack is not None else f"{alerts} alert, no ack")
    else:
        parts.append("no alert")
    parts.append(f"{health} health events")
    return "; ".join(parts)


def wait_http(port: int, timeout: float = 15.0) -> bool:
    from broker import wait_port  # experimental/notification/broker.py
    return wait_port("127.0.0.1", port, timeout)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenarios", nargs="+", default=DEFAULT_SCENARIOS, metavar="NAME",
                    help="gate scenarios to run in order (default: %(default)s); see "
                         "python -m experimental.integration.run --help")
    ap.add_argument("--auto", action="store_true", help="do not wait for Enter between scenarios")
    ap.add_argument("--no-notify", action="store_true", help="no broker / alert dashboard (alert recorded only)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the dashboards in the browser")
    ap.add_argument("--replay", nargs="?", const="seizure_unresponsive", metavar="NAME",
                    help="only the jury dashboard replaying a synthetic run (default seizure_unresponsive); "
                         "nothing else needed")
    ap.add_argument("--run-dir", default=os.path.expanduser("~/.triage-guard/runs/backup-demo"),
                    help="telemetry folder for this demo (default %(default)s)")
    a = ap.parse_args(argv)

    from experimental.integration.scenarios import build
    for name in a.scenarios:
        build(name)  # unknown names fail now, not in the middle of the pitch

    os.makedirs(a.run_dir, exist_ok=True)
    procs, broker = [], None
    py = sys.executable
    try:
        if a.replay:
            procs.append(start([py, "experimental/jury_dashboard/server.py", "--port", str(JURY_PORT),
                                "--replay", a.replay], "jury.out", a.run_dir))
            if not wait_http(JURY_PORT):
                raise SystemExit(f"jury dashboard did not start; see {a.run_dir}/jury.out")
            url = f"http://127.0.0.1:{JURY_PORT}/"
            say(f"Synthetic replay '{a.replay}' on {url} (labelled 'Replay' on the page). Ctrl+C to stop.")
            if not a.no_browser:
                webbrowser.open(url)
            while all(p.poll() is None for p in procs):
                time.sleep(0.5)
            return 0

        if not a.no_notify:
            from broker import Broker  # noqa: E402
            from config import cert_dir  # noqa: E402
            if not os.path.exists(os.path.join(cert_dir(), "ca.crt")):
                say("No notification certificates yet: creating them (once)")
                subprocess.run([py, os.path.join(NOTIF, "make_certs.py")], check=True)
            say("Starting the private MQTT broker (TLS)")
            broker = Broker().start()
            procs.append(start([py, os.path.join(NOTIF, "dashboard.py"), "--http-port", str(ALERT_PORT)],
                               "alert_dashboard.out", a.run_dir))
            if not wait_http(ALERT_PORT):
                raise SystemExit(f"alert dashboard did not start; see {a.run_dir}/alert_dashboard.out")

        procs.append(start([py, "experimental/jury_dashboard/server.py", "--live", "--port", str(JURY_PORT),
                            "--run-dir", a.run_dir], "jury.out", a.run_dir))
        if not wait_http(JURY_PORT):
            raise SystemExit(f"jury dashboard did not start; see {a.run_dir}/jury.out")

        say("Ready")
        print(f"  jury dashboard   http://127.0.0.1:{JURY_PORT}/")
        if not a.no_notify:
            print(f"  EMS dashboard    http://127.0.0.1:{ALERT_PORT}/")
        print(f"  runs + logs      {a.run_dir}")
        if not a.no_browser:
            if not a.no_notify:
                webbrowser.open(f"http://127.0.0.1:{ALERT_PORT}/")
            webbrowser.open(f"http://127.0.0.1:{JURY_PORT}/")

        results = []
        for i, name in enumerate(a.scenarios, 1):
            say(f"[{i}/{len(a.scenarios)}] {name}: {TALK.get(name, build(name).description)}")
            if not a.auto:
                input("    press Enter to start it ... ")
            run_id = f"{time.strftime('%H%M%S')}-{name}"
            cmd = [py, "-m", "experimental.integration.run", "--scenario", name, "--realtime",
                   "--run-dir", a.run_dir, "--run-id", run_id]
            if not a.no_notify:
                cmd.append("--notify")
            print(f"    running ({build(name).duration_s:.0f} s), watch the jury dashboard ...", flush=True)
            t0 = time.monotonic()
            with open(os.path.join(a.run_dir, run_id + ".out"), "wb") as out:
                rc = subprocess.call(cmd, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
            line = summarize(os.path.join(a.run_dir, run_id + ".jsonl"))
            results.append((name, rc, time.monotonic() - t0, line))
            print(f"    {'done' if rc == 0 else f'!! exit code {rc}, see {run_id}.out'}: {line}")

        say("Done")
        for name, rc, dt, line in results:
            print(f"  {'OK ' if rc == 0 else 'ERR'} {name:<14} {dt:5.1f} s  {line}")
        if not a.auto:
            input("\nDashboards stay up for questions. Press Enter (or Ctrl+C) to stop everything ... ")
        return 0 if all(r[1] == 0 for r in results) else 1
    except KeyboardInterrupt:
        return 130
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        if broker is not None:
            broker.stop()


if __name__ == "__main__":
    sys.exit(main())
