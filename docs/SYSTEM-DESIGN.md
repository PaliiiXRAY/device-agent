# System Design — Aarvi / JARVIS Device Agent

**Version:** 1.0 · **Derived from source audit, 2026-10-27**
**Companion:** [`SRS.md`](SRS.md)

---

## 1. Layered Architecture

```
┌──────────────────────────────────────────────────────────────────────┐
│  L6  SURFACES                                                        │
│      voice_service · server(FastAPI) · dashboard.html · telegram     │
│      hud_overlay (always-on-top overlay) · runner (VBS/console)      │
├──────────────────────────────────────────────────────────────────────┤
│  L5  ORCHESTRATION                                                   │
│      agent_brain.run_agent  ← plan → execute → verify loop           │
│      context_engine · jarvis_state · confidence · modes              │
├──────────────────────────────────────────────────────────────────────┤
│  L4  CAPABILITY                                                      │
│      tools_schema (95 tools) ──┬── 50 core handlers (same file)      │
│                                └── skills/* (45 tools, plugin loader) │
│      permissions · guard · benchmark                                 │
├──────────────────────────────────────────────────────────────────────┤
│  L3  DOMAIN                                                          │
│      dsa_session (state machine) · dsa (mastery/SM-2) · sandbox (C++)│
│      projects · intelligence · proactive                             │
├──────────────────────────────────────────────────────────────────────┤
│  L2  RECALL                                                          │
│      memory (SQLite) · semantic (embed/keyword) · event_bus (rules)  │
│      scheduler (cron-like)                                           │
├──────────────────────────────────────────────────────────────────────┤
│  L1  INFRASTRUCTURE                                                  │
│      config · .env · OpenAI/Ollama clients · faster-whisper ·        │
│      pyttsx3 · g++ subprocess · ADB subprocess · SQLite              │
└──────────────────────────────────────────────────────────────────────┘
```

**Dependency direction is strictly downward**, with two deliberate exceptions:

- `agent_brain` reaches *sideways* into `guard` via `__import__("guard")`
  (deferred to avoid an import cycle).
- `skills/__init__.py` receives a **sink callback** (`set_sink`) from
  `tools_schema` — a dependency *inversion*: skills do not import
  `tools_schema`; `tools_schema` pushes its registrar into the skill package.

```
tools_schema ──set_sink──► skills.__init__ ◄──import── skills/browser, dsa, …
     │                          ▲
     └──load_all_skills() ──────┘
```

---

## 2. Composition Root

`runner.py` is the only place that wires everything together:

```
runner.main()
  ├─ load .env / config
  ├─ memory.init()               # opens jarvis.db, runs migrations
  ├─ tools_schema.load_all_skills()
  ├─ server.start()              # FastAPI in a daemon thread
  ├─ scheduler.start()           # background cron thread
  ├─ proactive.start()           # suggestion loop thread
  ├─ event_bus.start()           # rule engine thread
  ├─ hud_overlay.start()         # overlay window thread
  ├─ voice_service.start()       # mic/STT/TTS thread
  └─ join / wait
```

**Design gap:** `runner.py` never starts Ollama. The composition root assumes a
service that it neither launches nor health-checks. If Ollama is down, every
command fails at the first LLM call and the error surfaces as a generic
`Agent error (backend primary)` string.

---

## 3. Thread Model

| Thread | Owner | Lifetime | Touches |
|---|---|---|---|
| **Main** | `runner` | process | startup, join |
| **FastAPI server** | `server` daemon | process | HTTP + WebSocket handlers |
| **Scheduler** | `scheduler` daemon | process | reminders, evening wrap |
| **Proactive** | `proactive` daemon | process | suggestion bar |
| **Event bus** | `event_bus` daemon | process | rule evaluation, DSA due-watch |
| **Voice capture** | `voice_service` daemon | process | mic loop, STT, TTS |
| **HUD overlay** | `hud_overlay` daemon | process | Tk/overlay pump |
| **Per-request** | FastAPI/uvicorn | request | `run_agent` |
| **Sandbox watchdog** | `sandbox` | per test case | RSS polling every 50 ms |

