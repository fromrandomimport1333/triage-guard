"""can_link.py - secured CAN FD link: gate -> vehicle requests, vehicle -> gate status.

The CAN module. The gate and the vehicle node both import this file, so the
frame layout lives in exactly one place.

Frame IDs
  0x100  REQUEST  gate -> vehicle   (32 bytes)
  0x101  STATUS   vehicle -> gate   (48 bytes)

Every frame = header | CRC-16 over the header | AES-CMAC tag (16 bytes)
The tag covers: frame ID + header + CRC.

REQUEST header (14 bytes): version, command, counter u32, ts_ms u32, event_id u32
  command: 0 NONE, 1 VERIFY (no stop), 2 SAFE_STOP (= the paper's EVAL_MRM)
STATUS  header (30 bytes): version, flags, reason, counter u32, ts_ms u32,
                           event_id u32, x f32, y f32, 7 pad bytes

The vehicle node runs these checks in order and logs the first one that fails:
    length -> crc -> mac -> version -> replay (counter) -> stale (freshness)
It also falls back to command NONE after 300 ms without a valid frame.

Key: 16 random bytes, NEVER in the repo.
  environment variable TRIAGE_CAN_KEY (32 hex characters), or the file can_key.hex
  make one with:   python can_link.py genkey

Bus: TRIAGE_CAN_IFACE / TRIAGE_CAN_CHANNEL, default
  Linux:   socketcan on vcan0
  Windows: udp_multicast on 239.74.163.2 (CAN FD between processes on this PC)

Notes for the paper:
  * The counter is time-seeded (ms since 2026-11-30) so a restarted gate keeps
    increasing; it wraps after about 49 days. A real system would use a
    persistent counter or a session key.
  * Freshness compares the frame's time stamp with the receiver's clock
    (time.monotonic). That is valid when the gate and the vehicle node run on the
    same machine (our demo). Across machines they would need synchronised clocks.
"""
import binascii
import hmac
import os
import secrets
import struct
import sys
import time
from dataclasses import dataclass

import can
from cryptography.hazmat.primitives.ciphers import algorithms
from cryptography.hazmat.primitives.cmac import CMAC

CAN_ID_REQUEST = 0x100
CAN_ID_STATUS = 0x101
VERSION = 1

CMD_NONE = 0
CMD_VERIFY = 1        # driver verification only: never starts a stop
CMD_SAFE_STOP = 2     # the paper's EVAL_MRM: asks the vehicle to evaluate its own safe stop
CMD_EVAL_MRM = CMD_SAFE_STOP

REQ_FMT = ">BBIII"            # 14 bytes
STATUS_FMT = ">BBBIIIff7x"    # 30 bytes
REQ_HEADER_LEN = struct.calcsize(REQ_FMT)
STATUS_HEADER_LEN = struct.calcsize(STATUS_FMT)

MAX_AGE_MS = 500
SILENCE_MS = 300

# status flag bits
F_CAPABLE, F_IN_ODD, F_HEALTHY, F_ACK, F_DECLINE = 1, 2, 4, 8, 16
# decline reasons
R_NONE, R_NOT_CAPABLE, R_OUTSIDE_ODD, R_UNHEALTHY = 0, 1, 2, 3

_COUNTER_EPOCH = 1_796_000_000  # unix seconds, about 2026-11-30


# ---------------------------------------------------------------- helpers
def now_ms() -> int:
    """The team's one clock (time.monotonic), in ms, wrapped to 32 bits."""
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def next_counter(prev: int) -> int:
    seeded = max(0, int((time.time() - _COUNTER_EPOCH) * 1000))
    return max(prev + 1, seeded)


def _cmac(key: bytes, data: bytes) -> bytes:
    c = CMAC(algorithms.AES(key))
    c.update(data)
    return c.finalize()


def _seal(key: bytes, arb_id: int, header: bytes) -> bytes:
    body = header + struct.pack(">H", binascii.crc_hqx(header, 0xFFFF))
    return body + _cmac(key, struct.pack(">H", arb_id) + body)


def _open(key: bytes, arb_id: int, data: bytes, header_len: int):
    """Returns (header, None) if length, CRC and MAC are fine, else (None, reason)."""
    if len(data) != header_len + 2 + 16:
        return None, "length"
    header = data[:header_len]
    crc = data[header_len:header_len + 2]
    tag = data[header_len + 2:]
    if struct.pack(">H", binascii.crc_hqx(header, 0xFFFF)) != crc:
        return None, "crc"
    expected = _cmac(key, struct.pack(">H", arb_id) + header + crc)
    if not hmac.compare_digest(expected, tag):
        return None, "mac"
    return header, None


