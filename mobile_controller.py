"""Mobile control bridge: PhoneBridge protocol + hardened AdbBridge (USB/Wi-Fi)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from typing import Protocol, runtime_checkable

import cancellation

ADB_HOST = os.getenv("ADB_HOST", "").strip()  # phone's Wi-Fi adb address (empty = unconfigured/default USB)

_GLOBAL_ADB_CMDS = frozenset({
    "devices",
    "connect",
    "disconnect",
    "start-server",
    "kill-server",
    "version",
})
_CONTACT_ROW_RE = re.compile(r"^Row:\s*\d+\s+display_name=(.*?),\s*data1=(.*)$")
_CONTACT_ROW_REV_RE = re.compile(r"^Row:\s*\d+\s+data1=(.*?),\s*display_name=(.*)$")


class ADBError(RuntimeError):
    pass


@runtime_checkable
class PhoneBridge(Protocol):
    """Unified interface for controlling an Android phone (ADB or Companion WS)."""

    def get_state(self) -> dict: ...
    def read_notifications(self) -> str: ...
    def read_screen_text(self) -> str: ...
    def tap_by_text(self, text: str) -> str: ...
    def tap_by_id(self, resource_id: str) -> str: ...
    def open_app(self, package_name: str) -> str: ...
    def open_sms_composer(self, number_or_contact: str, text: str = "") -> str: ...
    def open_dialer(self, number_or_contact: str) -> str: ...
    def sync_contacts(self) -> list[dict]: ...
    def wake_and_unlock(self, pin: str | None = None) -> str: ...


def _nodes(xml_path: str):
    import xml.etree.ElementTree as ET
    tree = ET.parse(xml_path)
    for node in tree.iter("node"):
        yield node.attrib


def _bounds_center(attrs: dict) -> tuple[int, int]:
    b = attrs["bounds"]  # e.g. "[24,118][516,182]"
    (l, t), (r, btm) = [tuple(map(int, p.split(","))) for p in b.strip("[]").split("][")]
    return (l + r) // 2, (t + btm) // 2


def _parse_devices_output(raw: str) -> list[dict]:
    """Parse `adb devices -l` output into structured device descriptors."""
    devices: list[dict] = []
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s or s.startswith("*") or s.lower().startswith("list of devices"):
            continue
        parts = s.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {}
        has_usb_tag = False
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
                if k == "usb":
                    has_usb_tag = True
        transport = "usb" if (has_usb_tag or ":" not in serial) else "wifi"
        devices.append({
            "serial": serial,
            "state": state,
            "transport": transport,
            "model": meta.get("model", ""),
            "product": meta.get("product", ""),
            "device": meta.get("device", ""),
            "raw": s,
        })
    return devices


def _parse_contacts_query(raw: str) -> list[dict]:
    """Parse `adb shell content query ... display_name:data1` rows."""
    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m = _CONTACT_ROW_RE.match(s)
        if m:
            name, phone = m.group(1).strip(), m.group(2).strip()
        else:
            m2 = _CONTACT_ROW_REV_RE.match(s)
            if not m2:
                continue
            phone, name = m2.group(1).strip(), m2.group(2).strip()
        phone = re.split(r",\s*[a-zA-Z_][a-zA-Z0-9_]*=", phone, maxsplit=1)[0].strip()
        if not name or name.upper() == "NULL" or not phone or phone.upper() == "NULL":
            continue
        key = (name, phone)
        if key not in seen:
            seen.add(key)
            items.append({"name": name, "phone": phone})
    return items


def _resolve_phone_target(number_or_contact: str) -> tuple[str | None, str, str]:
    """Resolve a contact name/alias or raw number into (E.164, label, error)."""
    raw = (number_or_contact or "").strip()
    if not raw:
        return None, "", "Phone number or contact name is required."

    from skills import contacts

    hits = contacts._lookup_struct(raw)
    if hits:
        q_low = raw.lower()
        best = hits[0]
        for h in hits:
            aliases = [a.strip().lower() for a in str(h.get("aliases") or "").split(",") if a.strip()]
            if q_low in (str(h.get("name") or "").strip().lower(), *aliases):
                best = h
                break
        label = str(best.get("name") or raw).strip()
        raw_phone = str(best.get("phone") or "").strip() or str(best.get("whatsapp_id") or "").strip()
        e164 = contacts.normalize_phone(raw_phone, "+91") if raw_phone else ""
        if e164.startswith("+") and len(re.sub(r"\D", "", e164)) >= 8:
            return e164, label, ""
        return None, label, f"Contact '{label}' has no saved valid phone number."

    if re.fullmatch(r"[\+\d\s\-\(\)]{7,20}", raw):
        e164 = contacts.normalize_phone(raw, "+91")
        if e164.startswith("+") and len(re.sub(r"\D", "", e164)) >= 8:
            return e164, e164, ""
    return None, raw, f"Could not resolve '{raw}' to a valid phone number."


class AdbBridge:
    """Hardened ADB PhoneBridge with USB/Wi-Fi auto-discovery and reconnect watchdog."""

    def __init__(self, host: str | None = None):
        self.host = host
        self._lock = threading.RLock()
        self._serial: str | None = None

    def _configured_host(self) -> str:
        if self.host is not None:
            return self.host.strip()
        return (ADB_HOST or "").strip()

    def _active_target(self) -> str:
        with self._lock:
            if self._serial:
                return self._serial
        return self._configured_host()

    def _run_adb(self, *args, timeout: int = 15) -> str:
        target = self._active_target()
        use_target = bool(target) and bool(args) and args[0] not in _GLOBAL_ADB_CMDS
        cmd = ["adb", *(["-s", target] if use_target else []), *args]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise ADBError("adb executable not found on PATH. Install Android platform-tools.")
        except subprocess.TimeoutExpired:
            raise ADBError(f"adb timed out: {' '.join(str(a) for a in args)}")
        if p.returncode != 0:
            err = (p.stderr or "").strip() or (p.stdout or "").strip()
            raise ADBError(f"adb failed ({p.returncode}): {err}")
        if args and args[0] == "connect":
            return "\n".join(part.strip() for part in (p.stdout, p.stderr) if part and part.strip())
        return (p.stdout or "").strip()

    def list_devices(self, timeout: int = 10) -> list[dict]:
        """Run `adb devices -l` and return parsed device records."""
        raw = self._run_adb("devices", "-l", timeout=timeout)
        return _parse_devices_output(raw)

    def _discover_ready_device(self, usb_only: bool = False,
                               exclude_serial: str | None = None,
                               timeout: int = 5) -> str | None:
        devices = self.list_devices(timeout=timeout)
        ready = [
            d for d in devices
            if d["state"] == "device" and d["serial"] != exclude_serial
        ]
        if usb_only:
            ready = [d for d in ready if d["transport"] == "usb"]
        if not ready:
            return None
        host = self._configured_host()
        chosen = None
        if host and not usb_only:
            chosen = next((d for d in ready if d["serial"] == host), None)
        if chosen is None:
            chosen = next((d for d in ready if d["transport"] == "usb"), ready[0])
        return chosen["serial"]

    def ensure_connected(self, timeout: int = 10) -> str:
        """Auto-discover any ready USB/Wi-Fi ADB device, else fall back to `adb connect <ADB_HOST>`."""
        devices = self.list_devices(timeout=timeout)
        ready = [d for d in devices if d["state"] == "device"]
        host = self._configured_host()
        if ready:
            chosen = None
            if host:
                chosen = next((d for d in ready if d["serial"] == host), None)
            if chosen is None:
                chosen = next((d for d in ready if d["transport"] == "usb"), ready[0])
            with self._lock:
                self._serial = chosen["serial"]
            return chosen["serial"]

        if not host:
            with self._lock:
                self._serial = None
            if devices:
                summary = ", ".join(f"{d['serial']} ({d['state']})" for d in devices)
                raise ADBError(f"Android device attached but not ready: {summary}")
            raise ADBError("No Android device attached via USB and ADB_HOST is not configured.")

        out = self._run_adb("connect", host, timeout=timeout)
        low = out.lower()
        if "connected" not in low or any(w in low for w in ("unable", "failed", "cannot", "disconnected")):
            raise ADBError(f"Could not connect to {host}: {out}")
        with self._lock:
            self._serial = host
        try:
            self._run_adb("get-state", timeout=timeout)
        except ADBError:
            with self._lock:
                if self._serial == host:
                    self._serial = None
            raise
        return host

    def enable_wifi_tcpip(self, port: int = 5555) -> str:
        """Enable wireless ADB TCP/IP mode on the attached device (`adb tcpip <port>`)."""
        p = int(port)
        if not (1 <= p <= 65535):
            raise ValueError(f"Invalid TCP/IP port: {port}")
        usb_serial = self._discover_ready_device(usb_only=True, timeout=10)
        if usb_serial:
            with self._lock:
                self._serial = usb_serial
            serial = usb_serial
        else:
            serial = self.ensure_connected(timeout=10)
        out = self._run_adb("tcpip", str(p), timeout=10)
        suffix = f": {out}" if out else ""
        return f"Enabled ADB Wi-Fi TCP/IP on port {p} ({serial}){suffix}"

    def reconnect_watchdog(self, max_wait_s: float = 9.0, retry_delay_s: float = 0.5) -> str:
        """Run `adb start-server` + reconnect/rediscovery within a strict < 10s deadline."""
        budget = min(max(float(max_wait_s), 0.1), 9.5)
        deadline = time.monotonic() + budget

        def _check_cancel():
            tok = cancellation.current_token()
            if tok is not None:
                tok.throw_if_cancelled()
            return tok

        _check_cancel()
        last_err: Exception = ADBError("No Android device found during reconnect.")
        try:
            rem = max(1, int(min(4.0, max(1.0, deadline - time.monotonic()))))
            self._run_adb("start-server", timeout=rem)
        except ADBError as e:
            last_err = e

        delay = max(0.05, float(retry_delay_s))
        while time.monotonic() < deadline:
            tok = _check_cancel()
            with self._lock:
                self._serial = None
            rem_timeout = max(1, int(min(5.0, max(1.0, deadline - time.monotonic()))))
            try:
                return self.ensure_connected(timeout=rem_timeout)
            except ADBError as e:
                last_err = e
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_for = min(delay, remaining)
            if tok is not None:
                if tok.wait(sleep_for):
                    tok.throw_if_cancelled()
            else:
                time.sleep(sleep_for)
            delay = min(delay * 1.5, 2.0)

        raise ADBError(f"ADB reconnect watchdog timed out: {last_err}")

    def wake_and_unlock(self, pin: str | None = None) -> str:
        """Wake the screen, swipe up to dismiss keyguard, optionally type a PIN."""
        def _pause(sec: float):
            tok = cancellation.current_token()
            if tok is not None:
                if tok.wait(sec):
                    tok.throw_if_cancelled()
                tok.throw_if_cancelled()
            else:
                time.sleep(sec)

        self._run_adb("shell", "input", "keyevent", "26")
        _pause(1.0)
        self._run_adb("shell", "input", "swipe", "540", "1800", "540", "400", "300")
        _pause(1.0)
        if pin:
            self._run_adb("shell", "input", "text", pin)
            self._run_adb("shell", "input", "keyevent", "66")
        return "Phone woken and unlocked."

    def open_app(self, package_name: str) -> str:
        self._run_adb(
            "shell", "monkey", "-p", package_name, "-c",
            "android.intent.category.LAUNCHER", "1", timeout=20,
        )
        return f"Launched {package_name}."

    def tap_screen(self, x: int, y: int) -> str:
        self._run_adb("shell", "input", "tap", str(x), str(y))
        return f"Tapped ({x}, {y})."

    def type_text(self, text: str) -> str:
        self._run_adb("shell", "input", "text", text.replace(" ", "%s"))
        return f"Typed text ({len(text)} chars)."

    def press_key(self, keycode: str) -> str:
        self._run_adb("shell", "input", "keyevent", keycode)
        return f"Sent keyevent {keycode}."

    def take_screenshot(self) -> str:
        """Capture phone screen and save to a local PNG. Returns the file path."""
        target = self._active_target()
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            with open(path, "wb") as f:
                p = subprocess.run(
                    ["adb", *(["-s", target] if target else []), "exec-out", "screencap", "-p"],
                    stdout=f, stderr=subprocess.PIPE, timeout=20,
                )
        except FileNotFoundError:
            raise ADBError("adb executable not found on PATH. Install Android platform-tools.")
        except subprocess.TimeoutExpired:
            raise ADBError("adb timed out: exec-out screencap -p")
        if p.returncode != 0:
            raise ADBError(f"screencap failed: {(p.stderr or b'').decode(errors='ignore')}")
        return path

    def ui_dump(self) -> str:
        """Dump the Android UI hierarchy XML to a local file; returns the path."""
        target = self._active_target()
        fd, local = tempfile.mkstemp(suffix=".xml")
        os.close(fd)
        self._run_adb("shell", "uiautomator", "dump", "/sdcard/window_dump.xml", timeout=20)
        try:
            p = subprocess.run(
                ["adb", *(["-s", target] if target else []), "pull", "/sdcard/window_dump.xml", local],
                capture_output=True, text=True, timeout=20,
            )
        except FileNotFoundError:
            raise ADBError("adb executable not found on PATH. Install Android platform-tools.")
        except subprocess.TimeoutExpired:
            raise ADBError("adb timed out: pull /sdcard/window_dump.xml")
        finally:
            try:
                self._run_adb("shell", "rm", "/sdcard/window_dump.xml", timeout=10)
            except ADBError:
                pass
        if p.returncode != 0:
            raise ADBError(f"ui dump pull failed: {(p.stderr or '').strip()}")
        return local

    def _read_ui_nodes(self) -> list[dict]:
        path = self.ui_dump()
        try:
            return list(_nodes(path))
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def tap_by_text(self, text: str) -> str:
        """Find a tappable node whose text/content-desc contains `text` and tap its center."""
        for a in self._read_ui_nodes():
            haystack = (a.get("text") or "").lower() + " " + (a.get("content-desc") or "").lower()
            if text.lower() in haystack:
                x, y = _bounds_center(a)
                self.tap_screen(x, y)
                return f"Tapped '{text}' at ({x}, {y})."
        return f"No element matching '{text}' on screen."

    def tap_by_id(self, resource_id: str) -> str:
        for a in self._read_ui_nodes():
            if a.get("resource-id", "").endswith(resource_id):
                x, y = _bounds_center(a)
                self.tap_screen(x, y)
                return f"Tapped resource-id '{resource_id}' at ({x}, {y})."
        return f"No element with resource-id '{resource_id}' on screen."

    def read_screen_text(self) -> str:
        """All visible text on the phone screen, from the UI tree (no OCR needed)."""
        texts = [a["text"] for a in self._read_ui_nodes() if a.get("text", "").strip()]
        raw = "\n".join(texts[:60]) or "(no text on screen)"
        import guard
        clean, suspicious = guard.filter_untrusted(guard.redact(raw))
        return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + clean

    def read_notifications(self) -> str:
        raw = self._run_adb("shell", "dumpsys", "notification", "--noredact", timeout=20)[:4000]
        import guard
        clean, suspicious = guard.filter_untrusted(guard.redact(raw))
        return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + clean

    def open_dialer(self, number_or_contact: str) -> str:
        """Open Android Dialer pre-filled with tel:<E164> (never ACTION_CALL)."""
        e164, label, err = _resolve_phone_target(number_or_contact)
        if not e164:
            return err
        tok = cancellation.current_token()
        if tok is not None:
            tok.throw_if_cancelled()
        shell_cmd = f"am start -a android.intent.action.DIAL -d {shlex.quote(f'tel:{e164}')}"
        self._run_adb("shell", shell_cmd, timeout=15)
        return f"Opened phone dialer for {label} ({e164}). Tap Call on the phone to dial."

    def open_sms_composer(self, number_or_contact: str, text: str = "") -> str:
        """Open Android SMS composer pre-filled with smsto:<E164> and sms_body (never auto-sends)."""
        e164, label, err = _resolve_phone_target(number_or_contact)
        if not e164:
            return err
        tok = cancellation.current_token()
        if tok is not None:
            tok.throw_if_cancelled()
        shell_cmd = f"am start -a android.intent.action.SENDTO -d {shlex.quote(f'smsto:{e164}')}"
        body = "" if text is None else str(text)
        if body:
            shell_cmd += f" --es sms_body {shlex.quote(body)}"
        self._run_adb("shell", shell_cmd, timeout=15)
        detail = f" with pre-filled message ({len(body)} chars)" if body else ""
        return f"Opened SMS composer for {label} ({e164}){detail}. Tap Send on the phone to send."

    def sync_contacts(self) -> list[dict]:
        """Query Android ContactsProvider over ADB into [{"name": ..., "phone": ...}]."""
        raw = self._run_adb(
            "shell",
            "content",
            "query",
            "--uri",
            "content://com.android.contacts/data/phones",
            "--projection",
            "display_name:data1",
            timeout=20,
        )
        return _parse_contacts_query(raw)

    def send_shell(self, shell_cmd: str) -> str:
        return self._run_adb("shell", shell_cmd, timeout=30)

    def get_state(self, probe_usb: bool = False) -> dict:
        target = self._active_target()
        if not target and probe_usb:
            try:
                discovered = self._discover_ready_device(timeout=5)
                if discovered:
                    with self._lock:
                        self._serial = discovered
                    target = discovered
            except ADBError:
                pass
        if not target:
            return {"device": None, "connected": False, "configured": False}

        def _read_battery(dev: str) -> dict:
            battery = self._run_adb("shell", "dumpsys", "battery", timeout=10)
            level = next((l.split(":")[1].strip() for l in battery.splitlines() if "level" in l), "?")
            return {
                "device": dev,
                "connected": True,
                "configured": True,
                "battery_level": level,
            }

        try:
            return _read_battery(target)
        except ADBError as e:
            with self._lock:
                if self._serial == target:
                    self._serial = None
            if probe_usb:
                alt = None
                try:
                    alt = self._discover_ready_device(exclude_serial=target, timeout=5)
                    if alt:
                        with self._lock:
                            self._serial = alt
                        return _read_battery(alt)
                except ADBError:
                    with self._lock:
                        if alt and self._serial == alt:
                            self._serial = None
            return {
                "device": target,
                "connected": False,
                "configured": True,
                "error": str(e),
            }


_bridge_lock = threading.Lock()
_bridge: PhoneBridge | None = None


def get_bridge() -> PhoneBridge:
    """Return the active PhoneBridge instance (defaults to a singleton AdbBridge)."""
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            _bridge = AdbBridge()
        return _bridge


def set_bridge(bridge: PhoneBridge) -> PhoneBridge:
    """Install a PhoneBridge implementation as the active bridge."""
    global _bridge
    if not isinstance(bridge, PhoneBridge):
        raise TypeError(f"Expected PhoneBridge implementation, got {type(bridge).__name__}")
    with _bridge_lock:
        _bridge = bridge
        return _bridge


def _adb(*args, timeout=15):
    b = get_bridge()
    if hasattr(b, "_run_adb"):
        return b._run_adb(*args, timeout=timeout)
    raise ADBError("Active PhoneBridge does not support raw ADB commands.")


def ensure_connected() -> str:
    b = get_bridge()
    if hasattr(b, "ensure_connected"):
        return b.ensure_connected()
    st = b.get_state()
    if st.get("connected") and st.get("device"):
        return str(st["device"])
    raise ADBError("Phone bridge is not connected.")


def list_devices() -> list[dict]:
    b = get_bridge()
    if hasattr(b, "list_devices"):
        return b.list_devices()
    st = b.get_state()
    if st.get("device"):
        return [{"serial": st["device"], "state": "device" if st.get("connected") else "offline"}]
    return []


def enable_wifi_tcpip(port: int = 5555) -> str:
    b = get_bridge()
    if hasattr(b, "enable_wifi_tcpip"):
        return b.enable_wifi_tcpip(port=port)
    raise ADBError("Active PhoneBridge does not support ADB TCP/IP setup.")


def reconnect_watchdog(max_wait_s: float = 9.0, retry_delay_s: float = 0.5) -> str:
    b = get_bridge()
    if hasattr(b, "reconnect_watchdog"):
        return b.reconnect_watchdog(max_wait_s=max_wait_s, retry_delay_s=retry_delay_s)
    return ensure_connected()


def wake_and_unlock(pin: str = None):
    return get_bridge().wake_and_unlock(pin=pin)


def open_app(package_name: str):
    return get_bridge().open_app(package_name)


def tap_screen(x: int, y: int):
    b = get_bridge()
    if hasattr(b, "tap_screen"):
        return b.tap_screen(x, y)
    raise ADBError("Active PhoneBridge does not support coordinate taps.")


def type_text(text: str):
    b = get_bridge()
    if hasattr(b, "type_text"):
        return b.type_text(text)
    raise ADBError("Active PhoneBridge does not support raw text typing.")


def press_key(keycode: str):
    b = get_bridge()
    if hasattr(b, "press_key"):
        return b.press_key(keycode)
    raise ADBError("Active PhoneBridge does not support raw keyevents.")


def take_screenshot() -> str:
    b = get_bridge()
    if hasattr(b, "take_screenshot"):
        return b.take_screenshot()
    raise ADBError("Active PhoneBridge does not support screenshots.")


def ui_dump() -> str:
    b = get_bridge()
    if hasattr(b, "ui_dump"):
        return b.ui_dump()
    raise ADBError("Active PhoneBridge does not support UI hierarchy XML dumps.")


def tap_by_text(text: str) -> str:
    return get_bridge().tap_by_text(text)


def tap_by_id(resource_id: str) -> str:
    return get_bridge().tap_by_id(resource_id)


def read_screen_text() -> str:
    return get_bridge().read_screen_text()


def read_notifications() -> str:
    return get_bridge().read_notifications()


def open_dialer(number_or_contact: str) -> str:
    return get_bridge().open_dialer(number_or_contact)


def open_sms_composer(number_or_contact: str, text: str = "") -> str:
    return get_bridge().open_sms_composer(number_or_contact, text=text)


def sync_contacts() -> list[dict]:
    return get_bridge().sync_contacts()


def send_shell(shell_cmd: str) -> str:
    b = get_bridge()
    if hasattr(b, "send_shell"):
        return b.send_shell(shell_cmd)
    raise ADBError("Active PhoneBridge does not support raw shell commands.")


def get_state() -> dict:
    return get_bridge().get_state()
