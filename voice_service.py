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


def _resolve_mic(sd):
    """Pick the best capture endpoint once: prefer the WASAPI 'Microphone
    Array' (modern float32 path). Falls back to the system default input."""
    if _mic_cfg["device"] != "__unset__":
        return
    device, native_sr, channels, api = None, 48000, 1, "default"
    try:
        apis = sd.query_hostapis()
        wasapi = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        best = None
        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) < 1:
                continue
            if wasapi is not None and d["hostapi"] != wasapi:
                continue
            if "Microphone Array" in d["name"]:
                best = (i, d)
                break
        if best is None and wasapi is not None:
            di = apis[wasapi].get("default_input_device")
            if di is not None and di >= 0:
                best = (di, sd.query_devices(di))
        if best is not None:
            device, d = best
            native_sr = int(d.get("default_samplerate") or 48000)
            channels = max(1, min(2, int(d.get("max_input_channels", 1))))
            api = sd.query_hostapis(d["hostapi"])["name"]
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


def _capture(sd, np, samplerate, frames, timeout=None):
    """Record `frames` samples and return a mono float32 array at `samplerate`.

    Captures from the WASAPI 'Microphone Array' at its native rate (usually
    48 kHz) with anti-aliased resampling to 16 kHz. Selects the strongest
    non-clipping channel once, then reuses it. Serialized by the mic lock.
    """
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
            # last-resort fallback: system default at the requested rate
            rec = sd.rec(frames, samplerate=samplerate, channels=1,
                         dtype="float32")
            sd.wait()
            return np.asarray(rec, dtype=np.float32).reshape(-1)
        rec = np.asarray(rec, dtype=np.float32)
        multi = rec.reshape(-1, 1) if rec.ndim == 1 else rec
        # Remove any per-channel DC offset before analysis: some endpoints
        # expose a channel that is a constant offset, not audio, and it would
        # otherwise win the "loudest channel" pick.
        multi = multi - multi.mean(axis=0, keepdims=True)
        # Always pick the strongest non-clipping channel. We must NOT gate this
        # on a loudness threshold: on this laptop channel 0 can be dead/near-
        # silent while the voice lives on channel 1, and the signal is often
        # quiet enough to never cross a threshold — which left us reading the
        # dead channel forever.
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
    finally:
        _mic_lock.release()


# ---------------- TTS ----------------
_stop_speaking = threading.Event()


def stop_speaking():
    """Barge-in: cut off whatever is currently being spoken."""
    _stop_speaking.set()


def _speak_edge(text: str) -> bool:
    """Natural neural TTS via edge-tts; plays through the default device.
    Returns False if edge-tts is unavailable. Honors barge-in."""
    try:
        import asyncio
        import edge_tts
        import playsound3
    except ImportError:
        return False

    async def _gen():
        voice = __import__("os").getenv("TTS_VOICE", "en-US-GuyNeural")
        out = __import__("os").path.join(config.DATA_DIR, "tts.mp3")
        await edge_tts.Communicate(text[:600], voice).save(out)
        return out

    try:
        path = asyncio.run(_gen())
    except Exception:
        return False
    try:
        import time
        import pygame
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


def speak(text: str):
    """Speak text aloud (non-blocking, queued, interruptible). Uses edge-tts
    when available, falls back to offline Windows SAPI (pyttsx3)."""
    if not config.TTS_ENABLED or not text:
        return

    def _worker():
        with _tts_lock:
            _stop_speaking.clear()
            try:
                if _speak_edge(text):
                    return
            except Exception:
                pass
            try:
                import pyttsx3
                eng = pyttsx3.init()
                eng.setProperty("rate", 180)
                eng.say(text[:600])
                eng.runAndWait()
            except Exception:
                pass
            try:
                import time
                time.sleep(0.6)  # debounce to avoid hearing ourselves
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