def load_key() -> bytes:
    hexkey = os.environ.get("TRIAGE_CAN_KEY")
    if not hexkey:
        path = os.environ.get("TRIAGE_CAN_KEY_FILE", "can_key.hex")
        if os.path.exists(path):
            with open(path) as f:
                hexkey = f.read().strip()
    if not hexkey:
        raise SystemExit("No CAN key. Run:  python can_link.py genkey")
    key = bytes.fromhex(hexkey)
    if len(key) != 16:
        raise SystemExit("The CAN key must be 16 bytes (32 hex characters)")
    return key


def open_bus():
    default_iface = "socketcan" if sys.platform.startswith("linux") else "udp_multicast"
    iface = os.environ.get("TRIAGE_CAN_IFACE", default_iface)
    default_channel = {"socketcan": "vcan0", "udp_multicast": "239.74.163.2"}.get(iface, "triage")
    channel = os.environ.get("TRIAGE_CAN_CHANNEL", default_channel)
    return can.Bus(interface=iface, channel=channel, fd=True)


def send_frame(bus, arb_id: int, data: bytes) -> None:
    bus.send(can.Message(arbitration_id=arb_id, data=data, is_extended_id=False,
                         is_fd=True, bitrate_switch=True))


# ---------------------------------------------------------------- frames
def build_request(key, counter, cmd, event_id=0, ts_ms=None) -> bytes:
    header = struct.pack(REQ_FMT, VERSION, cmd, counter,
                         now_ms() if ts_ms is None else ts_ms, event_id)
    return _seal(key, CAN_ID_REQUEST, header)


def build_status(key, counter, flags, reason, event_id, x, y, ts_ms=None) -> bytes:
    header = struct.pack(STATUS_FMT, VERSION, flags, reason, counter,
                         now_ms() if ts_ms is None else ts_ms, event_id, x, y)
    return _seal(key, CAN_ID_STATUS, header)


@dataclass
class VehicleStatus:
    capable: bool
    in_odd: bool       # within the operating domain
    healthy: bool      # controller healthy
    x: float = 0.0
    y: float = 0.0


@dataclass
class StatusInfo:
    capable: bool
    in_odd: bool
    healthy: bool
    ack: bool
    decline: bool
    reason: int
    event_id: int
    x: float
    y: float
    counter: int
    ts_ms: int


def parse_status(key, data: bytes):
    header, why = _open(key, CAN_ID_STATUS, data, STATUS_HEADER_LEN)
    if why:
        return None, why
    ver, flags, reason, counter, ts_ms, event_id, x, y = struct.unpack(STATUS_FMT, header)
    if ver != VERSION:
        return None, "version"
    return StatusInfo(bool(flags & F_CAPABLE), bool(flags & F_IN_ODD), bool(flags & F_HEALTHY),
                      bool(flags & F_ACK), bool(flags & F_DECLINE), reason, event_id,
                      x, y, counter, ts_ms), None


# ---------------------------------------------------------------- gate side
class GateSender:
    """Used by the gate: send requests, read the vehicle's status / ACK."""

    def __init__(self, bus, key):
        self.bus, self.key, self.counter = bus, key, 0

    def send(self, cmd=CMD_SAFE_STOP, event_id=0) -> bytes:
        self.counter = next_counter(self.counter)
        data = build_request(self.key, self.counter, cmd, event_id)
        send_frame(self.bus, CAN_ID_REQUEST, data)
        return data

    def recv_status(self, timeout=0.5):
        """Returns (StatusInfo, None) or (None, reason)."""
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None, "timeout"
            msg = self.bus.recv(left)
            if msg is None:
                return None, "timeout"
            if msg.arbitration_id == CAN_ID_STATUS:
                return parse_status(self.key, bytes(msg.data))

    def wait_answer(self, event_id, timeout=1.0):
        """Skips the vehicle's periodic status frames and waits for the ACK or
        decline of this event. Returns (StatusInfo, None) or (None, reason)."""
        end = time.monotonic() + timeout
        while True:
            info, why = self.recv_status(max(0.0, end - time.monotonic()))
            if info is None:
                if why == "timeout":
                    return None, why
                continue  # a frame that failed its checks is ignored
            if info.event_id == event_id and (info.ack or info.decline):
                return info, None


