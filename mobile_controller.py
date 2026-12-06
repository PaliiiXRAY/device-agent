"""Mobile control bridge: drives an Android phone over ADB (Wi-Fi or USB)."""

import subprocess
import tempfile
import time
import os

ADB_HOST = os.getenv("ADB_HOST", "").strip()  # phone's Wi-Fi adb address (empty = unconfigured/default USB)


class ADBError(RuntimeError):
    pass


def _adb(*args, timeout=15):
    cmd = ["adb", *(["-s", ADB_HOST] if ADB_HOST else []), *args]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ADBError("adb executable not found on PATH. Install Android platform-tools.")
    except subprocess.TimeoutExpired:
        raise ADBError(f"adb timed out: {' '.join(args)}")
    if p.returncode != 0:
        raise ADBError(f"adb failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def ensure_connected() -> str:
    """Connect to the phone over Wi-Fi; returns device serial. Raises ADBError if unreachable."""
    if not ADB_HOST:
        # Check if a USB device is attached when Wi-Fi ADB_HOST isn't set
        _adb("get-state")
        return "usb-default"
    p = subprocess.run(["adb", "connect", ADB_HOST], capture_output=True, text=True, timeout=10)
    out = (p.stdout + p.stderr).strip()
    if "connected" not in out.lower():
        raise ADBError(f"Could not connect to {ADB_HOST}: {out}")
    _adb("get-state")
    return ADB_HOST


def wake_and_unlock(pin: str = None):
    """Wake the screen, swipe up to dismiss keyguard, optionally type a PIN."""
    _adb("shell", "input", "keyevent", "26")      # power button: wake
    time.sleep(1)
    # swipe up from bottom-center to unlock / reach lockscreen PIN pad
    _adb("shell", "input", "swipe", "540", "1800", "540", "400", "300")
    time.sleep(1)
    if pin:
        _adb("shell", "input", "text", pin)
        _adb("shell", "input", "keyevent", "66")  # enter
    return "Phone woken and unlocked."


def open_app(package_name: str):
    _adb("shell", "monkey", "-p", package_name, "-c",
         "android.intent.category.LAUNCHER", "1", timeout=20)
    return f"Launched {package_name}."


def tap_screen(x: int, y: int):
    _adb("shell", "input", "tap", str(x), str(y))
    return f"Tapped ({x}, {y})."


def type_text(text: str):
    # input text cannot contain spaces unescaped; spaces -> %s
    _adb("shell", "input", "text", text.replace(" ", "%s"))
    return f"Typed text ({len(text)} chars)."


def press_key(keycode: str):
    _adb("shell", "input", "keyevent", keycode)
    return f"Sent keyevent {keycode}."


def take_screenshot() -> str:
    """Capture phone screen and save to a local PNG. Returns the file path."""
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(path, "wb") as f:
        p = subprocess.run(["adb", *(["-s", ADB_HOST] if ADB_HOST else []), "exec-out", "screencap", "-p"],
                           stdout=f, stderr=subprocess.PIPE, timeout=20)
    if p.returncode != 0:
        raise ADBError(f"screencap failed: {p.stderr.decode(errors='ignore')}")
    return path


def ui_dump() -> str:
    """Dump the Android UI hierarchy XML to a local file; returns the path."""
    fd, local = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    _adb("shell", "uiautomator", "dump", "/sdcard/window_dump.xml", timeout=20)
    p = subprocess.run(["adb", *(["-s", ADB_HOST] if ADB_HOST else []), "pull", "/sdcard/window_dump.xml", local],
                       capture_output=True, text=True, timeout=20)
    _adb("shell", "rm", "/sdcard/window_dump.xml", timeout=10)
    if p.returncode != 0:
        raise ADBError(f"ui dump pull failed: {p.stderr.strip()}")
    return local


def _nodes(xml_path: str):
    import xml.etree.ElementTree as ET
    tree = ET.parse(xml_path)
    for node in tree.iter("node"):
        yield node.attrib


def _bounds_center(attrs: dict) -> tuple[int, int]:
    b = attrs["bounds"]                      # e.g. "[24,118][516,182]"
    (l, t), (r, btm) = [tuple(map(int, p.split(","))) for p in b.strip("[]").split("][")]
    return (l + r) // 2, (t + btm) // 2


def tap_by_text(text: str) -> str:
    """Find a tappable node whose text/content-desc contains `text` and tap its
    center — grounded on the UI tree instead of guessed coordinates."""
    path = ui_dump()
    for a in _nodes(path):
        haystack = (a.get("text") or "").lower() + " " + (a.get("content-desc") or "").lower()
        if text.lower() in haystack:
            x, y = _bounds_center(a)
            tap_screen(x, y)
            return f"Tapped '{text}' at ({x}, {y})."
    return f"No element matching '{text}' on screen."


def tap_by_id(resource_id: str) -> str:
    path = ui_dump()
    for a in _nodes(path):
        if a.get("resource-id", "").endswith(resource_id):
            x, y = _bounds_center(a)
            tap_screen(x, y)
            return f"Tapped resource-id '{resource_id}' at ({x}, {y})."
    return f"No element with resource-id '{resource_id}' on screen."


def read_screen_text() -> str:
    """All visible text on the phone screen, from the UI tree (no OCR needed)."""
    path = ui_dump()
    texts = [a["text"] for a in _nodes(path) if a.get("text", "").strip()]
    raw = "\n".join(texts[:60]) or "(no text on screen)"
    import guard
    clean, suspicious = guard.filter_untrusted(guard.redact(raw))
    return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + clean


def read_notifications() -> str:
    raw = _adb("shell", "dumpsys", "notification", "--noredact", timeout=20)[:4000]
    import guard
    clean, suspicious = guard.filter_untrusted(guard.redact(raw))
    return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + clean


def send_shell(shell_cmd: str) -> str:
    return _adb("shell", shell_cmd, timeout=30)


def get_state() -> dict:
    if not ADB_HOST:
        return {"device": None, "connected": False, "configured": False}
    try:
        battery = _adb("shell", "dumpsys", "battery", timeout=10)
        level = next((l.split(":")[1].strip() for l in battery.splitlines()
                      if "level" in l), "?")
        return {"device": ADB_HOST, "connected": True, "configured": True, "battery_level": level}
    except ADBError as e:
        return {"device": ADB_HOST, "connected": False, "configured": True, "error": str(e)}
