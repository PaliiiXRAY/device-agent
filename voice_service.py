"""Voice interface (Phase 5): always-on microphone listening for the wake word
("hey jarvis"), then transcribes the command, runs the agent, and speaks the
result back through Windows SAPI voices.

Tech: sounddevice+numpy for capture, faster-whisper for offline STT
(auto-downloads a tiny model on first run), pyttsx3 for offline TTS.
Everything degrades gracefully if a mic is missing."""

import queue
import threading

import config

_tts_lock = threading.Lock()
# PortAudio deadlocks if two threads open the mic at once (main loop + barge-in
# used to wedge the whole voice thread after ONE response). This serializes all
# microphone access.
_mic_lock = threading.Lock()


# Capture endpoint resolved once on first use (device index, native rate,
# channel count, chosen channel). WASAPI is preferred over MME because MME's
# built-in resampling badly degraded our 44.1/48 kHz mic down to 16 kHz.
_mic_cfg = {"device": "__unset__", "native_sr": None, "api": "", "channels": 1,
            "best_ch": None}


_EXTERNAL_MIC_KEYWORDS = (
    "headset", "earbud", "buds", "bluetooth", "hands-free", "handsfree",
    "airpods", "usb", "lavalier", "blue yeti", "rode", "fifine", "hyperx",
)


def _resolve_mic(sd):
    """Pick the best capture endpoint once: prefer connected external mics
    (Bluetooth headset/earbuds/USB), then WASAPI 'Microphone Array', then
    the system default input."""
    if _mic_cfg["device"] != "__unset__":
        return
    device, native_sr, channels, api = None, 48000, 1, "default"
    try:
        apis = sd.query_hostapis()
        wasapi = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        devices = list(sd.query_devices())
        best = None
        # 1) External/headset/USB mic on WASAPI (highest SNR)
        for i, d in enumerate(devices):
            if d.get("max_input_channels", 0) < 1:
                continue
            if wasapi is not None and d["hostapi"] != wasapi:
                continue
            low_name = d["name"].lower()
            if any(k in low_name for k in _EXTERNAL_MIC_KEYWORDS):
                best = (i, d)
                break
        # 2) Built-in WASAPI Microphone Array
        if best is None:
            for i, d in enumerate(devices):
                if d.get("max_input_channels", 0) < 1:
                    continue
                if wasapi is not None and d["hostapi"] != wasapi:
                    continue
                if "Microphone Array" in d["name"]:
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
    except Exception:
        device, native_sr, channels, api = None, 48000, 1, "default"
    _mic_cfg.update(device=device, native_sr=native_sr, api=api,
                    channels=channels)
    try:
        name = sd.query_devices(device)["name"][:42] if device is not None else "system default"
    except Exception:
        name = "system default"
    print(f"[voice-debug] mic: {name} @ {native_sr}Hz ch={channels} via {api}",
          flush=True)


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

    def start(self) -> bool:
        try:
            with _mic_lock:
                _resolve_mic(self.sd)
                dev = _mic_cfg["device"]
                nsr = _mic_cfg["native_sr"] or self.samplerate
                nch = _mic_cfg["channels"] or 1
                self._nsr = nsr
                block = max(1, int(round(self.chunk_s * nsr)))

                def _cb(indata, frames, time_info, status):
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


# ---------------- TTS ----------------
_stop_speaking = threading.Event()


def stop_speaking():
    """Barge-in: cut off whatever is currently being spoken."""
    _stop_speaking.set()


def _speak_edge(text: str) -> bool:
    """Natural neural TTS via edge-tts; plays through the default device.
    Returns False if edge-tts is unavailable. Honors barge-in."""
    import os
    import tempfile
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
        try:
            import time
            import pygame
            if not pygame.mixer.get_init():
                pygame.mixer.init()
            sound = pygame.mixer.Sound(path)
            chan = sound.play()
            while chan.get_busy():
                if _stop_speaking.is_set():
                    chan.stop()
                    return True
                time.sleep(0.05)
            return True
        except ImportError:
            try:
                import playsound3
                playsound3.playsound(path)
                return True
            except Exception:
                return False
        except Exception:
            return False
    except Exception:
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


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

    def _worker():
        with _tts_lock:
            _stop_speaking.clear()
            try:
                if _speak_edge(cleaned):
                    return
            except Exception:
                pass
            try:
                import pyttsx3
                eng = pyttsx3.init()
                eng.setProperty("rate", 180)
                eng.say(cleaned)
                eng.runAndWait()
            except Exception:
                pass
            try:
                import time
                time.sleep(0.6)  # debounce to avoid hearing ourselves
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


