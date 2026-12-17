"""Tests for local-first voice pipeline, headset/speaker barge-in, hot-swap, Win+Alt+M mute, and <250ms stop."""

from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import agent_brain
import cancellation
import config
import model_registry
import speaker_id
import voice_service


@pytest.fixture(autouse=True)
def _isolate_voice_state(monkeypatch, tmp_path):
    """Ensure voice globals, mute state, mic config, and voiceprint stay isolated per test."""
    orig_cfg = dict(voice_service._mic_cfg)
    voice_service._mic_cfg.update(
        device="__unset__",
        native_sr=None,
        api="",
        channels=1,
        best_ch=None,
        name="",
        is_headset=False,
    )
    voice_service._stop_speaking.clear()
    if hasattr(voice_service, "_mic_muted"):
        voice_service._mic_muted.clear()
    monkeypatch.setattr(speaker_id, "VOICEPRINT_PATH", str(tmp_path / "voiceprint.json"))
    model_registry.reset_registry()
    yield
    voice_service._stop_speaking.clear()
    if hasattr(voice_service, "_mic_muted"):
        voice_service._mic_muted.clear()
    voice_service._mic_cfg.clear()
    voice_service._mic_cfg.update(orig_cfg)
    model_registry.reset_registry()


def _speech_like_audio(duration_s: float = 1.0, sr: int = 16000) -> np.ndarray:
    """Build a voiced waveform surrounded by quiet frames so SNR > 15 dB."""
    n = int(duration_s * sr)
    t = np.arange(n, dtype=np.float32) / sr
    env = np.full(n, 0.005, dtype=np.float32)
    s0, s1 = int(n * 0.25), int(n * 0.80)
    env[s0:s1] = 1.0
    return (env * (0.25 * np.sin(2 * np.pi * 220 * t) + 0.1 * np.sin(2 * np.pi * 440 * t))).astype(np.float32)


def test_wake_words_include_come_on_aarvi_and_no_rv_false_trigger(monkeypatch):
    # Clean env defaults (no .env overrides) must default ASSISTANT_NAME="aarvi"
    # and include "come on aarvi" in WAKE_WORDS
    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **kw: False)
    for k in ("ASSISTANT_NAME", "WAKE_WORDS"):
        monkeypatch.delenv(k, raising=False)
    ns = {"__file__": str(Path(config.__file__).resolve())}
    exec(Path(config.__file__).read_text(encoding="utf-8"), ns)
    assert ns["ASSISTANT_NAME"] == "aarvi"
    assert ns["WAKE_WORDS"] == ["aarvi", "hey aarvi", "come on aarvi", "ok aarvi", "aarbi", "hey aarbi"]
    assert config.ASSISTANT_NAME == "aarvi"

    monkeypatch.setattr(
        config,
        "WAKE_WORDS",
        ["aarvi", "hey aarvi", "come on aarvi", "ok aarvi", "aarbi", "hey aarbi"],
    )
    loop = voice_service.VoiceLoop()
    hit = loop._match_wake("come on aarvi set a timer")
    assert hit is not None
    assert hit["cmd_from_text"]("come on aarvi set a timer") == "set a timer"

    assert loop._match_wake("are we going out today") is None
    assert loop._match_wake("let's drive the rv home") is None

    # _structuralize_transcript must not rewrite "are we", "rv", "r v", or "our v" to "hey aarvi"
    for phrase in (
        "are we going out today",
        "let's drive the rv home",
        "check the r v park",
        "our v is ready",
    ):
        cleaned = voice_service._structuralize_transcript(phrase, use_llm=False)
        assert loop._match_wake(cleaned.lower()) is None


