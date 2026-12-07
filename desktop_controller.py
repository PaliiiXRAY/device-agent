"""Desktop automation node for Windows: shell, apps, hotkeys, screen vision."""

import os
import platform
import shutil
import subprocess

import pyautogui

import config

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.3


def run_terminal_command(cmd: str) -> str:
    """Run a shell command (PowerShell on Windows) and return combined output."""
    shell = ["powershell", "-NoProfile", "-Command", cmd] if platform.system() == "Windows" \
        else ["bash", "-lc", cmd]
    p = subprocess.run(shell, capture_output=True, text=True, timeout=60)
    return (p.stdout + p.stderr).strip()[:4000] or "(no output)"


_BLOCKED_APP_EXTS = (".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta")
_APP_CACHE: dict = {"ts": 0.0, "apps": []}


def _list_windows_apps() -> list[dict]:
    """Query installed Windows Start Menu / Store / Desktop apps via Get-StartApps."""
    import json
    import time
    now = time.time()
    if _APP_CACHE["apps"] and now - _APP_CACHE["ts"] < 60:
        return _APP_CACHE["apps"]
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=10,
        )
        raw = (p.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        apps = data if isinstance(data, list) else [data]
        _APP_CACHE["apps"] = [a for a in apps if isinstance(a, dict) and a.get("Name") and a.get("AppID")]
        _APP_CACHE["ts"] = now
        return _APP_CACHE["apps"]
    except Exception:
        return []


def _find_start_app(query: str) -> tuple[dict | None, list[str]]:
    """Find best matching installed Windows app by exact, substring, or fuzzy match."""
    import difflib
    apps = _list_windows_apps()
    if not apps:
        return None, []
    q = query.strip().lower()
    for a in apps:
        if a["Name"].lower() == q:
            return a, []
    subs = [a for a in apps if q in a["Name"].lower()]
    if subs:
        subs.sort(key=lambda a: len(a["Name"]))
        return subs[0], [s["Name"] for s in subs[:5]]
    names = [a["Name"] for a in apps]
    close = difflib.get_close_matches(query, names, n=5, cutoff=0.55)
    if close:
        hit = next((a for a in apps if a["Name"] == close[0]), None)
        return hit, close
    return None, []


def open_application(app_name: str) -> str:
    app = (app_name or "").strip()
    if not app:
        raise ValueError("Empty application name.")
    if not config.ALLOW_DANGEROUS:
        if app.startswith("\\\\") or app.lower().endswith(_BLOCKED_APP_EXTS):
            raise ValueError(f"Blocked potentially unsafe launch target: {app}")
    path = shutil.which(app)
    if path:
        subprocess.Popen([path])
        return f"Launched {app}."
    if platform.system() == "Windows":
        match, suggestions = _find_start_app(app)
        if match:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{match['AppID']}"])
            return f"Launched {match['Name']}."
        try:
            os.startfile(app)
            return f"Requested OS to open {app}."
        except OSError:
            hint = f" Closest installed apps: {', '.join(suggestions)}." if suggestions else ""
            return f"Could not find '{app}' installed on this PC.{hint}"
    raise FileNotFoundError(f"Cannot find application: {app}")


def press_hotkey(keys: str) -> str:
    """keys like 'ctrl+shift+esc' or a single key like 'enter'."""
    parts = [k.strip().lower() for k in keys.split("+")]
    if len(parts) == 1:
        pyautogui.press(parts[0])
    else:
        pyautogui.hotkey(*parts)
    return f"Pressed {keys}."


def type_on_desktop(text: str) -> str:
    if text.isascii():
        pyautogui.typewrite(text, interval=0.02)
    else:
        import pyperclip
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
    return f"Typed {len(text)} chars on desktop."


def click_screen(x: int, y: int) -> str:
    pyautogui.click(x, y)
    return f"Clicked ({x}, {y})."


def take_screenshot() -> str:
    out = os.path.join(config.DATA_DIR, "desktop_screen.png")
    pyautogui.screenshot(out)
    return out


def get_system_stats() -> str:
    return run_terminal_command(
        "Get-CimInstance Win32_OperatingSystem | "
        "Select-Object Caption,LastBootUpTime,FreePhysicalMemory | Format-List"
        if platform.system() == "Windows"
        else "uptime && free -m"
    )


def _uia_window(window_title: str = ""):
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from pywinauto import Desktop
    desk = Desktop(backend="uia")
    wins = desk.windows()
    if window_title:
        low = window_title.lower()
        for w in wins:
            if low in (w.window_text() or "").lower():
                return w
    try:
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        if hwnd:
            return desk.window(handle=hwnd)
    except Exception:
        pass
    if wins:
        return wins[0]
    raise RuntimeError("No accessible desktop window found")


def list_ui_elements(window_title: str = "", limit: int = 40) -> str:
    """Inspect interactive UI elements (buttons, inputs, tabs, menu items)
    of the active or named Windows app via UI Automation (no pixel guessing)."""
    if platform.system() != "Windows":
        return "UI Automation is only supported on Windows."
    try:
        win = _uia_window(window_title)
        title = win.window_text() or "(untitled)"
        items = []
        wanted = {"Button", "Edit", "MenuItem", "TabItem", "CheckBox",
                  "ComboBox", "Hyperlink", "ListItem"}
        for ctrl in win.descendants():
            info = ctrl.element_info
            ctype = getattr(info, "control_type", "") or ""
            name = (getattr(info, "name", "") or "").strip()
            if not name or (wanted and ctype not in wanted):
                continue
            try:
                rect = info.rectangle
                cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
                items.append(f"[{ctype}] {name[:60]} @ ({cx},{cy})")
            except Exception:
                items.append(f"[{ctype}] {name[:60]}")
            if len(items) >= limit:
                break
        return f"Window: {title}\n" + ("\n".join(items) or "(no labeled UIA controls found)")
    except Exception as e:
        return f"UIA inspection failed: {type(e).__name__}: {e}"


def click_ui_element(name: str, window_title: str = "") -> str:
    """Find a visible UI element by name via Windows UI Automation and click/invoke it."""
    if platform.system() != "Windows":
        return "UI Automation is only supported on Windows."
    try:
        win = _uia_window(window_title)
        low = name.strip().lower()
        for ctrl in win.descendants():
            info = ctrl.element_info
            cname = (getattr(info, "name", "") or "").strip()
            if cname and low in cname.lower():
                try:
                    ctrl.invoke()
                    return f"Invoked UI element '{cname}'."
                except Exception:
                    rect = info.rectangle
                    cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
                    pyautogui.click(cx, cy)
                    return f"Clicked UI element '{cname}' at ({cx}, {cy})."
        return f"No UI element matching '{name}' found in '{win.window_text()}'."
    except Exception as e:
        return f"UIA click failed: {type(e).__name__}: {e}"


def set_volume(level: int | None = None, mute: bool | None = None) -> str:
    """Get or set Windows master speaker volume (0-100) and mute state via pycaw."""
    if platform.system() != "Windows":
        return "Volume control is only supported on Windows."
    try:
        from pycaw.pycaw import AudioUtilities

        speakers = AudioUtilities.GetSpeakers()
        vol = getattr(speakers, "EndpointVolume", None)
        if vol is None:
            from comtypes import CLSCTX_ALL
            from ctypes import cast, POINTER
            from pycaw.pycaw import IAudioEndpointVolume
            interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            vol = cast(interface, POINTER(IAudioEndpointVolume))
        if level is not None:
            pct = max(0, min(100, int(level)))
            vol.SetMasterVolumeLevelScalar(pct / 100.0, None)
        if mute is not None:
            vol.SetMute(1 if mute else 0, None)
        cur_pct = round(vol.GetMasterVolumeLevelScalar() * 100)
        is_muted = bool(vol.GetMute())
        return f"Volume: {cur_pct}% ({'muted' if is_muted else 'unmuted'})."
    except Exception as e:
        return f"Volume control error: {type(e).__name__}: {e}"
