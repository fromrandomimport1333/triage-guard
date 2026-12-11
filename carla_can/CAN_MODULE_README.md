# The vehicle module's module: CARLA + secured CAN link (handover for the merge)

Audience: whoever merges the team's work, and the gate owner.

## 1. What this module is, in one paragraph

This module plays **the car**. The gate sends a signed request over a CAN FD link. The vehicle node checks it, asks the car's own safe-stop function to act, and answers with an ACK (or a decline) that carries the car's position. The request frame has **no actuator field**: the system only asks, and the car decides how to stop. This matches the team plan ("the car decides how to stop; our system only asks") and the paper's invariants I1, I5, I6 and I8.

Status on 6 Dec: working end to end on real CARLA 0.9.15 (Town04, Windows). First measured run: request accepted in 16 ms, ACK with position returned, car fully stopped about 3.6 s later.

## 2. Files

| File | What it does | Needs CARLA? |
|---|---|---|
| `can_link.py` | The secured link: frame layout, CRC, AES-CMAC, replay and freshness checks, `GateSender` (gate side) and `VehicleNode` (car side). **The only file the gate imports.** | No |
| `safe_stop.py` | The safe stop: hazards on, Traffic Manager keeps the car in its lane and slows it, never stops inside a junction, then brake + hand brake. | Yes |
| `drive.py` | CARLA's official `manual_control.py` (0.9.15) plus the CAN node. a person drives with the keyboard; an accepted SAFE_STOP takes over and the keyboard is ignored until Backspace. **This is what runs in the demo.** | Yes |
| `vehicle_node.py` | Same node without the keyboard: spawns its own autopilot car. For tests when nobody drives. | Yes |
| `steering_signal.py` | Publishes `Signal('vehicle_steering', ...)` from the real CARLA input (see section 6). | Yes |
| `send_request.py` | Command-line gate for tests and the live attack demos. | No |
| `test_can_link.py` | 16 self-tests of the link on an in-memory CAN FD bus. | No |

**Run only one of `drive.py` and `vehicle_node.py` at a time.** Both answer on the same CAN bus.

## 3. Setup

```powershell
pip install "python-can>=4.3" cryptography msgpack
python can_link.py genkey          # creates can_key.hex (16 random bytes)
python test_can_link.py            # expect: 16/16 passed (no CARLA needed)
```

- `can_key.hex` must be **the same file on every machine that talks on the link**, placed in the folder the scripts run from. Alternatively set the environment variable `TRIAGE_CAN_KEY` (32 hex characters).
- **Never commit** `can_key.hex`, `logs/` or `__pycache__/`. Add them to `.gitignore`. Send the key privately, not through git.
- CARLA 0.9.15 is only needed for `drive.py`, `vehicle_node.py`, `safe_stop.py` and `steering_signal.py`.
- Run the scripts from inside their folder: they import each other.

Bus selection (environment variables, optional):

| | Default |
|---|---|
| Windows | `TRIAGE_CAN_IFACE=udp_multicast`, channel `239.74.163.2` (CAN FD between processes on one PC; allow Python through the firewall on private networks) |
| Linux | `TRIAGE_CAN_IFACE=socketcan`, channel `vcan0` (so `candump` and `canplayer` work) |

## 4. How the gate calls it

```python
import can_link as L

key  = L.load_key()
gate = L.GateSender(L.open_bus(), key)

gate.send(L.CMD_SAFE_STOP, event_id)               # the request
info, why = gate.wait_answer(event_id, 1.0)         # waits for the ACK or decline of THIS event

if info is None:      ...   # no valid answer in time: treat as NOT SENT / not acknowledged (why = 'timeout')
elif info.ack:        ...   # the vehicle accepted the request and started its stop
elif info.decline:    ...   # refused: info.reason = L.R_NOT_CAPABLE / L.R_OUTSIDE_ODD / L.R_UNHEALTHY
# info.x, info.y = car position (CARLA coordinates) for the emergency alert
```

