"""Windows skill: list/focus/arrange desktop windows via pygetwindow."""

import skills


def _gw():
    import pygetwindow
    return pygetwindow


def _list_windows() -> str:
    wins = [t for t in _gw().getAllTitles() if t.strip()]
    return "\n".join(wins[:40]) or "No visible windows."


def _focus(title: str) -> str:
    matches = _gw().getWindowsWithTitle(title)
    if not matches:
        return f"No window matching '{title}'."
    w = matches[0]
    try:
        w.activate()
        return f"Focused window: {w.title}"
    except Exception as e:
        return f"Could not focus '{w.title}': {e}"


def _layout(name: str = "coding") -> str:
    """Simple window layouts: 'coding' = editor left, browser right."""
    gw = _gw()
    active = gw.getActiveWindow()
    if active is not None:
        screen_w, screen_h = active.screenWidth, active.screenHeight
    else:
        import ctypes
        screen_w = ctypes.windll.user32.GetSystemMetrics(0) or 1920
        screen_h = ctypes.windll.user32.GetSystemMetrics(1) or 1080
    placed = []
    pairs = {"coding": [("Code", 0), ("chrome", 1), ("edge", 1)],
             "research": [("chrome", 0), ("edge", 0), ("Code", 1)]}
    for key, slot in pairs.get(name.lower(), []):
        wins = gw.getWindowsWithTitle(key)
        if not wins:
            continue
        w = wins[0]
        half_w = screen_w // 2
        try:
            w.resizeTo(half_w, screen_h - 60)
            w.moveTo(0 if slot == 0 else half_w, 0)
            placed.append(f"{w.title[:40]} -> {'left' if slot == 0 else 'right'}")
        except Exception:
            pass
    return f"Applied '{name}' layout: " + ("; ".join(placed) or "no matching windows")


skills.register("windows_list", "List titles of open desktop windows.",
                {}, _list_windows, risk="read")
skills.register("windows_focus", "Focus a desktop window by (partial) title.",
                {"title": {"type": "string", "required": True}}, _focus, risk="low")
skills.register("windows_layout", "Snap windows into a layout ('coding' or 'research').",
                {"name": {"type": "string", "required": False}}, _layout, risk="medium")
