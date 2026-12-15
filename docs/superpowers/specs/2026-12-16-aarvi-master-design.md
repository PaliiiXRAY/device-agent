# Aarvi — Master Device Assistant Architecture & Design Spec

**Date:** 2026-12-16  
**Status:** Draft (pending user approval)  
**Scope:** Phase 1 (Laptop Core, Voice & Interruptibility, Antigravity-Style Playbook Skills, Hardened ADB) + Phase 2 (Approach C Lightweight Android Companion App)

---

## 1. Intent & Why

Turn the existing `device-agent` codebase into **Aarvi**—an always-on, interruptible, cross-device personal assistant spanning a Windows laptop and an Android phone. Instead of acting like a fragile single-turn script driven by a slow local 3B model, Aarvi combines a **$0 hybrid brain** (Groq Cloud primary + tuned RTX 3050 Ollama fallback), **playbook-driven modular skills** (inspired by Antigravity skills), **closed-loop action verification**, and a **unified laptop + Android execution layer**.

---

## 2. Goals, Non-Goals, Anti-Goals & Constraints

### Goals
1. **Reliable Voice & True Interruptibility:** Wake naturally on `"Hey Aarvi"` / `"Come on Aarvi"` (plus `"RV"` phonetic catch), capture full multi-clause thoughts without chopping mid-sentence, filter out ambient/non-directed room speech, and halt immediately on `"Stop"`.
2. **$0 Fast & Capable Brain:** Use the configured Groq free tier for fast Whisper STT and strong tool-calling inference, with tuned local Ollama on the laptop GPU as automatic offline/rate-limit fallback and deterministic 0-ms fast-paths for routine actions.
3. **Master-Level Laptop & Messaging Skills:** Reliable Contacts, WhatsApp, Email, File/Document handling, Media/Window control, Browser automation, and scheduled/event-driven workflows—with post-action verification.
4. **Unified Android Integration (Two Phases):** Harden ADB control immediately (Phase 1), then layer a tiny (~5–15 MB) native Kotlin Android companion app on top of the same device-bridge interface (Phase 2) so phone control survives Wi-Fi/ADB resets and works remotely.

### Non-Goals
- Running 8B–70B models locally on 4 GB VRAM via CPU spilling or AirLLM.
- Replacing Windows Shell/Explorer or rooting/MDM-locking the Android phone.
- Bypassing platform anti-bot checks, CAPTCHAs, or 2FA prompts automatically.

### Anti-Goals (Failure Modes to Prevent)
- **Never** send WhatsApp messages, emails, SMS, or delete files silently without explicit user confirmation/approval.
- **Never** let `"Stop"` only clear a chat timer while a background loop keeps clicking or speaking.
- **Never** overload local/small models with 80–100 raw tools at once or silently drop core tools like `memory_add_reminder` due to naive list truncation.
- **Never** commit secrets (`.env`, `data/.master.key`, `data/vault.json`) or leak API keys (`gsk_`, `AIza`, `sk-`) into logs, memory, or LLM context.

### Environment & Hardware Constraints
- **Host OS:** Windows 11 (`c:\Users\palla\.zcode\workspace\default\device-agent`).
- **GPU / RAM:** NVIDIA GeForce RTX 3050 Laptop GPU (**4 GB VRAM**, ~3.6 GB free under desktop load) + **16 GB system RAM**.
- **Pre-installed Local Assets:** `adb.exe` (`C:\Apps\platform-tools\adb.exe`, v36.0.0), WhatsApp Desktop (`WhatsApp.Root.exe`), Ollama (`llama3.2:3b`, `qwen3.5:4b`).
- **Microphone Acoustic Limit:** Built-in DMIC array measures ~7 dB SNR (`docs/MIC-INVESTIGATION.md`); cloud Whisper + auto-switching to Bluetooth/USB headsets when connected are essential.
- **Zero Paid API Budget:** Must operate at `$0` using Groq Free Tier (`GROQ_API_KEY` in gitignored `.env`) + local Ollama fallback.

