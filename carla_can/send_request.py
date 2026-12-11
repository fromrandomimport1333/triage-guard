"""send_request.py - gate-side CAN sender for tests and the live attack demos.

    python send_request.py stop              valid SAFE_STOP request, waits for the ACK
    python send_request.py none              valid heartbeat (command NONE)
    python send_request.py replay            valid frame, then the SAME bytes again  -> 'replay'
    python send_request.py flip              one flipped byte                        -> 'crc'
    python send_request.py tamper            NONE changed to SAFE_STOP, CRC recomputed -> 'mac'
    python send_request.py wrongkey          frame signed with another key           -> 'mac'
    python send_request.py stale             valid frame with an old time stamp      -> 'stale'
    python send_request.py silence           VERIFY heartbeats for 2 s, then silence -> command VERIFY -> NONE

The attack modes send command NONE by default so they never start a stop.
Add --cmd stop to attack with a SAFE_STOP frame instead.
"""
import argparse
import binascii
import secrets
import struct
import time

import can_link as L


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["stop", "none", "replay", "flip", "tamper", "wrongkey", "stale", "silence"])
    ap.add_argument("--cmd", choices=["stop", "none"], default="none",
                    help="command inside the attack frames (default: none)")
    ap.add_argument("--event-id", type=int, default=1)
    args = ap.parse_args()

    key = L.load_key()
    bus = L.open_bus()
    gate = L.GateSender(bus, key)
    cmd = L.CMD_SAFE_STOP if args.cmd == "stop" else L.CMD_NONE

    if args.mode == "stop":
        gate.send(L.CMD_SAFE_STOP, args.event_id)
        print("sent SAFE_STOP request, waiting for the vehicle...")
        info, why = gate.wait_answer(args.event_id, 1.0)
        if info is None:
            print(f"no valid status from the vehicle ({why})")
        elif info.ack:
            print(f"ACK from the vehicle. position x={info.x:.1f} y={info.y:.1f}")
        elif info.decline:
            print(f"DECLINED by the vehicle, reason code {info.reason}")
        else:
            print("status received without ACK")

    elif args.mode == "none":
        gate.send(L.CMD_NONE, args.event_id)
        print("sent heartbeat (NONE)")

    elif args.mode == "replay":
        data = gate.send(cmd, args.event_id)
        print("sent a valid frame; replaying the same bytes in 1 s...")
        time.sleep(1.0)
        L.send_frame(bus, L.CAN_ID_REQUEST, data)
        print("replayed. The vehicle node should print: REJECT replay")

    elif args.mode == "flip":
        data = bytearray(L.build_request(key, L.next_counter(gate.counter), cmd, args.event_id))
        data[3] ^= 0x01
        L.send_frame(bus, L.CAN_ID_REQUEST, bytes(data))
        print("sent a frame with one flipped byte. Expected: REJECT crc")

    elif args.mode == "tamper":
        # the attacker turns a harmless NONE frame into a SAFE_STOP and fixes the
        # CRC (anyone can), but cannot fix the MAC without the key
        data = bytearray(L.build_request(key, L.next_counter(gate.counter), L.CMD_NONE, args.event_id))
        data[1] = L.CMD_SAFE_STOP
        crc = binascii.crc_hqx(bytes(data[:L.REQ_HEADER_LEN]), 0xFFFF)
        data[L.REQ_HEADER_LEN:L.REQ_HEADER_LEN + 2] = struct.pack(">H", crc)
        L.send_frame(bus, L.CAN_ID_REQUEST, bytes(data))
        print("sent NONE changed to SAFE_STOP with a recomputed CRC. Expected: REJECT mac")

    elif args.mode == "silence":
        print("sending VERIFY heartbeats at 10 Hz for 2 s...")
        for _ in range(20):
            gate.send(L.CMD_VERIFY, args.event_id)
            time.sleep(0.1)
        print("now silent. The vehicle node should print: command VERIFY -> NONE (within 300 ms)")
        time.sleep(0.6)

    elif args.mode == "wrongkey":
        wrong = secrets.token_bytes(16)
        L.send_frame(bus, L.CAN_ID_REQUEST,
                     L.build_request(wrong, L.next_counter(gate.counter), cmd, args.event_id))
        print("sent a frame signed with the wrong key. Expected: REJECT mac")

    elif args.mode == "stale":
        old = (L.now_ms() - 5000) & 0xFFFFFFFF
        L.send_frame(bus, L.CAN_ID_REQUEST,
                     L.build_request(key, L.next_counter(gate.counter), cmd, args.event_id, ts_ms=old))
        print("sent a frame with a 5 s old time stamp. Expected: REJECT stale")

    bus.shutdown()


if __name__ == "__main__":
    main()
