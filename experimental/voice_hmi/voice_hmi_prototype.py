"""Voice HMI prototype: speak a prompt, listen, print answered / no answer.

Live microphone, two backends (``--mic-backend`` or ``$TRIAGE_MIC_BACKEND``):
  arecord      Linux (alsa-utils); ``--device`` is an ALSA name such as ``plughw:1,0``.
  sounddevice  PortAudio via ``pip install sounddevice``: Windows, macOS, Linux;
               ``--device`` is a device index or part of its name (``--list-devices``).
  auto         (default) arecord when it is on PATH, else sounddevice.
The prompt is ``prompts/prompt_<lang>.wav`` (car chime + recorded voice, built by
``make_prompts.py``), played with ``pw-play``/``paplay``/``aplay`` on Linux and with the
standard ``winsound`` module on Windows; without the WAV it falls back to ``spd-say``
(or ``espeak-ng``; Windows: PowerShell System.Speech).
Offline:      ``--wav file.wav`` replays a 16-bit mono recording with a simulated prompt.

    python experimental/voice_hmi/voice_hmi_prototype.py
    python experimental/voice_hmi/voice_hmi_prototype.py --lang fr+en
    python experimental/voice_hmi/voice_hmi_prototype.py --mic-backend sounddevice --device "USB"
    python experimental/voice_hmi/voice_hmi_prototype.py --wav sample.wav --prompt-at-ms 1000
    python experimental/voice_hmi/voice_hmi_prototype.py --log results/voice_hmi.jsonl

Experimental, unvalidated. Prints a JSON line in the DriverResponse format.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import wave

import numpy as np

try:                                    # Windows only: blocking WAV playback from the stdlib
    import winsound
except ImportError:                     # pragma: no cover - not Windows
    winsound = None

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))  # project root for src/

from voice_hmi import (  # noqa: E402
    ECHO_GUARD_MS, FRAME_MS, PROMPT_TEXT, SAMPLE_RATE, SOURCE_ID, AudioFrame, VoicePromptSession,
    VoiceResult, pcm16_to_float, run_offline)


def now_ms() -> int:
    return int(time.monotonic() * 1000)


def tts_command(text: str) -> list[str] | None:
    if shutil.which("spd-say"):
        return ["spd-say", "-w", text]          # -w waits until speech has finished
    for exe in ("espeak-ng", "espeak"):
        if shutil.which(exe):
            return [exe, text]
    if sys.platform == "win32" and shutil.which("powershell"):     # built-in Windows voice, blocking
        quoted = text.replace("'", "''")
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Add-Type -AssemblyName System.Speech; "
                f"(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{quoted}')"]
    return None


PROMPT_DIR = os.path.join(HERE, "prompts")


def prompt_wav(lang: str, prompt_dir: str = PROMPT_DIR) -> str | None:
    """Pre-rendered prompt (chime + speech) built by make_prompts.py, if present."""
    path = os.path.join(prompt_dir, f"prompt_{lang}.wav")
    return path if os.path.isfile(path) else None


def wav_duration_ms(path: str) -> int:
    with wave.open(path, "rb") as w:
        return int(1000 * w.getnframes() / w.getframerate())


def play_command(path: str) -> list[str] | None:
    for exe in ("pw-play", "paplay", "aplay"):     # all block until playback ends
        if shutil.which(exe):
            return [exe, path] if exe != "aplay" else [exe, "-q", path]
    return None


def _run_blocking(cmd: list[str]) -> bool:
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def play_winsound(path: str) -> bool:
    """Windows: play a WAV with the stdlib, blocking until it ends. False if it cannot play."""
    if winsound is None:
        return False
    try:
        winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        return True
    except RuntimeError:
        return False


def speak_blocking(text: str, wav: str | None = None) -> bool:
    """Play the prompt WAV (else speak ``text``) and return once it has finished.

    Linux players first (``pw-play``/``paplay``/``aplay``), then ``winsound`` on Windows,
    then text-to-speech. Returns False when nothing could be played (-> ``unknown``).
    """
    if wav:
        cmd = play_command(wav)
        if cmd:
            return _run_blocking(cmd)
        if winsound is not None:
            return play_winsound(wav)
    cmd = tts_command(text)
    return _run_blocking(cmd) if cmd else False


def speak_async(text: str, on_done, wav: str | None = None) -> None:
    def run():
        try:
            ok = speak_blocking(text, wav)
        except Exception:               # noqa: BLE001 - a playback fault must end as prompt_failed
            ok = False
        on_done(ok, now_ms())
    threading.Thread(target=run, daemon=True).start()


FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2
MIC_STALL_MS = 1000     # no audio delivered for this long (wall clock) -> microphone stalled
POLL_S = 0.05           # how often the loop wakes up when no audio arrives


class MicReader:
    """Reads fixed-size PCM frames from a byte stream on a background thread.

    The blocking ``read()`` lives here, so the session loop never blocks on a
    dead microphone: ``get()`` returns None after ``timeout_s`` and the loop
    can notice the stall. End of stream is reported as ``b""``.
    """

    def __init__(self, stream, frame_bytes: int = FRAME_BYTES) -> None:
        self._q: queue.Queue[bytes] = queue.Queue()
        self._stream = stream
        self._frame_bytes = frame_bytes
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            while True:
                buf = self._stream.read(self._frame_bytes)
                if len(buf) < self._frame_bytes:
                    break
                self._q.put(buf)
        except (OSError, ValueError):
            pass
        self._q.put(b"")

    def get(self, timeout_s: float) -> bytes | None:
        try:
            return self._q.get(timeout=timeout_s)
        except queue.Empty:
            return None


# ------------------------------------------------------------------ portable microphone (PortAudio)
MIC_BACKENDS = ("arecord", "sounddevice")


def mic_backend(requested: str | None = None) -> str:
    """Pick the microphone backend: ``requested``, else ``$TRIAGE_MIC_BACKEND``, else auto.

    auto = ``arecord`` when it is on PATH (Linux), else ``sounddevice`` (Windows, macOS).
    """
    b = (requested or os.environ.get("TRIAGE_MIC_BACKEND") or "auto").strip().lower()
    if b == "auto":
        return "arecord" if shutil.which("arecord") else "sounddevice"
    if b not in MIC_BACKENDS:
        raise ValueError(f"unknown microphone backend {b!r}: use auto, arecord or sounddevice")
    return b


def import_sounddevice():
    """Import sounddevice lazily: it is optional and only needed for the PortAudio backend."""
    try:
        import sounddevice
    except (ImportError, OSError) as e:     # OSError: the PortAudio library itself is missing
        raise SystemExit(f"sounddevice backend unavailable ({e}): pip install sounddevice "
                         "-- or use --mic-backend arecord / --wav") from e
    return sounddevice


def resolve_input_device(device, sd):
    """``None``/"" = default input; an index ("3"); or a case-insensitive part of the device name.

    With several matches the lowest index wins (on Windows that is usually the MME entry,
    which converts any device rate to 16 kHz itself).
    """
    if device is None or str(device).strip() == "":
        return None
    d = str(device).strip()
    if d.isdigit():
        return int(d)
    inputs = [(i, dev["name"]) for i, dev in enumerate(sd.query_devices())
              if dev["max_input_channels"] > 0]
    for i, name in inputs:
        if d.lower() in name.lower():
            return i
    names = "; ".join(f"{i}: {n}" for i, n in inputs) or "none"
    raise SystemExit(f"no input device matching {device!r} (inputs: {names})")


class _Resampler:
    """Streaming low-pass + linear-interpolation resampler, float in -> float out (any rates).

    Used only when the device refuses 16 kHz (e.g. a WASAPI device fixed at 48 or 44.1 kHz).
    The 63-tap windowed-sinc filter cuts at 0.45 x the output rate, so content above 8 kHz
    does not alias into the 250-4000 Hz VAD band.
    """

    def __init__(self, in_rate: float, out_rate: int = SAMPLE_RATE, taps: int = 63) -> None:
        self.step = float(in_rate) / out_rate
        fc = 0.45 * out_rate / float(in_rate)            # cut-off in cycles per input sample
        n = np.arange(taps) - (taps - 1) / 2.0
        h = 2 * fc * np.sinc(2 * fc * n) * np.hamming(taps)
        self.h = h / h.sum()
        self.hist = np.zeros(taps - 1)
        self.prev = 0.0             # last filtered sample of the previous block (index 0 below)
        self.pos = 1.0              # position of the next output sample, in that indexing

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        if len(x) == 0:
            return np.zeros(0)
        xx = np.concatenate([self.hist, x])
        y = np.convolve(xx, self.h, mode="valid")        # one filtered sample per input sample
        self.hist = xx[len(xx) - len(self.hist):]
        yy = np.concatenate([[self.prev], y])
        last = len(yy) - 1
        idx = np.arange(self.pos, last + 1e-9, self.step)
        out = np.interp(idx, np.arange(len(yy)), yy)
        self.pos = (idx[-1] + self.step if len(idx) else self.pos) - last
        self.prev = float(yy[-1])
        return out


class SoundDeviceMic:
    """PortAudio microphone with the same ``get(timeout_s)`` contract as ``MicReader``.

    PortAudio calls ``_callback`` on its own thread; the audio is cut into the same
    20 ms PCM16 frames and queued, so ``run_session`` stamps them from the sample count
    exactly as with arecord. A device that stops delivering is caught by the session's
    stall watchdog (``mic_stalled``); a stream that finishes or a callback error is
    reported as ``b""`` (``mic_stream_ended``). Both end as ``unknown``, never as an
    answer or a non-answer. ``sd`` is the sounddevice module (a fake one in tests).
    """

    def __init__(self, device=None, sd=None, frame_bytes: int = FRAME_BYTES,
                 rate: int = SAMPLE_RATE) -> None:
        self._sd = sd or import_sounddevice()
        self._q: queue.Queue[bytes] = queue.Queue()
        self._buf = bytearray()
        self._frame_bytes = frame_bytes
        self._rate = rate
        self._resampler: _Resampler | None = None
        self._ended = False
        self.overflows = 0          # PortAudio input overflows (audio dropped by the driver)
        self.device = resolve_input_device(device, self._sd)
        self.stream = self._open()
        try:
            self.stream.start()
        except Exception:
            self.close()
            raise

    def _open(self):
        sd = self._sd
        try:
            return sd.RawInputStream(samplerate=self._rate, channels=1, dtype="int16",
                                     blocksize=self._frame_bytes // 2, device=self.device,
                                     callback=self._callback, finished_callback=self._finished)
        except sd.PortAudioError:
            # The device refuses 16 kHz (e.g. WASAPI shared mode): capture at its own rate.
            native = float(sd.query_devices(self.device, "input")["default_samplerate"])
            self._resampler = _Resampler(native, self._rate)
            return sd.RawInputStream(samplerate=native, channels=1, dtype="float32",
                                     blocksize=0, device=self.device,
                                     callback=self._callback, finished_callback=self._finished)

    def _callback(self, indata, frames, time_info, status) -> None:
        try:
            if status and getattr(status, "input_overflow", False):
                self.overflows += 1
            data = bytes(indata)
            if self._resampler is not None:
                x = self._resampler.process(np.frombuffer(data, dtype=np.float32))
                data = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
            self._buf += data
            fb = self._frame_bytes
            while len(self._buf) >= fb:
                self._q.put(bytes(self._buf[:fb]))
                del self._buf[:fb]
        except Exception:               # noqa: BLE001 - report end of stream, then stop PortAudio
            self._finished()
            abort = getattr(self._sd, "CallbackAbort", None)
            if abort is not None:
                raise abort
            raise

    def _finished(self) -> None:
        if not self._ended:
            self._ended = True
            self._q.put(b"")

    def get(self, timeout_s: float) -> bytes | None:
        try:
            return self._q.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def close(self) -> None:
        for op in ("stop", "close"):
            try:
                getattr(self.stream, op)()
            except Exception:           # noqa: BLE001 - closing a dead device must not raise
                pass


def open_mic(backend: str, device: str | None, sd=None):
    """Start the microphone. Returns ``(get_chunk, close)``."""
    if backend == "arecord":
        if not shutil.which("arecord"):
            sys.exit("arecord not found (install alsa-utils), or use --mic-backend sounddevice / --wav")
        cmd = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", str(SAMPLE_RATE)]
        if device:
            cmd += ["-D", device]
        rec = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return MicReader(rec.stdout).get, rec.terminate
    mic = SoundDeviceMic(device, sd=sd)
    return mic.get, mic.close


class EventLog:
    """Appends one JSON line per stage, stamped with ``time.monotonic_ns()``.

    Stages: calibration_start, prompt_start, prompt_end, listen_start, result
    (with voice_onset_ms when answered). ``t_ms`` is audio-stream time, the
    same clock as ``DriverResponse.at_ms``.
    """

    def __init__(self, path: str | None = None, session_id: str | None = None) -> None:
        self.path = path
        self.session_id = session_id or f"{time.time_ns():x}"
        self.events: list[dict] = []

    def __call__(self, stage: str, t_ms: int, **fields) -> None:
        ev = {"session": self.session_id, "stage": stage, "t_ms": int(t_ms),
              "mono_ns": time.monotonic_ns(), **fields}
        self.events.append(ev)
        if self.path:
            with open(self.path, "a") as f:
                f.write(json.dumps(ev) + "\n")


def run_session(get_chunk, speak, clock=now_ms, calibrate_ms: int = 1000,
                stall_ms: int = MIC_STALL_MS, session: VoicePromptSession | None = None,
                on_event=None, stop: threading.Event | None = None) -> VoiceResult:
    """Drive one prompt-and-listen session from a live frame source.

    ``get_chunk(timeout_s)`` returns one PCM16 frame, ``b""`` at end of stream,
    or None if nothing arrived in time. ``speak(on_done)`` plays the prompt and
    later calls ``on_done(ok, t_ms)`` from any thread.

    Timing: frames are stamped from the sample count, anchored at the first
    frame's arrival. A pause in this process only delays frames, so a burst of
    buffered frames is still continuous audio and is not an ``audio_gap``.
    Real stalls are caught by a wall-clock watchdog (``stall_ms``) -> unknown.

    ``on_event(stage, t_ms, **fields)`` is called at each stage (see EventLog).
    Setting ``stop`` ends the session as ``unknown`` / ``cancelled``.
    """
    s = session or VoicePromptSession()
    emit = on_event or (lambda *a, **k: None)
    events: list[tuple[bool, int]] = []
    lock = threading.Lock()

    def prompt_done(ok: bool, t: int) -> None:
        with lock:
            events.append((ok, t))

    anchor: int | None = None       # stream time of sample 0
    n_frames = 0
    last_arrival = clock()

    def prompt(t: int) -> None:
        emit("prompt_start", t, attempt=s.attempts)
        speak(prompt_done)

    def report(r: VoiceResult) -> VoiceResult:
        extra = {"voice_onset_ms": r.at_ms - r.speech_ms} if r.state == "responded" else {}
        emit("result", r.at_ms, state=r.state, reason=r.reason, attempts=r.attempts,
             speech_ms=r.speech_ms, **extra)
        return r

    def finish(reason: str, t: int) -> VoiceResult:
        if s.state == s.IDLE:
            return report(VoiceResult("unknown", t, reason, 0))
        s.cancel(t, reason)
        return report(s.result)

    while s.state != s.DONE:
        if stop is not None and stop.is_set():
            return finish("cancelled", clock())
        buf = get_chunk(POLL_S)
        wall = clock()
        if buf is None:
            if wall - last_arrival > stall_ms:
                return finish("mic_stalled", wall)
            continue
        if len(buf) < FRAME_BYTES:
            return finish("mic_stream_ended", wall)
        last_arrival = wall
        if anchor is None:
            anchor = wall - FRAME_MS
            emit("calibration_start", anchor)
        t = anchor + n_frames * FRAME_MS
        n_frames += 1
        frame = AudioFrame(t, pcm16_to_float(buf))

        if s.state == s.IDLE:
            if t - anchor < calibrate_ms:
                s.observe_background(frame)
                continue
            s.start(t)
            prompt(t)
        with lock:
            pending, events[:] = list(events), []
        for ok, te in pending:
            emit("prompt_end", te, ok=ok, attempt=s.attempts)
            if ok:
                s.prompt_finished(te)
                if s.state == s.LISTENING:
                    emit("listen_start", te + ECHO_GUARD_MS, attempt=s.attempts)
            else:
                s.prompt_failed(te)
        if s.feed(frame) == "play_prompt":
            prompt(t)
    return report(s.result)


def run_live(text: str, calibrate_ms: int, device: str | None,
             wav: str | None = None, on_event=None,
             stop: threading.Event | None = None, backend: str | None = None) -> VoiceResult:
    """Live session. ``backend``: arecord | sounddevice | auto/None (see ``mic_backend``)."""
    get_chunk, close_mic = open_mic(mic_backend(backend), device)
    attempt = [0]

    def speak(on_done) -> None:
        attempt[0] += 1
        what = os.path.basename(wav) if wav else repr(text)
        print(f"[voice-hmi] prompt #{attempt[0]}: {what}", file=sys.stderr)
        speak_async(text, on_done, wav)

    try:
        return run_session(get_chunk, speak, calibrate_ms=calibrate_ms, on_event=on_event, stop=stop)
    finally:
        close_mic()


def read_wav(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            sys.exit("need 16-bit mono WAV")
        return pcm16_to_float(w.readframes(w.getnframes())), w.getframerate()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--text", default=PROMPT_TEXT, help="spoken with spd-say if no prompt WAV is found")
    ap.add_argument("--lang", default="en",
                    help="prompt language: plays prompts/prompt_<lang>.wav (chime + voice), en, fr or fr+en")
    ap.add_argument("--prompt-dir", default=PROMPT_DIR, help="folder with prompt_<lang>.wav files")
    ap.add_argument("--no-chime", action="store_true", help="ignore prompt WAVs and use spd-say")
    ap.add_argument("--wav", help="replay a 16-bit mono WAV instead of the microphone")
    ap.add_argument("--prompt-at-ms", type=int, default=1000, help="(--wav) when the prompt starts")
    ap.add_argument("--prompt-ms", type=int, default=2500, help="(--wav) simulated prompt length")
    ap.add_argument("--calibrate-ms", type=int, default=1000, help="(live) background noise calibration")
    ap.add_argument("--device", help="(live) microphone: ALSA name for arecord (e.g. plughw:1,0); "
                                      "index or part of the name for sounddevice")
    ap.add_argument("--mic-backend", choices=("auto",) + MIC_BACKENDS, default=None,
                    help="(live) arecord (Linux) or sounddevice (PortAudio: Windows/macOS/Linux); "
                         "default $TRIAGE_MIC_BACKEND, else auto = arecord if installed")
    ap.add_argument("--list-devices", action="store_true", help="print the PortAudio devices and exit")
    ap.add_argument("--log", help="append the JSON result to this file")
    ap.add_argument("--log-events", help="(live) append one JSON line per stage (monotonic_ns) for latency")
    a = ap.parse_args()

    if a.list_devices:
        print(import_sounddevice().query_devices())
        return
    if a.wav:
        samples, sr = read_wav(a.wav)
        r = run_offline(samples, a.prompt_at_ms, a.prompt_ms, sr)
    else:
        wav = None if a.no_chime else prompt_wav(a.lang, a.prompt_dir)
        if wav is None and not a.no_chime:
            print(f"[voice-hmi] no prompt_{a.lang}.wav in {a.prompt_dir}: falling back to text-to-speech "
                  "(build it with make_prompts.py)", file=sys.stderr)
        r = run_live(a.text, a.calibrate_ms, a.device, wav, on_event=EventLog(a.log_events),
                     backend=a.mic_backend)

    out = {"hmi": {"state": r.state, "source_id": SOURCE_ID, "at_ms": r.at_ms,
                   "valid": r.state != "unknown"},
           "reason": r.reason, "attempts": r.attempts, "speech_ms": r.speech_ms}
    line = json.dumps(out)
    print(line)
    if a.log:
        with open(a.log, "a") as f:
            f.write(line + "\n")


if __name__ == "__main__":
    main()
