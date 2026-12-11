# ECG simulation + sensors module

Gives the gate two things: a **real-time ECG stream** (replayed at its true sampling rate with fault injection,
or read from a real ESP32 + AD8232) feeding a **streaming rhythm detector** that outputs `Signal('ecg', ...)`,
and **steering test traces** in the same `Signal` format. Code: `src/ecg_sim/`, firmware: `firmware/ecg_esp32/`.
Tests: `tests/test_ecg_sim.py` (161), `test_ecg_hardware.py` (27), `test_ecg_gate_contract.py` (10 + 1 expected failure).

## Quick start

```bash
pip install numpy scipy            # optional: wfdb, pooch (real records), pyserial (real board)
python -m src.ecg_sim.demo --list
python -m src.ecg_sim.demo --scenario vt_episode --speed 10   # 10x faster while developing; drop --speed for real time
python -m src.ecg_sim.demo --live                             # type a letter + Enter (keys below)
python -m src.ecg_sim.demo_hardware --emulate vt_episode      # the whole serial path, no hardware needed
python -m src.ecg_sim.demo_hardware --emulate vt_episode --drop 15 --corrupt 23   # damaged link
python -m src.ecg_sim.demo_hardware --port COM5               # the real board (Linux: /dev/ttyUSB0)
python -m src.ecg_sim.experiments --runs 20                   # numbers for the paper -> results/ecg_sim/
python -m pytest tests/test_ecg_sim.py tests/test_ecg_hardware.py tests/test_ecg_gate_contract.py -q
```
`--live` keys: `n` normal, `t` sinus tachy (must NOT alarm), `b` brady, `v` VT, `f` VF, `a` asystole,
`L` lead off, `D` dropout, `X` noise burst, `S` stale timestamps, `c` clear fault, `q` quit. Wait ~6 s first.

## What the gate reads

```python
from src.ecg_sim import *
sensor = ECGSensor(ECGStreamer(SwitchableSource(default_library()), 250), RhythmDetector(250))
sensor.start()                         # background thread, one monotonic clock (time.monotonic)
ecg = sensor.signal()                  # Signal('ecg', value, quality, at_ms, available, onset_ms) every gate cycle
```
For the real board: `ECGSensor(HardwareStreamer(250, line_source=SerialLineSource("COM5")), RhythmDetector(250))`.

| Field | Meaning |
|---|---|
| `value` | dangerous-rhythm score 0..1 (VT/VF-like, asystole, extreme bradycardia). Cutoff 0.70 |
| `quality` | 0..1 from high-frequency noise |
| `available` | **False** for dropout, stale timestamps, lead-off, noise, clipping, flat line, lossy link, warm-up |
| `onset_ms` | first threshold crossing of the current alarm episode. Kept through short dips (3 s hold), so the gate's "rhythm led motor" rule is not reset mid-episode |

Rules kept: a broken sensor is never a calm rhythm (`available=False, value=0`); data older than 1.5 s is
untrusted; the ECG label shapes the notification only and never triggers the car; no raw ECG leaves the module.
`SteeringEvidence`: `value` = evidence of NO steering input (1 = wheel still for 3 s). The vehicle module's live CARLA input uses it.

## What the detector handles (found by probing, then fixed and locked with regression tests)

| Condition | Behaviour |
|---|---|
| VT-like (wide, fast), VF-like, asystole, extreme brady | alarm |
| Sinus tachycardia 125 bpm, **narrow-complex tachycardia 185 bpm**, AF-like irregularity, 10 % PVC ectopy | **no alarm** (QRS width relative to the wearer's own normal beat; rate alone is not VT) |
| **50 Hz mains hum** (half an R-wave) | notch filter: stays available, VT still found in the same 1.6 s |
| Motion artifact (baseline steps + spikes) | no false alarm, available about 48 % of the time (honest: recovers 2.5 s after each spike) |
| Noise burst, lead-off, cable pulled, frozen timestamps | `unavailable` in 0.1 to 1.6 s, never an alarm |
| Short link losses (up to 200 ms) | bridged; link loss above 15 % reported as `lossy_link`; longer gaps restart the detector |
| Replayed / duplicated / reordered serial lines | dropped by sequence number; corrupted lines dropped by CRC-8 |

## Results (synthetic rhythms, 20 seeds each, deterministic clock)

| Scenario | Onset to alarm (median / p95) | Missed | False alarms |
|---|---|---|---|
| VT-like 185 bpm | 1.6 s / 1.6 s | 0/20 | 0 |
| VT-like through 50 Hz hum | 1.6 s / 1.6 s | 0/20 | 0 |
| VF-like | 1.6 s / 2.6 s | 0/20 | 0 |
| Asystole | 3.1 s / 3.6 s | 0/20 | 0 |
| Bradycardia 32 bpm | 6.4 s / 6.6 s | 0/20 | 0 |

Benign rhythms and artifacts (normal, sinus tachy, narrow SVT, AF-like, PVCs, hum, motion): **0 alarms in 140 runs**.
Faults to `unavailable`: lead-off 0.1 s, noise 0.1 s, dropout 1.1 s, stale timestamps 1.6 s.
Emulated serial link, VT found in 6/6 runs up to 11 % line loss (latency up to 2.1 s), no false alarms.

Real data: 5 min of MIT-BIH 208 (via scipy), available 99 % of the time with `min_qrs_amp=0.3`, one alarm
episode of about 3 s at 213 s where the real signal amplitude collapses. Reported, not tuned away.

## Hardware (ESP32 + AD8232)

1. Wire AD8232 OUTPUT to GPIO34, LO+ to GPIO32, LO- to GPIO33, 3.3 V, GND. Flash `firmware/ecg_esp32/ecg_esp32.ino`.
2. `python -m src.ecg_sim.demo_hardware --port COM5 --min-qrs-mv 0.25`. Set `--min-qrs-mv` to about a quarter
   of your R-wave height in mV. Peel an electrode: it must say `N/A reason=lead_off`.
3. **Safety:** hobby-grade, not a medical device. Run the laptop on battery (unplugged) while electrodes touch a
   person, and get the volunteer's consent.
4. The protocol block of the firmware is compiled with gcc in the test suite and must produce byte-identical lines to the
   Python encoder. The ADC front end itself (ADC linearity, electrode quality, hum level) is **untested here**.

## Limits (say these in the paper)

* **Not clinical.** Rhythms are synthetic; thresholds are placeholders; VF is found by "busy signal" occupancy,
  not morphology. Width gating can miss a VT that looks narrow on a noisy lead.
* **Latency is algorithmic** (first anomalous sample to alarm, deterministic clock). Hardware and gate delays add to it.
* **Not the PhysioNet ICU model**: that model needs alarm type, a pulse channel and 30 s windows, so it cannot stream.
* The serial link has **no sender authentication**: it sits inside trust boundary B1. Corruption and replay are caught;
  a malicious device is not.
* The ECG in the team demo is a **replay** (or a real strap for normal rhythm): label it as such. Confirm with the
  organizers that replay through the real acquisition path counts as a real sensor.
* `load_wfdb` is tested only on a locally written record; try `load_wfdb("207", pn_dir="mitdb")` on your machine.

## Files

`waveforms.py` rhythms | `sources.py` scripted, switchable, WFDB | `faults.py` dropout, flat lead, noise, stale, hum,
motion | `streamer.py` real-time playback | `detector.py` filters, rules, quality, episodes | `sensor.py` events and latency |
`hardware.py` protocol, clock sync, device emulator | `steering.py` | `scenarios.py` 17 named scenarios | `demo.py`,
`demo_hardware.py`, `experiments.py`.