def test_ambient_audio_never_calls_cloud_stt(monkeypatch):
    called = []
    detect_calls = []
    loop = voice_service.VoiceLoop()
    monkeypatch.setattr(loop, "_stt_groq", lambda a: called.append(True) or ("x", {}))
    monkeypatch.setattr(loop, "_detect_local_wake", lambda a: detect_calls.append(True) or (False, ""))
    loop._process_utterance(np.zeros(16000, dtype=np.float32))
    assert called == []

    # Even when audio passes SNR + Silero VAD, non-wake ambient speech must never call _stt_groq
    monkeypatch.setattr(loop, "_has_speech", lambda a: True)
    loop._process_utterance(_speech_like_audio(1.0))
    assert len(detect_calls) == 1
    assert called == []


def test_detect_local_wake_uses_local_vad_and_openwakeword_or_faster_whisper(monkeypatch, tmp_path):
    loop = voice_service.VoiceLoop()
    groq_calls = []
    local_calls = []
    monkeypatch.setattr(loop, "_stt_groq", lambda a: groq_calls.append(a) or ("cloud", {}))

    # 1. Silero VAD negative -> returns (False, "") without touching faster-whisper or Groq
    monkeypatch.setattr(loop, "_has_speech", lambda a: False)
    monkeypatch.setattr(loop, "_stt_local", lambda a: local_calls.append(a) or ("hey aarvi", {}))
    assert loop._detect_local_wake(_speech_like_audio(1.0)) == (False, "")
    assert local_calls == []
    assert groq_calls == []

    # 2. Without openWakeWord .onnx -> uses local faster-whisper, never _stt_groq
    monkeypatch.setattr(loop, "_has_speech", lambda a: True)
    monkeypatch.setattr(config, "OPENWAKEWORD_MODEL", "", raising=False)
    monkeypatch.setattr(
        loop,
        "_stt_local",
        lambda a: local_calls.append(a) or (
            "hey aarvi set a timer",
            {"no_speech": 0.1, "logprob": -0.2, "comp": 1.0, "speech_s": 1.0, "backend": "local/small"},
        ),
    )
    ok, txt = loop._detect_local_wake(_speech_like_audio(1.0))
    assert ok is True
    assert "aarvi" in txt.lower()
    assert len(local_calls) == 1
    assert groq_calls == []

    # Non-wake local transcript returns (False, "")
    monkeypatch.setattr(
        loop,
        "_stt_local",
        lambda a: (
            "are we going out today",
            {"no_speech": 0.1, "logprob": -0.2, "comp": 1.0, "speech_s": 1.0, "backend": "local/small"},
        ),
    )
    assert loop._detect_local_wake(_speech_like_audio(1.0)) == (False, "")
    assert groq_calls == []

    # 3. With openWakeWord .onnx configured -> uses openWakeWord directly without cloud or faster-whisper
    onnx_file = tmp_path / "hey_aarvi.onnx"
    onnx_file.write_bytes(b"fake-onnx")
    monkeypatch.setattr(config, "OPENWAKEWORD_MODEL", str(onnx_file), raising=False)
    local_calls.clear()

    class _FakeOWWModel:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def predict(self, chunk):
            return {"hey_aarvi": 0.92}

    fake_oww_mod = SimpleNamespace(Model=_FakeOWWModel)
    monkeypatch.setitem(sys.modules, "openwakeword", SimpleNamespace(model=fake_oww_mod))
    monkeypatch.setitem(sys.modules, "openwakeword.model", fake_oww_mod)

    ok_oww, wake_lbl = loop._detect_local_wake(_speech_like_audio(0.5))
    assert ok_oww is True
    assert wake_lbl
    assert local_calls == []
    assert groq_calls == []


