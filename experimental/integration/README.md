# Integration: the gate loop (experimental)

One 10 Hz loop connects every module to the CR-01 safety gate (`src/triage_guard_cr01.py`, unchanged) and writes every stage to a run telemetry file that the jury dashboard reads.

Status: experimental. Every team module is wired in: vision, voice, ECG detector + steering evidence, secured CAN link + CARLA car, notification. Scripted scenarios still use a simulated car and replayed rhythms; `--can vehicle --vehicle carla --steering carla` connects to the real CARLA car. Nothing here drives a real vehicle.

```
camera (src/vision + guard) ─┐
ECG (ECG detector) ────────┤                       ┌─ CAN request (carla_can/can_link, AES-CMAC) ─→ vehicle node ─→ ACK + position ─→ MRM (sim or CARLA)
steering (CARLA→ECG module)───────┼─→ CR01Observation ─→ decide() ─┤
voice HMI (VoicePrompt) ─────┘     (watchdog)        └─ Notifier (MQTT/mTLS, once per episode) ─→ mock dashboard
                     every stage ─→ ~/.triage-guard/runs/<run_id>.jsonl (experimental/telemetry)
```

## What each tick does

| Step | What happens | Where |
|---|---|---|
| Read sources | Latest output of camera, ECG and steering, each through the watchdog | `gate_loop.py` `_read` |
| Episode | Opens when the camera is valid and u_cam ≥ 0.80, or a medical expert alarms (score ≥ 0.70). Closes after 3 s of normal cues, but not while the vehicle is mid-manoeuvre | `_episode` |
| Verify | **One** `VoicePrompt` per episode, non-blocking, polled every tick. Its `DriverResponse` is fed to the gate at once; the gate trusts it for 1.5 s only | `voice.py`, `_hmi` |
| Decide | `CR01Observation` → `decide()` (local warning, OEM request, contact/EMS eligibility) | `step` |
| CAN | Request `EVAL_MRM` (gate asked) → `CMD_SAFE_STOP`, `VERIFY` (prompt running) → `CMD_VERIFY`, or `NONE`, sent every tick over The CAN link (CRC-16 + AES-CMAC, counter, 500 ms freshness). The 32-bit event id is the CRC-32 of the episode id, which is also the alert's event key. Status frames are read without blocking; the first ACK latches `EVAL_MRM` for the run and carries the car's position | `team_modules.VehicleCanLink` |
| Vehicle | An accepted `EVAL_MRM` starts the simulated MRM: warning (hazards) → decelerating → positioning (to the shoulder) → stopped. Latched until stopped; a driver answer before the stop = override | `stubs.SimulatedVehicle` |
| Notify | `Notifier.notify(decision, position, at_ms, event_key=<episode id>)` once per episode when contact or EMS is eligible; status → alert sent / ack / failed | `notify_link.py` |
| Telemetry | One event per stage (contract in `experimental/telemetry/telemetry.py`) | all |

Brief stages map to: **Alert** (chime + prompt, CAN `VERIFY`) → **Verification** (voice result) → **Controlled deceleration** → **Safe positioning** → **Safe stop** (vehicle `mrm`). Confidence: `gate/decision.confidence_tier` (0-3 = number of agreeing trusted capacity sources, uncalibrated) and `evidence`. Latency: `system/run_end.episodes[].marks_ms` (episode open → prompt → voice result → request → CAN accepted → decelerating → positioning → stopped → alert acked).

### Watchdog (processing failure, brief gap G4)

| Failure | Result |
|---|---|
| Source raises | Unavailable this tick, `system/health {ok:false, detail:"raised:..."}`, loop continues |
| No new sample for > 1 s | Unavailable (`stale:<age>ms`). Never "normal" |
| Camera thread dead (e.g. camera cannot be opened) | `thread_dead:<error>` (`video_ended` at the end of a clip) |
| Voice prompt error / mic stall | `unknown` (never `no_response`), health `unknown:<reason>`; > 60 s → cancelled |
| Gate `decide()` raises | Fail-safe decision (no request), **no CAN frame** that cycle: the gateway drops back to `NONE` after 3 missed cycles |
| Vehicle / notifier / telemetry raise | Health event, loop continues |
| Tick overrun > 1 period | `gate_loop` health `overrun` |

Health events are written on every change, not every tick.

### Vision guard (stop-gap until the vision module is fixed)

The vision module's `src/vision` has two known safety bugs (review 2026-12-03): (a) head and shoulder baselines are taken while the person is still entering the frame, which gives false HEAD_DROP and SLUMP; (b) a missed face detection, even when no face was ever seen, becomes a **valid** `FACE_ABSENT` with u_cam 0.85. `camera.StableFaceGuard` works around both:

- the camera counts as **unavailable** until a face has been tracked continuously for 2 s;
- at that moment the head and shoulder baselines are reset and re-taken; the camera stays unavailable for another 1.5 s while they calibrate;
- `FACE_ABSENT` therefore counts only after a stable face has been seen.

`src/vision` is not edited. The guard reads face presence through a subclass of `CameraCapacityMonitor` that is swapped in for the length of the run. Telemetry keeps the raw values (`raw_u_cam`, `raw_cues`, `raw_available`) next to the guarded ones. Remove the guard once the vision module does this itself.

`camera.medical_signal()` is the missing adapter from `CameraMedicalObservation` to the gate's `camera_motor_score`: `z_s` → value, quality, availability, and `onset_ms` re-based to the gate clock.

## What is real and what is stubbed

| Module | In this loop | `simulated` in telemetry |
|---|---|---|
| Camera | `src/vision` on a video file or the webcam; scripted frames in scenarios | only in scenarios |
| Voice | `hmi_trigger.VoicePrompt` + `run_session`. `--voice mic` = real mic and speaker; `scripted:*` = the same engine fed by a simulated microphone (noise, plus a voiced answer or a stall) on the gate clock | when scripted |
| ECG | `--ecg detector:<rhythm>`: the module's `ECGSensor` (real-time streamer + rhythm detector) on a replayed synthetic rhythm, on the loop clock; `--ecg detector-hw:<port>`: ESP32 + AD8232 board; scenario `cardiac_ecg` switches it to VT live. Other scenarios script the score | replayed rhythm and scripts: yes; board: no |
| Steering | `--steering carla`: the raw CARLA `steer` → the ECG module's `SteeringEvidence` (value 1.0 = **no** input for 3 s, the gate's meaning). The vehicle module's `SteeringSource.read()` has the opposite polarity and is not used. Otherwise scripted: `hands-on`, `hands-off`, or `mirror-camera` (**derived from the camera, not independent; demos only**) | scripted: yes |
| CAN | `--can vehicle-local` (default): its `GateSender` against its `VehicleNode` in-process on a python-can virtual CAN FD bus with a per-run random key. `--can vehicle`: the real bus (`TRIAGE_CAN_IFACE`, `TRIAGE_CAN_KEY` or `can_key.hex`), with `drive.py` answering. `--can demo`: the older `src/can_demo.py` SecOC frame | local: yes; real bus: no |
| Vehicle / CARLA | `--vehicle sim` (default): `SimulatedVehicle`. `--vehicle carla`: reads speed, position and hazards of the CARLA `hero` car; the stop itself is done by `drive.py` after it ACKs | sim: yes; carla: no |
| Notification | `--notify`: real `Notifier` (MQTT, mTLS, Ed25519) to the mock dashboard. Otherwise `RecordingNotifier` (same eligibility rule, sends nothing) | without `--notify` |

Swap points: a signal source is any object with `read(now_ms) -> Signal | None` (plus optional `alive()`, `close()`); a vehicle is any object with `step(now_ms, accepted_request, decision)` and `position()`; the CAN link needs `exchange(assessment)`.

## Run it

### Needs
- Python 3.12 with `requirements.txt`, `requirements-vision.txt`, `experimental/notification/requirements.txt`, and `scikit-image` (for `experimental/camera_frontend/smoke_test.py`)
- For `--notify`: Docker with `eclipse-mosquitto:2` (or mosquitto 2.x), `openssl`, and certificates in `~/.triage-guard/certs`

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-vision.txt \
    -r experimental/notification/requirements.txt scikit-image
