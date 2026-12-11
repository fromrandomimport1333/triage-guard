---
theme: default
title: TRIAGE-GUARD
info: TSYP14 CabinGuard-ADI, Phase 2 pitch. 4 min presentation + 2 min demo + 2 min Q&A.
colorSchema: dark
aspectRatio: 16/9
canvasWidth: 1120
fonts:
  sans: Barlow
  mono: JetBrains Mono
  provider: none
transition: slide-left
layout: cover
class: cover
---

<div class="kicker">TSYP14 · CabinGuard-ADI · Phase 2</div>

# TRIAGE-GUARD

<div class="lead">A safe response to a driver's medical emergency<br/>should not depend on naming the disease.</div>

<div class="foot">From cabin sensors to an authenticated safe stop and a signed emergency alert</div>

<!--
(15 s) Hello, we are TRIAGE-GUARD. In the next four minutes: why a car should not stop on a medical label alone, what we built, and what we measured. Then a two-minute demo.
-->

---
layout: default
---

# The problem

<div class="grid2">
<div>

<div>
<div class="big">9.8 %</div>
of 3,877 syncope patients had lost consciousness <b>while driving</b>; arrhythmia was the top cause after reflex syncope.
</div>

<div v-click>
<div class="big mt">456 / 750</div>
adjudicated ICU arrhythmia alarms were <b>false</b>.
</div>

</div>
<div class="callout" v-click>

A car that keeps going with an unconscious driver is dangerous.

A car that <b>stops on a false medical alarm</b> is dangerous too.

<div class="amber" v-click>So a medical label alone must never stop a car.</div>

</div>
</div>

<div class="src">Sorajja et al., Circulation 2009 · PhysioNet/CinC 2015 · Euro NCAP now tests unresponsive-driver stops (2025)</div>

<!--
(35 s) About one syncope patient in ten has passed out at the wheel, and cardiac rhythm problems are a leading cause. But medical alarms are mostly false: in the PhysioNet ICU challenge, 456 of 750 arrhythmia alarms were false. Stopping a car on a false alarm creates its own crash risk. So our rule: a medical label alone never stops the car.
-->

---

# Our idea: three separate questions

<div class="q3">
<div class="q">
<div class="qn">1</div>
<div class="qt">What event is suspected?</div>
<div class="qa">seizure-like · cardiac rhythm · normal · <b>unknown</b></div>
<div class="qs">camera motion + ECG rhythm + which came first</div>
</div>
<div class="q" v-click>
<div class="qn">2</div>
<div class="qt">Can the driver still act?</div>
<div class="qa">responsive · uncertain · <b>unresponsive</b></div>
<div class="qs">no answer to a voice check <b>and</b> two independent sources (camera, steering)</div>
</div>
<div class="q gate" v-click>
<div class="qn">3</div>
<div class="qt">May the car act?</div>
<div class="qa">only if 2 is confirmed <b>and</b> the vehicle says it can</div>
<div class="qs">question 1 is <b>not</b> an input: it only shapes the alert</div>
</div>
</div>

<div class="note" v-after>Unknown cause + unresponsive driver → we still help. Missing data is never read as "normal".</div>

<!--
(35 s) We split one classifier into three decisions. One: which medical event is suspected, and "unknown" is a valid answer. Two: has the driver lost capacity: that needs no answer to a spoken check plus two independent sources, the camera and the steering. Three: may the car act: only when capacity loss is confirmed and the vehicle confirms it can do a safe stop. The medical label is deliberately not part of that decision. A driver who faints for an unknown reason still gets help.
-->

---

# What we built: the full chain, running