# ---------------------------------------------------------------- vehicle side
class VehicleNode:
    """Receives requests, checks them, calls on_stop(event_id) on the first valid
    SAFE_STOP, and answers with an ACK or a decline."""

    def __init__(self, bus, key, on_stop, get_status, log_path=None,
                 max_age_ms=MAX_AGE_MS, silence_ms=SILENCE_MS,
                 check_freshness=True, verbose=True):
        self.bus, self.key = bus, key
        self.on_stop, self.get_status = on_stop, get_status
        self.max_age_ms, self.silence_ms = max_age_ms, silence_ms
        self.check_freshness, self.verbose = check_freshness, verbose
        self.last_counter = -1
        self.last_cmd = CMD_NONE
        self.last_valid_ns = None
        self.stop_latched = False
        self.t_rx_ns = None        # first valid SAFE_STOP frame received
        self.t_accept_ns = None    # ... and accepted
        self.status_counter = 0
        self.last_transit_ms = None  # sender stamp -> accepted, last valid frame
        self.rejects = []          # reasons, in order
        self._logf = open(log_path, "a", buffering=1) if log_path else None

    # -- logging
    def log(self, kind, detail=""):
        line = f"{time.monotonic_ns()},{kind},{detail}"
        if self._logf:
            self._logf.write(line + "\n")
        if self.verbose:
            print(f"[{kind}] {detail}")

    def _reject(self, reason, detail=""):
        self.rejects.append(reason)
        self.log("REJECT", f"{reason} {detail}".strip())
        return reason

    def reset(self):
        """New run: forget the latched stop. The counter state is kept, so
        old frames are still rejected."""
        self.stop_latched = False
        self.t_rx_ns = self.t_accept_ns = None

    # -- current command (NONE after silence)
    def command(self) -> int:
        if self.last_valid_ns is None:
            return CMD_NONE
        if (time.monotonic_ns() - self.last_valid_ns) > self.silence_ms * 1_000_000:
            return CMD_NONE
        return self.last_cmd

    # -- receive one frame
    def poll(self, timeout=0.05):
        """Returns 'accepted', a reject reason, or None (nothing for us)."""
        msg = self.bus.recv(timeout)
        if msg is None or msg.arbitration_id != CAN_ID_REQUEST:
            return None
        t_rx = time.monotonic_ns()
        header, why = _open(self.key, CAN_ID_REQUEST, bytes(msg.data), REQ_HEADER_LEN)
        if why:
            return self._reject(why)
        ver, cmd, counter, ts_ms, event_id = struct.unpack(REQ_FMT, header)
        if ver != VERSION:
            return self._reject("version")
        if counter <= self.last_counter:
            return self._reject("replay", f"counter {counter} <= {self.last_counter}")
        age = (now_ms() - ts_ms) & 0xFFFFFFFF  # transit time: sender stamp -> now
        if age >= 2 ** 31:
            age -= 2 ** 32
        if self.check_freshness and (age > self.max_age_ms or age < -50):
            return self._reject("stale", f"age {age} ms")
        self.last_counter = counter
        self.last_cmd = cmd
        self.last_valid_ns = time.monotonic_ns()
        self.last_transit_ms = age
        self.log("accepted", f"cmd={cmd} counter={counter} event={event_id} transit_ms={age}")
        if cmd == CMD_SAFE_STOP:
            self._handle_stop(event_id, t_rx)
        return "accepted"

    def _handle_stop(self, event_id, t_rx):
        st = self.get_status()
        if not st.capable:
            why = R_NOT_CAPABLE
        elif not st.in_odd:
            why = R_OUTSIDE_ODD
        elif not st.healthy:
            why = R_UNHEALTHY
        else:
            why = R_NONE
        if why != R_NONE:
            self.log("decline", f"reason={why} event={event_id}")
            self.send_status(event_id, decline=True, reason=why)
            return
        if not self.stop_latched:
            self.stop_latched = True
            self.t_rx_ns, self.t_accept_ns = t_rx, time.monotonic_ns()
            self.on_stop(event_id)
        self.send_status(event_id, ack=True)

    # -- vehicle -> gate
    def send_status(self, event_id=0, ack=False, decline=False, reason=R_NONE):
        st = self.get_status()
        flags = ((F_CAPABLE if st.capable else 0) | (F_IN_ODD if st.in_odd else 0) |
                 (F_HEALTHY if st.healthy else 0) | (F_ACK if ack else 0) |
                 (F_DECLINE if decline else 0))
        self.status_counter = next_counter(self.status_counter)
        data = build_status(self.key, self.status_counter, flags, reason, event_id, st.x, st.y)
        send_frame(self.bus, CAN_ID_STATUS, data)


if __name__ == "__main__":
    if sys.argv[1:] == ["genkey"]:
        path = os.environ.get("TRIAGE_CAN_KEY_FILE", "can_key.hex")
        try:
            with open(path, "x") as f:
                f.write(secrets.token_bytes(16).hex())
        except FileExistsError:
            raise SystemExit(f"{path} already exists; not overwriting it")
        print(f"Wrote {path}. Add it to .gitignore and share it with the team "
              "outside the repo (never commit it).")
    else:
        print(__doc__)
