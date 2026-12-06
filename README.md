# JARVIS — Personal Device Agent

An always-on, cross-device autonomous assistant: a FastAPI "brain" that drives
a Windows desktop and an Android phone via LLM function calling, remembers your
life (tasks / reminders / notes / habits / activity journal), fires reminders
and automations 24/7, and answers to your voice — say **"hey jarvis"**.

## One-command start

```bash
python runner.py
```

That starts the 24/7 scheduler, the voice loop, the web dashboard at
http://localhost:8000, and the Telegram bot (if configured).

## What it can do

| Say / type | What happens |
|---|---|
| "hey jarvis, remind me to call mom tomorrow at 6pm" | Reminder stored in SQLite; fires with a toast + spoken alert |
| "hey jarvis, what are my tasks?" | Reads the task list from memory |
| "unlock my phone and check my latest notification" | ADB wake + unlock + notification dump |
| "water my plants every morning at 9" | Recurring reminder (hourly/daily/weekly supported) |
| "run: take a phone screenshot and save it to D:\\shots" | Scheduler automation — fires without you asking |
| "note that my wifi password is xyz" | Long-term note, searchable later |
| "mark gym done" | Habit streak tracking |
| "open spotify and play my playlist" | Desktop control |
| anything while you're away | Telegram bot runs the same brain remotely |

## Architecture

```
 [ Voice ("hey jarvis") | Dashboard | Telegram | HUD overlay | HTTP API ]
                │
        [ agent_brain.py ]  plan → execute → verify (OpenAI/Gemini, Ollama fallback)
                │
   ┌────────────┼──────────────┬──────────────────┬───────────────┐
   ▼            ▼              ▼                  ▼               ▼
 mobile_*     desktop_*     skills/*          permissions      memory
 (ADB +      (pyautogui,   (browser via      (risk tiers +    (SQLite +
  UI tree)    Playwright,    Playwright,       approval         semantic
              web, windows)  web, clipboard)   queue)           vectors)
                ▲
   [ event_bus + system_watcher + scheduler ] — 24/7 proactive triggers
```

| File | Role |
|---|---|
| `runner.py` | Launches everything in one process |
| `config.py` | Central settings (reads `.env`) |
| `agent_brain.py` | Fast-path deterministic intents + scoped-tool execution + recovery/replan + Ollama fallback |
| `tools_schema.py` | Intent-scoped OpenAI tool registry (keeps core ~15 tools per turn; loads DSA / mobile / coding / UI / web on demand) |
| `desktop_controller.py` | Windows UI Automation (`pywinauto`), volume (`pycaw`), shell, apps, hotkeys, screenshots |
| `context_engine.py` | Situational awareness block (user state, active app, session, goals, upcoming) injected into every command |
| `vault.py` | Encrypted secrets (Fernet). `python vault.py set github` then `vault.require("github")` from skills |
| `guard.py` | Egress redaction + prompt-injection filter on untrusted web/notification text |
| `macros.py` | Macro synthesis: compiles successful tool traces into deterministic zero-token scripts |
| `background_worker.py` | Non-blocking sub-agent tasks — long jobs run async with toast/voice completion |
| `sleep_cycle.py` | Nightly 04:00 consolidation: episodic summaries, fact extraction, failure review, temp pruning |
| `screen_history.py` | Pixel-hash screen diffing + local OCR index (opt-in, `SCREEN_HISTORY=1`) |
| `proactive.py` | Scored suggestions (importance/urgency/intrusiveness) — mode-aware |
| `dsa.py` + `dsa_session.py` + `sandbox.py` | Unified C++ DSA tutor (state machine, isolated g++ sandbox, execution tracer, viva dossier) |
| `skills/coding.py` | Git status/diff/log, `git_checkpoint`, run tests, `checkpoint_and_test` |
| `permissions.py` | Risk tiers + approval queue (supports dashboard, Telegram, and non-blocking voice `"approve"`/`"deny"`) |
| `memory.py` | Thread-local WAL-mode SQLite persistence (`jarvis.db`) |
| `event_bus.py` | Condition-based rules on live state (phone battery, ADB, CPU, downloads, DSA reviews) |
| `system_watcher.py` | Clipboard daemon, idle tracker, foreground window, Downloads watcher |
| `scheduler_service.py` | Timed reminders, `run:` automations, persistent morning/evening briefings |
| `voice_service.py` | Non-blocking `sounddevice` ring buffer → Silero VAD → `faster-whisper` STT → worker-dispatched brain → `edge-tts`/SAPI reply + barge-in + Ctrl+Shift+Q |
| `hud_overlay.py` | Transparent always-on-top widget showing heard/asked/says/tools live |
| `server.py` + `dashboard.html` | FastAPI control center (`/health`, `/agent`, `/agent/ws`, `/events/stream`, `/goals`, `/macros`, `/dsa/*`, `/permissions/*`) |
| `bot_service.py` | Telegram remote trigger |

### Skill plugins

Any file in `skills/` that calls `skills.register(name, description, params, handler, risk)` is auto-registered at startup — including in LLM tool schemas and the permission system. Nothing else to touch.

## Setup

1. Install [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) (put `adb` on PATH).
2. Enable wireless debugging on the phone, pair once.
3. `pip install -r requirements.txt`
4. `copy .env.example .env` and fill in your keys (LLM key required; others optional).
5. `python runner.py`

## Security

- The agent runs real shell commands on both devices. Keep `ALLOW_DANGEROUS=0`
  (default) — destructive patterns are blocked by the safety gate.
- Restrict the Telegram bot to your user id via `TG_ALLOWED_USERS`.
- `PHONE_PIN` lives only in `.env`; it is used by tools, never logged.
- The activity journal records every tool call with a timestamp.
