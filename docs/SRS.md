# Software Requirements Specification — Aarvi / JARVIS Device Agent

**Version:** 1.0
**Status:** Derived from source audit, 2026-10-27
**Scope:** `device-agent` repository (Python 3.13, Windows-first)

---

## 0. Purpose & Overview

Aarvi (codename JARVIS) is a **local-first voice + chat assistant** that runs on a
single Windows machine. It listens for a wake word, transcribes speech to text,
routes the utterance through a local LLM (Ollama, `llama3.2:3b`) that plans and
executes tool calls, and speaks the result back. It exposes four additional
surfaces — HTTP API, WebSocket HUD, dashboard web page, and Telegram — that all
share one agent brain.

The system's distinguishing design goal is **proactivity**: it is meant to
surface reminders, DSA review nags, and pending approvals on its own, rather
than only answering when spoken to.

A secondary, unusually large subsystem is the **DSA Learning OS** — a
spaced-repetition coding-practice tutor with a C++ sandbox and execution tracer.

### 0.1 Glossary

| Term | Meaning |
|---|---|
| **Channel** | One of `voice`, `api`, `dashboard`, `telegram`, `desktop` — identifies the calling surface and controls history depth, budgets, and approvals |
| **Plan** | A model-generated sequence of tool calls produced before execution begins |
| **Skill** | A plugin module under `skills/` that registers tools at import time |
| **Risk level** | `read` < `low` < `medium` < `high` < `critical` — determines whether a tool needs approval |
| **DSA** | Data Structures & Algorithms — the learning subsystem |
| **Session** | A contiguous interaction window with an id in `sessions` table |
| **Step** | One LLM round-trip in the plan→execute loop |

---

## 1. External Interfaces

| Interface | Transport | Config | Notes |
|---|---|---|---|
| LLM primary | OpenAI-compatible HTTP | `.env` `LLM_PROVIDER=openai`, `OPENAI_BASE_URL=http://localhost:11434/v1` | Local Ollama in OpenAI mode |
| LLM fallback | Ollama native HTTP | port `11434`, `OLLAMA_MODEL` | Used only when primary raises |
| Embeddings | OpenAI `/embeddings` | `EMBEDDING_MODEL=text-embedding-3-small` | **Not available locally** — falls back to keyword hashing |
| Vision | OpenAI chat | `VISION_MODEL=gpt-4o` | **Unreachable locally** |
| STT | `faster-whisper` | local model, `STT_*` env | CPU int8 |
| TTS | `pyttsx3` (SAPI5) | — | Windows native |
| Wake word | local VAD + keyword | `WAKE_WORD` (default `jarvis`) | |
| HTTP API | FastAPI | `127.0.0.1:8000` | |
| HUD | WebSocket `/ws/hud` | same server | Pushes `hud` events |
| Telegram | polling | `TELEGRAM_TOKEN` | Optional |
| ADB | subprocess | `ADB_PATH` | Android tool surface |
| C++ compiler | subprocess | `g++` / `JARVIS_GXX` | DSA sandbox |

### 1.1 Non-goals

- Multi-user / multi-tenant operation
- Non-Windows platforms (several modules are Win32-only)
- Adversarial-code sandboxing (sandbox docstring states this explicitly)
- Cloud LLM operation (works only in principle; local model assumed)

---

## 2. Functional Requirements

Each requirement carries an `ID`, a `Priority` (MUST / SHOULD / COULD), the
implementing module(s), and a **Verification status** from the 2026-10-27 audit
(`✓ implemented`, `⚠ implemented with defect`, `✗ not working`, `— untested`).

### FR-A — Voice Acquisition & Wake

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-A1 | The system SHALL continuously capture microphone audio and detect a configured wake word before accepting commands. | MUST | `voice_service` | ⚠ 0 wake hits in 221 transcriptions in latest log |
| FR-A2 | The system SHALL transcribe pre-wake audio only for diagnostics and MUST NOT execute on it. | MUST | `voice_service` | ✓ |
| FR-A3 | The system SHALL reject transcriptions below a confidence threshold. | SHOULD | `voice_service` L408-419 | ⚠ gates applied, then wake check runs *after* them |
| FR-A4 | The system SHALL support an interrupt/stop phrase to abort a running command. | SHOULD | `voice_service` L467 | ⚠ substring match → false positives (`"stop"` in `"stopwatch"`) |
| FR-A5 | The system SHALL speak responses through the default output device. | MUST | `voice_service` | ⚠ `playsound3` fail-closed guard can disable playback entirely |
| FR-A6 | A dedicated record path SHALL NOT bypass the wake/confidence gates. | MUST | `voice_service._record_command` L628-648 | ✗ bypasses all gates |