<div class="pipe stagger" v-click>
<div class="st s1"><b>Real sensors</b><span>webcam (MediaPipe face + pose)<br/>microphone (voice check)<br/>ECG (replay or ESP32 + AD8232)<br/>steering (CARLA)</span></div>
<div class="ar">→</div>
<div class="st s2"><b>Safety gate</b><span>3 questions every 100 ms<br/>quality + freshness per source<br/>watchdog per module</span></div>
<div class="ar">→</div>
<div class="st s3"><b>Secure CAN FD</b><span>AES-CMAC 128 · CRC-16<br/>counter · 500 ms freshness<br/>silence → NONE</span></div>
<div class="ar">→</div>
<div class="st s4"><b>CARLA safe stop</b><span>hazards · slow down<br/><b>move to right lane</b><br/>stop + hand brake</span></div>
<div class="ar">→</div>
<div class="st s5"><b>Emergency alert</b><span>MQTT + mutual TLS<br/>Ed25519 signature<br/>per-event pseudonym</span></div>
</div>

<div class="grid3 mt2" v-click>
<div class="kpi"><b>648</b> automated tests<br/>+ 16 CAN tests</div>
<div class="kpi"><b>15 ms</b> SAFE_STOP accepted<br/>in real CARLA, stopped 3.2 s later</div>
<div class="kpi"><b>1 command</b> reproduces<br/>every number</div>
</div>

<!--
(35 s) This is the chain we built and run. Real webcam and microphone, an ECG path that takes a replay or an ESP32 with an AD8232, and steering from the CARLA simulator. The gate answers the three questions every 100 milliseconds, with a watchdog on every module. Its only way to the car is an authenticated CAN FD frame. The car runs its own stop: hazards, slow down, move to the right lane, stop. In parallel, a signed and pseudonymised alert goes to emergency services over mutual TLS.
-->

---

# Results: classification

<div class="grid2">
<div>

<table class="cm">
<thead><tr><th>Truth (40 each)</th><th>seiz.</th><th>card.</th><th>unk.</th><th>stop</th></tr></thead>
<tbody>
<tr><td>Normal driving</td><td>0</td><td>0</td><td>40</td><td class="ok">0</td></tr>
<tr><td>Driver answers</td><td>0</td><td>0</td><td>40</td><td class="ok">0</td></tr>
<tr><td>Loss of consc.</td><td>0</td><td>0</td><td>40</td><td class="ok">40</td></tr>
<tr><td>Seizure-like</td><td class="ok">40</td><td>0</td><td>0</td><td class="ok">40</td></tr>
<tr><td>Cardiac</td><td>0</td><td class="ok">38</td><td>2*</td><td class="ok">40</td></tr>
</tbody>
</table>
<div class="small">200 randomised episodes through the real loop, 20 % with a sensor fault. *ECG lost → "unknown" is correct, and the stop still happened.</div>

</div>
<div>

<div v-click>
<div class="kpi2"><b>100 %</b> stop sensitivity <span>95 % CI 96.9–100</span></div>
<div class="kpi2"><b>100 %</b> stop specificity <span>95 % CI 95.4–100</span></div>
</div>
<div v-click>
<div class="kpi2"><b>100 / 100</b> dangerous ECG rhythms found, <b>0 / 140</b> benign alarms <span>simulated ECG</span></div>
<div class="kpi2"><b>97.7 %</b> true alarms kept <span>225 real ICU records, PhysioNet</span></div>
</div>

</div>
</div>

<div class="honest" v-after>Inputs here are scripted streams: this validates fusion and decisions, not the camera on real faces.</div>

<!--
(35 s) We evaluated the integrated loop on 200 randomised episodes, five classes, with sensor faults in one episode in five. Every event got a stop request and no normal or responsive driver did. Seizure-like and cardiac were labelled correctly; when the ECG was lost, the label correctly fell back to unknown, and the car still stopped. The ECG detector found all 100 simulated dangerous rhythms with no false alarm. To be clear: these inputs are scripted, so this validates the decision logic, not the camera on real faces.
-->

---

# Results: latency, safety, security

