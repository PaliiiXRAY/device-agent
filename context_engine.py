"""Context engine: assembles a situational-awareness block (user state, active
app, recent work, sessions, goals, upcoming reminders, mode) that is injected
into the agent's system prompt on every command. This is what lets "open it"
and "continue what I was doing" actually work."""

import platform
from datetime import datetime

import memory
import modes


def build_context(channel: str = "api") -> str:
    lines = [f"CURRENT CONTEXT @ {datetime.now().strftime('%Y-%m-%d %H:%M %A')}"]

    # --- device / user activity ---
    try:
        import system_watcher
        st = system_watcher.get_state()
        idle = st.get("idle_seconds", 0)
        user_state = ("away" if idle > 300 else
                      "idle" if idle > 60 else "active")
        lines.append(f"User: {user_state} (idle {idle}s), mode={modes.current_mode()}")
        if st.get("fg_window"):
            lines.append(f"Foreground window: {st['fg_window']}")
        if st.get("clipboard"):
            lines.append(f"Clipboard (recent): {st['clipboard'][:120]!r}")
    except Exception:
        lines.append(f"User state: unknown, mode={modes.current_mode()}")
    lines.append(f"Desktop OS: {platform.system()}")

    try:
        import event_bus
        ev = event_bus.get_state()
        lines.append(f"Phone: {'connected' if ev.get('adb_connected') else 'disconnected'}"
                     + (f", battery {ev.get('phone_battery')}%" if ev.get("phone_battery") else ""))
    except Exception:
        pass

    # --- working session ---
    try:
        sess = memory.current_session()
        if sess:
            recent = "; ".join(e["text"] for e in sess["events"][-4:]) or "(no events yet)"
            lines.append(f"Active session #{sess['id']}"
                         + (f" goal: {sess['goal']}" if sess["goal"] else "")
                         + f" | recent: {recent[:300]}")
        else:
            last = memory.last_finished_session()
            if last:
                lines.append(f"Last session #{last['id']} ended {last['ended']}: "
                             f"{(last.get('summary') or '; '.join(e['text'] for e in last['events'][-2:]))[:200]}")
    except Exception:
        pass

    # --- goals ---
    try:
        goals = memory.list_goals("active")
        if goals:
            g = goals[0]
            pending = [s["title"] for s in g["subgoals"] if not s["done"]]
            lines.append(f"Top goal: '{g['title']}' {g['progress']}% "
                         + (f"deadline {g['deadline']}" if g["deadline"] else "")
                         + (f" | pending: {', '.join(pending[:4])}" if pending else ""))
    except Exception:
        pass

    # --- upcoming reminders ---
    try:
        rems = memory.list_reminders()[:3]
        if rems:
            lines.append("Upcoming: " + "; ".join(f"{r['text']} @ {r['fire_at']}" for r in rems))
    except Exception:
        pass

    # --- very recent activity (for pronoun/it resolution) ---
    try:
        acts = memory.recent_activity(6)
        tools = [a["detail"] for a in acts if a["kind"] == "tool"][:3]
        if tools:
            lines.append("Just did: " + " | ".join(t[:100] for t in tools))
    except Exception:
        pass

    lines.append("Interpret vague references ('it', 'that', 'continue') using "
                 "this context and the conversation history.")
    return "\n".join(lines)
