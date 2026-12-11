# Backup demo (no CARLA, no webcam, no microphone)

Use this if the live demo is not stable on the day. One command runs the real safety gate, the real authenticated CAN link and the real signed alert over MQTT/mTLS on scripted sensor inputs. The jury dashboard follows each run live.

![End of the CAN attack scenario, 1440x900](docs/can_attack_end_1440.png)

## Run it

Needs: the repo venv (`requirements-demo.txt`), Mosquitto (`mosquitto` on PATH, or Docker with `eclipse-mosquitto:2` on Linux), notification certificates (created on first run if missing).

```bash
python experimental/backup_demo/backup_demo.py            # 3 scenarios, Enter between them
python experimental/backup_demo/backup_demo.py --auto     # no Enter
python experimental/backup_demo/backup_demo.py --scenarios can_attack responsive
python experimental/backup_demo/backup_demo.py --no-notify   # no broker: alert recorded only
python experimental/backup_demo/backup_demo.py --replay      # last resort: synthetic replay, nothing else needed
```

It opens http://127.0.0.1:8095/ (jury dashboard) and http://127.0.0.1:8090/ (EMS dashboard). MQTT uses 127.0.0.1:8884. Runs and logs go to `~/.triage-guard/runs/backup-demo/` (`--run-dir`). Ctrl+C stops everything.

## The default story (about 105 s of runs)

| # | Scenario | Length | What the jury sees |
|---|---|---|---|
| 1 | `can_attack` | 50 s | Eyes closed, head down, no answer to two voice prompts. At 3 s, 10 forged CAN frames rejected (bad MAC). Stop request accepted at 23 s after onset, safe stop with hazards, signed alert acked in about 100 ms |
| 2 | `responsive` | 30 s | Same head drop, the driver answers: no stop, no alert |
| 3 | `camera_crash` | 25 s | Camera module crashes at 9.5 s: watchdog marks it unavailable, gate stays uncertain, no request |

For the 2-minute slot, run 1 and 2 and mention 3, or run only 1. Other scenarios: `seizure`, `cardiac_ecg`, `ecg_stale`, `voice_unknown`, `unresponsive`.

## Real vs scripted (say it on stage)

| Real | Scripted |
|---|---|
| Safety gate decisions, thresholds, watchdog | Camera cues, ECG score, steering |
| CAN link: AES-CMAC, counter, freshness (attack frames go through the real MAC check) | Voice-check answer |
| Signed (Ed25519), pseudonymised alert over MQTT with mutual TLS, and its ack | Vehicle motion (simulated safe stop, not CARLA) |

## Verified

2026-12-09 on Linux, `--auto --no-browser`: all 3 scenarios exit 0. `can_attack`: 10 forged frames rejected (mac), stop request accepted, car stopped, 1 signed alert acked in 100-101 ms (two runs). `responsive`: no request, no alert. `camera_crash`: no request, 9 health events. Not yet run on the Windows laptop.
