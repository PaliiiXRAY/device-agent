"""WhatsApp skill: Desktop UIA (1:1 & group chats) with header guard and ADB wa.me fallback."""

import difflib
import platform
import re
import shlex
import time
import urllib.parse

import cancellation
import guard
import mobile_controller
import skills
from skills import contacts

_PHONE_LAUNCH_WAIT_S = 1.5
_DESKTOP_SEARCH_WAIT_S = 0.7
_DESKTOP_OPEN_WAIT_S = 0.4
_DESKTOP_SEND_WAIT_S = 0.5
_desktop_degraded = False


class DesktopUIAError(RuntimeError):
    """Raised when WhatsApp Desktop window or UIA selectors are unavailable/degraded."""


def _check_cancelled() -> None:
    tok = cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()


def _wait_or_cancel(seconds: float) -> None:
    """Sleep up to `seconds`, waking immediately if the active CancellationToken cancels."""
    if seconds <= 0:
        _check_cancelled()
        return
    tok = cancellation.current_token()
    if tok is not None:
        if tok.wait(seconds):
            tok.throw_if_cancelled()
        tok.throw_if_cancelled()
    else:
        time.sleep(seconds)


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def _looks_like_phone(raw: str) -> str:
    """Return normalized E.164 phone if `raw` looks like a phone number, else ''."""
    s = (raw or "").strip()
    if not s or not re.fullmatch(r"[\+\d\s\-\(\)]{7,20}", s):
        return ""
    norm = contacts.normalize_phone(s)
    if norm.startswith("+") and len(_digits(norm)) >= 8:
        return norm
    return ""


def _pick_best_contact(raw_query: str, hits: list[dict]) -> dict:
    q_low = raw_query.strip().lower()
    for hit in hits:
        name = str(hit.get("name") or "").strip().lower()
        wa_id = str(hit.get("whatsapp_id") or "").strip().lower()
        aliases = [a.strip().lower() for a in str(hit.get("aliases") or "").split(",") if a.strip()]
        if q_low in (name, wa_id, *aliases):
            return hit
    return hits[0]


def _resolve_target(to: str) -> dict:
    """Resolve `to` via contacts._lookup_struct (1:1 phone/contact or group chat name)."""
    raw = (to or "").strip()
    if not raw:
        return {
            "target_label": "",
            "search_query": "",
            "phone": "",
            "expected_names": [],
            "is_contact": False,
        }

    hits = contacts._lookup_struct(raw)
    if hits:
        hit = _pick_best_contact(raw, hits)
        c_name = str(hit.get("name") or "").strip()
        c_phone = contacts.normalize_phone(str(hit.get("phone") or ""))
        if not (c_phone.startswith("+") and len(_digits(c_phone)) >= 8):
            c_phone = ""
        c_wa_id = str(hit.get("whatsapp_id") or "").strip()
        if not c_phone and c_wa_id:
            c_phone = _looks_like_phone(c_wa_id)
        aliases = [a.strip() for a in str(hit.get("aliases") or "").split(",") if a.strip()]
        search_query = c_name or raw
        expected: list[str] = []
        for item in (c_name, raw, c_wa_id, *aliases):
            if item and item not in expected:
                expected.append(item)
        return {
            "target_label": c_name or raw,
            "search_query": search_query,
            "phone": c_phone,
            "expected_names": expected,
            "is_contact": True,
        }

    raw_phone = _looks_like_phone(raw)
    if raw_phone:
        return {
            "target_label": raw_phone,
            "search_query": raw_phone,
            "phone": raw_phone,
            "expected_names": [raw_phone, raw],
            "is_contact": False,
        }

    return {
        "target_label": raw,
        "search_query": raw,
        "phone": "",
        "expected_names": [raw],
        "is_contact": False,
    }


def _norm_title(text: str) -> str:
    cleaned = re.sub(r"[^\w\s+]", " ", (text or "").lower())
    return " ".join(cleaned.split())


