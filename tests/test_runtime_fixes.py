"""Regression tests for stabilized runtime components (DB concurrency, SSE,
tool scoping, agent brain, scheduler, macros, Playwright thread affinity)."""

import asyncio
import json
import threading
from datetime import datetime

import agent_brain
import benchmark
import dsa
import macros
import memory
import scheduler_service
import server
import tools_schema
from skills import browser


def test_sqlite_concurrent_reads_and_writes():
    """Verify multi-threaded reads + writes hit thread-local WAL connections
    with zero InterfaceError / OperationalError."""
    mode = memory._db().execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"

    errors = []

    def worker(idx: int):
        try:
            for i in range(15):
                memory.add_task(f"concurrent-{idx}-{i}")
                memory.log_activity("concurrent_test", f"worker {idx} step {i}")
                _ = memory.list_tasks("open")
                _ = memory.recent_activity(10)
                _ = memory.list_goals("active")
                _ = dsa.skill_profile()
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrency errors: {errors}"


def test_sse_stream_continues_past_50_events():
    """Verify SSE stream keeps delivering events after the 50-item ring buffer wraps."""
    with server._voice_lock:
        server._voice_events.clear()
        server._voice_seq = 0

    for i in range(65):
        server._voice_hook(json.dumps({"seq_marker": i}))

    with server._voice_lock:
        assert len(server._voice_events) == 50
        assert server._voice_seq == 65
        seqs = [ev["seq"] for ev in server._voice_events]
        assert seqs[0] == 16 and seqs[-1] == 65

    async def read_batch():
        resp = await server.events_stream()
        gen = resp.body_iterator
        items = []
        # Consume the first 50 replayed events, then push 2 more and read them
        for _ in range(50):
            items.append(await asyncio.wait_for(gen.__anext__(), timeout=2.0))
        server._voice_hook(json.dumps({"seq_marker": 65}))
        server._voice_hook(json.dumps({"seq_marker": 66}))
        items.append(await asyncio.wait_for(gen.__anext__(), timeout=2.0))
        items.append(await asyncio.wait_for(gen.__anext__(), timeout=2.0))
        await gen.aclose()
        return items

    delivered = asyncio.run(read_batch())
    markers = [json.loads(x["data"])["seq_marker"] for x in delivered]
    assert markers[0] == 15
    assert markers[-2:] == [65, 66]


def test_tool_scoping_keeps_dsa_and_mobile_on_demand():
    tools_schema.load_all_skills()
    count_before = len(tools_schema.TOOLS)
    tools_schema.load_all_skills()
    assert len(tools_schema.TOOLS) == count_before  # no duplicates

    casual = tools_schema.select_tools_for_command("open notepad")
    assert len(casual) <= 12
    casual_names = {t["function"]["name"] for t in casual}
    assert "desktop_open_app" in casual_names
    assert "dsa_session" not in casual_names
    assert "mobile_wake_and_unlock" not in casual_names

    dsa_tools = tools_schema.select_tools_for_command("start my DSA session")
    dsa_names = {t["function"]["name"] for t in dsa_tools}
    assert "dsa_session" in dsa_names

    mob_tools = tools_schema.select_tools_for_command("unlock my phone and check notifications")
    mob_names = {t["function"]["name"] for t in mob_tools}
    assert "mobile_wake_and_unlock" in mob_names
    assert "mobile_read_notifications" in mob_names

    # required fields are preserved from skill definitions
    full = {t["function"]["name"]: t for t in tools_schema.to_openai_schema()}
    assert full["browser_open"]["function"]["parameters"]["required"] == ["url"]


