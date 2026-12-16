"""Permission system: every tool has a risk tier. HIGH/CRITICAL tools create an
approval request that must be resolved (dashboard / Telegram / API / voice yes)
before execution; the brain blocks and polls until resolution or timeout."""

import threading
import time

import config
import memory

# READ   – observe only (screenshots, stats, lists)
# LOW    – harmless actions (open app, type, notify)
# MEDIUM – changes state visible outside (send shell, push key)
# HIGH   – sends messages on your behalf, arbitrary shell, deletes
# CRITICAL – money, identity, irreversible destruction
RISK_LEVELS: dict[str, str] = {
    # mobile
    "mobile_wake_and_unlock": "medium",
    "mobile_open_app": "low",
    "mobile_tap": "medium",
    "mobile_type_text": "medium",
    "mobile_press_key": "low",
    "mobile_screenshot": "read",
    "mobile_tap_by_text": "medium",
    "mobile_tap_by_id": "medium",
    "mobile_read_screen_text": "read",
    "mobile_read_notifications": "read",
    "mobile_shell": "high",
    # desktop
    "desktop_run_command": "high",
    "desktop_open_app": "low",
    "desktop_hotkey": "low",
    "desktop_type": "low",
    "desktop_click": "medium",
    "desktop_screenshot": "read",
    "desktop_stats": "read",
    "desktop_notify": "low",
    "desktop_list_ui": "read",
    "desktop_click_by_name": "medium",
    "desktop_volume": "low",
    # memory / life tracking
    "memory_add_task": "low",
    "memory_complete_task": "low",
    "memory_list_tasks": "read",
    "memory_add_reminder": "low",
    "memory_list_reminders": "read",
    "memory_add_note": "low",
    "memory_search_notes": "read",
    "memory_habit_done": "low",
    "memory_daily_briefing": "read",
    "memory_log_activity": "low",
    "memory_recent_activity": "read",
    # semantic
    "memory_remember": "low",
    "memory_recall": "read",
    # vision
    "vision_describe_screen": "read",
    "vision_find_and_click": "medium",
    # events
    "event_add_rule": "low",
    "event_list_rules": "read",
    # context / sessions / goals
    "context_now": "read",
    "session_start": "low",
    "session_handoff": "read",
    "session_end": "low",
    "goal_add": "low",
    "goal_update": "low",
    "goal_list": "read",
    "mobile_triage_notifications": "read",
    # macros / background / screen history
    "macro_save": "low",
    "macro_run": "medium",
    "macro_list": "read",
    "background_run": "medium",
    "background_status": "read",
    "screen_history_search": "read",
}
DEFAULT_RISK = "medium"

AUTO_ALLOWED = {"read", "low"}
NEEDS_APPROVAL = {"high", "critical"}
_RISK_ORDER = {"read": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def needs_approval(risk: str) -> bool:
    """Decision factor: tool tier + current mode. Mode 'min_risk' is the tier
    at/above which approval is required (meeting mode demands approval even
    for 'medium'; emergency mode auto-allows everything except critical)."""
    import modes
    floor = modes.policy()["min_risk"]
    if config.PERMISSION_MODE == "paranoid":
        return risk not in ("read",)
    threshold = _RISK_ORDER[floor]
    if config.PERMISSION_MODE == "trusted":
        threshold = max(threshold, _RISK_ORDER["high"])
    return _RISK_ORDER.get(risk, 2) >= threshold

_APPROVAL_TIMEOUT = int(config.__dict__.get("APPROVAL_TIMEOUT", 120))


def risk_of(tool: str) -> str:
    return RISK_LEVELS.get(tool, DEFAULT_RISK)


def describe(tool: str, args: dict) -> str:
    return f"{tool}({', '.join(f'{k}={str(v)[:60]}' for k, v in args.items())})"


def request_approval(tool: str, args: dict, channel: str,
                     timeout: int = _APPROVAL_TIMEOUT,
                     cancel_token=None) -> tuple[bool, str]:
    """Create an approval request and wait for a human decision. Returns
    (allowed, message). Denies immediately if nobody answers in time or cancelled."""
    if channel in ("scheduler",) and risk_of(tool) == "high" and not config.ALLOW_DANGEROUS:
        return False, "Scheduler cannot run HIGH-risk tools autonomously (safety gate)."
    if cancel_token is not None and cancel_token.is_cancelled:
        return False, "Cancelled by user."
    aid = memory.add_approval(tool, args, risk_of(tool), channel)
    desc = describe(tool, args)
    # surface the request through every available channel (non-blocking so stop stays <250ms)
    from tools_schema import _REGISTRY
    notify_fn = _REGISTRY.get("desktop_notify")
    if notify_fn is not None:
        def _notify():
            if cancel_token is not None and cancel_token.is_cancelled:
                return
            try:
                notify_fn("Approval needed",
                          f"{config.ASSISTANT_NAME.capitalize()} asks: {desc}")
            except Exception:
                pass
        threading.Thread(target=_notify, daemon=True, name="approval-notify").start()
    import agent_brain
    agent_brain._speak(channel, f"Approval needed for {desc}. "
                                f"Approve it on the dashboard or by Telegram.")

    deadline = time.time() + timeout
    while time.time() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            memory.resolve_approval(aid, "denied")
            return False, "Cancelled by user."
        a = memory.get_approval(aid)
        if a["status"] == "approved":
            return True, f"Approved by user (request #{aid})."
        if a["status"] in ("denied", "timeout"):
            return False, f"{a['status'].capitalize()} (request #{aid})."
        if cancel_token is not None:
            if cancel_token.wait(0.05):
                memory.resolve_approval(aid, "denied")
                return False, "Cancelled by user."
        else:
            time.sleep(0.2)
    memory.resolve_approval(aid, "timeout")
    return False, "Approval timed out — request denied."


def resolve_latest_pending(decision: str) -> tuple[bool, str]:
    """Resolve the newest pending approval (used by voice/chat quick replies)."""
    if decision not in ("approved", "denied"):
        return False, "Decision must be 'approved' or 'denied'."
    pending = memory.pending_approvals()
    if not pending:
        return False, "No pending approval requests."
    latest = pending[-1]
    ok = memory.resolve_approval(latest["id"], decision)
    if ok:
        return True, f"Request #{latest['id']} ({latest['tool']}) {decision}."
    return False, f"Could not resolve request #{latest['id']}."
