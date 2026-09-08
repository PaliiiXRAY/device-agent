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

    threading.Thread(target=_worker, daemon=True).start()


# ---------------- STT ----------------
class VoiceLoop(threading.Thread):
    """Continuous mic loop: waits for wake word, records command, executes."""

    def __init__(self, model_size: str = "tiny"):
        super().__init__(daemon=True, name="voice")
        self.model_size = model_size
        self._whisper = None
        self._audio_q: queue.Queue = queue.Queue()
        self.busy = False

    # lazily load whisper (big import + model download)
    def _stt(self, audio) -> str:
        if self._whisper is None:
            from faster_whisper import WhisperModel
            self._whisper = WhisperModel(self.model_size, device="cpu",
                                         compute_type="int8")
        segments, _ = self._whisper.transcribe(audio, language="en")
        return " ".join(s.text.strip() for s in segments).strip()

    def run(self):
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as e:
            print(f"[voice] audio backend unavailable ({e}); voice disabled.")
            return

        samplerate = 16000
        frame = int(samplerate * 0.5)   # 0.5 s chunks
        threshold = 0.005               # simple energy VAD

        print(f"[voice] listening for wake words: {config.WAKE_WORDS}")
        self._start_kill_switch()
        self._start_barge_in()
        while True:
            try:
                chunk, ov = sd.rec(frame, samplerate=samplerate, channels=1,
                                   dtype="float32")
                sd.wait()
                if chunk is None or float(np.abs(chunk).mean()) < threshold:
                    continue
                text = self._stt(chunk.flatten())
                if not text:
                    continue
                low = text.lower()
                hit = next((w for w in config.WAKE_WORDS if w in low), None)
                followup = self._in_conversation()
                if not hit and not followup:
                    continue
                if hit:
                    cmd = low.split(hit, 1)[1].strip(" ,.!?")
                else:
                    cmd = low.strip(" ,.!?")   # conversation-mode follow-up
                if not cmd:
                    speak("Yes?")
                    cmd = self._record_command(sd, np, samplerate)
                if not cmd:
                    continue
                self._extend_conversation()
                print(f"[voice] command: {cmd}")
                speak("On it.")
                self.busy = True
                result = agent_brain.run_agent(cmd, channel="voice")
                self.busy = False
                speak(result["summary"])
            except KeyboardInterrupt:
                return
            except Exception as e:
                print(f"[voice] loop error: {e}")

    # ---- conversation mode: follow-ups need no wake word for a while ----
    _CONVERSATION_TIMEOUT = 45   # seconds after a command before passive mode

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
                import numpy as np
                import sounddevice as sd
            except Exception:
                return
            frame = 8000
            while True:
                try:
                    chunk, _ = sd.rec(frame, samplerate=16000, channels=1, dtype="float32")
                    sd.wait()
                    speaking = _tts_lock.locked()
                    loud = float(np.abs(chunk).mean()) > 0.02
                    if speaking and loud:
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
            chunk, _ = sd.rec(frame, samplerate=samplerate, channels=1,
                              dtype="float32")
            sd.wait()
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
        return self._stt(audio)


def start_voice() -> VoiceLoop | None:
    if not config.VOICE_ENABLED:
        return None
    loop = VoiceLoop()
    loop.start()
    return loop
