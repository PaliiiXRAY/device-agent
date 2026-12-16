# Aarvi — Personal Cross-Device Assistant

An always-on, interruptible, cross-device autonomous assistant: a FastAPI + hybrid cloud/local LLM brain (`models.yaml` + `model_registry.py` with Groq live discovery, 429 circuit breaker, and RTX 3050 Ollama `num_ctx=4096` fallback), cooperative `CancellationToken` interruption (`/agent/stop`), **Windows desktop** control (Windows UI Automation, `pycaw` audio, Playwright, shell), and **Android phone** control (ADB + UI tree), backed by WAL-mode SQLite memory, an isolated C++ DSA sandbox, and offline voice (`faster-whisper` + Silero VAD + `edge-tts`/SAPI).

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
        API["REST API (server.py: /agent, /agent/stop, /health)"]
    end

    subgraph Guard["Security, CI & Routing Layer"]
        AUTH["Origin Check + Optional JARVIS_API_TOKEN"]
        FP["Deterministic Fast-Path (time, date, approve, deny)"]
        DANGER["Dangerous-Pattern Gate + Confidence Engine"]
        SCOPE["Intent-Scoped Tool Router (tools_schema.py)"]
        CI["CI Workflow (.github/workflows/ci.yml: gitleaks + pytest)"]
    end

    subgraph Brain["Agent Brain & Model Registry (agent_brain.py)"]
        REG["models.yaml + model_registry.py (Groq Live Discovery + 429 CircuitBreaker + TokenBucket)"]
        LLM["ProviderClient Routing (fast / reasoning -> RTX 3050 Ollama num_ctx=4096)"]
        STOP["CancellationToken (cancellation.py / cancel_active)"]
        PERM["Risk Tiers & Approval Queue (permissions.py: request_approval)"]
        RED["Egress Redactor (gsk_ / API keys) & Injection Filter (guard.py)"]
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
    API -->|"POST /agent/stop"| STOP
    T --> FP
    AUTH --> FP
    FP --> DANGER
    DANGER --> SCOPE
    SCOPE --> LLM
    REG --> LLM
    STOP -.->|"CancelledError"| LLM
    STOP -.->|"Abort wait"| PERM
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
    CI -.->|"Secret scan"| RED
```

---

## Request, Security & Cancellation Flow

```mermaid
sequenceDiagram
    participant U as "User (Voice / Web / Telegram)"
    participant S as "Server (server.py / Origin & Token Guard)"
    participant C as "Cancellation (cancellation.py)"
    participant B as "Agent Brain (agent_brain.py)"
    participant R as "Model Registry (model_registry.py)"
    participant P as "Permissions (permissions.py)"
    participant X as "Device Tool + Guard (guard.py)"

    U->>S: "Send command"
    S->>B: "Verify localhost Origin & optional JARVIS_API_TOKEN"
    alt Deterministic Intent (time, date, approve, deny)
        B-->>U: "Instant 0-token response / resolves pending approval"
    else LLM Execution
        B->>C: "begin_run() -> CancellationToken"
        B->>R: "complete(alias='fast' or 'reasoning', cancel_token)"
        alt Groq Cloud Available & Budget OK
            R-->>B: "Groq completion (e.g. openai/gpt-oss-20b / 120b)"
        else 429 / Timeout / CircuitBreaker Open
            R->>R: "record_rate_limit() -> local Ollama (num_ctx=4096)"
            R-->>B: "Ollama fallback completion"
        end
        B->>P: "request_approval(tool, args, channel, cancel_token)"
        opt High / Critical Risk
            P-->>U: "Desktop toast + HUD/Voice prompt"
            U->>P: "Approve via Dashboard, Telegram, or Voice ('approve')"
        end
        P->>X: "Execute tool (UIA / Playwright / ADB / Sandbox)"
        X->>B: "guard.redact() (gsk_ keys) & filter_untrusted()"
        B-->>U: "Clean reply + spoken TTS + SSE update"
    end

    Note over U,P: "Cooperative Interruption (/agent/stop)"
    U->>S: "POST /agent/stop (reason='user_stop')"
    S->>C: "cancel_active('user_stop') + voice_service.stop_speaking()"
    C-->>B: "throw_if_cancelled() raises CancelledError"
    C-->>P: "cancel_token.wait() wakes & denies pending request_approval()"
    S-->>U: "Aborted cleanly without further tool steps"
```

---

## Build Roadmap (Slices S0–S6)

```mermaid
flowchart LR
    classDef done fill:#1b4332,stroke:#52b788,color:#ffffff
    classDef planned fill:#2b2d42,stroke:#8d99ae,color:#edf2f4

    S0["S0: Hygiene (gitleaks CI + gsk_ redaction) [Done]"]
    S1a["S1a: Cooperative CancellationToken + /agent/stop [Done]"]
    S1b["S1b: models.yaml + model_registry.py + 429 CircuitBreaker [Done]"]
    S1c["S1c: Local Wake/VAD & Half-Duplex Voice [Planned]"]
    S2["S2: Tiered Tool Router (max 12) & 24h Idempotency [Planned]"]
    S3["S3: Playbook Skills (Contacts, WhatsApp, Email, Files, Media) [Planned]"]
    S4["S4: PhoneBridge & Hardened ADB (AdbBridge) [Planned]"]
    S5["S5: Android Companion App (CompanionBridge + /mobile/ws) [Planned]"]
    S6["S6: Tailscale Remote & Hardening [Planned]"]

    S0 --> S1a --> S1b --> S1c --> S2 --> S3 --> S4 --> S5 --> S6

    class S0,S1a,S1b done
    class S1c,S2,S3,S4,S5,S6 planned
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
| `"hey aarvi, remind me to call mom tomorrow at 6pm"` | Reminder stored in WAL SQLite; fires with toast + spoken alert |
| `"hey aarvi, what are my tasks?"` | Reads open tasks from memory |
| `"set volume to 40"` / `"mute volume"` | Adjusts Windows master audio via `pycaw` |
| `"unlock my phone and check my latest notification"` | ADB wake + unlock + injection-filtered notification dump |
| `"start my DSA session"` | Launches guided C++ DSA tutor + isolated `g++` tracer |
| `"note that my wifi password is xyz"` | Long-term note, searchable via semantic/keyword recall |
| `"approve"` / `"deny"` | Resolves pending high-risk tool approvals by voice without deadlocking |
| `"stop"` / `POST /agent/stop` | Triggers `cancellation.cancel_active()` to abort active LLM/tool/approval waits and silence TTS |
| `"open chrome"` / `"click Save button"` | Opens app or invokes Windows UIA element by name |

