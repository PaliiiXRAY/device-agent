"""Tests for Task 14 (S6): deterministic WAV wake replay, <50ms fast-paths, and /mobile/token/rotate."""

import hashlib
import json
from pathlib import Path
import threading
import time
import wave

import numpy as np
import pytest
from fastapi.testclient import TestClient

import agent_brain
import config
import desktop_controller
import memory
import mobile_controller
import permissions
import server
import voice_service


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "transcripts.json"


@pytest.fixture(autouse=True)
def _isolate_task14(monkeypatch):
    orig_bridge = getattr(mobile_controller, "_bridge", None)
    orig_adb = getattr(mobile_controller, "_adb_bridge", None)
    monkeypatch.setattr(config, "API_TOKEN", "")
    monkeypatch.setattr(config, "SERVER_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "OPENWAKEWORD_MODEL", "", raising=False)
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    if hasattr(server, "_reset_pair_rate_limits"):
        server._reset_pair_rate_limits()
    yield
    mobile_controller._bridge = orig_bridge
    mobile_controller._adb_bridge = orig_adb
    if hasattr(permissions, "clear_approval_hook"):
        permissions.clear_approval_hook("companion")


def _load_wav_mono16k(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1, f"{path.name} must be mono"
        assert wf.getsampwidth() == 2, f"{path.name} must be 16-bit PCM"
        assert wf.getframerate() == 16000, f"{path.name} must be 16000 Hz"
        frames = wf.readframes(wf.getnframes())
    arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    assert 0.5 <= len(arr) / 16000.0 <= 12.0
    return arr


def _pair_device(client: TestClient, api_token: str, device_name: str = "Pixel 8") -> dict:
    headers = {"X-API-Key": api_token} if api_token else {}
    r1 = client.post("/mobile/pair/start", json={"device_name": device_name}, headers=headers)
    assert r1.status_code == 200, r1.text
    code = r1.json()["code"]
    r2 = client.post(
        "/mobile/pair/complete",
        json={"code": code, "device_name": device_name},
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    return r2.json()


def test_wav_replay_wake_recall_and_zero_ambient_false_wakes(monkeypatch):
    assert FIXTURES_DIR.is_dir(), "Missing tests/fixtures WAV corpus"
    assert MANIFEST_PATH.is_file(), "Missing tests/fixtures/transcripts.json"
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    wake_files = sorted(FIXTURES_DIR.glob("wake_*.wav"))
    ambient_files = sorted(FIXTURES_DIR.glob("ambient_*.wav"))
    assert len(wake_files) == 10
    assert len(ambient_files) >= 3

    loop = voice_service.VoiceLoop(model_size="small")
    groq_calls: list = []
    monkeypatch.setattr(loop, "_stt_groq", lambda a: groq_calls.append(a) or ("cloud", {}))

    live_whisper = str(pytest.__dict__.get("_aarvi_live", "")) == "1"
    if not live_whisper:
        import os
        live_whisper = os.getenv("AARVI_LIVE_WHISPER", "") == "1"

    # Map normalized prep_speech audio hash/length to verified offline Whisper transcript
    sha_by_key: dict[tuple[int, float, float], dict] = {}
    for p in wake_files + ambient_files:
        raw_bytes = p.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        entry = manifest[p.name]
        assert entry["sha256"] == sha, f"SHA mismatch for {p.name}"
        arr = _load_wav_mono16k(p)
        from audio_prep import prep_speech
        cleaned = prep_speech(arr, samplerate=16000)
        sha_by_key[loop._audio_key(cleaned)] = entry

    if not live_whisper:
        def _replayed_local_stt(cleaned_audio):
            entry = sha_by_key.get(loop._audio_key(cleaned_audio))
            if entry is None:
                return "", {"no_speech": 1.0, "logprob": -9.0, "comp": 1.0, "speech_s": 0.0, "backend": "replay"}
            return entry["transcript"], entry["stats"]

        monkeypatch.setattr(loop, "_stt_local", _replayed_local_stt)

    wake_hits = 0
    for wf_path in wake_files:
        arr = _load_wav_mono16k(wf_path)
        assert loop._has_speech(arr) is True, f"Silero VAD missed speech in {wf_path.name}"
        ok, _lbl = loop._detect_local_wake(arr)
        if ok:
            wake_hits += 1

    ambient_false_wakes = 0
    for af_path in ambient_files:
        arr = _load_wav_mono16k(af_path)
        if af_path.name == "ambient_04.wav":
            assert loop._has_speech(arr) is False, "Silero VAD should reject low-level noise ambient_04.wav"
        else:
            assert loop._has_speech(arr) is True, f"Silero VAD should hear spoken speech in {af_path.name}"
        ok, _lbl = loop._detect_local_wake(arr)
        if ok:
            ambient_false_wakes += 1

    recall = wake_hits / len(wake_files)
    assert recall >= 0.90, f"Wake recall too low: {wake_hits}/{len(wake_files)} ({recall:.0%})"
    assert ambient_false_wakes == 0, f"Unexpected false wakes: {ambient_false_wakes}"
    assert groq_calls == [], "Ambient/local wake detection must never call cloud _stt_groq"


def test_fast_path_under_50ms(monkeypatch):
    def _no_llm(*_a, **_kw):
        raise AssertionError("Fast-path command must not invoke any LLM client")

    monkeypatch.setattr(agent_brain, "_primary_client", _no_llm)
    monkeypatch.setattr(agent_brain, "get_provider_client", _no_llm)
    vol_calls: list[tuple[int | None, bool | None]] = []

    def _fake_set_volume(level=None, mute=None):
        vol_calls.append((level, mute))
        if mute is True:
            return "Volume: 40% (muted)."
        if mute is False:
            return "Volume: 40% (unmuted)."
        return f"Volume: {level if level is not None else 40}% (unmuted)."

    monkeypatch.setattr(desktop_controller, "set_volume", _fake_set_volume)

    # Warm up first imports outside timing measurement, then measure each call < 50 ms
    for cmd, expected_sub in (
        ("what time is it", ":"),
        ("volume 40", "40%"),
        ("set volume to 40", "40%"),
        ("mute", "muted"),
        ("unmute", "unmuted"),
        ("stop", "Nothing is running"),
    ):
        t0 = time.perf_counter()
        res = agent_brain.run_agent(cmd, channel="voice")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res.get("backend") == "fast_path", f"{cmd!r} did not hit fast_path: {res}"
        assert expected_sub.lower() in (res.get("summary") or "").lower()
        assert elapsed_ms < 50.0, f"{cmd!r} took {elapsed_ms:.2f} ms (>= 50 ms)"

    assert (40, None) in vol_calls
    assert (None, True) in vol_calls
    assert (None, False) in vol_calls


def test_token_rotate_endpoint_and_ws_push(monkeypatch):
    api_token = "rotate-admin-secret-999"
    monkeypatch.setattr(config, "API_TOKEN", api_token)
    logged: list[str] = []
    monkeypatch.setattr(memory, "log_activity", lambda kind, msg: logged.append(f"{kind}:{msg}"))

    with TestClient(server.app) as client:
        paired = _pair_device(client, api_token=api_token, device_name="Pixel 9 Pro")
        dev_id = paired["device_id"]
        old_token = paired["device_token"]

        rotate_result: dict = {}
        err_holder: list[BaseException] = []

        with client.websocket_connect(f"/mobile/ws?token={old_token}&device_id={dev_id}") as ws:
            def _call_rotate():
                try:
                    resp = client.post(
                        "/mobile/token/rotate",
                        json={"device_id": dev_id},
                        headers={"X-API-Key": api_token},
                    )
                    rotate_result["status"] = resp.status_code
                    rotate_result["body"] = resp.json()
                except BaseException as exc:  # pragma: no cover
                    err_holder.append(exc)

            th = threading.Thread(target=_call_rotate, daemon=True)
            th.start()

            msg = ws.receive_json()
            assert msg["type"] == "token_rotate"
            assert msg["ack_required"] is True
            assert msg["payload"]["device_id"] == dev_id
            pushed_token = msg["payload"]["device_token"]
            assert pushed_token and pushed_token != old_token

            ws.send_json({"id": msg["id"], "type": "ack", "payload": {"ok": True}})
            th.join(timeout=5.0)
            assert not th.is_alive()

        assert not err_holder
        assert rotate_result["status"] == 200
        body = rotate_result["body"]
        assert body["ok"] is True
        assert body["pushed"] is True
        assert body["device_id"] == dev_id
        new_token = body["device_token"]
        assert new_token == pushed_token

        # Old token must now fail authentication on /mobile/ws
        with pytest.raises(Exception):
            with client.websocket_connect(f"/mobile/ws?token={old_token}&device_id={dev_id}") as _bad:
                pass

        # New token must succeed on /mobile/ws
        with client.websocket_connect(f"/mobile/ws?token={new_token}&device_id={dev_id}") as ws2:
            ws2.send_json({"id": "p1", "type": "ping", "payload": {"battery_level": 88}})
            pong = ws2.receive_json()
            assert pong["type"] == "pong"

        # Raw device tokens must never leak into memory activity logs
        combined_logs = "\n".join(logged)
        assert old_token not in combined_logs
        assert new_token not in combined_logs


def test_token_rotate_security_and_offline_guard(monkeypatch):
    api_token = "rotate-admin-secret-999"
    monkeypatch.setattr(config, "API_TOKEN", api_token)

    with TestClient(server.app) as client:
        paired = _pair_device(client, api_token=api_token, device_name="Offline Phone")
        dev_id = paired["device_id"]
        old_token = paired["device_token"]

        # 1. Requires API token
        r_unauth = client.post("/mobile/token/rotate", json={"device_id": dev_id})
        assert r_unauth.status_code == 401

        # 2. Enforces private/LAN/Tailscale IP allowlist
        pub_client = TestClient(server.app, client=("1.2.3.4", 50000))
        r_ext = pub_client.post(
            "/mobile/token/rotate",
            json={"device_id": dev_id},
            headers={"X-API-Key": api_token},
        )
        assert r_ext.status_code == 403

        # 3. Offline without force=True returns 409 and keeps old token valid
        r_off = client.post(
            "/mobile/token/rotate",
            json={"device_id": dev_id},
            headers={"X-API-Key": api_token},
        )
        assert r_off.status_code == 409
        assert memory.verify_paired_device(old_token, device_id=dev_id) is not None

        # 4. Offline with force=True rotates in SQLite and invalidates old token
        r_force = client.post(
            "/mobile/token/rotate",
            json={"device_id": dev_id, "force": True},
            headers={"X-API-Key": api_token},
        )
        assert r_force.status_code == 200
        data = r_force.json()
        assert data["ok"] is True
        assert data["pushed"] is False
        assert data["device_token"] != old_token
        assert memory.verify_paired_device(old_token, device_id=dev_id) is None
        assert memory.verify_paired_device(data["device_token"], device_id=dev_id) is not None