### FR-B — Planning & Execution

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-B1 | The system SHALL decompose a user command into an ordered plan before executing. | MUST | `agent_brain._plan` | ⚠ plan passes `tools=[]`, which is falsy → full schema sent |
| FR-B2 | The system SHALL execute up to `MAX_STEPS` (30) tool calls per command. | MUST | `agent_brain.run_agent` | ✓ |
| FR-B3 | The system SHALL enforce a wall-clock budget (30 s voice / 45 s default). | MUST | `agent_brain.run_agent` | ⚠ checked only at loop top; a single 120 s approval blows through it |
| FR-B4 | The system SHALL verify tool results and retry on failure, stopping after repeated failure of the same tool. | MUST | `agent_brain` recovery prompt | ⚠ recovery `system` message wedged *between* assistant and tool results |
| FR-B5 | The system SHALL fall back to an alternate LLM backend if the primary fails. | SHOULD | `agent_brain._chat` | ✓ primary → Ollama → raise |
| FR-B6 | The plan phase SHOULD use a faster/cheaper model when configured. | COULD | `_route_model` | ✗ `FAST_MODEL=""` → branch never taken (inert) |
| FR-B7 | The system SHALL degrade gracefully when the plan phase fails. | MUST | `_plan` exception → `plan_text=""` | ✓ |
| FR-B8 | Pseudo tool-calls emitted as JSON text SHALL be rescued and executed. | SHOULD | `_rescue_pseudo_tool_call` | ⚠ produces a duplicate assistant message + orphan `tool_call_id` |

### FR-C — Tooling & Skills

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-C1 | The system SHALL expose a stable tool schema to the LLM. | MUST | `tools_schema.to_openai_schema` | ⚠ `"required": []` hardcoded for all 95 tools |
| FR-C2 | Skill modules SHALL be loadable without editing core files. | MUST | `skills.load_skills` | ✓ |
| FR-C3 | A failing skill MUST NOT prevent startup. | MUST | `skills.load_skills` try/except | ✓ |
| FR-C4 | Tool declarations of parameter optionality SHALL reach the model. | MUST | `register_skill_tool` | ✗ 10 `required: True` declared, **0** survive |
| FR-C5 | Tool name collisions SHALL be detected. | SHOULD | `tools_schema` | ✗ unconditional `TOOLS.append` |
| FR-C6 | Missing/extra arguments SHALL produce an actionable model-facing error. | MUST | `execute_tool` | ⚠ returns generic `"Bad arguments"` string |

### FR-D — Memory & Context

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-D1 | The system SHALL persist conversation history per channel. | MUST | `memory` | ✓ |
| FR-D2 | The system SHALL inject relevant past context into every prompt. | SHOULD | `semantic.recall_context` | ⚠ embeddings endpoint unavailable → md5 keyword fallback; invoked **twice** per command |
| FR-D3 | The system SHALL inject a compact state block into every prompt. | SHOULD | `context_engine` → `jarvis_state` | ✓ 7 sections, 10 s TTL |
| FR-D4 | All memory tables SHALL be readable concurrently with writes. | MUST | `memory._db` | ✗ writes locked, **reads not locked** → `InterfaceError` |
| FR-D5 | Reminders SHALL fire at their scheduled time. | MUST | `memory.due_reminders` | ✗ string-vs-string date comparison; space-format `fire_at` fires immediately |
| FR-D6 | Reminders SHALL be re-marked after firing. | MUST | `memory` | ✓ (but unreachable if D5 misfires) |
| FR-D7 | A daily briefing SHALL be composed from subsystem summaries. | COULD | `memory.daily_briefing` | ✓ |

### FR-E — Permissions & Safety

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-E1 | Every tool SHALL carry a risk level. | MUST | `permissions.RISK_LEVELS` | ✓ |
| FR-E2 | Tools at/above the active mode's threshold SHALL require approval. | MUST | `permissions.request_approval` | ⚠ blocks up to **120 s** in-line |
| FR-E3 | Dangerous natural-language commands SHALL be blocked. | MUST | `agent_brain.is_dangerous` + `config.DANGEROUS_PATTERNS` | ✓ |
| FR-E4 | High-stakes tools SHALL be confidence-gated. | SHOULD | `confidence.score_command` | ⚠ `0.85 − 0.15 = 0.70` lands exactly on `EXECUTE_THRESHOLD` → no-op |
| FR-E5 | Expired approvals SHALL be reaped. | SHOULD | `approvals` | ✗ one `pending` row stuck since 2026-10-18 |
| FR-E6 | Secrets SHALL be redacted from logs. | MUST | `guard.redact` | ✓ |
| FR-E7 | Untrusted web content SHALL be filtered before it reaches the model. | MUST | `guard.filter_untrusted` | ⚠ wired only into `web_fetch`; `web_search`/`web_open` return no content at all |

### FR-F — DSA Learning OS

