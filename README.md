# JARVIS / Aarvi — Personal Device Agent

An always-on, cross-device autonomous assistant: a FastAPI + local/cloud LLM brain that drives a **Windows desktop** (via Windows UI Automation, `pycaw` audio, Playwright, and shell) and an **Android phone** (via ADB + UI tree), remembers tasks/reminders/notes/habits/sessions/goals in WAL-mode SQLite, teaches C++ DSA in an isolated sandbox, and listens to your voice offline (`faster-whisper` + Silero VAD + `edge-tts`/SAPI).

---

## One-command start

```bash
python runner.py
```

That starts the FastAPI dashboard (`http://127.0.0.1:8000`), rotating logs (`data/aarvi.log`), HUD overlay, continuous voice loop (`VOICE_ENABLED=1`), 24/7 scheduler, AST-sandboxed event bus, system watchers, proactive engine, nightly sleep cycle, and Telegram bot (if configured).

---

## System Architecture

```mermaid
flowchart TD
    subgraph Inputs["Input Channels & UI"]
        V["Voice Loop (Ring Buffer + Silero VAD + faster-whisper)"]
        D["Web Dashboard (dashboard.html + SSE + WebSocket)"]
        H["Tkinter HUD Overlay"]
        T["Telegram Bot (TG_ALLOWED_USERS allowlist)"]
        API["REST API (server.py)"]
    end

    subgraph Guard["Security & Routing Layer"]
        AUTH["Origin Check + Optional JARVIS_API_TOKEN"]
        FP["Deterministic Fast-Path (time, date, voice approve/deny)"]
        DANGER["Dangerous-Pattern Gate + Confidence Engine"]
        SCOPE["Intent-Scoped Tool Router (15 core vs 98 total tools)"]
    end

    subgraph Brain["Agent Brain (agent_brain.py)"]
        LLM["Primary LLM (OpenAI / Gemini / Ollama) + Local Fallback"]
        PERM["Risk Tiers & Approval Queue (permissions.py)"]
        RED["Egress Redactor & Prompt-Injection Filter (guard.py)"]
    end

    subgraph Execution["Device Controllers & Modules"]
        WIN["Windows Control (pywinauto UIA, pycaw, pyautogui, PowerShell)"]
        BRW["Playwright Browser (Dedicated Single-Thread Worker)"]
        ADB["Android Bridge (ADB + UIAutomator XML)"]
        DSA["DSA Learning OS + g++ Sandbox (sandbox.py)"]
        MEM["Thread-Local WAL SQLite + Semantic Memory (jarvis.db)"]
        VAULT["Fernet Encrypted Secrets Vault (vault.py)"]
    end

    subgraph Daemons["Background Watchers (24/7)"]
        EB["Event Bus (Strict AST Evaluator)"]
        SW["System Watcher (Clipboard, Idle, Active Window, Downloads)"]
        SCH["Scheduler (Reminders, Automations, Briefings)"]
        PRO["Proactive Engine + Nightly Sleep Cycle"]
    end

    V --> FP
    D --> AUTH
    API --> AUTH
    T --> FP
    AUTH --> FP
    FP --> DANGER
    DANGER --> SCOPE
    SCOPE --> LLM
    LLM <--> PERM
    PERM --> WIN
    PERM --> BRW
    PERM --> ADB
    PERM --> DSA
    WIN --> RED
    BRW --> RED
    ADB --> RED
    RED --> LLM
    LLM <--> MEM
    DSA --> MEM
    VAULT --> BRW
    EB --> LLM
    SW --> MEM
    SCH --> LLM
    PRO --> V
    LLM --> H
    LLM --> D
```

---

## Request, Security & Approval Flow

```mermaid
sequenceDiagram
    participant U as "User (Voice / Web / Telegram)"
    participant S as "Server / Origin & Token Guard"
    participant B as "Agent Brain (Fast-Path + Scoped Tools)"
    participant C as "Confidence & Dangerous-Pattern Gates"
    participant P as "Permissions Queue"
    participant X as "Device Tool + Guard Filter"

    U->>S: "Send command"
    S->>B: "Verify localhost Origin & optional JARVIS_API_TOKEN"
    alt Deterministic Intent (time, date, approve, deny)
        B-->>U: "Instant 0-token response / resolves pending approval"
    else LLM Execution
        B->>C: "Select ~15-24 scoped tools & check dangerous patterns"
        C->>B: "Pass or block destructive pattern"
        B->>P: "Check tool risk tier vs current mode"
        alt High / Critical Risk
            P-->>U: "Desktop toast + HUD/Voice prompt"
            U->>P: "Approve via Dashboard, Telegram, or Voice ('approve')"
        end
        P->>X: "Execute tool (UIA / Playwright / ADB / Sandbox)"
        X->>B: "Redact secrets & filter prompt-injection markers"
        B-->>U: "Clean reply + spoken TTS + SSE update"
    end
```

---

## DSA Learning State Machine

```mermaid
flowchart LR
    PICK["pick (Select problem from SQLite bank)"] --> REC["recognize (Pattern quiz)"]
    REC --> UND["understand (Restate approach)"]
    UND --> SCAF["scaffold (Skeleton + progressive hints)"]
    SCAF --> CODE["code (Compile & test in g++ sandbox)"]
    CODE -->|"Tests fail"| CODE
    CODE -->|"All pass + @TRACE@ capture"| REV["review (Complexity & execution replay)"]
    REV --> VIVA["viva (Adaptive dossier Q&A)"]
    VIVA --> DONE["done (Update mastery + SM-2 review schedule)"]
    PICK -->|"Cold Solve Mode"| CODE
```

---

## What It Can Do

