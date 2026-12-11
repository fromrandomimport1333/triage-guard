# TRIAGE-GUARD: pitch preparation

Printable speaker notes: `pitch/speaker_notes.pdf` (LaTeX source `pitch/speaker_notes.tex`). Deck: `pitch/TRIAGE-GUARD_Pitch.pdf` (source `pitch/slides.md`, presenter view: `cd pitch && npm run dev`, then open `/presenter`).
Paper: `paper/main.pdf`. Every number below comes from the paper, `PROJECT.md` or `results/`.

## 1. Format (from the brief)

| Part | Time | Language |
|---|---|---|
| Presentation | 4 min | English |
| Live demo | 2 min | English |
| Q&A | 2 min | English |

Score: Live pitch 5 pts. The jury also scores cybersecurity and privacy (15), code quality and reproducibility (15) and report quality (10), so the talk points at the paper and the repo.

## 2. Speaker split (4:00)

Two speakers, alternating so no one talks for more than about a minute. Target pace: about 140 words per minute.

| # | Time | Speaker | Slide | Words |
|---|---|---|---|---|
| 1 | 0:00–0:15 | Person 1 | 1 Title | 34 |
| 2 | 0:15–0:45 | Person 1 | 2 The problem | 70 |
| 3 | 0:45–1:20 | Person 2 | 3 Three questions | 85 |
| 4 | 1:20–2:25 | Person 2 | 4 What we built | 148 |
| 5 | 2:25–3:05 | Person 1 | 5 Results: classification | 90 |
| 6 | 3:05–3:30 | Person 2 | 6 Latency, safety, security | 57 |
| 7 | 3:30–3:50 | Person 1 | 9 Limits | 41 |
| 8 | 3:50–4:00 | Person 1 | 10 Close | 18 |

Person 1: 1:45. Person 2: 2:05 + 0:10 of handoffs. Slides 7–8 (demo, jury view) belong to the demo slot.

### Script

**1. Person 1 (0:15).** "Good morning. We are TRIAGE-GUARD. In four minutes: why a car should never stop on a medical label alone, what we built to fix that, and what we measured. Then a two-minute live demo."

**2. Person 1 (0:30).** "About one syncope patient in ten has lost consciousness while driving, and heart rhythm problems are a leading cause. But medical alarms are mostly false: in the PhysioNet ICU challenge, 456 of 750 arrhythmia alarms were false. A car that keeps going with an unconscious driver is dangerous. A car that stops on a false alarm is dangerous too. So our rule: a medical label alone never stops the car."
→ *"So how do we decide when the car may act?"*

**3. Person 2 (0:35).** "We split one classifier into three questions. One: which event is suspected? Seizure-like, cardiac, normal, or unknown, and unknown is a valid answer. Two: can the driver still act? That needs no answer to a spoken check, plus two independent sources, the camera and the steering. Three: may the car act? Only if capacity loss is confirmed and the vehicle says it can stop safely. The medical label is not part of that decision. A driver who faints for an unknown reason still gets help."

**4. Person 2 (1:05).** "This is the chain we built and run. A real webcam with MediaPipe face and pose gives eye closure, head drop, slump and a rhythmic-motion score. A real microphone runs the voice check. The ECG path takes a replay or an ESP32 with an AD8232, and steering comes from CARLA. The safety gate answers the three questions every 100 milliseconds; every source carries its quality and age, and a watchdog marks any module that crashes or goes silent as unavailable. The gate's only path to the car is a 32-byte CAN FD frame with a CRC and an AES-CMAC tag, a counter against replay and a 500-millisecond freshness window. The car runs its own stop: hazards, slow down, move to the right lane, stop. In parallel, a signed, pseudonymised alert goes to emergency services over mutual TLS. In real CARLA, the stop request was accepted in 15 milliseconds."
→ *"Does it work? Here are the results."*

**5. Person 1 (0:40).** "We tested the integrated loop on 200 randomised episodes in five classes, with a sensor fault in one episode in five. Every event got a stop request. No normal or responsive driver did. Seizure-like was labelled correctly 40 of 40, cardiac 38 of 40: the other two had lost their ECG, so the label fell back to unknown, and the car still stopped. Our ECG detector found all 100 simulated dangerous rhythms with no false alarm. These inputs are scripted: this validates the decisions, not the camera on real faces."
→ *"And how fast and how safe is it?"*

**6. Person 2 (0:25).** "The ECG flags a ventricular tachycardia in 1.6 seconds and the gate reacts in under 150 milliseconds. The voice check takes about 21 seconds: that is our safety margin and our main tuning knob. Every attack we tried was rejected for the right reason: 16 of 16 CAN tests and 8 of 8 network and forgery demos."

**7. Person 1 (0:20).** "To be honest: the camera has not been measured per class on real faces yet. Cardiac events are replayed. Right-lane positioning has not run in CARLA yet. Our pipeline can now measure all three, with acted episodes as the next step."

