"""Agent brain v3: plan → execute → verify loop.

- Injects semantic-memory recall + conversation history into context.
- Produces an explicit plan first (recorded in the log and on the HUD).
- Falls back to a local Ollama model when the cloud LLM is unreachable
  (degraded mode instead of dead).
- Respects modes (normal/focus/coding/meeting/night/emergency)."""

import json
import platform
import threading
from datetime import datetime

import config
import memory
import modes
import tools_schema
import semantic

SYSTEM_PROMPT = """You are {name}, an autonomous personal assistant controlling two devices:
1. A {os_name} desktop (desktop_*, windows_*, web_* tools).
2. An Android phone reachable over ADB (mobile_* tools). Phone: {adb}.

You manage the user's life through memory_* tools: tasks, reminders (they fire
automatically — schedule them rather than just noting them), notes, semantic
facts, habits, and an activity journal.

Rules:
- For multi-step requests, call `plan` FIRST to lay out steps, then execute
  them one at a time. Verify UI-changing actions with a screenshot before the
  next step; use vision_find_and_click instead of guessing coordinates.
- Mentions of a time/frequency ("every day", "tomorrow at 9") => create a
  reminder with memory_add_reminder. Current local time: {now}.
- Things to do later => memory_add_task. Facts worth keeping => memory_remember.
- Completed notable things => memory_log_activity.
- HIGH/CRITICAL risk tools will pause for human approval automatically; if a
  tool returns "Permission denied", stop and tell the user to approve it.
- If the phone is unreachable, report the ADB error instead of retrying forever.
- When done, reply with a short plain-text summary. Personality: {verbosity}
"""

PLAN_PROMPT = """User request: {request}

Current time: {now}. Relevant memories:
{memories}

Write a short numbered plan (max 6 steps) to fulfill this request using the
available tools. One line per step, no preamble."""

MAX_STEPS = 30
MAX_TOOL_RETRIES = 3     # per-tool consecutive failure attempts before giving up
# Hard wall-clock budget so a voice command never leaves the user in silence.
# Small models sometimes chain tool calls for minutes; we cut them off and
# report progress instead.
DEFAULT_MAX_SECONDS = int(__import__("os").getenv("AGENT_MAX_SECONDS", "45"))
VOICE_MAX_SECONDS = int(__import__("os").getenv("AGENT_VOICE_MAX_SECONDS", "30"))

RECOVERY_PROMPT = ("The previous tool call FAILED. Do not repeat it identically. "
                   "Diagnose the cause, then either retry with a different approach "
                   "(different tool/arguments), work around it, or report the blocker. "
                   "Attempt {attempt}/{max} on this tool.")

# Heuristic model routing: short simple commands get the fast/cheap model.
SIMPLE_MAX_WORDS = int(__import__("os").getenv("ROUTE_SIMPLE_MAX_WORDS", "6"))
FAST_MODEL = __import__("os").getenv("LLM_MODEL_FAST", "")

_speak_hooks: dict[str, list] = {}
_hook_lock = threading.Lock()


def set_speak_hook(channel: str, fn):
    """Register a listener for a channel. Multiple listeners can share one
    channel (e.g. the HUD overlay AND the dashboard SSE both listen to 'hud')."""
    with _hook_lock:
        _speak_hooks.setdefault(channel, [])
        if fn not in _speak_hooks[channel]:
            _speak_hooks[channel].append(fn)


def clear_speak_hook(channel: str):
    with _hook_lock:
        _speak_hooks.pop(channel, None)


def _speak(channel: str, text: str):
    with _hook_lock:
        fns = list(_speak_hooks.get(channel, []))
    for fn in fns:
        try:
            fn(text)
        except Exception:
            pass


def get_client():
    """Primary provider; on failure, local Ollama fallback (degraded mode)."""
    return _primary_client()