| ID | Requirement | Pri | Module | Status |
|---|---|---|---|---|
| FR-F1 | A learner SHALL be guided through pick → recognize → understand → scaffold → code → review → viva → done. | SHOULD | `dsa_session.advance` | ✓ state machine correct |
| FR-F2 | Sessions SHALL survive process restarts. | SHOULD | `dsa_sessions.state_json` | ✓ |
| FR-F3 | Mastery SHALL be recency-weighted and coverage-gated. | SHOULD | `dsa._concept_stats` | ✓ `0.5^(age/14)` × `min(1, distinct/5)` |
| FR-F4 | Reviews SHALL be scheduled by an SM-2 variant. | SHOULD | `dsa._update_review` | ✓ |
| FR-F5 | User C++ SHALL be compiled and run isolated from the agent process. | MUST | `sandbox` | ⚠ memory watchdog **detects but never kills** |
| FR-F6 | Each attempt SHALL be logged exactly once. | MUST | `dsa.log_attempt` + `log_viva` | ✗ **two attempt rows** per finished session |
| FR-F7 | A failed test run SHALL NOT be recorded as a pass. | MUST | `dsa_session.advance` finish | ✗ `passed=True` hardcoded |
| FR-F8 | The failing test input SHALL be reported to the learner. | SHOULD | `sandbox._run_once` | ✗ `stdin` never captured; message renders `stdin=` |
| FR-F9 | Execution SHALL be visualised from the learner's own trace. | COULD | `sandbox.parse_trace` | ⚠ only the **first** test's trace is parsed |
| FR-F10 | A concept typo SHALL NOT silently target a different concept. | MUST | `dsa._match_concept` | ✗ unknown → returns `"Arrays"` |

---

## 3. Non-Functional Requirements

| ID | Requirement | Target | Status |
|---|---|---|---|
| NFR-1 | Command-to-first-audio latency | < 3 s on local model | ✗ ≈7,300-token prompt vs 8K context |
| NFR-2 | Process footprint | single resident process | ✓ (plus Ollama, separate) |
| NFR-3 | Startup must not require network | ✓ local | ⚠ semantic recall still attempts a network call each command |
| NFR-4 | Test coverage of core modules | — | ✗ 40 tests cover only `dsa`, `sandbox`, `intelligence`; **zero** for `agent_brain`, `voice_service`, `memory`, `tools_schema` |
| NFR-5 | Fresh-clone install must succeed | `pip install -r requirements.txt` | ✗ missing `sse-starlette`, `playsound3`, `pytesseract` |
| NFR-6 | Reproducible runtime diagnostics | logs retrievable after VBS launch | ✗ `start_aarvi.vbs` redirects nowhere |
| NFR-7 | Data integrity under concurrency | no lost/corrupt rows | ⚠ 3 independent SQLite connections, no WAL, no `busy_timeout` |
| NFR-8 | Prompt budget within model context | ≤ 8,192 tokens | ✗ schema alone is 6,611 |

---

## 4. Data Requirements

Database: single SQLite file `data/jarvis.db`.

| Domain | Tables | Notes |
|---|---|---|
| Conversation | `messages`, `sessions`, `activity` | 93% of `activity` is `window_focus`/startup noise |
| Memory | `facts`, `embeddings`, `notes`, `habits`, `goals`, `rules` | all empty at audit |
| Reminders/Tasks | `reminders`, `tasks`, `approvals` | 1 approval stuck `pending` since 2026-10-18 |
| Intelligence | `bench_runs`, `project_index` | `bench_runs` empty |
| DSA | `dsa_problems`, `dsa_attempts`, `dsa_mistakes`, `dsa_reviews`, `dsa_quizzes`, `dsa_goal`, `dsa_sessions`, `dsa_bank` | 8 tables, 3 problems seeded |

**Observed state at audit:** every memory table empty; only 1 lifetime tool
execution recorded. The system has essentially never completed a task.

---

## 5. Assumptions & Constraints

1. `g++` is on `PATH` (confirmed: `C:\msys64\ucrt64\bin\g++.EXE`).
2. Ollama is installed with `llama3.2:3b` present but **not auto-started**.
3. The project runs only from its own `.venv`; system Python 3.13 lacks
   `playsound3`.
4. Hardware acceleration is CPU-only; Whisper runs `int8`.
5. The 8,192-token context of `llama3.2:3b` is a hard ceiling that the current
   95-tool schema violates before a single user token is counted.

---

## 6. Appendix — Defect Index

Cross-references to the full audit (categories A–I) and the deep dives:

| Area | Doc |
|---|---|
| Full SRS traceability + architecture | `SYSTEM-DESIGN.md` |
| DSA subsystem defects D1–D12 | `DEEP-DIVE-DSA.md` |
| Skill contract defects | `SKILL-CONTRACT.md` |
| `run_agent` graph + message shapes | `AGENT-GRAPH.md` |
| Historical status claims | `STATUS.md` (several claims contradicted by logs) |