def test_is_headset_active_controls_barge_in(monkeypatch):
    assert voice_service._is_external_mic_name("Headset (Noise Buds VS102)") is True
    assert voice_service._is_external_mic_name("Microphone Array (Intel Smart Sound)") is False

    loop = voice_service.VoiceLoop()
    monkeypatch.setattr(loop, "_has_speech", lambda chunk: True)
    stopped = []
    monkeypatch.setattr(voice_service, "stop_speaking", lambda: stopped.append(True))

    chunk = _speech_like_audio(0.5)

    # Speaker mode (half-duplex): normal echo (0.015) suspends mic capture without stopping TTS
    monkeypatch.setitem(voice_service._mic_cfg, "is_headset", False)
    assert loop._handle_tts_playback_chunk(chunk, energy=0.015, threshold=0.005) is False
    assert stopped == []

    # Speaker mode: loud near-field spike (> 0.03) triggers emergency stop, still discards echo chunk
    assert loop._handle_tts_playback_chunk(chunk, energy=0.045, threshold=0.005) is False
    assert stopped == [True]

    # Headset mode (full-duplex): VAD speech onset stops TTS immediately and retains chunk for capture
    stopped.clear()
    monkeypatch.setitem(voice_service._mic_cfg, "is_headset", True)
    assert loop._handle_tts_playback_chunk(chunk, energy=0.012, threshold=0.005) is True
    assert stopped == [True]


def test_stop_speaking_cuts_off_tts_under_250ms(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TTS_ENABLED", True)
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))

    # 1. pygame playback cutoff < 250 ms
    playing = threading.Event()
    stopped_pygame = threading.Event()

    class _FakeChan:
        def get_busy(self):
            return not stopped_pygame.is_set()

        def stop(self):
            stopped_pygame.set()

    class _FakeSound:
        def __init__(self, path):
            self.path = path

        def play(self):
            playing.set()
            return _FakeChan()

    fake_pygame = SimpleNamespace(
        mixer=SimpleNamespace(
            get_init=lambda: True,
            init=lambda: None,
            Sound=_FakeSound,
        )
    )

    class _FakeComm:
        def __init__(self, text, voice):
            pass

        async def save(self, path):
            Path(path).write_bytes(b"mp3")

    monkeypatch.setitem(sys.modules, "pygame", fake_pygame)
    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=_FakeComm))

    voice_service.speak("This is a long test sentence that should stop immediately.")
    assert playing.wait(timeout=1.5)
    t0 = time.perf_counter()
    voice_service.stop_speaking()
    assert stopped_pygame.wait(timeout=0.25)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 250

    # 2. playsound3 fallback cutoff < 250 ms (when pygame unavailable)
    playing_ps = threading.Event()
    stopped_ps = threading.Event()

    class _FakePlaySoundObj:
        def is_alive(self):
            return not stopped_ps.is_set()

        def stop(self):
            stopped_ps.set()

    def _fake_playsound(path, block=True):
        playing_ps.set()
        if not block:
            return _FakePlaySoundObj()
        stopped_ps.wait(2.0)

    monkeypatch.setitem(sys.modules, "pygame", None)
    monkeypatch.setitem(sys.modules, "playsound3", SimpleNamespace(playsound=_fake_playsound))
    voice_service.speak("Another sentence via playsound3 fallback.")
    assert playing_ps.wait(timeout=1.5)
    t0 = time.perf_counter()
    voice_service.stop_speaking()
    assert stopped_ps.wait(timeout=0.25)
    assert (time.perf_counter() - t0) * 1000 < 250

    # 3. pyttsx3 fallback cutoff < 250 ms (when edge_tts unavailable)
    playing_sapi = threading.Event()
    stopped_sapi = threading.Event()

    class _FakePyttsx3:
        def setProperty(self, k, v):
            pass

        def say(self, txt):
            pass

        def startLoop(self, useDriverLoop=True):
            pass

        def iterate(self):
            playing_sapi.set()

        def isBusy(self):
            return not stopped_sapi.is_set()

        def stop(self):
            stopped_sapi.set()

        def endLoop(self):
            pass

    monkeypatch.setitem(sys.modules, "edge_tts", None)
    monkeypatch.setitem(sys.modules, "pyttsx3", SimpleNamespace(init=lambda: _FakePyttsx3()))
    voice_service.speak("Fallback offline speech that must cancel immediately.")
    assert playing_sapi.wait(timeout=1.5)
    t0 = time.perf_counter()
    voice_service.stop_speaking()
    assert stopped_sapi.wait(timeout=0.25)
    assert (time.perf_counter() - t0) * 1000 < 250


