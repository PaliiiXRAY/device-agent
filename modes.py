"""Assistant modes: personality + interruption policy per situation."""

import config
import memory

MODES = {
    # min_risk = tier at/above which tools require human approval
    "normal":    {"speak": True,  "min_risk": "high",      "verbosity": "friendly, concise"},
    "focus":     {"speak": False, "min_risk": "high",      "verbosity": "terse; do not interrupt the user with questions unless blocked"},
    "coding":    {"speak": False, "min_risk": "medium",    "verbosity": "technical; show commands you run"},
    "meeting":   {"speak": False, "min_risk": "medium",    "verbosity": "silent unless urgent; prefer desktop_notify over speech"},
    "night":     {"speak": False, "min_risk": "high",      "verbosity": "silent; toasts only"},
    "emergency": {"speak": True,  "min_risk": "critical",  "verbosity": "urgent, direct, act first explain after"},
}


def current_mode() -> str:
    return memory.get_pref("mode", "normal")


def set_mode(mode: str) -> bool:
    if mode not in MODES:
        return False
    memory.set_pref("mode", mode)
    return True


def policy() -> dict:
    return MODES[current_mode()]


def should_speak(channel: str) -> bool:
    if channel == "voice":
        return policy()["speak"] and config.TTS_ENABLED
    return False


def verbosity() -> str:
    return policy()["verbosity"]
