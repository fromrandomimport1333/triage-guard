"""ECG simulation + sensors module. See README.md."""
from .clock import MonotonicClock, ManualClock
from .waveforms import Recording, Annotation, build_recording, ANOMALOUS, BENIGN
from .sources import RecordingSource, SwitchableSource, default_library, scipy_excerpt, load_wfdb
from .faults import Fault
from .streamer import ECGStreamer, Chunk, Tick
from .detector import RhythmDetector, Estimate
from .sensor import ECGSensor, Event
from .steering import SteeringEvidence, generate_trace
from .scenarios import all_scenarios, Scenario
from .hardware import HardwareStreamer, SerialLineSource, AdcSpec, emulate_device, parse_line, encode_line
