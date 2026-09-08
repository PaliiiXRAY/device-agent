"""Desktop automation node for Windows: shell, apps, hotkeys, screen vision."""

import platform
import shutil
import subprocess

import pyautogui

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.3


def run_terminal_command(cmd: str) -> str:
    """Run a shell command (PowerShell on Windows) and return combined output."""
    shell = ["powershell", "-NoProfile", "-Command", cmd] if platform.system() == "Windows" \
        else ["bash", "-lc", cmd]
    p = subprocess.run(shell, capture_output=True, text=True, timeout=60)
    return (p.stdout + p.stderr).strip()[:4000] or "(no output)"


def open_application(app_name: str) -> str:
    path = shutil.which(app_name)
    if path:
        subprocess.Popen([path])
        return f"Launched {app_name}."
    if platform.system() == "Windows":
        subprocess.Popen(["cmd", "/c", "start", "", app_name], shell=True)
        return f"Requested OS to open {app_name}."
    raise FileNotFoundError(f"Cannot find application: {app_name}")


def press_hotkey(keys: str) -> str:
    """keys like 'ctrl+shift+esc' or a single key like 'enter'."""
    parts = [k.strip().lower() for k in keys.split("+")]
    if len(parts) == 1:
        pyautogui.press(parts[0])
    else:
        pyautogui.hotkey(*parts)
    return f"Pressed {keys}."


def type_on_desktop(text: str) -> str:
    pyautogui.typewrite(text, interval=0.02)
    return f"Typed {len(text)} chars on desktop."


def click_screen(x: int, y: int) -> str:
    pyautogui.click(x, y)
    return f"Clicked ({x}, {y})."


def take_screenshot() -> str:
    path = pyautogui.screenshot("desktop_screen.png")
    return str(path)


def get_system_stats() -> str:
    return run_terminal_command(
        "Get-CimInstance Win32_OperatingSystem | "
        "Select-Object Caption,LastBootUpTime,FreePhysicalMemory | Format-List"
        if platform.system() == "Windows"
        else "uptime && free -m"
    )