**Concurrency contract:**

- Every SQLite module has its own `_conn` + `_lock`.
- **`memory` locks writes but not reads** → the read path is unsynchronised
  against the write path.
- There are **3 independent connections** (`memory`, `dsa`, `dsa_session`) to
  one file, each with its own lock — so cross-module ordering is unguarded.
- No WAL, no `busy_timeout` → `database is locked` is a matter of timing.
- `skills/browser.py` holds a **single `threading.Lock`** around a synchronous
  Playwright page; two concurrent tool calls serialise, and a stuck call
  blocks all others.
- `permissions.request_approval` **blocks up to 120 s inside a worker
  thread**, which can exceed the 30 s voice budget checked only at the top of
  the agent loop.

```
   voice thread ─┐
   api request ──┼──► run_agent ──► tools_schema.execute_tool ──► handler
   dashboard ────┤        │                │
   telegram ─────┘        │                └─► permissions.request_approval
                          │                        (blocks ≤120s)
                          └─► memory.log_*  (locked writes, unlocked reads)
```

---

## 4. End-to-End Flows

### Flow 1 — Voice command (happy path)

```
mic sample → VAD → wake-word check → confidence gate → STT transcribe
  → voice_service calls agent_brain.run_agent(cmd, channel="voice")
     → is_dangerous? → block
     → _plan(): semantic.recall + LLM plan call
     → context: history + recall + context_engine + plan
     → loop (≤30 steps, ≤30s):
          _chat(tools=95 schemas) → tool_calls
          → confidence gate → execute_tool → permissions gate
          → result → append → next
     → final assistant text
  → _speak_hud(json) → TTS speaks → HUD overlay updates
```

**Observed reality (latest log, `%TEMP%\aarvi_v15.txt`):** 221 transcriptions,
193 rejected, **0 wake-word hits, 0 commands executed.**

### Flow 2 — API / dashboard command

```
POST /api/agent  →  run_agent(channel="api")
   budget 45s, history depth 12, approval modal on the dashboard
```

### Flow 3 — HUD push

```
run_agent → _speak_hud(event)
   ├─ server._voice_hook → websocket broadcast  →  dashboard.html renders
   └─ hud_overlay.push   →  always-on-top overlay
```
Each hook is individually wrapped in `try/except` so a dead HUD cannot break
the agent.

### Flow 4 — Reminder firing

```
scheduler tick → memory.due_reminders()
   → ⚠ string-vs-string date compare: space-format `fire_at` fires immediately
   → mark fired → _speak / toast
```

### Flow 5 — DSA session

```
"dsa session start" → skills/dsa.py::_session → dsa_session.advance()
   pick → recognize → understand → scaffold → code → review → viva → done
                       │                                     │
                       └─ sandbox.run_tests(trace=True)     └─ log_viva + log_attempt
                                                                        ⚠ two rows
   → jarvis_state._section_learning → injected into EVERY future prompt
```

### Flow 6 — Proactive nag

```
event_bus._watch_dsa → STATE["dsa_due_reviews"] 0→N transition
   → within 10:00–22:00 → one toast → never re-fires for that transition
```

---

## 5. State Machines

### 5.1 Voice service

```
IDLE ──wake detected──► LISTENING ──transcript──► CONFIDENCE GATE
  ▲                          │                         │
  │                     rejected ◄─────────────────────┘
  │                          │
  └────────── speak ──── EXECUTING ──► IDLE

special: stop-phrase (substring match, ⚠ over-broad)
special: _record_command ──► EXECUTING   ⚠ skips every gate above
```

### 5.2 Agent loop

```
                  ┌──────────────────────────────┐
                  ▼                              │
   plan ──► for i in 0..29 ──► _chat ──► tool_calls?
             │  ▲                          │ yes      │ no
   budget ok? │  └──── result appended ────┤          ├─ rescue? ─► execute ─┐
     │ no ────┴── timeout return           │          │                      │
     ▼                                     ▼          ▼                      │
   execute_tool ◄────────────────── confidence gate  return summary ◄────────┘
     │ error?                                │
     ├─ yes, n≤3 → append system(RECOVERY)  │  ⚠ system wedged between
     └─ yes, n>3 → append system("stop")    │     assistant and tool result
```

