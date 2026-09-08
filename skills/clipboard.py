"""Clipboard skill: read/copy the desktop clipboard (uses pyperclip)."""

import skills


def _read() -> str:
    import pyperclip
    return pyperclip.paste()[:2000] or "(clipboard empty)"


def _copy(text: str) -> str:
    import pyperclip
    pyperclip.copy(text)
    return f"Copied {len(text)} chars to clipboard."


skills.register("clipboard_read", "Read the desktop clipboard text.",
                {}, _read, risk="read")
skills.register("clipboard_copy", "Copy text to the desktop clipboard.",
                {"text": {"type": "string", "required": True}}, _copy, risk="low")
