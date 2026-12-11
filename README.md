<p align="center"><img src="docs/assets/banner.png" alt="TRIAGE-GUARD: a safe response to a driver's medical emergency should not depend on naming the disease" width="760"></p>

<p align="center"><b>TSYP14 CabinGuard-ADI Technical Challenge</b> · Phase 2 · Team <b>TRIAGE-GUARD</b></p>

<p align="center">
<a href="paper/main.pdf">Paper (IEEE, 5 pages)</a> ·
<a href="pitch/TRIAGE-GUARD_Pitch.pdf">Pitch deck</a> ·
<a href="PROJECT.md">Setup guide</a> ·
<a href="https://github.com/fromrandomimport1333/triage-guard">github.com/fromrandomimport1333/triage-guard</a>
</p>

A driver has a seizure on the motorway. Their eyes close, their head drops, and the car keeps going at
110 km/h with nobody in control. Stopping the car automatically sounds like the answer. But medical alarms are
mostly wrong: in the PhysioNet 2015 ICU challenge, 456 of 750 arrhythmia alarms were false. A car that brakes on
the motorway because of a false heart alarm causes the crash it was meant to prevent.

TRIAGE-GUARD sits between the cabin sensors and the car. It decides when the car may run its own safe stop, and it
never lets a medical label alone make that call.

**Three separate questions.** *Which event is suspected?* *Can the driver still act?* *May the car act?*
The car only acts on the second and third questions. A driver who faints for an unknown reason still gets
help, and a heart alarm with a driver who answers the voice check never stops the car.

<p align="center"><img src="docs/assets/three_questions.png" alt="The three questions: suspected event, driver capacity, permission for the vehicle to act" width="760"></p>

