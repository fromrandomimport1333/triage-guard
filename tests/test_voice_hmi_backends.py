"""Portable audio backends of the voice HMI (no real microphone or speaker is opened).

* backend selection (arecord / sounddevice, option, $TRIAGE_MIC_BACKEND, auto);
* the PortAudio reader (``SoundDeviceMic``) driven by a fake ``sounddevice`` module:
  same 20 ms PCM16 frames as arecord, resampling fallback, stall / failure -> unknown;
* prompt playback on Windows (``winsound``) and the text-to-speech fallback.
"""
import os
import sys
import threading
import time

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "experimental", "voice_hmi"))
sys.path.insert(0, ROOT)

import voice_hmi_prototype as p  # noqa: E402
from voice_hmi import FRAME_MS, SAMPLE_RATE  # noqa: E402
from voice_hmi_prototype import (  # noqa: E402
    FRAME_BYTES, MIC_STALL_MS, SoundDeviceMic, _Resampler, mic_backend, resolve_input_device)

N = SAMPLE_RATE * FRAME_MS // 1000
rng = np.random.default_rng(5)


def noise(ms, rate=SAMPLE_RATE, level=0.003):
    return rng.standard_normal(rate * ms // 1000) * level


def voice(ms, rate=SAMPLE_RATE, amp=0.2):
    t = np.arange(rate * ms // 1000) / rate
    return amp * sum(np.sin(2 * np.pi * 150 * k * t) / k for k in (1, 2, 3)) / 1.8 + noise(ms, rate)


def pcm(x):
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


# --------------------------------------------------------------------------- fake sounddevice
class PortAudioError(Exception):
    pass


class CallbackAbort(Exception):
    pass


class Flags:
    def __init__(self, input_overflow=False):
        self.input_overflow = input_overflow

    def __bool__(self):
        return self.input_overflow


class FakeSD:
    """Stands in for the sounddevice module. ``blocks`` are fed to the callback after start()."""
    PortAudioError = PortAudioError
    CallbackAbort = CallbackAbort

    def __init__(self, blocks=(), refuse_16k=False, native_rate=48000.0, finish=False,
                 pace_s=0.0, devices=None):
        self.blocks, self.refuse_16k, self.native_rate = list(blocks), refuse_16k, native_rate
        self.finish, self.pace_s = finish, pace_s
        self.devices = devices or [
            {"name": "Microsoft Sound Mapper - Input", "max_input_channels": 2, "default_samplerate": 44100.0},
            {"name": "Speakers (Realtek)", "max_input_channels": 0, "default_samplerate": 48000.0},
            {"name": "Microphone (USB Audio Device)", "max_input_channels": 1, "default_samplerate": 48000.0},
            {"name": "Microphone (USB Audio Device), WASAPI", "max_input_channels": 1,
             "default_samplerate": 48000.0},
        ]
        self.streams = []

    def query_devices(self, device=None, kind=None):
        if device is None and kind is None:
            return self.devices
        return {"name": "fake", "max_input_channels": 1, "default_samplerate": self.native_rate}

    def RawInputStream(self, **kw):
        if self.refuse_16k and kw["samplerate"] == SAMPLE_RATE:
            raise PortAudioError("Invalid sample rate")
        s = FakeStream(self, kw)
        self.streams.append(s)
        return s


class FakeStream:
    def __init__(self, sd, kw):
        self.sd, self.kw = sd, kw
        self.started = self.stopped = self.closed = False
        self.error = None

    def feed(self, block, status=None):
        n = len(block) if isinstance(block, (bytes, bytearray)) else 0
        self.kw["callback"](block, n, None, status or Flags())

    def _run(self):
        try:
            for b in self.sd.blocks:
                if self.stopped:
                    return
                status = None
                if isinstance(b, tuple):
                    b, status = b
                self.feed(b, status)
                if self.sd.pace_s:
                    time.sleep(self.sd.pace_s)
        except CallbackAbort as e:          # PortAudio stops the stream and calls finished_callback
            self.error = e
            return
        if self.sd.finish:
            self.kw["finished_callback"]()

    def start(self):
        self.started = True
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


# --------------------------------------------------------------------------- backend selection
def test_backend_selection(monkeypatch):
    monkeypatch.delenv("TRIAGE_MIC_BACKEND", raising=False)
    monkeypatch.setattr(p.shutil, "which", lambda exe: "/usr/bin/arecord" if exe == "arecord" else None)
    assert mic_backend() == "arecord"                       # Linux with alsa-utils: unchanged
    assert mic_backend("sounddevice") == "sounddevice"      # explicit option wins
    monkeypatch.setattr(p.shutil, "which", lambda exe: None)
    assert mic_backend() == "sounddevice"                   # Windows: no arecord
    assert mic_backend("auto") == "sounddevice"
    monkeypatch.setenv("TRIAGE_MIC_BACKEND", "arecord")
    assert mic_backend() == "arecord"                       # env var forces it
    assert mic_backend("SoundDevice") == "sounddevice"      # option beats env, case-insensitive
    with pytest.raises(ValueError):
        mic_backend("pulse")


def test_device_index_or_name_substring():
    sd = FakeSD()
    assert resolve_input_device(None, sd) is None and resolve_input_device("", sd) is None
    assert resolve_input_device("3", sd) == 3 and resolve_input_device(2, sd) == 2
    assert resolve_input_device("usb", sd) == 2             # lowest matching index (MME entry first)
    assert resolve_input_device("WASAPI", sd) == 3
    with pytest.raises(SystemExit, match="no input device"):
        resolve_input_device("Speakers", sd)               # output-only devices are not inputs


def test_missing_sounddevice_is_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)  # import raises ImportError
    with pytest.raises(SystemExit, match="pip install sounddevice"):
        p.import_sounddevice()


# --------------------------------------------------------------------------- reader
def test_reader_rechunks_into_arecord_frames():
    audio = pcm(noise(200))
    cuts = [0, 100, 740, 742, 2000, len(audio)]            # odd-sized PortAudio blocks
    sd = FakeSD()
    mic = SoundDeviceMic(sd=sd)
    kw = sd.streams[0].kw
    assert (kw["samplerate"], kw["channels"], kw["dtype"], kw["blocksize"]) == (SAMPLE_RATE, 1, "int16", N)
    for a, b in zip(cuts, cuts[1:]):
        sd.streams[0].feed(audio[a:b])
    frames = []
    while True:
        f = mic.get(0.01)
        if f is None:
            break
        frames.append(f)
    assert all(len(f) == FRAME_BYTES for f in frames)
    assert b"".join(frames) == audio[:len(frames) * FRAME_BYTES] and len(frames) == len(audio) // FRAME_BYTES
    mic.close()
    assert sd.streams[0].stopped and sd.streams[0].closed


def test_reader_counts_overflows_and_reports_end_of_stream():
    sd = FakeSD(blocks=[(pcm(noise(20)), Flags(input_overflow=True)), pcm(noise(20))], finish=True)
    mic = SoundDeviceMic(sd=sd)
    assert len(mic.get(1.0)) == FRAME_BYTES and len(mic.get(1.0)) == FRAME_BYTES
    assert mic.get(1.0) == b""
    assert mic.overflows == 1


def test_callback_error_ends_the_stream():
    sd = FakeSD(blocks=[pcm(noise(20)), object()])          # bytes(object()) raises in the callback
    mic = SoundDeviceMic(sd=sd)
    assert len(mic.get(1.0)) == FRAME_BYTES
    assert mic.get(1.0) == b""
    time.sleep(0.05)
    assert isinstance(sd.streams[0].error, CallbackAbort)


def test_resampling_fallback_when_device_refuses_16k():
    t = np.arange(48000) / 48000.0
    x = (0.5 * np.sin(2 * np.pi * 1000 * t) + 0.3 * np.sin(2 * np.pi * 12000 * t)).astype(np.float32)
    blocks = [x[i:i + 480].tobytes() for i in range(0, len(x), 480)]
    sd = FakeSD(blocks=blocks, refuse_16k=True, native_rate=48000.0, finish=True)
    mic = SoundDeviceMic("usb", sd=sd)
    assert mic.device == 2 and sd.streams[0].kw["samplerate"] == 48000.0
    assert sd.streams[0].kw["dtype"] == "float32"
    frames = []
    while True:
        f = mic.get(1.0)
        if not f:
            break
        frames.append(f)
    y = np.frombuffer(b"".join(frames), dtype="<i2").astype(np.float64) / 32768
    assert abs(len(y) - 16000) <= N                          # 1 s in -> 1 s out
    spec = np.abs(np.fft.rfft(y[1000:9000] * np.hanning(8000)))
    freqs = np.fft.rfftfreq(8000, 1 / SAMPLE_RATE)
    assert abs(freqs[np.argmax(spec)] - 1000) < 5           # tone kept at 1 kHz
    alias = spec[(freqs > 3900) & (freqs < 4100)].max()     # 12 kHz would alias to 4 kHz
    assert alias < spec.max() * 0.01
    assert 0.4 < np.max(np.abs(y[1000:9000])) < 0.6         # level kept


def test_resampler_44k1_is_continuous_across_blocks():
    rate = 44100
    t = np.arange(rate) / rate
    x = np.sin(2 * np.pi * 440 * t)
    r = _Resampler(rate)
    out = np.concatenate([r.process(x[i:i + 441]) for i in range(0, len(x), 441)])
    ref = _Resampler(rate).process(x)
    assert abs(len(out) - SAMPLE_RATE) <= 1 and np.allclose(out[:len(ref)], ref[:len(out)], atol=1e-9)
    tt = np.arange(len(out)) / SAMPLE_RATE
    expected = np.sin(2 * np.pi * 440 * (tt - 31 / rate))  # 63-tap filter: 31 samples delay
    assert np.max(np.abs(out[200:-200] - expected[200:-200])) < 0.02


# --------------------------------------------------------------------------- live loop on the fake device
def _live(monkeypatch, sd, **kw):
    monkeypatch.setattr(p, "import_sounddevice", lambda: sd)
    prompts = []

    def fake_speak(text, on_done, wav=None):            # no speaker: the prompt "plays" instantly
        prompts.append(text)
        on_done(True, p.now_ms())
    monkeypatch.setattr(p, "speak_async", fake_speak)
    t0 = time.monotonic()
    r = p.run_live("prompt", 1000, None, None, backend="sounddevice", **kw)
    return r, prompts, time.monotonic() - t0


def _blocks(x):
    b = pcm(x)
    return [b[i:i + 1024] for i in range(0, len(b), 1024)]


def test_live_sounddevice_answer_is_responded(monkeypatch):
    sd = FakeSD(blocks=_blocks(np.concatenate([noise(1500), voice(800), noise(300)])), pace_s=0.001)
    r, prompts, _ = _live(monkeypatch, sd)
    assert r.state == "responded" and len(prompts) == 1
    assert sd.streams[0].closed                            # device released after the session


def test_live_sounddevice_stall_is_unknown(monkeypatch):
    sd = FakeSD(blocks=_blocks(noise(1500)))                # then the device goes silent (unplugged)
    r, _, dt = _live(monkeypatch, sd)
    assert r.state == "unknown" and r.reason == "mic_stalled"
    assert dt < MIC_STALL_MS / 1000 + 1.0


def test_live_sounddevice_failure_is_unknown_not_no_response(monkeypatch):
    sd = FakeSD(blocks=_blocks(noise(1500)) + [object()])  # device error inside PortAudio's callback
    r, _, _ = _live(monkeypatch, sd)
    assert r.state == "unknown" and r.reason == "mic_stream_ended"


def test_live_open_failure_is_unknown_through_voice_prompt(monkeypatch):
    from hmi_trigger import VoicePrompt

    def missing():
        raise SystemExit("sounddevice backend unavailable: pip install sounddevice")
    monkeypatch.setattr(p, "import_sounddevice", missing)
    resp = VoicePrompt(mic_backend="sounddevice").start().wait(5)
    assert resp.state == "unknown" and resp.valid is False


# --------------------------------------------------------------------------- playback
class FakeWinsound:
    SND_FILENAME, SND_NODEFAULT = 0x20000, 0x2

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def PlaySound(self, path, flags):
        self.calls.append((path, flags))
        if self.fail:
            raise RuntimeError("Failed to play sound")


def test_windows_prompt_uses_winsound(monkeypatch):
    monkeypatch.setattr(p.shutil, "which", lambda exe: None)       # no pw-play / paplay / aplay
    ws = FakeWinsound()
    monkeypatch.setattr(p, "winsound", ws)
    assert p.speak_blocking("hello", "C:\\prompts\\prompt_en.wav") is True
    path, flags = ws.calls[0]
    assert path.endswith("prompt_en.wav") and flags & ws.SND_FILENAME and flags & ws.SND_NODEFAULT
    monkeypatch.setattr(p, "winsound", FakeWinsound(fail=True))
    assert p.speak_blocking("hello", "x.wav") is False             # -> prompt_failed -> unknown


def test_linux_players_still_come_first(monkeypatch):
    monkeypatch.setattr(p.shutil, "which", lambda exe: "/usr/bin/pw-play" if exe == "pw-play" else None)
    ws = FakeWinsound()
    monkeypatch.setattr(p, "winsound", ws)
    ran = []
    monkeypatch.setattr(p, "_run_blocking", lambda cmd: ran.append(cmd) or True)
    assert p.speak_blocking("hello", "x.wav") is True
    assert ran == [["pw-play", "x.wav"]] and ws.calls == []


def test_nothing_to_play_is_a_failed_prompt(monkeypatch):
    monkeypatch.setattr(p.shutil, "which", lambda exe: None)
    monkeypatch.setattr(p, "winsound", None)
    assert p.speak_blocking("hello", None) is False
    done = threading.Event()
    got = []
    p.speak_async("hello", lambda ok, t: (got.append(ok), done.set()), None)
    assert done.wait(2) and got == [False]


def test_windows_tts_fallback_quotes_text(monkeypatch):
    monkeypatch.setattr(p.sys, "platform", "win32")
    monkeypatch.setattr(p.shutil, "which", lambda exe: "C:\\ps\\powershell.exe" if exe == "powershell" else None)
    cmd = p.tts_command("Driver, are you okay? It's me.")
    assert cmd[0] == "powershell" and "System.Speech" in cmd[-1] and "It''s me." in cmd[-1]