---

## 3. Approaches Considered & Chosen Path

| Approach | Summary | Trade-offs | Decision |
|---|---|---|---|
| **A. Laptop + Skills + Hardened ADB Only** | Keep all phone access strictly over `adb.exe` | Fastest to ship; breaks when Android Wireless Debugging resets or away from home Wi-Fi | Included as **Phase 1** |
| **B. Approach A + `openWakeWord` Engine** | Replace Whisper wake polling with custom trained `"Aarvi"` neural wake model | Lower idle CPU, fewer false triggers; requires custom wake-word dataset/tuning upfront | Deferred (optional add-on later) |
| **C. Laptop Core + Lightweight Android Companion App** | Phase 1 laptop core + ~5–15 MB Kotlin Android bridge over WebSocket/Tailscale | Best cross-device experience (SMS, Contacts, live notifications, remote voice); requires building a small Android APK | **Selected** (Phased: Core/ADB in Phase 1, Companion APK in Phase 2) |

---

## 4. Phase 1 Architecture — Laptop Core, Voice, Playbook Skills & Hardened ADB

### 4.1 Hybrid 3-Tier Brain & RTX 3050 Local Tuning
Files touched: `config.py`, `agent_brain.py`, `guard.py`, `runner.py`.

1. **Tier 1 — 0-ms Deterministic Fast-Path (`agent_brain._fast_path`):**
   - Handles instant intents with zero LLM latency: `"stop"` / `"cancel"` / `"shut up"`, `"approve"` / `"deny"`, time/date, volume (`"volume 40"`, `"mute"`), `"open <known app>"`, and saved zero-token macros.
2. **Tier 2 — Groq Primary Brain (Fixing Stale Model IDs):**
   - Live query of the active Groq account shows `llama-3.3-70b-versatile` and `llama-3.1-8b-instant` are **not** present on the endpoint; available models include `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`, and `whisper-large-v3-turbo`.
   - **Routing rule:**
     - `GROQ_FAST_MODEL` (default `openai/gpt-oss-20b`): transcript structuralizer, ambient-vs-directed intent gate, short/single-intent commands, and planning.
     - `GROQ_MODEL` (default `openai/gpt-oss-120b`, configurable in `.env`): multi-step reasoning, tool chaining, and recovery.
3. **Tier 3 — Tuned Local Ollama Fallback (4 GB RTX 3050):**
   - Triggered automatically when offline or if Groq returns `429` / network error.
   - Use a non-thinking ~2–2.5 GB model (`llama3.2:3b` or `qwen2.5:3b`—never `qwen3.5:4b` thinking mode in real-time voice) so weights + KV cache stay 100% inside the 4 GB VRAM without CPU spill.
   - Pass explicit Ollama runtime options on local calls: `num_ctx=4096` (prevents 32k/128k default KV allocation) and document/export `OLLAMA_FLASH_ATTENTION=1` + `OLLAMA_KV_CACHE_TYPE=q8_0` in startup/setup docs.
   - `runner.py` performs a non-fatal Ollama health check at startup and surfaces status to `/health` and the HUD.
4. **Secret Redaction Update (`guard.py`):**
   - Add Groq key pattern `r"gsk_[A-Za-z0-9]{20,}"` to `guard._PATTERNS` so Groq keys are always redacted from logs, memory, and tool outputs.

### 4.2 Voice Pipeline, Wake Words, Smart Gating & Real `"Stop"`
Files touched: `voice_service.py`, `agent_brain.py`, `permissions.py`, `skills/browser.py`, `desktop_controller.py`.

1. **Identity & Wake Words:**
   - Default `ASSISTANT_NAME=aarvi`; default `WAKE_WORDS` includes `aarvi`, `hey aarvi`, `come on aarvi`, `ok aarvi`, `aarbi`, `hey aarbi`, `rv`, `hey rv`, `come on rv`.
   - Keep `_structuralize_transcript` phonetic normalization mapping `"rv"` / `"are we"` / `"our v"` / `"arvi"` cleanly to `aarvi`.