def _header_matches(active_header: str, expected_names: list[str], phone: str = "") -> bool:
    """Return True if the active WhatsApp Desktop chat header matches any expected target."""
    raw = (active_header or "").strip()
    if not raw:
        return False
    first_line = raw.splitlines()[0].strip()
    norm_header = _norm_title(first_line)

    if phone:
        p_digits = _digits(phone)
        h_digits = _digits(first_line)
        if len(p_digits) >= 10 and len(h_digits) >= 10 and h_digits[-10:] == p_digits[-10:]:
            return True

    for cand in expected_names:
        c_str = (cand or "").strip()
        if not c_str:
            continue
        if first_line.lower() == c_str.lower():
            return True
        norm_cand = _norm_title(c_str)
        if not norm_cand or not norm_header:
            continue
        if norm_header == norm_cand:
            return True
        if difflib.SequenceMatcher(None, norm_header, norm_cand).ratio() >= 0.85:
            return True
    return False


def _ctrl_text(ctrl) -> str:
    try:
        info = ctrl.element_info
        name = (getattr(info, "name", "") or "").strip()
        if name:
            return name
    except Exception:
        pass
    try:
        return (ctrl.window_text() or "").strip()
    except Exception:
        return ""


def _ctrl_auto_id(ctrl) -> str:
    try:
        return (getattr(ctrl.element_info, "automation_id", "") or "").strip().lower()
    except Exception:
        return ""


def _ctrl_type(ctrl) -> str:
    try:
        return (getattr(ctrl.element_info, "control_type", "") or "").strip()
    except Exception:
        return ""


def _window_process_name(cand, psutil_mod) -> str:
    if psutil_mod is None:
        return ""
    try:
        pid = getattr(cand.element_info, "process_id", None)
        if not pid:
            return ""
        return (psutil_mod.Process(int(pid)).name() or "").strip().lower()
    except Exception:
        return ""


def _get_whatsapp_window():
    """Locate and return the pywinauto UIA window wrapper for WhatsApp.Root.exe."""
    if platform.system() != "Windows":
        raise DesktopUIAError("WhatsApp Desktop UIA is only supported on Windows.")
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from pywinauto import Application, Desktop
    except Exception as exc:
        raise DesktopUIAError(f"pywinauto unavailable: {exc}") from exc

    try:
        import psutil
    except Exception:
        psutil = None

    win = None
    if psutil is not None:
        try:
            procs = list(psutil.process_iter(["pid", "name"]))
        except Exception:
            procs = []
        for proc in procs:
            try:
                pname = (proc.info.get("name") or "").lower()
                if pname not in ("whatsapp.root.exe", "whatsapp.exe"):
                    continue
                app = Application(backend="uia").connect(process=proc.info["pid"])
                cand = app.top_window()
                if cand is not None:
                    win = cand
                    break
            except Exception:
                continue

    if win is None:
        desk = Desktop(backend="uia")
        for cand in desk.windows():
            pname = _window_process_name(cand, psutil)
            norm_title = " ".join(_ctrl_text(cand).lower().split())
            if pname in ("whatsapp.root.exe", "whatsapp.exe"):
                win = cand
                break
            if pname in ("applicationframehost.exe", "") and norm_title == "whatsapp":
                win = cand
                break

    if win is None:
        raise DesktopUIAError("WhatsApp.Root.exe window not found. Is WhatsApp Desktop open?")

    try:
        win.set_focus()
    except Exception:
        pass
    return win


def _find_search_box(win):
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) != "Edit":
            continue
        name = _ctrl_text(ctrl).lower()
        aid = _ctrl_auto_id(ctrl)
        if "search" in name or "search" in aid or "query" in aid:
            return ctrl
    raise DesktopUIAError("WhatsApp Desktop search input selector not found (UI degraded).")


def _find_composer(win):
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) != "Edit":
            continue
        name = _ctrl_text(ctrl).lower()
        aid = _ctrl_auto_id(ctrl)
        if "search" in name or "search" in aid or "query" in aid:
            continue
        if any(k in name or k in aid for k in ("message", "type a message", "compose", "input")):
            return ctrl
    raise DesktopUIAError("WhatsApp Desktop message composer selector not found (UI degraded).")