def test_chat_empty_tools_and_rescue_pseudo_tool_call():
    captured_kwargs = []

    class _FakeMsg:
        def __init__(self, content="", tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls

    class _FakeResp:
        def __init__(self, msg):
            self.choices = [type("C", (), {"message": msg})()]
            self.usage = None

    class _FakeClient:
        base_url = "http://localhost:11434/v1"

        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    captured_kwargs.append(kwargs)
                    return _FakeResp(_FakeMsg("plain answer"))

    msg, backend, _ = agent_brain._chat(
        _FakeClient(), "llama3.2:3b", [{"role": "user", "content": "hi"}], tools=[]
    )
    assert msg.content == "plain answer"
    assert "tools" not in captured_kwargs[0]

    tools_schema.load_all_skills()
    rescued = agent_brain._rescue_pseudo_tool_call(
        '```json\n{"name": "memory_list_tasks", "parameters": {"status": "open"}}\n```'
    )
    assert rescued == ("memory_list_tasks", {"status": "open"})
    assert agent_brain._rescue_pseudo_tool_call('{"name": "nonexistent_tool"}') is None


def test_scheduler_morning_window_and_persistence(monkeypatch):
    class _FakeDT(datetime):
        fake_hour = 22

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, cls.fake_hour, 15, 0)

    monkeypatch.setattr(scheduler_service, "datetime", _FakeDT)
    memory.set_pref("last_briefing_date", "")

    delivered = []
    monkeypatch.setattr(scheduler_service, "_deliver", lambda text, auto: delivered.append(text))

    sched = scheduler_service.Scheduler(briefing_hour=8, briefing_enabled=True)
    sched._maybe_briefing()
    assert delivered == []  # must not fire morning briefing at 22:15

    _FakeDT.fake_hour = 9
    sched._maybe_briefing()
    assert len(delivered) == 1

    # New scheduler instance on the same day must not re-fire
    sched2 = scheduler_service.Scheduler(briefing_hour=8, briefing_enabled=True)
    sched2._maybe_briefing()
    assert len(delivered) == 1


def test_macro_chronological_order(tmp_path, monkeypatch):
    monkeypatch.setattr(macros, "MACRO_DIR", str(tmp_path))
    macros.record_last_run([
        {"tool": "memory_add_task", "args": {"title": "step1"}},
        {"tool": "memory_list_tasks", "args": {"status": "open"}},
    ])
    msg = macros.save_from_last_run("order_check")
    assert "2 deterministic steps" in msg
    saved = json.loads((tmp_path / "order_check.json").read_text())
    assert [s["tool"] for s in saved["steps"]] == [
        "memory_add_task",
        "memory_list_tasks",
    ]


def test_playwright_runs_on_single_worker_thread():
    tids = []

    def grab():
        tids.append(threading.get_ident())

    threads = [
        threading.Thread(target=lambda: browser._run_on_pw_thread(grab))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(tids) == 4 and len(set(tids)) == 1


def test_benchmark_cleanup_preserves_user_activity():
    memory.log_activity("user_keep", "important user history")
    memory.log_activity("tool", "[benchmark] memory_add_task bench task 1")
    benchmark.cleanup()
    kinds = [a["kind"] for a in memory.recent_activity(20)]
    assert "user_keep" in kinds


def test_mobile_unconfigured_skips_adb_subprocess(monkeypatch):
    import mobile_controller
    called = []
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "")
    monkeypatch.setattr(mobile_controller.subprocess, "run", lambda *a, **kw: called.append(a))
    st = mobile_controller.get_state()
    assert st == {"device": None, "connected": False, "configured": False}
    assert called == []


def test_fast_path_and_voice_approvals():
    aid = memory.add_approval("desktop_run_command", {"cmd": "echo hi"}, "high", "voice")
    res = agent_brain.run_agent("approve", channel="voice")
    assert res["backend"] == "fast_path"
    assert f"#{aid}" in res["summary"]
    assert memory.get_approval(aid)["status"] == "approved"

    t_res = agent_brain.run_agent("what time is it", channel="api")
    assert t_res["backend"] == "fast_path"
    assert "It is " in t_res["summary"]
    assert agent_brain._strip_think("<think>hidden</think>Visible reply") == "Visible reply"


def test_desktop_volume_and_uia_tools_registered():
    import desktop_controller
    tools_schema.load_all_skills()
    names = {t["name"] for t in tools_schema.TOOLS}
    assert {"desktop_list_ui", "desktop_click_by_name", "desktop_volume"} <= names
    vol = desktop_controller.set_volume()
    assert "Volume:" in vol


def test_silero_vad_rejects_silence():
    import numpy as np
    import voice_service
    assert voice_service.VoiceLoop._has_speech(np.zeros(16000, dtype=np.float32)) is False


def test_server_endpoints_and_vault(tmp_path, monkeypatch):
    import vault
    monkeypatch.setattr(vault, "_VAULT_FILE", str(tmp_path / "vault.json"))
    vault.set("demo_key", "secret_val_123")
    assert vault.get("demo_key") == "secret_val_123"

    h = server.health()
    assert h["status"] == "ok"
    assert str(h["sqlite_journal_mode"]).lower() == "wal"
    assert h["tools_registered"] >= 90
    assert isinstance(server.list_goals(), list)
    assert "macros" in server.list_macros()

    from fastapi.testclient import TestClient
    client = TestClient(server.app)
    r = client.get("/logs?lines=10")
    assert r.status_code == 200
    assert "lines" in r.json()


