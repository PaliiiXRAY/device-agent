"""Proactive suggestion engine: notices opportunities (free time, stale goals,
overdue tasks) and interrupts ONLY when a suggestion scores above threshold.
Every suggestion is scored on importance, urgency, confidence and intrusiveness;
modes (focus/meeting/night) raise the bar or silence suggestions entirely."""

import threading
import time
from datetime import datetime

import memory
import modes
import tools_schema


def _candidates() -> list[dict]:
    out = []
    now = datetime.now()

    for t in memory.list_tasks("open"):
        if t.get("due"):
            try:
                overdue_h = (now - datetime.fromisoformat(t["due"])).total_seconds() / 3600
            except Exception:
                overdue_h = 0
            if overdue_h > 0:
                out.append({"text": f"Task overdue: {t['title']}",
                            "importance": 8, "urgency": min(10, 4 + overdue_h // 6),
                            "confidence": 9})
    for g in memory.list_goals("active"):
        pending = [s["title"] for s in g["subgoals"] if not s["done"]]
        if g.get("deadline") and pending:
            try:
                days_left = (datetime.fromisoformat(g["deadline"]) - now).days
            except Exception:
                days_left = 30
            if days_left <= 14:
                out.append({"text": f"Goal '{g['title']}' is {g['progress']}% done, "
                            f"{days_left} days left. Next: {pending[0]}",
                            "importance": 7, "urgency": max(1, 10 - days_left),
                            "confidence": 8})
    for h in memory.list_habits():
        if h["last_done"] != now.strftime("%Y-%m-%d") and now.hour >= 18:
            out.append({"text": f"Habit '{h['name']}' not done today (streak {h['streak']})",
                        "importance": 4, "urgency": 5, "confidence": 9})
    return out


def _score(s: dict, mode_policy: dict) -> float:
    """Interrupt score: value vs intrusiveness. Proactive ping only when this
    is comfortably above the bar — never nag."""
    value = 0.6 * s["importance"] + 0.3 * s["urgency"] + 0.1 * s["confidence"]
    intrusive = 4 if mode_policy["speak"] else 2
    return value - intrusive


def best_suggestion() -> dict | None:
    policy = modes.policy()
    bar = {"normal": 5.0, "focus": 8.0, "meeting": 9.5, "night": 9.0,
           "coding": 8.5, "emergency": 0}.get(modes.current_mode(), 8.0)
    best, best_score = None, bar
    for s in _candidates():
        sc = _score(s, policy)
        if sc >= best_score:
            best, best_score = s, sc
    return best


class ProactiveEngine(threading.Thread):
    """Checks for worth-interrupting suggestions every 20 minutes."""

    def __init__(self, interval_s: int = 1200):
        super().__init__(daemon=True, name="proactive")
        self.interval_s = interval_s
        self._last_text = ""

    def run(self):
        while True:
            try:
                s = best_suggestion()
                if s and s["text"] != self._last_text:
                    self._last_text = s["text"]
                    msg = f"Suggestion: {s['text']}"
                    tools_schema.execute_tool(
                        "desktop_notify", {"title": "Jarvis", "message": msg})
                    if modes.should_speak("voice"):
                        import voice_service
                        voice_service.speak(msg)
                    memory.log_activity("suggestion", msg)
            except Exception as e:
                memory.log_activity("proactive_error", f"{type(e).__name__}: {e}")
            time.sleep(self.interval_s)
