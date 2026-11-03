# File Map — what was touched and why

Only files that were created or modified for Aarvi are listed. Everything else belongs
to the original JARVIS project.

## Modified

### `voice_service.py` (main voice engine)
The largest set of changes.

| Area | Change |
|------|--------|
| Capture | `_resolve_mic()` picks WASAPI "Microphone Array"; `_resample()` anti-aliased to 16 kHz; `_capture()` picks the strongest non-clipping channel after per-channel DC removal |
| Mic locking | `_mic_lock`; split blocking vs timeout acquire (fixed `NoneType` deadlock bug) |
| STT | faster-whisper `base`; Silero VAD; `condition_on_previous_text=False`; `initial_prompt` removed; `_stt()` now returns `(text, stats)` |
| Noise gating | `_snr_db()` + combined rejection gate (SNR, no_speech, logprob, compression, speech duration, text plausibility) |
| Endpointing | 0.5 s chunks, 4 s window, stop after 1.5 s silence |
| Wake word | fuzzy `_match_wake` (difflib ≥ 0.75), wake-word-repeat guard |
| Conversation | 180 s follow-up window, stop phrases |
| TTS | edge-tts Christopher + SAPI fallback, `_tts_lock`, barge-in via `stop_speaking()` |
| Safety | Ctrl+Shift+Q kill switch |
| Hallucination filter | `_is_real_speech()` + expanded `_HALLUCINATIONS` |
| Fixes | `_record_command` unpacks tuple from `_stt` |

### `agent_brain.py`
- `set_speak_hook` → multi-listener list per channel; added `clear_speak_hook`.
- `_speak` fans out to all listeners.
- Voice history limit `4` (other channels `12`) to stop stale answers leaking.

### `server.py`
- `_voice_events` ring buffer (50) + `_voice_lock` (fixes `NameError`).
- `_voice_hook` appends events.
- `GET /events/stream` SSE endpoint via `sse-starlette`.

### `hud_overlay.py`
- Labels for energy bar, **heard**, **asked**, **says**.
- Renders `hud` channel events.

### `dashboard.html`
- 🎙 Voice panel: `vHeard`, `vAsked`, `vSays`, `vBar`, `vEnergy`.
- `EventSource('/events/stream')` wiring.

### `config.py`
- No logic change required — already env-driven. Values come from `.env`.

### `.env`
- Aarvi identity, wake words, Ollama endpoint/model, Christopher voice.
- ADB/Telegram blanked.

### `runner.py`
- Boots uvicorn + HUD + voice; wires `set_speak_hook` for voice/scheduler/hud.

## Created

| File | Purpose |
|------|---------|
| `audio_prep.py` | `prep_speech()` — DC removal, background gate (hysteresis), normalise |
| `noise_reduction.py` | Spectral gate — **not used**, too aggressive (kept for reference) |
| `_mic_probe.py` | Mic energy diagnostic (per-device / per-channel peak & RMS) |
| `_voice_samples.py` | Voice sample helper |
| `_test_brain.py` | Brain smoke test |
| `_wake_bench.py` | Wake-word benchmark helper |
| `start_aarvi.vbs` | Silent autostart launcher (`pythonw.exe`) |
| `docs/` | This documentation folder |

## Temporary analysis scripts (outside the repo)

In `%TEMP%`, used only for the mic investigation:

`aarvi_compare.py`, `aarvi_analyze.py`, `aarvi_spectrum.py`, `aarvi_denoise.py`,
`aarvi_wiener.py`, `aarvi_profile.py`, `aarvi_flatness.py`, `aarvi_peaks.py`,
`aarvi_nr.py`, `aarvi_lang.py`, `aarvi_scipy.py`, `aarvi_inputs.py`, `aarvi_volcheck*.py`.

These are disposable; the findings are recorded in `MIC-INVESTIGATION.md`.

## Runtime / data

| Path | Purpose |
|------|---------|
| `data/jarvis.db` | SQLite memory (messages, activity, history) |
| `data/tts.mp3` | last TTS clip |
| `%TEMP%\aarvi_v*_err.txt` | stderr of each run (expect 0 lines) |
| `%TEMP%\aarvi_v*.txt` | stdout incl. `[voice-debug]` lines |
