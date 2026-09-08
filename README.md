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
| `agent_brain.py` | Plan→execute→verify loop with **recovery/replan on tool failure**, model routing (fast model for short commands & planning), Ollama fallback |
| `context_engine.py` | Situational awareness block (user state, active app, session, goals, upcoming) injected into every command — makes "open it" and "continue yesterday" work |
| `vault.py` | Encrypted secrets (Fernet). `python vault.py set github` then `vault.require("github")` from skills — keys never live in code or logs |
| `guard.py` | Egress redaction (API keys/tokens/cards stripped from logs & context) + prompt-injection filter on untrusted web/notification text |
| `macros.py` | Macro synthesis: compiles successful tool traces into deterministic zero-token scripts; broken macros are healed by re-planning |
| `background_worker.py` | Non-blocking sub-agent tasks — long jobs run async with toast/voice completion |
| `sleep_cycle.py` | Nightly 04:00 consolidation: distill the day's trace into episodic summaries, extract facts, analyze failures, prune temps & old logs |
| `screen_history.py` | Pixel-hash screen diffing + local OCR index (opt-in, `SCREEN_HISTORY=1`) — searchable "what was on my screen" with zero API cost |
| `proactive.py` | Scored suggestions (importance/urgency/intrusiveness) — interrupts only above a mode-dependent bar |
| `skills/coding.py` | Git status/diff/log, `git_checkpoint`, run tests, `checkpoint_and_test` — safe entry point for autonomous code changes |
| `permissions.py` | Risk tiers + approval queue; **modes change the approval threshold** (meeting gates `medium`, emergency allows all but `critical`) |
| `memory.py` | SQLite: messages, tasks, reminders, notes, facts, **sessions + timelines**, **goals w/ subgoal progress**, habits, approvals, rules, activity |
| `event_bus.py` | Condition-based rules on live state (phone battery, ADB, CPU, downloads) — wakes the LLM only when something matters |
| `system_watcher.py` | Clipboard daemon, idle tracker, foreground window, Downloads watcher |
| `scheduler_service.py` | Timed reminders, `run:` automations, morning briefing |
| `voice_service.py` | Wake word → faster-whisper STT → brain → edge-tts reply; conversation mode (no wake word for follow-ups), barge-in interrupts speech, Ctrl+Shift+Q kill switch |
| `hud_overlay.py` | Transparent always-on-top widget showing planning/tools/results live |
| `skills/` | Drop-in plugins: `browser.py` (Playwright DOM automation), `web.py`, `windows.py`, `clipboard.py` |
| `server.py` + `dashboard.html` | API + control center (chat, approvals, tasks, reminders, events, phone, activity) |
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