def _primary_client():
    from openai import OpenAI
    if config.LLM_PROVIDER == "gemini":
        return OpenAI(api_key=config.GEMINI_API_KEY,
                      base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    return OpenAI(api_key=config.OPENAI_API_KEY)


def _chat(client, model, messages, tools=None):
    """chat.completions wrapper with automatic Ollama fallback. Returns
    (message, backend_name, usage). Raises only if both backends fail."""
    try:
        resp = client.chat.completions.create(
            model=model, messages=messages, tools=tools or tools_schema.to_openai_schema())
        return resp.choices[0].message, "primary", _usage(resp)
    except Exception as primary_err:
        ollama_model = __import__("os").getenv("OLLAMA_MODEL", "llama3.1")
        try:
            from openai import OpenAI
            local = OpenAI(api_key="ollama", base_url="http://localhost:11434/v1")
            resp = local.chat.completions.create(
                model=ollama_model, messages=messages,
                tools=tools or tools_schema.to_openai_schema())
            return resp.choices[0].message, f"ollama({ollama_model})", _usage(resp)
        except Exception:
            raise primary_err


def _usage(resp) -> dict:
    u = getattr(resp, "usage", None)
    if u is None:
        return {"prompt_tokens": 0, "completion_tokens": 0}
    return {"prompt_tokens": getattr(u, "prompt_tokens", 0) or 0,
            "completion_tokens": getattr(u, "completion_tokens", 0) or 0}


def tool_selection_probe(user_command: str) -> dict:
    """Benchmark probe: one LLM call with the full tool schema but NO execution.
    Returns which tools the model would call first, cost and latency — the
    cheap way to measure tool selection without side effects."""
    import time
    client = _primary_client()
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(
        name=config.ASSISTANT_NAME, os_name=platform.system(), adb=config.ADB_HOST,
        now=datetime.now().strftime("%Y-%m-%d %H:%M %A"), verbosity=modes.verbosity())},
        {"role": "user", "content": user_command}]
    t0 = time.perf_counter()
    try:
        msg, backend, usage = _chat(client, _route_model(user_command, "execute"),
                                    messages)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        calls = [{"tool": c.function.name,
                  "args": json.loads(c.function.arguments or "{}")}
                 for c in (msg.tool_calls or [])]
        return {"ok": True, "tool_calls": calls, "backend": backend,
                "latency_ms": latency_ms, "usage": usage,
                "reply": (msg.content or "")[:500]}
    except Exception as e:
        return {"ok": False, "tool_calls": [], "backend": "error",
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                "reply": f"{type(e).__name__}: {e}"}


def _plan(client, model: str, user_command: str) -> str:
    mem_ctx = semantic.recall_context(user_command, k=4)
    prompt = PLAN_PROMPT.format(request=user_command, memories=mem_ctx or "(none)",
                                now=datetime.now().strftime("%Y-%m-%d %H:%M %A"))
    msg, _, _ = _chat(client, model, [{"role": "user", "content": prompt}], tools=[])
    return (msg.content or "").strip()


def is_dangerous(text: str) -> bool:
    t = text.lower()
    return any(p in t for p in config.DANGEROUS_PATTERNS)


def _rescue_pseudo_tool_call(content: str):
    """Small models often emit a tool call as *plain JSON text* in the message
    body instead of the structured `tool_calls` field. If we treat that text as
    the final answer, the assistant speaks raw JSON. Detect that shape and
    return (name, args) so the caller can execute it for real; else None."""
    s = (content or "").strip()
    if not s.startswith("{") or not s.endswith("}"):
        return None
    try:
        obj = json.loads(s)
    except Exception:
        return None
    # shapes: {"name": "...", "parameters"/"arguments": {...}} or {"function": {...}}
    name = obj.get("name") or (obj.get("function") or {}).get("name")
    args = obj.get("parameters") or obj.get("arguments") or (obj.get("function") or {}).get("arguments")
    if not name:
        return None
    valid_names = {t["name"] for t in tools_schema.TOOLS
                   if isinstance(t, dict) and "name" in t}
    if name not in valid_names:
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    return name, args or {}


def _route_model(user_command: str, phase: str) -> str:
    """Cheap commands (short, single intent) and planning run on the fast
    model; everything else on the strong model. Saves tokens aggressively."""
    if not FAST_MODEL:
        return config.LLM_MODEL
    if phase == "plan":
        return FAST_MODEL
    if len(user_command.split()) <= SIMPLE_MAX_WORDS and "\n" not in user_command:
        return FAST_MODEL
    return config.LLM_MODEL


