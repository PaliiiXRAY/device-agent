"""Tool registry: built-in tools + auto-loaded skills, all with risk levels.
`execute_tool` enforces the permission system (see permissions.py)."""

import inspect
import json
import re

import desktop_controller as desktop
import memory
import mobile_controller as mobile
import permissions
import semantic
import skills as skills_pkg

TOOLS: list[dict] = [
    {"name": "mobile_dial",
     "description": "Open the phone dialer pre-filled with a number or contact name (never auto-places the call).",
     "params": {"number_or_contact": {"type": "string", "required": True}}},
    {"name": "mobile_open_sms",
     "description": "Open the phone SMS composer pre-filled with a recipient (phone or contact name) and optional message text (never auto-sends).",
     "params": {"number_or_contact": {"type": "string", "required": True},
                "text": {"type": "string"}}},
    {"name": "mobile_read_notifications", "description": "Dump recent Android notifications as text.",
     "params": {}},
    {"name": "mobile_open_app", "description": "Launch an app on the phone by package name (e.g. com.whatsapp).",
     "params": {"package_name": {"type": "string"}}},
    {"name": "mobile_wake_and_unlock", "description": "Wake the Android phone and unlock it (optionally with a PIN).",
     "params": {"pin": {"type": "string"}}},
    {"name": "mobile_list_devices",
     "description": "List Android devices attached via USB or Wi-Fi ADB (`adb devices -l`).",
     "params": {}},
    {"name": "mobile_tap_by_text", "description": "Tap a phone UI element by its visible text "
     "(uses the Android UI hierarchy — no coordinates needed).",
     "params": {"text": {"type": "string"}}},
    {"name": "mobile_tap_by_id", "description": "Tap a phone UI element by resource-id "
     "(e.g. 'com.whatsapp:id/send').",
     "params": {"resource_id": {"type": "string"}}},
    {"name": "mobile_read_screen_text", "description": "Read all visible text on the phone screen "
     "from the UI hierarchy.", "params": {}},
    {"name": "mobile_screenshot", "description": "Screenshot the phone screen; returns a local PNG path.",
     "params": {}},
    {"name": "mobile_tap", "description": "Tap the phone screen at (x, y) coordinates.",
     "params": {"x": {"type": "integer"}, "y": {"type": "integer"}}},
    {"name": "mobile_type_text", "description": "Type text into the focused field on the phone.",
     "params": {"text": {"type": "string"}}},
    {"name": "mobile_press_key", "description": "Send an Android keyevent: 4=back, 3=home, 26=power, 66=enter.",
     "params": {"keycode": {"type": "string"}}},
    {"name": "mobile_shell", "description": "Run an arbitrary `adb shell` command on the phone. Use sparingly.",
     "params": {"shell_cmd": {"type": "string"}}},

    {"name": "desktop_run_command", "description": "Run a terminal/PowerShell command on the desktop. Use sparingly.",
     "params": {"cmd": {"type": "string"}}},
    {"name": "desktop_open_app", "description": "Open a desktop application by name.",
     "params": {"app_name": {"type": "string"}}},
    {"name": "desktop_hotkey", "description": "Press a keyboard shortcut on the desktop, e.g. 'ctrl+s'.",
     "params": {"keys": {"type": "string"}}},
    {"name": "desktop_type", "description": "Type text on the desktop into the focused window.",
     "params": {"text": {"type": "string"}}},
    {"name": "desktop_click", "description": "Click the desktop screen at (x, y).",
     "params": {"x": {"type": "integer"}, "y": {"type": "integer"}}},
    {"name": "desktop_screenshot", "description": "Screenshot the desktop; returns a PNG path.",
     "params": {}},
    {"name": "desktop_stats", "description": "Get desktop system stats (OS, uptime, memory).",
     "params": {}},
    {"name": "desktop_notify", "description": "Show a Windows toast notification on the desktop.",
     "params": {"title": {"type": "string"}, "message": {"type": "string"}}},
    {"name": "desktop_list_ui", "description": "Inspect interactive UI elements (buttons, inputs, tabs) "
     "of the active or named Windows app using Windows UI Automation.",
     "params": {"window_title": {"type": "string"}}},
    {"name": "desktop_click_by_name", "description": "Find and click/invoke a Windows UI element by "
     "its visible label via UI Automation (more reliable than pixel coordinates).",
     "params": {"name": {"type": "string"}, "window_title": {"type": "string"}}},
    {"name": "desktop_volume", "description": "Get or set Windows speaker volume (0-100) and mute state.",
     "params": {"level": {"type": "integer"}, "mute": {"type": "boolean"}}},
    {"name": "vision_describe_screen", "description": "Look at the latest desktop screenshot and answer a question about it.",
     "params": {"question": {"type": "string"}}},
    {"name": "vision_find_and_click", "description": "Find a named UI element on the desktop screen and click it.",
     "params": {"target": {"type": "string"}}},

    {"name": "memory_add_task", "description": "Add a task to the user's to-do list.",
     "params": {"title": {"type": "string"}, "due": {"type": "string"}}},
    {"name": "memory_complete_task", "description": "Mark a task done by its id.",
     "params": {"task_id": {"type": "integer"}}},
    {"name": "memory_list_tasks", "description": "List the user's tasks (status: open|done|all).",
     "params": {"status": {"type": "string"}}},
    {"name": "memory_add_reminder", "description": "Schedule a reminder that fires automatically. "
     "fire_at 'YYYY-MM-DD HH:MM' local. repeat: once|hourly|daily|weekly. "
     "Prefix text with 'run:' to make it an automation command.",
     "params": {"text": {"type": "string"}, "fire_at": {"type": "string"}, "repeat": {"type": "string"}}},
    {"name": "memory_list_reminders", "description": "List active reminders.", "params": {}},
    {"name": "memory_add_note", "description": "Save a note to long-term memory.",
     "params": {"title": {"type": "string"}, "content": {"type": "string"}, "tags": {"type": "string"}}},
    {"name": "memory_search_notes", "description": "Keyword-search saved notes.",
     "params": {"query": {"type": "string"}}},
    {"name": "memory_remember", "description": "Save a fact/preference to semantic memory "
     "(e.g. 'User prefers dark mode', 'Rahul's birthday is May 3').",
     "params": {"content": {"type": "string"}, "tags": {"type": "string"}}},
    {"name": "memory_recall", "description": "Semantic search over everything remembered "
     "(facts, notes). Use for 'what did I decide about X' questions.",
     "params": {"query": {"type": "string"}}},
    {"name": "memory_habit_done", "description": "Mark a daily habit done (tracks streaks).",
     "params": {"name": {"type": "string"}}},
    {"name": "memory_daily_briefing", "description": "Today's briefing: tasks, reminders, habits.",
     "params": {}},
    {"name": "memory_log_activity", "description": "Record an event in the activity journal.",
     "params": {"kind": {"type": "string"}, "detail": {"type": "string"}}},
    {"name": "memory_recent_activity", "description": "Recall recent activity entries.",
     "params": {"limit": {"type": "integer"}}},
    {"name": "event_add_rule", "description": "Create a condition-based automation. "
     "when_expr uses state vars: phone_battery, adb_connected, cpu_pct, hour, "
     "new_downloads. Example: 'phone_battery is not None and phone_battery < 20'. "
     "then_cmd is a natural-language command executed when it fires.",
     "params": {"name": {"type": "string"}, "when_expr": {"type": "string"},
                "then_cmd": {"type": "string"}, "cooldown_s": {"type": "integer"}}},
    {"name": "event_list_rules", "description": "List event-driven automation rules.",
     "params": {}},

    {"name": "context_now", "description": "Get the full current-situation context "
     "(user activity, foreground app, session, goals, upcoming items).",
     "params": {}},

    {"name": "session_start", "description": "Start a named working session "
     "(e.g. 'JARVIS development'). Ends any previous session.",
     "params": {"goal": {"type": "string"}}},
    {"name": "session_handoff", "description": "Answer 'where did we leave off': "
     "returns the current/last working session with its timeline and summary.",
     "params": {}},
    {"name": "session_end", "description": "End the current working session with a summary.",
     "params": {"summary": {"type": "string"}}},

    {"name": "goal_add", "description": "Create a long-running goal with optional "
     "deadline (YYYY-MM-DD) and subgoal list. The agent will track and manage it.",
     "params": {"title": {"type": "string"}, "deadline": {"type": "string"},
                "subgoals": {"type": "string", "desc": "comma-separated subgoal titles"}}},
    {"name": "goal_update", "description": "Update a goal: set progress %, mark a "
     "subgoal done by (partial) title, or pause/complete it.",
     "params": {"goal_id": {"type": "integer"}, "progress": {"type": "integer"},
                "subgoal_done": {"type": "string"}, "status": {"type": "string"}}},
    {"name": "goal_list", "description": "List goals (status: active|done|paused|all).",
     "params": {"status": {"type": "string"}}},

    {"name": "mobile_triage_notifications", "description": "Read phone notifications and "
     "classify them into important / normal / ignore; summarize the important ones.",
     "params": {}},

    {"name": "macro_save", "description": "Compile the last agent run's successful tool "
     "sequence into a deterministic replayable macro (zero tokens, instant).",
     "params": {"name": {"type": "string"}}},
    {"name": "macro_run", "description": "Execute a saved macro. If it broke (UI changed), "
     "re-plan the task with the LLM, then macro_save again to heal it.",
     "params": {"name": {"type": "string"}}},
    {"name": "macro_list", "description": "List saved macros.", "params": {}},

    {"name": "background_run", "description": "Run a command as a background sub-agent "
     "(non-blocking). You get notified when it finishes; use background_status to check.",
     "params": {"command": {"type": "string"}}},
    {"name": "background_status", "description": "Status of background sub-agent tasks.",
     "params": {}},

    {"name": "screen_history_search", "description": "Search recent on-screen text history "
     "(local OCR index) for a phrase, e.g. 'what was that URL I saw?'.",
     "params": {"query": {"type": "string"}, "minutes": {"type": "integer"}}},
]