def test_voice_stop_cancels_active_when_busy_and_dispatch_skips_cancelled_speak(monkeypatch):
    # 1. While loop.busy is True, "stop" / "cancel" / "shut up" (with or without wake word)
    #    must call stop_speaking() + cancel_active() and must NOT call speak()
    for utterance in ("hey aarvi stop", "hey aarvi cancel", "hey aarvi shut up", "stop", "cancel", "shut up"):
        tok = cancellation.begin_run()
        try:
            loop = voice_service.VoiceLoop()
            loop.busy = True
            stopped = []
            spoken = []
            groq_called = []
            monkeypatch.setattr(voice_service, "stop_speaking", lambda: stopped.append(True))
            monkeypatch.setattr(voice_service, "speak", lambda txt: spoken.append(txt))
            monkeypatch.setattr(loop, "_has_speech", lambda a: True)
            monkeypatch.setattr(loop, "_stt_groq", lambda a: groq_called.append(True) or None)
            monkeypatch.setattr(
                loop,
                "_stt_local",
                lambda a, u=utterance: (
                    u,
                    {"no_speech": 0.05, "logprob": -0.1, "comp": 1.0, "speech_s": 0.8, "backend": "local/small"},
                ),
            )

            res = loop._process_utterance(_speech_like_audio(1.0))
            assert res == {"action": "stop"}
            assert tok.is_cancelled is True
            assert stopped == [True]
            assert spoken == []
            if not utterance.startswith("hey "):
                assert groq_called == []
        finally:
            cancellation.end_run(tok)

    # 2. In _dispatch_agent, if result.get("cancelled") is True, do NOT speak(ans) or extend conversation
    loop2 = voice_service.VoiceLoop()
    loop2._last_cmd = time.time()
    spoken2 = []
    monkeypatch.setattr(voice_service, "speak", lambda txt: spoken2.append(txt))
    monkeypatch.setattr(
        agent_brain,
        "run_agent",
        lambda cmd, channel="voice": {"summary": "Stopped.", "cancelled": True, "plan": "", "log": []},
    )
    t = loop2._dispatch_agent("open notepad", [], had_wake=True)
    t.join(timeout=2.0)
    assert spoken2 == []
    assert loop2._last_cmd == 0
    assert loop2.busy is False


def test_post_wake_and_followup_allow_cloud_stt_with_local_cache_reuse(monkeypatch):
    # Post-wake: _detect_local_wake fires once via _stt_local, then _stt_groq runs;
    # if _stt_groq falls back (returns None), _stt_local is NOT run a second time on the same clip.
    loop = voice_service.VoiceLoop()
    monkeypatch.setattr(loop, "_has_speech", lambda a: True)
    local_runs = []
    groq_runs = []
    dispatched = []

    monkeypatch.setattr(
        loop,
        "_stt_local",
        lambda a: local_runs.append(a) or (
            "hey aarvi what time is it",
            {"no_speech": 0.05, "logprob": -0.2, "comp": 1.0, "speech_s": 1.0, "backend": "local/small"},
        ),
    )
    monkeypatch.setattr(loop, "_stt_groq", lambda a: groq_runs.append(a) or None)
    monkeypatch.setattr(voice_service, "speak", lambda txt: None)
    monkeypatch.setattr(loop, "_dispatch_agent", lambda cmd, buf, had_wake=True: dispatched.append((cmd, had_wake)))

    res = loop._process_utterance(_speech_like_audio(1.0))
    assert res == {"action": "dispatch", "cmd": "what time is it"}
    assert len(local_runs) == 1
    assert len(groq_runs) == 1
    assert dispatched == [("what time is it", True)]

    # Active follow-up window allows _stt_groq directly without re-requiring wake word
    groq_runs.clear()
    dispatched.clear()
    monkeypatch.setattr(
        loop,
        "_stt_groq",
        lambda a: groq_runs.append(a) or (
            "tell me a joke",
            {"no_speech": 0.05, "logprob": -0.2, "comp": 1.0, "speech_s": 1.0, "backend": "groq/test"},
        ),
    )
    res2 = loop._process_utterance(_speech_like_audio(1.0))
    assert res2 == {"action": "dispatch", "cmd": "tell me a joke"}
    assert len(groq_runs) == 1
    assert dispatched == [("tell me a joke", False)]


