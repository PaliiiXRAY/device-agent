"""Agent brain v3: plan → execute → verify loop.

- Injects semantic-memory recall + conversation history into context.
- Produces an explicit plan first (recorded in the log and on the HUD).
- Falls back to a local Ollama model when the cloud LLM is unreachable
  (degraded mode instead of dead).
- Respects modes (normal/focus/coding/meeting/night/emergency)."""

import json
import os
import platform
import threading
from datetime import datetime
from types import SimpleNamespace

import cancellation
import config
import memory
import model_registry
import modes
import semantic
import skills
import tools_schema

SYSTEM_PROMPT = """You are {name}, a helpful personal assistant controlling two devices:
1. A {os_name} desktop (desktop_*, windows_*, web_*, browser_* tools).
2. An Android phone over ADB (mobile_* tools). Phone: {adb}.

You also manage tasks, reminders (scheduled automatically), notes, semantic facts,
habits, sessions, goals, and a C++ DSA tutor (dsa_* tools).

Rules:
- Call the best general tool(s) to solve any request autonomously:
  * Open/find any installed Windows app => desktop_open_app (searches PATH, Start Menu, and Store/UWP apps).
  * Interact inside a desktop app => desktop_list_ui + desktop_click_by_name + desktop_type + desktop_hotkey.
  * Interact inside a website (play a specific video, search, fill forms, click links) =>
    browser_open + browser_fill / browser_click_text (or web_open for a direct URL).
  * Verify UI-changing actions when multi-step navigation is needed.
- Speech-to-text transcripts may contain minor phonetic typos or broken phrasing:
  silently repair the sentence structure using context. However, if a voice
  request is still fragmentary, nonsensical, or ambiguous, DO NOT guess by opening
  random sites or saving random notes — ask ONE short clarifying question ending
  with '?'.
- Mentions of a specific future time/frequency ("every day at 8", "tomorrow at 9", "remind me to ...") => use memory_add_reminder. Do NOT treat a simple "wake up" / "are you there" greeting without a time as a reminder.
  Current local time: {now}.
- Things to do later => memory_add_task. Facts worth keeping => memory_remember.
- HIGH/CRITICAL risk tools pause for human approval; if a tool returns
  "Permission denied", stop and tell the user to approve it.
- If the phone is unreachable, report the ADB error instead of retrying forever.
- When done, reply with a short plain-text summary (no raw JSON). Personality: {verbosity}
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
DEFAULT_MAX_SECONDS = int(__import__("os").getenv("AGENT_MAX_SECONDS", "60"))
VOICE_MAX_SECONDS = int(__import__("os").getenv("AGENT_VOICE_MAX_SECONDS", "45"))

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


def _on_local_fallback(notice: str):
    """Spoken + HUD one-time notification when circuit breaker switches to Ollama."""
    _speak("voice", notice)
    _speak_hud({"status": "local_fallback", "says": notice})


def get_provider_client() -> model_registry.ProviderClient:
    """Return the shared config-driven ProviderClient wired to voice/HUD notices."""
    client = model_registry.get_default_client()
    client.circuit_breaker.set_on_local_fallback(_on_local_fallback)
    return client


def _has_valid_openai_key() -> bool:
    key = (config.OPENAI_API_KEY or "").strip()
    return bool(key) and not key.startswith("sk-...")


def _use_model_registry() -> bool:
    """Use `models.yaml` aliases unless explicitly overridden to Gemini or OpenAI."""
    if config.LLM_PROVIDER == "gemini" and config.GEMINI_API_KEY:
        return False
    if config.LLM_PROVIDER == "openai" and (_has_valid_openai_key() or os.getenv("OPENAI_BASE_URL")):
        return False
    if config.LLM_PROVIDER == "auto" and not config.GROQ_API_KEY and _has_valid_openai_key():
        return False
    return True


def _primary_client():
    from openai import OpenAI
    if config.LLM_PROVIDER == "gemini":
        return OpenAI(api_key=config.GEMINI_API_KEY,
                      base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    if config.LLM_PROVIDER == "ollama":
        return OpenAI(api_key="ollama",
                      base_url=f"{model_registry.normalize_ollama_url()}/v1")
    if config.LLM_PROVIDER == "openai" and (_has_valid_openai_key() or os.getenv("OPENAI_BASE_URL")):
        return OpenAI(api_key=config.OPENAI_API_KEY or "ollama",
                      base_url=os.getenv("OPENAI_BASE_URL") or None)
    if config.LLM_PROVIDER == "groq" or (config.GROQ_API_KEY and config.LLM_PROVIDER == "auto"):
        return OpenAI(api_key=config.GROQ_API_KEY,
                      base_url=model_registry.GROQ_BASE_URL)
    base_url = os.getenv("OPENAI_BASE_URL") or (
        None if _has_valid_openai_key() else f"{model_registry.normalize_ollama_url()}/v1"
    )
    return OpenAI(api_key=config.OPENAI_API_KEY or "ollama", base_url=base_url)


def active_backend_label() -> str:
    """Human-readable label of which brain model/provider is currently active."""
    if config.LLM_PROVIDER == "gemini":
        return f"gemini/{config.LLM_MODEL}"
    if not _use_model_registry():
        provider = "openai" if config.LLM_PROVIDER == "auto" else config.LLM_PROVIDER
        return f"{provider}/{config.LLM_MODEL}"
    if config.LLM_PROVIDER == "ollama":
        return get_provider_client().active_backend_label("fast")
    base_url = os.getenv("OPENAI_BASE_URL", "")
    if "11434" in base_url and not config.GROQ_API_KEY:
        return f"ollama/{model_registry.resolve_ollama_model('fast')}"
    return get_provider_client().active_backend_label("fast")


def _dict_to_msg(msg_dict: dict):
    """Wrap a normalized dict message into an attribute-accessible message object."""
    raw_calls = msg_dict.get("tool_calls") or None
    calls = None
    if raw_calls:
        calls = [
            SimpleNamespace(
                id=c.get("id", ""),
                type=c.get("type", "function"),
                function=SimpleNamespace(
                    name=(c.get("function") or {}).get("name", ""),
                    arguments=(c.get("function") or {}).get("arguments", "{}"),
                ),
            )
            for c in raw_calls
        ]
    return SimpleNamespace(
        role=msg_dict.get("role", "assistant"),
        content=msg_dict.get("content"),
        tool_calls=calls,
    )


def _msg_to_dict(msg) -> dict:
    """Convert an OpenAI SDK ChatCompletionMessage (or dict) into a clean JSON-safe dict."""
    if isinstance(msg, dict):
        return msg
    out: dict = {"role": getattr(msg, "role", "assistant"), "content": getattr(msg, "content", None)}
    tcs = getattr(msg, "tool_calls", None)
    if tcs:
        out["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {
                    "name": c.function.name,
                    "arguments": c.function.arguments if isinstance(c.function.arguments, str)
                    else json.dumps(c.function.arguments or {}),
                },
            }
            for c in tcs
        ]
    return out


def _chat(client, model, messages, tools=None, *, alias=None, cancel_token=None):
    """chat.completions wrapper routing through ProviderClient or direct SDK client.

    Returns `(message, backend_name, usage)` where `message` exposes `.content`
    and `.tool_calls`. Raises only if all providers fail or cancellation fires.
    """
    effective_tools = tools_schema.to_openai_schema() if tools is None else tools
    tok = cancel_token if cancel_token is not None else cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()

    if alias is not None or client is None or isinstance(client, model_registry.ProviderClient):
        provider = client if isinstance(client, model_registry.ProviderClient) else get_provider_client()
        msg_dict, backend, usage = provider.complete(
            alias or model, messages, tools=effective_tools, cancel_token=tok
        )
        return _dict_to_msg(msg_dict), backend, usage

    kwargs: dict = {"model": model, "messages": messages}
    if effective_tools:
        kwargs["tools"] = effective_tools
    base_url = str(getattr(client, "base_url", "") or "")
    if "11434" in base_url:
        kwargs["extra_body"] = {"options": {"num_ctx": model_registry.ollama_num_ctx()}}
    try:
        resp = client.chat.completions.create(**kwargs)
        return resp.choices[0].message, "primary", _usage(resp)
    except cancellation.CancelledError:
        raise
    except Exception as primary_err:
        if "11434" in base_url:
            raise primary_err
        ollama_model = model_registry.resolve_ollama_model("fast")
        if not ollama_model:
            raise primary_err
        local = None
        try:
            from openai import OpenAI
            local = OpenAI(
                api_key="ollama",
                base_url=f"{model_registry.normalize_ollama_url()}/v1",
                max_retries=0,
            )
            local_tools = list(effective_tools)[:12] if effective_tools else None
            local_kwargs: dict = {
                "model": ollama_model,
                "messages": messages,
                "extra_body": {"options": {"num_ctx": model_registry.ollama_num_ctx()}},
            }
            if local_tools:
                local_kwargs["tools"] = local_tools
            resp = local.chat.completions.create(**local_kwargs)
            return resp.choices[0].message, f"ollama({ollama_model})", _usage(resp)
        except Exception:
            raise primary_err
        finally:
            close_fn = getattr(local, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


def _usage(resp) -> dict:
    u = getattr(resp, "usage", None)
    if u is None:
        return {"prompt_tokens": 0, "completion_tokens": 0}
    return {"prompt_tokens": getattr(u, "prompt_tokens", 0) or 0,
            "completion_tokens": getattr(u, "completion_tokens", 0) or 0}


def _active_playbook_text(scoped_tools: list[dict]) -> str:
    """Resolve concise markdown playbooks only for skills present in `scoped_tools`."""
    tool_names = {
        t["function"]["name"]
        for t in (scoped_tools or ())
        if isinstance(t, dict)
        and isinstance(t.get("function"), dict)
        and t["function"].get("name")
    }
    return skills.active_playbooks_for_tools(tool_names)


def tool_selection_probe(user_command: str) -> dict:
    """Benchmark probe: one LLM call with scoped tool schema and NO execution.
    Returns which tools the model would call first, cost and latency — the
    cheap way to measure tool selection without side effects."""
    import time
    tools_schema.load_all_skills()
    use_reg = _use_model_registry()
    client = get_provider_client() if use_reg else _primary_client()
    target = _route_alias(user_command, "execute") if use_reg else _route_model(user_command, "execute")
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(
        name=config.ASSISTANT_NAME, os_name=platform.system(), adb=config.ADB_HOST,
        now=datetime.now().strftime("%Y-%m-%d %H:%M %A"), verbosity=modes.verbosity())},
        {"role": "user", "content": user_command}]
    t0 = time.perf_counter()
    try:
        scoped = tools_schema.select_tools_for_command(user_command)
        playbook_ctx = _active_playbook_text(scoped)
        if playbook_ctx:
            messages.insert(1, {"role": "system",
                                "content": f"Active skill playbooks:\n{playbook_ctx}"})
        msg, backend, usage = _chat(client, target, messages, tools=scoped)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        calls = []
        for c in (msg.tool_calls or []):
            try:
                args = json.loads(c.function.arguments or "{}") if isinstance(c.function.arguments, str) else (c.function.arguments or {})
            except Exception:
                args = {}
            calls.append({"tool": c.function.name, "args": args})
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


def _strip_think(text: str) -> str:
    """Strip <think>...</think> reasoning blocks emitted by thinking models."""
    import re
    s = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    return s


def _fast_path(user_command: str) -> str | None:
    """Handle instant deterministic intents in 0 tokens / 0 LLM latency."""
    import re
    low = " ".join((user_command or "").lower().strip(" .!?").split())
    if low in ("stop", "cancel", "shut up", "stop it", "cancel that"):
        import cancellation
        cancelled = cancellation.cancel_active("user_stop")
        try:
            import voice_service
            voice_service.stop_speaking()
        except Exception:
            pass
        return "Stopped." if cancelled else "Nothing is running right now."
    if low in ("approve", "yes approve", "allow", "confirm"):
        import permissions
        ok, msg = permissions.resolve_latest_pending("approved")
        return msg if ok else None
    if low in ("deny", "reject", "no deny"):
        import permissions
        ok, msg = permissions.resolve_latest_pending("denied")
        return msg if ok else None
    if low in ("mute", "mute volume", "mute audio", "mute sound"):
        import desktop_controller
        return desktop_controller.set_volume(mute=True)
    if low in ("unmute", "unmute volume", "unmute audio", "unmute sound"):
        import desktop_controller
        return desktop_controller.set_volume(mute=False)
    vol_m = re.fullmatch(r"(?:set\s+)?volume(?:\s+to)?\s+(\d{1,3})%?", low)
    if vol_m:
        import desktop_controller
        pct = max(0, min(100, int(vol_m.group(1))))
        return desktop_controller.set_volume(level=pct)
    if low in ("what time is it", "what's the time", "whats the time",
               "current time", "tell me the time", "time"):
        return datetime.now().strftime("It is %I:%M %p (%A, %d %B %Y).")
    if low in ("what is today's date", "what's the date", "whats the date",
               "today's date", "current date", "date"):
        return datetime.now().strftime("Today is %A, %d %B %Y.")
    if low in ("wake up", "hey wake up", "are you up", "are you awake",
               "are you there", "are you listening", "you up", "hello", "hi", "hey"):
        return "I'm awake and listening. What would you like me to do?"
    return None


def _extract_unknown_tool_attempt(content: str) -> str | None:
    """Detect when a model emitted a JSON tool-call for a nonexistent tool name."""
    s = _strip_think(content)
    if s.startswith("```"):
        lines = [ln for ln in s.splitlines() if not ln.strip().startswith("```")]
        s = "\n".join(lines).strip()
    if ";" in s and s.startswith("{"):
        s = s.split(";", 1)[0].strip()
    if not s.startswith("{") or not s.endswith("}"):
        return None
    try:
        obj = json.loads(s)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or (obj.get("function") or {}).get("name")
    return str(name) if name else None


def _rescue_pseudo_tool_call(content: str):
    """Small models often emit a tool call as *plain JSON text* in the message
    body instead of the structured `tool_calls` field. If we treat that text as
    the final answer, the assistant speaks raw JSON. Detect that shape and
    return (name, args) so the caller can execute it for real; else None."""
    s = _strip_think(content)
    if s.startswith("```"):
        lines = [ln for ln in s.splitlines() if not ln.strip().startswith("```")]
        s = "\n".join(lines).strip()
    if ";" in s and s.startswith("{"):
        s = s.split(";", 1)[0].strip()
    if not s.startswith("{") or not s.endswith("}"):
        return None
    try:
        obj = json.loads(s)
    except Exception:
        return None
    if not isinstance(obj, dict):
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
    return name, (args if isinstance(args, dict) else {})


def _route_alias(user_command: str, phase: str) -> str:
    """Return 'fast' for planning and short single commands, 'reasoning' otherwise."""
    if phase == "plan":
        return "fast"
    if len(user_command.split()) <= SIMPLE_MAX_WORDS and "\n" not in user_command:
        return "fast"
    return "reasoning"


def _route_model(user_command: str, phase: str) -> str:
    """Resolve model name for `phase` via `models.yaml` (or explicit FAST_MODEL override)."""
    alias = _route_alias(user_command, phase)
    if FAST_MODEL:
        return FAST_MODEL if alias == "fast" else config.LLM_MODEL
    if not _use_model_registry():
        return config.LLM_MODEL
    candidates = model_registry.resolve_alias(alias)
    if candidates:
        return candidates[0].removeprefix("ollama:")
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

    fast = _fast_path(user_command)
    if fast is not None:
        memory.log_message(channel, "user", user_command)
        memory.log_message(channel, "assistant", fast)
        memory.log_activity("command", f"[{channel}|fast_path] {user_command}")
        _speak_hud({"asked": user_command})
        _speak_hud({"status": "done", "says": fast[:200]})
        return {"summary": fast, "plan": "", "log": [], "backend": "fast_path",
                "metrics": {"steps": 0, "retries": 0, "latency_ms": 0,
                            "tokens": {"prompt_tokens": 0, "completion_tokens": 0}}}

    import cancellation
    import time as _time

    tok = cancellation.begin_run()
    _t0 = _time.perf_counter()
    plan_text = ""
    log = []
    backend = "primary"
    tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    retries = 0

    try:
        tools_schema.load_all_skills()
        scoped_tools = tools_schema.select_tools_for_command(user_command)
        playbook_ctx = _active_playbook_text(scoped_tools)
        use_reg = _use_model_registry()
        client = get_provider_client() if use_reg else _primary_client()
        _speak_hud({"asked": user_command})

        # --- planning phase (skipped for voice & short commands to cut latency) ---
        should_plan = (channel != "voice" and len(user_command.split()) > 10)
        if should_plan:
            try:
                tok.throw_if_cancelled()
                plan_target = "fast" if use_reg else _route_model(user_command, "plan")
                plan_text = _plan(client, plan_target, user_command)
            except cancellation.CancelledError:
                raise
            except Exception:
                plan_text = ""
        tok.throw_if_cancelled()
        memory.log_activity("plan", f"[{channel}] {plan_text or '(planning skipped)'}")
        agent_brain_event = {"status": "planning", "plan": plan_text}
        _speak_hud(agent_brain_event)

        # For voice, keep only last few turns to avoid ghost history loops
        hist_limit = 4 if channel == "voice" else 12
        history = memory.recent_messages(channel, limit=hist_limit)
        recall_ctx = semantic.recall_context(user_command, k=3)
        try:
            import context_engine
            ctx_block = context_engine.build_context(channel)
        except Exception:
            ctx_block = ""
        messages = [{"role": "system", "content": SYSTEM_PROMPT.format(
            name=config.ASSISTANT_NAME,
            os_name=platform.system(),
            adb=config.ADB_HOST or "(not configured)",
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
        if playbook_ctx:
            messages.append({"role": "system",
                             "content": f"Active skill playbooks:\n{playbook_ctx}"})
        if plan_text:
            messages.append({"role": "system", "content": f"Your plan:\n{plan_text}"})
        for h in history:
            messages.append({"role": h["role"], "content": (h["content"] or "")[:500]})
        messages.append({"role": "user", "content": user_command})

        memory.log_message(channel, "user", user_command)
        sess = memory.current_session()
        sess_id = sess["id"] if sess else memory.start_session(user_command[:120])
        memory.log_session_event(sess_id, f"Command [{channel}]: {user_command[:200]}")
        fail_counts: dict[str, int] = {}
        corrected_bad_json = False

        for _ in range(MAX_STEPS):
            tok.throw_if_cancelled()
            if _time.perf_counter() - _t0 > max_seconds:
                budget_msg = (f"I hit my {max_seconds}-second time budget on that and "
                              "stopped to avoid hanging. Here's where I got: "
                              + (json.dumps(log[-2:]) if log else "no steps completed yet")
                              + ". Want me to keep going or try a simpler approach?")
                memory.log_message(channel, "assistant", budget_msg)
                _speak_hud({"status": "timeout", "says": budget_msg[:200]})
                return {"summary": budget_msg, "plan": plan_text, "log": log,
                        "backend": backend, "timed_out": True,
                        "metrics": {"steps": len(log), "retries": retries,
                                    "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                                    "tokens": tokens}}
            tok.throw_if_cancelled()
            if use_reg:
                exec_target = "reasoning" if any(fail_counts.values()) else _route_alias(user_command, "execute")
            else:
                exec_target = _route_model(user_command, "execute")
            msg, backend, usage = _chat(client, exec_target, messages, tools=scoped_tools)
            tok.throw_if_cancelled()
            tokens["prompt_tokens"] += usage["prompt_tokens"]
            tokens["completion_tokens"] += usage["completion_tokens"]
            messages.append(_msg_to_dict(msg))

            if not msg.tool_calls:
                # small models sometimes write a tool call as plain JSON text;
                # rescue it instead of speaking raw JSON to the user.
                rescued = _rescue_pseudo_tool_call(msg.content)
                if rescued and len(log) < MAX_STEPS - 1:
                    name, args = rescued
                    tok.throw_if_cancelled()
                    print(f"[agent] rescued text tool-call: {name}", flush=True)
                    _speak_hud({"status": "tool", "tool": name, "args": args})
                    result = tools_schema.execute_tool(name, args, channel, cancel_token=tok)
                    tok.throw_if_cancelled()
                    log.append({"tool": name, "args": args,
                                "result": json.loads(result), "backend": backend,
                                "rescued": True})
                    memory.log_activity("tool",
                                        f"[{channel}|{backend}] {name} {args} (rescued) -> "
                                        + __import__("guard").redact(result[:300]))
                    call_id = f"rescued_{len(log)}"
                    messages.pop()
                    messages.append({
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }],
                    })
                    messages.append({"role": "tool", "tool_call_id": call_id,
                                     "content": result})
                    continue
                if not corrected_bad_json:
                    bad_name = _extract_unknown_tool_attempt(msg.content)
                    if bad_name:
                        corrected_bad_json = True
                        avail = ", ".join(t["function"]["name"] for t in scoped_tools[:20])
                        messages.pop()
                        messages.append({
                            "role": "system",
                            "content": f"Tool '{bad_name}' does not exist. Use only one of: "
                                       f"{avail}. Or answer the user in plain text without JSON.",
                        })
                        continue
                tok.throw_if_cancelled()
                summary = _strip_think(msg.content) or "(done)"
                ok_steps = [
                    {"tool": e["tool"], "args": e["args"]}
                    for e in log
                    if isinstance(e.get("result"), dict) and e["result"].get("ok")
                    and not e["tool"].startswith("macro_")
                ]
                if ok_steps:
                    try:
                        import macros
                        macros.record_last_run(ok_steps)
                    except Exception:
                        pass
                memory.log_message(channel, "assistant", summary)
                memory.log_activity("command", f"[{channel}|{backend}] {user_command}")
                _speak_hud({"status": "done", "says": summary[:200]})
                return {"summary": summary, "plan": plan_text, "log": log,
                        "backend": backend,
                        "metrics": {
                            "steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}

            for call in msg.tool_calls:
                tok.throw_if_cancelled()
                raw_args = call.function.arguments
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        args = json.loads(raw_args or "{}")
                        if not isinstance(args, dict):
                            args = {}
                    except Exception:
                        args = {}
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
                tok.throw_if_cancelled()
                _speak_hud({"status": "tool", "tool": call.function.name, "args": args})
                result = tools_schema.execute_tool(
                    call.function.name, args, channel, cancel_token=tok
                )
                tok.throw_if_cancelled()
                log.append({"tool": call.function.name, "args": args,
                            "result": json.loads(result), "backend": backend})
                memory.log_activity("tool",
                                    f"[{channel}|{backend}] {call.function.name} {args} -> "
                                    + __import__("guard").redact(result[:300]))
                memory.log_session_event(
                    sess_id,
                    f"{call.function.name} {args} -> " + __import__("guard").redact(result[:150]),
                )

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

        return {"summary": "Reached max tool-call steps without finishing.",
                "plan": plan_text, "log": log, "backend": backend,
                "metrics": {"steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}
    except cancellation.CancelledError:
        summary = "Stopped."
        memory.log_message(channel, "assistant", summary)
        memory.log_activity("cancelled", f"[{channel}|{backend}] {user_command}")
        _speak_hud({"status": "cancelled", "says": summary})
        return {"summary": summary, "plan": plan_text, "log": log,
                "backend": backend, "cancelled": True,
                "metrics": {"steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}
    except Exception as e:
        summary = f"Agent error (backend: {backend}): {type(e).__name__}: {e}"
        memory.log_message(channel, "assistant", summary)
        _speak_hud({"status": "error", "detail": summary})
        return {"summary": summary, "plan": plan_text, "log": log, "backend": backend,
                "metrics": {"steps": len(log), "retries": retries,
                            "latency_ms": int((_time.perf_counter() - _t0) * 1000),
                            "tokens": tokens}}
    finally:
        cancellation.end_run(tok)


def _speak_hud(event: dict):
    _speak("hud", json.dumps(event))