# name -> handler
_REGISTRY: dict = {
    "mobile_wake_and_unlock": mobile.wake_and_unlock,
    "mobile_open_app": mobile.open_app,
    "mobile_tap": mobile.tap_screen,
    "mobile_type_text": mobile.type_text,
    "mobile_press_key": mobile.press_key,
    "mobile_screenshot": mobile.take_screenshot,
    "mobile_tap_by_text": mobile.tap_by_text,
    "mobile_tap_by_id": mobile.tap_by_id,
    "mobile_read_screen_text": mobile.read_screen_text,
    "mobile_read_notifications": mobile.read_notifications,
    "mobile_shell": mobile.send_shell,
    "mobile_dial": mobile.open_dialer,
    "mobile_open_sms": mobile.open_sms_composer,
    "mobile_list_devices": mobile.list_devices,
    "desktop_run_command": desktop.run_terminal_command,
    "desktop_open_app": desktop.open_application,
    "desktop_hotkey": desktop.press_hotkey,
    "desktop_type": desktop.type_on_desktop,
    "desktop_click": desktop.click_screen,
    "desktop_screenshot": desktop.take_screenshot,
    "desktop_stats": desktop.get_system_stats,
    "desktop_list_ui": desktop.list_ui_elements,
    "desktop_click_by_name": desktop.click_ui_element,
    "desktop_volume": desktop.set_volume,
    "memory_add_task": lambda title, due=None: f"Task #{memory.add_task(title, due)} saved: {title}",
    "memory_complete_task": memory.complete_task,
    "memory_list_tasks": memory.list_tasks,
    "memory_add_reminder": lambda text, fire_at, repeat="once":
        f"Reminder #{memory.add_reminder(text, fire_at, repeat)} scheduled for {fire_at} ({repeat}).",
    "memory_list_reminders": memory.list_reminders,
    "memory_add_note": memory.add_note,
    "memory_search_notes": memory.search_notes,
    "memory_remember": semantic.remember,
    "memory_recall": semantic.recall,
    "memory_habit_done": memory.habit_done,
    "memory_daily_briefing": memory.daily_briefing,
    "memory_log_activity": memory.log_activity,
    "memory_recent_activity": memory.recent_activity,
}


