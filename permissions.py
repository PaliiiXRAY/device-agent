"""Permission system: every tool has a risk tier. HIGH/CRITICAL tools create an
approval request that must be resolved (dashboard / Telegram / API / voice yes)
before execution; the brain blocks and polls until resolution or timeout."""

import hashlib
import json
import threading
import time

import config
import memory

_tls = threading.local()
_approval_hooks: dict = {}
_approval_hooks_lock = threading.Lock()


def set_approval_hook(name: str, fn) -> None:
    """Register or replace an outbound approval-request hook (e.g., companion WS)."""
    with _approval_hooks_lock:
        if fn is None:
            _approval_hooks.pop(name, None)
        else:
            _approval_hooks[name] = fn


def clear_approval_hook(name: str) -> None:
    """Remove a registered approval-request hook."""
    with _approval_hooks_lock:
        _approval_hooks.pop(name, None)


def _dispatch_approval_hooks(payload: dict) -> None:
    with _approval_hooks_lock:
        hooks = list(_approval_hooks.values())
    for fn in hooks:
        try:
            fn(dict(payload))
        except Exception:
            pass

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
    "mobile_dial": "high",
    "mobile_open_sms": "high",
    "mobile_list_devices": "read",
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


def make_idempotency_key(tool: str, args: dict) -> str:
    """Compute a deterministic 24h deduplication key for a tool invocation."""
    clean_args = args if isinstance(args, dict) else {}
    canonical = json.dumps(clean_args, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(f"{tool}:{canonical}".encode("utf-8")).hexdigest()[:24]
    target = ""
    for k in ("to", "target", "recipient", "chat", "cmd", "path", "url"):
        val = clean_args.get(k)
        if val:
            target = str(val).strip()[:40].replace(":", "_")
            break
    return f"{tool}:{target}:{digest}" if target else f"{tool}:{digest}"


def clear_last_approval_id() -> None:
    _tls.last_approval_id = None


def _set_last_approval_id(approval_id: int) -> None:
    _tls.last_approval_id = approval_id


def consume_last_approval_id() -> int | None:
    aid = getattr(_tls, "last_approval_id", None)
    _tls.last_approval_id = None
    return aid


def _format_approval_prompt(tool: str, args: dict, risk: str) -> str:
    desc = describe(tool, args)
    if risk in ("high", "critical"):
        return f"Approval needed: {desc}. Approve or deny?"
    return f"Approval needed for {desc}. Approve it on the dashboard or by Telegram."


def request_approval(tool: str, args: dict, channel: str,
                     timeout: float | None = None,
                     idempotency_key: str = "",
                     ttl_seconds: float | None = None,
                     cancel_token=None) -> tuple[bool, str]:
    """Create an approval request and wait for a human decision. Returns
    (allowed, message). Denies immediately if nobody answers in time or cancelled."""
    risk = risk_of(tool)
    if channel in ("scheduler",) and risk in ("high", "critical") and not config.ALLOW_DANGEROUS:
        return False, "Scheduler cannot run HIGH-risk tools autonomously (safety gate)."
    if cancel_token is not None and cancel_token.is_cancelled:
        return False, "Cancelled by user."
    if ttl_seconds is not None:
        effective_ttl = float(ttl_seconds)
    elif timeout is not None:
        effective_ttl = float(timeout)
    else:
        effective_ttl = (
            45.0
            if channel == "voice"
            else float(config.__dict__.get("APPROVAL_TIMEOUT", _APPROVAL_TIMEOUT))
        )

    clear_last_approval_id()
    aid = memory.add_approval(
        tool,
        args,
        risk,
        channel,
        idempotency_key=idempotency_key,
        ttl_seconds=effective_ttl,
    )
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
    prompt = _format_approval_prompt(tool, args, risk)
    agent_brain._speak(channel, prompt)
    _dispatch_approval_hooks({
        "approval_id": aid,
        "tool": tool,
        "args": args,
        "risk": risk,
        "channel": channel,
        "summary": prompt,
        "description": desc,
        "idempotency_key": idempotency_key,
        "ttl_seconds": effective_ttl,
    })

    deadline = time.time() + effective_ttl
    while time.time() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            memory.resolve_approval(aid, "denied")
            return False, "Cancelled by user."
        a = memory.get_approval(aid)
        if a is None:
            return False, f"Approval request #{aid} missing."
        if a["status"] == "approved":
            if cancel_token is not None and cancel_token.is_cancelled:
                return False, "Cancelled by user."
            _set_last_approval_id(aid)
            return True, f"Approved by user (request #{aid})."
        if a["status"] == "timeout":
            return False, f"Timed out (request #{aid}) — request denied."
        if a["status"] == "denied":
            return False, f"Denied (request #{aid})."
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        if cancel_token is not None:
            if cancel_token.wait(min(0.05, remaining)):
                memory.resolve_approval(aid, "denied")
                return False, "Cancelled by user."
        else:
            time.sleep(min(0.05, remaining))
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