Commands (match the paper's request values):

| Constant | Value | Meaning |
|---|---|---|
| `CMD_NONE` | 0 | heartbeat, no request |
| `CMD_VERIFY` | 1 | driver verification only; **never starts a stop** |
| `CMD_SAFE_STOP` (= `CMD_EVAL_MRM`) | 2 | ask the vehicle to evaluate and perform its safe stop |

Notes for the gate:
- `event_id` is a 32-bit number echoed back in the ACK. **Suggestion: use the same event ID as the MQTT alert**, so the CAN log and the dashboard can be correlated.
- The ACK means "accepted and started", not "stopped". The stop takes about 3 s; its end time is in the vehicle log (section 7).
- One accepted SAFE_STOP is **latched** for the run: more requests get the same ACK, and the stop is never cancelled (paper invariant I8). Backspace in `drive.py` starts a new run.
- Silence: if no valid frame arrives for **300 ms**, the vehicle node's current command falls back to NONE. A stop already started continues.
- The vehicle sends a status frame 5 times a second, plus an ACK or decline after each SAFE_STOP. `gate.recv_status()` reads them.

## 5. Frame format and checks

Every frame = `header | CRC-16 over the header | AES-CMAC tag (16 bytes)`. The tag also covers the frame ID.

| Frame | ID | Size | Header content |
|---|---|---|---|
| REQUEST (gate to vehicle) | 0x100 | 32 bytes | version, command, counter (u32), timestamp ms (u32), event ID (u32) |
| STATUS (vehicle to gate) | 0x101 | 48 bytes | version, flags (capable / in domain / healthy / ack / decline), reason, counter, timestamp, event ID, x, y (float32) |

The vehicle runs the checks in this order and prints the first one that fails:

| Check | Reject reason | Example attack |
|---|---|---|
| length | `length` | truncated frame |
| CRC-16 | `crc` | flipped byte |
| AES-CMAC | `mac` | wrong key, or tampered content with a recomputed CRC |
| version | `version` | unknown protocol version |
| counter must increase | `replay` | the same frame sent again |
| age at most 500 ms | `stale` | an old recorded frame |

Live attack demos (`python send_request.py <mode>`, watch the vehicle terminal):

| Mode | What it simulates | Expected output |
|---|---|---|
| `replay` | the same valid frame sent twice | `REJECT replay` |
| `flip` | one flipped byte | `REJECT crc` |
| `tamper` | a NONE frame turned into SAFE_STOP, CRC fixed | `REJECT mac` |
| `wrongkey` | frame signed with another key | `REJECT mac` |
| `stale` | frame with a 5 s old timestamp | `REJECT stale` |
| `silence` | VERIFY heartbeats for 2 s, then nothing | `command VERIFY -> NONE` after 300 ms |

Attack modes send command NONE by default, so they never start a stop. Add `--cmd stop` to attack with a SAFE_STOP frame.

## 6. Steering signal (for the gate)

`steering_signal.py` reads `get_control().steer` of the CARLA `hero` car at 20 Hz.

- `Signal('vehicle_steering', value, quality, at_ms, available)`, with `at_ms` from `time.monotonic()`.
- `value` = 1.0 if the driver steered in the last 1.5 s, else 0.0. **So "no input" is only confirmed after 1.5 s of no steering. The gate should require it to persist** for a few seconds before counting it as a source: a single `no input` sample can appear between steering bursts.
- `quality` is the fraction of the 1.5 s window that is covered (1.0 once full; halved if the loop stalls).
- `available=False` whenever CARLA or the hero car is gone. A fault is never reported as a normal value.
- Use it from the gate process with `SteeringSource().read()`, called about 20 times a second.

## 7. Logs and timestamps for the experiments

`drive.py` and `vehicle_node.py` write `logs/<name>_<time>.csv` with lines `monotonic_ns,kind,detail`:

- `accepted`: command, counter, event ID and `transit_ms` (gate timestamp to the vehicle accepting it).
- `REJECT`: the reason.
- `command`: transitions such as `NONE -> SAFE_STOP -> NONE`.
- `timestamps`: request received to accepted, accepted to stop starts, stop starts to stopped.

First real measurement (Town04): transit 15 ms, received to accepted 16 ms, accepted to stop starts 0.0 ms, stop starts to stopped 3578 ms. The 16 ms includes the vehicle asking CARLA for its status.

For "10 to 15 minutes of normal driving with zero requests": run `drive.py` for that time and check that the log has no `accepted ... cmd=2` line.

## 8. Remarks and known limits (please read before merging)

1. **Same PC for now.** The freshness check compares the frame's timestamp with the receiver's `time.monotonic()`. That is valid only when the gate and the car node run on the same machine. Across two machines the clocks would need to be synchronised (or the check disabled with `check_freshness=False`).
2. **Differences from the paper's Table I frame.** The paper's frame is 16 bytes (CRC-8, 4-bit alive counter, 8-bit truncated freshness, 64-bit truncated CMAC). Ours is 32 bytes (CRC-16, 32-bit counter plus timestamp, full 128-bit CMAC) and is sent on demand, not every 100 ms. Same ideas (E2E-style CRC, authentication, replay and freshness protection, no actuator field), different layout. The 8-bit truncated freshness needs persistent counters on both sides and makes restarts brittle, so we did not copy it. **The paper should state this difference.** The report notes `reference_canfd.py` is already an older 48-byte variant.
3. **The counter is seeded from the clock** (milliseconds since about 2026-11-30), so a restarted gate keeps increasing. It wraps after about 49 days; a real system would use a persistent counter or a session key.
4. **The stop is in-lane.** The car slows down in its lane with hazards on and stops (never inside a junction). The report's example mentions moving to the shoulder; that is not implemented.
5. **The status frame is simpler than the paper's `MRM_Status`.** It carries capable / in domain / healthy / ack / decline and the position, but not the function state (IDLE, ACCEPTED, COMPLETED, DRIVER_OVERRIDE). "Completed" is only in the vehicle log for now.
6. **Position is in CARLA coordinates (x, y)**, not GPS.
7. **"In operating domain" is always true** in the current nodes, and "capable" and "healthy" mean "the car is alive and nothing failed". The decline path is implemented and tested, but the nodes rarely have a reason to use it.
8. **The keyboard in `drive.py`** is ignored only while a stop is active. If another process takes over the car, the same conflict can come back.
9. **Tested so far:** 16/16 self-tests on an in-memory bus; an end-to-end smoke test with a simulated CARLA; real CARLA on Windows with UDP multicast. **Not tested:** Linux `vcan0`/`canplayer`, two separate machines, the Pi Zero path (`cannelloni`, optional).
10. **Security scope.** This proves message authenticity and freshness on a simulated bus. It does not prove the sensor data is true, and key storage here is a file. The paper already says this ("an HMAC demo is not certification").

## 9. Troubleshooting

| Symptom | Likely cause |
|---|---|
| `No CAN key` | `can_key.hex` is not in the folder you run from, or `TRIAGE_CAN_KEY` is not set |
| Every frame is `REJECT mac` | the gate and the car use **different** `can_key.hex` files |
| Every frame is `REJECT stale` | the gate and the car are on different machines (see remark 1) |
| `ModuleNotFoundError: msgpack` | `pip install msgpack` (needed by the UDP multicast bus) |
| Gate gets `timeout` | the vehicle node is not running, or the firewall blocks Python on private networks |
| `no hero vehicle` | start `drive.py` first, or use `vehicle_node.py` (it spawns its own car) |

## 10. Demo order (9 steps from the team plan)

The CARLA PC runs CARLA and `drive.py`. The gate sends the request (step 6), the car performs the stop and the ACK carries the position for the dashboard (steps 7 and 8), and `python send_request.py replay` is the live replay rejection (step 9).