def run_agent(user_command: str, channel: str = "api", context: str = "",
              max_seconds: int = None) -> dict:
    """Execute a natural-language command. Returns {'summary', 'plan', 'log'}."""
    if max_seconds is None:
        max_seconds = VOICE_MAX_SECONDS if channel == "voice" else DEFAULT_MAX_SECONDS
    if not user_command.strip():
        return {"summary": "Empty command.", "plan": "", "log": []}
    if is_dangerous(user_command) and not config.ALLOW_DANGEROUS:
        memory.log_activity("blocked", user_command)
        return {"summary": "That command matches a destructive-operation pattern and was "
                           "blocked by the safety gate. Set ALLOW_DANGEROUS=1 to override.",
                "plan": "", "log": []}

    client = _primary_client()

    # --- planning phase (cheap, tools disabled) ---
    try:
        plan_text = _plan(client, _route_model(user_command, "plan"), user_command)
    except Exception:
        plan_text = ""
    memory.log_activity("plan", f"[{channel}] {plan_text or '(planning skipped)'}")
    agent_brain_event = {"status": "planning", "plan": plan_text}
    _speak_hud(agent_brain_event)

    # For voice, keep only last few turns to avoid ghost history loops
    hist_limit = 4 if channel == "voice" else 12
    history = memory.recent_messages(channel, limit=hist_limit)
    recall_ctx = semantic.recall_context(user_command, k=4)
    try:
        import context_engine
        ctx_block = context_engine.build_context(channel)
    except Exception:
        ctx_block = ""
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(
        name=config.ASSISTANT_NAME,
        os_name=platform.system(),
        adb=config.ADB_HOST,
        now=datetime.now().strftime("%Y-%m-%d %H:%M %A"),
        verbosity=modes.verbosity(),
    )}]
    if recall_ctx:
        messages.append({"role": "system",
                         "content": f"Relevant memories:\n{recall_ctx}"})
    if ctx_block:
        messages.append({"role": "system", "content": ctx_block})
    if context:
        messages.append({"role": "system", "content": f"Context: {context}"})
    if plan_text:
        messages.append({"role": "system", "content": f"Your plan:\n{plan_text}"})
    for h in history:
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_command})

    log = []
    memory.log_message(channel, "user", user_command)
    sess = memory.current_session()
    sess_id = sess["id"] if sess else memory.start_session(user_command[:120])
    memory.log_session_event(sess_id, f"Command [{channel}]: {user_command[:200]}")
    backend = "primary"
    fail_counts: dict[str, int] = {}
    import time as _time
    _t0 = _time.perf_counter()
    tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    retries = 0

    try:
        for _ in range(MAX_STEPS):
            if _time.perf_counter() - _t0 > max_seconds:
                budget_msg = (f"I hit my {max_seconds}-second time budget on that and "
                              "stopped to avoid hanging. Here's where I got: "
                              + (json.dumps(log[-2:]) if log else "no steps completed yet")
                              + ". Want me to keep going or try a simpler approach?")
                memory.log_message(channel, "assistant", budget_msg)
                _speak_hud({"status": "timeout"})
                return {"summary": budget_msg, "plan": plan_text, "log": log,
                        "backend": backend, "timed_out": True,
                        "metrics": {"steps": len(log), "retries": retries,
                                    "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                                    "tokens": tokens}}
            msg, backend, usage = _chat(client, _route_model(user_command, "execute"),
                                        messages)
            tokens["prompt_tokens"] += usage["prompt_tokens"]
            tokens["completion_tokens"] += usage["completion_tokens"]
            messages.append(msg)

            if not msg.tool_calls:
                # small models sometimes write a tool call as plain JSON text;
                # rescue it instead of speaking raw JSON to the user.
                rescued = _rescue_pseudo_tool_call(msg.content)
                if rescued and len(log) < MAX_STEPS - 1:
                    name, args = rescued
                    print(f"[agent] rescued text tool-call: {name}", flush=True)
                    _speak_hud({"status": "tool", "tool": name, "args": args})
                    result = tools_schema.execute_tool(name, args, channel)
                    log.append({"tool": name, "args": args,
                                "result": json.loads(result), "backend": backend,
                                "rescued": True})
                    memory.log_activity("tool",
                                        f"[{channel}|{backend}] {name} {args} (rescued) -> "
                                        + __import__("guard").redact(result[:300]))
                    messages.append({"role": "assistant", "content": msg.content})
                    messages.append({"role": "tool", "tool_call_id": f"rescued_{len(log)}",
                                     "content": result})
                    continue
                summary = msg.content or "(done)"
                memory.log_message(channel, "assistant", summary)
                memory.log_activity("command", f"[{channel}|{backend}] {user_command}")
                _speak_hud({"status": "done"})
                return {"summary": summary, "plan": plan_text, "log": log,
                        "backend": backend,
                        "metrics": {
                            "steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}

            for call in msg.tool_calls:
                args = json.loads(call.function.arguments or "{}")
                # ---- confidence gate: ambiguous + high-stakes => ask, don't guess
                import confidence
                try:
                    import jarvis_state
                    conf_ctx = jarvis_state.get_state()
                except Exception:
                    conf_ctx = {}
                if call.function.name in confidence.HIGH_STAKES_TOOLS:
                    dec = confidence.score_command(user_command, conf_ctx,
                                                   call.function.name)
                    if dec["decision"] != "execute":
                        gate = (f"Confidence gate: '{user_command}' scored "
                                f"{dec['score']:.2f} ({dec['reason']}). Do NOT "
                                "execute this tool on a guess. Ask the user one "
                                "short clarifying question identifying the exact "
                                "target, then retry after they answer.")
                        log.append({"tool": call.function.name, "args": args,
                                    "result": {"error": gate}, "backend": backend,
                                    "confidence": dec})
                        memory.log_activity("confidence_gate",
                                            f"{call.function.name} blocked: {dec}")
                        messages.append({"role": "tool", "tool_call_id": call.id,
                                         "content": json.dumps({"error": gate})})
                        continue
                _speak_hud({"status": "tool", "tool": call.function.name, "args": args})
                result = tools_schema.execute_tool(call.function.name, args, channel)
                log.append({"tool": call.function.name, "args": args,
                            "result": json.loads(result), "backend": backend})
                memory.log_activity("tool",
                                    f"[{channel}|{backend}] {call.function.name} {args} -> "
                                    + __import__("guard").redact(result[:300]))
                memory.log_session_event(sess_id, f"{call.function.name} {args} -> {result[:150]}")

                # ---- recovery loop: diagnose & retry failed tools differently ----
                res_json = json.loads(result)
                if res_json.get("error"):
                    retries += 1
                    fail_counts[call.function.name] = fail_counts.get(call.function.name, 0) + 1
                    n = fail_counts[call.function.name]
                    if n <= MAX_TOOL_RETRIES:
                        messages.append({"role": "system", "content":
                                         RECOVERY_PROMPT.format(attempt=n,
                                                                max=MAX_TOOL_RETRIES)
                                         + f" Error was: {res_json['error'][:300]}"})
                    else:
                        messages.append({"role": "system", "content":
                                         f"Tool {call.function.name} failed {n} times. "
                                         "Stop retrying it; report the blocker in your summary."})
                else:
                    fail_counts[call.function.name] = 0
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": result})
    except Exception as e:
        summary = f"Agent error (backend: {backend}): {type(e).__name__}: {e}"
        memory.log_message(channel, "assistant", summary)
        _speak_hud({"status": "error", "detail": summary})
        return {"summary": summary, "plan": plan_text, "log": log, "backend": backend,
                "metrics": {"steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}

    return {"summary": "Reached max tool-call steps without finishing.",
            "plan": plan_text, "log": log, "backend": backend,
            "metrics": {"steps": len(log), "retries": retries,
                        "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                        "tokens": tokens}}


def _speak_hud(event: dict):
    _speak("hud", json.dumps(event))