def _desktop_notify(title: str, message: str) -> str:
    import os
    import subprocess
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null; "
        "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$t.GetElementsByTagName('text').Item(0).AppendChild("
        "$t.CreateTextNode($env:JARVIS_NOTIFY_TITLE))|Out-Null; "
        "$t.GetElementsByTagName('text').Item(1).AppendChild("
        "$t.CreateTextNode($env:JARVIS_NOTIFY_MSG))|Out-Null; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'Jarvis').Show($t)"
    )
    env = os.environ.copy()
    env["JARVIS_NOTIFY_TITLE"] = str(title or "")[:200]
    env["JARVIS_NOTIFY_MSG"] = str(message or "")[:500]
    subprocess.run(["powershell", "-NoProfile", "-Command", script],
                   capture_output=True, env=env, timeout=15)
    return "Notification shown."


_REGISTRY["desktop_notify"] = _desktop_notify


def _vision_describe(question: str) -> str:
    import vision
    path = desktop.take_screenshot()
    answer = vision.describe_screenshot(path, question)
    return answer or f"Vision unavailable; screenshot saved to {path}"


def _vision_find_and_click(target: str) -> str:
    import vision
    path = desktop.take_screenshot()
    loc = vision.find_element(path, target)
    if loc is None:
        return "Vision unavailable — could not locate element."
    if not loc.get("found"):
        return f"Element not found: {loc.get('reason', 'unknown')}"
    desktop.click_screen(int(loc["x"]), int(loc["y"]))
    return f"Found '{target}' at ({loc['x']}, {loc['y']}) and clicked: {loc.get('reason', '')}"