def test_win_alt_m_mute_state_toggles_and_blocks_utterance(monkeypatch):
    hud_events = []
    agent_brain.set_speak_hook("hud", hud_events.append)
    try:
        captured_hotkeys = {}

        class _FakeListener:
            def __init__(self, mapping):
                captured_hotkeys.update(mapping)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def join(self):
                return None

        monkeypatch.setitem(
            sys.modules,
            "pynput",
            SimpleNamespace(keyboard=SimpleNamespace(GlobalHotKeys=lambda m: _FakeListener(m))),
        )
        loop = voice_service.VoiceLoop()
        loop._start_kill_switch()
        # Wait briefly for daemon thread to enter GlobalHotKeys
        deadline = time.time() + 1.0
        while "<cmd>+<alt>+m" not in captured_hotkeys and time.time() < deadline:
            time.sleep(0.01)

        assert "<ctrl>+<shift>+q" in captured_hotkeys
        assert "<cmd>+<alt>+m" in captured_hotkeys
        assert voice_service.is_muted() is False

        # Trigger Win+Alt+M hotkey callback
        captured_hotkeys["<cmd>+<alt>+m"]()
        assert voice_service.is_muted() is True
        assert any('"muted": true' in ev.lower() for ev in hud_events)

        # While muted, _process_utterance drops audio before wake/STT
        wake_called = []
        monkeypatch.setattr(loop, "_detect_local_wake", lambda a: wake_called.append(True) or (True, "hey aarvi"))
        assert loop._process_utterance(_speech_like_audio(1.0)) is None
        assert wake_called == []

        # Toggle again -> unmuted
        captured_hotkeys["<cmd>+<alt>+m"]()
        assert voice_service.is_muted() is False
    finally:
        agent_brain.clear_speak_hook("hud")


def test_hot_swap_resolve_mic_refresh_if_changed():
    devices = [
        {"name": "Microphone Array (Intel Smart Sound)", "max_input_channels": 2, "hostapi": 0, "default_samplerate": 48000},
    ]

    class _HotSwapSD:
        def query_hostapis(self):
            return [{"name": "Windows WASAPI", "default_input_device": 0}]

        def query_devices(self, idx=None):
            return devices[idx] if idx is not None else list(devices)

    loop = voice_service.VoiceLoop()
    sd = _HotSwapSD()

    # Initial resolution selects built-in Microphone Array
    assert loop.refresh_mic_if_changed(sd) is True
    assert voice_service._mic_cfg["device"] == 0
    assert voice_service.is_headset_active() is False
    # Unchanged devices -> returns False
    assert loop.refresh_mic_if_changed(sd) is False

    # Hot-plug Bluetooth headset -> switches automatically to headset & flags headset mode
    devices.append(
        {"name": "Headset (Noise Buds VS102)", "max_input_channels": 1, "hostapi": 0, "default_samplerate": 16000}
    )
    assert loop.refresh_mic_if_changed(sd) is True
    assert voice_service._mic_cfg["device"] == 1
    assert voice_service.is_headset_active() is True
    assert loop.refresh_mic_if_changed(sd) is False

    # Unplug headset -> falls back to Microphone Array cleanly
    devices.pop()
    assert loop.refresh_mic_if_changed(sd) is True
    assert voice_service._mic_cfg["device"] == 0
    assert voice_service.is_headset_active() is False


