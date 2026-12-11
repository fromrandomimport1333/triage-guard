"""Voice verification for the gate loop: the voice module's ``hmi_trigger.VoicePrompt`` + telemetry.

Live (``--voice mic``): ``VoicePrompt`` with its real runner: microphone via arecord (Linux) or
sounddevice/PortAudio (Windows; ``$TRIAGE_MIC_BACKEND`` forces one), prompt via pw-play/aplay or
winsound (Windows).
Scripted (``--voice scripted:<responded|no_response|unknown>``): the SAME ``VoicePrompt`` and the
SAME prompt/listen engine (``voice_hmi_prototype.run_session``), fed by a simulated microphone
that is paced on the gate clock: cabin noise, plus a voiced answer after the first prompt
(responded), or nothing (no_response), or a microphone that stalls (unknown). Prompt playback
is simulated with the real prompt length. No microphone or speaker is opened.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

import numpy as np

from experimental.integration import ROOT  # noqa: F401  (sets sys.path)
from hmi_trigger import VoicePrompt                     # noqa: E402
from voice_hmi import FRAME_MS, SAMPLE_RATE, ECHO_GUARD_MS, VoiceResult  # noqa: E402
from voice_hmi_prototype import now_ms as voice_now_ms, run_session      # noqa: E402

PROMPT_MS = {"en": 5000, "fr": 6200, "fr+en": 9700}
TELEMETRY_STAGES = ("calibration_start", "prompt_start", "prompt_end", "listen_start", "result")
_N = SAMPLE_RATE * FRAME_MS // 1000


def _pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


class SimulatedMicRunner:
    """Runner with ``run_live``'s signature; audio is synthetic and paced on the gate clock."""

    def __init__(self, mode: str, clock, prompt_ms: int = 5000, answer_after_ms: int = 1200,
                 answer_ms: int = 700, seed: int = 7):
        if mode not in ("responded", "no_response", "unknown"):
            raise ValueError(f"unknown scripted voice mode {mode!r}")
        self.mode, self.clock = mode, clock
        self.prompt_ms, self.answer_after_ms, self.answer_ms = prompt_ms, answer_after_ms, answer_ms
        self.rng = np.random.default_rng(seed)

    def _noise(self) -> np.ndarray:
        return self.rng.standard_normal(_N) * 0.003

    def _voice(self, t0_ms: int) -> np.ndarray:
        t = (np.arange(_N) / SAMPLE_RATE) + t0_ms / 1000.0
        return 0.2 * sum(np.sin(2 * np.pi * 150 * k * t) / k for k in (1, 2, 3)) / 1.8 + self._noise()

    def __call__(self, text, calibrate_ms, device, wav, on_event=None, stop=None) -> VoiceResult:
        g0, v0 = self.clock.now_ms(), voice_now_ms()
        audio_clock = lambda: v0 + (self.clock.now_ms() - g0)       # gate time on the voice clock
        st = {"n": 0, "prompt_end": None, "on_done": None, "answer": None, "attempt": 0}

        def speak(on_done):
            st["attempt"] += 1
            end = audio_clock() + self.prompt_ms
            st["prompt_end"], st["on_done"] = end, on_done
            if self.mode == "responded" and st["attempt"] == 1:
                start = end + ECHO_GUARD_MS + self.answer_after_ms
                st["answer"] = (start, start + self.answer_ms)

        def get(timeout_s):
            t_frame = v0 + st["n"] * FRAME_MS
            deadline = time.monotonic() + timeout_s
            while audio_clock() < t_frame:                      # wait for gate time to reach this frame
                if (stop is not None and stop.is_set()) or time.monotonic() > deadline:
                    return None
                time.sleep(0.001)
            if self.mode == "unknown" and st["attempt"] >= 1:
                return None                                     # microphone stalls after the prompt
            if st["prompt_end"] is not None and t_frame >= st["prompt_end"]:
                cb, st["prompt_end"], st["on_done"] = st["on_done"], None, None
                cb(True, t_frame)
            st["n"] += 1
            a = st["answer"]
            if a and a[0] <= t_frame < a[1]:
                return _pcm(self._voice(t_frame))
            return _pcm(self._noise())

        return run_session(get, speak, clock=audio_clock, calibrate_ms=calibrate_ms,
                           on_event=on_event, stop=stop)


class _TelemetryTee:
    """Wraps VoicePrompt's EventLog: keeps it, and mirrors each stage to telemetry voice/stage."""

    def __init__(self, inner, emit, simulated: bool):
        self.inner, self.emit, self.simulated = inner, emit, simulated
        self.events = inner.events

    def __call__(self, stage: str, t_ms: int, **fields) -> None:
        self.inner(stage, t_ms, **fields)
        if stage not in TELEMETRY_STAGES:
            return
        data = {"stage": stage}
        att = fields.get("attempt", fields.get("attempts"))
        if att is not None:
            data["attempt"] = int(att)
        for k in ("state", "reason", "speech_ms", "voice_onset_ms", "ok"):
            if k in fields:
                data[k] = fields[k]
        if self.simulated:
            data["simulated"] = True
        self.emit(**data)


class VoiceChannel:
    """Factory for one VoicePrompt per episode."""

    def __init__(self, mode: str, clock, lang: str = "en", device: Optional[str] = None,
                 log_path: Optional[str] = None, mic_backend: Optional[str] = None):
        self.mode, self.clock, self.lang, self.device, self.log_path = mode, clock, lang, device, log_path
        self.mic_backend = mic_backend          # None: $TRIAGE_MIC_BACKEND, else auto
        self.simulated = mode != "mic"

    def new_prompt(self, emit) -> VoicePrompt:
        runner = None
        if self.mode != "mic":
            runner = SimulatedMicRunner(self.mode, self.clock, PROMPT_MS.get(self.lang, 5000))
        p = VoicePrompt(lang=self.lang, device=self.device, log_path=self.log_path,
                        gate_clock=self.clock.now_ms, runner=runner, mic_backend=self.mic_backend)
        p.log = _TelemetryTee(p.log, emit, self.simulated)
        return p
