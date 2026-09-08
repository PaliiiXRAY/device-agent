"""Skill loader: every file in skills/ exposing TOOLS (list of dicts with
name/description/params/handler/risk) is auto-registered into the tool registry
at import time. Drop a .py file in skills/ and restart — no core edits needed."""

import importlib
import pkgutil
import sys

skills_pkg = sys.modules[__name__]


def load_skills() -> list[str]:
    """Import all skill modules; they register themselves via skills.register().
    Returns the list of skill module names loaded."""
    loaded = []
    for mod in pkgutil.iter_modules(skills_pkg.__path__):
        if mod.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"skills.{mod.name}")
            loaded.append(mod.name)
        except Exception as e:  # one broken skill must not kill the agent
            print(f"[skills] failed to load '{mod.name}': {e}")
    return loaded


# --- registration target (filled by tools_schema at startup) ---
_TOOL_SINK = None


def set_sink(fn):
    global _TOOL_SINK
    _TOOL_SINK = fn


def register(name, description, params, handler, risk="medium"):
    if _TOOL_SINK:
        _TOOL_SINK(name, description, params, handler, risk)
