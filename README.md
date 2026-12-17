# Aarvi — Personal Cross-Device Assistant

An always-on, interruptible, cross-device autonomous assistant: a FastAPI + hybrid cloud/local LLM brain (`models.yaml` + `model_registry.py` with Groq live discovery, 429 circuit breaker, and RTX 3050 Ollama `num_ctx=4096` fallback), cooperative `CancellationToken` interruption (`/agent/stop` `< 250 ms`), **Windows desktop** control (Windows UI Automation, `pycaw` audio, Playwright, path-jailed Files, Playbook Skills), and **Android phone** control via unified `PhoneBridge` (`AdbBridge` + WebSocket `CompanionBridge` paired with `android-companion/`), backed by WAL-mode SQLite memory (`24h` approval idempotency, Contacts `+91`), an isolated C++ DSA sandbox, and offline-first voice (`Silero VAD` + `openWakeWord`/`faster-whisper` + `edge-tts`/SAPI).

---

## One-command start

```bash
python runner.py
```

That starts the FastAPI dashboard (`http://127.0.0.1:8000`), rotating logs (`data/aarvi.log`), HUD overlay, continuous local-wake voice loop (`VOICE_ENABLED=1`), 24/7 scheduler, AST-sandboxed event bus, ADB/Companion `PhoneBridge`, system watchers, proactive engine, nightly sleep cycle, and Telegram bot (if configured).

---

## System Architecture

```mermaid
flowchart TD
    subgraph Inputs["Input Channels & Companion"]
        V["Voice Loop (Silero VAD + openWakeWord/local STT + Win+Alt+M + MMDevice Hot-Swap)"]
        D["Web Dashboard (dashboard.html + SSE + /agent/ws)"]
        AND["Android Companion App (android-companion/ -> /mobile/ws + PTT + Notifications)"]
        H["Tkinter HUD Overlay"]
        T["Telegram Bot (TG_ALLOWED_USERS allowlist)"]
        API["REST API (server.py: /agent, /agent/stop, /mobile/pair/*, /mobile/token/rotate)"]
    end

    subgraph Guard["Security, CI & Routing Layer"]
        AUTH["LAN/Tailscale IP + Origin Check + JARVIS_API_TOKEN + Paired Token SHA-256"]
        FP["Deterministic Fast-Path (<50ms: time, date, volume, mute, stop, approve, deny)"]
        DANGER["Dangerous-Pattern Gate + Confidence Engine"]
        SCOPE["Tiered Tool Router (tools_schema.py: Pinned Core + Skill Playbooks, max 12)"]
        CI["CI Workflow (ci.yml: gitleaks + WAV replay pytest; android-companion.yml: JDK 17 APK)"]
    end

    subgraph Brain["Agent Brain & Model Registry (agent_brain.py)"]
        REG["models.yaml + model_registry.py (Groq Live Discovery + 429 CircuitBreaker + TokenBucket)"]
        LLM["ProviderClient Routing (fast / reasoning -> RTX 3050 Ollama num_ctx=4096)"]
        STOP["CancellationToken (cancellation.py / cancel_active)"]
        PERM["Risk Tiers & Approval Queue (permissions.py: 24h Idempotency + Companion Prompt)"]
        RED["Egress Redactor (gsk_ / API keys) & Injection Filter (guard.py)"]
    end

    subgraph Execution["Device Controllers & Playbook Skills"]
        PLAY["Playbook Skills (contacts, whatsapp, email, files, media, browser, coding, dsa)"]
        WIN["Windows Control (pywinauto UIA, pycaw, pyautogui, send2trash)"]
        BRW["Playwright Browser (Dedicated Single-Thread Worker)"]
        PB["PhoneBridge: CompanionBridge (/mobile/ws) <-> AdbBridge (USB/TCP Watchdog)"]
        DSA["DSA Learning OS + g++ Sandbox (sandbox.py)"]
        MEM["Thread-Local WAL SQLite (jarvis.db: memory, contacts, approvals, paired_devices)"]
        VAULT["Fernet Encrypted Secrets Vault (vault.py)"]
    end

    subgraph Daemons["Background Watchers (24/7)"]
        EB["Event Bus (Strict AST Evaluator + PhoneNotifications)"]
        SW["System Watcher (Clipboard, Idle, Active Window, Downloads)"]
        SCH["Scheduler (Reminders, Automations, Briefings)"]
        PRO["Proactive Engine + Nightly Sleep Cycle"]
    end

    V --> FP
    AND <--> AUTH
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
    PERM --> PLAY
    PLAY --> WIN
    PLAY --> BRW
    PLAY --> PB
    PLAY --> DSA
    AND <--> PB
    WIN --> RED
    BRW --> RED
    PB --> RED
    RED --> LLM
    LLM <--> MEM
    DSA --> MEM
    VAULT --> BRW
    VAULT --> PLAY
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
    participant U as "User (Voice / Web / Telegram / Android)"
    participant S as "Server (server.py / Origin, LAN/Tailscale & Token Guard)"
    participant C as "Cancellation (cancellation.py)"
    participant B as "Agent Brain (agent_brain.py)"
    participant R as "Model Registry (model_registry.py)"
    participant P as "Permissions (permissions.py / 24h Idempotency)"
    participant X as "Skill + Device Bridge + Guard (guard.py)"

    U->>S: "Send command (or wake via local Silero VAD + openWakeWord)"
    S->>B: "Verify LAN/Tailscale IP, Origin & optional JARVIS_API_TOKEN"
    alt Deterministic Fast-Path (volume, mute, time, date, approve, deny, stop)
        B-->>U: "Instant <50ms 0-token response / resolves pending approval"
    else LLM Execution
        B->>C: "begin_run() -> CancellationToken"
        B->>R: "complete(alias='fast' or 'reasoning', cancel_token)"
        alt Groq Cloud Available & Budget OK
            R-->>B: "Groq live model from models.yaml"
        else 429 / Timeout / CircuitBreaker Open
            R->>R: "record_rate_limit() -> local Ollama (num_ctx=4096)"
            R-->>B: "Ollama fallback completion"
        end
        B->>P: "request_approval(tool, args, channel, idempotency_key, cancel_token)"
        opt High / Critical Risk
            P-->>U: "Desktop toast + HUD/Voice + Android approval_request push"
            U->>P: "Approve via Dashboard, Telegram, Voice, or Phone (claim_approval_execution)"
        end
        P->>X: "Execute skill (Contacts / WhatsApp / Email / Files / PhoneBridge)"
        X->>B: "guard.redact() (gsk_ keys) & filter_untrusted()"
        B-->>U: "Verified reply + spoken TTS / voice_reply + SSE update"
    end

    Note over U,P: "Cooperative Interruption (/agent/stop < 250 ms)"
    U->>S: "POST /agent/stop (reason='user_stop')"
    S->>C: "cancel_active('user_stop') + voice_service.stop_speaking()"
    C-->>B: "throw_if_cancelled() raises CancelledError"
    C-->>P: "cancel_token.wait() wakes & denies pending request_approval()"
    S-->>U: "Aborted cleanly without further tool/ADB/Android steps"
```