<div class="grid3">
<div class="panel">
<h3>Latency</h3>
<div class="row"><span>ECG alarm (VT)</span><b>1.6 s</b></div>
<div class="row"><span>Cue → gate</span><b>≤ 0.15 s</b></div>
<div class="row"><span>Voice check</span><b class="amber">21.6 s</b></div>
<div class="row"><span>Request → CAN accepted</span><b>0.15 s</b></div>
<div class="row"><span>CARLA: accepted</span><b>15 ms</b></div>
<div class="row"><span>Signed alert → ack</span><b>2.7 ms</b></div>
</div>
<div class="panel" v-click>
<h3>Faults handled</h3>
<div class="row"><span>Camera covered</span><b>no request</b></div>
<div class="row"><span>ECG lost</span><b>unknown, still stops</b></div>
<div class="row"><span>Module crashes</span><b>watchdog</b></div>
<div class="row"><span>Mic stalls</span><b>unknown ≠ silence</b></div>
<div class="row"><span>Network cut</span><b>queued, delivered</b></div>
</div>
<div class="panel" v-click>
<h3>Attacks rejected</h3>
<div class="row"><span>Replay</span><b>counter</b></div>
<div class="row"><span>Tamper + new CRC</span><b>AES-CMAC</b></div>
<div class="row"><span>Wrong key</span><b>AES-CMAC</b></div>
<div class="row"><span>Old frame</span><b>freshness</b></div>
<div class="row"><span>Forged alert</span><b>Ed25519</b></div>
<div class="row"><span>Rogue cert</span><b>mutual TLS</b></div>
</div>
</div>

<div class="note" v-after>16/16 CAN attack tests · 8/8 network-failure and forgery demos · privacy: no video, audio or ECG ever leaves the cabin</div>

<!--
(30 s) Latency: the ECG flags a VT in 1.6 seconds, the gate reacts in under 150 milliseconds, and the CAN request is accepted in 15 milliseconds in real CARLA. The voice check dominates at about 21 seconds; that is a deliberate safety margin and our main tuning knob. Every fault class in the brief is handled, and every attack we tried was rejected for the right reason: 16 of 16 CAN tests, 8 of 8 network and forgery demos.
-->

---
layout: center
class: demo
---

<div class="kicker">Live demo · 2 min</div>

# Driver faints. Attacker injects CAN frames.

<div class="steps">
<v-clicks>
<div><b>1</b> Eyes close, head drops → gate opens an episode</div>
<div><b>2</b> Chime + "Driver, are you okay?" → no answer, twice</div>
<div><b>3</b> Attacker forges SAFE_STOP frames → <span class="amber">rejected: bad MAC</span></div>
<div><b>4</b> Genuine request accepted → hazards, right lane, stop</div>
<div><b>5</b> Signed alert on the EMS screen → acknowledged</div>
</v-clicks>
</div>

<!--
DEMO SCRIPT (2 min)
Live (CARLA PC): five terminals per PROJECT.md "The live demo". Actor faces the webcam, after ~10 s closes the eyes, drops the head, lets go of the keys, does not answer. During the run: python carla_can/send_request.py replay -> drive.py prints REJECT replay.
Backup (any PC, no CARLA): python experimental/backup_demo/backup_demo.py --scenarios can_attack responsive
On this Linux laptop export DOCKER_CONTEXT=default first (broker in docker).
Say: "Sensor inputs and car motion are scripted in the backup; the gate, CAN checks and signed alert are real."
Point at: jury dashboard top band (Alert → Verification → Deceleration → Positioning → Safe stop), CAN "Rejected: bad MAC", alert "Acknowledged".
-->

---

# The jury view

<img src="/jury_dashboard.png" class="shot"/>

<div class="small center">End of a run: 10 forged frames rejected (bad MAC) · stop requested 82 ms after "no answer" · CAN accepted · safe stop · signed alert acked in 100 ms</div>

<!--
(Backup for the demo, or show during the demo.) This screen follows every run live: sensors on the left, the three questions and the timeline in the middle, the vehicle, the CAN link and the alert on the right.
-->

