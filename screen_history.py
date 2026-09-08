"""Screen history: continuous pixel-hash diffing + local OCR indexing.

Captures the display at a low rate, discards identical frames by hash, and on
significant visual change runs OCR (pytesseract if installed) and stores the
text in a searchable local index. Answers 'what was on screen N minutes ago?'
with zero LLM/vision-API cost. Disabled unless SCREEN_HISTORY=1."""

import hashlib
import json
import os
import threading
import time

import config

STORE = os.path.join(config.DATA_DIR, "screen_history.jsonl")
_enabled = os.getenv("SCREEN_HISTORY", "0") == "1"
_interval = float(os.getenv("SCREEN_HISTORY_INTERVAL", "5"))


def _ocr(image) -> str:
    try:
        import pytesseract
        return pytesseract.image_to_string(image)
    except Exception:
        return ""


def capture_once() -> dict | None:
    """One capture-and-maybe-index pass. Returns the stored entry or None."""
    try:
        import pyautogui
        img = pyautogui.screenshot()
        digest = hashlib.md5(img.tobytes()).hexdigest()
    except Exception:
        return None

    if os.path.exists(STORE):
        with open(STORE, "rb") as f:
            try:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 400))
                last = f.read().decode(errors="ignore").strip().splitlines()[-1]
                if json.loads(last).get("hash") == digest:
                    return None                     # identical frame — skip
            except Exception:
                pass

    text = _ocr(img)
    entry = {"ts": time.time(), "hash": digest, "text": text[:4000]}
    with open(STORE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def search(query: str, minutes: int = 60, limit: int = 5) -> list[dict]:
    """Search recent screen OCR text."""
    if not os.path.exists(STORE):
        return []
    cutoff = time.time() - minutes * 60
    hits = []
    with open(STORE, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("ts", 0) >= cutoff and query.lower() in e.get("text", "").lower():
                hits.append({"ts": time.strftime("%H:%M:%S", time.localtime(e["ts"])),
                             "excerpt": e["text"][max(0, e["text"].lower().find(
                                 query.lower()) - 60):
                                     e["text"].lower().find(query.lower()) + 120]})
    return hits[-limit:][::-1]


class ScreenHistory(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="screen-history")

    def run(self):
        while _enabled:
            capture_once()
            time.sleep(_interval)


def start() -> ScreenHistory | None:
    if not _enabled:
        return None
    t = ScreenHistory()
    t.start()
    return t
