"""Skill loader: every file in skills/ exposing TOOLS (list of dicts with
name/description/params/handler/risk) is auto-registered into the tool registry
at import time. Drop a .py file in skills/ and restart — no core edits needed."""

import importlib
import os
import pkgutil
import sys

skills_pkg = sys.modules[__name__]

MAX_PLAYBOOK_LINES = 40
MAX_PLAYBOOK_CHARS = 2000
MAX_TOTAL_PLAYBOOK_CHARS = 4500
_MANIFESTS: dict[str, dict] = {}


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


def register_manifest(name: str, manifest: dict, playbook_path: str | None = None) -> dict:
    """Register a skill manifest (triggers, tools, risk_defaults) and optional
    `<domain>.md` playbook path for progressive prompt injection."""
    m = dict(manifest or {})
    if playbook_path is None:
        raw_pb = m.get("playbook_path")
        pb = str(raw_pb) if raw_pb else os.path.join(os.path.dirname(__file__), f"{name}.md")
    else:
        pb = str(playbook_path) if playbook_path else None
    entry = {
        "name": name,
        "triggers": [str(t).lower() for t in (m.get("triggers") or []) if str(t).strip()],
        "tools": [str(t) for t in (m.get("tools") or []) if str(t).strip()],
        "risk_defaults": dict(m.get("risk_defaults") or {}),
        "verification": m.get("verification"),
        "fallback_path": m.get("fallback_path"),
        "playbook_path": pb,
    }
    _MANIFESTS[name] = entry
    return entry


def get_manifests() -> dict[str, dict]:
    """Return registered skill manifests keyed by skill domain name."""
    return dict(_MANIFESTS)


def clear_manifests() -> None:
    """Clear registered skill manifests."""
    _MANIFESTS.clear()


def _read_concise_playbook(path: str | None) -> str:
    """Read a markdown playbook file capped to <= 40 lines and <= 2000 chars."""
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return ""
    lines = [ln.rstrip() for ln in raw.strip().splitlines()]
    snippet = "\n".join(lines[:MAX_PLAYBOOK_LINES]).strip()
    if len(snippet) > MAX_PLAYBOOK_CHARS:
        snippet = snippet[:MAX_PLAYBOOK_CHARS].rstrip()
    return snippet


def active_playbooks_for_tools(tool_names: set[str]) -> str:
    """Return concatenated concise playbooks for skills whose tools are active."""
    active = set(tool_names or ())
    if not active or not _MANIFESTS:
        return ""
    blocks: list[str] = []
    total_chars = 0
    for name, entry in _MANIFESTS.items():
        manifest_tools = set(entry.get("tools") or ())
        if not (manifest_tools & active):
            continue
        snippet = _read_concise_playbook(entry.get("playbook_path"))
        if not snippet:
            continue
        block = f"### Skill Playbook: {name}\n{snippet}"
        remaining = MAX_TOTAL_PLAYBOOK_CHARS - total_chars
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining].rstrip()
        blocks.append(block)
        total_chars += len(block) + 2
    return "\n\n".join(blocks)