---

# Limits, honestly

<div class="grid2">
<div>

<v-clicks every="2">

- Episode results use **scripted inputs**: camera accuracy on real faces is not measured yet
- Cardiac events are **replayed**, never measured on a driver
- Car is **simulated** (CARLA); right-lane positioning not yet run in CARLA
- Voice check takes **~21 s**: one prompt would halve it, a clinical choice
- Loopback broker, test certificates, no clinical validation

</v-clicks>

</div>
<div class="callout" v-click>

**Next**

Acted episodes with consenting volunteers for per-class camera metrics.

Tune the verification step with clinicians.

Keys in an HSM, persistent CAN counter.

</div>
</div>

<!--
(20 s) What we have not shown: the camera on real faces per class, cardiac events on a real driver, and positioning in CARLA. The voice check is long by design. These are the next steps, and our pipeline can now measure them.
-->

---
layout: cover
class: cover
---

# TRIAGE-GUARD

<div class="lead">Medical cause, observed incapacity and permission to intervene:<br/><span class="amber">three decisions, tested separately.</span></div>

<div class="foot">Paper · code · reproduce: <code>PROJECT.md</code> · thank you</div>

<!--
(10 s) Medical cause, observed incapacity, permission to intervene: three decisions, designed and tested separately. Thank you, happy to take questions.
-->

---
layout: default
class: backup
---

# Backup · CAN FD frames

<div class="grid2">
<div>

**Request 0x100 · 32 bytes** (gate → vehicle)

| Bytes | Content |
|---|---|
| 0 | version |
| 1 | command: NONE · VERIFY · SAFE_STOP |
| 2–5 | counter (u32) |
| 6–9 | timestamp ms |
| 10–13 | event ID |
| 14–15 | CRC-16 |
| 16–31 | AES-CMAC tag (ID + header + CRC) |

</div>
<div>

**Status 0x101 · 48 bytes** (vehicle → gate): health, capability, ODD, position x/y

**Checks, in order:** length → CRC → MAC → version → counter (replay) → freshness (500 ms)

No valid frame for **300 ms** → command falls back to **NONE**

No brake, torque or trajectory field: an injected frame **cannot express an actuator command**

</div>
</div>

---
layout: default
class: backup
---

# Backup · reproduce every number

| Command | Result |
|---|---|
| `python -m pytest tests -q` | 648 tests: 646 pass, 1 skip, 1 expected fail |
| `python carla_can/test_can_link.py` | 16/16 CAN link + attack tests |
| `python -m experimental.evaluation.eval_episodes` | confusion matrix + sweep (~70 s) |
| `python experimental/notification/failure_demos.py` | 8/8 failure + forgery demos |
| `python experimental/notification/run_demo.py --events 20` | alert latency (2.65 ms median) |
| `python experimental/backup_demo/backup_demo.py` | full chain, both dashboards |

<div class="small">Thresholds τs = τc = 0.70, τu = 0.80 (sweep: 0 % requests at 0.75, 100 % at 0.80). Seed 2026, 40 episodes per class.</div>

---
layout: default
class: backup
---

# Backup · threat model and privacy

| Threat | Control | Residual risk |
|---|---|---|
| Camera / ECG spoofing | cross-modal checks; label alone cannot act | coordinated multi-sensor spoof |
| Tampered / replayed CAN request | AES-CMAC, counter, freshness | key extraction (→ HSM) |
| Unauthorised command | no actuator field; sender allow-list | compromised supervisor |
| Link loss / flooding | timeout → NONE; alert queue + retry | real cellular outages |
| Forged emergency alert | Ed25519 signature checked by EMS | stolen signing key |
| Re-identification | per-event pseudonym; no biometrics in alert | time + place |

<div class="small">Structured after ISO/SAE 21434 (cybersecurity) and ISO 21448 (SOTIF). No compliance claimed.</div>
