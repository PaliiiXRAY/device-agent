# Aarvi — Master Device Assistant Architecture & Design Spec

**Date:** 2026-12-16  
**Status:** Revised (Build-Ready, pending final "GO")  
**Scope:** Phase 1 (Laptop Core, Local Wake/VAD Voice, Real Cancellation, Playbook Skills, Hardened ADB) + Phase 2 (Approach C Lightweight Android Companion App)  
**Build Order:** Incremental demoable slices (`S0` → `S6`, laptop-first, gated by §13 Acceptance Criteria)

---

## 1. Intent & Why

Turn the existing `device-agent` codebase into **Aarvi**—an always-on, interruptible, cross-device personal assistant spanning a Windows laptop and an Android phone. Instead of acting like a fragile single-turn script driven by a slow local 3B model, Aarvi combines a **$0 hybrid brain** (config-driven Groq Cloud primary + tuned RTX 3050 Ollama fallback), **100% local wake/VAD** (ambient audio never leaves the laptop), **playbook-driven modular skills**, **closed-loop post-action verification**, and a **unified `PhoneBridge` execution layer** (`AdbBridge` in Phase 1, `CompanionBridge` in Phase 2).

---

## 2. Goals, Non-Goals, Anti-Goals & Constraints

### Goals
1. **Private, Reliable Voice & True Interruptibility:** Local VAD + local wake word (`"Hey Aarvi"` / `"Come on Aarvi"`), cloud STT only *after* wake fires, automatic Bluetooth/USB mic hot-swapping, and real cooperative cancellation (`"Stop"` → silence & abort < 250 ms).
2. **Resilient $0 Hybrid Brain:** Config-driven model aliases (`models.yaml`) discovered at startup from Groq `/models` and Ollama `/api/tags`, rate-limit circuit breaker (429 backoff → alias fallback → local Ollama on RTX 3050), plus 0-ms deterministic fast-paths.
3. **Master-Level Laptop & Messaging Skills:** Playbook-backed Contacts, WhatsApp (1:1 + groups), Email (Gmail + Outlook), Files/Docs, Media/Windows control, and workflows—each with explicit confirmation, idempotency, and post-action verification.
4. **Unified Android Integration (`PhoneBridge`):** Harden ADB first (S4), then swap in a ~5–15 MB native Kotlin Android companion app behind the same `PhoneBridge` interface (S5–S6) with GitHub Actions JDK 17 CI builds.

### Non-Goals
- Running 8B–70B models locally on 4 GB VRAM via CPU spilling or AirLLM.
- Streaming always-on room/ambient audio to any cloud API.
- Replacing Windows Explorer or rooting/MDM-locking the Android phone.
- Bypassing platform anti-bot checks, CAPTCHAs, or 2FA prompts.

### Anti-Goals (Failure Modes to Prevent)
- **Never** send WhatsApp messages, emails, SMS, or delete files silently without explicit user confirmation + idempotency deduplication.
- **Never** let `"Stop"` only clear a timer while TTS or background tool loops keep running.
- **Never** hardcode Groq/Ollama model IDs in Python code or flood small/local LLMs with >12 tools or drop core tools via naive truncation.
- **Never** commit secrets (`.env`, `data/.master.key`, `data/vault.json`, Android keystore) or leak API keys (`gsk_`, `AIza`, `sk-`) into logs, memory, or LLM context.

### Environment & Hardware Constraints
- **Host OS:** Windows 11 (`c:\Users\palla\.zcode\workspace\default\device-agent`, Python 3.13.3).
- **GPU / RAM:** NVIDIA GeForce RTX 3050 Laptop GPU (**4 GB VRAM**, ~3.6 GB free under desktop load) + **16 GB system RAM**.
- **Pre-installed Assets:** `adb.exe` (`C:\Apps\platform-tools\adb.exe`, v36.0.0), WhatsApp Desktop (`WhatsApp.Root.exe`), Ollama (`llama3.2:3b`, `qwen3.5:4b`).
- **System Java:** JDK 25 on host (incompatible with Android Gradle Plugin 8.x, which requires JDK 17/21 → Android APK builds run in GitHub Actions pinned to JDK 17 + Android SDK).
- **Mic Acoustic Limit:** Built-in DMIC measures ~7 dB SNR (`docs/MIC-INVESTIGATION.md`); hot-swapping to Bluetooth/USB headsets + Groq `whisper-large-v3-turbo` post-wake solves accuracy.