# ---------------- STT ----------------
class VoiceLoop(threading.Thread):
    """Continuous mic loop: waits for wake word, records command, executes."""

    def __init__(self, model_size: str = "base"):
        super().__init__(daemon=True, name="voice")
        self.model_size = model_size
        self._whisper = None
        self._audio_q: queue.Queue = queue.Queue()
        self.busy = False

    # lazily load whisper (big import + model download)
    def _stt(self, audio) -> tuple:
        if self._whisper is None:
            from faster_whisper import WhisperModel
            self._whisper = WhisperModel(self.model_size, device="cpu",
                                         compute_type="int8")
        # --- amplify & normalize before Whisper/VAD ---
        # This laptop's Intel Smart Sound array mic is low-level and DSP-
        # processed. prep_speech() strips DC, gates out background-only frames
        # (improving SNR), then normalizes the remaining speech to a healthy
        # level for Whisper/VAD. Without this, Whisper gets near-silence +
        # background and hallucinates fluent-but-wrong sentences.
        import numpy as _np
        from audio_prep import prep_speech
        audio = prep_speech(audio, samplerate=16000)
        # No initial_prompt: it was being PARROTED back as literal output
        # ("Okay Aarvi.") instead of transcribing the user. The fuzzy
        # wake-word matcher downstream handles any name mangling instead.
        # condition_on_previous_text=False stops Whisper carrying a
        # hallucination forward into the next transcription.
        segments, _ = self._whisper.transcribe(
            audio, language="en",
            initial_prompt=None,
            condition_on_previous_text=False,
            # Silero VAD (ONNX, bundled — runs offline). Discards non-speech
            # audio BEFORE Whisper transcribes, which is the primary defense
            # against Whisper inventing fake questions ("Are we in your room?",
            # "What? What?") out of background noise, TV, or fan sounds.
            vad_filter=True,
            vad_parameters={
                "threshold": 0.30,           # lower = catches quieter speech
                "min_silence_duration_ms": 300,
                "min_speech_duration_ms": 100,
                "speech_pad_ms": 150,
            },
            # Keep Whisper's built-in gates permissive here: we make ONE
            # combined SNR + confidence decision in run() so we can log WHY
            # a clip was rejected instead of silently dropping real speech.
            no_speech_threshold=0.90,
            compression_ratio_threshold=2.40,
            log_prob_threshold=-2.0,
        )
        segs = list(segments)
        text = " ".join(s.text.strip() for s in segs).strip()
        stats = {
            "no_speech": max((getattr(s, "no_speech_prob", 0.0) for s in segs), default=1.0),
            "logprob": min((getattr(s, "avg_logprob", -9.0) for s in segs), default=-9.0),
            "comp": max((getattr(s, "compression_ratio", 9.0) for s in segs), default=9.0),
            "speech_s": sum(max(0.0, getattr(s, "end", 0.0) - getattr(s, "start", 0.0))
                            for s in segs),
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
        window_s = 4.0                  # rolling transcription window (a full
                                        # phrase like "hey aarvi remind me..."
                                        # must fit in ONE transcription pass)
        # Adaptive energy gate: track the ambient noise floor and require a
        # chunk to sit clearly above it. This laptop mic is quiet and the room
        # noise floor is high, so a fixed gate either fires on noise forever or
        # never fires at all.
        noise_floor = 0.0030
        threshold = 0.0050
        keep = max(1, int(window_s / 0.5))

        print(f"[voice] listening for wake words: {config.WAKE_WORDS}")
        self._start_kill_switch()
        self._start_barge_in()
        buf: list = []                  # rolling [(chunk, energy), ...] history
        speech: list = []               # accumulates CURRENT utterance (raw chunks)
        quiet = 0                       # consecutive below-threshold chunks
        endpoint = False                # True when utterance is complete
        while True:
            try:
                chunk = _capture(sd, np, samplerate, frame)
                if chunk is None:
                    continue
                energy = float(np.abs(chunk).mean())
                # mute mic while speaking (avoid echo)
                if _tts_lock.locked():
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
                    if quiet >= 3:              # 1.5 s of silence = done speaking
                        endpoint = True

                if not endpoint:
                    continue
                audio = np.concatenate(speech).flatten()
                speech.clear()              # consume utterance ONCE
                quiet = 0
                endpoint = False
                snr = self._snr_db(audio)
                print(f"[voice-debug] transcribe {len(audio)/samplerate:.1f}s "
                      f"({len(audio)} samples) snr={snr:.1f}dB", flush=True)
                text, st = self._stt(audio)
                # --- combined noise/hallucination rejection -----------------
                # This mic only delivers ~7 dB SNR, so Whisper will happily
                # invent fluent sentences from room rumble. We now require
                # BOTH a plausible SNR and Whisper's own confidence to agree
                # before Aarvi treats anything as something it "heard".
                reason = None
                if snr < 5.5:
                    reason = f"low-SNR {snr:.1f}dB"
                elif st["no_speech"] > 0.55:
                    reason = f"no-speech {st['no_speech']:.2f}"
                elif st["logprob"] < -1.05:
                    reason = f"low-logprob {st['logprob']:.2f}"
                elif st["comp"] > 2.40:
                    reason = f"repetitive {st['comp']:.2f}"
                elif st["speech_s"] < 0.35:
                    reason = f"too-short {st['speech_s']:.2f}s"
                elif not self._is_real_speech(text):
                    reason = "implausible"
                if reason:
                    print(f"[voice-debug] REJECTED ({reason}): {text!r}", flush=True)
                    # Surface a short note only when something speech-like
                    # actually happened; pure background noise stays silent
                    # so the HUD isn't spammed with rejections.
                    if text and snr >= 4.0:
                        try:
                            import agent_brain, json as _j
                            agent_brain._speak("hud", _j.dumps({
                                "status": "idle",
                                "heard": "🔇 didn't catch that (noisy)",
                            }))
                        except Exception:
                            pass
                    continue
                print(f"[voice-debug] heard: {text!r}", flush=True)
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
                    exact = hit["word"] in low
                    cmd = low.split(hit["word"], 1)[1].strip(" ,.!?") if exact \
                        else hit["cmd_from_text"](low)
                else:
                    cmd = low.strip(" ,.!?")   # conversation-mode follow-up
                # a "command" that is just the wake word repeated (Whisper heard
                # "Aarvi. Aarvi." -> cmd became "aarvi") is NOT a real request;
                # prompt for the actual command instead of guessing.
                if cmd and len(cmd.split()) <= 2 and self._match_wake(cmd):
                    cmd = ""
                if not cmd:
                    # Only prompt if we're in conversation or it clearly addressed us.
                    # A stray "Aarvi" alone shouldn't always trigger "hmm?".
                    speak("Yes?")
                    cmd = self._record_command(sd, np, samplerate)
                if not cmd:
                    continue
                # stop phrases
                stopphr = {"thanks", "that's all", "thats all", "stop", "bye", "goodbye", "done"}
                cl = cmd.lower()
                if any(p in cl for p in stopphr) or any(cl.startswith(p + " ") or cl.endswith(" " + p) or cl == p for p in stopphr):
                    self._last_cmd = 0
                    speak("Okay, I'll stop listening for now.")
                    buf.clear()
                    continue
                self._extend_conversation()
                print(f"[voice] command: {cmd}")
                speak("On it.")
                self.busy = True
                last_ans = getattr(self, "_last_ans", "")
                try:
                    import agent_brain  # lazy: avoids circular import at module load
                    result = agent_brain.run_agent(cmd, channel="voice")
                except Exception as e:
                    print(f"[voice] agent error: {e}")
                    speak("Sorry, I hit an error running that.")
                    continue
                finally:
                    self.busy = False
                ans = (result.get("summary") or "").strip()
                if ans and ans.lower() == last_ans.lower() and len(ans) > 10:
                    speak("Seems like I'm looping — starting fresh.")
                    self._last_cmd = 0
                    self._last_ans = ""
                    buf.clear()
                    continue
                self._last_ans = ans.lower()
                speak(ans)
            except KeyboardInterrupt:
                return
            except Exception as e:
                import traceback
                print(f"[voice] loop error: {e}")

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
        for w in config.WAKE_WORDS:
            if w in low:
                return {"word": w, "cmd_from_text": lambda t: ""}
        words = low.replace(",", " ").split()
        for w in config.WAKE_WORDS:
            key = w.split()[-1]
            for tw in words:
                if difflib.SequenceMatcher(None, key, tw).ratio() >= 0.75:
                    def _cmd_from_text(t, matched=tw):
                        cmd = t.replace(matched, "", 1)
                        for prefix in ("hey", "ok", "okay", "hi", "please"):
                            if cmd.strip().startswith(prefix + " "):
                                cmd = cmd.strip()[len(prefix):]
                        return cmd.strip(" ,.!?")
                    return {"word": w, "cmd_from_text": _cmd_from_text}
        return None

    # ---- conversation mode: follow-ups need no wake word for a while ----
    _CONVERSATION_TIMEOUT = 180   # seconds after a command before passive mode (keep chatty)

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

    def _record_command(self, sd, np, samplerate) -> str:
        import collections
        frame = int(samplerate * 0.5)
        silence_frames, max_frames = 3, 40
        quiet = 0
        buf = []
        for _ in range(max_frames):
            chunk = _capture(sd, np, samplerate, frame)
            if chunk is None:
                break
            buf.append(chunk)
            if float(np.abs(chunk).mean()) < 0.004:
                quiet += 1
                if quiet >= silence_frames:
                    break
            else:
                quiet = 0
        audio = np.concatenate(buf).flatten() if buf else np.array([])
        if audio.size == 0:
            return ""
        return self._stt(audio)[0]


def start_voice() -> VoiceLoop | None:
    if not config.VOICE_ENABLED:
        return None
    loop = VoiceLoop()
    loop.start()
    return loop