---

## Android Companion Pairing & Bridge Architecture

```mermaid
flowchart LR
    PAIR["1. POST /mobile/pair/start (6-digit code + QR JSON)"] --> COMP["2. POST /mobile/pair/complete (256-bit token -> SHA-256 in SQLite)"]
    COMP --> STORE["3. EncryptedSharedPreferences (Android Keystore MasterKey)"]
    STORE --> WS["4. Persistent /mobile/ws (LAN 10/172.16/192.168 or Tailscale 100.64/10)"]
    WS --> ROT["5. POST /mobile/token/rotate -> WS push + ack -> rotate_device_token()"]
    WS --> OPS["6. PhoneBridge RPCs (ui_dump, tap_text, sms_compose, dial_open, contact_sync, voice_audio)"]
```

---

## Build Roadmap (Slices S0–S6)

```mermaid
flowchart LR
    classDef done fill:#1b4332,stroke:#52b788,color:#ffffff

    S0["S0: Hygiene (gitleaks CI + gsk_ redaction) [Done]"]
    S1a["S1a: Cooperative CancellationToken + /agent/stop [Done]"]
    S1b["S1b: models.yaml + model_registry.py + 429 CircuitBreaker [Done]"]
    S1c["S1c: Local Wake/VAD & Half-Duplex Voice [Done]"]
    S2["S2: Tiered Tool Router (max 12) & 24h Idempotency [Done]"]
    S3["S3: Playbook Skills (Contacts, WhatsApp, Email, Files, Media) [Done]"]
    S4["S4: PhoneBridge & Hardened ADB (AdbBridge Watchdog) [Done]"]
    S5["S5: Android Companion App (CompanionBridge + /mobile/ws + JDK 17 CI) [Done]"]
    S6["S6: Tailscale Remote, Token Rotation & WAV Replay CI [Done]"]

    S0 --> S1a --> S1b --> S1c --> S2 --> S3 --> S4 --> S5 --> S6

    class S0,S1a,S1b,S1c,S2,S3,S4,S5,S6 done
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
| `"volume 40"` / `"mute"` / `"what time is it"` | Instant `< 50 ms` zero-token deterministic fast-path via `pycaw` / clock |
| `"hey aarvi, message Mom on WhatsApp"` | Resolves contact (`+91`), requires confirmation (`24h` idempotency), sends via WhatsApp Desktop UIA or ADB and verifies sent bubble |
| `"check my unread emails"` / `"send email to ..."` | Hybrid Gmail IMAP/SMTP + Outlook Desktop UIA/Playwright with approval gate |
| `"find invoice pdf"` / `"delete temp file"` | Path-jailed search/read + safe recycle bin (`send2trash`) with approval |
| `"unlock my phone and check my latest notification"` | Uses `PhoneBridge` (`CompanionBridge` over `/mobile/ws` or `AdbBridge` fallback) with injection filtering |
| `"start my DSA session"` | Launches guided C++ DSA tutor + isolated `g++` tracer |
| `"approve"` / `"deny"` | Resolves pending high-risk tool approvals by voice or Android companion |
| `"stop"` / `POST /agent/stop` | Triggers `cancellation.cancel_active()` to abort active LLM/tool/approval/mobile waits and silence TTS `< 250 ms` |

---

## Module Map

| File | Role |
|---|---|
| `runner.py` | Single-process launcher with rotating logs (`data/aarvi.log`), ADB watchdog, and non-loopback `JARVIS_API_TOKEN` enforcement |
| `config.py` | Central `.env` configuration (`ASSISTANT_NAME="aarvi"`, `WAKE_WORDS`, `SERVER_HOST`, `API_TOKEN`, `ADB_HOST`) |
| `models.yaml` | Declarative alias chains (`stt`, `fast`, `reasoning`) and operational behavior (`ollama_num_ctx: 4096`, `ollama_max_tools: 12`, timeouts, RPM/TPM limits) |
| `model_registry.py` | Live Groq `/models` & Ollama `/api/tags` discovery, `TokenBucket`, `CircuitBreaker` (429 backoff + hysteresis recovery), and `ProviderClient` routing |
| `cancellation.py` | Thread-safe cooperative `CancellationToken`, `CancelledError`, `begin_run()`/`end_run()`, and `cancel_active()` |
| `agent_brain.py` | `< 50 ms` fast-path (stop, approve, deny, volume/mute, time/date), playbook injection, `fast`/`reasoning` alias routing, cancellation checks |
| `tools_schema.py` | Tiered tool router (`PINNED_CORE_TOOLS` + active-skill selection, strictly capped `<= 12` tools per LLM call) + shell-arg safety gate |
| `desktop_controller.py` | Windows UI Automation (`pywinauto`), volume (`pycaw`), safe app launch, Unicode typing, screenshots |
| `mobile_controller.py` | Unified `PhoneBridge` abstraction (`CompanionBridge` over `/mobile/ws` + hardened `AdbBridge` with `tcpip:5555` watchdog) |
| `skills/` | Auto-loaded plugins + `.md` playbooks: `contacts.py`, `whatsapp.py`, `email.py`, `files.py`, `media.py`, `browser.py`, `web.py`, `coding.py`, `windows.py`, `clipboard.py`, `dsa.py`, `intelligence.py` |
| `permissions.py` | Risk tiers, cancellable approval queue, `24h` SHA-256 idempotency ledger (`claim_approval_execution`), and Android approval push hooks |
| `guard.py` | Egress secret redaction (`gsk_` Groq keys, API/GitHub/Google/AWS/Telegram/private keys) + indirect prompt-injection filter |
| `vault.py` | Fernet-encrypted credential store (`data/vault.json`) |
| `memory.py` | Thread-local WAL SQLite (`data/jarvis.db`): `contacts`, `approvals`, `paired_devices`, `pairing_codes`, token rotation/revocation |
| `semantic.py` | Cosine-similarity semantic recall with keyword-overlap fallback |
| `context_engine.py` + `jarvis_state.py` | Canonical live state snapshot injected into LLM context |
| `event_bus.py` + `system_watcher.py` | AST-sandboxed rules + phone notification stream + clipboard/window/download watchers |
| `scheduler_service.py` | Timed reminders, `run:` automations, persistent morning/evening briefing windows |
| `voice_service.py` | Local-first Silero VAD + `openWakeWord`/local STT wake gate (ambient never hits cloud), headset vs speaker barge-in, MMDevice hot-swap, `Win+Alt+M` mute |
| `dsa.py` + `dsa_session.py` + `sandbox.py` | DSA mastery tracker, SM-2 spaced repetition, traced C++ compilation & execution watchdog |
| `server.py` + `dashboard.html` | FastAPI Control Center (`/agent`, `/agent/stop`, `/agent/ws`, `/mobile/pair/*`, `/mobile/token/rotate`, `/mobile/ws`, `/events/stream`) |
| `android-companion/` | Kotlin Android companion app: EncryptedSharedPreferences, foreground `/mobile/ws`, AccessibilityService, NotificationListener, `ACTION_SENDTO`/`ACTION_DIAL`, Push-to-Talk, Doze exemption |
| `.github/workflows/` | `ci.yml` (`gitleaks` secret scan + `pytest` WAV replay & suite) and `android-companion.yml` (JDK 17 Gradle APK build/test) |

---

## Setup & Optimization

1. **Install Python dependencies:**
   ```bash
   pip install -r requirements.txt
   playwright install chromium   # optional, for browser_* tools
   ```
2. **RTX 3050 (4 GB VRAM) Local Ollama Fallback Tuning:**
   Set these environment variables for Ollama before running locally so `qwen2.5:3b` fits inside 4 GB VRAM cleanly at `num_ctx=4096`:
   ```powershell
   setx OLLAMA_FLASH_ATTENTION 1
   setx OLLAMA_KV_CACHE_TYPE q8_0
   ollama pull qwen2.5:3b
   ```
3. **Environment & Secrets (`.env`):**
   Copy `.env.example` to `.env`, set `GROQ_API_KEY`, `LLM_PROVIDER=groq`, `JARVIS_API_TOKEN=<strong-random-token>`, and optional Gmail/Outlook credentials (`GMAIL_USER`/`GMAIL_APP_PASSWORD` or `vault.py`). Never commit `.env` or keystores.
4. **Android Bridge (`AdbBridge` or Kotlin Companion App):**
   - **Option A (ADB):** Install [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) (`adb` on `PATH`) and set `ADB_HOST=<phone-ip>:5555`.
   - **Option B (Companion APK):** Download the debug APK artifact from GitHub Actions (`.github/workflows/android-companion.yml` on JDK 17) or build inside `android-companion/`, install on Android, grant Contacts/Mic/Notification/Accessibility + disable Battery Optimization (Doze), and pair via 6-digit code / QR.
5. **Tailscale Remote Access (`wss://` Over Tailnet Only):**
   - Install Tailscale on both your Windows laptop and Android phone under the same tailnet, then bind Aarvi to your Tailscale IP (or expose HTTPS/WSS via `tailscale serve`) with `JARVIS_API_TOKEN` enabled:
     ```bash
     tailscale serve --bg http://127.0.0.1:8000
     ```
   - `server.py` enforces an explicit private/LAN/Tailscale IP allowlist (`100.64.0.0/10`, `192.168.0.0/16`, `10.0.0.0/8`, `172.16.0.0/12`, loopback) and refuses non-loopback binds if `JARVIS_API_TOKEN` is unset. Rotate companion tokens anytime without unpairing via `POST /mobile/token/rotate`.
6. **Start Aarvi:**
   ```bash
   python runner.py
   ```

---

## Security Model & Honest Limits

* **Fail-Closed Network & Companion Auth:** `SERVER_HOST` defaults to `127.0.0.1` and `validate_bind_security()` refuses non-loopback binds unless `JARVIS_API_TOKEN` is set. `/mobile/pair/*`, `/mobile/token/rotate`, and `/mobile/ws` reject non-LAN/non-Tailscale IPs (`403` / `4403`), rate-limit brute-force pairing guesses, store only SHA-256 hashes of 256-bit device tokens in SQLite (`EncryptedSharedPreferences` on Android), and block HTTP `Origin` mismatches.
* **No Silent Sends, No Silent Deletes & Idempotent Approvals:** High/critical tools (WhatsApp/Email sends, permanent actions) pause via `permissions.request_approval()`, enforce `24h` SHA-256 idempotency (`claim_approval_execution`), verify WhatsApp open chat header / sent bubble, jail file mutations to user directories, and default deletions to the Windows Recycle Bin (`send2trash`).
* **Local-Only Pre-Wake Privacy:** Ambient audio stops at local Silero VAD + `openWakeWord`/local `faster-whisper` and is never sent to cloud Groq STT until wake triggers (excluding bare local stop/approve control during active runs).
* **Secrets Hygiene:** `guard.redact()` scrubs `gsk_`, API, AWS, GitHub, Google, and Telegram tokens from tool outputs and logs; `.github/workflows/ci.yml` runs `gitleaks` on every push and PR. Release APK keystores belong in GitHub Secrets only, never in git.
* **Honest Remaining Limits:** On Windows, `sandbox.py` enforces wall-clock timeouts, process-tree termination, RSS memory caps, and stripped `env`, but is **not** a kernel/AppContainer sandbox (don't compile adversarial untrusted C++). Likewise, if `ALLOW_DANGEROUS=1` or `PERMISSION_MODE=trusted` is set, the agent runs with your local Windows user privileges. Android APK compilation runs in GitHub Actions JDK 17 CI rather than on JDK 25 hosts lacking Android SDK.
