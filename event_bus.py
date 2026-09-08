"""Event bus: cheap watchers keep a live state dict; `when_expr` rules are
evaluated against it every tick and fire agent commands only on transitions —
the LLM is woken only when something actually matters.

Built-in state variables:
  phone_battery      (int or None)   adb_connected   (bool)
  cpu_pct            (int)           hour            (int)
  new_downloads      (list of paths since last tick)

Example rules:
  name='low phone battery'  when_expr='phone_battery is not None and phone_battery < 20'
  then_cmd='Notify me loudly that my phone battery is below 20 percent.'
"""

import json
import os
import threading
import time
from datetime import datetime

import agent_brain
import config
import memory
import tools_schema

STATE: dict = {"phone_battery": None, "adb_connected": False,
               "cpu_pct": None, "hour": datetime.now().hour, "new_downloads": [],
               "dsa_due_reviews": 0, "dsa_problems_today": 0}

_download_seen: set[str] = set()
_state_lock = threading.Lock()


def _watch_phone():
    try:
        state = mobile_state()
        with _state_lock:
            STATE.update(state)
    except Exception as e:
        memory.log_activity("watcher_error", f"phone: {e}")


def mobile_state() -> dict:
    try:
        import mobile_controller
        s = mobile_controller.get_state()
        return {"adb_connected": s["connected"],
                "phone_battery": int(s.get("battery_level") or 0) if s["connected"] else None}
    except Exception:
        return {"adb_connected": False, "phone_battery": None}


def _watch_cpu():
    try:
        import psutil
        with _state_lock:
            STATE["cpu_pct"] = int(psutil.cpu_percent(interval=None))
    except ImportError:
        with _state_lock:
            STATE["cpu_pct"] = None
    except Exception as e:
        memory.log_activity("watcher_error", f"cpu: {e}")


def _watch_downloads():
    folder = os.getenv("WATCH_DOWNLOADS", os.path.expanduser("~/Downloads"))
    try:
        if os.path.isdir(folder):
            new = [os.path.join(folder, f) for f in os.listdir(folder)
                   if f not in _download_seen
                   and time.time() - os.path.getmtime(os.path.join(folder, f)) < 120]
            for f in os.listdir(folder):
                _download_seen.add(f)
            with _state_lock:
                STATE["new_downloads"] = new
    except Exception as e:
        memory.log_activity("watcher_error", f"downloads: {e}")


def _watch_dsa():
    """DSA learning state: overdue spaced reviews + today's problem count."""
    try:
        import dsa
        due = dsa.review_count()
        today = datetime.now().strftime("%Y-%m-%d")
        with _state_lock:
            STATE["dsa_due_reviews"] = due
            STATE["dsa_problems_today"] = sum(
                1 for a in dsa._db().execute(
                    "SELECT ts FROM dsa_attempts WHERE ts LIKE ?",
                    (today + "%",)).fetchall())
    except Exception as e:
        memory.log_activity("watcher_error", f"dsa: {e}")


def update_state():
    _watch_phone()
    _watch_cpu()
    _watch_downloads()
    _watch_dsa()
    with _state_lock:
        STATE["hour"] = datetime.now().hour
    return dict(STATE)


def get_state() -> dict:
    with _state_lock:
        return dict(STATE)


def _safe_eval(expr: str, ctx: dict) -> bool:
    """Evaluate a condition with a bare context; no builtins, no dunder access."""
    if any(bad in expr for bad in ("__", "import", "open(", "exec", "eval")):
        return False
    try:
        return bool(eval(expr, {"__builtins__": {}}, ctx))  # noqa: S307 - sandboxed ctx
    except Exception:
        return False


class EventBus(threading.Thread):
    def __init__(self, tick_seconds: int = 30):
        super().__init__(daemon=True, name="event-bus")
        self.tick_seconds = tick_seconds

    def run(self):
        memory.log_activity("event_bus", "Event bus started.")
        while True:
            try:
                self.tick()
            except Exception as e:
                memory.log_activity("event_bus_error", f"{type(e).__name__}: {e}")
            time.sleep(self.tick_seconds)

    def tick(self):
        prev = get_state()
        cur = update_state()

        for rule in memory.list_rules(enabled_only=True):
            if memory.rule_on_cooldown(rule):
                continue
            if _safe_eval(rule["when_expr"], cur):
                memory.mark_rule_fired(rule["id"], rule["cooldown_s"])
                memory.log_activity("rule_fired", f"{rule['name']}: {rule['when_expr']}")
                result = agent_brain.run_agent(
                    rule["then_cmd"], channel="event",
                    context=f"Rule '{rule['name']}' triggered automatically "
                            f"(condition: {rule['when_expr']}).")
                tools_schema.execute_tool(
                    "desktop_notify",
                    {"title": config.ASSISTANT_NAME.capitalize(),
                     "message": f"Rule '{rule['name']}': {result['summary'][:120]}"})

        # built-in hard-wired events (no LLM needed)
        if prev.get("adb_connected") and not cur.get("adb_connected"):
            tools_schema.execute_tool("desktop_notify", {
                "title": config.ASSISTANT_NAME.capitalize(),
                "message": "Phone disconnected from ADB."})
            memory.log_activity("event", "phone_disconnected")

        # DSA: first time overdue revisions appear today, one gentle nag
        if cur.get("dsa_due_reviews") and not prev.get("dsa_due_reviews") \
                and 10 <= cur.get("hour", 0) <= 22:
            n = cur["dsa_due_reviews"]
            tools_schema.execute_tool("desktop_notify", {
                "title": config.ASSISTANT_NAME.capitalize(),
                "message": f"{n} DSA revision(s) overdue. Say 'dsa review' for the list."})
            memory.log_activity("event", f"dsa_revision_nag ({n} due)")


def add_rule_checked(name: str, when_expr: str, then_cmd: str,
                     cooldown_s: int = 300) -> tuple[int, str]:
    """Add a rule only if the expression evaluates safely against current state."""
    ctx = get_state()
    if not _safe_eval(when_expr, ctx) and not _is_future_expr(when_expr, ctx):
        return -1, "Condition does not evaluate against known state variables: " \
                   f"{sorted(ctx.keys())}"
    rid = memory.add_rule(name, when_expr, then_cmd, cooldown_s)
    return rid, "Rule saved."


def _is_future_expr(expr: str, ctx: dict) -> bool:
    # battery thresholds etc. evaluate now only if the var exists; allow rules on
    # vars currently None by trying with a synthetic realistic value
    synthetic = {k: (50 if k == "phone_battery" else (False if k == "adb_connected"
                else v)) for k, v in ctx.items()}
    try:
        eval(expr, {"__builtins__": {}}, synthetic)  # noqa: S307
        return True
    except Exception:
        return False


if __name__ == "__main__":
    print(json.dumps(update_state(), indent=2))