_REGISTRY["vision_describe_screen"] = _vision_describe
_REGISTRY["vision_find_and_click"] = _vision_find_and_click


def _event_add_rule(name: str, when_expr: str, then_cmd: str, cooldown_s: int = 300):
    import event_bus
    rid, msg = event_bus.add_rule_checked(name, when_expr, then_cmd, cooldown_s)
    return msg if rid == -1 else f"Rule #{rid} saved: {msg}"


def _event_list_rules():
    import event_bus
    return event_bus.memory.list_rules(enabled_only=False)


_REGISTRY["event_add_rule"] = _event_add_rule
_REGISTRY["event_list_rules"] = _event_list_rules


# ---- context / sessions / goals / triage ----
def _context_now() -> str:
    import context_engine
    return context_engine.build_context()


def _session_start(goal: str = "") -> str:
    sid = memory.start_session(goal)
    return f"Session #{sid} started" + (f": {goal}" if goal else "")


def _session_handoff() -> str:
    sess = memory.current_session() or memory.last_finished_session()
    if sess is None:
        return "No recorded sessions yet."
    lines = [f"Session #{sess['id']} ({sess['started']} -> {sess.get('ended') or 'ongoing'})"]
    if sess.get("goal"):
        lines.append(f"Goal: {sess['goal']}")
    lines += [f"  {e['ts']}  {e['text']}" for e in sess["events"][-12:]]
    if sess.get("summary"):
        lines.append(f"Summary: {sess['summary']}")
    return "\n".join(lines)


def _session_end(summary: str = "") -> str:
    sid = memory.end_session(summary)
    return f"Session #{sid} ended." if sid != -1 else "No open session."


def _goal_add(title: str, deadline: str = "", subgoals: str = "") -> str:
    subs = [s.strip() for s in subgoals.split(",") if s.strip()] if subgoals else None
    gid = memory.add_goal(title, deadline, subs)
    return f"Goal #{gid} created: {title}" + (f" (deadline {deadline})" if deadline else "")


def _goal_update(goal_id: int, progress: int = None, subgoal_done: str = None,
                 status: str = None) -> str:
    return memory.update_goal(goal_id, progress=progress, status=status,
                              subgoal_done=subgoal_done)


