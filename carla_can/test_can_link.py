"""test_can_link.py - checks the secured CAN link on an in-memory CAN FD bus.

No CARLA and no CAN hardware needed:   python test_can_link.py
"""
import binascii
import struct
import time

import can

import can_link as L

KEY = bytes(range(16))
WRONG = bytes(range(1, 17))


def make():
    channel = f"t{time.time_ns()}"
    gate_bus = can.Bus(interface="virtual", channel=channel, fd=True)
    veh_bus = can.Bus(interface="virtual", channel=channel, fd=True)
    stops = []
    status = L.VehicleStatus(True, True, True, 12.5, -3.25)
    node = L.VehicleNode(veh_bus, KEY, on_stop=stops.append,
                         get_status=lambda: status, verbose=False)
    return L.GateSender(gate_bus, KEY), gate_bus, node, stops, status


def inject(gate_bus, data):
    L.send_frame(gate_bus, L.CAN_ID_REQUEST, data)


def test_valid_stop_is_acked():
    gate, _, node, stops, _ = make()
    gate.send(L.CMD_SAFE_STOP, event_id=42)
    assert node.poll(0.5) == "accepted"
    assert stops == [42]
    info, why = gate.recv_status(0.5)
    assert why is None and info.ack and not info.decline
    assert info.event_id == 42 and abs(info.x - 12.5) < 1e-6 and abs(info.y + 3.25) < 1e-6


def test_ack_found_among_periodic_status_frames():
    gate, _, node, stops, _ = make()
    node.send_status()  # a periodic heartbeat arrives first
    node.send_status()
    gate.send(L.CMD_SAFE_STOP, 9)
    node.poll(0.5)
    info, why = gate.wait_answer(9, 0.5)
    assert why is None and info.ack and info.event_id == 9


def test_stop_only_starts_once():
    gate, _, node, stops, _ = make()
    gate.send(L.CMD_SAFE_STOP, 1)
    node.poll(0.5)
    gate.send(L.CMD_SAFE_STOP, 1)
    node.poll(0.5)
    assert stops == [1]


def test_replay_rejected():
    gate, bus, node, stops, _ = make()
    data = gate.send(L.CMD_NONE)
    assert node.poll(0.5) == "accepted"
    inject(bus, data)  # same bytes again = what canplayer would do
    assert node.poll(0.5) == "replay"
    assert stops == []


def test_flipped_header_byte_rejected_by_crc():
    gate, bus, node, _, _ = make()
    data = bytearray(L.build_request(KEY, gate.counter + 1, L.CMD_SAFE_STOP))
    data[3] ^= 0x01
    inject(bus, bytes(data))
    assert node.poll(0.5) == "crc"


def test_flipped_tag_byte_rejected_by_mac():
    gate, bus, node, _, _ = make()
    data = bytearray(L.build_request(KEY, gate.counter + 1, L.CMD_SAFE_STOP))
    data[-1] ^= 0x01
    inject(bus, bytes(data))
    assert node.poll(0.5) == "mac"


def test_tamper_with_recomputed_crc_rejected_by_mac():
    # the attacker turns NONE into SAFE_STOP and fixes the CRC, but has no key
    gate, bus, node, stops, _ = make()
    data = bytearray(L.build_request(KEY, L.next_counter(0), L.CMD_NONE))
    data[1] = L.CMD_SAFE_STOP
    crc = binascii.crc_hqx(bytes(data[:L.REQ_HEADER_LEN]), 0xFFFF)
    data[L.REQ_HEADER_LEN:L.REQ_HEADER_LEN + 2] = struct.pack(">H", crc)
    inject(bus, bytes(data))
    assert node.poll(0.5) == "mac"
    assert stops == []


def test_verify_never_starts_a_stop():
    gate, _, node, stops, _ = make()
    gate.send(L.CMD_VERIFY, 3)
    assert node.poll(0.5) == "accepted"
    assert node.command() == L.CMD_VERIFY and stops == []
    time.sleep(0.35)
    assert node.command() == L.CMD_NONE  # silence


def test_transit_time_is_measured():
    gate, _, node, _, _ = make()
    gate.send(L.CMD_NONE)
    node.poll(0.5)
    assert node.last_transit_ms is not None and 0 <= node.last_transit_ms < 100


def test_reset_allows_a_new_stop_but_keeps_replay_protection():
    gate, bus, node, stops, _ = make()
    data = gate.send(L.CMD_SAFE_STOP, 1)
    node.poll(0.5)
    node.reset()
    inject(bus, data)  # the old frame is still a replay
    assert node.poll(0.5) == "replay"
    gate.send(L.CMD_SAFE_STOP, 2)
    node.poll(0.5)
    assert stops == [1, 2]


def test_wrong_key_rejected_by_mac():
    gate, bus, node, stops, _ = make()
    inject(bus, L.build_request(WRONG, L.next_counter(0), L.CMD_SAFE_STOP))
    assert node.poll(0.5) == "mac"
    assert stops == []


def test_old_frame_is_stale_even_after_node_restart():
    gate, bus, node, _, _ = make()
    data = L.build_request(KEY, L.next_counter(0), L.CMD_SAFE_STOP)
    time.sleep(0.7)  # the frame is now older than 500 ms
    inject(bus, data)
    assert node.poll(0.5) == "stale"


def test_wrong_length_rejected():
    _, bus, node, _, _ = make()
    inject(bus, b"\x00" * 8)
    assert node.poll(0.5) == "length"


def test_silence_returns_to_none():
    gate, _, node, _, _ = make()
    gate.send(L.CMD_SAFE_STOP, 7)
    node.poll(0.5)
    assert node.command() == L.CMD_SAFE_STOP
    time.sleep(0.35)  # more than 300 ms without a valid frame
    assert node.command() == L.CMD_NONE


def test_decline_outside_odd_then_accept():
    gate, _, node, stops, status = make()
    status.in_odd = False
    gate.send(L.CMD_SAFE_STOP, 5)
    node.poll(0.5)
    info, why = gate.recv_status(0.5)
    assert stops == [] and why is None and info.decline and info.reason == L.R_OUTSIDE_ODD
    status.in_odd = True
    gate.send(L.CMD_SAFE_STOP, 5)
    node.poll(0.5)
    assert stops == [5]


def test_restarted_gate_keeps_working():
    gate, bus, node, _, _ = make()
    gate.send(L.CMD_NONE)
    assert node.poll(0.5) == "accepted"
    time.sleep(0.01)
    gate2 = L.GateSender(bus, KEY)  # counter starts again from zero
    gate2.send(L.CMD_NONE)
    assert node.poll(0.5) == "accepted"


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as exc:  # noqa
            failed += 1
            print(f"FAIL  {name}: {exc!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