def test_no_hardcoded_models_and_registry_resolution_in_voice_service(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    forbidden_ids = [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "llama-3.1-8b-instant",
        "llama-3.3-70b-versatile",
        "qwen/qwen3.8-27b",
        "whisper-large-v3-turbo",
        "llama3.2:3b",
        "llama3.1",
        "qwen3.5:4b",
    ]
    for fname in ("config.py", "voice_service.py"):
        src = (root / fname).read_text(encoding="utf-8")
        for mid in forbidden_ids:
            assert mid not in src, f"Hardcoded model ID {mid!r} found in {fname}"

    # _structuralize_transcript LLM cleanup resolves via model_registry ("fast"), not hardcoded IDs
    seen_aliases = []

    class _FakeProvider:
        def complete(self, alias, messages, tools=None, cancel_token=None):
            seen_aliases.append(alias)
            return {"role": "assistant", "content": "hey aarvi open notepad"}, "groq/resolved", {}

    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_test")
    monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
    monkeypatch.setattr(agent_brain, "get_provider_client", lambda: _FakeProvider())
    out = voice_service._structuralize_transcript("hey aarvi open notepad", use_llm=True)
    assert seen_aliases == ["fast"]
    assert out == "hey aarvi open notepad"

    # _stt_groq resolves model from model_registry.resolve_alias("stt")
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"custom-stt-model"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: set())
    monkeypatch.setattr(model_registry, "load_models_config", lambda: {
        "aliases": {"stt": ["custom-stt-model", "local:faster-whisper-small"]},
        "behavior": model_registry._DEFAULT_BEHAVIOR,
    })
    model_registry.refresh_models("gsk_test", "http://localhost:11434")
    monkeypatch.setattr(config, "STT_PROVIDER", "auto")
    assert voice_service.active_stt_label() == "groq/custom-stt-model"


def test_voice_loop_vad_constants_12s_window_and_3_quiet_chunks():
    assert voice_service.VoiceLoop.WINDOW_S == 12.0
    assert voice_service.VoiceLoop.SILENCE_CHUNKS == 3


def test_post_wake_commands_with_stop_or_cancel_are_not_hijacked_when_idle(monkeypatch):
    # Isolate offline phonetic cleanup from any live GROQ_API_KEY in .env
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    # Real commands containing "stop" or "cancel" must dispatch when idle (not abort)
    non_abort_cases = [
        ("hey aarvi cancel my 3pm meeting", "cancel my 3pm meeting"),
        ("hey aarvi stop spotify", "stop spotify"),
        ("hey aarvi stop the timer", "stop the timer"),
        ("hey aarvi where is the bus stop", "where is the bus stop"),
    ]
    for utterance, expected_cmd in non_abort_cases:
        loop = voice_service.VoiceLoop()
        stopped = []
        dispatched = []
        tok = cancellation.begin_run()
        try:
            monkeypatch.setattr(voice_service, "stop_speaking", lambda: stopped.append(True))
            monkeypatch.setattr(voice_service, "speak", lambda txt: None)
            monkeypatch.setattr(loop, "_has_speech", lambda a: True)
            monkeypatch.setattr(loop, "_stt_groq", lambda a: None)
            monkeypatch.setattr(
                loop,
                "_stt_local",
                lambda a, u=utterance: (
                    u,
                    {"no_speech": 0.05, "logprob": -0.1, "comp": 1.0, "speech_s": 1.0, "backend": "local/small"},
                ),
            )
            monkeypatch.setattr(loop, "_dispatch_agent", lambda cmd, buf, had_wake=True: dispatched.append(cmd))

            res = loop._process_utterance(_speech_like_audio(1.0))
            assert res == {"action": "dispatch", "cmd": expected_cmd}, f"{utterance!r} was hijacked: {res}"
            assert dispatched == [expected_cmd]
            assert stopped == []
            assert tok.is_cancelled is False
        finally:
            cancellation.end_run(tok)

    # Explicit abort phrases (and polite variants) when idle MUST still abort
    for abort_utt in ("hey aarvi stop", "hey aarvi stop please", "hey aarvi please stop", "hey aarvi stop now"):
        loop = voice_service.VoiceLoop()
        stopped = []
        dispatched = []
        tok = cancellation.begin_run()
        try:
            monkeypatch.setattr(voice_service, "stop_speaking", lambda: stopped.append(True))
            monkeypatch.setattr(voice_service, "speak", lambda txt: None)
            monkeypatch.setattr(loop, "_has_speech", lambda a: True)
            monkeypatch.setattr(loop, "_stt_groq", lambda a: None)
            monkeypatch.setattr(
                loop,
                "_stt_local",
                lambda a, u=abort_utt: (
                    u,
                    {"no_speech": 0.05, "logprob": -0.1, "comp": 1.0, "speech_s": 0.8, "backend": "local/small"},
                ),
            )
            monkeypatch.setattr(loop, "_dispatch_agent", lambda cmd, buf, had_wake=True: dispatched.append(cmd))

            res = loop._process_utterance(_speech_like_audio(1.0))
            assert res == {"action": "stop"}
            assert tok.is_cancelled is True
            assert stopped == [True]
            assert dispatched == []
        finally:
            cancellation.end_run(tok)