2. **Real `"Stop"` & Cooperative Cancellation:**
   - Introduce a lightweight cancellation registry (`CancellationToken` / `threading.Event` per active run) in `agent_brain.py`:
     - When the user says `"stop"`, `"aarvi stop"`, `"cancel"`, or `"shut up"` (via voice, HUD, or `/agent/stop` API):
       1. `voice_service.stop_speaking()` cuts TTS playback immediately.
       2. The active run's cancel event is set immediately (`agent_brain.cancel_active()`).
       3. `agent_brain.run_agent` checks the cancel event before every LLM call, before every tool call, and inside `permissions.request_approval()` polling (aborting pending approval cleanly as cancelled).
       4. `voice_service` resets `_last_cmd = 0` (exits follow-up mode) and enters passive wake-only sleep without killing the process (`Ctrl+Shift+Q` remains emergency full-process exit).
     - Speak a crisp confirmation only if not silenced (`"Stopped."` when a task was aborted; silent if TTS itself was interrupted by `"shut up"`).
3. **Better Sentence Capture & Audio Device Hot-Preference:**
   - Increase trailing silence endpoint from `quiet >= 2` (1.0 s) to `quiet >= 3` (1.5 s) and max utterance window from `8.0 s` to `12.0 s` so natural multi-clause commands aren't chopped mid-thought.
   - Periodically re-check or refresh `_resolve_mic` when a capture error occurs or every N minutes when idle so plugging in USB/connecting Bluetooth earbuds switches automatically without restarting `runner.py`.
   - Primary STT: Groq `whisper-large-v3-turbo` (`STT_PROVIDER=auto`); fallback: local `faster-whisper`.
4. **Always-On Directed-Speech Intent Gate:**
   - During the 20-second follow-up window (when no wake word was spoken in the new utterance), pass the transcript through a fast gate before `run_agent`:
     - Fast rules reject obvious fragments/side remarks (`_is_ambient_chatter`).
     - If uncertain (e.g., >3 words without a clear command verb or addressed to someone else), run a single zero-tool classification check on `GROQ_FAST_MODEL` (or local Ollama if offline) returning `DIRECTED` vs `AMBIENT` (`max_tokens=10`, ~150 ms). Only `DIRECTED` utterances trigger tools/speech.

### 4.3 Antigravity-Style Playbook Skills & Fixed Tool Router
Files touched: `tools_schema.py`, `skills/__init__.py`, `agent_brain.py`, plus new `skills/*.py` and `skills/*.md` files.

