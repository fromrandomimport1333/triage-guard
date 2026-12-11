# TRIAGE-GUARD: project start guide and briefing

## 1. How to start

### What runs where

| Part | Folder | Runs on |
|---|---|---|
| CARLA server 0.9.15 | (CARLA install) | CARLA PC (Windows, GPU) |
| The vehicle module's car + CAN node (`drive.py`) | `carla_can/` | CARLA PC |
| Gate loop (vision, voice, ECG, steering, CAN, alert) | `experimental/integration/` | **same PC as `drive.py`** |
| MQTT broker + mock EMS dashboard (port 8090) | `experimental/notification/` | same PC (simplest) |
| Jury dashboard (port 8095) | `experimental/jury_dashboard/` | same PC |

Why the same PC: the CAN link checks each frame's age against the local monotonic clock, and its
Windows transport (UDP multicast) does not cross Tailscale. A gate on another machine would see
every frame rejected as `stale`.

### Prerequisites
- Python 3.10 or newer, with a `carla` wheel for 0.9.15 that matches that Python version
  (check first: `pip install carla==0.9.15`, or the wheel in `<CARLA>/PythonAPI/carla/dist/`).
- CARLA 0.9.15 (on a 4 GB GPU start it with `-quality-level=Low`).
- A webcam and a microphone with speakers.
- Mosquitto 2.x for Windows (mosquitto.org) on `PATH`, or Docker with `eclipse-mosquitto:2`.
- Git.

### Install (PowerShell, CARLA PC)

```powershell
git clone https://github.com/fromrandomimport1333/triage-guard.git
cd triage-guard
py -3.10 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-demo.txt
pip install carla==0.9.15 pygame   # CARLA PC only (or the carla wheel from the CARLA folder)
cd carla_can; python can_link.py genkey; cd ..     # once: creates carla_can\can_key.hex (never commit it)
```

Notification certificates (once; written to `~/.triage-guard/certs`, outside the repo):

```powershell
python experimental/notification/make_certs.py
```

Microphone check (Windows uses `sounddevice`; pick the device by index or name):

```powershell
python experimental/voice_hmi/voice_hmi_prototype.py --list-devices
```

### Pre-flight checks (no CARLA needed, about 2 minutes)

```powershell
python -m pytest tests/test_integration.py tests/test_team_modules.py -q     # 30 tests
cd carla_can; python test_can_link.py; cd ..                                # 16/16
python -m experimental.integration.run --scenario unresponsive               # scripted chain, ~3 s
```

### The live demo (one PC, five terminals)

Set the same environment in every terminal (names only; values are local paths, no secrets):

```powershell
$env:TRIAGE_CAN_KEY_FILE = "$PWD\carla_can\can_key.hex"    # gate and car must use the same key file
$env:TRIAGE_BROKER = "native"                               # mosquitto.exe on PATH (or docker)
```

| # | Command | Check |
|---|---|---|
| 1 | `CarlaUE4.exe -dx11 -quality-level=Low` (DirectX 12 crashed at start on the GTX 1650 Max-Q laptop) | CARLA window open |
| 1b | `python carla_can/load_map.py Town04` (CARLA starts on Town10HD, too big for a 4 GB GPU: 3.9 GB used vs 1.5 GB on Town04; add `--light` to drop buildings and foliage) | prints `map now: Carla/Maps/Town04` |
| 2 | `cd carla_can; python drive.py` | a person drives with the keyboard; prints CAN status |
| 3 | `python experimental/notification/broker.py` then, in another terminal, `python experimental/notification/dashboard.py` | http://127.0.0.1:8090/ |
| 4 | `python experimental/jury_dashboard/server.py --live` | http://127.0.0.1:8095/ |
| 5 | `python -m experimental.integration.run --webcam --voice mic --can vehicle --vehicle carla --steering carla --ecg detector:normal --notify --duration 300` | jury dashboard goes live |

Then: the actor closes the eyes and drops the head, does not answer the voice check, and
releases the wheel. Expected: chime + prompt, no answer, safe-stop request, `drive.py` takes over
and stops in lane with hazards on, one signed alert on the 8090 dashboard, ack in the jury view.
Live attack: `python carla_can/send_request.py replay` → `drive.py` prints `REJECT replay`.

Run options: `--can vehicle-local|vehicle|demo`, `--vehicle sim|carla`, `--steering carla|hands-on|hands-off|mirror-camera`,
`--ecg detector:<normal|sinus_tachy|brady|vt|vf|asystole>|detector-hw:<COM port>|<csv>`, `--voice mic|scripted:<mode>`,
`--lang en|fr|fr+en`. Details: `experimental/integration/README.md`.

### Backup demo (no CARLA, webcam or microphone)

If the live demo is not stable on the day, one command runs the real gate, CAN link and signed alert on scripted
sensor inputs, with both dashboards (details: `experimental/backup_demo/README.md`):

```powershell
python experimental/backup_demo/backup_demo.py                  # can_attack, responsive, camera_crash; Enter between them
python experimental/backup_demo/backup_demo.py --scenarios can_attack   # shortest version (50 s)
python experimental/backup_demo/backup_demo.py --replay         # last resort: synthetic replay on 8095 only
```

Opens http://127.0.0.1:8095/ and http://127.0.0.1:8090/. Needs Mosquitto (or `--no-notify`). Say on stage that the
sensor inputs and the car motion are scripted.

### Environment variables (names only)

