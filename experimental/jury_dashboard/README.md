# Jury dashboard

One local screen that shows a whole TRIAGE-GUARD run from start to finish: sensors, the safety gate's three questions and decision, the CAN link to the vehicle, the safe stop, and the emergency alert with its acknowledgement. It is built for the TSYP14 CabinGuard-ADI demo and reads well on a projector at 1024-1440 px.

![Seizure scenario, mid-run, 1280x720](docs/seizure-mid-1280.png)

## What it shows

| Area | What you read |
|---|---|
| Top band | The brief's five steps: Alert, Verification, Deceleration, Positioning, Safe stop. The current step is the amber one. |
| Sensors | Camera cues (eyes, head, posture, face, motion score), replayed ECG rhythm, steering hands-off score and the voice check (stage, answer). Each shows Online or Unavailable and its quality. If a sensor is unavailable it says so in red and shows "No data". It never shows a normal value. |
| Safety gate | Medical event? Driver response? Driver capacity? The answer and its basis, then the decision (cabin warning, safe-stop request, contact and EMS eligibility) and a timeline from onset to alert ack with the time between steps. |
| Vehicle + CAN | Manoeuvre phase, speed, hazards, position. The CAN frames accepted and rejected, with the gateway's reason (replay or stale, bad MAC, CRC error). |
| Emergency alert | Status, per-event pseudonym, recipients, Ed25519 key, ack latency, attempts and failures. |

## Run it

Needs: Python 3.10 or newer. Standard library only. Use the repo root as the working folder.

```bash
# replay a synthetic scenario (default port 8095)
python3 experimental/jury_dashboard/server.py --replay seizure_unresponsive
# open http://127.0.0.1:8095/

# follow the newest live run in $TRIAGE_RUN_DIR (default ~/.triage-guard/runs)
python3 experimental/jury_dashboard/server.py --live
python3 experimental/jury_dashboard/server.py --live ~/.triage-guard/runs/<run>.jsonl

# other port, faster replay
python3 experimental/jury_dashboard/server.py --port 8096 --replay can_attack --speed 2
```

The port can also be set with `TRIAGE_JURY_PORT`. The server binds to 127.0.0.1 only.

The page has these controls: a source picker (the live run or any scenario), Play/Pause (Space key), Restart, 1x / 2x / 4x, and a seek bar. Page links can preset a replay, for example `http://127.0.0.1:8095/?scenario=can_attack&speed=2`, or `...&at=34500&pause=1` to open paused at 34.5 s.

A run file given with `--replay FILE` gets its own picker entry, "Replay file: <title>", named from `run_start.data.title` (for example "Unresponsive"). The presets also work on it: `?at=49500&pause=1` acts on whatever replay is loaded, and `?scenario=<file name>` reloads that file (by its name only, never by path).

### Live vs replay

- **Live**: a green dot and "Live" in the top right, the run's own clock, and the footer names the file being followed. When a newer run file appears in the run folder, the dashboard switches to it.
- **Replay**: "Replay" with an outlined square and a hatch band, a hatched header, "Synthetic replay, not live" under the title, and the clock reads "Replay time". Playback controls only work in replay.

### Try it

1. `python3 experimental/jury_dashboard/server.py --replay seizure_unresponsive --speed 2`, then open the page.
2. At about 1.5 s after onset, Alert lights. The voice check runs two prompts, with no answer after about 21 s.
3. The gate answers Unresponsive, the safe stop is Requested, and the CAN gateway accepts the request. The vehicle goes through warning, decelerating and positioning, then stops. The alert is acknowledged in about 3-15 ms.
4. Pick "Replay: CAN attack" to see seven injected frames rejected while the real request is accepted.

## Scenarios

Generate the run files (default folder `$TRIAGE_RUN_DIR/synthetic/`, so live mode never picks them up):

```bash
python3 experimental/jury_dashboard/scenarios.py all          # or: --list, --out DIR, --seed N
```

| Name | What happens | Gate case used |
|---|---|---|
| `normal_drive` | Healthy driver, no request | N1 |
| `seizure_unresponsive` | Seizure-like motion, no answer, steering confirms: stop + alert ack | S1 |
| `cardiac_unresponsive` | Replayed VT-like ECG, driver slumps, no answer: stop + alert ack | C1 |
| `driver_answers` | Seizure-like motion, driver answers the first prompt: no stop, no alert | S3 |
| `can_attack` | Tampered, wrong-key, bit-error, replayed and delayed frames all rejected; the real request is accepted | S2 |
| `network_cut` | Cellular link down: the alert fails 4 times, the stop goes on, and the alert is delivered after the link returns | C1 / X4_NO_NETWORK |
| `camera_covered` | Camera unavailable for 16 s: the gate stays uncertain and makes no request | N1 |