1. **Fix Tool-Router Truncation Bug (`tools_schema.py`):**
   - Current bug: `select_tools_for_command` places matched domain tools *before* `CORE_TOOLS` and slices `[:24]`. When `"leetcode"` triggers 17 DSA tools, `memory_add_reminder` (#8 in `CORE_TOOLS`) lands at index 25 and is silently dropped.
   - **Fix:** Split `CORE_TOOLS` into:
     - `PINNED_CORE_TOOLS` (~8 essential tools always included first: `memory_add_reminder`, `memory_add_task`, `memory_list_tasks`, `memory_recall`, `desktop_open_app`, `desktop_volume`, `contacts_lookup`, `web_search`).
     - Matched domain tools next (filtered to triggered domain(s)).
     - Remaining core tools if space remains, capped tightly at `max_tools=16` (lower token overhead = faster Groq & faster RTX 3050 Ollama).
2. **Playbook Skills (`skills/<domain>.md` + `skills/<domain>.py`):**
   - Extend `skills/__init__.py` so any skill module can optionally pair a concise Markdown playbook (`skills/<domain>.md`, <40 lines) describing:
     - Preferred tool order (e.g., Contacts lookup → WhatsApp Desktop → ADB fallback).
     - Required verification steps (e.g., confirm recipient + text before sending; read back UI/result to verify delivery).
     - Edge-case recovery rules.
   - When `select_tools_for_command` activates a domain, `agent_brain.py` injects *only that active domain's playbook* into the system prompt (progressive disclosure, keeping unused skills at 0 tokens).
3. **Closed-Loop Verification & Self-Healing (`agent_brain.py`):**
   - For state-changing UI/browser/mobile tools (`desktop_click_by_name`, `desktop_type`, `browser_click_text`, `mobile_tap_by_text`), playbooks instruct Aarvi to verify state change (e.g., `desktop_list_ui` / `mobile_read_screen_text` / `browser_scrape`) before claiming success, and retry via alternate path on mismatch.
4. **New & Upgraded Phase 1 Skill Modules:**
   - **`skills/contacts.py` + `contacts.md`:**
     - New `contacts` table in `jarvis.db` (`id`, `name`, `aliases`, `phone`, `email`, `whatsapp_id`, `notes`, `updated_ts`).
     - Tools: `contacts_add_or_update` (risk `low`), `contacts_lookup` (fuzzy match on name/alias, risk `read`), `contacts_import_csv` (risk `low`), `contacts_sync_adb` (reads Android contacts via `adb shell content query --uri content://com.android.contacts/data/phones`, risk `medium`).
   - **`skills/whatsapp.py` + `whatsapp.md`:**
     - Supports **both 1-on-1 contacts and WhatsApp group chats**.
     - Resolves target via `contacts_lookup` first (normalizing local 10-digit numbers with default country code `+91` — *Smart Guardian call*). If not in contacts (e.g., a group chat name like `"College Friends"`), passes the exact target name to WhatsApp Desktop search.
     - **Desktop path (preferred when PC is active):** Focuses installed WhatsApp Desktop (`WhatsApp.Root.exe`) via `pywinauto` UIA, searches the target contact/group in the chat search bar, selects the matching conversation, **verifies the active chat header matches the target**, and types/sends only after `high`-risk approval (confirming recipient/group + exact message text). For known 1-on-1 phone numbers, `whatsapp://send?phone=<E164>&text=<encoded>` may be used as a fast direct fallback.
     - **Phone fallback (1-on-1):** Opens `https://wa.me/<E164>?text=...` via ADB intent + UIAutomator send tap.
     - Tools: `whatsapp_send` (risk `high`), `whatsapp_read_recent` (reads recent WhatsApp notifications/desktop UI filtered through `guard.filter_untrusted`, risk `read`).
   - **`skills/email.py` + `email.md`:**
     - Supports **both Gmail and Outlook** (single or multi-account via optional `account` selector).
     - **Two-mode design (covers both already-logged-in sessions and silent background summaries):**
       1. *Already-logged-in laptop session (zero extra passwords):* Uses Aarvi's persistent authenticated Chromium profile (`data/browser-profile`, where the user signs into Gmail/Outlook once) or installed Outlook Desktop UIA (`pywinauto`) for reading and composing. Note: Aarvi's Playwright profile is separate from the user's main Chrome/Edge profile until signed in once or configured.
       2. *Silent background mode (for scheduled briefings without opening windows):* Supports IMAP/SMTP credentials (e.g., Gmail App Password) and/or Outlook OAuth2 device-code tokens stored encrypted in `vault.py` (`data/vault.json`).
     - Tools: `email_configure` (stores IMAP/SMTP or OAuth2 profile in vault, risk `medium`), `email_list_unread` (risk `read`, `guard.filter_untrusted`), `email_read` (risk `read`, `guard.filter_untrusted + redact`), `email_search` (risk `read`), `email_send` (risk `high` requiring approval).
   - **`skills/files.py` + `files.md`:**
     - Safe filesystem tools constrained to user directories (`Desktop`, `Documents`, `Downloads`, workspace, etc.; blocks `C:\Windows`, `Program Files`, and `.env` / `data/.master.key` / `data/vault.json`).
     - Tools: `files_search` (glob/name search, risk `read`), `files_read` (reads `.txt`, `.md`, `.json`, `.csv`, `.log`, and `.pdf` via `pypdf`, risk `read`), `files_write` (risk `medium`), `files_move` (risk `medium`), `files_trash` (moves to Recycle Bin via `send2trash`, risk `high`), `files_organize_downloads` (groups by extension/date with preview, risk `medium`).
   - **`skills/media.py`:**
     - Tools: `media_control` (`play_pause`, `next`, `prev`, `stop` via media keyevents, risk `low`), `system_brightness` (WMI brightness get/set on laptop display, risk `low`), `system_lock_screen` (`LockWorkStation`, risk `medium`).
   - **SQLite Concurrency Hygiene (`memory.py`):**
     - Ensure `memory.py` acquires `_lock` on shared read/write helpers cleanly so voice, server, scheduler, and watchers never hit cross-thread lock races.

### 4.4 Hardened ADB Bridge (Phase 1 Phone Control)
Files touched: `mobile_controller.py`, `event_bus.py`.

- **Auto-Discovery & Reconnect:** `ensure_connected()` checks `adb devices -l` first (picks active USB or already-connected Wi-Fi device automatically even when `ADB_HOST` is blank), then falls back to `adb connect <ADB_HOST>` if configured.
- **New Phase 1 ADB Tools:**
  - `mobile_call(number_or_contact)` (`am start -a android.intent.action.DIAL` or `CALL` after contacts lookup, risk `high`).
  - `mobile_open_sms(number_or_contact, text)` (`am start -a android.intent.action.SENDTO -d smsto:...`, risk `high`).
  - `mobile_list_devices()` (lists connected USB/Wi-Fi ADB devices + battery + foreground app, risk `read`).
- **Event Bus Resilience:** `event_bus` tracks `adb_connected` transitions using the improved `ensure_connected()` / `adb devices` check so USB-connected phones work out of the box without hardcoding a static Wi-Fi IP.

---

## 5. Phase 2 Architecture — Approach C Lightweight Android Companion App

### 5.1 Goals, Footprint & Build Toolchain
- Build a minimal native **Kotlin** Android app (`android-companion/`) targeting **Android 10+ (API 29+)**, **~5–15 MB APK**, containing **no local AI/ML models**.
- All intelligence, memory, and skill orchestration remain on the laptop (`server.py` + `agent_brain.py`).
- **Build Toolchain Plan (*Smart Guardian call*):** Because the laptop currently has JDK 25 and no Android SDK (`ANDROID_HOME` unset), include a **GitHub Actions CI workflow** (`.github/workflows/android-companion.yml` pinned to JDK 17 + Android SDK) to build debug/release APKs reliably in the cloud, plus optional local JDK 17 + Android SDK CLI setup instructions so the user's system Java 25 doesn't break Gradle/AGP 8.x.
- Phase 1 and Phase 2 will be planned together in the implementation plan so the laptop WebSocket endpoint (`/mobile/ws`) and companion app ship cleanly as one cohesive system.

### 5.2 Unified Phone Transport Adapter (`mobile_controller.py` + `server.py`)
Refactor `mobile_controller.py` behind a clean transport boundary:
- **Primary Transport (*Smart Guardian call*):** Persistent WebSocket (`/mobile/ws` on FastAPI `server.py`) connected from the Android Companion App exclusively over **home LAN or Tailscale** (`100.64.0.0/10`, WireGuard-encrypted mesh, zero public port-forwarding). Android `network_security_config.xml` restricts cleartext `ws://` strictly to RFC1918 LAN and Tailscale CGNAT ranges (or uses `wss://` if `tailscale serve` is enabled).
- **Fallback Transport:** Existing `adb.exe` bridge (USB/Wi-Fi) if the companion app is disconnected.
- Existing tool names (`mobile_read_notifications`, `mobile_tap_by_text`, `mobile_read_screen_text`, `mobile_open_app`, `contacts_sync_adb`, etc.) stay identical for `agent_brain`—they transparently route through the companion WebSocket when online.

### 5.3 Companion App Components (Android)
1. **Foreground Bridge Service (`AarviBridgeService`):**
   - Maintains authenticated WebSocket connection (`JARVIS_API_TOKEN` + per-device pairing secret exchanged via QR code or 6-digit code in the web dashboard) with exponential backoff + heartbeat.
2. **Notification Listener (`NotificationListenerService`):**
   - Streams incoming notifications in real time to laptop `/mobile/ws` (`event: "notification"`), enabling instant `event_bus` rules and smart voice announcements without polling `dumpsys`.
3. **Accessibility Bridge (`AccessibilityService`):**
   - Reads live UI node hierarchy and executes tap/type/scroll/back/home **without needing ADB Wireless Debugging** (survives phone reboots and works away from home).
4. **Contacts, SMS & Dialer Integration:**
   - Queries `ContactsContract` for instant sync to `jarvis.db`.
   - After laptop-side `high`-risk approval, opens pre-filled Android SMS (`ACTION_SENDTO`) and Dialer (`ACTION_DIAL`) composers on the phone for final confirmation—avoiding dangerous `SEND_SMS`/`CALL_PHONE` runtime permissions and Android 13+ sideloaded "Restricted Settings" blocks.
5. **Remote Voice Client ("Aarvi Anywhere"):**
   - Quick Settings tile / home widget / push-to-talk button records speech → sends audio over WebSocket to laptop `/agent/voice` → laptop runs Groq Whisper + `agent_brain.run_agent` → sends text + optional TTS audio clip back to phone speaker/earbuds.

### 5.4 Security Model (Phase 2)
- Server binds `127.0.0.1` by default; when enabling remote phone access over LAN/Tailscale (`SERVER_HOST=0.0.0.0` or Tailscale interface IP), `JARVIS_API_TOKEN` + per-device HMAC/bearer pairing token is **mandatory** (fail-closed startup refusal if `SERVER_HOST != 127.0.0.1` and `JARVIS_API_TOKEN` is empty).
- Origin checks and `guard.filter_untrusted` + `guard.redact` apply to every message/notification payload arriving from the phone before entering LLM context.
- Every sensitive phone action (`sms_draft`, `call_dial`, `whatsapp_send`) still goes through `permissions.request_approval` (approvable from dashboard, laptop voice, Telegram, or a push notification on the companion app).

---

## 6. Verification & Testing Plan

- **Unit & Integration Tests (`pytest` under `tests/`):**
  - Tool router tests proving `PINNED_CORE_TOOLS` (`memory_add_reminder`, etc.) are never evicted when domain keywords (`leetcode`, `whatsapp`, `email`, `files`) match.
  - Cooperative cancellation tests proving `"stop"` / `cancel_active()` aborts `run_agent`, `permissions.request_approval`, and `voice_service.speak` within <200 ms.
  - `guard.redact` tests for `gsk_` keys and untrusted email/notification injection filtering.
  - Contacts, Email (mocked SMTP/IMAP), Files (path-jail & `send2trash` safety), and WhatsApp (mocked UIA/ADB) unit tests.
  - Companion WebSocket auth/origin/fail-closed tests on `server.py`.
- **Android Companion (Phase 2):** Kotlin unit tests for message protocol + manual verification on physical Android device over Wi-Fi and Tailscale.

---

## 7. Left to the Builder

The implementation plan and builder may decide:
- Exact PDF extraction library (`pypdf` vs `pymupdf`) and `send2trash` package addition in `requirements.txt`.
- Exact confidence/prompt phrasing for the `DIRECTED` vs `AMBIENT` intent gate.
- Kotlin Gradle dependencies (e.g., OkHttp WebSocket + Kotlinx Serialization) and UI styling of the Android Companion settings screen.
