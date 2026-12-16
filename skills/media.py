"""Windows media playback keys, WMI display brightness, and workstation lock skill."""

import ctypes
import platform
import subprocess

import cancellation
import skills

VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
_KEYEVENTF_KEYUP = 0x0002

_MEDIA_ACTIONS: dict[str, tuple[int, str]] = {
    "play_pause": (VK_MEDIA_PLAY_PAUSE, "playpause"),
    "play": (VK_MEDIA_PLAY_PAUSE, "playpause"),
    "pause": (VK_MEDIA_PLAY_PAUSE, "playpause"),
    "next": (VK_MEDIA_NEXT_TRACK, "nexttrack"),
    "next_track": (VK_MEDIA_NEXT_TRACK, "nexttrack"),
    "skip": (VK_MEDIA_NEXT_TRACK, "nexttrack"),
    "prev": (VK_MEDIA_PREV_TRACK, "prevtrack"),
    "previous": (VK_MEDIA_PREV_TRACK, "prevtrack"),
    "prev_track": (VK_MEDIA_PREV_TRACK, "prevtrack"),
    "previous_track": (VK_MEDIA_PREV_TRACK, "prevtrack"),
    "stop": (VK_MEDIA_STOP, "stop"),
    "volume_up": (VK_VOLUME_UP, "volumeup"),
    "vol_up": (VK_VOLUME_UP, "volumeup"),
    "volume_down": (VK_VOLUME_DOWN, "volumedown"),
    "vol_down": (VK_VOLUME_DOWN, "volumedown"),
    "mute": (VK_VOLUME_MUTE, "volumemute"),
    "volume_mute": (VK_VOLUME_MUTE, "volumemute"),
}


def _check_cancelled() -> None:
    tok = cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()


def _send_media_key(vk_code: int, pyautogui_key: str) -> None:
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, _KEYEVENTF_KEYUP, 0)
        return
    except Exception:
        pass
    import pyautogui
    pyautogui.press(pyautogui_key)


def _run_powershell(script: str) -> str:
    full_script = script if "$ErrorActionPreference" in script else f"$ErrorActionPreference = 'Stop'; {script}"
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", full_script],
        capture_output=True,
        text=True,
        timeout=10,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0 or (not stdout and stderr):
        raise RuntimeError(stderr or stdout or f"PowerShell exited with code {proc.returncode}")
    return stdout


def _media_control(action: str) -> str:
    """Send a Windows media transport key (play_pause, next, prev, stop, volume_up, volume_down, mute)."""
    _check_cancelled()
    if platform.system() != "Windows":
        return "Media control is only supported on Windows."
    norm = (action or "").strip().lower().replace("-", "_").replace(" ", "_")
    spec = _MEDIA_ACTIONS.get(norm)
    if spec is None:
        valid = "play_pause, next, prev, stop, volume_up, volume_down, mute"
        return f"Unsupported media action '{action}'. Valid actions: {valid}."
    vk_code, pya_key = spec
    try:
        _send_media_key(vk_code, pya_key)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return f"Media key '{norm}' failed: {type(exc).__name__}: {exc}"
    return f"Sent media key: {norm}."


def _system_brightness(level: int | None = None) -> str:
    """Get or set Windows internal display brightness (0-100) via WMI."""
    _check_cancelled()
    if platform.system() != "Windows":
        return "Brightness control is only supported on Windows."
    try:
        if level is None:
            raw = _run_powershell(
                "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
                "| Select-Object -First 1 -ExpandProperty CurrentBrightness)"
            )
            if not raw:
                return "Brightness control unavailable on this display (no WMI monitor brightness reported)."
            pct = max(0, min(100, int(raw.splitlines()[0].strip())))
            return f"Display brightness: {pct}%."

        pct = max(0, min(100, int(level)))
        _run_powershell(
            f"$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            f"| Select-Object -First 1; "
            f"if (-not $m) {{ throw 'No WMI monitor brightness interface' }}; "
            f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
            f"-Arguments @{{ Timeout = 1; Brightness = {pct} }} | Out-Null"
        )
        return f"Display brightness set to {pct}%."
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return f"Brightness control unavailable: {type(exc).__name__}: {exc}"


def _system_lock_screen() -> str:
    """Lock the Windows workstation immediately via user32.LockWorkStation."""
    _check_cancelled()
    if platform.system() != "Windows":
        return "Screen lock is only supported on Windows."
    try:
        ok = bool(ctypes.windll.user32.LockWorkStation())
        if not ok:
            return "Failed to lock screen (LockWorkStation returned false)."
        return "Workstation screen locked."
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return f"Failed to lock screen: {type(exc).__name__}: {exc}"


skills.register(
    "media_control",
    "Control Windows media and music playback (play, pause, play_pause, next, prev, stop, volume_up, volume_down, mute).",
    {"action": {"type": "string", "required": True}},
    _media_control,
    risk="low",
)

skills.register(
    "system_brightness",
    "Get or set Windows screen brightness percentage (0-100) via WMI.",
    {"level": {"type": "integer", "required": False}},
    _system_brightness,
    risk="low",
)

skills.register(
    "system_lock_screen",
    "Lock the Windows computer screen (LockWorkStation).",
    {},
    _system_lock_screen,
    risk="medium",
)

skills.register_manifest(
    "media",
    {
        "triggers": [
            "media",
            "play",
            "pause",
            "next track",
            "previous track",
            "skip",
            "music",
            "song",
            "brightness",
            "dim",
            "lock screen",
            "lock my screen",
            "lock the screen",
            "lock pc",
            "lock computer",
            "lock workstation",
        ],
        "tools": [
            "media_control",
            "system_brightness",
            "system_lock_screen",
        ],
        "risk_defaults": {
            "media_control": "low",
            "system_brightness": "low",
            "system_lock_screen": "medium",
        },
    },
)
