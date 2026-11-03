# Deep Dive — `run_agent` Call Graph

**File:** `agent_brain.py` · entry point `run_agent(user_command, channel, context, max_seconds)`
**Audit date:** 2026-10-27

---

## 1. One-screen graph

```
run_agent(user_command, channel="api", context="", max_seconds=None)
│
├─ max_seconds = VOICE_MAX_SECONDS(30) if channel=="voice" else DEFAULT_MAX_SECONDS(45)
├─ if not strip()                     → return {"summary":"Empty command."}
├─ is_dangerous(cmd) ── config.DANGEROUS_PATTERNS
│    └─ blocked && !ALLOW_DANGEROUS    → log_activity("blocked") → return
│
├─ client = _primary_client()          → openai.OpenAI(api_key=…) | gemini base_url
│                                          ⚠ NEW CLIENT EVERY CALL
│
├─ PLANNING ── _plan(client, _route_model(cmd,"plan"), cmd)
│    ├─ semantic.recall_context(cmd, k=4)
│    │     ├─ memory.all_facts()                    ← ALL facts, JSON-decoded
│    │     ├─ _embed([query])  → embeddings API     ← FAILS on local Ollama → None
│    │     └─ else _keyword_embed (64-dim md5 hash)
│    ├─ PLAN_PROMPT.format(request, memories, now)
│    └─ _chat(client, model, [user], tools=[])      ← ⚠ [] is falsy → FULL SCHEMA SENT
│    on exception → plan_text = ""   (swallowed)
│
├─ memory.log_activity("plan", …)  → _speak_hud({"status":"planning","plan":…})
│
├─ CONTEXT ASSEMBLY ──
│    ├─ history   = memory.recent_messages(channel, 4|12)
│    ├─ recall    = semantic.recall_context(cmd, k=4)        ← SECOND full recall pass
│    ├─ ctx_block = context_engine.build_context(channel)    ← wrapped in try/except
│    │     ├─ jarvis_state.context_block()   [7 sections, 10 s TTL cache]
│    │     │     user · session · device · workspace · goals · learning · pending
│    │     ├─ projects.what_was_i_working_on()   ← NOT cached (DB-only, but uncached)
│    │     ├─ memory.list_reminders()[:3]
│    │     └─ confidence.prompt_guidance()
│    └─ messages = [system, (system recall), (system ctx), (system context kwarg),
│                   (system plan), *history, user]
│
├─ memory.log_message(channel,"user",cmd)
├─ sess = current_session() or start_session() → log_session_event
│
└─ for i in range(MAX_STEPS=30):
     ├─ budget: perf_counter()-t0 > max_seconds ?
     │     → log + _speak_hud({"status":"timeout"}) → return {timed_out:True, metrics}
     ├─ _chat(client, _route_model(cmd,"execute"), messages)
     │     ├─ primary: client.chat.completions.create(tools=95 schemas)
     │     ├─ on ANY exception → try Ollama (OLLAMA_MODEL, base_url :11434)
     │     └─ on Ollama failure → RAISE the primary error
     ├─ tokens += usage;  messages.append(msg)                 ← ALWAYS
     │
     ├─ if not msg.tool_calls:
     │    ├─ _rescue_pseudo_tool_call(msg.content)
     │    │    ├─ match → execute_tool → append assistant+tool → continue  ⚠ §2
     │    │    └─ no match → RETURN summary   ✓ loop exits
     │    │
     │    └─ for call in msg.tool_calls:
     │         ├─ args = json.loads(call.function.arguments or "{}")
     │         ├─ confidence gate (HIGH_STAKES_TOOLS only):
     │         │    jarvis_state.get_state() → confidence.score_command()
     │         │    decision != execute → append tool(error) → continue
     │         ├─ _speak_hud({"status":"tool",…})
     │         ├─ result = tools_schema.execute_tool(name, args, channel)   → Flow C
     │         ├─ log.append(...);  memory.log_activity("tool", guard.redact(...))
     │         ├─ memory.log_session_event(...)
     │         └─ res_json = json.loads(result)
     │              ├─ error → retries++; fail_counts[n]++
     │              │    ├─ n ≤ 3 → append  system(RECOVERY_PROMPT + error[:300])
     │              │    └─ n > 3 → append  system("stop retrying it")
     │              └─ ok  → fail_counts[n] = 0
     │              append tool(result)
     │
     └─ (loop ends after 30 steps) → return "Reached max tool-call steps…"
│
└─ except Exception → return {"summary": f"Agent error (backend {backend}): …"}
```

