"""Voice interface: local-first VAD + wake detection, post-wake cloud STT,
half-duplex speaker mode vs full-duplex headset barge-in, mic hot-swap, and
<250 ms cooperative cancellation.

Tech: sounddevice+numpy for capture, Silero VAD + openWakeWord/faster-whisper
for 100% local pre-wake gating, Groq STT (post-wake/follow-up only) via
model_registry, edge-tts (pygame/playsound3) with pyttsx3 fallback."""

import inspect
import os
import queue
import threading
import time

import cancellation
import config
import model_registry

_tts_lock = threading.Lock()
# PortAudio deadlocks if two threads open the mic at once (main loop + barge-in
# used to wedge the whole voice thread after ONE response). This serializes all
# microphone access.
_mic_lock = threading.Lock()


def _emit_hud(payload: dict) -> None:
    """Publish a non-blocking JSON event to the HUD / SSE channel."""
    try:
        import json
        import agent_brain
        agent_brain._speak("hud", json.dumps(payload))
    except Exception:
        pass


# Capture endpoint resolved dynamically and refreshed on hot-swap/device errors.
# WASAPI is preferred over MME because MME's built-in resampling badly degraded
# 44.1/48 kHz mics down to 16 kHz.
_mic_cfg = {
    "device": "__unset__",
    "native_sr": None,
    "api": "",
    "channels": 1,
    "best_ch": None,
    "name": "",
    "is_headset": False,
}

_EXTERNAL_MIC_KEYWORDS = (
    "headset", "earbud", "buds", "bluetooth", "hands-free", "handsfree",
    "airpods", "usb", "lavalier", "blue yeti", "rode", "fifine", "hyperx",
)


def _is_external_mic_name(name: str | None) -> bool:
    """Return True when the device name indicates an external headset/earbud/USB mic."""
    low = (name or "").strip().lower()
    return bool(low and any(k in low for k in _EXTERNAL_MIC_KEYWORDS))


def is_headset_active() -> bool:
    """Return True when an external headset/earbud/USB mic is currently active."""
    return bool(_mic_cfg.get("is_headset", False))


def _select_mic_candidate(sd) -> tuple[int | None, int, int, str, str, bool]:
    """Query host audio endpoints and pick the highest-priority capture device."""
    device, native_sr, channels, api, full_name = None, 48000, 1, "default", "system default"
    try:
        apis = list(sd.query_hostapis())
        wasapi = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        devices = list(sd.query_devices())
        best = None
        # 1) External/headset/USB mic on WASAPI (highest SNR)
        for i, d in enumerate(devices):
            if d.get("max_input_channels", 0) < 1:
                continue
            if wasapi is not None and d["hostapi"] != wasapi:
                continue
            if _is_external_mic_name(d.get("name")):
                best = (i, d)
                break
        # 2) Built-in WASAPI Microphone Array
        if best is None:
            for i, d in enumerate(devices):
                if d.get("max_input_channels", 0) < 1:
                    continue
                if wasapi is not None and d["hostapi"] != wasapi:
                    continue
                if "Microphone Array" in d.get("name", ""):
                    best = (i, d)
                    break
        # 3) WASAPI default input
        if best is None and wasapi is not None:
            di = apis[wasapi].get("default_input_device")
            if di is not None and di >= 0:
                best = (di, sd.query_devices(di))
        if best is not None:
            device, d = best
            native_sr = int(d.get("default_samplerate") or 48000)
            channels = max(1, min(2, int(d.get("max_input_channels", 1))))
            api = apis[d["hostapi"]]["name"]
            full_name = str(d.get("name") or "system default")
    except Exception:
        device, native_sr, channels, api, full_name = None, 48000, 1, "default", "system default"
    return device, native_sr, channels, api, full_name, _is_external_mic_name(full_name)


def _apply_mic_selection(
    sd,
    candidate: tuple[int | None, int, int, str, str, bool],
) -> None:
    """Update `_mic_cfg` from a selected endpoint tuple and log the change."""
    device, native_sr, channels, api, full_name, is_headset = candidate
    _mic_cfg.update(
        device=device,
        native_sr=native_sr,
        api=api,
        channels=channels,
        name=full_name,
        is_headset=is_headset,
    )
    try:
        disp = sd.query_devices(device)["name"][:42] if device is not None else full_name[:42]
    except Exception:
        disp = full_name[:42]
    mode = "headset/full-duplex" if is_headset else "speaker/half-duplex"
    print(f"[voice-debug] mic: {disp} @ {native_sr}Hz ch={channels} via {api} ({mode})", flush=True)


def _resolve_mic(sd, force: bool = False):
    """Pick the best capture endpoint: prefer connected external mics
    (Bluetooth headset/earbuds/USB), then WASAPI 'Microphone Array', then
    the system default input."""
    if not force and _mic_cfg["device"] != "__unset__":
        return
    _apply_mic_selection(sd, _select_mic_candidate(sd))


def _resample(x, sr_in, sr_out, np):
    """Anti-aliased resample of a 1-D float signal (Hamming-windowed sinc)."""
    if sr_in == sr_out or len(x) == 0:
        return x.astype(np.float32)
    taps = 255
    fc = (sr_out / 2.0) * 0.90 / sr_in
    n = np.arange(taps) - (taps - 1) / 2.0
    h = np.sinc(2.0 * fc * n) * np.hamming(taps)
    h = (h / h.sum()).astype(np.float32)
    y = np.convolve(x, h, mode="same")
    tgt = int(len(y) * sr_out / sr_in)
    if tgt < 1:
        return x.astype(np.float32)
    return np.interp(np.linspace(0, len(y) - 1, tgt),
                     np.arange(len(y)), y).astype(np.float32)


def _select_best_mono(rec, nsr: int, samplerate: int, np):
    """DC-remove per channel, pick strongest non-clipping channel, and resample."""
    rec = np.asarray(rec, dtype=np.float32)
    multi = rec.reshape(-1, 1) if rec.ndim == 1 else rec
    multi = multi - multi.mean(axis=0, keepdims=True)
    means = np.abs(multi).mean(axis=0)
    peaks = np.abs(multi).max(axis=0)
    live = means > 1e-7
    nonclip = np.where(live & (peaks < 0.98), means, -1.0)
    if nonclip.max() > 0:
        _mic_cfg["best_ch"] = int(nonclip.argmax())
    elif live.any():
        _mic_cfg["best_ch"] = int(np.where(live, means, -1.0).argmax())
    else:
        _mic_cfg["best_ch"] = 0
    ci = _mic_cfg["best_ch"]
    if ci >= multi.shape[1]:
        ci = 0
    mono = multi[:, ci].copy()
    if float(np.abs(mono).max()) > 0.98:
        mono *= 0.7
    if nsr != samplerate:
        mono = _resample(mono, nsr, samplerate, np)
    return mono.astype(np.float32)


def _capture(sd, np, samplerate, frames, timeout=None):
    """Record `frames` samples and return a mono float32 array at `samplerate`."""
    if timeout is not None:
        if not _mic_lock.acquire(blocking=True, timeout=timeout):
            return None
    else:
        _mic_lock.acquire(blocking=True)
    try:
        _resolve_mic(sd)
        dev = _mic_cfg["device"]
        nsr = _mic_cfg["native_sr"] or samplerate
        nch = _mic_cfg["channels"] or 1
        want = max(1, int(round(frames * nsr / samplerate)))
        try:
            rec = sd.rec(want, samplerate=nsr, channels=nch,
                         dtype="float32", device=dev)
            sd.wait()
        except Exception:
            rec = sd.rec(frames, samplerate=samplerate, channels=1,
                         dtype="float32")
            sd.wait()
            return np.asarray(rec, dtype=np.float32).reshape(-1)
        return _select_best_mono(rec, nsr, samplerate, np)
    finally:
        _mic_lock.release()


