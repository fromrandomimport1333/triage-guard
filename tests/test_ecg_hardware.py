"""Hardware path tests: protocol, CRC, replay/loss handling, clock sync, emulated device end to end."""
import os
import re
import shutil
import subprocess
import numpy as np
import pytest
from src.ecg_sim import ECGSensor, RhythmDetector, ManualClock, build_recording
from src.ecg_sim.hardware import (AdcSpec, ClockSync, HardwareStreamer, crc8, emulate_device, encode_line,
                                  parse_line)

INO = os.path.join(os.path.dirname(__file__), "..", "firmware", "ecg_esp32", "ecg_esp32.ino")


# ---------------------------------------------------------------- protocol
def test_crc8_matches_the_standard_check_value():
    assert crc8(b"123456789") == 0xF4


def test_encode_parse_roundtrip():
    p = parse_line(encode_line(65535, 4_000_000_000, True, [0, 2048, 4095]))
    assert (p.seq, p.dev_ms, p.lead_off, list(p.counts)) == (65535, 4_000_000_000, True, [0, 2048, 4095])


@pytest.mark.parametrize("bad", [
    b"", b"\n", b"ets Jun  8 2016 00:22:57\n", b"E,1,2,0,2,10,20\n", b"E,1,2,0,2,10,20*00\n",
    b"E,1,2,0,3,10,20*00\n", b"E,1,2,5,2,10,20*00\n", b"X,1,2,0,1,10*00\n", b"\xff\xfe\n"])
def test_malformed_or_foreign_lines_are_rejected(bad):
    assert parse_line(bad) is None


def test_any_single_flipped_character_is_detected():
    good = encode_line(3, 1000, False, list(range(2000, 2025)))
    misses = 0
    for i in range(len(good) - 1):
        mutated = bytearray(good)
        mutated[i] = ord("0") if mutated[i] != ord("0") else ord("1")
        misses += parse_line(bytes(mutated)) is not None and bytes(mutated) != good
    assert misses == 0


def test_adc_conversion_roundtrip_within_one_count():
    adc, mv = AdcSpec(), np.linspace(-1.2, 1.2, 50)
    back = adc.to_mv(adc.to_counts(mv))
    assert np.max(np.abs(back - mv)) < 0.001            # one ADC count is about 0.0007 mV


# ---------------------------------------------------------------- clock sync
def test_clock_sync_is_never_in_the_future_and_error_is_bounded_by_jitter():
    rng, cs = np.random.default_rng(0), ClockSync()
    true_offset = 987_654
    worst_future, errs = 0, []
    for i in range(300):
        dev = i * 100
        lat = int(rng.integers(20, 80))
        host = dev + true_offset + lat
        cs.update(dev, host)
        worst_future = max(worst_future, cs.to_host(dev) - host)
        errs.append(abs(cs.to_host(dev) - (dev + true_offset)))
    assert worst_future <= 0 and max(errs[50:]) <= 60


def test_clock_sync_resets_after_device_reboot():
    cs = ClockSync()
    for i in range(20):
        cs.update(100_000 + i * 100, 500_000 + i * 100 + 30)
    cs.update(500, 900_000)                                   # millis() went backwards
    assert cs.offset == 900_000 - 500


# ---------------------------------------------------------------- helpers
class FedStreamer(HardwareStreamer):
    """HardwareStreamer whose lines arrive on a deterministic schedule (manual clock, no threads)."""

    def __init__(self, lines, latency_ms=40, **kw):
        super().__init__(**kw)
        self._pending, self._lat = sorted(lines, key=lambda x: x[0]), latency_ms

    def poll(self, now_ms):
        while self._pending and self.t0_ms + int(self._pending[0][0] * 1000) + self._lat <= now_ms:
            t, line = self._pending.pop(0)
            self.feed_line(line, self.t0_ms + int(t * 1000) + self._lat)
        return super().poll(now_ms)


def run_hw(segments, seed=3, **device_kw):
    rec = build_recording(segments, fs=250, seed=seed)
    ck = ManualClock()
    st = FedStreamer(emulate_device(rec, **device_kw), fs=250, clock=ck)
    se = ECGSensor(st, RhythmDetector(250))
    n_ticks = int(rec.duration_s * 10) + 20
    it = iter(st)
    for _ in range(n_ticks):
        try:
            tick = next(it)
        except StopIteration:
            break
        with se._lock:
            if tick.chunk is not None:
                se.det.process(tick.chunk, tick.now_ms)
            est = se.det.tick(tick.now_ms)
            if est is not None:
                se._track_estimate(tick.now_ms, est)
    return se, st


def alarms(se, st):
    return [round((e.t_ms - st.t0_ms) / 1000, 1) for e in se.events if e.kind == "alarm"]


# ---------------------------------------------------------------- end to end through the hardware path
def test_emulated_device_normal_never_alarms_and_vt_alarms_quickly():
    se, st = run_hw([("normal", 45)])
    assert alarms(se, st) == [] and st.stats["bad_crc_or_format"] == 0
    se, st = run_hw([("normal", 25), ("vt", 25)])
    a = alarms(se, st)
    assert a and 25 < a[0] <= 29.5                              # within ~4 s of onset, including link delay


def test_lost_and_corrupted_lines_never_create_a_false_alarm_and_are_counted():
    se, st = run_hw([("normal", 60)], drop_every=15, corrupt_every=23)
    assert alarms(se, st) == []
    assert st.stats["bad_crc_or_format"] >= 2


def test_replayed_old_line_is_dropped_and_changes_nothing():
    se, st = run_hw([("normal", 40)], replay_at=50)
    assert st.stats["duplicate_or_reordered"] == 1 and st.stats["reboots"] == 0 and alarms(se, st) == []
    assert not [e for e in se.events if e.kind == "unavailable" and e.detail != "warmup" and 5_000 < e.t_ms - st.t0_ms < 38_000]