def test_event_bus_ast_sandbox():
    import event_bus
    ctx = {"phone_battery": 15, "adb_connected": True, "cpu_pct": 40, "hour": 10}
    assert event_bus._safe_eval("phone_battery is not None and phone_battery < 20", ctx) is True
    assert event_bus._safe_eval("hour >= 12 or cpu_pct > 90", ctx) is False
    # Sandbox escapes must all evaluate to False
    assert event_bus._safe_eval("().__class__.__base__", ctx) is False
    assert event_bus._safe_eval("open('secret.txt')", ctx) is False
    assert event_bus._safe_eval("[1 for _ in [1]]", ctx) is False


def test_brain_unknown_tool_self_correction(monkeypatch):
    class _FakeMsg:
        def __init__(self, content="", tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls

    calls = {"n": 0}

    def fake_chat(client, model, messages, tools=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeMsg('{"name": "desktop_list_app_commands", "parameters": {}}'), "mock", {
                "prompt_tokens": 10, "completion_tokens": 10
            }
        return _FakeMsg("I can open apps, check stats, and manage tasks."), "mock", {
            "prompt_tokens": 10, "completion_tokens": 10
        }

    monkeypatch.setattr(agent_brain, "_chat", fake_chat)
    res = agent_brain.run_agent("what can you do?", channel="test_corr")
    assert calls["n"] == 2
    assert "desktop_list_app_commands" not in res["summary"]
    assert "open apps" in res["summary"]


def test_voice_mic_priority_and_speech_cleaning(monkeypatch):
    import voice_service
    cleaned = voice_service._clean_for_speech("<think>plan</think>**Done!** Check `status` [link](https://x.com).")
    assert cleaned == "Done! Check status link."

    class _FakeSD:
        def query_hostapis(self):
            return [{"name": "Windows WASAPI", "default_input_device": 0}]

        def query_devices(self, idx=None):
            devs = [
                {"name": "Microphone Array (Intel DMIC)", "max_input_channels": 2,
                 "hostapi": 0, "default_samplerate": 48000},
                {"name": "Headset (Noise Buds VS102)", "max_input_channels": 1,
                 "hostapi": 0, "default_samplerate": 16000},
            ]
            return devs[idx] if idx is not None else devs

    monkeypatch.setitem(voice_service._mic_cfg, "device", "__unset__")
    voice_service._resolve_mic(_FakeSD())
    assert voice_service._mic_cfg["device"] == 1
    monkeypatch.setitem(voice_service._mic_cfg, "device", "__unset__")


def test_windows_layout_handles_no_active_window(monkeypatch):
    from skills import windows
    class _FakeGW:
        def getActiveWindow(self):
            return None
        def getWindowsWithTitle(self, _):
            return []
    monkeypatch.setattr(windows, "_gw", lambda: _FakeGW())
    out = windows._layout("coding")
    assert "Applied 'coding' layout" in out


def test_audio_prep_strips_low_freq_rumble():
    import numpy as np
    import audio_prep

    sr = 16000
    t = np.arange(sr, dtype=np.float32) / sr
    rumble = 0.05 * np.sin(2 * np.pi * 60 * t)  # 60 Hz laptop fan/desk rumble
    filtered = audio_prep._highpass_fft(rumble, samplerate=sr, cutoff_hz=150.0)
    assert float(np.sqrt(np.mean(filtered ** 2))) < float(np.sqrt(np.mean(rumble ** 2))) * 0.15

    speech = 0.05 * np.sin(2 * np.pi * 500 * t)  # 500 Hz speech formant preserved
    kept = audio_prep._highpass_fft(speech, samplerate=sr, cutoff_hz=150.0)
    assert float(np.sqrt(np.mean(kept ** 2))) > float(np.sqrt(np.mean(speech ** 2))) * 0.85


def test_transcript_structuralizer_and_backend_labels(monkeypatch):
    import config
    import voice_service

    repaired = voice_service._structuralize_transcript(
        "Um, hey aarvie check grog inside my vice-agent", use_llm=False
    )
    assert repaired.lower().startswith(f"hey {config.ASSISTANT_NAME}")
    assert "Groq" in repaired
    assert "device agent" in repaired

    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    monkeypatch.setattr(config, "STT_PROVIDER", "auto")
    assert voice_service.active_stt_label().startswith("faster-whisper/")

    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_test_123")
    monkeypatch.setattr(config, "LLM_PROVIDER", "groq")
    assert voice_service.active_stt_label().startswith("groq/")
    assert agent_brain.active_backend_label().startswith("groq/")


def test_speaker_id_enrollment_and_chatter_filter(tmp_path, monkeypatch):
    import numpy as np
    import speaker_id
    import voice_service
    import desktop_controller

    monkeypatch.setattr(speaker_id, "VOICEPRINT_PATH", str(tmp_path / "voiceprint.json"))
    assert speaker_id.is_enrolled() is False
    sr = 16000
    t = np.arange(sr, dtype=np.float32) / sr
    # Synthetic voiced signal (rich harmonics at 130 Hz) vs contrasting voice (260 Hz)
    my_voice = (0.3 * np.sin(2 * np.pi * 130 * t)
                + 0.15 * np.sin(2 * np.pi * 260 * t)
                + 0.08 * np.sin(2 * np.pi * 390 * t)
                + 0.04 * np.sin(2 * np.pi * 650 * t)).astype(np.float32)
    other_voice = (0.3 * np.sin(2 * np.pi * 280 * t)
                   + 0.15 * np.sin(2 * np.pi * 840 * t)
                   + 0.08 * np.sin(2 * np.pi * 1400 * t)).astype(np.float32)

    enr = speaker_id.enroll_samples([my_voice], sr=sr)
    assert enr["ok"] is True and speaker_id.is_enrolled() is True
    assert speaker_id.verify(my_voice, sr=sr)["match"] is True
    assert speaker_id.verify(other_voice, sr=sr)["match"] is False

    # Chatter filter stops background side remarks in follow-up mode
    assert voice_service.VoiceLoop._is_ambient_chatter("anyway so there are few things") is True
    assert voice_service.VoiceLoop._is_ambient_chatter("like") is True
    assert voice_service.VoiceLoop._is_ambient_chatter("open spotify and play music") is False

    # Phonetic wake repair handles "Aarvie start..." -> "hey aarvi start..." (and ignores "Are we")
    assert voice_service._structuralize_transcript("Aarvie start a wake up?", use_llm=False).lower().startswith("hey aarvi")
    assert voice_service._structuralize_transcript("Are we going out today?", use_llm=False) == "Are we going out today?"

    # Universal Windows app discovery handles missing apps cleanly without crashing
    monkeypatch.setattr(desktop_controller, "_list_windows_apps", lambda: [
        {"Name": "Spotify", "AppID": "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"}
    ])
    hit, _ = desktop_controller._find_start_app("spotify")
    assert hit and hit["Name"] == "Spotify"


def test_url_normalization_wake_matching_and_ring_trim():
    from skills import web
    import voice_service
    import numpy as np

    # Bare domains auto-prefix https:// while unsafe schemes still raise
    assert web._validate_http_url("youtube.com") == "https://youtube.com"
    assert web._validate_http_url("github.com/PaliiiXRAY") == "https://github.com/PaliiiXRAY"

    # Wake-word ping doesn't schedule a daily alarm
    assert "awake and listening" in (agent_brain._fast_path("wake up") or "").lower()
    assert agent_brain._fast_path("remind me to wake up at 7 am") is None

    # Exact & fuzzy wake-word extraction
    hit_exact = voice_service.VoiceLoop._match_wake("hey aarvi, open youtube.com")
    assert hit_exact and hit_exact["cmd_from_text"]("hey aarvi, open youtube.com") == "open youtube.com"
    hit_fuzzy = voice_service.VoiceLoop._match_wake("hey aarvie open spotify")
    assert hit_fuzzy and hit_fuzzy["cmd_from_text"]("hey aarvie open spotify") == "open spotify"

    # Ring buffer trim keeps only the newest chunks so STT latency doesn't snowball
    rs = voice_service._RingAudioStream(sd=None, np=np, samplerate=16000, chunk_s=0.5)
    for i in range(8):
        rs.q.put(np.full(10, float(i), dtype=np.float32))
    rs.trim(max_items=2)
    assert rs.q.qsize() == 2
    assert float(rs.q.get()[0]) == 6.0 and float(rs.q.get()[0]) == 7.0


