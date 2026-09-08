"""JarvisState: ONE canonical live-state snapshot (Phase: JarvisState).

Every subsystem that needs situational awareness reads get_state() instead of
independently polling devices, memory, git, DSA, etc. The context engine and
the confidence engine both build on this.

Sections: user / session / device / workspace / goals / learning / pending.
Failures are isolated per section: a dead watcher must never blank the rest.
"""

import platform
import threading
import time
from datetime import datetime

_state_cache: dict = {}
_cache_ts: float = 0.0
_lock = threading.Lock()
_TTL_S = 10  # sections are cheap; re-build at most every 10s


def _section_user() -> dict:
    out = {"mode": "normal"}
    try:
        import modes
        out["mode"] = modes.current_mode()
    except Exception:
        pass
    try:
        import system_watcher
        st = system_watcher.get_state()
        idle = st.get("idle_seconds", 0)
        out["activity"] = "away" if idle > 300 else "idle" if idle > 60 else "active"
        out["idle_seconds"] = idle
        out["foreground_window"] = st.get("fg_window")
    except Exception:
        out["activity"] = "unknown"
    return out


def _section_session() -> dict:
    out = {"active": None, "recent_events": []}
    try:
        import memory
        sess = memory.current_session()
        if sess:
            out["active"] = {"id": sess["id"], "goal": sess["goal"],
                             "started": sess["started"]}
            out["recent_events"] = [e["text"][:150]
                                    for e in sess["events"][-5:]]
    except Exception:
        pass
    return out


def _section_device() -> dict:
    out = {"os": platform.system()}
    try:
        import event_bus
        s = event_bus.get_state()
        out["android"] = {"connected": s.get("adb_connected", False),
                          "battery": s.get("phone_battery")}
        out["cpu_pct"] = s.get("cpu_pct")
    except Exception:
        out["android"] = {"connected": False, "battery": None}
    return out


def _section_workspace() -> dict:
    """Active application + detected project from the projects index."""
    out = {"active_application": None, "active_project": None, "active_files": []}
    try:
        import system_watcher
        fg = system_watcher.get_state().get("fg_window") or ""
        out["active_application"] = fg[:120] or None
    except Exception:
        pass
    try:
        import projects
        idx = projects.get_index()
        out["active_project"] = projects.match_foreground(
            idx, out.get("active_application") or "")
        out["projects_count"] = len(idx.get("projects", []))
    except Exception:
        pass
    return out


def _section_goals() -> dict:
    out = {"active_goals": []}
    try:
        import memory
        for g in memory.list_goals("active")[:3]:
            pending = [s["title"] for s in g.get("subgoals", []) if not s["done"]]
            out["active_goals"].append({"title": g["title"],
                                        "progress": g.get("progress", 0),
                                        "deadline": g.get("deadline"),
                                        "pending": pending[:3]})
    except Exception:
        pass
    return out


def _section_learning() -> dict:
    out = {}
    try:
        import dsa
        prof = dsa.skill_profile()
        out = {"overall": prof["overall"],
               "problems_solved": prof["problems_solved"],
               "weakest": prof["weakest"][:2],
               "due_reviews": dsa.review_count(),
               "recommendation": dsa.recommend_next()[:200]}
    except Exception:
        pass
    return out


def _section_pending() -> dict:
    out = {"approvals": 0, "reminders": 0, "reminders_due_now": 0}
    try:
        import memory
        out["approvals"] = len(memory.pending_approvals())
        rems = memory.list_reminders()
        now = datetime.now().isoformat(timespec="seconds")
        out["reminders"] = len(rems)
        out["reminders_due_now"] = sum(1 for r in rems if r["fire_at"] <= now)
    except Exception:
        pass
    return out


_SECTIONS = {"user": _section_user, "session": _section_session,
             "device": _section_device, "workspace": _section_workspace,
             "goals": _section_goals, "learning": _section_learning,
             "pending": _section_pending}


def get_state(force: bool = False) -> dict:
    global _state_cache, _cache_ts
    now = time.time()
    if not force and _state_cache and now - _cache_ts < _TTL_S:
        return dict(_state_cache)
    snap = {"ts": datetime.now().isoformat(timespec="seconds"),
            "user": {}, "session": {}, "device": {}, "workspace": {},
            "goals": {}, "learning": {}, "pending": {}}
    for name, fn in _SECTIONS.items():
        try:
            snap[name] = fn()
        except Exception as e:
            snap[name] = {"error": f"{type(e).__name__}: {e}"}
    with _lock:
        _state_cache = snap
        _cache_ts = now
    return dict(snap)


def context_block() -> str:
    """Compact textual snapshot for the LLM system prompt."""
    s = get_state()
    lines = [f"JARVIS STATE @ {s['ts']}"]
    u = s["user"]
    lines.append(f"User: {u.get('activity', '?')}, mode={u.get('mode')}"
                 + (f", focused on: {u['foreground_window'][:80]}"
                    if u.get("foreground_window") else ""))
    d = s["device"]
    lines.append(f"Devices: {d.get('os')} | android "
                 f"{'connected' if d.get('android', {}).get('connected') else 'disconnected'}"
                 + (f" ({d['android']['battery']}%)" if d.get("android", {}).get("battery") else ""))
    w = s["workspace"]
    if w.get("active_project"):
        lines.append(f"Active project: {w['active_project']}")
    sess = s["session"]
    if sess.get("active"):
        lines.append(f"Session #{sess['active']['id']}: {sess['active'].get('goal') or '(no goal)'}"
                     + (" | recent: " + "; ".join(sess["recent_events"][-3:])
                        if sess["recent_events"] else ""))
    g = s["goals"]
    if g.get("active_goals"):
        g0 = g["active_goals"][0]
        lines.append(f"Top goal: '{g0['title']}' {g0['progress']}%"
                     + (f" deadline {g0['deadline']}" if g0["deadline"] else ""))
    l = s["learning"]
    if l:
        lines.append(f"DSA: {l.get('overall', 0)}/100, {l.get('due_reviews', 0)} reviews due"
                     + (f", weakest: {', '.join(l['weakest'])}" if l.get("weakest") else ""))
    p = s["pending"]
    if p.get("approvals") or p.get("reminders_due_now"):
        lines.append(f"Pending: {p['approvals']} approval(s), "
                     f"{p['reminders_due_now']} reminder(s) due NOW")
    return "\n".join(lines)


if __name__ == "__main__":
    import json
    print(json.dumps(get_state(force=True), indent=2))
