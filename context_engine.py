"""Context engine: assembles a situational-awareness block (user state, active
app, recent work, sessions, goals, upcoming reminders, mode) that is injected
into the agent's system prompt on every command. This is what lets "open it"
and "continue what I was doing" actually work."""

import platform
from datetime import datetime

import memory
import modes


def build_context(channel: str = "api") -> str:
    """Primary source: the canonical JarvisState snapshot. Extra sections that
    are prompt-specific (conversation-anchored hints, upcoming reminders) are
    appended here rather than re-derived by callers."""
    lines = []
    try:
        import jarvis_state
        lines.append(jarvis_state.context_block())
    except Exception:
        pass  # fall through to the legacy inline sections below
    try:
        import projects
        wip = projects.what_was_i_working_on()
        if wip and wip != "No recent work found.":
            lines.append("RECENT WORK:\n" + wip[:600])
    except Exception:
        pass
    try:
        import memory
        rems = memory.list_reminders()[:3]
        if rems:
            lines.append("Upcoming: " + "; ".join(f"{r['text']} @ {r['fire_at']}"
                                                  for r in rems))
    except Exception:
        pass
    try:
        import confidence
        lines.append(confidence.prompt_guidance())
    except Exception:
        pass
    lines.append("Interpret vague references ('it', 'that', 'continue') using "
                 "this context and the conversation history. When acting on an "
                 "interpretation, state it in one short clause.")
    return "\n".join(lines)
