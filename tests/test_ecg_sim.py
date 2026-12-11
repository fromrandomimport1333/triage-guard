"""Tests for the ECG simulation + sensors module. Deterministic: a manual clock, no sleeping."""
import inspect
import numpy as np
import pytest
from src.ecg_sim import *
from src.ecg_sim import detector as detector_module
from src.ecg_sim.steering import SteeringEvidence, generate_trace

SEEDS = (0, 1, 2)


def run_scenario(sc, **det_kw):
    ck = ManualClock()
    st = ECGStreamer(RecordingSource(sc.recording), sc.recording.fs, faults=sc.faults, clock=ck)
    se = ECGSensor(st, RhythmDetector(sc.recording.fs, **det_kw))
    se.run()
    return se, st


# ---------------------------------------------------------------- streamer
def test_streamer_timestamps_follow_true_sampling_rate():
    rec = build_recording([("normal", 10)], fs=250)
    st = ECGStreamer(RecordingSource(rec), 250, clock=ManualClock())
    chunks = [t.chunk for t in st]
    assert len(chunks) == 100 and [c.seq for c in chunks] == list(range(1, 101))
    assert chunks[-1].t_ms - chunks[0].t_ms == 9900            # 99 chunks x 100 ms
    assert all(len(c.samples) == 25 for c in chunks)


def test_dropout_creates_sequence_gap_and_none_ticks():
    rec = build_recording([("normal", 10)], fs=250)
    st = ECGStreamer(RecordingSource(rec), 250, faults=[Fault("dropout", 3, 2)], clock=ManualClock())
    ticks = list(st)
    lost = [t for t in ticks if t.chunk is None]
    assert 18 <= len(lost) <= 22
    seqs = [t.chunk.seq for t in ticks if t.chunk]
    assert any(b - a > 1 for a, b in zip(seqs, seqs[1:]))


def test_truth_label_is_never_used_by_the_detector():
    assert "truth" not in inspect.getsource(detector_module).lower()


def test_switchable_source_changes_rhythm_live():
    lib = default_library(fs=250, dur_s=30)
    src = SwitchableSource(lib)
    st = ECGStreamer(src, 250, clock=ManualClock())
    sensor = ECGSensor(st, RhythmDetector(250))
    for i, tick in enumerate(st):
        if tick.chunk is not None:
            sensor.det.process(tick.chunk, tick.now_ms)
        sensor.det.tick(tick.now_ms)
        if i == 120:
            src.set_label("vt")
        if i == 250:
            break
    assert sensor.det.signal(st.clock.now_ms()).value >= 0.7


# ---------------------------------------------------------------- detection per scenario
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", ["vt_episode", "vf_episode", "asystole_episode", "brady_episode"])
def test_dangerous_rhythms_alarm_with_bounded_latency(name, seed):
    se, _ = run_scenario(all_scenarios(seed=seed)[name])
    r = se.latency_report()
    assert r["missed"] == 0 and r["false_alarms"] == 0
    assert 0 < r["episodes"][0]["latency_ms"] <= 8000


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", ["normal", "sinus_tachy"])
def test_normal_and_sinus_tachycardia_never_alarm(name, seed):
    se, _ = run_scenario(all_scenarios(seed=seed)[name])
    assert not [e for e in se.events if e.kind == "alarm"]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name,reason,max_delay_s", [
    ("lead_off", "lead_off", 1.0), ("dropout", "dropout", 2.0),
    ("noise_burst", "noisy", 2.0), ("stale_timestamps", "stale_timestamp", 3.0)])
def test_faults_become_unavailable_never_normal_and_never_an_alarm(name, reason, max_delay_s, seed):
    sc = all_scenarios(seed=seed)[name]
    se, st = run_scenario(sc)
    fault_start_ms = st.t0_ms + sc.faults[0].start_s * 1000
    un = [e for e in se.events if e.kind == "unavailable" and e.detail == reason and e.t_ms >= fault_start_ms]
    assert un and (un[0].t_ms - fault_start_ms) / 1000 <= max_delay_s
    assert not [e for e in se.events if e.kind == "alarm"]


def test_sensor_recovers_after_fault():
    se, _ = run_scenario(all_scenarios(seed=0)["lead_off"])
    kinds = [(e.kind, e.detail) for e in se.events if e.detail != "warmup"]
    assert ("unavailable", "lead_off") in kinds and kinds[-1][0] == "available"


def test_alarm_survives_and_is_followed_by_unavailable_when_sensor_lost():
    se, _ = run_scenario(all_scenarios(seed=3)["vt_then_lead_off"])
    kinds = [e.kind for e in se.events]
    assert "alarm" in kinds and kinds.index("alarm") < kinds.index("unavailable", kinds.index("alarm"))