def _goal_list(status: str = "active") -> list:
    return memory.list_goals(status)


def _triage() -> str:
    dump = mobile.read_notifications()
    try:
        import agent_brain
        client = agent_brain.get_client()
        resp = client.chat.completions.create(
            model=__import__("os").getenv("LLM_MODEL_FAST",
                                          __import__("config").LLM_MODEL),
            messages=[{"role": "user", "content":
                       "Classify these Android notifications. Reply with exactly three "
                       "sections: IMPORTANT / NORMAL / IGNORE, one line each, terse.\n\n"
                       + dump[:6000]}],
            max_tokens=400)
        return resp.choices[0].message.content or dump[:2000]
    except Exception:
        return "(LLM triage unavailable) Raw notifications:\n" + dump[:2000]


_REGISTRY["context_now"] = _context_now
_REGISTRY["session_start"] = _session_start
_REGISTRY["session_handoff"] = _session_handoff
_REGISTRY["session_end"] = _session_end
_REGISTRY["goal_add"] = _goal_add
_REGISTRY["goal_update"] = _goal_update
_REGISTRY["goal_list"] = _goal_list
_REGISTRY["mobile_triage_notifications"] = _triage


def _macro_save(name: str) -> str:
    import macros
    return macros.save_from_last_run(name)


def _macro_run(name: str) -> str:
    import macros
    return macros.run_macro(name)


def _macro_list() -> list:
    import macros
    return macros.list_macros()


def _background_run(command: str) -> str:
    import background_worker
    return background_worker.start(command)


def _background_status() -> dict:
    import background_worker
    return background_worker.status()


def _screen_search(query: str, minutes: int = 60) -> list:
    import screen_history
    return screen_history.search(query, minutes)


_REGISTRY["macro_save"] = _macro_save
_REGISTRY["macro_run"] = _macro_run
_REGISTRY["macro_list"] = _macro_list
_REGISTRY["background_run"] = _background_run
_REGISTRY["background_status"] = _background_status
_REGISTRY["screen_history_search"] = _screen_search


def register_skill_tool(name: str, description: str, params: dict,
                        handler, risk: str = "medium"):
    """Sink used by the skills loader."""
    norm_params = {
        k: {"type": v["type"], **({"required": True} if v.get("required") else {})}
        for k, v in params.items()
    }
    entry = {"name": name, "description": description, "params": norm_params}
    for i, existing in enumerate(TOOLS):
        if existing["name"] == name:
            TOOLS[i] = entry
            break
    else:
        TOOLS.append(entry)
    _REGISTRY[name] = handler
    permissions.RISK_LEVELS[name] = risk


skills_pkg.set_sink(register_skill_tool)


def load_all_skills() -> list[str]:
    return skills_pkg.load_skills()


PINNED_CORE_TOOLS = {
    "memory_add_reminder",
    "memory_add_task",
    "memory_list_tasks",
    "memory_recall",
    "desktop_open_app",
    "desktop_volume",
    "contacts_lookup",
}

CORE_TOOLS = {
    "desktop_open_app", "desktop_stats", "desktop_notify", "desktop_volume",
    "memory_add_task", "memory_list_tasks", "memory_complete_task",
    "memory_add_reminder", "memory_list_reminders",
    "memory_add_note", "memory_remember", "memory_recall",
    "memory_daily_briefing", "web_search", "web_weather", "web_open",
}