| Say / type | What happens |
|---|---|
| `"hey jarvis, remind me to call mom tomorrow at 6pm"` | Reminder stored in WAL SQLite; fires with toast + spoken alert |
| `"hey jarvis, what are my tasks?"` | Reads open tasks from memory |
| `"set volume to 40"` / `"mute volume"` | Adjusts Windows master audio via `pycaw` |
| `"unlock my phone and check my latest notification"` | ADB wake + unlock + injection-filtered notification dump |
| `"start my DSA session"` | Launches guided C++ DSA tutor + isolated `g++` tracer |
| `"note that my wifi password is xyz"` | Long-term note, searchable via semantic/keyword recall |
| `"approve"` / `"deny"` | Resolves pending high-risk tool approvals by voice without deadlocking |
| `"open chrome"` / `"click Save button"` | Opens app or invokes Windows UIA element by name |

---

## Module Map

| File | Role |
|---|---|
| `runner.py` | Single-process launcher with rotating file logging (`data/aarvi.log`) |
| `config.py` | Central `.env` configuration (defaults to `127.0.0.1:8000`) |
| `agent_brain.py` | Deterministic fast-path + scoped tools + self-healing tool retry + Ollama fallback |
| `tools_schema.py` | Intent-scoped OpenAI tool registry (loads DSA / mobile / coding / UI / web on demand) + shell-arg safety gate |
| `desktop_controller.py` | Windows UI Automation (`pywinauto`), volume (`pycaw`), safe app launch, Unicode typing, screenshots |
| `mobile_controller.py` | Android ADB bridge + UIAutomator XML element tapping + prompt-injection filtering |
| `skills/` | Auto-loaded plugins: `browser.py` (single-thread Playwright), `web.py` (SSRF-guarded), `coding.py` (whitelisted test runners), `windows.py`, `clipboard.py`, `dsa.py`, `intelligence.py` |
| `permissions.py` | Mode-aware risk tiers + non-blocking approval queue |
| `guard.py` | Egress secret redaction (API/GitHub/Google/AWS/Telegram/private keys) + indirect prompt-injection filter |
| `vault.py` | Fernet-encrypted credential store (`data/vault.json`) |
| `memory.py` | Thread-local WAL-mode SQLite persistence (`data/jarvis.db`) + `get_thread_conn()` |
| `semantic.py` | Cosine-similarity semantic recall with keyword-overlap fallback |
| `context_engine.py` + `jarvis_state.py` | Canonical live state snapshot injected into LLM context |
| `confidence.py` | Ambiguity & high-stakes confidence scorer |
| `macros.py` | Deterministic zero-token macro compiler & replay |
| `event_bus.py` | Condition rules evaluated via strict AST whitelist (never `eval()`) |
| `system_watcher.py` | Clipboard, idle-time, active window, and Downloads watcher |
| `scheduler_service.py` | Timed reminders, `run:` automations, persistent morning/evening briefing windows |
| `voice_service.py` | Non-blocking `sounddevice` ring buffer, Silero VAD pre-filter, `faster-whisper` STT, `edge-tts`/SAPI, barge-in, `Ctrl+Shift+Q` kill switch |
| `dsa.py` + `dsa_session.py` + `sandbox.py` | DSA mastery tracker, SM-2 spaced repetition, traced C++ compilation & execution watchdog |
| `server.py` + `dashboard.html` | FastAPI Control Center (`/health`, `/logs`, `/agent`, `/agent/ws`, `/events/stream`, `/goals`, `/macros`, `/dsa/*`, `/permissions/*`) |
| `bot_service.py` | Fail-closed Telegram bot (`TG_ALLOWED_USERS` required) |

---

## Setup

1. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   playwright install chromium   # optional, for browser_* tools
   ```
2. *(Optional for Android)* Install [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) (`adb` on `PATH`) and set `ADB_HOST`.
3. *(Optional for DSA C++ sandbox)* Ensure `g++` is on `PATH`.
4. Copy `.env.example` to `.env` and set your LLM provider (`LLM_PROVIDER`, `LLM_MODEL`, API key or Ollama `OPENAI_BASE_URL`).
5. Start:
   ```bash
   python runner.py
   ```

---

## Security Model & Honest Limits

* **Network & CSRF Defense:** `SERVER_HOST` defaults to `127.0.0.1`. `server.py` enforces localhost `Origin` checks against Cross-Site WebSocket Hijacking/CSRF and supports `JARVIS_API_TOKEN` (`Authorization: Bearer` / `X-API-Key` / `?token=`).
* **Telegram Fail-Closed:** `bot_service.py` denies all Telegram users when `TG_ALLOWED_USERS` is empty (unless `TG_ALLOW_ALL=1` is explicitly set).
* **Execution Safety Gates:** `ALLOW_DANGEROUS=0` (default) blocks destructive shell patterns on both incoming prompts and LLM-generated `desktop_run_command`/`mobile_shell` payloads; `run_tests` restricts commands to whitelisted test runners; `web_fetch` blocks private/loopback/metadata IPs (SSRF); `event_bus` uses an AST node whitelist instead of `eval()`.
* **Untrusted Content & Secret Hygiene:** `browser_scrape`, `web_fetch`, `mobile_read_notifications`, and `mobile_read_screen_text` pass outputs through `guard.filter_untrusted()` and `guard.redact()`. Compiled C++ binaries in `sandbox.py` run with environment variables stripped so they cannot read `.env` secrets.
* **Honest Remaining Limits:** On Windows, `sandbox.py` enforces wall-clock timeouts, process-tree termination, RSS memory caps, and stripped `env`, but is **not** a kernel/AppContainer sandbox (don't compile adversarial untrusted C++). Likewise, if `ALLOW_DANGEROUS=1` or `PERMISSION_MODE=trusted` is set, the agent has full local user privileges.
