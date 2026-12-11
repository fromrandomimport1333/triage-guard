"""Contract between the ECG module and the REAL gate (src/triage_guard_cr01 + strict_safety_policy)."""
import pytest
from src.triage_guard_cr01 import CR01Observation, DriverResponse, Signal, decide
from strict_safety_policy import strict_decide
from src.ecg_sim import ECGSensor, ECGStreamer, ManualClock, RecordingSource, RhythmDetector, all_scenarios


def ecg_signal_at(name, t_s, seed=0):
    sc = all_scenarios(seed=seed)[name]
    ck = ManualClock()
    st = ECGStreamer(RecordingSource(sc.recording), 250, faults=sc.faults, clock=ck)
    se = ECGSensor(st, RhythmDetector(250))
    last = None
    for tick in st:
        if tick.chunk is not None:
            se.det.process(tick.chunk, tick.now_ms)
        se.det.tick(tick.now_ms)
        last = tick.now_ms
        if (tick.now_ms - st.t0_ms) / 1000 >= t_s:
            break
    return se.det.signal(last), last


def obs(ecg, now, motor, capacity=None, corroboration=None, hmi="no_response"):
    cap = capacity or Signal("camera", 0.9, 1.0, now, True)
    cor = corroboration or Signal("vehicle_steering", 1.0, 1.0, now, True)
    return CR01Observation(case_id="t", time_ms=now, truth_medical="n/a", truth_incapacity=False,
                           camera_motor_score=motor, ecg_rhythm_score=ecg, capacity_evidence=cap,
                           hmi=DriverResponse(hmi, "hmi_voice", now), corroboration=cor,
                           oem_capability=True, oem_within_odd=True, oem_controller_healthy=True)


def test_alarm_signal_has_the_fields_the_gate_needs():
    s, now = ecg_signal_at("vt_episode", 35)
    assert s.source_id == "ecg" and s.available and s.value >= 0.7 and s.quality >= 0.55
    assert s.onset_ms is not None and s.trusted(now, 0.55)


def test_normal_signal_is_trusted_but_not_an_alarm():
    s, now = ecg_signal_at("normal", 40)
    assert s.available and s.value < 0.5 and s.onset_ms is None


@pytest.mark.parametrize("name", ["lead_off", "dropout", "noise_burst", "stale_timestamps"])
def test_every_sensor_fault_is_untrusted_so_the_gate_cannot_use_it(name):
    s, now = ecg_signal_at(name, 35)
    assert s.available is False and s.value == 0.0 and not s.trusted(now, 0.55)


def test_rhythm_first_then_motor_is_labelled_cardiac_by_the_baseline_gate():
    ecg, now = ecg_signal_at("vt_episode", 35)
    motor = Signal("camera", 0.9, 1.0, now, True, onset_ms=ecg.onset_ms + 2500)      # shaking 2.5 s AFTER the rhythm
    assert decide(obs(ecg, now, motor)).medical == "cardiac_rhythm"


def test_motor_first_is_not_labelled_cardiac():
    ecg, now = ecg_signal_at("vt_episode", 35)
    motor = Signal("camera", 0.9, 1.0, now, True, onset_ms=ecg.onset_ms - 2500)
    assert decide(obs(ecg, now, motor)).medical != "cardiac_rhythm"


def test_dead_ecg_is_never_read_as_a_calm_normal_rhythm():
    ecg, now = ecg_signal_at("lead_off", 35)
    motor = Signal("camera", 0.0, 1.0, now, True)
    assert strict_decide(obs(ecg, now, motor, hmi="responded")).medical == "unknown"


def test_ecg_never_triggers_the_car_by_itself():
    ecg, now = ecg_signal_at("vt_episode", 35)
    dead = Signal("camera", 0.0, 0.0, now, False)
    d = strict_decide(obs(ecg, now, dead, capacity=dead, corroboration=Signal("vehicle_steering", 0.0, 0.0, now, False),
                          hmi="unknown"))
    assert d.oem_evaluation_request is False


@pytest.mark.xfail(strict=False, reason="strict_decide drops the Eq. (1) onset rule until strict_policy_onset_fix.diff is merged")
def test_strict_gate_keeps_the_cardiac_label_when_rhythm_led_motor():
    ecg, now = ecg_signal_at("vt_episode", 35)
    motor = Signal("camera", 0.9, 1.0, now, True, onset_ms=ecg.onset_ms + 2500)
    assert strict_decide(obs(ecg, now, motor)).medical == "cardiac_rhythm"