def test_hot_swap_stream_recovery_retries_after_transient_failure(monkeypatch):
    loop = voice_service.VoiceLoop()
    barge_in_starts = []
    monkeypatch.setattr(loop, "_start_barge_in", lambda: barge_in_starts.append(True))
    monkeypatch.setattr(loop, "refresh_mic_if_changed", lambda sd, reinit=False: True)

    start_outcomes = [False, False, True]
    stop_calls = []

    class _FakeStream:
        def __init__(self):
            self.active = False

        def start(self):
            ok = start_outcomes.pop(0)
            self.active = ok
            return ok

        def stop(self):
            stop_calls.append(True)
            self.active = False

    stream = _FakeStream()
    use_stream = True
    last_check = 0.0

    # 1. Hot-swap hits transient stream.start() failure -> drops to False and starts barge-in fallback once
    loop._mic_dirty.set()
    use_stream, last_check = loop._recover_or_refresh_stream(None, stream, use_stream, 10.0, last_check)
    assert use_stream is False
    assert loop._using_stream is False
    assert len(barge_in_starts) == 1

    # 2. Periodic check while use_stream is False retries stream.start(), fails again, does NOT spawn 2nd barge-in
    use_stream, last_check = loop._recover_or_refresh_stream(None, stream, use_stream, 16.0, last_check)
    assert use_stream is False
    assert len(barge_in_starts) == 1

    # 3. Device change recovers stream.start() -> restores use_stream=True!
    loop._mic_dirty.set()
    use_stream, last_check = loop._recover_or_refresh_stream(None, stream, use_stream, 18.0, last_check)
    assert use_stream is True
    assert loop._using_stream is True
    assert len(barge_in_starts) == 1


def test_refresh_mic_if_changed_reinits_under_mic_lock_and_probes_once(monkeypatch):
    lock_states = []
    select_calls = []

    orig_select = voice_service._select_mic_candidate

    def spy_select(sd):
        select_calls.append(voice_service._mic_lock.locked())
        return orig_select(sd)

    monkeypatch.setattr(voice_service, "_select_mic_candidate", spy_select)

    class _LockedSD:
        def _terminate(self):
            lock_states.append(("terminate", voice_service._mic_lock.locked()))

        def _initialize(self):
            lock_states.append(("initialize", voice_service._mic_lock.locked()))

        def query_hostapis(self):
            return [{"name": "Windows WASAPI", "default_input_device": 0}]

        def query_devices(self, idx=None):
            devs = [
                {"name": "Headset (Noise Buds VS102)", "max_input_channels": 1, "hostapi": 0, "default_samplerate": 16000},
            ]
            return devs[idx] if idx is not None else devs

    loop = voice_service.VoiceLoop()
    assert loop.refresh_mic_if_changed(_LockedSD(), reinit=True) is True
    assert lock_states == [("terminate", True), ("initialize", True)]
    assert select_calls == [True]  # probed strictly once under _mic_lock