def test_asystole_from_the_start_is_unavailable_not_alarm_and_not_normal():
    rec = build_recording([("asystole", 30)], fs=250, seed=1)
    se, st = run_scenario(Scenario("a", rec))
    sig = se.signal(st.clock.now_ms())
    assert sig.available is False and sig.value == 0.0 and not [e for e in se.events if e.kind == "alarm"]


def test_signal_is_untrusted_after_dropout_so_the_gate_cannot_reuse_old_data():
    sc = all_scenarios(seed=0)["normal"]
    ck = ManualClock()
    st = ECGStreamer(RecordingSource(sc.recording), 250, clock=ck)
    det = RhythmDetector(250)
    last = None
    for t in st:
        if t.chunk is not None:
            det.process(t.chunk, t.now_ms)
        det.tick(t.now_ms)
        last = t.now_ms
        if (t.now_ms - st.t0_ms) > 20000:
            break
    assert det.signal(last).trusted(last, 0.55)
    later = last + 1600                                   # sensor went silent for 1.6 s
    s = det.signal(later)
    assert s.available is False and not s.trusted(later, 0.55)


def test_onset_ms_is_set_at_first_threshold_crossing_and_cleared_on_recovery():
    se, st = run_scenario(all_scenarios(seed=0)["vt_episode"])
    alarm = next(e for e in se.events if e.kind == "alarm")
    sig_at_end = se.det.signal(st.clock.now_ms())
    assert sig_at_end.onset_ms == alarm.t_ms
    se2, st2 = run_scenario(all_scenarios(seed=0)["normal"])
    assert se2.det.signal(st2.clock.now_ms()).onset_ms is None


def test_event_log_roundtrip(tmp_path):
    se, _ = run_scenario(all_scenarios(seed=0)["vt_episode"])
    p = tmp_path / "ev.jsonl"
    se.save_events(str(p))
    assert len(p.read_text().strip().splitlines()) == len(se.events)


# ---------------------------------------------------------------- steering
def test_steering_evidence_normal_no_input_and_dropout():
    t, s, av, _ = generate_trace([("normal", 20), ("no_input", 12), ("dropout", 4)], seed=3)
    ev = SteeringEvidence()
    out = {}
    for ti, si, a in zip(t, s, av):
        now = int(ti * 1000)
        ev.push(now, si, a)
        out[round(ti)] = ev.signal(now)
    assert out[15].available and out[15].value < 0.3          # driver is steering
    assert out[29].available and out[29].value > 0.9          # wheel still for ~9 s
    assert out[34].available is False                         # data stopped: unavailable, not "still"


def test_steering_unavailable_until_enough_history():
    ev = SteeringEvidence()
    ev.push(0, 0.0)
    assert ev.signal(100).available is False


# ---------------------------------------------------------------- real data (optional)
def test_wfdb_roundtrip_with_rhythm_annotations(tmp_path):
    wfdb = pytest.importorskip("wfdb")
    rec = build_recording([("normal", 20), ("vt", 10)], fs=250, seed=0)
    sig = rec.signal.reshape(-1, 1)
    wfdb.wrsamp("t1", fs=250, units=["mV"], sig_name=["II"], p_signal=sig, fmt=["16"], write_dir=str(tmp_path))
    wfdb.wrann("t1", "atr", np.array([0, 5000]), np.array(["+", "+"]), aux_note=["(N", "(VT"], write_dir=str(tmp_path))
    out = load_wfdb(str(tmp_path / "t1"))
    assert [a.label for a in out.annotations] == ["normal", "vt"]
    assert abs(out.annotations[1].start_s - 20.0) < 0.01 and out.fs == 250


def test_real_mitdb_excerpt_stays_available_and_rarely_alarms():
    try:
        rec = scipy_excerpt()
    except Exception:
        pytest.skip("scipy ECG excerpt not available offline")
    ck = ManualClock()
    st = ECGStreamer(RecordingSource(rec), rec.fs, clock=ck)
    se = ECGSensor(st, RhythmDetector(rec.fs, min_qrs_amp=0.3))
    wins = []
    for tick in st:
        if tick.chunk is not None:
            se.det.process(tick.chunk, tick.now_ms)
        e = se.det.tick(tick.now_ms)
        if e is not None and (tick.now_ms - st.t0_ms) > 6000:
            wins.append(e)
    assert np.mean([w.available for w in wins]) > 0.97
    assert np.mean([w.available and w.score >= 0.7 for w in wins]) < 0.03    # measured: one 3 s low-amplitude stretch


