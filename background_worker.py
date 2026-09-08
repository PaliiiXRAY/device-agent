"""Background sub-agent workers: long-running commands run async so voice/dashboard
stay responsive. Completion (or failure) is toasted + logged + spoken."""

import threading

import agent_brain
import config
import memory
import tools_schema

_workers: dict[str, str] = {}   # task_id -> status
_lock = threading.Lock()
_counter = 0


def start(command: str) -> str:
    global _counter
    with _lock:
        _counter += 1
        tid = f"task-{_counter}"
        _workers[tid] = "running"
    memory.log_activity("background_start", f"{tid}: {command[:200]}")

    def _run():
        try:
            result = agent_brain.run_agent(
                command, channel="background",
                context="This is a BACKGROUND task; the user is doing other things. "
                        "Work autonomously, be thorough, and report a full summary at the end.")
            status = result["summary"][:200]
            ok = not result["summary"].lower().startswith("agent error")
        except Exception as e:
            status, ok = f"{type(e).__name__}: {e}", False
        with _lock:
            _workers[tid] = "done" if ok else "failed"
        tools_schema.execute_tool("desktop_notify", {
            "title": f"Jarvis — background task {tid} " + ("done" if ok else "failed"),
            "message": status})
        memory.log_activity("background_done", f"{tid}: {status}")
        import voice_service
        if modes_should_speak():
            voice_service.speak(f"Background task finished. {status[:120]}")

    threading.Thread(target=_run, daemon=True, name=f"worker-{tid}").start()
    return f"{tid} started in background: {command[:120]}"


def modes_should_speak() -> bool:
    try:
        import modes
        return modes.should_speak("voice")
    except Exception:
        return False


def status() -> dict:
    with _lock:
        return dict(_workers)