def _read_active_chat_header(win) -> str:
    """Read the currently open chat's header title from WhatsApp Desktop UIA."""
    try:
        win_rect = win.element_info.rectangle
        sidebar_cutoff = win_rect.left + int((win_rect.right - win_rect.left) * 0.28)
        header_bottom = win_rect.top + 180
    except Exception:
        sidebar_cutoff = None
        header_bottom = None

    fallback_candidates: list[str] = []
    for ctrl in win.descendants():
        aid = _ctrl_auto_id(ctrl)
        ctype = _ctrl_type(ctrl)
        txt = _ctrl_text(ctrl)
        if not txt:
            continue
        if any(k in aid for k in ("titlebutton", "chattitle", "conversationtitle", "headertext", "titletext")):
            return txt
        if ctype in ("Button", "Text") and sidebar_cutoff is not None and header_bottom is not None:
            try:
                rect = ctrl.element_info.rectangle
                if rect.left >= sidebar_cutoff and rect.top <= header_bottom:
                    if txt.lower() not in ("whatsapp", "search", "video call", "voice call", "menu"):
                        fallback_candidates.append(txt)
            except Exception:
                continue

    if fallback_candidates:
        return fallback_candidates[0]
    raise DesktopUIAError("WhatsApp Desktop active chat header selector not found (UI degraded).")


def _escape_type_keys(text: str) -> str:
    return re.sub(r"([+^%~(){}])", r"{\1}", text)


def _enter_text_into_control(ctrl, text: str) -> None:
    try:
        ctrl.click_input()
    except Exception:
        try:
            ctrl.set_focus()
        except Exception:
            pass
    if text.isascii() and "\n" not in text and "\r" not in text:
        ctrl.type_keys("^a{BACKSPACE}" + _escape_type_keys(text), with_spaces=True, with_newlines=False)
        return
    try:
        import pyperclip
        prev_clip = None
        try:
            prev_clip = pyperclip.paste()
        except Exception:
            prev_clip = None
        try:
            pyperclip.copy(text)
            ctrl.type_keys("^a{BACKSPACE}^v")
            return
        finally:
            if prev_clip is not None:
                try:
                    pyperclip.copy(prev_clip)
                except Exception:
                    pass
    except Exception:
        pass
    lines = text.replace("\r\n", "\n").split("\n")
    encoded = "+{ENTER}".join(_escape_type_keys(ln) for ln in lines)
    ctrl.type_keys("^a{BACKSPACE}" + encoded, with_spaces=True, with_newlines=False)


def _desktop_search_and_open(target: str) -> str:
    """Focus WhatsApp Desktop, search `target`, open chat, and return active chat header."""
    _check_cancelled()
    win = _get_whatsapp_window()
    search_box = _find_search_box(win)
    _enter_text_into_control(search_box, target)
    _wait_or_cancel(_DESKTOP_SEARCH_WAIT_S)

    target_low = target.strip().lower()
    clicked = False
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) != "ListItem":
            continue
        txt = _ctrl_text(ctrl)
        if txt and target_low in txt.lower():
            try:
                ctrl.click_input()
            except Exception:
                ctrl.invoke()
            clicked = True
            break

    if not clicked:
        search_box.type_keys("{DOWN}{ENTER}")
    _wait_or_cancel(_DESKTOP_OPEN_WAIT_S)
    return _read_active_chat_header(win)


def _desktop_type_and_send(message: str) -> None:
    """Type `message` into the active WhatsApp Desktop chat composer and press Enter."""
    _check_cancelled()
    win = _get_whatsapp_window()
    composer = _find_composer(win)
    _enter_text_into_control(composer, message)
    composer.type_keys("{ENTER}")
    _wait_or_cancel(_DESKTOP_SEND_WAIT_S)