---

## Module Map

| File | Role |
|---|---|
| `runner.py` | Single-process launcher with rotating file logging (`data/aarvi.log`) |
| `config.py` | Central `.env` configuration (defaults to `127.0.0.1:8000`) |
| `models.yaml` | Declarative alias chains (`stt`, `fast`, `reasoning`) and operational behavior (`ollama_num_ctx: 4096`, `ollama_max_tools: 12`, timeouts, RPM/TPM limits) |
| `model_registry.py` | Live Groq `/models` & Ollama `/api/tags` discovery, `TokenBucket`, `CircuitBreaker` (429 backoff + hysteresis recovery), and `ProviderClient` routing |
| `cancellation.py` | Thread-safe cooperative `CancellationToken`, `CancelledError`, `begin_run()`/`end_run()`, and `cancel_active()` |
| `agent_brain.py` | Deterministic fast-path, `fast`/`reasoning` alias routing via `model_registry.py`, cooperative cancellation checks, scoped tools, and Ollama fallback |
| `tools_schema.py` | Intent-scoped OpenAI tool registry (loads DSA / mobile / coding / UI / web on demand) + shell-arg safety gate |
| `desktop_controller.py` | Windows UI Automation (`pywinauto`), volume (`pycaw`), safe app launch, Unicode typing, screenshots |
| `mobile_controller.py` | Android ADB bridge + UIAutomator XML element tapping + prompt-injection filtering |
| `skills/` | Auto-loaded plugins: `browser.py` (single-thread Playwright), `web.py` (SSRF-guarded), `coding.py` (whitelisted test runners), `windows.py`, `clipboard.py`, `dsa.py`, `intelligence.py` |
| `permissions.py` | Mode-aware risk tiers + cancellable non-blocking approval queue (`request_approval`) |
| `guard.py` | Egress secret redaction (`gsk_` Groq keys, API/GitHub/Google/AWS/Telegram/private keys) + indirect prompt-injection filter |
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
| `server.py` + `dashboard.html` | FastAPI Control Center (`/health`, `/logs`, `/agent`, `/agent/stop`, `/agent/ws`, `/events/stream`, `/goals`, `/macros`, `/dsa/*`, `/permissions/*`) |
| `bot_service.py` | Fail-closed Telegram bot (`TG_ALLOWED_USERS` required) |
| `.github/workflows/ci.yml` | GitHub Actions CI running `gitleaks` secret scanning and `pytest` |

---

## Setup

1. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   playwright install chromium   # optional, for browser_* tools
   ```
2. *(Optional for Android)* Install [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) (`adb` on `PATH`) and set `ADB_HOST`.
3. *(Optional for DSA C++ sandbox)* Ensure `g++` is on `PATH`.
4. Copy `.env.example` to `.env` and configure `GROQ_API_KEY`, `LLM_PROVIDER`, or Ollama `OLLAMA_URL` (model aliases and limits live in `models.yaml`).
5. Start:
   ```bash
   python runner.py
   ```

---

## Security Model & Honest Limits

* **Network & CSRF Defense:** `SERVER_HOST` defaults to `127.0.0.1`. `server.py` enforces localhost `Origin` checks against Cross-Site WebSocket Hijacking/CSRF and supports `JARVIS_API_TOKEN` (`Authorization: Bearer` / `X-API-Key` / `?token=`).
* **Telegram Fail-Closed:** `bot_service.py` denies all Telegram users when `TG_ALLOWED_USERS` is empty (unless `TG_ALLOW_ALL=1` is explicitly set).
* **Execution Safety Gates:** `ALLOW_DANGEROUS=0` (default) blocks destructive shell patterns on both incoming prompts and LLM-generated `desktop_run_command`/`mobile_shell` payloads; `run_tests` restricts commands to whitelisted test runners; `web_fetch` blocks private/loopback/metadata IPs (SSRF); `event_bus` uses an AST node whitelist instead of `eval()`.
* **Untrusted Content & Secret Hygiene:** `browser_scrape`, `web_fetch`, `mobile_read_notifications`, and `mobile_read_screen_text` pass outputs through `guard.filter_untrusted()` and `guard.redact()` (including `gsk_` Groq API keys), and `.github/workflows/ci.yml` runs `gitleaks` on every push and PR. Compiled C++ binaries in `sandbox.py` run with environment variables stripped so they cannot read `.env` secrets.
* **Honest Remaining Limits:** On Windows, `sandbox.py` enforces wall-clock timeouts, process-tree termination, RSS memory caps, and stripped `env`, but is **not** a kernel/AppContainer sandbox (don't compile adversarial untrusted C++). Likewise, if `ALLOW_DANGEROUS=1` or `PERMISSION_MODE=trusted` is set, the agent has full local user privileges.