DOMAIN_GROUPS: list[tuple[tuple[str, ...], set[str]]] = [
    (
        ("call", "dial", "sms", "text msg", "text message", "send a text",
         "send text", "message", "phone", "mobile", "android", "notification"),
        {"mobile_dial", "mobile_open_sms", "mobile_read_notifications",
         "mobile_triage_notifications", "mobile_open_app"},
    ),
    (
        ("dsa", "algorithm", "leetcode", "viva", "revision", "spaced",
         "pattern", "mistake", "cold solve", "cold-solve", "assisted",
         "roadmap", "readiness", "c++", "sandbox", "binary search",
         "dynamic programming", "dp", "graph", "tree", "array", "recursion",
         "heap", "trie", "problem", "solve", "practice"),
        {"dsa_session", "dsa_run_code", "dsa_add_problem", "dsa_pattern_quiz",
         "dsa_readiness", "dsa_recognition_report", "dsa_cold_report",
         "dsa_log_attempt", "dsa_profile", "dsa_roadmap", "dsa_due_reviews",
         "dsa_add_mistake", "dsa_mistakes", "dsa_viva_grade",
         "dsa_recommend_next", "dsa_set_goal", "dsa_viva_dossier"},
    ),
    (
        ("unlock", "wake", "battery", "adb", "android device", "list device",
         "list adb"),
        {"mobile_wake_and_unlock", "mobile_list_devices", "mobile_shell"},
    ),
    (
        ("tap", "keyevent", "resource-id", "resource id", "phone screen",
         "android screen", "phone screenshot", "mobile screenshot",
         "phone ui", "type on phone", "press key"),
        {"mobile_tap", "mobile_type_text", "mobile_press_key",
         "mobile_screenshot", "mobile_tap_by_text", "mobile_tap_by_id",
         "mobile_read_screen_text"},
    ),
    (
        ("git", "commit", "branch", "diff", "repo", "project", "test",
         "pytest", "checkpoint", "working on", "yesterday", "benchmark",
         "reliability", "code"),
        {"git_status", "git_diff", "git_log", "git_checkpoint", "run_tests",
         "checkpoint_and_test", "projects_scan", "project_report",
         "what_was_i_working_on", "jarvis_state", "benchmark_validate",
         "benchmark_run", "benchmark_report"},
    ),
    (
        ("screen", "screenshot", "click", "type", "hotkey", "press", "window",
         "focus", "layout", "clipboard", "copy", "paste", "terminal",
         "powershell", "shell", "command", "cmd", "ocr", "vision", "ram", "cpu",
         "button", "ui", "volume", "mute", "sound", "find", "app", "launch",
         "spotify", "installed"),
        {"desktop_open_app", "desktop_run_command", "desktop_hotkey", "desktop_type",
         "desktop_click", "desktop_screenshot", "desktop_list_ui",
         "desktop_click_by_name", "desktop_volume",
         "vision_describe_screen", "vision_find_and_click", "windows_list",
         "windows_focus", "windows_layout", "clipboard_read", "clipboard_copy",
         "screen_history_search"},
    ),
    (
        ("http", "www", "url", "site", "website", "browser", "page",
         "youtube", "google", "fetch", "scrape", "login", "fill", "web",
         "song", "music", "play", "video"),
        {"browser_open", "browser_click_text", "browser_click_selector",
         "browser_fill", "browser_scrape", "browser_screenshot",
         "web_open", "web_fetch", "web_search"},
    ),
    (
        ("goal", "subgoal", "session", "handoff", "leave off", "context"),
        {"context_now", "session_start", "session_handoff", "session_end",
         "goal_add", "goal_update", "goal_list"},
    ),
    (
        ("macro", "background", "automate", "rule", "whenever", "every "),
        {"event_add_rule", "event_list_rules", "macro_save", "macro_run",
         "macro_list", "background_run", "background_status"},
    ),
    (
        ("habit", "streak", "note", "activity", "briefing", "prepare",
         "plan", "day", "delete", "wipe", "hour"),
        {"memory_search_notes", "memory_habit_done", "memory_log_activity",
         "memory_recent_activity", "dsa_due_reviews"},
    ),
    (
        ("contact", "contacts", "phone number", "number of", "email of",
         "address book", "save contact", "add contact", "lookup contact",
         "sync contacts", "import contacts"),
        {"contacts_lookup", "contacts_add_or_update", "contacts_import_csv",
         "contacts_sync_phone"},
    ),
    (
        ("whatsapp", "send message", "reply on whatsapp", "whatsapp message",
         "read whatsapp", "recent whatsapp", "group chat"),
        {"whatsapp_send", "whatsapp_read_recent"},
    ),
    (
        ("email", "gmail", "outlook", "mail", "inbox", "unread"),
        {"email_configure", "email_list_unread", "email_read",
         "email_search", "email_send"},
    ),
    (
        ("file", "files", "folder", "directory", "pdf", "doc", "document",
         "downloads", "organize", "trash", "recycle"),
        {"files_search", "files_read", "files_write", "files_move",
         "files_trash", "files_organize_downloads"},
    ),
    (
        ("media", "play", "pause", "next track", "previous track", "skip",
         "song", "music", "spotify", "brightness", "dim",
         "lock screen", "lock my screen", "lock the screen",
         "lock pc", "lock computer", "lock workstation"),
        {"media_control", "system_brightness", "system_lock_screen",
         "desktop_volume"},
    ),
]


