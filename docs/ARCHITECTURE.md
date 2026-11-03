# Architecture — how Aarvi works

## Process layout

Everything runs in **one process** launched by `runner.py` (via `start_aarvi.vbs`
for silent autostart):

```
runner.py
├── uvicorn  →  server.py:app          (FastAPI dashboard + SSE + REST)
├── hud_overlay.py                     (Tkinter always-on-top widget)
├── voice_service.VoiceLoop            (mic → STT → agent → TTS)
├── agent_brain                        (LLM planner + tools)
└── hooks:  agent_brain.set_speak_hook("voice", speak)
            agent_brain.set_speak_hook("scheduler", speak)
            agent_brain.set_speak_hook("hud", ...)      (from server/HUD)
```

## Voice data flow

```
 ┌──────────────┐
 │ Microphone   │  Intel Smart Sound DMIC array (WASAPI, 48 kHz, 2 ch)
 └──────┬───────┘
        │ _capture()          – lock, DC-remove per channel, pick loudest
        │                     – non-clipping channel, anti-aliased resample → 16 kHz
        ▼
 ┌──────────────┐
 │ 0.5 s chunks │  energy per chunk
 └──────┬───────┘
        │ adaptive gate: energy >= max(0.0035, noise_floor*1.6)
        ▼
 ┌──────────────────────────┐
 │ endpointing              │  accumulate until 1.5 s trailing silence
 │ (4 s rolling window)     │  (or window full) → complete phrase
 └──────┬───────────────────┘
        ▼
 ┌──────────────────────────┐
 │ audio_prep.prep_speech   │  DC removal → background gate (hysteresis)
 │                          │  → normalise to 0.4 peak
 └──────┬───────────────────┘
        ▼
 ┌──────────────────────────┐
 │ faster-whisper "base"    │  Silero VAD on; condition_on_previous_text=False
 │ + confidence stats       │  → text + {no_speech, logprob, comp, speech_s}
 └──────┬───────────────────┘
        ▼
 ┌──────────────────────────┐
 │ COMBINED REJECTION GATE  │  SNR<5.5 · no_speech>0.55 · logprob<-1.05
 │                          │  comp>2.4 · speech<0.35s · implausible text
 └──────┬───────────────────┘
        │ reject → drop silently (or HUD "🔇 didn't catch that")
        ▼ accept
 ┌──────────────────────────┐
 │ wake-word match /        │  fuzzy difflib ≥ 0.75
 │ conversation mode        │  180 s follow-up window
 └──────┬───────────────────┘
        ▼
 ┌──────────────────────────┐
 │ agent_brain.run(text)    │  local Ollama (llama3.2:3b) + tools
 └──────┬───────────────────┘
        ▼
 ┌──────────────────────────┐
 │ TTS: edge-tts            │  en-US-ChristopherNeural (pyttsx3 fallback)
 │ pygame playback          │  mic muted while speaking; barge-in supported
 └──────┬───────────────────┘
        │ agent_brain._speak("hud", json)
        ▼
 ┌────────────────────────────────────────────┐
 │ HUD overlay (Tkinter)  +  Dashboard (SSE)   │
 │  🎤 heard · 🧠 asked · 💬 says · 🔊 energy   │
 └────────────────────────────────────────────┘
```

## Speak channels

`agent_brain` exposes a tiny pub/sub:

```python
_speak_hooks: dict[str, list[callable]] = {}

set_speak_hook("voice", voice_service.speak)   # append (multiple listeners)
_speak("hud", json.dumps({...}))               # fan out to all listeners
```

| Channel | Subscribers | Purpose |
|---------|-------------|---------|
| `voice` | `voice_service.speak` | spoken answers |
| `scheduler` | `voice_service.speak` | reminders/alarms |
| `hud` | HUD overlay + `server._voice_hook` | UI events |

## Dashboard events

`server.py` keeps a 50-event ring buffer (`_voice_events`) + `_voice_lock`.
`GET /events/stream` is an SSE stream (`sse-starlette`) that replays the buffer then
streams live.

Event shapes seen by the UI:

```json
{"status": "idle", "energy": 0.012}
{"status": "idle", "heard": "hey aarvi what time is it"}
{"status": "idle", "heard": "🔇 didn't catch that (noisy)"}
{"plan": "...", "status": "thinking"}
{"tool": "web_search", "status": "running"}
{"status": "complete"}
```

## Key modules

| Module | Responsibility |
|--------|----------------|
| `runner.py` | boots everything, wires hooks |
| `config.py` | env/.env configuration |
| `voice_service.py` | mic capture, STT, TTS, wake word, conversation, gating |
| `audio_prep.py` | DC removal, background gate, normalise |
| `agent_brain.py` | LLM planner, tools, speak hooks, history |
| `server.py` | FastAPI dashboard, SSE, REST |
| `hud_overlay.py` | floating widget |
| `dashboard.html` | web UI |
| `memory.py` | SQLite persistence (`data/jarvis.db`) |
| `start_aarvi.vbs` | silent autostart |

## Safety

- **Ctrl+Shift+Q** kill switch → `os._exit(0)`.
- `ALLOW_DANGEROUS=0`, `PERMISSION_MODE=auto` (read/low-risk tools run, risky ask).
- Mic is muted while TTS plays (no self-echo loop).
