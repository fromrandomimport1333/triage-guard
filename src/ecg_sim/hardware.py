"""Real-sensor path: ESP32 + AD8232 over a serial line (USB or Bluetooth serial), plus a device emulator.

Wire protocol (ASCII, one line per 25 samples = 100 ms at 250 Hz):
    E,<seq>,<dev_ms>,<lead_off>,<n>,<s1>,...,<sn>*<CRC8 hex>\\n
seq = uint16 counter, dev_ms = device millis() at the LAST sample, lead_off = 1 when an electrode is off,
samples = raw ADC counts. CRC-8 (poly 0x07, init 0) covers every character before the '*'.

What this layer protects against (all tested): corrupted lines (CRC), duplicated / replayed / reordered
lines (sequence), lost lines (sequence gap -> detector restarts instead of stitching), device reboot, clock
offset between device and host (min-delay sync), cable pulled (no chunks -> dropout).
It does NOT authenticate the sender: a serial cable is inside the trust boundary B1 of the paper.
"""
from __future__ import annotations
import queue
import threading
from collections import deque
from dataclasses import dataclass
import numpy as np
from .clock import MonotonicClock
from .streamer import Chunk, Tick


def crc8(data: bytes, poly: int = 0x07, init: int = 0) -> int:
    c = init
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


@dataclass(frozen=True)
class AdcSpec:
    """ESP32 12-bit ADC reading an AD8232 (output centred on REFOUT, default gain 1100)."""
    bits: int = 12
    vcc: float = 3.3
    vref: float = 1.65
    gain: float = 1100.0

    def to_mv(self, counts):
        v = np.asarray(counts, float) / (2 ** self.bits - 1) * self.vcc
        return (v - self.vref) / self.gain * 1000.0

    def to_counts(self, mv):
        v = np.asarray(mv, float) / 1000.0 * self.gain + self.vref
        return np.clip(np.round(v / self.vcc * (2 ** self.bits - 1)), 0, 2 ** self.bits - 1).astype(int)


def encode_line(seq: int, dev_ms: int, lead_off: bool, counts) -> bytes:
    body = f"E,{seq & 0xFFFF},{dev_ms & 0xFFFFFFFF},{1 if lead_off else 0},{len(counts)}," + ",".join(str(int(c)) for c in counts)
    return f"{body}*{crc8(body.encode()):02X}\n".encode()


@dataclass(frozen=True)
class ParsedLine:
    seq: int
    dev_ms: int
    lead_off: bool
    counts: np.ndarray


def parse_line(line):
    """Return ParsedLine, or None for anything malformed (bad CRC, wrong count, junk, boot messages)."""
    try:
        text = line.decode("ascii") if isinstance(line, (bytes, bytearray)) else str(line)
        text = text.strip()
        body, crc = text.rsplit("*", 1)
        if len(crc) != 2 or int(crc, 16) != crc8(body.encode()):
            return None
        parts = body.split(",")
        if parts[0] != "E" or len(parts) < 6:
            return None
        seq, dev_ms, lo, n = int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
        counts = np.array([int(x) for x in parts[5:]], dtype=int)
        if lo not in (0, 1) or n != len(counts) or n == 0 or not (0 <= seq <= 0xFFFF):
            return None
        return ParsedLine(seq, dev_ms, bool(lo), counts)
    except (ValueError, UnicodeDecodeError):
        return None


class ClockSync:
    """Map the device's millis() onto the host clock. The smallest (host - device) difference over a window
    is the least-delayed packet, so offset = that minimum; mapped times are never in the future."""

    def __init__(self, window: int = 200):
        self._d: deque = deque(maxlen=window)
        self._last_dev: int | None = None

    def update(self, dev_ms: int, host_ms: int) -> None:
        if self._last_dev is not None and dev_ms < self._last_dev:       # device rebooted
            self._d.clear()
        self._last_dev = dev_ms
        self._d.append(host_ms - dev_ms)

    @property
    def offset(self) -> int:
        return min(self._d) if self._d else 0

    def to_host(self, dev_ms: int) -> int:
        return dev_ms + self.offset