### 5.3 Permission gate

```
execute_tool(name,args)
  → risk = RISK_LEVELS[name]
  → risk >= mode.min_risk ?  ─ no ─► run handler
        │ yes
        ▼
  request_approval()  ── blocks ≤120s ──► approved?  yes ► run handler
                                                no/timeout ► {"error":"Denied"}
```

### 5.4 DSA session

```
pick ─► recognize ─► understand ─► scaffold ─► code ─► review ─► viva ─► done
 │                  │              │            │         │        │
 │  mode=cold ──────┴──────────────┴──► code    │    viva  │   finish:
 │                                              │         │   log_viva + log_attempt
 └── any action ◄── status (idempotent) ────────┴─────────┘   ⚠ passes=True always
 any ── end ──► done (no attempt logged)
```

Transitions are **rejected, not guessed** — an illegal action returns
`Can't '{action}' at stage '{stage}'` plus `HELP_STAGE[stage]`.

### 5.5 Sandbox per test case

```
mkdtemp → write jarvis_trace.h (if trace) → g++ -std=c++17 -O2 -static (20s)
   │ compile fail → {"compiled": False, "compile_error": …}
   ▼
Popen(shell=False, cwd=ws) + watchdog thread (RSS poll 50ms)
   ├─ wall timeout → taskkill /F /T /PID (tree kill) ✓ enforced
   ├─ RSS > cap   → kill.set()  ⚠ FLAG ONLY, process never killed
   ▼
result {exit, stdout, stderr, time_ms, timeout, memory_breached}
   ▼
rmtree(workspace) in finally
```

---

## 6. Module Inventory

| Module | Lines | Layer | Role |
|---|---|---|---|
| `agent_brain.py` | ~800 | L5 | plan→execute→verify loop, prompts, `_chat` |
| `tools_schema.py` | ~650 | L4 | 95-tool registry, core handlers, schema export |
| `voice_service.py` | ~700 | L6 | mic, wake, STT, TTS, gates |
| `memory.py` | ~900 | L2 | SQLite, reminders, notes, facts, sessions |
| `server.py` | ~700 | L6 | FastAPI, WebSocket, dashboard API |
| `dsa.py` | 524 | L3 | roadmap, mastery, SM-2, mistakes, viva |
| `dsa_session.py` | 507 | L3 | 8-stage session machine, problem bank |
| `sandbox.py` | 234 | L3 | C++ compile/run/trace |
| `permissions.py` | ~200 | L4 | risk levels, approval flow |
| `confidence.py` | ~250 | L5 | scoring, high-stakes gating |
| `jarvis_state.py` | ~450 | L5 | 7-section context block, 10 s TTL |
| `context_engine.py` | ~150 | L5 | composes context from subsystems |
| `semantic.py` | ~300 | L2 | embedding/keyword recall |
| `event_bus.py` | ~400 | L2 | rule engine, watchers |
| `scheduler.py` | ~350 | L2 | cron-like ticks, evening wrap |
| `projects.py` | ~330 | L3 | repo indexing, git bridge |
| `guard.py` | ~250 | L4 | redaction, untrusted-content filter |
| `runner.py` | ~150 | L6 | composition root |
| `skills/` (7) | ~850 | L4 | plugin tools: browser, clipboard, coding, dsa, intelligence, web, windows |
| `config.py` | ~300 | L1 | env loading, paths, patterns |
| `dashboard.html` | ~3000 | L6 | single-file web front end |
| **Dead code** | | | `benchmark.py`, `noise_reduction.py`, `vault.py` — never imported |

---

## 7. Prompt & Token Budget

Measured overhead **before** a single user token:

```
tool schema ............ 6,611 tokens  ████████████████████████████  90%
context block ..........  326 tokens  ██
system prompt ..........  302 tokens  ██
recall ..................  41 tokens  
history (4 turns) ......  62 tokens  █
                       ─────────────
                       ≈ 7,300 / 8,192 context
```

**This is the central architectural defect.** The `llama3.2:3b` context window
is 8K; the 95-tool schema consumes 81% of it. Consequences:

- The model sees very little of its own conversation.
- Truncation or silent context overflow is likely on any multi-step task.
- Adding skills makes it *worse linearly* — each new skill shrinks working room.

Levers, in order of leverage:
1. Route tool selection through a **smaller allow-list** per intent (the plan
   phase could pick a skill bundle and only send that schema).
2. Trim descriptions — many are prose; they dominate the 6,611.
3. Use a model with a larger context for execute phase, or a dedicated
   tool-router model.

---

## 8. Traceability — Requirement → Module → Defect

| Req | Module / symbol | Defect |
|---|---|---|
| FR-A1 | `voice_service` wake loop | wake check runs *after* rejection gates; 0 hits |
| FR-A6 | `voice_service._record_command` | bypasses all gates |
| FR-B1 | `agent_brain._plan` → `_chat(tools=[])` | `[]` falsy → full schema sent |
| FR-B3 | `run_agent` budget check | loop-top only; approvals block 120 s |
| FR-B4 | recovery prompt | `system` wedged between assistant and tool result |
| FR-B6 | `_route_model` | `FAST_MODEL=""` → inert |
| FR-B8 | `_rescue_pseudo_tool_call` | duplicate assistant msg + orphan `tool_call_id` |
| FR-C1 | `to_openai_schema` | `"required": []` hardcoded |
| FR-C4 | `register_skill_tool` | drops `required`; 10 declared → 0 emitted |
| FR-D4 | `memory._db` | reads unlocked |
| FR-D5 | `memory.due_reminders` | string date compare |
| FR-E2 | `permissions.request_approval` | blocks ≤120 s |
| FR-E4 | `confidence` | 0.85 − 0.15 = 0.70 == threshold → no-op |
| FR-E5 | approvals | stale row since 2026-10-18 |
| FR-F5 | `sandbox._memory_watchdog` | sets flag, never kills |
| FR-F6 | `dsa_session.advance` finish | two attempt rows |
| FR-F7 | `dsa_session.advance` finish | `passed=True` hardcoded |
| FR-F8 | `sandbox._run_once` | `stdin` never captured |
| FR-F10 | `dsa._match_concept` | unknown → `"Arrays"` |
| NFR-5 | `requirements.txt` | missing `sse-starlette`, `playsound3`, `pytesseract` |
| NFR-6 | `start_aarvi.vbs` | no log redirection |
| NFR-7 | `memory` / `dsa` / `dsa_session` | 3 connections, no WAL, no busy_timeout |
| NFR-8 | `tools_schema` | 6,611-token schema vs 8K context |

---

## 9. Recommended Fix Tiers

| Tier | Goal | Items |
|---|---|---|
| **1 — Run at all** | make a fresh clone start | auto-start/health-check Ollama in `runner.py`; add `sse-starlette`, `playsound3`, `pytesseract` to `requirements.txt`; redirect VBS logs |
| **2 — Correctness** | make the core loop behave | `due_reminders()` date parsing; emit real `required` from `inspect.signature`; fix `tools=tools or schema`; remove duplicate assistant append; move recovery `system` after tool result; lock DB reads; reap stale approvals |
| **3 — Voice** | make it hear you | wake check before rejection gates; restrict stop-phrase to word-boundary match; close the `_record_command` gate bypass |
| **4 — Budget** | fit the model | schema slimming / per-intent tool filtering; move approval polling off the critical path (async + resume) |
| **5 — Hygiene** | maintainability | delete dead code (`benchmark.py`, `noise_reduction.py`, `vault.py`); add tests for `agent_brain`, `voice_service`, `memory`, `tools_schema`; commit the ~610 changed lines |