**8. Person 1 (0:10).** "Medical cause, observed incapacity, permission to intervene: three decisions, designed and tested separately. Now let us show you."

## 3. Demo runbook (2:00)

### Roles

| Person | Job |
|---|---|
| Person 1 | Narrates, points at the jury dashboard (8095) and the EMS dashboard (8090), watches the clock and calls the switch to backup |
| Person 2 | Runs the demo machine: `drive.py` window and the replay attack (live), or presses Enter (backup) |
| Actor | Sits in front of the webcam for the live path (a teammate if allowed, otherwise Person 2). Not needed for the backup path |

### Live path (CARLA PC, Windows)

Start 10 minutes before the slot, in this order (`PROJECT.md` → "The live demo"), with `TRIAGE_CAN_KEY_FILE` and `TRIAGE_BROKER=native` set in every terminal:

1. `CarlaUE4.exe -dx11 -quality-level=Low`, then `python carla_can/load_map.py Town04`
2. `cd carla_can; python drive.py`
3. `python experimental/notification/broker.py`, then `python experimental/notification/dashboard.py` (8090)
4. `python experimental/jury_dashboard/server.py --live` (8095)
5. `python -m experimental.integration.run --webcam --voice mic --mic-backend sounddevice --mic-device <index> --can vehicle --vehicle carla --steering carla --ecg detector:normal --notify --duration 300`

During the run: `python carla_can/send_request.py replay` → `drive.py` prints `REJECT replay`.

### Backup path (any laptop, no CARLA)

```bash
export DOCKER_CONTEXT=default        # Linux laptop only: the broker needs docker's default engine
python experimental/backup_demo/backup_demo.py --scenarios can_attack responsive
```

Start it before the slot. It opens both dashboards, then waits for Enter before each scenario.
Say once: *"Here the sensor inputs and the car motion are scripted. The gate, the CAN checks and the signed alert are real."*

### Narration, backup `can_attack` run (times = run clock on the jury dashboard)

| Run time | On screen | Say |
|---|---|---|
| 0–3 s | Sensors online, normal driving | "Normal driving. All sources online, with their quality." |
| 3–4 s | CAN panel: **Rejected 10, BAD MAC** | "An attacker injects forged stop frames. Rejected: bad MAC. The car ignores them." |
| 8 s | Event onset (acted faint) | "Now the driver faints." |
| 9.5 s | Top band: **Alert** | "Eyes closed, head dropped: the gate opens an episode." |
| 10–31 s | **Verification**, two prompts | "The car asks: *Driver, are you okay?* Twice. No answer." (stay quiet for a few seconds, let the jury hear it) |
| 31 s | **Unresponsive**, safe stop requested, CAN accepted | "No answer plus camera plus steering: incapacity confirmed. The genuine request is accepted." |
| 31 s | Emergency alert **Acknowledged**, about 100 ms | "A signed, pseudonymised alert is acknowledged by emergency services." |
| 31–44 s | Deceleration → Positioning → **Safe stop** | "Hazards on, slows down, moves right, stops." |
| 50 s | Run ends, press Enter for `responsive` | "Same head drop, but this time the driver answers." |
| +30 s | No request, no alert | "No stop. The verification step prevents the false alarm." |

The two runs take about 80 s plus talk. If time is short, stop after `can_attack`.

Live path: same story, but Person 2 launches the replay attack once the car is driving, and the car really stops in CARLA.

### Switch rule

- If CARLA, `drive.py` or the gate is not running **2 minutes before the slot**, use the backup. No debugging on stage.
- If the live run freezes for more than 10 seconds during the demo, Person 1 says "switching to our recorded run" and starts the backup (or the demo video).
- Last resort: `python experimental/backup_demo/backup_demo.py --replay` (jury dashboard only, labelled "Replay").

### Pre-flight checklist (the hour before)

- [ ] Both laptops charged, chargers plugged in, notifications off, screen sleep off
- [ ] Projector tested at 1280×720 or wider; dashboards readable from the back
- [ ] Backup laptop: `export DOCKER_CONTEXT=default`, run `backup_demo.py --scenarios can_attack --auto --no-browser` once and check the last line shows `10 forged CAN frames rejected` and `1 signed alert`
- [ ] CARLA PC: CARLA up on Town04, `drive.py` shows CAN status, gate starts, no `REJECT stale` / `REJECT mac`
- [ ] Microphone index checked (`--list-devices`); room noise tested with the voice check
- [ ] Webcam sees the actor's face and shoulders in the room's light
- [ ] Deck open in presenter view; demo video on the desktop as a third fallback
- [ ] Person 1 owns the clock

## 4. Q&A prep

Keep answers short: 2–3 sentences, then stop.

