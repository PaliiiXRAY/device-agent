"""One-command launcher: starts every service in one process.

    python runner.py

Starts:
  - 24/7 scheduler (reminders + automations + daily briefing)
  - voice loop (wake word -> STT -> agent -> spoken reply)   [VOICE_ENABLED=1]
  - FastAPI dashboard on http://localhost:8000               (uvicorn thread)
  - Telegram bot                                             [if token present]

Ctrl+C stops everything."""

import json
import os
import sys
import threading

# Windows console defaults to cp1252, which cannot encode the banner's block
# characters (and most emoji in tool output). Force UTF-8 where a real console
# exists; pythonw.exe (hidden autostart) has no stdout, so skip it there.
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None:
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _setup_rotating_log():
    """Tee stdout/stderr into data/aarvi.log (2 MB x 3) so pythonw.exe autostart
    runs keep inspectable logs instead of silently discarding output."""
    import logging
    from logging.handlers import RotatingFileHandler

    log_dir = os.path.join(os.path.dirname(__file__), "data")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "aarvi.log")
    handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger = logging.getLogger("aarvi.stdio")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(handler)

    class _TeeStream:
        def __init__(self, orig, lock):
            self.orig = orig
            self.lock = lock
            self._buf = ""

        def write(self, data):
            if self.orig is not None:
                try:
                    self.orig.write(data)
                except Exception:
                    pass
            with self.lock:
                self._buf += data
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    if line.strip():
                        logger.info(line)
            return len(data)

        def flush(self):
            if self.orig is not None:
                try:
                    self.orig.flush()
                except Exception:
                    pass

        def isatty(self):
            return False

    log_lock = threading.Lock()
    sys.stdout = _TeeStream(sys.stdout, log_lock)
    sys.stderr = _TeeStream(sys.stderr, log_lock)

import agent_brain
import config
import memory
import model_registry
import scheduler_service
import voice_service


def start_uvicorn():
    import server
    server.validate_bind_security()
    import uvicorn
    uvicorn.run("server:app", host=config.SERVER_HOST, port=config.SERVER_PORT,
                log_level="warning")


def start_bot():
    try:
        import bot_service
        bot_service.main()
    except Exception as e:
        memory.log_activity("bot_error", f"{type(e).__name__}: {e}")
        print(f"[bot] not started: {e}")


def banner():
    print(r"""
      ███████╗ █████╗ ██████╗ ██╗   ██╗██╗███████╗
      ██╔════╝██╔══██╗██╔══██╗██║   ██║██║██╔════╝
      ███████╗███████║██████╔╝██║   ██║██║███████╗
      ╚════██║██╔══██║██╔══██╗╚██╗ ██╔╝██║╚════██║
      ███████║██║  ██║██║  ██║ ╚████╔╝ ██║███████║
      ╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝  ╚═══╝  ╚═╝╚══════╝
        personal device agent — always on
    """)
    print(f"  dashboard : http://localhost:{config.SERVER_PORT}")
    print(f"  wake word : say \"{config.WAKE_WORDS[0]}\" followed by a command")
    print(f"  provider  : {agent_brain.active_backend_label()}")
    print(f"  phone     : {config.ADB_HOST}\n")


def init_models() -> dict:
    """Configure RTX 3050 Ollama env defaults and run live endpoint discovery."""
    os.environ.setdefault("OLLAMA_FLASH_ATTENTION", "1")
    os.environ.setdefault("OLLAMA_KV_CACHE_TYPE", "q8_0")
    snapshot = model_registry.refresh_models(config.GROQ_API_KEY, config.OLLAMA_URL)
    status = model_registry.status_snapshot()
    print(f"[runner] models ready: {snapshot}")
    memory.log_activity("models", json.dumps(snapshot))
    if not status.get("ollama_online"):
        agent_brain._speak_hud({"status": "warning", "detail": "Local Ollama offline — cloud-only mode"})
    else:
        agent_brain._speak_hud({"status": "models", "aliases": snapshot})
    return snapshot


def main():
    _setup_rotating_log()
    init_models()
    banner()
    memory.log_activity("startup", "runner.py started all services.")

    # voice speaks agent results in real time
    agent_brain.set_speak_hook("voice", voice_service.speak)
    agent_brain.set_speak_hook("scheduler", voice_service.speak)

    # auto-load skills (skills/*.py register their own tools)
    import tools_schema
    loaded = tools_schema.load_all_skills()
    print(f"[runner] skills loaded: {', '.join(loaded) or 'none'}")

    # HUD overlay (transparent always-on-top widget)
    if os.getenv("HUD_ENABLED", "1") == "1":
        import hud_overlay
        if hud_overlay.start_hud():
            print("[runner] HUD overlay started")

    # event bus (condition-based triggers, 24/7 watchers)
    import event_bus
    event_bus.EventBus(tick_seconds=int(os.getenv("EVENT_TICK", "30"))).start()
    print("[runner] event bus running (battery/adb/downloads/cpu watchers)")

    # system watcher (clipboard, idle time, foreground window, file downloads)
    import system_watcher
    system_watcher.start_watcher()
    print("[runner] system watcher running (clipboard/idle/windows/files)")

    # screen history (pixel-hash diff + local OCR index) — opt-in
    import screen_history
    if screen_history.start():
        print("[runner] screen history running (SCREEN_HISTORY=1)")

    # nightly sleep cycle: memory consolidation + pruning at 04:00
    import sleep_cycle
    sleep_cycle.start_sleep_cycle(hour=int(os.getenv("SLEEP_CYCLE_HOUR", "4")))
    print("[runner] sleep cycle scheduled (04:00 distill + prune)")

    # proactive suggestions (scored, mode-aware — never naggy)
    import proactive
    proactive.ProactiveEngine().start()
    print("[runner] proactive engine running")

    scheduler_service.Scheduler().start()
    print("[runner] scheduler running (24/7 reminders & automations)")

    if config.VOICE_ENABLED:
        voice_service.start_voice()
        print("[runner] voice loop started")
    else:
        print("[runner] voice disabled (VOICE_ENABLED=0)")

    if config.TELEGRAM_BOT_TOKEN:
        threading.Thread(target=start_bot, daemon=True).start()
        print("[runner] telegram bot starting")
    else:
        print("[runner] telegram bot skipped (no TELEGRAM_BOT_TOKEN)")

    print("[runner] dashboard starting — press Ctrl+C to stop\n")
    start_uvicorn()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[runner] shutting down.")