---

## 3. Architecture Overview & Chosen Path

**Approach C in incremental slices (`S0`–`S6`):** Build and verify the laptop core, voice/cancellation, safety router, skills, and hardened ADB first (`S0`–`S4`), then add the lightweight Kotlin Android companion app behind `PhoneBridge` (`S5`–`S6`).

---

## 4. Model Registry, Provider Abstraction & Rate-Limit Circuit Breaker

Files: `models.yaml` (new), `config.py`, `agent_brain.py`, `guard.py`, `runner.py`.

### 4.1 Config-Driven Model Aliases (`models.yaml`)
No model ID is hardcoded in application logic. `models.yaml` maps logical aliases (`stt`, `fast`, `reasoning`) to ordered candidate lists:

```yaml
aliases:
  stt:
    - whisper-large-v3-turbo
    - local:faster-whisper-small
  fast:                       # ~90% of turns: intent/routing, simple tool calls
    - openai/gpt-oss-20b
    - llama-3.1-8b-instant
    - ollama:llama3.2:3b
  reasoning:                  # multi-step planning & recovery only
    - openai/gpt-oss-120b
    - qwen/qwen3.8-27b
    - llama-3.3-70b-versatile
    - ollama:llama3.2:3b

behavior:
  health_check_on_startup: true
  fallback_on: [timeout, 429, 5xx, malformed_json]
```

* **Startup Discovery:** `runner.py` queries Groq `GET /openai/v1/models` and Ollama `GET /api/tags`, prunes unavailable candidates from the live alias chains, and logs active selections to `/health` and HUD.
* **Provider Interface:** Single `complete(messages, tools, cancel_token)` abstraction with max 2 retries (exponential backoff), strict timeouts (`fast: 8s`, `reasoning: 20s`), and typed errors: `RATE_LIMITED`, `UNAVAILABLE`, `MALFORMED`, `TIMEOUT`.
* **RTX 3050 Local Tuning:** Ollama calls explicitly pass `num_ctx=4096` (prevents 32k/128k KV allocation), and docs/startup configure `OLLAMA_FLASH_ATTENTION=1` + `OLLAMA_KV_CACHE_TYPE=q8_0`. Never use thinking models (`qwen3.5:4b`) in real-time voice fallback.

### 4.2 Rate-Limit Circuit Breaker
* **Token Bucket:** Tracks per-alias RPM/TPM; requests over budget wait `<= 3s` or short-circuit to the next alias.
* **On `RATE_LIMITED` (HTTP 429):** Backoff `5s` → try next cloud alias in chain → if all cloud aliases exhausted, announce once (`"Switching to local mode"`) and run tuned Ollama with the reduced `<= 12` tool budget.
* **Hysteresis Recovery:** Stay in local mode until **3 consecutive** periodic/probe cloud successes to prevent rapid flapping; switch back silently.

### 4.3 Tier 1 Deterministic Fast-Path & Secret Hygiene
* `agent_brain._fast_path`: 0-ms, 0-LLM execution for `"stop"`, `"approve"`, `"deny"`, time/date, volume/mute, `"open <known app>"`, and saved macros.
* `guard.py`: Add `r"gsk_[A-Za-z0-9]{20,}"` to `guard._PATTERNS` so Groq keys are stripped from all logs, DB rows, and LLM context.

---

## 5. Voice Pipeline (100% Local Wake + VAD, Cloud Only After Wake)