| # | Question | Answer | Who |
|---|---|---|---|
| 1 | Why rules and not machine learning? | The gate is safety logic, so it must be predictable and testable: the sweep shows exactly 0 % requests below the 0.80 threshold and 100 % above. The perception layer (MediaPipe) and the rhythm model are learned or signal-based; the decision that moves the car is not. | Person 2 |
| 2 | 100 % on synthetic data: why should we trust it? | It tests the decision chain under random timing, quality and faults, not perception, and we say that on the slide. The value is that no fault turned into a wrong stop or a missed stop. Real-data evidence is the PhysioNet benchmark: 97.7 % of true alarms kept on 225 held-out ICU records. | Person 1 |
| 3 | How accurate is the camera on real faces? | Not measured per class yet; that is our first limitation. The vision module runs live on the webcam, and the next step is acted episodes with consenting volunteers. | Person 1 |
| 4 | 21 seconds of voice check is long. | It is two prompts with 5-second listening windows, chosen as a safety margin. One prompt would bring the request near 10 seconds, but then one missed answer counts as unresponsive. That trade-off should be set with clinicians, not by us. | Person 2 |
| 5 | What about false alarms? | A label alone never stops the car; it needs no answer plus camera plus steering. In 80 normal and responsive episodes, with glances, talking and gestures, there was no stop request. | Person 1 |
| 6 | Privacy, GDPR? | Video, audio and ECG never leave the cabin; only features do. The alert holds the event, capacity, time and position, with a per-event pseudonym, so EMS cannot link two events to one car. The medical label is marked "suspected". | Person 1 |
| 7 | Why a 32-byte frame with a full AES-CMAC instead of a 16-byte SecOC frame? | The full 16-byte tag and a 32-bit counter give stronger forgery and replay protection, at the cost of CAN FD payload size. Our Phase 1 design had a 16-byte frame with a truncated tag; the paper explains the change. | Person 2 |
| 8 | Where are the keys? | Generated locally, never in the repo: the CAN key from a file or an environment variable, certificates in the user folder. In a real car they would live in an HSM; that is listed as future work. | Person 2 |
| 9 | What if the attacker has the key? | Then they can forge requests; that is the residual risk in our threat model. Even so, the frame has no brake, torque or trajectory field: it can only ask the car to run its own stop, which the car can decline outside its ODD. | Person 2 |
| 10 | CARLA is not a real car. | Right. The vehicle is simulated, but the CAN link and checks are real code running across processes, and the car decides how to stop. A real vehicle would replace CARLA behind the same frame. | Person 2 |
| 11 | The ECG is replayed, not a real sensor? | Cardiac events cannot be induced, so we replay records in real time. The same detector reads an ESP32 with an AD8232 over a CRC-checked serial link, and lead-off or dropout is reported as unavailable within 0.1 s and 1.1 s. | Person 1 |
| 12 | Does the car really move to the right lane? | The logic is implemented and unit-tested: it changes lanes right until no same-direction lane is left, eases toward the shoulder, then stops. It has not yet run in real CARLA; if traffic blocks it for 20 seconds, it stops in its lane. | Person 2 |
| 13 | Clinical validation? | None, and we claim none. Thresholds are engineering defaults; the next step is review with clinicians. | Person 1 |
| 14 | What if the gate itself crashes? | Its CAN frames stop, and after 300 ms of silence the vehicle reads NONE. A stop that has already started continues; the gate never cancels it. | Person 2 |
| 15 | What if a module crashes? | The watchdog marks it unavailable, logs a health event, and the loop continues. Missing data is never read as normal. We demo a camera crash in the backup run. | Person 2 |
| 16 | A passenger or the radio answers the voice check? | Known limitation: any speech counts as an answer, so the car would not stop. Lowering the radio during the check over CAN is planned; passenger speech would need a keyword check. | Person 1 |
| 17 | Stroke or hypoglycemia? | Out of scope for the label. But if the driver becomes unresponsive, the capacity path still requests the stop with the label "unknown". | Person 1 |
| 18 | Can it scale, what does it cost? | It runs on a CPU at a 100 ms tick (under 14 ms per tick in our runs), with a webcam and a microphone most cars already have. The ECG front end is a low-cost board. | Person 2 |
| 19 | How can we reproduce your results? | One command per result, listed in `PROJECT.md` and in the paper: 648 tests, the 200-episode evaluation in about 70 seconds, the CAN and notification demos. | Person 2 |

## 5. Rehearsal plan (today)

| Run | What | Pass if |
|---|---|---|
| 1 | Each speaker alone, with a timer, reads their part twice | within ±3 s of their slot |
| 2 | Full 4-minute talk, slides only | 3:50–4:00, handoffs smooth |
| 3 | **Full rehearsal A:** talk + live CARLA demo + 2 min of Q&A from the table above (one person asks) | demo fits 2:00 |
| 4 | **Full rehearsal B:** talk + **backup demo** on the Linux laptop | switch takes under 10 s |
| 5 | Q&A drill: random questions, 30 s per answer | each owner answers without notes |

Fix only timing and wording after run 4. No code changes on the demo machines after the last full rehearsal.