_ROUTER_STOPWORDS = {
    "a", "an", "and", "are", "at", "be", "by", "can", "do", "for",
    "from", "how", "i", "in", "is", "it", "me", "my", "of", "on",
    "or", "please", "the", "this", "to", "what", "with", "you",
}


def _query_tokens(command: str) -> list[str]:
    """Extract normalized search tokens from a natural-language command."""
    raw = re.findall(r"[a-z0-9]+", (command or "").lower())
    return [tok for tok in raw if tok not in _ROUTER_STOPWORDS and len(tok) >= 2]


def _token_hits(q: str, target_tokens: set[str]) -> bool:
    if q in target_tokens:
        return True
    if len(q) >= 4:
        return any(
            p.startswith(q) or (len(p) >= 4 and q.startswith(p))
            for p in target_tokens
        )
    return False


def _score_tool_relevance(tool: dict, q_tokens: list[str]) -> int:
    """Score how closely a tool's name and description match query tokens."""
    if not q_tokens:
        return 0
    name_tokens = set(re.findall(r"[a-z0-9]+", tool["name"].lower()))
    desc_tokens = set(re.findall(r"[a-z0-9]+", (tool.get("description") or "").lower()))
    score = 0
    for q in q_tokens:
        if _token_hits(q, name_tokens):
            score += 5
        if _token_hits(q, desc_tokens):
            score += 2
    return score


def _keyword_matches(kw: str, low: str) -> bool:
    if len(kw) <= 3 and " " not in kw:
        return bool(re.search(rf"\b{re.escape(kw)}\b", low))
    return kw in low


def select_tools_for_command(command: str, max_tools: int = 12) -> list[dict]:
    """Return a scoped OpenAI tool schema list for `command` (<= max_tools)
    with PINNED_CORE_TOOLS emitted first so small local models stay within
    budget without ever evicting critical core tools."""
    limit = max(0, int(max_tools))
    if limit == 0:
        return []
    low = (command or "").lower()
    low_words = set(re.findall(r"[a-z0-9]+", low))
    domain_selected: set[str] = set()
    for keywords, group_tools in DOMAIN_GROUPS:
        if any(_keyword_matches(kw, low) for kw in keywords):
            domain_selected.update(group_tools)
    if "text" in low_words and not ({"file", "files", "clipboard", "ocr", "desktop", "notepad", "type"} & low_words):
        domain_selected.update({"mobile_open_sms", "mobile_dial"})
    for manifest in skills_pkg.get_manifests().values():
        triggers = manifest.get("triggers") or ()
        if any(_keyword_matches(trig, low) for trig in triggers):
            domain_selected.update(manifest.get("tools") or ())
    # If an active DSA session is in progress, keep DSA tools reachable
    try:
        import dsa_session
        if dsa_session.current_session() is not None:
            domain_selected.update(DOMAIN_GROUPS[1][1])
    except Exception:
        pass

    q_tokens = _query_tokens(command)
    indexed = list(enumerate(TOOLS))
    seen: set[str] = set()
    ordered: list[dict] = []

    # Tier 1: PINNED_CORE_TOOLS first (never evicted)
    for _, t in indexed:
        if t["name"] in PINNED_CORE_TOOLS and t["name"] not in seen:
            seen.add(t["name"])
            ordered.append(t)

    # Tier 2 & 3: domain-matched tools, then remaining CORE_TOOLS, relevance-ranked
    for bucket in (domain_selected, CORE_TOOLS):
        candidates = [
            (idx, t) for idx, t in indexed
            if t["name"] in bucket and t["name"] not in seen
        ]
        candidates.sort(
            key=lambda pair: (-_score_tool_relevance(pair[1], q_tokens), pair[0])
        )
        for _, t in candidates:
            seen.add(t["name"])
            ordered.append(t)

    return to_openai_schema(ordered[:limit])