PY=.venv/bin/python
```

### Scripted runs, no hardware (simulated time, about 2 s each)

```bash
$PY -m experimental.integration.run --scenario unresponsive
```

| Scenario | Expected |
|---|---|
| `unresponsive` | no answer → request → CAN accepted → vehicle stopped → one alert |
| `responsive` | driver answers → no request |
| `seizure` / `cardiac` | medical label `seizure_like` / `cardiac_rhythm` in the decision and the alert |
| `cardiac_ecg` | The ECG module's detector: warm-up (unavailable) → VT replay at 10 s → alarm about 1.6 s later → `cardiac_rhythm` + request |
| `voice_unknown` | mic stalls → `unknown` → no request |
| `camera_unavailable` | dark camera → `uncertain`, no prompt, no request |
| `no_face_start` | vision bug (b) blocked by the guard → no prompt |
| `camera_crash` / `ecg_stale` | processing failure / stale source → unavailable + health event, loop survives |
| `can_attack` | for 1 s an attacker turns NONE frames into SAFE_STOP with a fixed CRC: the vehicle rejects them (`mac`), no stop; the genuine request is ACKed later |

Add `--realtime` to run at wall-clock speed (for the live dashboard).

### With the real notification path

```bash
cd experimental/notification && ./make_certs.sh   # once
$PY broker.py                 # terminal 1: mosquitto TLS on 127.0.0.1:8884
$PY dashboard.py              # terminal 2: http://127.0.0.1:8090/
cd ../.. && $PY -m experimental.integration.run --scenario unresponsive --notify   # real time, ~50 s
curl -s http://127.0.0.1:8090/api/alerts                                         # one signed alert, acks_sent 1
```

Stop both with Ctrl-C (`broker.py` stops its container).

### Vision

```bash
$PY -m experimental.integration.run --video clip.mp4 --voice scripted:no_response --steering mirror-camera
$PY -m experimental.integration.run --webcam --preview --voice mic --duration 120      # opens camera + mic
```

Video files are paced to real time. `--summary-out FILE` writes the summary JSON to a file (the vision runner prints debug lines on stdout).

### Full team demo (CARLA PC)

The CAN link checks freshness against the local monotonic clock and UDP multicast does not cross Tailscale, so **the gate and the CARLA car must run on the same PC** (same `can_key.hex`).

```bash
cd carla_can && python drive.py          # terminal 1: CARLA 0.9.15 running, someone drives
cd .. && python -m experimental.integration.run --webcam --voice mic --can vehicle --vehicle carla \
    --steering carla --ecg detector:normal --notify --duration 300     # terminal 2
python carla_can/send_request.py replay   # live replay attack: drive.py prints REJECT replay
```

### Environment variables (names only)

| Variable | Default | Meaning |
|---|---|---|
| `TRIAGE_RUN_DIR` | `~/.triage-guard/runs` | telemetry run files |
| `TRIAGE_STATE_DIR` | `~/.triage-guard/state` | notifier queue (`integration-alerts.sqlite`) and timing log |
| `TRIAGE_CAN_IFACE`, `TRIAGE_CAN_CHANNEL`, `TRIAGE_CAN_KEY` / `TRIAGE_CAN_KEY_FILE` | `socketcan` + `vcan0` on Linux, `udp_multicast` on Windows; `can_key.hex` | The vehicle module's CAN link (`--can vehicle`), see `carla_can/CAN_MODULE_README.md` |
| `TRIAGE_CERT_DIR`, `TRIAGE_MQTT_HOST`, `TRIAGE_MQTT_PORT`, `TRIAGE_DASHBOARD_PORT` | see `experimental/notification/README.md` | notification |

Ports: broker 8884 (TLS), mock dashboard 8090. Port 8095 is reserved for the jury dashboard.

## Tests

```bash
$PY -m pytest -q tests/test_integration.py tests/test_team_modules.py   # 30 tests, no camera, mic, CARLA or broker
```

They cover: the full unresponsive chain (request → CAN accepted → stop → notify once), the driver answering, camera unavailable, a module that raises or goes stale, a dead camera thread, the gate raising (CAN falls back to NONE), one prompt per episode, voice unknown, CAN tampering, medical labels, the vision guard, the medical adapter, notifier failure reporting, driver override, and that every telemetry file matches the contract.

## Gate proposals worked around here (gate not edited)

1. **Network folded into eligibility.** `decide()` makes contacts and EMS ineligible when `network_available=False`, so nothing would be queued during an outage. The loop passes `True`; the notifier's store-and-forward queue handles connectivity.
2. **Field names.** `oem_evaluation_request`, `contact_submission_eligible`, … are mapped to the telemetry names (`oem_request`, `contact_eligible`, …).
3. **No event id.** The loop's episode id (`<run_id>-ep<n>`) is the notifier `event_key` and the CAN `event_id` byte.
4. **Position format.** The simulated vehicle gives `{x, y}` metres (sent as `kind: xy, ref: carla_map`).

## Limits
- The gate trusts a voice answer for 1.5 s, so its request is true for about 1.5 s. The simulated OEM latches the manoeuvre once it is accepted. A real OEM must define this.
- `--can demo` only: an attack longer than the 16-frame freshness window leaves `can_demo` permanently out of sync. The CAN link (default) has no such state: a rejected frame changes nothing.
- Steering from a keyboard is exactly 0 on straight roads, so `--steering carla` reports "no input" during normal straight driving. It only corroborates (never requests alone); a gamepad or wheel avoids it.
- `--vehicle carla` and `--steering carla` were not run here (no CARLA on this machine); the CAN path was tested in-process and across two processes over UDP multicast.
- Ack latency in telemetry is measured from the notify call to the first tick that sees the ack, so it is rounded up to 100 ms. The notifier's own `timing.jsonl` has the exact value.
- All thresholds and timings are engineering placeholders, not validated.