def active_stt_label() -> str:
    import os
    if config.GROQ_API_KEY and config.STT_PROVIDER != "local":
        return f"groq/{config.GROQ_STT_MODEL}"
    return f"faster-whisper/{os.getenv('STT_MODEL', 'small')}"


def _structuralize_transcript(raw_text: str, use_llm: bool | None = None) -> str:
    """Repair phonetic mishearings, filler words, and broken grammar so noisy
    speech turns into a clean, structured command (deterministic + optional LLM)."""
    import os
    import re
    text = " ".join((raw_text or "").split()).strip()
    if not text:
        return ""
    name = config.ASSISTANT_NAME
    # Instant phonetic repairs (0 ms) — handles common Whisper manglings of "aarvi"
    phonetic_rules = [
        (r"^(?:hey|ok|okay|hi)?\s*\b(?:are\s+we|our\s+v|r\s*v|rv|ar\s*v|army|harvey|avi|arvi|arvie|aarvie|aarbi|arbi|aavi|alvi)\b", f"hey {name}"),
        (r"\b(?:hey|ok|okay)\s+(?:are\s+we|our\s+v|r\s*v|rv|ar\s*v|army|harvey|avi|arvi|arvie|aarvie|aarbi|arbi|aavi|alvi|ravi)\b", f"hey {name}"),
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

    try:
        from openai import OpenAI
        if config.GROQ_API_KEY:
            client = OpenAI(api_key=config.GROQ_API_KEY,
                            base_url="https://api.groq.com/openai/v1", timeout=6.0)
            model = os.getenv("GROQ_FAST_MODEL", "llama-3.1-8b-instant")
        else:
            import agent_brain
            client = agent_brain._primary_client()
            model = config.LLM_MODEL
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system",
                 "content": f"You are a speech-to-text cleanup filter for an assistant named '{name}'. "
                            "Fix phonetic mishearings, split/broken words, and grammar while preserving "
                            "the speaker's exact intent and wake word. Return ONLY the cleaned sentence."},
                {"role": "user", "content": text},
            ],
            max_tokens=120,
            temperature=0.0,
        )
        cleaned = (resp.choices[0].message.content or "").strip()
        if cleaned and len(cleaned) <= max(200, len(text) * 2):
            return cleaned
    except Exception:
        pass
    return text


