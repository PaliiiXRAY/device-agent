# Changelog — Aarvi (JARVIS → Aarvi)

Chronological record of every change, why it was made, and what it fixed.
Format per entry: **What changed → Why → Files → Result**.

Legend for status:
- ✅ done & working
- ⚠️ done but limited by hardware
- ❌ tried and rejected (kept here so we don't repeat it)

---

## Phase 0 — Starting point (2026-09-09)

The base project was a **JARVIS**-style Windows "device agent":

- Cloud brain (`gpt-4o` via OpenAI).
- ADB phone control (`mobile_controller.py`).
- Telegram bot (`bot_service.py`).
- Lots of extra services (memory, scheduler, sandbox, DSA tutor, etc.).
- No usable always-on voice; heavy and cloud-dependent.

Goal: keep the useful parts, make it a **local, offline, always-listening voice
assistant** named **Aarvi**.

---

## Phase 1 — Rebrand + offline brain (2026-10-17)

### 1.1 Config switched to local Ollama
- `.env` created/edited:
  - `ASSISTANT_NAME=aarvi`
  - `WAKE_WORDS=aarvi,hey aarvi,ok aarvi,aarbi,hey aarbi`
  - `LLM_PROVIDER=openai`, `LLM_MODEL=llama3.2:3b`
  - `OPENAI_API_KEY=ollama`
  - `OPENAI_BASE_URL=http://localhost:11434/v1`
  - `TTS_VOICE=en-US-ChristopherNeural`
  - ADB + Telegram values blanked (skipped).
  - `SERVER_HOST=127.0.0.1`, `SERVER_PORT=8000`
- **Why:** fully offline brain, no cloud keys, no phone/Telegram complexity.
- `config.py` needed no logic change — it already reads everything from env; the
  assistant name and wake words derive from `ASSISTANT_NAME` / `WAKE_WORDS`.
- **Result:** ✅ Aarvi knows its name; wake words include fuzzy variants (`aarbi`) because
  Whisper often mangles "aarvi".

### 1.2 Silent autostart
- Added `start_aarvi.vbs`: launches `.venv\Scripts\pythonw.exe runner.py` with window
  hidden (`Run ..., 0, False`), sets `PYTHONUTF8=1`, `CurrentDirectory` set to project.
- Copied a shortcut into the Windows **Startup** folder.
- **Why:** wake word must work after login without opening a terminal.
- **Result:** ✅ Aarvi starts silently at login.

### 1.3 Skipped phone + Telegram
- `ADB_HOST`, `PHONE_PIN`, `TELEGRAM_BOT_TOKEN`, `TG_ALLOWED_USERS` left empty.
- **Why:** user only wanted the laptop assistant.

---

## Phase 2 — Voice loop basics (2026-10-18)

All in `voice_service.py` unless noted.

### 2.1 Text-to-speech
- Primary: **edge-tts** (`en-US-ChristopherNeural`) → MP3 → played with `pygame`
  (falls back to `playsound3`).
- Fallback: **`pyttsx3`** offline SAPI.
- `_tts_lock` serialises playback; `_stop_speaking` event allows barge-in.
- **Why:** natural voice online, still speaks offline if edge-tts fails.
- **Result:** ✅ Christopher voice works.

### 2.2 Barge-in (interrupt Aarvi while it talks)
- `stop_speaking()` sets `_stop_speaking`; the playback loop checks it and stops.
- A background watcher records mic chunks and calls `stop_speaking()` on loud input.
- **Result:** ✅ talking over Aarvi cuts it off.

### 2.3 Continuous conversation mode (no wake word every turn)
- `_CONVERSATION_TIMEOUT = 180` s: for 3 minutes after any command, follow-ups need no
  wake word. User asked to "interact like a friend, everything".
- Stop phrases end the session: `thanks`, `that's all`, `thats all`, `stop`, `bye`,
  `goodbye`, `done`.
- **Result:** ✅ chat continues until the user says stop.

### 2.4 Fuzzy wake-word matching
- `_match_wake()`: exact substring first, then `difflib.SequenceMatcher` ratio ≥ 0.75 on
  the last word (`aarvi`). Handles `avi`, `arvi`, `aarvie`.
- Guard: if the "command" left after stripping the wake word is just the wake word again
  (`"Aarvi. Aarvi."`), treat it as empty and ask **"Yes?"**.
- **Result:** ✅ wake word is forgiving.

### 2.5 Mic lock (PortAudio deadlock fix)
- `_mic_lock` serialises all mic access. PortAudio deadlocks if two threads open the mic
  at once (main loop + barge-in watcher).
- Bug found: `acquire(timeout=...)` returned `None` but code assumed it always worked →
  `NoneType` error. Fixed by splitting: `_capture(..., timeout=None)` uses a blocking
  acquire; the timeout version returns `None` cleanly.
- **Result:** ✅ no more frozen voice thread after one response.

### 2.6 Kill switch
- **Ctrl+Shift+Q** (pynput `GlobalHotKeys`) → sets `VOICE_ENABLED=False` and `os._exit(0)`.
- **Why:** emergency stop for an always-on mic/agent.

---

## Phase 3 — Overlay, dashboard, SSE (2026-10-18)

User wanted to **see exactly what Aarvi heard** in both the floating overlay and the
dashboard.

### 3.1 Floating HUD (`hud_overlay.py`)
- Tkinter always-on-top transparent widget with labels:
  - 🔊 energy bar + level
  - 🎤 **heard**
  - 🧠 **you asked**
  - 💬 **says**
- Listens on the `"hud"` speak channel.
- **Result:** ✅ live overlay.

### 3.2 Web dashboard (`dashboard.html`)
- Added a 🎙 **Voice panel** with `vHeard`, `vAsked`, `vSays`, `vBar` (energy), `vEnergy`.
- Uses `EventSource('/events/stream')` to receive server-sent events.
- **Result:** ✅ `http://localhost:8000` shows the same info.

### 3.3 Server-sent events (`server.py`)
- Added `_voice_events` ring buffer (max 50), `_voice_lock`, `_voice_hook`.
- `GET /events/stream` returns `EventSourceResponse` (sse-starlette), replaying buffered
  events then streaming new ones.
- Bug: `NameError: _voice_lock` because the lock was referenced before definition —
  fixed by defining it with the buffer.
- **Result:** ✅ live push to the dashboard.

### 3.4 Multi-listener speak hooks (`agent_brain.py`)
- `set_speak_hook(channel, fn)` now **appends** to a list per channel (was a single fn),
  so HUD + voice + dashboard can all subscribe. Added `clear_speak_hook`.
- `_speak` fans out to every listener.
- **Why:** previously each new subscriber replaced the previous one, so either the HUD or
  the voice lost events.
- **Result:** ✅ all UIs update simultaneously.

### 3.5 Voice history capped to 4 turns
- `agent_brain.py`: `hist_limit = 4 if channel == "voice" else 12`.
- **Why:** a stale DSA answer kept leaking into unrelated voice questions. Short history
  keeps voice turns grounded in the current conversation.
- **Result:** ✅ stale answers gone.

---

## Phase 4 — STT tuning (2026-10-18)

### 4.1 faster-whisper `base`
- `VoiceLoop(model_size="base")`, `compute_type="int8"`, CPU.
- `condition_on_previous_text=False` so a hallucination cannot carry into the next clip.
- **Why:** offline, fast enough on CPU.

### 4.2 Removed `initial_prompt`
- `initial_prompt` was being **parroted back verbatim** ("Okay Aarvi.") instead of
  transcribing the user. Removed it (`initial_prompt=None`).
- The fuzzy wake matcher handles name mangling instead.

### 4.3 Silero VAD enabled
- `vad_filter=True`, bundled ONNX model (offline via `onnxruntime`).
- Parameters: threshold 0.30–0.35, `min_silence_duration_ms=300`,
  `min_speech_duration_ms=100`, `speech_pad_ms=150`.
- **Why:** primary defence against Whisper inventing questions out of fan/TV noise.

### 4.4 Endpointing (transcribe after the sentence ends)
- 0.5 s chunks; rolling 4.0 s window.
- Accumulate speech until **1.5 s of trailing silence** (3 quiet chunks) or the window
  fills, then transcribe the **complete** phrase once.
- **Why:** the old code transcribed the instant energy crossed the gate (~0.5 s in), so
  "what can you do for me" got cut off. Now the whole phrase is captured.
- **Result:** ✅ no more truncated commands.

### 4.5 Anti-hallucination text filter
- `_is_real_speech()` rejects: empty, single non-wake word, repeated tokens
  ("I, I, I, I"), very low unique-word ratio, and a `_HALLUCINATIONS` denylist of common
  Whisper stock phrases ("what", "thank you", "thanks for watching", …).
- **Result:** ✅ most filler hallucinations dropped.

---

## Phase 5 — Audio capture fixes (2026-10-22)

This phase was driven by "it says nothing / it hears garbage".

### 5.1 Mic volume + speaker mute (root cause)
- Mic was at **43 %**; **speakers were muted**.
- Used **pycaw + comtypes** (installed) to set:
  - Microphone Array → **100 %**, unmuted.
  - Speakers (Realtek) → **45 %**, unmuted.
- **Why:** muted speakers meant Aarvi literally could not be heard; low mic gain starved
  Whisper.
- **Result:** ✅ sound restored.

### 5.2 MME → WASAPI + proper resampling
- Old path used **MME** (1991 API) which resampled 44.1/48 kHz → 16 kHz badly.
- New `_resolve_mic()` picks the **WASAPI "Microphone Array"** and captures at its
  **native 48 kHz** (2 ch).
- Added `_resample()` — 255-tap Hamming-windowed sinc, anti-aliased, to 16 kHz.
- **Why:** MME's resampler degraded the audio so much that Whisper produced
  fluent-but-wrong text.
- **Result:** ✅ cleaner audio path (but see Phase 7/8 — SNR still poor).

### 5.3 Mute mic while Aarvi speaks
- `_capture` chunks are skipped while `_tts_lock` is held; 0.6 s debounce after TTS.
- **Why:** prevents Aarvi hearing itself and looping.

---

## Phase 6 — Speech preprocessing (2026-10-22)

### 6.1 `audio_prep.py` — `prep_speech()`
- Numpy-only. Steps:
  1. Remove DC offset.
  2. Frame into 20 ms; compute RMS; estimate noise floor as the 20th percentile;
     gate background with **hysteresis** (open above `max(noise*2.5, 0.004)`, close at
     60 % of that) so words aren't chopped.
  3. Keep 120 ms padding around speech.
  4. Normalise the remaining speech to a 0.4 peak (95th percentile).
- Wired into `_stt` **before** Whisper/VAD.
- **Why:** gives Whisper mostly-speech audio at a healthy level instead of quiet speech
  buried in background.
- **Result:** ⚠️ helps level, but cannot create SNR that isn't there.

### 6.2 `noise_reduction.py` — spectral gate
- Created a spectral-gating denoiser.
- **Result:** ❌ **rejected / not used** — too aggressive, it removed the speech too and
  produced empty transcriptions. Kept in the repo for reference only.

---

## Phase 7 — "It can't hear me" bug hunt (2026-10-23)

### 7.1 Diagnostic tooling
- `_mic_probe.py`: records from candidate devices and prints per-channel peak/RMS.
- Compared MME `[1]`, DirectSound `[5]`, WASAPI `[9]`, WDM-KS `[13]/[14]/[18]/[19]`.

### 7.2 Dead-channel bug (major)
- **Channel 0 is dead** (peak ≈ `0.0013`) on every real endpoint; the live voice is on
  **channel 1** (peak ≈ `0.075`).
- The old channel picker only locked a channel once peaks exceeded `0.02` — but this mic
  is so quiet it never crossed that, so it **defaulted to the dead channel 0** forever.
- **Fix:** always pick the **strongest non-clipping channel** every capture (no loudness
  threshold), with per-channel **DC removal** first.
- **Why DC removal:** WDM-KS device `[18]` exposes channel 1 as a **constant 0.533 DC
  offset** (not audio); it was winning the "loudest" pick and producing silence.
- **Result:** ✅ correct channel is always used.

### 7.3 Adaptive energy gate
- Old fixed gate (`0.0012`) fired on noise forever.
- New: track a rolling **noise floor** (fast down, very slow up):
  - `noise_floor = 0.85*nf + 0.15*energy` when below,
  - `noise_floor = 0.9995*nf + 0.0005*energy` when above,
  - `threshold = max(0.0035, noise_floor * 1.6)`.
- **Why:** the noise floor on this laptop is high and moves; a fixed number can't work.
- **Result:** ✅ gate tracks the room.

---

## Phase 8 — The real diagnosis: 7 dB SNR (2026-10-23)

### 8.1 Measured the actual audio
Recorded the user speaking a known phrase, saved WAVs, analysed offline.

| Metric | Value |
|--------|-------|
| Speech peak | ~`0.05–0.075` (≈ −22 dBFS) |
| Noise floor | ~`0.0056` (≈ −45 dBFS) |
| **SNR** | **≈ 6–7 dB** |
| Speech energy band | 430–560 Hz (formants) |
| Noise band | **90–230 Hz rumble** (fan / desk vibration) |

### 8.2 Everything tried on the saved audio
| Attempt | Result |
|--------|--------|
| Whisper `base`, `base.en`, `small` | `"What's that?"`, `"It's better."` |
| Language auto-detect | `en` 0.50 / `ru` 0.13 → **no confident language** |
| `noisereduce` (stationary + non-stationary) | `"Good."`, long hallucination |
| Spectral subtraction | empty / `"One, two, three, four"` |
| Wiener filter | empty |
| Butterworth high-pass 150/200/250/300 Hz (scipy) | `"What's that?"` |
| Band-pass 200–3800 / 300–3800 Hz | `"I'll be right back."` / `"Yes sir?"` |

**Conclusion:** at ~7 dB SNR the speech is physically buried; **no filter can recover
it**. This is a microphone/acoustic problem, not a code problem.

### 8.3 What *is* fixable
- **Distance** is the dominant factor. Speaking at ~15–20 cm instead of ~50–70 cm
  raises speech ~10 dB → SNR ≈ 17 dB, which Whisper handles.
- **Bluetooth earbuds** (`Noise Buds VS102 NEO` / `N1` are paired) place the mic at the
  mouth → ~25 dB SNR → works immediately.
- The only built-in mic is the Intel Smart Sound **DMIC array**; it exposes **no
  Microphone Boost** and system effects are already disabled
  (`PKEY_AudioEndpoint_Disable_SysFx = 1`).

---

## Phase 9 — Hallucination suppression (2026-10-23) — current

User chose: **keep the laptop mic, but stop inventing sentences.** So instead of trying
to fix the unfixable audio, Aarvi now **refuses** low-quality audio.

### 9.1 `_stt()` returns text + confidence stats
`faster_whisper` segments are materialised and reduced to:
- `no_speech` = max `no_speech_prob`
- `logprob` = min `avg_logprob`
- `comp` = max `compression_ratio`
- `speech_s` = total VAD speech duration

Whisper's own gates are relaxed (`no_speech_threshold=0.90`,
`compression_ratio_threshold=2.40`, `log_prob_threshold=-2.0`) because we make **one**
combined decision ourselves and want to log *why* a clip was rejected.