---

## 2. The message list — four distinct shapes

This is where the bugs live.

### 2.1 Initial state (built once)

```python
[0] system   SYSTEM_PROMPT.format(name, os_name, adb, now, verbosity)
[1] system   "Relevant memories:\n…"          if recall_ctx
[2] system   ctx_block                        if ctx_block
[3] system   "Context: …"                     if context kwarg
[4] system   "Your plan:\n…"                  if plan_text
[5…n]        history turns  {"role":…, "content":…}
[n+1]        {"role":"user", "content": user_command}
```

Note: **up to 5 `system` messages before any user turn.** Most OpenAI-compatible
servers merge or tolerate these (Ollama does). A strict server may not.

### 2.2 After `_chat()` returns, `messages.append(msg)` runs unconditionally

Then four shapes can follow:

```
① CLEAN EXIT            assistant(content)                          → return
                        [no tool_calls, no rescue]

② NORMAL TOOL CALL      assistant(tool_calls=[tc1])                 → next iteration
                        tool(tc1)

③ RECOVERY (failure)    assistant(tool_calls=[tc1])
                        system(RECOVERY_PROMPT + error)             ← wedged between
                        tool(tc1)
   ⚠ the `system` message sits BETWEEN the assistant and its tool response.

④ RESCUED TEXT CALL     assistant(msg.content)          ← from unconditional append
                        assistant(msg.content)          ← from rescue path  DUPLICATE
                        tool("rescued_1")               ← id matches NO tool_calls
   ⚠ two identical assistant turns + an orphan tool_call_id.

   Multi-call variant of ③:
                        assistant(tool_calls=[tc1, tc2])
                        tool(tc1)
                        system(RECOVERY)                 ← between two responses
                        tool(tc2)
```

Shapes ③ and ④ are what a stricter provider rejects. Ollama tolerates them —
you would see a hard error the day you pointed at a cloud endpoint.

### 2.3 The confidence-gate branch

The confidence-gate path is the only branch that skips the recovery prompt, and
it is also the only place the model is told to *"Ask the user one short
clarifying question … then retry after they answer."* On `voice` that works (the
question gets spoken). On `api` it just returns an error as the summary.

---

## 3. Helper inventory

| Helper | Module | Cost per call | Failure behaviour |
|---|---|---|---|
| `is_dangerous` | agent_brain | trivial | — |
| `_primary_client` | agent_brain | new `OpenAI()` object | raises only if SDK init fails |
| `_route_model` | agent_brain | trivial | `FAST_MODEL=""` → always `config.LLM_MODEL` (**feature inert**) |
| `_plan` | agent_brain | 1 LLM call + 1 recall | exception swallowed → `plan_text=""` |
| `_chat` | agent_brain | 1 LLM call, **95-tool schema** | primary → Ollama → raise primary |
| `_rescue_pseudo_tool_call` | agent_brain | JSON parse | returns `None` on anything unexpected |
| `semantic.recall_context` | semantic | `all_facts()` + **1 failed embeddings call** | falls back to md5-hash embedding |
| `context_engine.build_context` | context_engine | 4 nested try/except blocks | each section degrades independently |
| `jarvis_state.context_block` | jarvis_state | 7 sections, **10 s TTL** | per-section `{"error": …}` |
| `projects.what_was_i_working_on` | projects | 4 DB reads, **uncached** | wrapped in try/except |
| `confidence.score_command` | confidence | regex work | — |
| `jarvis_state.get_state` | jarvis_state | cached (or forced) | — |
| `tools_schema.execute_tool` | tools_schema | permission gate → dispatch | **never raises** — always returns JSON |
| `guard.redact` | guard | 7 regex passes | — |
| `_speak_hud` | agent_brain | JSON dump → hooks | each hook wrapped in try/except |
| `memory.*` | memory | SQLite write + `commit` | raises (unlocked reads) |

### 3.1 Two things that run on every command and shouldn't

1. **`semantic._embed()` is attempted twice** — once in `_plan`, once in the
   main `recall_context`. Each is a network call to an endpoint that returns
   `text-embedding-3-small`, which does not exist locally. **Two failed
   round-trips before the model is even queried.**
2. **`memory.all_facts()` is called at least twice** and JSON-decodes *every*
   embedding. It is called a third time inside
   `projects.what_was_i_working_on()` (filtering `git,` tags). Three full table
   scans + JSON parses per command, growing linearly with fact count.

---

## 4. Failure modes, in order of likelihood