# ---------------- STT ----------------
class VoiceLoop(threading.Thread):
    """Continuous mic loop: waits for wake word, records command, executes."""

    def __init__(self, model_size: str = ""):
        super().__init__(daemon=True, name="voice")
        import os
        self.model_size = model_size or os.getenv("STT_MODEL", "small")
        self._whisper = None
        self._audio_q: queue.Queue = queue.Queue()
        self._recent_clips: list = []
        self.busy = False

    def _stt_groq(self, cleaned_audio) -> tuple | None:
        """High-accuracy fast cloud STT via Groq whisper-large-v3-turbo."""
        if not config.GROQ_API_KEY or config.STT_PROVIDER == "local":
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

            client = OpenAI(api_key=config.GROQ_API_KEY,
                            base_url="https://api.groq.com/openai/v1", timeout=10.0)
            name = config.ASSISTANT_NAME.capitalize()
            resp = client.audio.transcriptions.create(
                model=config.GROQ_STT_MODEL,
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
                "backend": f"groq/{config.GROQ_STT_MODEL}",
            }
            return text, stats
        except Exception as e:
            print(f"[voice] groq STT fallback to local ({e})", flush=True)
            return None

    # lazily load whisper (big import + model download)
    def _stt(self, audio) -> tuple:
        from audio_prep import prep_speech
        audio = prep_speech(audio, samplerate=16000)

        groq_res = self._stt_groq(audio)
        if groq_res is not None:
            return groq_res

        if self._whisper is None:
            from faster_whisper import WhisperModel
            self._whisper = WhisperModel(self.model_size, device="cpu",
                                         compute_type="int8")
        # No initial_prompt on tiny local models: it can be parroted literally.
        segments, _ = self._whisper.transcribe(
            audio, language="en",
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

    @staticmethod
    def _snr_db(audio) -> float:
        """Estimate SNR (dB) from per-frame RMS percentiles.

        Pure background noise sits around 1-4 dB; a real utterance is
        typically 7-25 dB. This laptop mic runs at only ~7 dB SNR for
        speech, so the threshold is deliberately low: it exists to catch
        noise-only windows, not to reject quiet-but-real speech.
        """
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

    def run(self):
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as e:
            print(f"[voice] audio backend unavailable ({e}); voice disabled.")
            return

        samplerate = 16000
        frame = int(samplerate * 0.5)   # 0.5 s capture chunks
        window_s = 8.0                  # cap utterance window so CPU STT never lags far behind real time
        noise_floor = 0.0030
        threshold = 0.0050
        keep = max(1, int(window_s / 0.5))

        print(f"[voice] STT={active_stt_label()} | wake words: {config.WAKE_WORDS}")
        self._start_kill_switch()
        stream = _RingAudioStream(sd, np, samplerate=samplerate, chunk_s=0.5)
        use_stream = stream.start()
        if not use_stream:
            self._start_barge_in()
        buf: list = []                  # rolling [(chunk, energy), ...] history
        speech: list = []               # accumulates CURRENT utterance (raw chunks)
        quiet = 0                       # consecutive below-threshold chunks
        endpoint = False                # True when utterance is complete
        was_speaking = False
        while True:
            try:
                chunk = stream.read(timeout=1.0) if use_stream else _capture(sd, np, samplerate, frame)
                if chunk is None:
                    continue
                energy = float(np.abs(chunk).mean())
                # If speaking: allow barge-in on loud speech and skip self-echo
                if _tts_lock.locked():
                    was_speaking = True
                    if use_stream and energy > 0.025:
                        stop_speaking()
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
                # track the ambient noise floor (fast down, very slow up) and
                # gate relative to it instead of a fixed constant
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
                # live energy to HUD
                try:
                    import agent_brain
                    en_vals = [en for _, en in buf]
                    mx = max(en_vals) if en_vals else 0.0
                    agent_brain._speak("hud", __import__("json").dumps({"status":"idle","energy":mx}))
                except Exception:
                    pass
                en_vals = [en for _, en in buf]
                pk = max(en_vals) if en_vals else 0.0
                if pk >= 0.0015:        # debug: show any non-trivial energy
                    print(f"[voice-debug] peak={pk:.4f} thr={threshold} "
                          f"{'PASS' if pk >= threshold else 'gate'}", flush=True)

                # --- VAD endpointing: transcribe only AFTER the utterance ENDS ---
                # (the old code transcribed the instant energy crossed the gate —
                #  ~0.5s into the sentence — so "what can you do for me" was cut
                #  off and lost. Now we accumulate until 1.5s of trailing silence
                #  or the window fills, then transcribe the COMPLETE phrase.)
                if energy >= threshold:
                    speech.append(chunk)
                    quiet = 0
                    if len(speech) >= keep:     # long/continuous speech — force cut
                        endpoint = True
                elif speech:
                    speech.append(chunk)        # keep trailing silence as context
                    quiet += 1
                    if quiet >= 2:              # 1.0 s of silence = done speaking
                        endpoint = True

                if not endpoint:
                    continue
                audio = np.concatenate(speech).flatten()
                speech.clear()              # consume utterance ONCE
                quiet = 0
                endpoint = False
                snr = self._snr_db(audio)
                if snr < 5.5:
                    print(f"[voice-debug] REJECTED (pre-gate low-SNR {snr:.1f}dB)", flush=True)
                    continue
                if not self._has_speech(audio):
                    print(f"[voice-debug] REJECTED (Silero VAD: no speech)", flush=True)
                    continue
                import speaker_id
                sp = speaker_id.verify(audio, sr=samplerate)
                if not sp["match"]:
                    print(f"[voice-debug] REJECTED ({sp['reason']})", flush=True)
                    continue
                print(f"[voice-debug] transcribe {len(audio)/samplerate:.1f}s "
                      f"({len(audio)} samples) snr={snr:.1f}dB", flush=True)
                text, st = self._stt(audio)
                if use_stream:
                    stream.trim(max_items=2)
                # Fast deterministic phonetic cleanup before wake check so noisy
                # wake hits ("Are we open youtube?") aren't dropped unnecessarily.
                cleaned_preview = _structuralize_transcript(text, use_llm=False) if text else ""
                wake_hit_preview = bool(cleaned_preview and self._match_wake(cleaned_preview.lower()))
                max_no_speech = 0.80 if wake_hit_preview else 0.72
                min_logprob = -1.35 if wake_hit_preview else -1.05
                # --- combined noise/hallucination rejection -----------------
                reason = None
                if snr < 5.5:
                    reason = f"low-SNR {snr:.1f}dB"
                elif st["no_speech"] > max_no_speech:
                    reason = f"no-speech {st['no_speech']:.2f}"
                elif st["logprob"] < min_logprob:
                    reason = f"low-logprob {st['logprob']:.2f}"
                elif st["comp"] > 2.40:
                    reason = f"repetitive {st['comp']:.2f}"
                elif st["speech_s"] < 0.35:
                    reason = f"too-short {st['speech_s']:.2f}s"
                elif not self._is_real_speech(cleaned_preview or text):
                    reason = "implausible"
                if reason:
                    print(f"[voice-debug] REJECTED ({reason}): {text!r}", flush=True)
                    # Only show "didn't catch that" on genuine multi-word low-confidence
                    # attempts, never on brief 1-word fillers like "Hi" or "Um".
                    if text and snr >= 5.5 and len(audio) >= samplerate * 1.5 and reason != "implausible":
                        try:
                            import agent_brain, json as _j
                            agent_brain._speak("hud", _j.dumps({
                                "status": "idle",
                                "heard": "🔇 didn't catch that (noisy)",
                            }))
                        except Exception:
                            pass
                    continue
                text = _structuralize_transcript(text)
                self._recent_clips.append(audio)
                if len(self._recent_clips) > 3:
                    self._recent_clips.pop(0)
                print(f"[voice-debug] heard ({st.get('backend', 'stt')}): {text!r}", flush=True)
                try:
                    import agent_brain, json as _j
                    agent_brain._speak("hud", _j.dumps({"status":"idle","heard":text}))
                except Exception:
                    pass
                low = text.lower()
                hit = self._match_wake(low)
                followup = self._in_conversation()
                if not hit and not followup:
                    continue
                if hit:
                    cmd = hit["cmd_from_text"](low)
                else:
                    cmd = low.strip(" ,.!?")   # conversation-mode follow-up
                    if self._is_ambient_chatter(cmd):
                        print(f"[voice-debug] ignored ambient follow-up: {cmd!r}", flush=True)
                        continue
                # a "command" that is just the wake word repeated (Whisper heard
                # "Aarvi. Aarvi." -> cmd became "aarvi") is NOT a real request;
                # prompt for the actual command instead of guessing.
                if cmd and len(cmd.split()) <= 2 and self._match_wake(cmd):
                    cmd = ""
                if not cmd:
                    # Only prompt if we're in conversation or it clearly addressed us.
                    # A stray "Aarvi" alone shouldn't always trigger "hmm?".
                    speak("Yes?")
                    cmd = self._record_command(sd, np, samplerate, stream=stream if use_stream else None)
                if not cmd:
                    continue
                # stop phrases
                stopphr = {
                    "thanks", "thank you", "that's all", "thats all",
                    "stop", "stop listening", "go to sleep", "sleep",
                    "bye", "goodbye", "done", "never mind", "nevermind",
                    "cancel", "shut up",
                }
                cl = cmd.lower()
                if cl in stopphr or any(cl.startswith(p + " ") or cl.endswith(" " + p) for p in stopphr):
                    self._last_cmd = 0
                    speak("Okay, I'll stop listening for now.")
                    buf.clear()
                    continue
                if any(p in cl for p in ("enroll my voice", "only listen to my voice", "remember my voice")):
                    speak("Recording a quick voice sample. Keep speaking for 4 seconds.")
                    sample = self._record_command_audio(sd, np, samplerate, stream=stream if use_stream else None, max_s=4.5)
                    clips = list(self._recent_clips[-2:]) + ([sample] if sample.size else [])
                    res = speaker_id.enroll_samples(clips, sr=samplerate)
                    speak("Your voiceprint is saved. I will now ignore other voices." if res.get("ok") else res.get("error", "Enrollment failed."))
                    continue
                if any(p in cl for p in ("clear my voice", "disable speaker lock", "listen to anyone", "clear voiceprint")):
                    speak(speaker_id.clear())
                    continue
                # Fast-path voice approval/denial so blocked high-risk tools
                # can be approved by voice without deadlocking
                norm_cmd = cl.strip(" .!?")
                if norm_cmd in ("approve", "yes approve", "allow", "confirm", "yes allow"):
                    import permissions
                    ok, msg = permissions.resolve_latest_pending("approved")
                    if ok:
                        speak(msg)
                        continue
                if norm_cmd in ("deny", "reject", "no deny", "cancel approval"):
                    import permissions
                    ok, msg = permissions.resolve_latest_pending("denied")
                    if ok:
                        speak(msg)
                        continue

                if self.busy:
                    speak("Still working on the previous command. Say approve or deny if prompted.")
                    continue

                if hit:
                    self._extend_conversation()
                print(f"[voice] command: {cmd}")
                speak("On it.")
                self._dispatch_agent(cmd, buf, had_wake=bool(hit))
            except KeyboardInterrupt:
                if use_stream:
                    stream.stop()
                return
            except Exception as e:
                print(f"[voice] loop error: {e}")

    def _dispatch_agent(self, cmd: str, buf: list, had_wake: bool = True):
        """Run agent_brain on a worker thread so VoiceLoop stays responsive for
        voice approvals ('approve'/'deny') and barge-in."""
        self.busy = True

        def _worker():
            last_ans = getattr(self, "_last_ans", "")
            try:
                import agent_brain
                result = agent_brain.run_agent(cmd, channel="voice")
                ans = (result.get("summary") or "").strip()
                if ans and ans.lower() == last_ans.lower() and len(ans) > 10:
                    speak("Seems like I'm looping — starting fresh.")
                    self._last_cmd = 0
                    self._last_ans = ""
                    buf.clear()
                    return
                self._last_ans = ans.lower()
                # Only keep follow-up window open if Aarvi asked a question
                # or the user explicitly woke her; otherwise return to passive mode soon.
                if ans.endswith("?"):
                    self._extend_conversation()
                elif not had_wake:
                    self._last_cmd = 0
                speak(ans)
            except Exception as e:
                print(f"[voice] agent error: {e}")
                speak("Sorry, I hit an error running that.")
            finally:
                self.busy = False

        threading.Thread(target=_worker, daemon=True, name="voice-agent").start()

    @staticmethod
    def _is_ambient_chatter(cmd: str) -> bool:
        """Filter unprompted follow-ups (when wake word wasn't spoken) so casual
        side remarks or fragments don't fire random web searches or notes."""
        t = (cmd or "").strip().lower().strip(".,!?")
        if not t:
            return True
        allow_short = {"yes", "no", "yeah", "yep", "nope", "approve", "deny",
                       "allow", "reject", "stop", "cancel", "thanks", "bye", "done"}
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
        """Silero VAD pre-filter via faster-whisper before running Whisper STT."""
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

    # Whisper hallucination filter: on near-silent / noisy audio, Whisper loves
    # to emit "What?", "Thanks for watching", "you", "So", "Okay. Okay. Okay."
    # or just the assistant's name. Only pass through text that looks like a
    # real utterance (enough words, or contains the wake word with more after it).
    _HALLUCINATIONS = {
        "what", "what?", "what.", "what's", "huh", "hm", "hmm", "you", "you.",
        "so", "so.", "okay", "okay.", "ok", "ok.", "thank you", "thanks for watching",
        "thanks for watching.", "thanks for watching!", "please subscribe",
        "subtitles by", "amara.org", "transcription by", "the end",
        "you're welcome", "bye", "bye.",
        "hello", "hi", "hi.", "yes", "no", "mm", "um", "uh", "ah", "oh",
        "let's go", "let's go.", "one more", "let me see", "let's see what's going on here.",
        # Observed on this laptop's noisy mic (7 dB SNR) — Whisper invents
        # these fluent stock phrases out of room rumble.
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
        # normalize words by stripping punctuation so "I, I, I, I" or
        # "What? What?" collapse to repeated tokens and get rejected below.
        words = [w.strip(".,!?\"'") for w in t.split()]
        words = [w for w in words if w]
        if not words:
            return False
        # a lone word is almost never a real command (except the wake word alone,
        # which the loop turns into a "Yes?" prompt — that's handled downstream).
        if len(words) == 1 and words[0] not in {w.split()[-1] for w in config.WAKE_WORDS}:
            return False
        # reject repetitive junk: "Okay. Okay. Okay.", "I, I, I, I", "What? What?"
        uniq = len(set(words))
        if uniq == 1 and len(words) >= 2:
            return False
        if len(words) >= 3 and uniq / len(words) < 0.5:
            return False
        return True

    # ---- wake-word match with fuzzy fallback (whisper often mangles names:
    # "aarvi" may come back as "avi", "arvi", "aarvie" ...) ----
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
                        for prefix in ("hey", "ok", "okay", "hi", "please"):
                            if cmd.strip().startswith(prefix + " "):
                                cmd = cmd.strip()[len(prefix):]
                        return cmd.strip(" ,.!?")
                    return {"word": w, "cmd_from_text": _cmd_from_text}
        return None

    # ---- conversation mode: short follow-up window (never locks mic forever) ----
    _CONVERSATION_TIMEOUT = int(__import__("os").getenv("VOICE_FOLLOWUP_SECONDS", "20"))

    def _in_conversation(self) -> bool:
        import time
        return time.time() - getattr(self, "_last_cmd", 0) < self._CONVERSATION_TIMEOUT

    def _extend_conversation(self):
        import time
        self._last_cmd = time.time()

    # ---- kill switch: Ctrl+Shift+Q instantly stops the mic + agent ----
    def _start_kill_switch(self):
        import threading as th

        def _kill():
            import os
            print("[voice] KILL SWITCH hit — voice disabled, agent halted.")
            speak("Shutting down voice.")
            config.VOICE_ENABLED = False
            os._exit(0)  # emergency: kill every thread including the agent

        def _watch():
            try:
                from pynput import keyboard
                with keyboard.GlobalHotKeys({"<ctrl>+<shift>+q": _kill}) as lsn:
                    lsn.join()
            except Exception as e:
                print(f"[voice] kill switch unavailable: {e}")

        th.Thread(target=_watch, daemon=True).start()

    # ---- barge-in: if the user talks while JARVIS speaks, cut the speech ----
    def _start_barge_in(self):
        import threading as th

        def _watch():
            try:
                import time

                import numpy as np
                import sounddevice as sd
            except Exception:
                return
            frame = 8000
            while True:
                try:
                    if not _tts_lock.locked():
                        # idle
                        time.sleep(0.1)
                        continue
                    chunk = _capture(sd, np, 16000, frame, timeout=0.1)
                    if chunk is None:
                        continue
                    loud = float(np.abs(chunk).mean()) > 0.02
                    if loud:
                        stop_speaking()
                except Exception:
                    return

        th.Thread(target=_watch, daemon=True).start()

    def _record_command_audio(self, sd, np, samplerate, stream=None, max_s: float = 20.0):
        frame = int(samplerate * 0.5)
        silence_frames, max_frames = 3, max(2, int(max_s / 0.5))
        quiet = 0
        buf = []
        for _ in range(max_frames):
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
        import time
        deadline = time.time() + 1.5
        while _tts_lock.locked() and time.time() < deadline:
            time.sleep(0.05)
        if stream is not None:
            stream.flush()
        audio = self._record_command_audio(sd, np, samplerate, stream=stream, max_s=15.0)
        if audio.size == 0:
            return ""
        if self._snr_db(audio) < 5.5 or not self._has_speech(audio):
            return ""
        text, st = self._stt(audio)
        if stream is not None:
            stream.trim(max_items=2)
        if st["no_speech"] > 0.72 or st["logprob"] < -1.05 or st["speech_s"] < 0.35:
            return ""
        text = _structuralize_transcript(text)
        return text if self._is_real_speech(text) else ""


def start_voice() -> VoiceLoop | None:
    if not config.VOICE_ENABLED:
        return None
    loop = VoiceLoop()
    loop.start()
    return loop
