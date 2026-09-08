"""Macro synthesis: compile successful multi-step tool traces into deterministic
zero-token scripts; replay them instantly; heal via the LLM when the UI changed.

- macro_save(name): compiles the tool-call sequence of the most recent agent
  run into a replayable macro (stored in SQLite via memory notes table? no —
  dedicated store in data/macros/*.json).
- macro_run(name): executes the steps directly through the tool dispatcher.
  On failure, returns the failing step so the agent can re-plan and re-save.
"""

import json
import os
import re

import config
import memory
import tools_schema

MACRO_DIR = os.path.join(config.DATA_DIR, "macros")
os.makedirs(MACRO_DIR, exist_ok=True)

MAX_STEPS = 25


def _path(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", name)
    return os.path.join(MACRO_DIR, f"{safe}.json")


def save_from_last_run(name: str) -> str:
    """Compile the most recent agent run's successful tool sequence."""
    steps = []
    for a in memory.recent_activity(200):
        if a["kind"] != "tool":
            continue
        m = re.match(r"\[[^\]]+\] (\w+) (\{.*\}) -> (.*)", a["detail"], re.S)
        if not m:
            continue
        tool, args_s, result_s = m.groups()
        try:
            ok = json.loads(result_s).get("ok", False)
        except Exception:
            ok = False
        steps.append({"tool": tool, "args": json.loads(args_s), "ok": ok})
    good = [s for s in reversed(steps) if s["ok"]][:MAX_STEPS]
    if not good:
        return "No successful tool steps found in recent activity to compile."
    macro = {"name": name, "compiled": memory.get_pref("macro_time") or
             __import__("datetime").datetime.now().isoformat(timespec="seconds"),
             "steps": [{"tool": s["tool"], "args": s["args"]} for s in reversed(good)]}
    with open(_path(name), "w") as f:
        json.dump(macro, f, indent=2)
    return f"Macro '{name}' saved with {len(macro['steps'])} deterministic steps."


def run_macro(name: str) -> str:
    path = _path(name)
    if not os.path.exists(path):
        return f"Macro '{name}' does not exist."
    with open(path) as f:
        macro = json.load(f)
    for i, step in enumerate(macro["steps"], 1):
        result = json.loads(tools_schema.execute_tool(step["tool"], step["args"],
                                                      channel="macro"))
        if result.get("error"):
            return (f"Macro '{name}' broke at step {i} ({step['tool']}): "
                    f"{result['error']}. Re-plan the task, then "
                    f"macro_save('{name}') to heal and recompile it.")
    return f"Macro '{name}' executed {len(macro['steps'])} steps successfully."


def list_macros() -> list[str]:
    return sorted(os.path.splitext(f)[0] for f in os.listdir(MACRO_DIR)
                  if f.endswith(".json"))