class _RingAudioStream:
    """Continuous non-blocking InputStream ring buffer so audio between STT/LLM
    calls is never dropped. Falls back cleanly if InputStream fails."""

    def __init__(self, sd, np, samplerate: int = 16000, chunk_s: float = 0.5):
        self.sd = sd
        self.np = np
        self.samplerate = samplerate
        self.chunk_s = chunk_s
        self.q: queue.Queue = queue.Queue(maxsize=24)
        self._stream = None
        self._nsr = samplerate
        self._had_error = False

    @property
    def active(self) -> bool:
        if self._stream is None or self._had_error:
            return False
        try:
            return bool(getattr(self._stream, "active", True))
        except Exception:
            return False

    def start(self) -> bool:
        try:
            with _mic_lock:
                _resolve_mic(self.sd)
                dev = _mic_cfg["device"]
                nsr = _mic_cfg["native_sr"] or self.samplerate
                nch = _mic_cfg["channels"] or 1
                self._nsr = nsr
                self._had_error = False
                block = max(1, int(round(self.chunk_s * nsr)))

                def _cb(indata, frames, time_info, status):
                    if status and not getattr(status, "input_overflow", False):
                        self._had_error = True
                    mono = _select_best_mono(indata, self._nsr, self.samplerate, self.np)
                    try:
                        self.q.put_nowait(mono)
                    except queue.Full:
                        try:
                            self.q.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            self.q.put_nowait(mono)
                        except queue.Full:
                            pass

                self._stream = self.sd.InputStream(
                    samplerate=nsr, channels=nch, dtype="float32",
                    device=dev, blocksize=block, callback=_cb
                )
                self._stream.start()
                return True
        except Exception as e:
            print(f"[voice] continuous stream fallback ({e})", flush=True)
            self.stop()
            return False

    def read(self, timeout: float = 1.0):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def flush(self):
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def trim(self, max_items: int = 2):
        """Drop stale older chunks so CPU Whisper time never puts the loop
        many seconds behind real-time speech."""
        while self.q.qsize() > max_items:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


# ---------------- Global Mute & TTS ----------------
_mic_muted = threading.Event()
_stop_speaking = threading.Event()
_tts_ctrl_lock = threading.Lock()
_tts_epoch = 0
_active_tts_stop = None


def is_muted() -> bool:
    """Return True when microphone listening is globally muted (Win+Alt+M)."""
    return _mic_muted.is_set()


def set_muted(muted: bool) -> bool:
    """Update global microphone mute state, stop active TTS when muting, and notify HUD."""
    state = bool(muted)
    if state:
        _mic_muted.set()
        stop_speaking()
    else:
        _mic_muted.clear()
    _emit_hud({
        "status": "muted" if state else "idle",
        "muted": state,
        "says": "Mic muted" if state else "Mic active",
        "mic": _mic_cfg.get("name", ""),
        "headset": is_headset_active(),
    })
    return state


def toggle_mute() -> bool:
    """Toggle global microphone mute state (bound to Win+Alt+M)."""
    return set_muted(not is_muted())


def _set_active_tts_stop(fn) -> None:
    global _active_tts_stop
    with _tts_ctrl_lock:
        _active_tts_stop = fn


def _clear_active_tts_stop(fn) -> None:
    global _active_tts_stop
    with _tts_ctrl_lock:
        if _active_tts_stop is fn:
            _active_tts_stop = None


def is_speaking() -> bool:
    """Return True while TTS playback is actively running."""
    return _tts_lock.locked()


def stop_speaking():
    """Barge-in / cancellation: immediately silence any active TTS playback."""
    global _tts_epoch
    with _tts_ctrl_lock:
        _tts_epoch += 1
        stopper = _active_tts_stop
    _stop_speaking.set()
    if stopper is not None:
        try:
            stopper()
        except Exception:
            pass


def _is_tts_cancelled(epoch: int | None) -> bool:
    """Return True if playback for `epoch` was stopped or superseded by a newer stop call."""
    if _stop_speaking.is_set():
        return True
    if epoch is not None:
        with _tts_ctrl_lock:
            return _tts_epoch != epoch
    return False


def _play_with_pygame(path: str, epoch: int | None = None) -> bool:
    import pygame
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    sound = pygame.mixer.Sound(path)
    chan = sound.play()
    _set_active_tts_stop(chan.stop)
    try:
        while chan.get_busy():
            if _is_tts_cancelled(epoch):
                chan.stop()
                return True
            _stop_speaking.wait(0.02)
        return True
    finally:
        _clear_active_tts_stop(chan.stop)


def _play_with_playsound3(path: str, epoch: int | None = None) -> bool:
    import playsound3
    try:
        snd = playsound3.playsound(path, block=False)
    except TypeError:
        playsound3.playsound(path)
        return True
    if hasattr(snd, "is_alive") and hasattr(snd, "stop"):
        _set_active_tts_stop(snd.stop)
        try:
            while snd.is_alive():
                if _is_tts_cancelled(epoch):
                    snd.stop()
                    return True
                _stop_speaking.wait(0.02)
            return True
        finally:
            _clear_active_tts_stop(snd.stop)
    return True


def _play_audio_file(path: str, epoch: int | None = None) -> bool:
    """Play an MP3 file via pygame or playsound3 while honoring cancellation."""
    if _is_tts_cancelled(epoch):
        return True
    try:
        return _play_with_pygame(path, epoch=epoch)
    except Exception:
        try:
            return _play_with_playsound3(path, epoch=epoch)
        except Exception:
            return False


def _speak_edge(text: str, epoch: int | None = None) -> bool:
    """Natural neural TTS via edge-tts; plays through the default device.
    Returns False if edge-tts is unavailable. Honors barge-in (<250 ms cutoff)."""
    import tempfile
    if _is_tts_cancelled(epoch):
        return True
    try:
        import asyncio
        import edge_tts
    except ImportError:
        return False

    fd, path = tempfile.mkstemp(prefix="aarvi_tts_", suffix=".mp3", dir=config.DATA_DIR)
    os.close(fd)

    async def _gen():
        voice = os.getenv("TTS_VOICE", "en-US-GuyNeural")
        await edge_tts.Communicate(text[:600], voice).save(path)
        return path

    try:
        asyncio.run(_gen())
        if _is_tts_cancelled(epoch):
            return True
        return _play_audio_file(path, epoch=epoch)
    except Exception:
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _speak_pyttsx3(text: str, epoch: int | None = None) -> None:
    """Offline SAPI TTS fallback honoring `_stop_speaking` for <250 ms cutoff."""
    if _is_tts_cancelled(epoch):
        return
    import pyttsx3
    eng = pyttsx3.init()
    eng.setProperty("rate", 180)
    eng.say(text)
    if hasattr(eng, "startLoop") and hasattr(eng, "iterate"):
        eng.startLoop(False)
        try:
            eng.iterate()
            while eng.isBusy() or getattr(getattr(eng, "proxy", None), "_queue", None):
                if _is_tts_cancelled(epoch):
                    eng.stop()
                    break
                _stop_speaking.wait(0.02)
                eng.iterate()
        finally:
            try:
                eng.endLoop()
            except Exception:
                pass
    else:
        _set_active_tts_stop(eng.stop)
        try:
            eng.runAndWait()
        finally:
            _clear_active_tts_stop(eng.stop)