def test_lead_off_flag_from_the_device_makes_the_sensor_unavailable():
    se, st = run_hw([("normal", 40)], lead_off_spans=[(20, 28)])
    un = [(round((e.t_ms - st.t0_ms) / 1000, 1), e.detail) for e in se.events
          if e.kind == "unavailable" and e.detail != "warmup" and e.t_ms - st.t0_ms > 15_000]
    assert un and un[0][1] == "lead_off" and 20 <= un[0][0] <= 21.5
    assert alarms(se, st) == []


def test_cable_pulled_becomes_dropout():
    rec = build_recording([("normal", 40)], fs=250, seed=1)
    lines = [(t, ln) for t, ln in emulate_device(rec) if t < 25]       # nothing after 25 s
    ck = ManualClock()
    st = FedStreamer(lines, fs=250, clock=ck)
    se = ECGSensor(st, RhythmDetector(250))
    it = iter(st)
    for _ in range(400):
        tick = next(it)
        with se._lock:
            if tick.chunk is not None:
                se.det.process(tick.chunk, tick.now_ms)
            est = se.det.tick(tick.now_ms)
            if est is not None:
                se._track_estimate(tick.now_ms, est)
    assert any(e.kind == "unavailable" and e.detail == "dropout" for e in se.events)
    assert se.det.signal(ck.now_ms()).available is False


def test_sequence_wraps_at_65535_without_a_false_gap():
    st = HardwareStreamer(clock=ManualClock())
    for i, s in enumerate([65534, 65535, 0, 1]):
        assert st.feed_line(encode_line(s, 1000 + i * 100, False, [2048] * 25), 5000 + i * 100)
    seqs = [t.chunk.seq for t in st.poll(6000) if t.chunk]
    assert np.all(np.diff(seqs) == 1)


def test_device_reboot_forces_a_visible_gap():
    st = HardwareStreamer(clock=ManualClock())
    for i in range(5):
        st.feed_line(encode_line(100 + i, 50_000 + i * 100, False, [2048] * 25), 80_000 + i * 100)
    st.feed_line(encode_line(0, 200, False, [2048] * 25), 81_000)
    seqs = [t.chunk.seq for t in st.poll(82_000) if t.chunk]
    assert st.stats["reboots"] == 1 and seqs[-1] - seqs[-2] >= 2


# ---------------------------------------------------------------- firmware cross-check
@pytest.mark.skipif(shutil.which("gcc") is None, reason="gcc not installed")
def test_firmware_protocol_block_produces_byte_identical_lines(tmp_path):
    src = open(INO, encoding="utf-8").read()
    block = re.search(r"// BEGIN-PROTOCOL.*?\n(.*?)// END-PROTOCOL", src, re.S).group(1)
    main = r'''
int main(void) {
  unsigned a, lo, n; unsigned long ms;
  while (scanf("%u %lu %u %u", &a, &ms, &lo, &n) == 4) {
    uint16_t s[64]; for (unsigned i = 0; i < n; i++) { unsigned v; scanf("%u", &v); s[i] = (uint16_t)v; }
    char out[512]; int len = format_line(out, sizeof out, (uint16_t)a, (uint32_t)ms, (int)lo, s, (int)n);
    fwrite(out, 1, len, stdout);
  }
  return 0;
}'''
    c = tmp_path / "proto.c"
    c.write_text("#include <stdlib.h>\n" + block + main)
    exe = tmp_path / "proto"
    subprocess.run(["gcc", "-std=c99", "-Wall", "-Werror", "-o", str(exe), str(c)], check=True)
    cases = [(0, 0, 0, [2048] * 25), (65535, 4_294_967_295, 1, [0, 4095] * 12 + [1]),
             (123, 987_654, 0, list(range(1000, 1025)))]
    inp = "\n".join(f"{a} {ms} {lo} {len(s)} " + " ".join(map(str, s)) for a, ms, lo, s in cases)
    out = subprocess.run([str(exe)], input=inp, capture_output=True, text=True, check=True).stdout.encode()
    expected = b"".join(encode_line(a, ms, bool(lo), s) for a, ms, lo, s in cases)
    assert out == expected
    assert all(parse_line(l + b"\n") is not None for l in out.split(b"\n")[:-1])


# ---------------------------------------------------------------- lossy links
@pytest.mark.parametrize("kw", [{"drop_every": 15}, {"drop_every": 15, "corrupt_every": 23}])
def test_isolated_lost_or_corrupted_lines_are_bridged_and_vt_is_still_found(kw):
    se, st = run_hw([("normal", 45), ("vt", 25)], **kw)
    a = alarms(se, st)
    assert a and all(x >= 45 for x in a) and a[0] <= 45 + 4


def test_high_loss_rate_is_reported_as_lossy_link_and_never_alarms():
    se, st = run_hw([("normal", 60)], drop_every=4)
    assert any(e.kind == "unavailable" and e.detail == "lossy_link" for e in se.events)
    assert alarms(se, st) == []
    assert se.det.signal(st.clock.now_ms()).available is False


def test_a_long_gap_restarts_the_detector_instead_of_being_stitched():
    from src.ecg_sim.streamer import Chunk
    import numpy as np
    det = RhythmDetector(250)
    x = np.zeros(25) + 1.0
    for i in range(1, 60):
        det.process(Chunk(i, 1000 + i * 100, x, 250.0), 1000 + i * 100)
    assert det._since_reset >= 59 * 25
    det.process(Chunk(65, 1000 + 65 * 100, x, 250.0), 1000 + 65 * 100)         # 5 chunks (500 ms) missing
    assert det._since_reset == 25