### 9.2 `_snr_db()` — real SNR estimate
Per-20 ms-frame RMS, `20*log10(p90 / p15)`.
- Noise-only ≈ 1–4 dB.
- Real utterance ≈ 7–25 dB.

### 9.3 Combined rejection gate (in the run loop)
Reject if **any** of:

| Check | Threshold | Catches |
|-------|-----------|---------|
| SNR | `< 5.5 dB` | room rumble / silence |
| `no_speech_prob` | `> 0.55` | no actual speech |
| `avg_logprob` | `< −1.05` | Whisper low confidence |
| `compression_ratio` | `> 2.40` | repetitive junk |
| VAD speech duration | `< 0.35 s` | clicks/transients |
| text plausibility | `_is_real_speech` | stock hallucinations |

- Noise-only clips are dropped **silently** (no HUD spam).
- If something *speech-like* but unclear happened, the HUD shows
  `🔇 didn't catch that (noisy)` instead of invented words.
- Expanded `_HALLUCINATIONS` with phrases observed on this mic (`"what's that"`,
  `"i'll be right back"`, `"yes sir"`, …).

### 9.4 Live proof (log, nobody speaking)
```
transcribe 4.0s snr=4.4dB → REJECTED (low-SNR 4.4dB): 'You'
transcribe 4.0s snr=4.3dB → REJECTED (low-SNR 4.3dB): ''
transcribe 4.0s snr=5.3dB → REJECTED (no-speech 1.00): ''
```
Before Phase 9 those same clips appeared in the HUD as full fake sentences.

### 9.5 Fixed call sites
- `_stt` now returns a tuple; `_record_command` updated to `self._stt(audio)[0]`.
- Type hint updated to `-> tuple`.

**Result:** ⚠️ no more fake sentences; real recognition still limited by the 7 dB mic.

---

## Phase 10 — Documentation (2026-10-23)

- Created this `docs/` folder: this changelog plus architecture, mic investigation,
  file map, and status.
- **Rule going forward:** append new work to `CHANGELOG.md` as **Phase N+1** so there is
  always a complete, ordered idea of what was changed and why.