| # | Trigger | What the user sees | Root |
|---|---|---|---|
| 1 | Ollama not running | `Agent error (backend primary): APIConnectionError…` | no self-heal, no banner warning |
| 2 | Model omits a required arg | `Bad arguments: missing 1 required positional argument: 'fire_at'` | `"required": []` |
| 3 | Model calls a tool that doesn't exist | `Unknown tool: X` ×3 then budget exhaustion | schema/name drift |
| 4 | Model follows the `plan` instruction | `Unknown tool: plan` | prompt promises a tool that was never registered |
| 5 | Plan phase runs correctly | plan comes back as raw JSON tool-call text | `tools=[] or schema` bug |
| 6 | Any single tool blocks > budget | *"I hit my 30-second time budget…"* mid-sentence | budget checked only at loop top; approvals block up to 120 s |
| 7 | High-risk tool on voice | approval spoken, then timeout message | `request_approval` polls 120 s on a 30 s budget |
| 8 | Vision tool selected | `Vision unavailable — could not locate element.` | `VISION_MODEL=gpt-4o` unreachable |
| 9 | Model returns JSON-as-text | rescued path → shape ④ → possible provider rejection | duplicate assistant append |
| 10 | 30 steps consumed | `Reached max tool-call steps without finishing.` | `MAX_STEPS=30` vs recovery thrash |

---

## 5. Where the time and tokens go

```
per voice command, before the model sees the sentence:

  tool schema ............... 6,611 tokens  ████████████████████████████  90%
  system prompt ............... 302 tokens  ██
  context block ............... 326 tokens  ██
  semantic recall .............. 41 tokens
  history (4 turns) ........... 62 tokens  █
                                ─────────
                                ≈ 7,300 tokens   (of an 8,192 context)

latency, worst case:
  failed embeddings attempt 1 .. network timeout     ← on EVERY command
  failed embeddings attempt 2 .. network timeout
  planning LLM call ........... 1 full inference
  execute LLM call ............ 1 full inference   (×N steps)
  per tool .................... subprocess / ADB / Playwright
  approval (high risk) ........ up to 120 s blocking
                                ─────────
                                budget is 30 s (voice) / 45 s (default)
```

The budget check is at the **top** of the loop, so one slow tool or one approval
wait blows straight through it. **There is no per-tool timeout at all.**

---

## 6. The prompt-instruction mismatch

The system prompt instructs the model to **`call plan FIRST`**, but no `plan`
tool is ever registered in the schema. The model is being told to invoke a tool
that does not exist — a direct contributor to failure mode #4 above.

The plan is in fact produced out-of-band by `_plan()` before the loop starts,
and injected as a `system` message (`"Your plan:\n…"`). The instruction should
describe *following* the injected plan, not *calling* a tool.

---

## 7. Where this intersects the other slices

`skills/dsa.py::_session` → `dsa_session.advance()` → `sandbox.run_tests()`
crosses three of the defects found elsewhere:

1. `dsa_session`'s `submit` action is `medium` risk and `dsa_run_code` is also
   `medium` — under `coding`/`meeting` mode both require approval → a **120 s
   block inside a 30 s voice budget** (§4 row 6-7).
2. The tool declares `"code": {"type": "string"}` with no `required` → a model
   that omits `tests_json` hits `Bad arguments` (§4 row 2).
3. The DSA double-attempt bug feeds `jarvis_state._section_learning`, which is
   injected into **every** prompt.

So an accounting bug in the learning module silently degrades the context of
every unrelated command.

---

## 8. Recommended fixes

| # | Fix | Where |
|---|---|---|
| A1 | `tools=tools if tools is not None else to_openai_schema()` — stop treating `[]` as absent | `_chat` |
| A2 | Remove the duplicate assistant append on the rescue path | rescue block |
| A3 | Emit `tool` result first, then the recovery `system` message (or fold recovery into the tool result string) | execute loop |
| A4 | Remove `call plan FIRST`, or register a real `plan` tool | `SYSTEM_PROMPT` |
| A5 | Check budget *before* dispatching each tool, and give tools a timeout | execute loop |
| A6 | Skip the embeddings attempt when the endpoint is known-unavailable (cache a probe result) | `semantic._embed` |
| A7 | Cache `all_facts()` per command instead of calling it 3× | `semantic` + `projects` |
| A8 | Set `FAST_MODEL` to a real model, or delete `_route_model` | `.env` |
| A9 | Reuse one `_primary_client()` per process instead of per call | `agent_brain` |
| A10 | Merge the ≤5 leading `system` messages into one | context assembly |
