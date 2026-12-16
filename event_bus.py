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
               "dsa_due_reviews": 0, "dsa_problems_today": 0,
               "phone_notifications": []}

_download_seen: set[str] = set()
_state_lock = threading.Lock()


def push_phone_notification(notif: dict) -> dict:
    """Sanitize and record an incoming phone notification into event_bus state."""
    import guard

    clean_item: dict = {}
    suspicious = False
    for k, v in (notif or {}).items():
        if isinstance(v, str):
            redacted = guard.redact(v)
            clean_val, sus = guard.filter_untrusted(redacted)
            suspicious = suspicious or sus
            clean_item[k] = clean_val
        else:
            clean_item[k] = v
    if suspicious:
        clean_item["filtered"] = True

    with _state_lock:
        lst = list(STATE.get("phone_notifications") or [])
        lst.append(clean_item)
        if len(lst) > 30:
            lst = lst[-30:]
        STATE["phone_notifications"] = lst

    app = str(clean_item.get("app") or clean_item.get("package") or "phone")[:60]
    title = str(clean_item.get("title") or "")[:100]
    text = str(clean_item.get("text") or clean_item.get("body") or "")[:200]
    memory.log_activity("phone_notification", f"[{app}] {title}: {text}".strip())
    return clean_item


def _watch_phone():
    try:
        state = mobile_state()
        with _state_lock:
            STATE.update(state)
    except Exception as e:
        memory.log_activity("watcher_error", f"phone: {e}")


def mobile_state() -> dict:
    try:
        import inspect
        import mobile_controller

        get_bridge = getattr(mobile_controller, "get_bridge", None)
        bridge = get_bridge() if callable(get_bridge) else None
        params = {}
        if bridge is not None and hasattr(bridge, "get_state"):
            try:
                params = inspect.signature(bridge.get_state).parameters
            except (TypeError, ValueError):
                params = {}

        if getattr(mobile_controller.get_state, "__module__", None) == "mobile_controller" and "probe_usb" in params:
            s = bridge.get_state(probe_usb=True)
        else:
            s = mobile_controller.get_state()
            if not s.get("connected") and "probe_usb" in params:
                s = bridge.get_state(probe_usb=True)
        connected = bool(s.get("connected"))
        battery = None
        if connected:
            raw_lvl = s.get("battery_level")
            try:
                battery = int(raw_lvl) if raw_lvl not in (None, "", "?") else None
            except (TypeError, ValueError):
                battery = None
        return {"adb_connected": connected, "phone_battery": battery}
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
        cnt = dsa._db().execute(
            "SELECT COUNT(*) FROM dsa_attempts WHERE ts LIKE ?",
            (today + "%",)).fetchone()[0]
        with _state_lock:
            STATE["dsa_due_reviews"] = due
            STATE["dsa_problems_today"] = int(cnt or 0)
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


def _eval_ast(node, ctx: dict):
    """Strictly evaluate a whitelisted AST expression (no calls, attrs, or imports)."""
    import ast
    import operator

    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, ctx)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in ctx:
            return ctx[node.id]
        raise KeyError(node.id)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval_ast(e, ctx) for e in node.elts]
    if isinstance(node, ast.UnaryOp):
        ops = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}
        fn = ops.get(type(node.op))
        if fn is None:
            raise ValueError("disallowed unary op")
        return fn(_eval_ast(node.operand, ctx))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            res = True
            for v in node.values:
                res = _eval_ast(v, ctx)
                if not res:
                    return res
            return res
        if isinstance(node.op, ast.Or):
            res = False
            for v in node.values:
                res = _eval_ast(v, ctx)
                if res:
                    return res
            return res
    if isinstance(node, ast.BinOp):
        ops = {
            ast.Add: operator.add, ast.Sub: operator.sub,
            ast.Mult: operator.mul, ast.Div: operator.truediv,
            ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        }
        fn = ops.get(type(node.op))
        if fn is None:
            raise ValueError("disallowed bin op")
        return fn(_eval_ast(node.left, ctx), _eval_ast(node.right, ctx))
    if isinstance(node, ast.Compare):
        cmps = {
            ast.Eq: operator.eq, ast.NotEq: operator.ne,
            ast.Lt: operator.lt, ast.LtE: operator.le,
            ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.Is: operator.is_, ast.IsNot: operator.is_not,
            ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
        }
        left = _eval_ast(node.left, ctx)
        for op, comp in zip(node.ops, node.comparators):
            fn = cmps.get(type(op))
            if fn is None:
                raise ValueError("disallowed comparator")
            right = _eval_ast(comp, ctx)
            if not fn(left, right):
                return False
            left = right
        return True
    raise ValueError(f"disallowed AST node: {type(node).__name__}")


def _safe_eval(expr: str, ctx: dict) -> bool:
    """Evaluate a condition safely via AST whitelist; never calls eval()."""
    import ast
    try:
        tree = ast.parse(expr, mode="eval")
        return bool(_eval_ast(tree, ctx))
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

                def _run_rule(r=rule):
                    result = agent_brain.run_agent(
                        r["then_cmd"], channel="event",
                        context=f"Rule '{r['name']}' triggered automatically "
                                f"(condition: {r['when_expr']}).")
                    tools_schema.execute_tool(
                        "desktop_notify",
                        {"title": config.ASSISTANT_NAME.capitalize(),
                         "message": f"Rule '{r['name']}': {result['summary'][:120]}"})

                threading.Thread(target=_run_rule, daemon=True, name="rule-runner").start()

        # built-in hard-wired events (no LLM needed)
        if prev.get("adb_connected") and not cur.get("adb_connected"):
            reconnected = False
            try:
                import mobile_controller
                bridge = getattr(mobile_controller, "get_bridge", lambda: None)()
                watchdog = getattr(bridge, "reconnect_watchdog", None)
                if callable(watchdog):
                    serial = watchdog()
                    if serial:
                        refreshed = mobile_state()
                        with _state_lock:
                            STATE.update(refreshed)
                        reconnected = bool(refreshed.get("adb_connected"))
                        if reconnected:
                            memory.log_activity("event", f"phone_reconnected ({serial})")
            except Exception:
                reconnected = False

            if not reconnected:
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
    import ast
    synthetic = {k: (50 if k == "phone_battery" else (False if k == "adb_connected"
                else v)) for k, v in ctx.items()}
    try:
        _eval_ast(ast.parse(expr, mode="eval"), synthetic)
        return True
    except Exception:
        return False


if __name__ == "__main__":
    print(json.dumps(update_state(), indent=2))