def _verify_message_sent(message: str) -> bool | None:
    """Verify a bubble containing `message` appears in the active WhatsApp Desktop chat.

    Returns True if verified, False if scanned chat does not show the message,
    or None if no UIA window is available to inspect.
    """
    needle = " ".join((message or "").strip().split())[:60].lower()
    if not needle:
        return False
    try:
        win = _get_whatsapp_window()
    except DesktopUIAError:
        return None
    except Exception:
        return None

    for ctrl in win.descendants():
        ctype = _ctrl_type(ctrl)
        if ctype not in ("ListItem", "Text"):
            continue
        txt = " ".join(_ctrl_text(ctrl).split()).lower()
        if not txt:
            continue
        if needle in txt:
            return True
    return False


def _phone_fallback_send(phone: str, message: str, target_label: str = "") -> str:
    """Open https://wa.me/<E164>?text=... on Android via ADB and tap Send."""
    norm = contacts.normalize_phone(phone)
    digits = _digits(norm)
    if not norm.startswith("+") or len(digits) < 8:
        return f"Cannot use phone fallback without a valid E.164 phone number (got '{phone}')."

    _check_cancelled()
    url = f"https://wa.me/{digits}?text={urllib.parse.quote(message, safe='')}"
    shell_cmd = f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}"
    try:
        mobile_controller.send_shell(shell_cmd)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return f"Phone fallback ADB launch failed for {target_label or norm}: {type(exc).__name__}: {exc}"

    _wait_or_cancel(_PHONE_LAUNCH_WAIT_S)

    _check_cancelled()
    label = target_label or norm
    try:
        tap_res = mobile_controller.tap_by_id("com.whatsapp:id/send")
        if "tapped" in str(tap_res).lower():
            return f"Sent WhatsApp message to {label} via phone fallback (wa.me/{digits})."
        tap_text_res = mobile_controller.tap_by_text("Send")
        if "tapped" in str(tap_text_res).lower():
            return f"Sent WhatsApp message to {label} via phone fallback (wa.me/{digits})."
        return (
            f"Opened WhatsApp chat for {label} (wa.me/{digits}) on phone, "
            f"but could not tap Send button ({tap_res}; {tap_text_res})."
        )
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return f"Opened wa.me/{digits} on phone, but Send tap failed: {type(exc).__name__}: {exc}"


def _send(to: str, message: str) -> str:
    """Send a WhatsApp message via Desktop UIA (with header guard) or 1:1 phone fallback."""
    global _desktop_degraded
    _check_cancelled()
    if not (message or "").strip():
        return "Message body is required."

    target = _resolve_target(to)
    if not target["search_query"]:
        return "Recipient name, phone number, or group chat name is required."

    desktop_err = ""
    active_header: str | None = None
    try:
        active_header = _desktop_search_and_open(target["search_query"])
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        desktop_err = f"{type(exc).__name__}: {exc}"
        _desktop_degraded = True

    if active_header is not None:
        if not _header_matches(active_header, target["expected_names"], target["phone"]):
            return (
                f"Aborted: WhatsApp chat header mismatch "
                f"(expected '{target['target_label']}', got '{active_header}'). "
                f"Zero text typed or sent."
            )
        _desktop_degraded = False
        _check_cancelled()
        _desktop_type_and_send(message)
        verified = _verify_message_sent(message)
        if verified is True:
            return f"Sent WhatsApp message to {target['target_label']} via Desktop (verified)."
        if verified is False:
            return (
                f"Sent WhatsApp message to {target['target_label']} via Desktop, "
                f"but could not verify the message bubble appeared in chat."
            )
        return f"Sent WhatsApp message to {target['target_label']} via Desktop."

    if target["phone"]:
        return _phone_fallback_send(target["phone"], message, target["target_label"])

    return (
        f"WhatsApp Desktop UIA is degraded/unavailable ({desktop_err}), "
        f"and '{target['target_label']}' has no phone number for phone wa.me fallback "
        f"(group chats require WhatsApp Desktop or a 1:1 contact number)."
    )


def _desktop_read_recent() -> str:
    win = _get_whatsapp_window()
    seen: set[str] = set()
    lines: list[str] = []
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) not in ("ListItem", "Text"):
            continue
        txt = " ".join(_ctrl_text(ctrl).split())
        if not txt or txt in seen:
            continue
        seen.add(txt)
        lines.append(txt)
    if not lines:
        raise DesktopUIAError("No visible messages found in WhatsApp Desktop.")
    return "\n".join(lines[-25:])