| Variable | Used by |
|---|---|
| `TRIAGE_CAN_IFACE`, `TRIAGE_CAN_CHANNEL`, `TRIAGE_CAN_KEY`, `TRIAGE_CAN_KEY_FILE` | CAN link (`carla_can`) |
| `TRIAGE_RUN_DIR` | telemetry run files (default `~/.triage-guard/runs`) |
| `TRIAGE_STATE_DIR`, `TRIAGE_CERT_DIR`, `TRIAGE_BROKER`, `TRIAGE_MQTT_HOST`, `TRIAGE_MQTT_PORT`, `TRIAGE_DASHBOARD_PORT` | notification |
| `TRIAGE_JURY_PORT` | jury dashboard (default 8095) |

### Ports

| Port | What |
|---|---|
| 2000, 2001 | CARLA (local only; never expose publicly) |
| 8884 | MQTT over mutual TLS (127.0.0.1) |
| 8090 | mock EMS / contact dashboard |
| 8095 | jury dashboard |

### Paper, pitch deck and per-class evaluation

```bash
python -m experimental.evaluation.eval_episodes      # 200 episodes + sweep, ~70 s -> results/eval_episodes/
cd paper && pdflatex main.tex && pdflatex main.tex   # IEEE paper (IEEEtran.cls is in the folder) -> paper/main.pdf
cd pitch && npm install && npm run dev               # Slidev deck at http://localhost:3030 (presenter view: /presenter)
cd pitch && npm run export                           # -> pitch/TRIAGE-GUARD_Pitch.pdf (needs playwright-chromium, installed by npm install)
```

Needs: a TeX Live with `latex-extra` and `pictures` (pgfplots, TikZ); Node.js 18+ for Slidev. The speaker notes hold the
4-minute script and the 2-minute demo script.

### Common problems

| Symptom | Cause / fix |
|---|---|
| `drive.py` prints `REJECT stale` for every frame | gate on another machine: run everything on the CARLA PC |
| `REJECT mac` for every frame | gate and car use different `can_key.hex` (set `TRIAGE_CAN_KEY_FILE` in both terminals) |
| gate CAN health `no_vehicle_status` | `drive.py` not running, or Windows firewall blocks Python on private networks |
| steering always "no input" | keyboard steering is exactly 0 on straight roads; it only corroborates. A gamepad avoids it |
| `No CAN key` | run `python can_link.py genkey` in `carla_can` once |
| voice result always `unknown` | microphone not found or stalled: `--list-devices`, then `--mic-device <index or name>`; see `experimental/voice_hmi/README.md` |
| broker: `mosquitto did not open port 8884`, log says `Unable to open config file` (Linux) | the native mosquitto is blocked by AppArmor; use docker: `export DOCKER_CONTEXT=default TRIAGE_BROKER=docker` (Docker Desktop's context has no host network) |
| gate fails to start with a `TypeError` about `|` | Python older than 3.10: the gate needs 3.10+ (pick a carla wheel for that Python) |

## 2. Briefing

**Pitch.** TRIAGE-GUARD notices when a driver can no longer drive, checks with them by voice, and
only then asks the car to stop itself safely and alerts emergency contacts.

**Problem.** A driver who faints, has a seizure or a cardiac event keeps a moving car on the road.
Camera-only systems raise false alarms (looking down, sun glare) and cannot tell why.

**Solution.** A safety gate (CR-01) combines camera capacity cues, a voice check, steering input
and an ECG rhythm detector. Only corroborated incapacity produces a request, sent over an
authenticated CAN link; the car decides how to stop. A signed, pseudonymous alert reaches a trusted
contact or EMS once per event.

**For.** Car makers and Tier-1 suppliers (driver monitoring, minimum-risk manoeuvre), fleets.

**Context.** TSYP14 CabinGuard-ADI challenge, team of 4,
Phase 1 submitted 1 Nov 2026, final submission 11 Dec 2026.

**Team and modules.** One owner each for vision, voice HMI and emergency notification, CARLA and
secured CAN, ECG and sensors; integration done together.

**Tech stack.** Python, MediaPipe, OpenCV, Piper TTS (build time), python-can (CAN FD, AES-CMAC),
CARLA 0.9.15, MQTT with mutual TLS (Mosquitto, paho-mqtt), Ed25519 signatures, SQLite, NumPy/SciPy.

**Key results (measured, simulated inputs unless noted).**
- 648 automated tests (646 pass, 1 skipped, 1 expected failure) plus 16/16 CAN link and attack tests.
- Per-class evaluation, 200 randomised episodes through the integrated loop (5 classes, 20 % with a sensor
  fault): stop request sensitivity 100 % (95 % CI 96.9-100), specificity 100 % (95.4-100); seizure-like 40/40,
  cardiac 38/40 (the 2 others lost their ECG and correctly read "unknown", still stopped). Scripted inputs:
  validates decisions, not perception on real faces.
- ECG detector: 100/100 simulated dangerous rhythms found, 0/140 benign alarms; VT detected in 1.6 s.
- CAN: replay, tamper, bit flip, wrong key and stale frames rejected; real CARLA: SAFE_STOP accepted in 15 ms,
  car stopped 3.2 s later. Notification: 8/8 failure and forgery demos; signed alert acked in 2.65 ms median (loopback).

**Links.** Repo: github.com/fromrandomimport1333/triage-guard. Paper: `paper/main.pdf`. Slides: `pitch/TRIAGE-GUARD_Pitch.pdf`. Demo video: to add.

**Resume bullets.**
- Built the voice verification HMI (speech-band VAD, offline bilingual prompts) and a signed,
  store-and-forward emergency alert service over MQTT with mutual TLS.
- Integrated five team modules into one 10 Hz safety-gate loop with a watchdog and a shared
  telemetry format, replayed live in a jury dashboard.
- Wired an authenticated CAN FD request path to a CARLA vehicle that performs a minimum-risk stop.