# regression: found by the 20-run experiment (2 false alarms: one at the start of a noise burst, one after it)
@pytest.mark.parametrize("seed", range(25))
def test_noise_burst_never_causes_an_alarm_during_or_after_the_burst(seed):
    sc = all_scenarios(seed=seed)["noise_burst"]
    se, st = run_scenario(sc)
    assert not [e for e in se.events if e.kind == "alarm"]
    noisy = [e for e in se.events if e.kind == "unavailable" and e.detail == "noisy"]
    assert noisy and noisy[0].t_ms - (st.t0_ms + 30_000) <= 600        # caught within half a second
    assert se.events[-1].kind == "available"                              # and recovers afterwards


# ---------------------------------------------------------------- robustness found by the artifact probe
@pytest.mark.parametrize("seed", range(10))
@pytest.mark.parametrize("name", ["svt_episode", "af_irregular", "pvc_ectopy", "mains_hum", "motion_artifact"])
def test_benign_rhythms_and_artifacts_never_alarm(name, seed):
    se, _ = run_scenario(all_scenarios(seed=seed)[name])
    assert not [e for e in se.events if e.kind == "alarm"]


@pytest.mark.parametrize("seed", range(10))
def test_50hz_mains_hum_does_not_make_the_sensor_unavailable(seed):
    se, _ = run_scenario(all_scenarios(seed=seed)["mains_hum"])
    assert not [e for e in se.events if e.kind == "unavailable" and e.detail not in ("warmup",)]


@pytest.mark.parametrize("seed", range(10))
def test_vt_is_detected_through_strong_mains_hum_as_fast_as_without(seed):
    se, _ = run_scenario(all_scenarios(seed=seed)["vt_with_mains_hum"])
    r = se.latency_report()
    assert r["missed"] == 0 and r["episodes"][0]["latency_ms"] <= 2500


@pytest.mark.parametrize("seed", range(10))
def test_vt_latency_does_not_regress(seed):
    se, _ = run_scenario(all_scenarios(seed=seed)["vt_episode"])
    assert se.latency_report()["episodes"][0]["latency_ms"] <= 2500


def test_qrs_width_separates_vt_from_normal_svt_and_ectopy():
    from scipy.signal import butter, sosfilt, find_peaks
    from src.ecg_sim.waveforms import make_segment
    fs, rng = 250.0, np.random.default_rng(0)
    det = RhythmDetector(fs)
    sos = butter(2, (3, 25), btype="bandpass", fs=fs, output="sos")
    med = {}
    for lab in ["normal", "vt", "svt", "normal_pvc"]:
        f = sosfilt(sos, make_segment(lab, 20, fs, rng))[int(2 * fs):]
        w = int(0.1 * fs)
        c = np.cumsum(np.insert(f ** 2, 0, 0))
        sm = np.empty(len(f)); sm[w - 1:] = (c[w:] - c[:-w]) / w; sm[:w - 1] = sm[w - 1]
        pk, _ = find_peaks(sm, height=0.25 * np.percentile(sm, 98), distance=int(0.2 * fs))
        med[lab] = float(np.median(det._qrs_widths_ms(f, pk)))
    assert med["vt"] > 1.8 * med["normal"] and med["svt"] < med["normal"]
    assert abs(med["normal_pvc"] - med["normal"]) < 0.15 * med["normal"]      # isolated ectopics do not move the median


@pytest.mark.parametrize("seed", range(10))
def test_one_alarm_episode_per_vf_episode_and_onset_is_not_reset(seed):
    se, st = run_scenario(all_scenarios(seed=seed)["vf_episode"])
    assert len([e for e in se.events if e.kind == "alarm"]) == 1


def test_onset_is_kept_through_a_short_dip_and_cleared_after_recovery():
    det = RhythmDetector(250)
    det._onset = 1000
    from src.ecg_sim.detector import Estimate
    def feed(now, score, avail=True):
        det._analyze = lambda n, s=score, a=avail: Estimate(n, s, 1.0, a, "x")
        det._last_est_ms = -10 ** 12
        det.tick(now)
    feed(2000, 0.2); assert det.alarm_active                  # 1 s dip: still the same episode
    feed(2500, 0.8); assert det._onset == 1000                # back above the cutoff: onset NOT reset
    feed(3000, 0.2); feed(6500, 0.2); assert not det.alarm_active   # 3.5 s calm: episode over
    det._onset = 5; feed(7000, 0.0, avail=False); assert det._onset is None   # sensor loss ends it at once