Files: `voice_service.py`, `audio_prep.py`, `speaker_id.py`.

**Hard Privacy & Cost Rule:** Ambient room audio **never** leaves the laptop.

```text
Mic ─► Local Silero VAD ─► Local Wake Engine (openWakeWord / Porcupine "Hey Aarvi")
                                  │ wake fired
                                  ▼
                      Capture until end-of-speech (VAD silence >= 1.2s, max 12s)
                                  │
                                  ▼
                      STT: Groq whisper-large-v3-turbo ─(429/offline)─► local faster-whisper
                                  │
                                  ▼
                      Fast-path / Intent Gate ─► Skill Router ─► Agent Brain
```

* **Wake Detection:** Local engine (`openWakeWord` custom `"Hey Aarvi"` model or Porcupine). Removes the brittle `"RV"` text regex hack that false-triggers on `"are we"` / `"RV"`. (During S1 bring-up before a custom `.onnx` wake phrase is finalized, local VAD + local `faster-whisper` wake-only buffer keeps audio 100% on-device until wake fires.)
* **Half-Duplex & Barge-In (*Smart Guardian call*):**
  * **Headset / earbuds active:** Full-duplex barge-in. Any speech onset (`VAD` active) immediately ducks/pauses TTS playback (`< 100 ms`) to listen; if `"stop"` / `"cancel"` is detected, abort finishes `< 250 ms` total; otherwise resumes or processes the new command.
  * **Laptop speakers active (no headset):** Half-duplex by default (mic capture suspends during TTS so Aarvi doesn't wake herself, while `Win+Alt+M` / HUD Stop / `Ctrl+Shift+Q` remain instant hardware stops; optional loud near-field energy spike `> 0.03` triggers emergency pause). Avoids fragile custom Windows loopback AEC.
* **Audio Device Hot-Swap:** Voice loop refreshes Windows audio endpoints (`_resolve_mic`) on Windows `MMDevice` change events and capture errors, automatically preferring newly connected Bluetooth earbuds/USB mics without restarting `runner.py`.
* **Privacy & Controls:** Raw audio stays in RAM only and is discarded immediately after STT. Global mic mute toggle hotkey (`Win+Alt+M`) + visible HUD mic state indicator.
* **Follow-Up Window:** Short 15–20 s follow-up window after a reply ending in `"?"` (or active confirmation prompt), gated locally before any cloud call.

---

## 6. Cooperative Cancellation Architecture (`"Stop"` Is Real)

Files: `cancellation.py` (new), `voice_service.py`, `agent_brain.py`, `permissions.py`, `skills/browser.py`, `desktop_controller.py`, `mobile_controller.py`.

Every active command turn receives a shared `CancellationToken`:

```python
class CancellationToken:
    def cancel(self, reason: str = "user_stop"): ...
    def throw_if_cancelled(self): ...
    @property
    def is_cancelled(self) -> bool: ...
```

| Component | Behavior on `cancel()` |
|---|---|
| **TTS Playback** | Stop `pygame`/SAPI audio stream immediately, flush queue (**< 250 ms** to silence) |
| **LLM HTTP Requests** | Abort/close in-flight Groq/Ollama stream |
| **Agent Loop & Skills** | Check `throw_if_cancelled()` before every LLM step, tool call, and retry; kill spawned subprocesses; abort active Playwright page actions |
| **Desktop / Phone Bridge** | Halt input injection immediately — zero further taps, clicks, or keystrokes |
| **Pending Confirmations** | Invalidate all pending approvals for the cancelled turn immediately |
| **Background Loops / Macros** | Macro/rule runners check token on each iteration and exit cleanly |

* **Pre-Flight Irreversibility Checkpoint:** Actions that cannot be undone once sent (WhatsApp submit, Email SMTP send) re-check `token.throw_if_cancelled()` immediately *before* the final submit call.
* **Process Integrity:** `"Stop"` / `"Cancel"` / `"Shut up"` returns Aarvi to passive wake-only sleep; `Ctrl+Shift+Q` remains the emergency full-process kill switch.

---

## 7. Confirmation, Idempotency & Security Model

Files: `permissions.py`, `memory.py`, `tools_schema.py`.

* **Risk Tiers (Enforced by Router, Immutable by LLM):**
  * `read` / `low`: Auto-execute (`time`, `volume`, `open app`, `contacts_lookup`, `files_search`).
  * `medium`: Voice/dashboard yes/no confirmation (one retry on mishear).
  * `high` / `critical`: Voice/dashboard yes/no + spoken exact summary (e.g., *"Send WhatsApp to Rahul: 'I'll be 10 mins late'. Approve or deny?"*).
* **Idempotency & Expiry:**
  * Every side-effectful `high`/`medium` approval carries `idempotency_key` (e.g. `wa:<target>:<sha256_body>`) and `ttl_seconds` (`45s` voice / `120s` default).
  * Deduplicated for **24 hours** in SQLite (`approvals` table): a double-heard `"yes yes"` or retry can **never** send the same message twice.
  * Expired confirmations are marked `timeout` and never executed (`"Timed out — I didn't send it."`).
* **SQLite Locking Hygiene (`memory.py`):** Protect both reads and writes consistently under `_lock` across threads (voice, server, scheduler, watchers).

---

## 8. Interface Contracts & Playbook Skills

### 8.1 Tool Schema & Fixed Tiered Registry (`tools_schema.py`)
* **Fix Truncation Bug:** `select_tools_for_command(command, max_tools=12)` builds the tool list in strict priority order:
  1. `PINNED_CORE_TOOLS` (always present, never evicted): `memory_add_reminder`, `memory_add_task`, `memory_list_tasks`, `memory_recall`, `desktop_open_app`, `desktop_volume`, `contacts_lookup`.
  2. Active-skill tools (only for matched domain triggers).
  3. Relevance-ranked extra tools up to **`max_tools = 12`** total per LLM call.
* **Schema Format:** Each tool declares `name`, `description`, `risk`, `params` (with `required`, `maxLen` bounds), and optional `verification` hook name.

### 8.2 Skill Manifest & Playbooks (`skills/`)
Each skill module pairs Python handlers (`skills/<domain>.py`) with a lightweight manifest (`skills/<domain>.yaml` or metadata dict) + concise Markdown playbook (`skills/<domain>.md`, <40 lines):

```yaml
name: whatsapp
triggers: [send message, whatsapp, reply on whatsapp]
tools: [whatsapp_send, whatsapp_read_recent]
risk_defaults: { whatsapp_send: high, whatsapp_read_recent: read }
verification: required
fallback_path: adb   # desktop UIA -> ADB -> ask user
```

`agent_brain.py` injects *only* the active domain's playbook into the system prompt when triggered (progressive disclosure; 0 token overhead otherwise).

### 8.3 Phase 1 Skill Inventory
1. **Contacts (`skills/contacts.py` + `contacts.md`):**
   - SQLite `contacts` table (`id`, `name`, `aliases`, `phone`, `email`, `whatsapp_id`, `notes`, `updated_ts`).
   - Normalizes local 10-digit Indian numbers to `+91` by default (*Smart Guardian call*).
   - Tools: `contacts_lookup`, `contacts_add_or_update`, `contacts_import_csv`, `contacts_sync_phone` (uses `PhoneBridge`).
2. **WhatsApp (`skills/whatsapp.py` + `whatsapp.md`):**
   - Supports **1:1 contacts and group chats**.
   - **Desktop UIA (best-effort primary on PC):** Focuses `WhatsApp.Root.exe`, searches contact/group name, verifies active chat header matches target via `pywinauto` UIA, checks cancellation token + high-risk approval + idempotency key, sends, and verifies message bubble appears. Marked best-effort with selector health check (if a WhatsApp update breaks UIA, marks skill degraded and falls back to `PhoneBridge`).
   - **Phone fallback (1:1):** `PhoneBridge` opens `https://wa.me/<E164>?text=...` + UIAutomator/Accessibility send tap.
3. **Email (`skills/email.py` + `email.md`):**
   - Supports **both Gmail and Outlook** (optional `account` selector).
   - **Gmail:** Silent background IMAP/SMTP via App Password stored encrypted in `vault.py` (`data/vault.json`), with persistent Playwright Chromium (`mail.google.com`) fallback.
   - **Outlook (*Smart Guardian call*):** Because Microsoft retired basic-password IMAP/SMTP and work/school tenants often block unverified OAuth apps, Outlook uses **already-logged-in Outlook Desktop UIA (`pywinauto` supporting Classic & New Outlook) + persistent Playwright Chromium (`outlook.live.com` / `outlook.office.com`)** as primary, with optional Graph/XOAUTH2 (`OUTLOOK_CLIENT_ID` in `.env`) if configured later.
   - Tools: `email_configure`, `email_list_unread`, `email_read`, `email_search` (all read outputs filtered via `guard.filter_untrusted + redact`), `email_send` (`high` risk + idempotency).
4. **Files & Docs (`skills/files.py` + `files.md`):**
   - Path-jailed to user folders (`Desktop`, `Documents`, `Downloads`, workspace; blocks `C:\Windows`, `Program Files`, `.env`, `data/.master.key`, `data/vault.json`).
   - Tools: `files_search`, `files_read` (`.txt`, `.md`, `.csv`, `.json`, `.log`, `.pdf`), `files_write`, `files_move`, `files_trash` (Recycle Bin via `send2trash`, `high` risk), `files_organize_downloads`.
5. **Media & System (`skills/media.py`):**
   - `media_control` (`play_pause`, `next`, `prev`), `system_brightness`, `system_lock_screen`.

### 8.4 Unified `PhoneBridge` Interface & Phase 1 ADB Hardening
Files: `mobile_controller.py`, `event_bus.py`.

* **Abstraction:** Define `PhoneBridge` protocol (`get_state`, `read_notifications`, `read_screen_text`, `tap_by_text`, `tap_by_id`, `open_app`, `open_sms_composer`, `open_dialer`, `sync_contacts`, `wake_and_unlock`) with two implementations:
  1. `AdbBridge` (Phase 1): Auto-discovers USB or Wi-Fi `adb devices -l`, supports `adb tcpip 5555` Wi-Fi setup, runs a `< 10s` reconnect watchdog (`adb start-server` + `adb connect`) when drops occur.
  2. `CompanionBridge` (Phase 2): Routes identical calls over `/mobile/ws`. If the phone is locked during a UI action, `CompanionBridge` fails fast (`"Phone is locked — unlock to continue"`) or falls back to `AdbBridge.wake_and_unlock` only when ADB + `PHONE_PIN` are available.

---

## 9. Phase 2 Architecture — Approach C Lightweight Android Companion App

### 9.1 Packaging & CI Build Toolchain
* Native **Kotlin** app (`android-companion/`), Android 10+ (API 29+), **~5–15 MB APK**, zero embedded ML models.
* **CI Pipeline (`.github/workflows/android-companion.yml`):** Builds APK under **JDK 17 + Android SDK** (avoiding host JDK 25 incompatibility); signing keystore stored exclusively in **GitHub Secrets**, never in repo.

### 9.2 Laptop ↔ Android WebSocket Protocol (`/mobile/ws`)
* **Network Scope:** Cleartext `ws://` permitted via `network_security_config.xml` **strictly** for RFC1918 LAN (`192.168.0.0/16`, `10.0.0.0/8`, `172.16.0.0/12`) and Tailscale CGNAT (`100.64.0.0/10`); `wss://` via `tailscale serve` supported. Server refuses to bind non-loopback (`SERVER_HOST != 127.0.0.1`) without `JARVIS_API_TOKEN`.
* **Auth & Pairing:** QR code / 6-digit pairing token on first connect → server issues rotatable session token stored in Android `EncryptedSharedPreferences` (Android Keystore-backed).
* **Envelope:** `{ "id": "<uuid>", "type": "...", "payload": {...}, "ack_required": true }`.
  * Message types: `ping`, `pong`, `notify_stream`, `ui_dump`, `tap_text`, `open_app`, `sms_compose`, `dial_open`, `contact_sync`, `voice_audio`, `voice_reply`, `approval_request`, `approval_response`, `ack`, `error`.
  * `ack_required` messages expect `ack`/`error` within `5s` (1 retry, then surface failure).
* **Remote Voice & Approvals (*Smart Guardian call*):**
  * **Single transport (`/mobile/ws`):** Remote voice uses `voice_audio` over `/mobile/ws` (no separate `/agent/voice` endpoint). Laptop returns `voice_reply` (`{ "text": "...", "tts_mp3_b64": "..." }` via `edge-tts`, falling back to Android local `TextToSpeech` if offline).
  * **Remote approvals:** When a phone turn triggers a `high`/`critical` action, `permissions.request_approval()` sends `approval_request` over `/mobile/ws` so the Android Companion shows a high-priority notification with **Approve / Deny** actions (plus voice/dashboard/Telegram).
* **Reconnect:** Client exponential backoff (`1s → 2s → 4s → max 30s`); server treats `60s` missed heartbeat as disconnected and falls back to `AdbBridge` if USB/Wi-Fi ADB is present.

### 9.3 Android Permission Matrix (Aligned with Pre-Filled SMS/Dialer Choice)

| Capability | Permission / Mechanism | Notes |
|---|---|---|
| **Contacts sync** | `READ_CONTACTS` | Runtime prompt on first sync |
| **SMS & Calls** | `ACTION_SENDTO` / `ACTION_DIAL` intents | Pre-fills composer after laptop approval and waits for final user tap (no fragile OEM Accessibility auto-tap on Dialer/Messages) |
| **Live notifications** | `NotificationListenerService` | User enables once in Android Settings |
| **UI tree & taps** | `AccessibilityService` | Replaces fragile wireless ADB |
| **Always-on bridge** | Foreground service + `RECEIVE_BOOT_COMPLETED` | Requests Doze battery-optimization exemption |
| **Remote voice** | `RECORD_AUDIO` | Push-to-talk / Quick Settings tile streams `voice_audio` over `/mobile/ws` |
| **Token storage** | `EncryptedSharedPreferences` | Master key in Android Keystore |

---

## 10. Recovery & Degradation Matrix

| Event | System Behavior |
|---|---|
| **Groq `429` / timeout** | Circuit breaker §4.2 → fallback alias → tuned Ollama (`<= 12` tools) + one-time spoken notice |
| **Wi-Fi drop** | Phone skills queue/retry or fall back to USB `AdbBridge`; laptop stays operational locally |
| **ADB disconnect** | Watchdog runs `adb start-server` + reconnects within `< 10s` |
| **Laptop sleep/resume** | Re-initialize audio input stream + re-run model endpoint health check |
| **Ollama OOM / missing model** | Verify `ollama list` at startup; fall back to cloud-only with HUD warning |
| **WhatsApp Desktop UIA breaks** | Selector health check fails → mark desktop path degraded → offer ADB/phone path |
| **`"Stop"` or approval timeout** | Token cancelled / approval expired → zero further actions, user notified |

---

## 11. Security & Secrets Hygiene (Slice S0)

* Rotate exposed Groq API key in Groq Console; store new key only in gitignored `.env`.
* Add `.github/workflows/ci.yml` running `pytest`, lint, and **`gitleaks`** secret scanning on PRs/pushes.
* Use feature branches + PR flow instead of direct pushes to `main` once implementation begins.

---

## 12. Build Order (Demoable Slices)

> **Gate:** No slice starts until the previous slice passes its verification criteria.

| Slice | Scope | Demo Gate |
|---|---|---|
| **S0 — Hygiene** | Rotate Groq key, `gitleaks` + `pytest` CI workflow, branch protection/PR workflow | CI passes green with zero secret findings |
| **S1 — Voice & Stop** | Local VAD + local wake (`"Hey Aarvi"`), Groq STT + local fallback, half-duplex + hot-swap, `CancellationToken` (`"Stop"`), fast-paths, `models.yaml` + circuit breaker | `"Hey Aarvi"` wakes; `"Stop"` halts TTS + task in `< 250 ms` |
| **S2 — Router & Safety** | Fix `tools_schema.py` truncation (`PINNED_CORE_TOOLS`, `<= 12` budget), approval + 24h idempotency store, first E2E skill with verification | 100 randomized routing tests drop 0 core tools; double-`"yes"` sends once |
| **S3 — Playbook Skills** | Contacts (`+91`), WhatsApp (Desktop UIA 1:1/group + fallback), Email (Gmail + Outlook hybrid), Files/Docs (`send2trash`), Media | Each skill passes 1 E2E test + post-action verification |
| **S4 — ADB Hardening** | `PhoneBridge` (`AdbBridge`), `adb tcpip 5555` + `< 10s` reconnect watchdog, `mobile_dial` / `mobile_open_sms` / `contacts_sync_phone` | Phone reconnects `< 10s` after Wi-Fi toggle; notifications triage cleanly |
| **S5 — Android Companion** | Kotlin app skeleton, `/mobile/ws`, QR/token pairing, NotificationListener, AccessibilityService, Contacts/SMS/Dialer intents, GitHub Actions JDK 17 APK build | APK installs on phone, pairs over LAN, opens SMS composer & streams notifications |
| **S6 — Remote & Hardening** | Tailscale `ws://`/`wss://`, token rotation, Doze exemption UX, WAV replay CI suite | Remote voice command from phone executes laptop task over Tailscale |

---

## 13. Acceptance Criteria (Definition of Done)

| # | Criterion | Target |
|---|---|---|
| 1 | `"Hey Aarvi, stop"` (headset barge-in) or Stop hotkey mid-TTS / mid-task | Silence & zero further tool steps in **< 250 ms** |
| 2 | Wake → first response token | **< 800 ms** (Groq), **< 2.5 s** (tuned local Ollama) |
| 3 | Wake detection @ 1 m (quiet room, WAV replay) | **>= 90%** recall |
| 4 | False wakes on ambient TV/chatter | **< 1 / hour** |
| 5 | Fast-path commands (volume / time / open app) | **< 50 ms**, 0 LLM calls |
| 6 | Double-`"yes"` on pending confirmation | Exactly **1** execution (`idempotency_key`) |
| 7 | Tool router across 100 randomized requests | **0** pinned core-tool drops (`<= 12` tools/turn) |
| 8 | Groq `429` / offline | Seamless failover to Ollama + 1 spoken notice; auto-recovers after 3 successes |
| 9 | ADB reconnect after Wi-Fi toggle | **< 10 s** |
| 10 | Every S3 skill | 1 automated E2E/mocked test + post-action verification check |
| 11 | Secrets hygiene | `gitleaks` CI clean; 0 `gsk_`/`sk-`/`AIza` strings in `data/` logs |

---

## 14. Left to the Builder

- Exact PDF library (`pypdf` vs `pymupdf`) and `send2trash` dependency in `requirements.txt`.
- Specific `openWakeWord` custom phrase training parameters vs local VAD+whisper transitional wake guard in S1.
- Kotlin Gradle libraries (OkHttp WebSocket, Kotlinx Serialization, ZXing/MLKit QR scanner) and Android Companion UI layout.