def _clean_for_speech(text: str) -> str:
    """Strip markdown, code ticks, and <think> blocks so TTS sounds natural."""
    import re
    s = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[`*_#>~]", "", s)
    return " ".join(s.split())[:600]


def speak(text: str):
    """Speak text aloud (non-blocking, queued, interruptible). Uses edge-tts
    when available, falls back to offline Windows SAPI (pyttsx3)."""
    cleaned = _clean_for_speech(text)
    if not config.TTS_ENABLED or not cleaned:
        return

    with _tts_ctrl_lock:
        _stop_speaking.clear()
        my_epoch = _tts_epoch

    def _worker():
        with _tts_lock:
            if _is_tts_cancelled(my_epoch):
                return
            try:
                if _speak_edge(cleaned, epoch=my_epoch):
                    return
            except Exception:
                pass
            if _is_tts_cancelled(my_epoch):
                return
            try:
                _speak_pyttsx3(cleaned, epoch=my_epoch)
            except Exception:
                pass
            if not is_headset_active() and not _is_tts_cancelled(my_epoch):
                _stop_speaking.wait(0.35)  # half-duplex echo tail debounce

    threading.Thread(target=_worker, daemon=True, name="voice-tts").start()


_remote_stt_lock = threading.Lock()
_remote_stt_exec_lock = threading.Lock()
_remote_stt_loop = None


def synthesize_tts_mp3(text: str, timeout: float = 5.0) -> bytes:
    """Synthesize cleaned speech to MP3 bytes via edge-tts; return b'' on failure."""
    cleaned = _clean_for_speech(text)
    if not cleaned:
        return b""
    try:
        import asyncio
        import edge_tts
    except Exception:
        return b""

    voice = os.getenv("TTS_VOICE", "en-US-GuyNeural")

    async def _gen() -> bytes:
        chunks: list[bytes] = []
        comm = edge_tts.Communicate(cleaned, voice)
        async for ev in comm.stream():
            if ev.get("type") == "audio" and ev.get("data"):
                chunks.append(ev["data"])
        return b"".join(chunks)

    async def _gen_timed() -> bytes:
        return await asyncio.wait_for(_gen(), timeout=timeout)

    try:
        try:
            asyncio.get_running_loop()
            # Already inside an event loop: run in a dedicated worker thread
            out: list[bytes] = []
            err: list[BaseException] = []

            def _runner():
                try:
                    out.append(asyncio.run(_gen_timed()))
                except BaseException as exc:
                    err.append(exc)

            th = threading.Thread(target=_runner, daemon=True)
            th.start()
            th.join(timeout=timeout + 1.0)
            if err or not out:
                return b""
            return out[0]
        except RuntimeError:
            return asyncio.run(_gen_timed())
    except Exception:
        return b""


def transcribe_wav_bytes(wav_bytes: bytes) -> str:
    """Decode PCM WAV bytes into mono 16 kHz float32 audio and transcribe via VoiceLoop._stt."""
    import io
    import wave
    import numpy as _np

    if not wav_bytes:
        raise ValueError("Empty WAV audio payload.")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            frames = wf.readframes(nframes)
    except wave.Error as exc:
        raise ValueError(f"Invalid WAV container: {exc}") from exc

    if nframes <= 0 or framerate <= 0 or nchannels < 1 or sampwidth not in (1, 2, 4):
        raise ValueError("Unsupported or empty WAV format.")

    if sampwidth == 1:
        arr = (_np.frombuffer(frames, dtype=_np.uint8).astype(_np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        arr = _np.frombuffer(frames, dtype=_np.int16).astype(_np.float32) / 32768.0
    else:
        arr = _np.frombuffer(frames, dtype=_np.int32).astype(_np.float32) / 2147483648.0

    if nchannels > 1:
        usable = (arr.size // nchannels) * nchannels
        arr = arr[:usable].reshape(-1, nchannels).mean(axis=1).astype(_np.float32)

    if framerate != 16000:
        arr = _resample(arr, framerate, 16000, _np)

    global _remote_stt_loop
    with _remote_stt_lock:
        if _remote_stt_loop is None:
            _remote_stt_loop = VoiceLoop()
        loop = _remote_stt_loop

    with _remote_stt_exec_lock:
        stt_fn = loop._stt
        try:
            accepts_use_cache = "use_cache" in inspect.signature(stt_fn).parameters
        except (TypeError, ValueError):
            accepts_use_cache = False
        if accepts_use_cache:
            raw_text, _ = stt_fn(arr, use_cache=False)
        else:
            raw_text, _ = stt_fn(arr)
    return _structuralize_transcript(raw_text)


# ---------------- STT & Model Resolution ----------------
def _resolve_stt_models() -> tuple[str, str]:
    """Resolve `(cloud_stt_model, local_stt_model)` from `model_registry` 'stt' alias."""
    cloud = ""
    env_local = os.getenv("STT_MODEL", "").strip()
    local = env_local or "small"
    candidates = model_registry.resolve_alias("stt")
    for cand in candidates:
        if cand.startswith("local:"):
            tag = cand[len("local:"):]
            if tag.startswith("faster-whisper-"):
                tag = tag[len("faster-whisper-"):]
            if not env_local and tag:
                local = tag
        elif not cand.startswith("ollama:") and not cloud:
            cloud = cand
    if not candidates and not cloud:
        cloud = getattr(config, "GROQ_STT_MODEL", "") or ""
    return cloud, local


def active_stt_label() -> str:
    cloud_model, local_model = _resolve_stt_models()
    if config.GROQ_API_KEY and config.STT_PROVIDER != "local" and cloud_model:
        return f"groq/{cloud_model}"
    return f"faster-whisper/{local_model}"


def _structuralize_transcript(raw_text: str, use_llm: bool | None = None) -> str:
    """Repair phonetic mishearings, filler words, and broken grammar so noisy
    speech turns into a clean, structured command (deterministic + optional LLM)."""
    import re
    text = " ".join((raw_text or "").split()).strip()
    if not text:
        return ""
    name = config.ASSISTANT_NAME
    # Instant phonetic repairs (0 ms) — handles close phonetic spellings without
    # false-triggering on common English words like "are we" or "rv".
    phonetic_rules = [
        (
            r"^(?:hey|ok|okay|hi)?\s*\b(?:harvey|avi|arvi|arvie|aarvie|aarbi|arbi|aavi|alvi)\b",
            f"hey {name}",
        ),
        (
            r"\b(?:hey|ok|okay)[\s,]+(?:harvey|avi|arvi|arvie|aarvie|aarbi|arbi|aavi|alvi|ravi)\b",
            f"hey {name}",
        ),
        (
            r"\bcome\s+on[\s,]+(?:harvey|avi|arvi|arvie|aarvie|aarbi|arbi|aavi|alvi|ravi)\b",
            f"come on {name}",
        ),
        (r"\b(?:vice[\s-]+agent|device\s+aging)\b", "device agent"),
        (r"\b(?:you\s+tube)\b", "youtube"),
        (r"\b(?:grog|grok)\b", "Groq"),
        (r"^(?:um|uh|ah|hmm|er)+\b[\s,]*", ""),
    ]
    for pat, repl in phonetic_rules:
        text = re.sub(pat, repl, text, flags=re.IGNORECASE).strip()

    if use_llm is None:
        use_llm = bool(config.GROQ_API_KEY) or os.getenv("VOICE_LLM_CLEANUP", "0") == "1"
    if not use_llm or len(text.split()) < 3:
        return text

    messages = [
        {
            "role": "system",
            "content": (
                f"You are a speech-to-text cleanup filter for an assistant named '{name}'. "
                "Fix phonetic mishearings, split/broken words, and grammar while preserving "
                "the speaker's exact intent and wake word. Return ONLY the cleaned sentence."
            ),
        },
        {"role": "user", "content": text},
    ]
    try:
        import agent_brain
        if agent_brain._use_model_registry():
            msg_dict, _, _ = agent_brain.get_provider_client().complete("fast", messages, tools=[])
            cleaned = (msg_dict.get("content") or "").strip()
        else:
            client = agent_brain._primary_client()
            resp = client.chat.completions.create(
                model=config.LLM_MODEL,
                messages=messages,
                max_tokens=120,
                temperature=0.0,
            )
            cleaned = (resp.choices[0].message.content or "").strip()
        if cleaned and len(cleaned) <= max(200, len(text) * 2):
            return cleaned
    except Exception:
        pass
    return text


class VoiceLoop(threading.Thread):
    """Continuous mic loop: local VAD + local wake, post-wake cloud STT, and
    real cooperative cancellation."""

    WINDOW_S = 12.0
    SILENCE_CHUNKS = 3
    _CONVERSATION_TIMEOUT = int(os.getenv("VOICE_FOLLOWUP_SECONDS", "20"))
    _ABORT_PHRASES = {"stop", "cancel", "shut up", "stop it", "cancel that", "abort", "halt"}
    _EXACT_ABORT_PHRASES = _ABORT_PHRASES | {
        "stop please", "please stop", "stop now",
        "cancel please", "please cancel", "cancel now",
        "stop talking", "stop speaking",
    }
    _SLEEP_PHRASES = {
        "thanks", "thank you", "thanks a lot", "thank you very much",
        "that's all", "thats all", "stop listening", "go to sleep", "sleep",
        "bye", "goodbye", "okay bye", "ok bye", "done", "never mind", "nevermind",
    }
    _CONTROL_WORDS = {
        "stop", "cancel", "abort", "halt", "approve", "allow", "confirm", "deny", "reject",
    }

    def __init__(self, model_size: str = ""):
        super().__init__(daemon=True, name="voice")
        _, local_default = _resolve_stt_models()
        self.model_size = model_size or local_default
        self._whisper = None
        self._oww = None
        self._oww_model_path = ""
        self._audio_q: queue.Queue = queue.Queue()
        self._recent_clips: list = []
        self.busy = False
        self._barge_in_pending = False
        self._using_stream = False
        self._barge_in_started = False
        self._mic_dirty = threading.Event()
        self._stt_lock = threading.RLock()
        self._last_local_stt: tuple[tuple[int, float, float] | None, str, dict] | None = None
        self._last_cmd = 0.0
        self._last_ans = ""

    @staticmethod
    def _audio_key(audio) -> tuple[int, float, float]:
        import numpy as _np
        arr = _np.asarray(audio, dtype=_np.float32).flatten()
        if arr.size == 0:
            return (0, 0.0, 0.0)
        return (int(arr.size), float(arr[:8].sum()), float(arr[-8:].sum()))

    def _consume_local_stt(self, audio) -> tuple[str, dict] | None:
        with self._stt_lock:
            cached = self._last_local_stt
            if cached is None:
                return None
            self._last_local_stt = None
        key, text, st = cached
        if key == self._audio_key(audio):
            return text, st
        return None

    def _stt_groq(self, cleaned_audio) -> tuple | None:
        """Fast cloud STT via Groq using model resolved from model_registry 'stt' alias."""
        stt_model, _ = _resolve_stt_models()
        if not config.GROQ_API_KEY or config.STT_PROVIDER == "local" or not stt_model:
            return None
        try:
            import io
            import wave
            import numpy as _np
            from openai import OpenAI

            pcm = (_np.clip(cleaned_audio, -1.0, 1.0) * 32767.0).astype(_np.int16)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm.tobytes())
            buf.seek(0)
            buf.name = "speech.wav"

            stt_timeout = float(
                (model_registry.load_models_config().get("behavior") or {})
                .get("timeouts", {})
                .get("stt", 10.0)
            )
            client = OpenAI(
                api_key=config.GROQ_API_KEY,
                base_url=model_registry.GROQ_BASE_URL,
                timeout=stt_timeout,
            )
            name = config.ASSISTANT_NAME.capitalize()
            resp = client.audio.transcriptions.create(
                model=stt_model,
                file=buf,
                language="en",
                prompt=f"{name}, hey {name}, device agent, Groq, Ollama, DSA, Chrome, Windows.",
                response_format="verbose_json",
            )
            text = (getattr(resp, "text", "") or "").strip()
            segs = getattr(resp, "segments", None) or []
            stats = {
                "no_speech": max((float(s.get("no_speech_prob", 0.0)) if isinstance(s, dict)
                                  else float(getattr(s, "no_speech_prob", 0.0)) for s in segs), default=0.0 if text else 1.0),
                "logprob": min((float(s.get("avg_logprob", -0.2)) if isinstance(s, dict)
                                else float(getattr(s, "avg_logprob", -0.2)) for s in segs), default=-0.2 if text else -9.0),
                "comp": max((float(s.get("compression_ratio", 1.0)) if isinstance(s, dict)
                             else float(getattr(s, "compression_ratio", 1.0)) for s in segs), default=1.0),
                "speech_s": float(len(cleaned_audio)) / 16000.0 if text else 0.0,
                "backend": f"groq/{stt_model}",
            }
            return text, stats
        except Exception as e:
            print(f"[voice] groq STT fallback to local ({e})", flush=True)
            return None

    def _stt_local(self, cleaned_audio) -> tuple[str, dict]:
        """100% offline local STT via faster-whisper (never leaves the laptop)."""
        with self._stt_lock:
            if self._whisper is None:
                from faster_whisper import WhisperModel
                self._whisper = WhisperModel(self.model_size, device="cpu", compute_type="int8")
            # No initial_prompt on small local models: it can be parroted literally.
            segments, _ = self._whisper.transcribe(
                cleaned_audio, language="en",
                initial_prompt=None,
                condition_on_previous_text=False,
                vad_filter=True,
                vad_parameters={
                    "threshold": 0.30,
                    "min_silence_duration_ms": 300,
                    "min_speech_duration_ms": 100,
                    "speech_pad_ms": 150,
                },
                no_speech_threshold=0.90,
                compression_ratio_threshold=2.40,
                log_prob_threshold=-2.0,
            )
            segs = list(segments)
        text = " ".join(s.text.strip() for s in segs).strip()
        durs = [max(0.05, getattr(s, "end", 0.0) - getattr(s, "start", 0.0)) for s in segs]
        tot_d = sum(durs)
        if segs and tot_d > 0:
            w_no_speech = sum(getattr(s, "no_speech_prob", 0.0) * d for s, d in zip(segs, durs)) / tot_d
            w_logprob = sum(getattr(s, "avg_logprob", -9.0) * d for s, d in zip(segs, durs)) / tot_d
        else:
            w_no_speech, w_logprob = 1.0, -9.0
        stats = {
            "no_speech": w_no_speech,
            "logprob": w_logprob,
            "comp": max((getattr(s, "compression_ratio", 9.0) for s in segs), default=9.0),
            "speech_s": sum(max(0.0, getattr(s, "end", 0.0) - getattr(s, "start", 0.0))
                            for s in segs),
            "backend": f"local/{self.model_size}",
        }
        return text, stats

    def _stt(self, audio, use_cache: bool = True) -> tuple:
        """Transcribe post-wake/follow-up audio (Groq primary with local fallback)."""
        from audio_prep import prep_speech
        cleaned = prep_speech(audio, samplerate=16000)
        groq_res = self._stt_groq(cleaned)
        if groq_res is not None:
            if use_cache:
                with self._stt_lock:
                    self._last_local_stt = None
            return groq_res
        if use_cache:
            cached = self._consume_local_stt(audio)
            if cached is not None:
                return cached
        return self._stt_local(cleaned)

    def _openwakeword_detect(self, audio) -> tuple[bool, str]:
        """Run optional openWakeWord `.onnx` detector locally when configured."""
        model_path = (getattr(config, "OPENWAKEWORD_MODEL", "") or os.getenv("OPENWAKEWORD_MODEL", "")).strip()
        if not model_path or not os.path.exists(model_path):
            return False, ""
        try:
            import numpy as _np
            from openwakeword.model import Model as OWWModel
        except Exception:
            return False, ""

        try:
            if self._oww is None or self._oww_model_path != model_path:
                try:
                    self._oww = OWWModel(wakeword_models=[model_path], inference_framework="onnx")
                except TypeError:
                    self._oww = OWWModel(wakeword_model_paths=[model_path])
                self._oww_model_path = model_path

            thresh = float(os.getenv("OPENWAKEWORD_THRESHOLD", "0.5"))
            pcm = (_np.clip(audio, -1.0, 1.0) * 32767.0).astype(_np.int16).flatten()
            frame_sz = 1280  # 80 ms @ 16 kHz
            for start in range(0, max(1, len(pcm)), frame_sz):
                chunk = pcm[start:start + frame_sz]
                if chunk.size == 0:
                    continue
                scores = self._oww.predict(chunk) or {}
                for lbl, score in scores.items():
                    if float(score) >= thresh:
                        return True, str(lbl)
        except Exception:
            return False, ""
        return False, ""

    def _detect_local_wake(self, audio) -> tuple[bool, str]:
        """100% local wake detection via Silero VAD + openWakeWord (if configured)
        or local faster-whisper. Never invokes `_stt_groq`."""
        import numpy as _np
        if audio is None:
            return False, ""
        arr = _np.asarray(audio, dtype=_np.float32).flatten()
        if arr.size == 0 or not self._has_speech(arr):
            return False, ""

        oww_model_path = (getattr(config, "OPENWAKEWORD_MODEL", "") or os.getenv("OPENWAKEWORD_MODEL", "")).strip()
        if oww_model_path and os.path.exists(oww_model_path):
            hit_oww, label = self._openwakeword_detect(arr)
            if hit_oww:
                return True, label
            return False, ""

        from audio_prep import prep_speech
        cleaned_audio = prep_speech(arr, samplerate=16000)
        raw_text, st = self._stt_local(cleaned_audio)
        with self._stt_lock:
            self._last_local_stt = (self._audio_key(arr), raw_text, st)
        if not raw_text or st.get("no_speech", 0.0) > 0.90:
            return False, ""
        cleaned_text = _structuralize_transcript(raw_text, use_llm=False)
        if cleaned_text and self._match_wake(cleaned_text.lower()) is not None:
            return True, cleaned_text
        return False, ""

    @staticmethod
    def _snr_db(audio) -> float:
        """Estimate SNR (dB) from per-frame RMS percentiles."""
        import numpy as _np
        x = _np.asarray(audio, dtype=_np.float32).flatten()
        fr = 320  # 20 ms @ 16 kHz
        n = x.size // fr
        if n < 3:
            return 0.0
        e = _np.sqrt((x[: n * fr].reshape(n, fr) ** 2).mean(axis=1)) + 1e-9
        lo = float(_np.percentile(e, 15))
        hi = float(_np.percentile(e, 90))
        return 20.0 * _np.log10(hi / lo)

    def refresh_mic_if_changed(self, sd=None, *, reinit: bool = False) -> bool:
        """Re-probe audio endpoints under `_mic_lock` and refresh `_mic_cfg` when changed."""
        if sd is None:
            import sounddevice as sd
        with _mic_lock:
            if reinit and hasattr(sd, "_terminate") and hasattr(sd, "_initialize"):
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception:
                    pass
            cand = _select_mic_candidate(sd)
            device, native_sr, channels, _api, full_name, is_headset = cand
            cur = (
                _mic_cfg.get("device"),
                _mic_cfg.get("native_sr"),
                _mic_cfg.get("channels"),
                _mic_cfg.get("name"),
                bool(_mic_cfg.get("is_headset", False)),
            )
            nxt = (device, native_sr, channels, full_name, is_headset)
            if _mic_cfg["device"] != "__unset__" and cur == nxt:
                return False
            _apply_mic_selection(sd, cand)
        _emit_hud({"mic": full_name, "headset": is_headset})
        return True

    def _ensure_barge_in_fallback(self) -> None:
        """Start the fallback polling barge-in watcher once when streaming is inactive."""
        if not self._barge_in_started:
            self._barge_in_started = True
            self._start_barge_in()

    def _recover_or_refresh_stream(
        self,
        sd,
        stream: _RingAudioStream,
        use_stream: bool,
        now: float,
        last_mic_check: float,
    ) -> tuple[bool, float]:
        """Handle device hot-swap flags, stream errors, and periodic polling.

        Always retries `stream.start()` when devices change or continuous streaming
        is currently down, starting the fallback barge-in watcher once if needed.
        """
        dirty = self._mic_dirty.is_set()
        stream_broken = use_stream and not stream.active
        if dirty or stream_broken:
            self._mic_dirty.clear()
            if use_stream:
                stream.stop()
            self.refresh_mic_if_changed(sd, reinit=True)
            use_stream = stream.start()
            self._using_stream = use_stream
            if not use_stream:
                self._ensure_barge_in_fallback()
            return use_stream, now

        if now - last_mic_check >= 5.0:
            changed = self.refresh_mic_if_changed(sd, reinit=False)
            if changed or not use_stream:
                if use_stream:
                    stream.stop()
                use_stream = stream.start()
                self._using_stream = use_stream
                if not use_stream:
                    self._ensure_barge_in_fallback()
            return use_stream, now

        return use_stream, last_mic_check

    def _handle_tts_playback_chunk(self, chunk, energy: float, threshold: float = 0.005) -> bool:
        """Handle an audio chunk received while TTS is playing.

        - Headset mode (full-duplex): VAD speech onset stops TTS immediately and
          returns True so the caller keeps the chunk for command capture.
        - Speaker mode (half-duplex): suspends mic capture to prevent self-echo,
          stopping TTS only on a loud near-field emergency spike (> 0.03).
        """
        if is_headset_active():
            if energy >= max(threshold, 0.004) and self._has_speech(chunk):
                stop_speaking()
                return True
            return False
        if energy > 0.03:
            stop_speaking()
        return False

    def _handle_abort_or_control(
        self,
        cmd: str,
        buf: list | None = None,
        *,
        allow_sleep: bool = True,
        allow_open_abort: bool = False,
    ) -> str | None:
        """Handle immediate stop/cancel/shut-up and voice approval/sleep commands."""
        cl = " ".join((cmd or "").lower().strip(" .!?,").split())
        if not cl:
            return None
        is_abort = cl in self._EXACT_ABORT_PHRASES or (
            allow_open_abort
            and any(cl.startswith(p + " ") or cl.endswith(" " + p) for p in self._ABORT_PHRASES)
        )
        if is_abort:
            stop_speaking()
            cancellation.cancel_active("user_stop")
            self._last_cmd = 0.0
            self._last_ans = ""
            if buf is not None:
                buf.clear()
            _emit_hud({"status": "cancelled", "says": "Stopped."})
            return "stop"
        if allow_sleep and cl in self._SLEEP_PHRASES:
            if self.busy or any(p in cl for p in ("never mind", "nevermind", "stop listening")):
                stop_speaking()
                cancellation.cancel_active("user_stop")
            self._last_cmd = 0.0
            if buf is not None:
                buf.clear()
            if not self.busy:
                speak("Okay, I'll stop listening for now.")
            return "sleep"
        if cl in ("approve", "yes approve", "allow", "confirm", "yes allow"):
            import permissions
            ok, msg = permissions.resolve_latest_pending("approved")
            if ok:
                speak(msg)
                return "approve"
        if cl in ("deny", "reject", "no deny", "cancel approval"):
            import permissions
            ok, msg = permissions.resolve_latest_pending("denied")
            if ok:
                speak(msg)
                return "deny"
        return None

    def _process_utterance(
        self,
        audio,
        *,
        buf: list | None = None,
        stream=None,
        sd=None,
        np=None,
        samplerate: int = 16000,
        use_stream: bool = False,
        barge_in: bool = False,
    ):
        """Process one VAD-endpointed utterance locally first; cloud STT runs only
        after local wake fires or inside an active follow-up window."""
        if is_muted() or audio is None:
            return None
        import numpy as _np
        arr = _np.asarray(audio, dtype=_np.float32).flatten()
        if arr.size == 0:
            return None

        snr = self._snr_db(arr)
        if snr < 5.5:
            print(f"[voice-debug] REJECTED (pre-gate low-SNR {snr:.1f}dB)", flush=True)
            return None
        if not self._has_speech(arr):
            print("[voice-debug] REJECTED (Silero VAD: no speech)", flush=True)
            return None

        import speaker_id
        sp = speaker_id.verify(arr, sr=samplerate)
        if not sp["match"]:
            print(f"[voice-debug] REJECTED ({sp['reason']})", flush=True)
            return None

        followup = self._in_conversation()
        wake_ok = False
        if not followup:
            wake_ok, _local_text = self._detect_local_wake(arr)
            if not wake_ok:
                # Privacy rule: ambient audio never reaches _stt_groq before wake fires.
                if not (self.busy or barge_in):
                    return None
                # While an agent run or barge-in is active, still inspect LOCAL STT
                # only so bare "stop" / "cancel" / "shut up" / "approve" / "deny" works.
                local_pair = self._consume_local_stt(arr)
                if local_pair is None:
                    from audio_prep import prep_speech
                    local_pair = self._stt_local(prep_speech(arr, samplerate=samplerate))
                local_raw, _ = local_pair
                local_clean = _structuralize_transcript(local_raw, use_llm=False)
                handled = self._handle_abort_or_control(
                    local_clean, buf=buf, allow_sleep=False, allow_open_abort=True
                )
                return {"action": handled} if handled else None

        print(
            f"[voice-debug] transcribe {len(arr) / samplerate:.1f}s ({len(arr)} samples) snr={snr:.1f}dB",
            flush=True,
        )
        text, st = self._stt(arr)
        if use_stream and stream is not None:
            stream.trim(max_items=2)

        cleaned_preview = _structuralize_transcript(text, use_llm=False) if text else ""
        wake_hit_preview = bool(cleaned_preview and self._match_wake(cleaned_preview.lower()))
        max_no_speech = 0.80 if wake_hit_preview else 0.72
        min_logprob = -1.35 if wake_hit_preview else -1.05

        reason = None
        if snr < 5.5:
            reason = f"low-SNR {snr:.1f}dB"
        elif st.get("no_speech", 0.0) > max_no_speech:
            reason = f"no-speech {st.get('no_speech', 0.0):.2f}"
        elif st.get("logprob", -0.2) < min_logprob:
            reason = f"low-logprob {st.get('logprob', -0.2):.2f}"
        elif st.get("comp", 1.0) > 2.40:
            reason = f"repetitive {st.get('comp', 1.0):.2f}"
        elif st.get("speech_s", float(len(arr)) / samplerate) < 0.35:
            reason = f"too-short {st.get('speech_s', 0.0):.2f}s"
        elif not self._is_real_speech(cleaned_preview or text):
            reason = "implausible"

        if reason:
            print(f"[voice-debug] REJECTED ({reason}): {text!r}", flush=True)
            if text and snr >= 5.5 and len(arr) >= samplerate * 1.5 and reason != "implausible":
                _emit_hud({"status": "idle", "heard": "🔇 didn't catch that (noisy)"})
            return None

        text = _structuralize_transcript(text)
        self._recent_clips.append(arr)
        if len(self._recent_clips) > 3:
            self._recent_clips.pop(0)
        print(f"[voice-debug] heard ({st.get('backend', 'stt')}): {text!r}", flush=True)
        _emit_hud({"status": "idle", "heard": text})

        low = text.lower()
        hit = self._match_wake(low)
        if not hit and not followup and not wake_ok:
            return None
        if hit:
            cmd = hit["cmd_from_text"](low)
        else:
            cmd = low.strip(" ,.!?")
            if not wake_ok and self._is_ambient_chatter(cmd):
                print(f"[voice-debug] ignored ambient follow-up: {cmd!r}", flush=True)
                return None

        if cmd and len(cmd.split()) <= 2 and self._match_wake(cmd):
            cmd = ""
        if not cmd:
            if sd is None or np is None:
                return None
            speak("Yes?")
            cmd = self._record_command(sd, np, samplerate, stream=stream if use_stream else None)
        if not cmd:
            return None

        handled = self._handle_abort_or_control(
            cmd, buf=buf, allow_sleep=True, allow_open_abort=barge_in
        )
        if handled is not None:
            return {"action": handled}

        cl = cmd.lower()
        if not self.busy and sd is not None and np is not None:
            if any(p in cl for p in ("enroll my voice", "only listen to my voice", "remember my voice")):
                speak("Recording a quick voice sample. Keep speaking for 4 seconds.")
                sample = self._record_command_audio(
                    sd, np, samplerate, stream=stream if use_stream else None, max_s=4.5
                )
                clips = list(self._recent_clips[-2:]) + ([sample] if sample.size else [])
                res = speaker_id.enroll_samples(clips, sr=samplerate)
                speak(
                    "Your voiceprint is saved. I will now ignore other voices."
                    if res.get("ok") else res.get("error", "Enrollment failed.")
                )
                return {"action": "enroll"}
            if any(p in cl for p in ("clear my voice", "disable speaker lock", "listen to anyone", "clear voiceprint")):
                speak(speaker_id.clear())
                return {"action": "clear_voice"}

        if self.busy:
            speak("Still working on the previous command. Say approve, deny, or stop.")
            return {"action": "busy"}

        had_wake = bool(hit or wake_ok)
        if had_wake:
            self._extend_conversation()
        print(f"[voice] command: {cmd}")
        speak("On it.")
        self._dispatch_agent(cmd, buf if buf is not None else [], had_wake=had_wake)
        return {"action": "dispatch", "cmd": cmd}

    def run(self):
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as e:
            print(f"[voice] audio backend unavailable ({e}); voice disabled.")
            return

        samplerate = 16000
        frame = int(samplerate * 0.5)   # 0.5 s capture chunks
        window_s = self.WINDOW_S        # 12.0 s max utterance window
        noise_floor = 0.0030
        threshold = 0.0050
        keep = max(1, int(window_s / 0.5))

        print(f"[voice] STT={active_stt_label()} | wake words: {config.WAKE_WORDS}")
        self._start_kill_switch()
        self._start_mmdevice_watcher()
        stream = _RingAudioStream(sd, np, samplerate=samplerate, chunk_s=0.5)
        use_stream = stream.start()
        self._using_stream = use_stream
        if not use_stream:
            self._ensure_barge_in_fallback()
        buf: list = []                  # rolling [(chunk, energy), ...] history
        speech: list = []               # accumulates CURRENT utterance (raw chunks)
        quiet = 0                       # consecutive below-threshold chunks
        endpoint = False                # True when utterance is complete
        was_speaking = False
        last_mic_check = time.monotonic()

        while True:
            try:
                if is_muted():
                    if use_stream:
                        stream.flush()
                    buf.clear()
                    speech.clear()
                    quiet = 0
                    endpoint = False
                    time.sleep(0.1)
                    continue

                use_stream, last_mic_check = self._recover_or_refresh_stream(
                    sd, stream, use_stream, time.monotonic(), last_mic_check
                )

                chunk = stream.read(timeout=1.0) if use_stream else _capture(sd, np, samplerate, frame)
                if chunk is None:
                    if use_stream and not stream.active:
                        self._mic_dirty.set()
                    continue
                energy = float(np.abs(chunk).mean())

                if _tts_lock.locked():
                    was_speaking = True
                    if use_stream and self._handle_tts_playback_chunk(chunk, energy, threshold):
                        self._barge_in_pending = True
                        was_speaking = False
                        speech.append(chunk)
                        quiet = 0
                        endpoint = False
                        continue
                    speech.clear()
                    quiet = 0
                    endpoint = False
                    continue

                if was_speaking:
                    was_speaking = False
                    if use_stream:
                        stream.flush()
                    buf.clear()
                    speech.clear()
                    quiet = 0
                    endpoint = False
                    continue

                if energy < noise_floor:
                    noise_floor = 0.85 * noise_floor + 0.15 * energy
                else:
                    noise_floor = 0.9995 * noise_floor + 0.0005 * energy
                threshold = max(0.0035, noise_floor * 1.6)
                buf.append((chunk, energy))
                if len(buf) > keep:
                    buf.pop(0)
                if not buf:
                    continue

                en_vals = [en for _, en in buf]
                mx = max(en_vals) if en_vals else 0.0
                _emit_hud({"status": "idle", "energy": mx})
                if mx >= 0.0015:
                    print(
                        f"[voice-debug] peak={mx:.4f} thr={threshold} "
                        f"{'PASS' if mx >= threshold else 'gate'}",
                        flush=True,
                    )

                if energy >= threshold:
                    speech.append(chunk)
                    quiet = 0
                    if len(speech) >= keep:
                        endpoint = True
                elif speech:
                    speech.append(chunk)
                    quiet += 1
                    if quiet >= self.SILENCE_CHUNKS:   # 1.5 s trailing silence
                        endpoint = True

                if not endpoint:
                    continue
                audio = np.concatenate(speech).flatten()
                speech.clear()
                quiet = 0
                endpoint = False
                barge_in = self._barge_in_pending
                self._barge_in_pending = False
                self._process_utterance(
                    audio,
                    buf=buf,
                    stream=stream if use_stream else None,
                    sd=sd,
                    np=np,
                    samplerate=samplerate,
                    use_stream=use_stream,
                    barge_in=barge_in,
                )
            except KeyboardInterrupt:
                if use_stream:
                    stream.stop()
                return
            except Exception as e:
                print(f"[voice] loop error: {e}")
                self._mic_dirty.set()
                time.sleep(0.2)

    def _dispatch_agent(self, cmd: str, buf: list, had_wake: bool = True):
        """Run agent_brain on a worker thread so VoiceLoop stays responsive for
        voice approvals ('approve'/'deny'), 'stop'/'cancel', and barge-in."""
        self.busy = True

        def _worker():
            last_ans = getattr(self, "_last_ans", "")
            try:
                import agent_brain
                result = agent_brain.run_agent(cmd, channel="voice")
                if result.get("cancelled"):
                    self._last_cmd = 0.0
                    self._last_ans = ""
                    return
                ans = (result.get("summary") or "").strip()
                if ans and ans.lower() == last_ans.lower() and len(ans) > 10:
                    speak("Seems like I'm looping — starting fresh.")
                    self._last_cmd = 0.0
                    self._last_ans = ""
                    buf.clear()
                    return
                self._last_ans = ans.lower()
                if ans.endswith("?"):
                    self._extend_conversation()
                elif not had_wake:
                    self._last_cmd = 0.0
                speak(ans)
            except Exception as e:
                print(f"[voice] agent error: {e}")
                speak("Sorry, I hit an error running that.")
            finally:
                self.busy = False

        t = threading.Thread(target=_worker, daemon=True, name="voice-agent")
        t.start()
        return t

    @staticmethod
    def _is_ambient_chatter(cmd: str) -> bool:
        """Filter unprompted follow-ups (when wake word wasn't spoken) so casual
        side remarks or fragments don't fire random web searches or notes."""
        t = (cmd or "").strip().lower().strip(".,!?")
        if not t:
            return True
        allow_short = {
            "yes", "no", "yeah", "yep", "nope", "approve", "deny",
            "allow", "reject", "stop", "cancel", "thanks", "bye", "done",
        }
        words = t.split()
        if len(words) <= 2 and t not in allow_short:
            return True
        chatter_prefixes = (
            "anyway", "and it", "so there", "no it's", "no, it's",
            "like ", "actually ", "because ", "i don't know", "you know",
            "that's why", "which is",
        )
        return any(t.startswith(p) for p in chatter_prefixes)

    @staticmethod
    def _has_speech(audio) -> bool:
        """Silero VAD pre-filter via faster-whisper before running STT."""
        try:
            from audio_prep import prep_speech
            from faster_whisper.vad import VadOptions, get_speech_timestamps
            cleaned = prep_speech(audio, samplerate=16000)
            ts = get_speech_timestamps(
                cleaned,
                vad_options=VadOptions(threshold=0.30, min_speech_duration_ms=100),
                sampling_rate=16000,
            )
            return bool(ts)
        except Exception:
            return True

    _HALLUCINATIONS = {
        "what", "what?", "what.", "what's", "huh", "hm", "hmm", "you", "you.",
        "so", "so.", "okay", "okay.", "ok", "ok.", "thank you", "thanks for watching",
        "thanks for watching.", "thanks for watching!", "please subscribe",
        "subtitles by", "amara.org", "transcription by", "the end",
        "you're welcome", "bye", "bye.",
        "hello", "hi", "hi.", "yes", "no", "mm", "um", "uh", "ah", "oh",
        "let's go", "let's go.", "one more", "let me see", "let's see what's going on here.",
        "what's that", "what's that?", "what's that.", "what's up",
        "i'll be right back", "i'll be right back.", "good afternoon",
        "yes sir", "yes sir?", "yes sir.", "thank you very much",
    }

    def _is_real_speech(self, text: str) -> bool:
        t = (text or "").strip().lower().strip(".,!?")
        if not t:
            return False
        if t in self._HALLUCINATIONS:
            return False
        words = [w.strip(".,!?\"'") for w in t.split()]
        words = [w for w in words if w]
        if not words:
            return False
        wake_tails = {w.split()[-1] for w in config.WAKE_WORDS}
        if len(words) == 1 and words[0] not in wake_tails and words[0] not in self._CONTROL_WORDS:
            return False
        uniq = len(set(words))
        if uniq == 1 and len(words) >= 2:
            return False
        if len(words) >= 3 and uniq / len(words) < 0.5:
            return False
        return True

    @staticmethod
    def _match_wake(low: str):
        import difflib
        import re
        for w in sorted(config.WAKE_WORDS, key=len, reverse=True):
            m = re.search(rf"(?<!\w){re.escape(w)}(?!\w)", low)
            if m:
                def _exact_cmd(t, start=m.start(), end=m.end()):
                    before = t[:start].strip(" ,.!?")
                    after = t[end:].strip(" ,.!?")
                    if not after and before and all(
                        tok in {"hey", "ok", "okay", "hi", "come", "on", "please"}
                        for tok in before.split()
                    ):
                        return ""
                    return after or before
                return {"word": w, "cmd_from_text": _exact_cmd}
        words = low.replace(",", " ").split()
        for w in sorted(config.WAKE_WORDS, key=len, reverse=True):
            key = w.split()[-1]
            for tw in words:
                clean_tw = tw.strip(".,!?'\"")
                if clean_tw and difflib.SequenceMatcher(None, key, clean_tw).ratio() >= 0.75:
                    def _cmd_from_text(t, matched=clean_tw):
                        cmd = re.sub(rf"(?<!\w){re.escape(matched)}(?!\w)", "", t, count=1)
                        for prefix in ("come on", "hey", "ok", "okay", "hi", "please"):
                            if cmd.strip().startswith(prefix + " "):
                                cmd = cmd.strip()[len(prefix):]
                        return cmd.strip(" ,.!?")
                    return {"word": w, "cmd_from_text": _cmd_from_text}
        return None

    def _in_conversation(self) -> bool:
        return time.time() - getattr(self, "_last_cmd", 0) < self._CONVERSATION_TIMEOUT

    def _extend_conversation(self):
        self._last_cmd = time.time()

    def _start_kill_switch(self):
        """Register Ctrl+Shift+Q emergency kill switch and Win+Alt+M mic mute toggle."""

        def _kill():
            print("[voice] KILL SWITCH hit — voice disabled, agent halted.")
            stop_speaking()
            cancellation.cancel_active("kill_switch")
            config.VOICE_ENABLED = False
            os._exit(0)

        def _watch():
            try:
                from pynput import keyboard
                mute_hotkey = getattr(config, "VOICE_MUTE_HOTKEY", "<cmd>+<alt>+m") or "<cmd>+<alt>+m"
                with keyboard.GlobalHotKeys({
                    "<ctrl>+<shift>+q": _kill,
                    mute_hotkey: toggle_mute,
                }) as lsn:
                    lsn.join()
            except Exception as e:
                print(f"[voice] hotkeys unavailable: {e}")

        threading.Thread(target=_watch, daemon=True, name="voice-hotkeys").start()

    def _start_mmdevice_watcher(self):
        """Subscribe to Windows MMDevice notifications to flag Bluetooth/USB mic hot-swaps."""
        dirty = self._mic_dirty

        def _watch():
            try:
                import comtypes
                import pythoncom
                from comtypes import COMObject
                from pycaw.pycaw import IMMDeviceEnumerator, IMMNotificationClient
                from pycaw.constants import CLSID_MMDeviceEnumerator
            except Exception:
                return

            class _Client(COMObject):
                _com_interfaces_ = [IMMNotificationClient]

                def OnDeviceStateChanged(self, pwstrDeviceId, dwNewState):
                    dirty.set()

                def OnDeviceAdded(self, pwstrDeviceId):
                    dirty.set()

                def OnDeviceRemoved(self, pwstrDeviceId):
                    dirty.set()

                def OnDefaultDeviceChanged(self, flow, role, pwstrDefaultDeviceId):
                    dirty.set()

                def OnPropertyValueChanged(self, pwstrDeviceId, key):
                    return 0

            try:
                pythoncom.CoInitialize()
                enum = comtypes.CoCreateInstance(
                    CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL
                )
                client = _Client()
                enum.RegisterEndpointNotificationCallback(client)
                while True:
                    pythoncom.PumpWaitingMessages()
                    time.sleep(0.25)
            except Exception:
                return

        threading.Thread(target=_watch, daemon=True, name="voice-mmdevice").start()

    def _start_barge_in(self):
        """Fallback barge-in watcher when continuous InputStream is unavailable."""

        def _watch():
            try:
                import numpy as np
                import sounddevice as sd
            except Exception:
                return
            frame = 8000
            while True:
                try:
                    if self._using_stream or not _tts_lock.locked() or is_muted():
                        time.sleep(0.1)
                        continue
                    chunk = _capture(sd, np, 16000, frame, timeout=0.1)
                    if chunk is None:
                        continue
                    energy = float(np.abs(chunk).mean())
                    self._handle_tts_playback_chunk(chunk, energy, threshold=0.005)
                except Exception:
                    return

        threading.Thread(target=_watch, daemon=True, name="voice-barge-in").start()

    def _record_command_audio(self, sd, np, samplerate, stream=None, max_s: float = 20.0):
        frame = int(samplerate * 0.5)
        silence_frames, max_frames = self.SILENCE_CHUNKS, max(2, int(max_s / 0.5))
        quiet = 0
        buf = []
        for _ in range(max_frames):
            if is_muted():
                break
            chunk = stream.read(timeout=1.0) if stream is not None else _capture(sd, np, samplerate, frame)
            if chunk is None:
                break
            buf.append(chunk)
            if float(np.abs(chunk).mean()) < 0.004:
                quiet += 1
                if quiet >= silence_frames and len(buf) >= 4:
                    break
            else:
                quiet = 0
        return np.concatenate(buf).flatten() if buf else np.array([])

    def _record_command(self, sd, np, samplerate, stream=None) -> str:
        deadline = time.time() + 1.5
        while _tts_lock.locked() and time.time() < deadline:
            time.sleep(0.05)
        if stream is not None:
            stream.flush()
        audio = self._record_command_audio(sd, np, samplerate, stream=stream, max_s=15.0)
        if audio.size == 0 or is_muted():
            return ""
        if self._snr_db(audio) < 5.5 or not self._has_speech(audio):
            return ""
        text, st = self._stt(audio)
        if stream is not None:
            stream.trim(max_items=2)
        if (
            st.get("no_speech", 0.0) > 0.72
            or st.get("logprob", -0.2) < -1.05
            or st.get("speech_s", float(len(audio)) / samplerate) < 0.35
        ):
            return ""
        text = _structuralize_transcript(text)
        return text if self._is_real_speech(text) else ""


def start_voice() -> VoiceLoop | None:
    if not config.VOICE_ENABLED:
        return None
    loop = VoiceLoop()
    loop.start()
    return loop