What is real in a synthetic run:
- Gate decisions come from `src/triage_guard_cr01.decide`. They run on observations built from the gate's own `all_cases()` entries, using the current synthetic values. The inputs are logged in `data.obs`, so every decision can be checked again (see the tests).
- CAN verdicts come from `src/can_demo.SecOCSender` / `SecOCGateway`. Every frame, including the attacker's, goes through the real gateway checks.

What is made up: the sensor values, voice timing, vehicle motion and alert latencies. Every event has `data.simulated = true`. The ground truth (`scenario marker` events, `data.attack` on frames) is never fed to the gate. Wall times are fixed to 2026-11-01T09:00Z + t_ms, so the files are deterministic.

## Reading integration runs

The integration loop (`experimental/integration`) writes the same event format, with a few differences the page handles:

| What | How the page reads it |
|---|---|
| The gate trusts the voice answer for 1.5 s, so after the stop request its decisions fall back to "uncertain, no request" | The decision with `oem_request: true` is held for its episode (`data.episode`; for the whole run when decisions have no episode) and shown whenever the latest decision has no request. The line under the decision then reads "Held: the decision that started the stop, T+..". A decision for another episode releases it. |
| Driver answer in `hmi: {state, trusted}` (scenarios: `obs.hmi`) | Both are read for "Driver response?" |
| Timeline "Detection" | First `camera/cues` with `available` and `u_cam >= 0.80` or `alarm` (camera cues / camera motion), or first `ecg/signal` with `available` and `value >= 0.70` (ECG rhythm). The gate's first `local_warning` is the fallback. |
| CAN frames with `dir: "tx"` and `"rx"`, ids 0x100 / 0x101 | Only received frames are counted. "CAN accepted" is the first received `EVAL_MRM`, which the link reports with `detail: "ack"` after the vehicle's ACK. Reason `mac` reads "Bad MAC". |
| Event onset | Only a marker with `onset: true`; a run without one shows run time, never a guessed onset. |
| Upper-case cue names (`EYE_CLOSURE`, `HIGH_PERCLOS`, `HEAD_DROP`, `SLUMP`, `FACE_ABSENT`) | Mapped to the eyes / head / posture / face rows, like the scenarios' lower-case names. |
| `alert/sent` with `signed: false` (local record, no broker) | Signature reads "Not signed · local record"; a signed alert reads "<alg> · key <kid>". |

## Tests

```bash
python3 -m pytest experimental/jury_dashboard/tests -q      # 23 passed (the page tests need node)
```

The tests cover:
- valid telemetry and determinism
- every event flagged as simulated
- every gate event equal to `decide()` on its logged inputs
- the outcome of each scenario and the voice timing (about 22 s)
- every injected CAN frame rejected
- network failure followed by delivery
- replay order, speed, pause, seek and restart
- live following
- the HTTP and SSE endpoints
- the page script: it parses (`node --check`), and its own reducer, run under node, holds the stop decision per episode, takes detection from the first sensor, counts only received CAN frames, reads both cue vocabularies, never invents an onset and labels unsigned alerts
- replaying a run file: its title, its picker entry and reloading it by name

## Files

| Path | What |
|---|---|
| `server.py` | HTTP + SSE server and the inline page (`/`, `/events`, `/api/state`, `POST /api/control`, `/healthz`) |
| `scenarios.py` | Synthetic run generator |
| `tests/test_jury_dashboard.py` | Tests |
| `docs/*.png` | Screenshots at 1440x900, 1280x720 and 1024x768 (seizure and CAN attack, mid-run and end; network cut and camera covered at 1280) |
| `../telemetry/telemetry.py` | Shared event format (the docstring is the contract) |

## Disclosures

| Item | License | Use |
|---|---|---|
| Barlow Condensed 400/700 (`experimental/notification/fonts`) | SIL OFL 1.1 (`OFL.txt`) | Inlined as base64 in the page; no external request |
| Python standard library (`http.server`, `json`, `threading`, ...) | PSF | Server, generator |
| pytest | MIT | Tests only |
| Node.js (if installed) | MIT | Tests only: runs the page's reducer and checks the script parses |
| `src/triage_guard_cr01.py`, `src/can_demo.py` | This repository | Real gate decisions and CAN gateway checks |
| Design system (`DESIGN.md`, "Departure Board") | This repository | Colours, type, layout rules |

No models, datasets or external APIs are used. No camera, microphone, CAN hardware or broker is opened.