class HardwareStreamer:
    """Drop-in replacement for ECGStreamer: yields Tick objects, but chunks come from a real device.
    ``line_source`` is a blocking callable returning one bytes line (or None on timeout)."""

    def __init__(self, fs: float = 250.0, chunk_s: float = 0.1, clock=None, adc: AdcSpec = AdcSpec(),
                 line_source=None, max_queue: int = 300):
        self.fs, self.chunk_s, self.clock, self.adc = float(fs), chunk_s, clock or MonotonicClock(), adc
        self.line_source = line_source
        self._q: queue.Queue = queue.Queue(maxsize=max_queue)
        self.sync = ClockSync()
        self._seq_raw: int | None = None
        self._seq_unwrapped = 0
        self._last_dev_ms: int | None = None
        self.stats = {"ok": 0, "bad_crc_or_format": 0, "duplicate_or_reordered": 0, "reboots": 0, "overflow": 0}
        self.t0_ms: int | None = None
        self._stop = False

    # ---------------------------------------------------------------- input
    def feed_line(self, line, recv_ms: int | None = None) -> bool:
        recv_ms = self.clock.now_ms() if recv_ms is None else recv_ms
        p = parse_line(line)
        if p is None:
            self.stats["bad_crc_or_format"] += 1
            return False
        # A real reboot restarts BOTH counters (seq near 0, millis() small). A replayed mid-stream line has an
        # older seq but not a fresh-boot signature, so it is dropped as a duplicate instead of resetting the detector.
        rebooted = self._last_dev_ms is not None and self._seq_raw is not None and p.seq <= 3 \
            and p.dev_ms < 5000 and p.dev_ms < self._last_dev_ms - 1000
        if rebooted:
            self.stats["reboots"] += 1
            self._seq_unwrapped += 2                       # force a visible gap: the detector restarts
            self._seq_raw = p.seq
        elif self._seq_raw is None:
            self._seq_raw, self._seq_unwrapped = p.seq, p.seq
        else:
            delta = (p.seq - self._seq_raw) & 0xFFFF
            if delta == 0 or delta > 0x8000:               # repeated or older line: replay / reorder -> drop
                self.stats["duplicate_or_reordered"] += 1
                return False
            self._seq_unwrapped += delta
            self._seq_raw = p.seq
        self._last_dev_ms = p.dev_ms
        self.sync.update(p.dev_ms, recv_ms)
        chunk = Chunk(self._seq_unwrapped, self.sync.to_host(p.dev_ms), self.adc.to_mv(p.counts), self.fs,
                      p.lead_off, None)
        try:
            self._q.put_nowait(chunk)
            self.stats["ok"] += 1
        except queue.Full:
            self.stats["overflow"] += 1
            return False
        return True

    def _reader(self):
        while not self._stop:
            line = self.line_source()
            if line:
                self.feed_line(line)

    # ---------------------------------------------------------------- output
    def poll(self, now_ms: int):
        """Ticks for everything received since the last poll; one empty tick if nothing arrived (dropout)."""
        ticks = []
        while True:
            try:
                ticks.append(Tick(now_ms, self._q.get_nowait(), "unknown"))
            except queue.Empty:
                break
        return ticks or [Tick(now_ms, None, "unknown")]

    def set_live_fault(self, *a, **k):          # keyboard fault toggles do not apply to real hardware
        pass

    def stop(self):
        self._stop = True

    def __iter__(self):
        self.t0_ms = self.clock.now_ms()
        if self.line_source is not None:
            threading.Thread(target=self._reader, daemon=True).start()
        nxt = self.t0_ms
        while not self._stop:
            nxt += int(self.chunk_s * 1000)
            self.clock.sleep_until(nxt)
            for t in self.poll(self.clock.now_ms()):
                yield t


class SerialLineSource:
    """pyserial wrapper: ``SerialLineSource('COM5')`` (Windows) or ``'/dev/ttyUSB0'`` (Linux). pip install pyserial."""

    def __init__(self, port: str, baud: int = 115200, timeout: float = 0.2):
        import serial
        self._ser = serial.Serial(port, baud, timeout=timeout)

    def __call__(self):
        return self._ser.readline()


# ------------------------------------------------------------------ device emulator (no hardware needed)
def emulate_device(recording, adc: AdcSpec = AdcSpec(), chunk_samples: int = 25, dev_ms0: int = 123_456,
                   lead_off_spans=(), drop_every: int | None = None, corrupt_every: int | None = None,
                   replay_at: int | None = None):
    """Yield (t_offset_s, line_bytes) exactly as the firmware would send them. Optional damage for tests:
    lines dropped / corrupted every N, a lead-off span [(start_s, end_s)], or an old line replayed at index N."""
    counts = adc.to_counts(recording.signal)
    fs, seq, out, history = recording.fs, 0, [], []
    for i in range(0, len(counts) - chunk_samples + 1, chunk_samples):
        t_end = (i + chunk_samples) / fs
        lo = any(a <= t_end <= b for a, b in lead_off_spans)
        c = np.full(chunk_samples, adc.to_counts(0.0)) if lo else counts[i:i + chunk_samples]
        line = encode_line(seq, dev_ms0 + int(t_end * 1000), lo, c)
        history.append(line)
        seq += 1
        n = seq
        if drop_every and n % drop_every == 0:
            continue
        if corrupt_every and n % corrupt_every == 0:
            line = line[:10] + b"9" + line[11:]
        out.append((t_end, line))
        if replay_at is not None and n == replay_at + 20:
            out.append((t_end, history[replay_at]))                  # an OLD line arrives again
    return out