## Contents
1. [What it does](#what-it-does)
2. [How it works](#how-it-works)
3. [Run it](#run-it)
4. [Results](#results)
5. [Tests and evaluation](#tests-and-evaluation)
6. [Limitations](#limitations)
7. [Repository](#repository)
8. [Our contribution](#our-contribution)
9. [Disclosures](#disclosures)
10. [Team](#team)

## What it does
It covers the full chain: from cabin sensors, to a decision, to an authenticated stop request on CAN FD, to a safe
stop in the CARLA simulator, to a signed alert for emergency services. It does not diagnose disease, and it has no
clinical validation.

| | Feature | Example |
|---|---|---|
| **F1** | Watches the driver with a webcam | Eyes closed, head dropped, body slumped, rhythmic shaking (MediaPipe face and pose) |
| **F2** | Asks the driver, out loud | Chime, then *"Driver, are you okay?"* twice. Any speech counts as an answer |
| **F3** | Reads the heart rhythm | Ventricular tachycardia flagged 1.6 s after onset, from a replayed ECG or an ESP32 + AD8232 board |
| **F4** | Uses the steering wheel as a second witness | No steering input in CARLA confirms what the camera sees |
| **F5** | Decides with explicit, testable rules | Stop request only if: no answer **and** camera **and** steering agree **and** the car says it can stop |
| **F6** | Talks to the car over a secured CAN FD frame | 32 bytes with CRC-16, AES-CMAC tag, replay counter, 500 ms freshness. Forged frames are rejected |
| **F7** | Lets the car run its own safe stop | Hazards on, slow down, move to the rightmost lane, stop, hand brake |
| **F8** | Sends a signed, pseudonymised alert | MQTT over mutual TLS, Ed25519 signature, a new vehicle pseudonym per event, kept and resent if the network drops |
| **F9** | Shows everything live | Jury dashboard (port 8095) and a mock emergency-services dashboard (port 8090) |

## How it works

### Architecture

```mermaid
flowchart LR
    subgraph CABIN["Cabin: raw data never leaves"]
        CAM["Webcam<br/>MediaPipe face + pose"]
        MIC["Microphone + speaker<br/>voice check"]
        ECG["ECG<br/>replay or ESP32 + AD8232"]
        STR["Steering<br/>CARLA hero car"]
    end
    subgraph GATE["Safety gate, every 100 ms"]
        OBS["Observation<br/>value + quality + age per source"]
        DEC["Three decisions<br/>event · capacity · request"]
        WD["Watchdog<br/>crash or silence = unavailable"]
    end
    subgraph CAR["Vehicle: CARLA 0.9.15"]
        NODE["Vehicle node<br/>CRC · MAC · counter · freshness"]
        MRM["Safe stop<br/>hazards · slow · right lane · stop"]
    end
    EMS["Emergency services<br/>mock dashboard :8090"]
    JURY["Jury dashboard :8095"]

    CAM --> OBS
    MIC --> OBS
    ECG --> OBS
    STR --> OBS
    WD -.-> OBS
    OBS --> DEC
    DEC -- "CAN FD 32 B, AES-CMAC" --> NODE
    NODE -- "STATUS 48 B, ack + position" --> DEC
    NODE --> MRM
    DEC -- "MQTT + mutual TLS, Ed25519" --> EMS
    DEC -. telemetry .-> JURY
```

<p align="center"><img src="docs/assets/pipeline.png" alt="The full chain as built: real sensors, safety gate, secure CAN FD, CARLA safe stop, emergency alert" width="760"></p>

### Components

- **Vision** (`src/vision/`, Python): MediaPipe face and pose landmarks turned into eye closure, head drop, slump,
  face presence and a rhythmic-motion score, each with a quality value.
- **Voice HMI** (`experimental/voice_hmi/`, Python): plays a chime and a pre-rendered prompt, listens for 5 s with
  an energy-based voice detector, and asks twice. The result is *answered*, *no answer* or *unknown* (microphone broken).
- **ECG and sensors** (`src/ecg_sim/`, `firmware/ecg_esp32/`, Python and Arduino): a real-time rhythm detector on
  replayed rhythms or on an ESP32 + AD8232 over a CRC-checked serial link, plus the steering evidence.
- **Safety gate** (`src/`, `experimental/integration/`, Python): the CR-01 decision rules, the 100 ms loop, the
  watchdog and the telemetry log. Every run is a JSONL file you can replay.
- **CARLA and secured CAN** (`carla_can/`, Python): the vehicle node that checks each frame, CARLA's
  `manual_control.py` with the CAN node added, and the safe-stop state machine.
- **Emergency notification** (`experimental/notification/`, Python): Mosquitto broker with mutual TLS, signed alerts,
  per-event pseudonyms, a store-and-forward queue and the mock EMS dashboard.
- **Jury dashboard** (`experimental/jury_dashboard/`, HTML and Python): follows a live run or replays a recorded one.

### The decision rules

The gate answers three questions on every 100 ms tick. Missing or stale data is never read as "normal".

```mermaid
flowchart TD
    A["Cabin cue<br/>eyes closed, head drop, ECG alarm"] --> B{"Voice check:<br/>did the driver answer?"}
    B -- "yes" --> R["Responsive<br/>no stop, warning only"]
    B -- "microphone broken" --> U1["Uncertain<br/>no stop"]
    B -- "no answer, twice" --> C{"Camera AND steering<br/>both confirm, fresh, good quality?"}
    C -- "no" --> U2["Uncertain<br/>no stop"]
    C -- "yes" --> D["Unresponsive: capacity lost"]
    D --> E{"Car inside its operating domain<br/>and able to stop?"}
    E -- "no" --> V["VERIFY only<br/>car declines"]
    E -- "yes" --> S["SAFE_STOP request on CAN FD<br/>+ signed alert to EMS"]
    M["Suspected event<br/>seizure-like · cardiac · unknown"] -. "shapes the alert,<br/>never the stop" .-> S
```

| Rule | When | Result |
|---|---|---|
| Source valid | quality ≥ 0.55 (medical sources) or ≥ 0.75 (capacity sources), and younger than 1.5 s | the source counts, otherwise "unavailable" |
| Seizure-like | rhythmic motion ≥ 0.70 and no cardiac alarm first | label *seizure-like* |
| Cardiac rhythm | ECG alarm ≥ 0.70, before or without the motion | label *cardiac rhythm* |
| Unknown | anything else, including lost sensors | label *unknown*. A valid answer, and it still allows a stop |
| Unresponsive | no voice answer **and** camera **and** steering ≥ 0.80 | capacity lost |
| Stop request | unresponsive **and** the car reports it can stop | SAFE_STOP on CAN, alert to EMS |
| Never cancel | the gate goes silent after the stop started | the car finishes its stop. After 300 ms of silence it reads NONE and starts nothing new |

### What happens when a driver faints

Timings are medians from the 200-episode evaluation and the real CARLA runs.

```mermaid
sequenceDiagram
    autonumber
    participant D as Driver
    participant G as Safety gate
    participant V as Vehicle node (CARLA)
    participant E as Emergency services
    D->>G: eyes close, head drops (t = 0)
    Note over G: episode opened after 0.04 to 0.15 s
    G->>D: chime + "Driver, are you okay?"
    G->>D: second prompt, 5 s listening each
    Note over G: no answer + camera + steering<br/>request at about 21.7 s
    G->>V: SAFE_STOP (32 B, AES-CMAC, counter)
    V-->>G: accepted in 15 ms (real CARLA)
    G->>E: signed alert over mutual TLS
    E-->>G: ack in 2.65 ms (loopback)
    Note over V: hazards, slow down,<br/>rightmost lane, stop
    V-->>G: stopped + position, 3.2 s after accept
```

The voice check is the long part: about 21 s for two prompts. That delay is our safety margin against a false stop,
and it is the main thing to tune with clinicians.

## Run it
Needs Python 3.10 or newer. Docker or Mosquitto 2.x for the alerts. For the live demo: CARLA 0.9.15 on a PC with a
GPU, a webcam and a microphone. Full setup, Windows commands and troubleshooting: [`PROJECT.md`](PROJECT.md).

```bash
git clone https://github.com/fromrandomimport1333/triage-guard.git && cd triage-guard
python -m venv .venv && source .venv/bin/activate       # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements-demo.txt
python experimental/notification/make_certs.py          # once: test certificates in ~/.triage-guard/certs
cd carla_can && python can_link.py genkey && cd ..      # once: CAN key in carla_can/can_key.hex (never commit it)
```

**Quickest check (no hardware, about 3 s):**

```bash
python -m experimental.integration.run --scenario unresponsive
```

**Full chain with both dashboards, no CARLA (about 1 min):**

```bash
python experimental/backup_demo/backup_demo.py           # jury dashboard :8095 · EMS dashboard :8090
```

On Linux, if the native broker is blocked, run `export DOCKER_CONTEXT=default TRIAGE_BROKER=docker` first.

**Live demo with CARLA, webcam and microphone** (one PC, one terminal per line; see [`PROJECT.md`](PROJECT.md) → "The live demo"):

```bash
CarlaUE4.exe -dx11 -quality-level=Low                                   # then: python carla_can/load_map.py Town04
cd carla_can && python drive.py                                         # the car + CAN node
python experimental/notification/broker.py                              # MQTT broker, port 8884
python experimental/notification/dashboard.py                           # http://127.0.0.1:8090
python experimental/jury_dashboard/server.py --live                     # http://127.0.0.1:8095
python -m experimental.integration.run --webcam --voice mic --can vehicle --vehicle carla \
    --steering carla --ecg detector:normal --notify --duration 300
```

**Try it:** start the backup demo and press Enter. On the jury dashboard you will see the driver faint, 10 forged CAN
frames rejected for a bad MAC, two voice prompts with no answer, the stop request accepted, the car stop with hazards
on, and one signed alert acknowledged on the EMS dashboard. Press Enter again for the `responsive` run: same head
drop, but the driver answers, and nothing stops.

All sensor data in the scripted runs is synthetic. No real person's data is in the repository.

## Results

### The jury dashboard during a run

<p align="center"><img src="docs/assets/jury_dashboard_stopped.png" alt="Jury dashboard at the end of a live run: driver unresponsive, 10 forged CAN frames rejected, stop accepted, car stopped, alert acknowledged" width="820"></p>

A full `can_attack` run, live: the driver stopped answering, the camera and steering confirmed it, the request
went out 82 ms after "no answer" and the car accepted it 101 ms later. Meanwhile, 10 forged frames claiming
"NONE" were rejected for a bad MAC, and the signed alert was acknowledged in 100 ms.

<p align="center"><img src="docs/assets/jury_dashboard_attack.png" alt="Jury dashboard replay of a seizure-like event with corrupted, replayed and forged CAN frames all rejected" width="820"></p>

A seizure-like event under four attacks: a bus bit error (CRC), a replayed frame and a replayed request (counter and
freshness), and a forged cancel (MAC). All four were rejected, and the genuine request went through.

<p align="center"><img src="docs/assets/ems_dashboard.png" alt="Mock emergency-services dashboard with one signed, pseudonymised alert" width="820"></p>

What emergency services receive: the suspected event, the capacity state, the time, the position and a
per-event vehicle pseudonym, with a verified Ed25519 signature. No video, audio or ECG.

### E1: classification on 200 randomised episodes

40 episodes per class, run through the real integrated loop with scripted sensor streams. Timing, quality and
noise are random, and 1 episode in 5 has a sensor fault (ECG lost or poor camera quality).

<p align="center"><img src="docs/assets/confusion.png" alt="Confusion matrix: every event got a stop request, no normal or responsive driver did; seizure-like 40/40, cardiac 38/40 with 2 unknown after ECG loss" width="720"></p>

| Measure | Result | 95 % CI |
|---|---|---|
| Stop request when the driver was really incapacitated | 120 / 120 (100 %) | 96.9–100 % |
| No stop for normal or responsive drivers | 80 / 80 (100 %) | 95.4–100 % |
| Seizure-like labelled correctly | 40 / 40 | |
| Cardiac labelled correctly | 38 / 40. The other 2 had lost their ECG, so *unknown* was the right answer, and they still got a stop | |
| Faulted episodes handled correctly | 39 / 39, none read as "normal" | |

### E1b: the threshold does what it says

The same unresponsive episodes, with the steering evidence fixed at each level from 0.50 to 1.00:

<p align="center"><img src="docs/assets/steering_sweep.png" alt="Stop requests are 0 % at every steering level up to 0.75 and 100 % from 0.80" width="720"></p>

No stop below the 0.80 threshold, always a stop above it. The rules are predictable, so they can be checked.

### E2: ECG detector

<p align="center"><img src="docs/assets/ecg_latency.png" alt="ECG alarm latency: VT 1.6 s, VT with mains noise 1.6 s, VF 1.6 s, asystole 3.1 s, bradycardia 6.4 s" width="720"></p>

All 100 dangerous runs (5 rhythms × 20) were caught, with 0 false alarms on 7 benign signals (normal rhythm, sinus
tachycardia, SVT, atrial fibrillation, ectopic beats, mains hum, motion artefact). A lead-off is reported as
unavailable within 0.1 s, a data dropout within 1.1 s. On real ICU data (PhysioNet 2015, 225 held-out records), the
Phase 1 alarm verifier kept 86 of 88 true alarms.

### E3: latency

| Stage | Latency |
|---|---|
| ECG onset → alarm (VT / VF / asystole / bradycardia) | 1.6 / 1.6 / 3.1 / 6.4 s |
| Camera cue → episode opened | 0.04–0.15 s |
| Cue → stop request, including the voice check | 21.7 s (p95 21.8 s) |
| Voice result → request → CAN accepted | 53–82 ms + 101 ms |
| SAFE_STOP received → accepted (real CARLA) | 15 ms |
| Accepted → car held stopped (real CARLA) | 3.2 s |
| Alert sent → acknowledged, signed (loopback, p95) | 2.65 ms (12.7 ms) |
| One gate tick | under 14 ms on a laptop CPU |

### E4 and E5: failures and attacks

| Scenario | What stops it | Result |
|---|---|---|
| Replayed SAFE_STOP | counter | rejected |
| NONE changed into SAFE_STOP, CRC recomputed | AES-CMAC | rejected |
| Wrong key, flipped tag byte | AES-CMAC | rejected |
| Flipped header byte, wrong length | CRC, length | rejected |
| Old frame after a node restart | freshness (500 ms) | rejected |
| Gate goes silent | 300 ms timeout | car reads NONE |
| Broker down, restart, link cut, link frozen | queue, retry, keep-alive | delivered |
| Wrong CA, rogue certificate, plaintext | mutual TLS | refused |
| Unsigned, rogue-signed or modified alert | Ed25519 | rejected |
| Camera module crashes mid-run | watchdog | marked unavailable, no stop, loop continues |
| Camera covered, microphone stalled | quality and freshness | uncertain, no stop |

## Tests and evaluation

```bash
python -m pytest tests -q                                  # 648 tests: ECG 199, vision 69, voice 61, notification 58,
                                                           #   integration 54, gate/policy/Phase 1 cardiac 207
python carla_can/test_can_link.py                          # 16/16 CAN link and attack tests
python -m experimental.evaluation.eval_episodes            # E1 + sweep, 200 episodes, about 70 s -> results/eval_episodes/
python experimental/notification/failure_demos.py          # 8/8 network and forgery demos (needs the broker)
python experimental/notification/run_demo.py --events 20   # alert latency
python run_cardiac_benchmark.py                            # Phase 1 PhysioNet benchmark (needs the dataset, see docs/REPRODUCE.md)
```

- Last full run, Linux, Python 3.14: 646 passed, 1 skipped (optional offline dataset), 1 expected failure.
  The suite also passed on the Windows demo laptop with Python 3.10.
- Ground truth in E1 comes from the scenario generator, not from the gate. Every episode is written to
  `results/eval_episodes/episodes.csv`, and the summary to `summary.json`.
- Every reported number has its source file in [`docs/EVIDENCE_INDEX.md`](docs/EVIDENCE_INDEX.md) and its command
  in the paper's Table IV.

<details>
<summary>Phase 1 research scripts</summary>

| Command | Scope |
|---|---|
| `python run_cr01.py` | 35 synthetic legacy-policy and onset-order scenarios |
| `python run_experiment.py` | Baseline comparison on 24 synthetic legacy cases |
| `python run_assurance_cases.py` | 20 strict capacity-policy cases |
| `python -m src.can_demo` | Phase 1 16-byte request frame, replay and tampering checks |
| `python run_scenario_demo.py` | Five synthetic driver-state scenarios |
| `python run_temporal_demonstration.py` | Request and status timing |
| `python run_counterfactual_audit.py` | Finite-domain synthetic policy checks |
| `python run_cusum_demo.py --enable-cusum` | Optional sequential monitor on synthetic data |
| `python scientific_audit.py` | Intervals, paired comparisons and abstention analysis for the cardiac benchmark |

`results/cardiac/` holds the frozen features, splits, models and metrics. `results/scientific_audit/` holds the
diagnostic analyses. The benchmark measures ICU alarm verification, not driver-event detection.
</details>

## Limitations
- **The camera has not been measured per class on real faces.** E1 uses scripted sensor streams. It validates the
  fusion and decision logic, not perception. Acted episodes with volunteers come next.
- **Cardiac events are replayed.** They cannot be induced in a person. The same detector reads the ESP32 board live.
- **Right-lane positioning is unit-tested, not yet run in real CARLA.** The stop itself was run in real CARLA.
- **Any speech counts as an answer**, so a passenger or the radio could prevent a stop. Muting the radio during
  the check and a keyword check are planned.
- **Keys sit in files**, not in an HSM. Anyone with the key can forge requests, but a request can only ask the car
  to run its own stop: it carries no brake, torque or path.
- **No clinical validation.** Thresholds are engineering defaults.

Details: [`docs/SAFETY_AND_LIMITATIONS.md`](docs/SAFETY_AND_LIMITATIONS.md) and the paper's Section VII.

## Repository
| Folder | What it is |
|---|---|
| [`src/`](src) | Decision rules (CR-01), the vision pipeline (`src/vision`), the ECG module (`src/ecg_sim`), the Phase 1 CAN demo |
| [`experimental/integration/`](experimental/integration/README.md) | The 100 ms gate loop that wires every module together, with scenarios and telemetry |
| [`carla_can/`](carla_can/CAN_MODULE_README.md) | CAN FD link (AES-CMAC), vehicle node, safe stop, CARLA `drive.py` |
| [`experimental/voice_hmi/`](experimental/voice_hmi/README.md) | Voice check: prompts, microphone back ends, voice detector |
| [`experimental/notification/`](experimental/notification/README.md) | MQTT broker with mutual TLS, signed alerts, EMS dashboard, failure demos |
| [`experimental/jury_dashboard/`](experimental/jury_dashboard) | Live and replay dashboard for the jury |
| [`experimental/backup_demo/`](experimental/backup_demo/README.md) | One-command demo without CARLA |
| [`experimental/evaluation/`](experimental/evaluation) | The 200-episode evaluation and the threshold sweep |
| [`firmware/ecg_esp32/`](firmware/ecg_esp32) | ESP32 + AD8232 ECG front end |
| [`models/`](models) | MediaPipe face and pose model files |
| [`tests/`](tests) | 648 automated tests |
| [`results/`](results) | Raw results (CSV, JSON) behind every number |
| [`paper/`](paper) | IEEE paper, LaTeX source and PDF |
| [`pitch/`](pitch) | Slidev pitch deck, [speaker notes (PDF)](pitch/speaker_notes.pdf) and pitch preparation |
| [`docs/`](docs) | Architecture, protocols, evidence index, safety and limitations |

## Our contribution
**Built by us:** the three-decision gate and its rules, the 100 ms integration loop with its watchdog and telemetry,
the vision features on top of MediaPipe landmarks, the voice check and its voice detector, the ECG rhythm detector
and the ESP32 firmware, the CAN FD frame format with its checks and the vehicle node, the safe-stop state machine in
CARLA (including right-lane positioning), the signed and pseudonymised alert with store-and-forward, both
dashboards, the 200-episode evaluation, all 648 tests, the paper and the deck.

**Reused:** MediaPipe face and pose models, CARLA and its `manual_control.py`, Mosquitto, the PhysioNet 2015 dataset
(Phase 1 benchmark), Piper voices for the pre-rendered prompts, and the open-source libraries below.

## Disclosures
| Type | Name | Link | How we use it |
|---|---|---|---|
| Model | MediaPipe Face Landmarker and Pose Landmarker Lite (Apache-2.0) | [mediapipe](https://github.com/google-ai-edge/mediapipe) | Face and body landmarks from the webcam (`models/`) |
| Model | Piper voices `en_US-ljspeech-medium`, `fr_FR-siwis-medium` | [piper-voices](https://huggingface.co/rhasspy/piper-voices) | Renders the prompt WAVs once, offline. Not run in the car |
| Dataset | PhysioNet/CinC Challenge 2015 (ODC-By 1.0) | [physionet.org](https://physionet.org/content/challenge-2015/) | Phase 1 cardiac alarm benchmark. Not in the repo |
| Simulator | CARLA 0.9.15 (MIT code, CC-BY assets) | [carla.org](https://carla.org) | The vehicle, Town04, Traffic Manager for the safe stop |
| Broker | Eclipse Mosquitto 2 (EPL-2.0 / EDL-1.0) | [mosquitto.org](https://mosquitto.org) | MQTT broker with mutual TLS |
| Library | python-can (LGPL-3.0) | [python-can](https://github.com/hardbyte/python-can) | Virtual and real CAN FD bus |
| Library | cryptography (Apache-2.0 / BSD) | [cryptography](https://github.com/pyca/cryptography) | AES-CMAC, Ed25519, certificates |
| Library | paho-mqtt (EPL-2.0 / EDL-1.0) | [paho](https://github.com/eclipse/paho.mqtt.python) | MQTT client |
| Library | OpenCV, NumPy, SciPy, scikit-learn, pandas, wfdb, sounddevice, msgpack, matplotlib, pytest | PyPI | Video, signal processing, Phase 1 models, audio, tests, charts |
| Tools | Slidev (MIT), LaTeX with IEEEtran | [sli.dev](https://sli.dev) | Pitch deck and paper |

The voice prompts, the ECG rhythms and all scenario data are synthetic. Pinned versions: `requirements-demo.txt`
and `requirements-lock.txt`.

## Team
**TRIAGE-GUARD**, 4 members: vision · voice HMI and emergency notification · CARLA and secured CAN · ECG and
sensors. Integration done together.

Built for the TSYP14 CabinGuard-ADI Technical Challenge.
