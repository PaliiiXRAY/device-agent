"""System watchers: proactive situational awareness without any LLM calls.

- Downloads folder (watchdog if available, polling fallback)
- Clipboard daemon (pyperclip polling; remembers history, detects URLs/errors)
- Idle tracker + foreground window title (win32; logs work context)

Everything feeds memory.log_activity and event_bus.STATE, so rules like
'clipboard contains a github link' can trigger automations."""

import threading
import time

import memory

POLL_SECONDS = 2
CLIP_HISTORY_MAX = 50

_clip_history: list[dict] = []
_last_clip = None
_idle_seconds = 0
_fg_window = ""
_lock = threading.Lock()


def get_state() -> dict:
    with _lock:
        return {"idle_seconds": _idle_seconds, "fg_window": _fg_window,
                "clipboard": _last_clip or ""}


def clipboard_history() -> list[dict]:
    with _lock:
        return list(_clip_history)


def _watch_clipboard():
    global _last_clip
    try:
        import pyperclip
        text = pyperclip.paste()
        with _lock:
            changed = bool(text and text != _last_clip)
            if changed:
                _last_clip = text
        if changed:
            entry = {"ts": time.strftime("%H:%M:%S"), "text": text[:500]}
            kind = None
            low = text.lower()
            if "github.com" in low:
                kind = "github_link"
            elif "youtube.com" in low or "youtu.be" in low:
                kind = "youtube_link"
            elif low.startswith(("traceback", "error", "exception")):
                kind = "error_text"
            elif text.startswith(("http://", "https://")):
                kind = "url"
            if kind:
                memory.log_activity(f"clipboard_{kind}", text[:300])
            with _lock:
                _clip_history.append(entry)
                del _clip_history[:-CLIP_HISTORY_MAX]
    except Exception:
        pass


def _watch_idle_and_window():
    global _idle_seconds, _fg_window
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
        tick32 = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        millis = (tick32 - lii.dwTime) & 0xFFFFFFFF
        with _lock:
            _idle_seconds = millis // 1000
    except Exception:
        pass
    try:
        import pygetwindow
        active = pygetwindow.getActiveWindow()
        title = active.title if active else ""
        if title and title != _fg_window:
            with _lock:
                _fg_window = title
            memory.log_activity("window_focus", title[:200])
    except Exception:
        pass


def _watch_files():
    folder = __import__("os").path.expanduser(
        __import__("os").getenv("WATCH_DOWNLOADS", "~/Downloads"))
    try:
        import os
        if not os.path.isdir(folder):
            return
        seen = getattr(_watch_files, "_seen", None)
        if seen is None:
            _watch_files._seen = set(os.listdir(folder))
            return
        for f in os.listdir(folder):
            if f not in seen:
                memory.log_activity("file_downloaded", f)
                seen.add(f)
    except Exception:
        pass


class SystemWatcher(threading.Thread):
    def __init__(self, poll_seconds: int = POLL_SECONDS):
        super().__init__(daemon=True, name="system-watcher")
        self.poll_seconds = poll_seconds

    def run(self):
        memory.log_activity("watcher", "System watcher started.")
        while True:
            _watch_clipboard()
            _watch_idle_and_window()
            _watch_files()
            time.sleep(self.poll_seconds)


def start_watcher() -> SystemWatcher:
    w = SystemWatcher()
    w.start()
    return w