def to_openai_schema(tools_list: list[dict] | None = None) -> list:
    items = TOOLS if tools_list is None else tools_list
    return [{
        "type": "function",
        "function": {
            "name": t["name"],
            "description": f"{t['description']} [risk: {permissions.risk_of(t['name'])}]",
            "parameters": {
                "type": "object",
                "properties": {k: {"type": v["type"]} for k, v in t["params"].items()},
                "required": [k for k, v in t["params"].items() if v.get("required")],
            },
        },
    } for t in items]


def _request_approval_compat(name: str, args: dict, channel: str,
                             idempotency_key: str, cancel_token) -> tuple[bool, str]:
    """Call permissions.request_approval while staying compatible with test mocks."""
    fn = permissions.request_approval
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {}
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw or "idempotency_key" in params:
        kwargs["idempotency_key"] = idempotency_key
    if accepts_var_kw or "cancel_token" in params:
        kwargs["cancel_token"] = cancel_token
    return fn(name, args, channel, **kwargs)


def execute_tool(name: str, args: dict, channel: str = "api",
                 cancel_token=None) -> str:
    """Dispatch with safety + permission gates. Returns JSON string (never raises
    except cancellation.CancelledError)."""
    import cancellation
    tok = cancel_token if cancel_token is not None else cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()

    fn = _REGISTRY.get(name)
    if fn is None:
        return json.dumps({"error": f"Unknown tool: {name}"})
    # Defense-in-depth: block destructive shell payloads even if generated
    # mid-run by prompt injection or LLM hallucination.
    if name in ("desktop_run_command", "mobile_shell") and not config_dangerous_ok():
        import config
        payload = str(args.get("cmd") or args.get("shell_cmd") or "").lower()
        if any(p in payload for p in config.DANGEROUS_PATTERNS):
            memory.log_activity("blocked_tool", f"{name}: {payload[:200]}")
            return json.dumps({"error": "Blocked by dangerous-command safety gate."})
    risk = permissions.risk_of(name)
    idempotency_key = ""
    if risk in ("medium", "high", "critical"):
        idempotency_key = permissions.make_idempotency_key(name, args)
        if memory.was_executed_recently(idempotency_key, hours=24):
            memory.log_activity("deduplicated_tool", f"{name}: {idempotency_key}")
            return json.dumps({
                "ok": True,
                "deduplicated": True,
                "risk": risk,
                "result": "Already executed within 24h.",
            })
    try:
        if permissions.needs_approval(risk) and not config_dangerous_ok():
            permissions.clear_last_approval_id()
            allowed, msg = _request_approval_compat(
                name, args, channel, idempotency_key, tok
            )
            approval_id = permissions.consume_last_approval_id()
            if tok is not None:
                tok.throw_if_cancelled()
            if not allowed:
                return json.dumps({"error": f"Permission denied: {msg}"})
            if approval_id is not None and not memory.claim_approval_execution(approval_id):
                return json.dumps({
                    "error": f"Permission denied: approval #{approval_id} already claimed or invalid."
                })
        with cancellation.bind_token(tok):
            if tok is not None:
                tok.throw_if_cancelled()
            return json.dumps({"ok": True, "risk": risk, "result": fn(**args)})
    except cancellation.CancelledError:
        raise
    except TypeError as e:
        return json.dumps({"error": f"Bad arguments: {e}"})
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


def config_dangerous_ok() -> bool:
    import config
    return config.ALLOW_DANGEROUS


if __name__ == "__main__":
    print(json.dumps(to_openai_schema(), indent=2))