_NOTIF_CONTENT_KEYS = (
    "android.title",
    "android.conversationtitle",
    "android.text",
    "android.bigtext",
    "android.subtext",
    "android.textlines",
    "android.messages",
    "tickertext=",
)


def _extract_whatsapp_notifications(dump: str) -> str:
    """Extract WhatsApp NotificationRecord message fields (or inline WhatsApp lines) from dumpsys."""
    lines = (dump or "").splitlines()
    extracted: list[str] = []
    record_state = "none"  # "none" | "whatsapp" | "other"
    block_indent = 0
    block_lines: list[str] = []
    block_fallback: list[str] = []

    def _flush_block() -> None:
        nonlocal block_lines, block_fallback
        if block_lines:
            extracted.extend(block_lines)
        elif block_fallback:
            extracted.extend(block_fallback[:6])
        block_lines = []
        block_fallback = []

    for line in lines:
        stripped = line.strip()
        low = stripped.lower()
        indent = len(line) - len(line.lstrip())

        if re.match(r"^NotificationRecord\b", stripped):
            if record_state == "whatsapp":
                _flush_block()
            record_state = "whatsapp" if "whatsapp" in low else "other"
            block_indent = indent
            continue

        if record_state != "none":
            if not stripped:
                continue
            if indent <= block_indent and not stripped.startswith(("extras=", "notification=", ")", "}")):
                if record_state == "whatsapp":
                    _flush_block()
                record_state = "none"
            elif record_state == "whatsapp":
                if any(k in low for k in _NOTIF_CONTENT_KEYS):
                    block_lines.append(stripped)
                elif not stripped.startswith(("uid=", "notification=", "extras=", ")", "{", "}")):
                    block_fallback.append(stripped)
                continue
            else:
                continue

        if "whatsapp" in low:
            extracted.append(stripped)

    if record_state == "whatsapp":
        _flush_block()

    return "\n".join(extracted[-25:])


def _raw_recent_messages() -> str:
    """Fetch recent raw WhatsApp messages from Desktop UIA or Android notifications."""
    try:
        return _desktop_read_recent()
    except cancellation.CancelledError:
        raise
    except Exception as desktop_exc:
        try:
            dump = mobile_controller.read_notifications()
        except cancellation.CancelledError:
            raise
        except Exception as adb_exc:
            raise RuntimeError(
                f"WhatsApp Desktop unavailable ({desktop_exc}); phone notifications unavailable ({adb_exc})."
            ) from adb_exc
        return _extract_whatsapp_notifications(dump)


def _read_recent() -> str:
    """Read recent WhatsApp messages with secret redaction and prompt-injection filtering."""
    _check_cancelled()
    try:
        raw = _raw_recent_messages()
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return guard.redact(f"Could not read WhatsApp messages: {exc}")

    if not raw or not str(raw).strip():
        return "No recent WhatsApp messages found."

    clean, suspicious = guard.filter_untrusted(guard.redact(str(raw)))
    return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + clean


skills.register(
    "whatsapp_send",
    "Send a WhatsApp message to a 1:1 contact, phone number, or group chat (Desktop UIA with header guard + ADB wa.me fallback).",
    {
        "to": {"type": "string", "required": True},
        "message": {"type": "string", "required": True},
    },
    _send,
    risk="high",
)

skills.register(
    "whatsapp_read_recent",
    "Read recent WhatsApp messages (redacted and sanitized against prompt injection).",
    {},
    _read_recent,
    risk="read",
)

skills.register_manifest(
    "whatsapp",
    {
        "triggers": [
            "whatsapp",
            "send message",
            "reply on whatsapp",
            "whatsapp message",
            "read whatsapp",
            "recent whatsapp",
        ],
        "tools": ["whatsapp_send", "whatsapp_read_recent"],
        "risk_defaults": {
            "whatsapp_send": "high",
            "whatsapp_read_recent": "read",
        },
        "verification": "required",
        "fallback_path": "adb",
    },
)
