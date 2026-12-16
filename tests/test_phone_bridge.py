"""Tests for Task 11 (S4): Unified PhoneBridge Protocol & Hardened AdbBridge."""

import shlex
import subprocess
import threading
import time

import pytest

import cancellation
import event_bus
import mobile_controller
import permissions
import tools_schema
from skills import contacts


@pytest.fixture(autouse=True)
def _restore_mobile_bridge():
    """Ensure global mobile_controller bridge state never leaks across tests."""
    orig_bridge = getattr(mobile_controller, "_bridge", None)
    yield
    mobile_controller._bridge = orig_bridge


def test_adb_auto_discovers_usb_and_parses_contacts(monkeypatch):
    bridge = mobile_controller.AdbBridge()
    monkeypatch.setattr(
        bridge,
        "_run_adb",
        lambda *args, timeout=15: (
            "List of devices attached\nR58M12345\tdevice usb:1-1 model:SM_S911B\n"
            if args[0] == "devices"
            else "Row: 0 display_name=Mom, data1=9876543210"
        ),
    )
    serial = bridge.ensure_connected()
    assert serial == "R58M12345"
    synced = bridge.sync_contacts()
    assert synced == [{"name": "Mom", "phone": "9876543210"}]


def test_phone_bridge_protocol_and_global_swap(monkeypatch):
    adb = mobile_controller.AdbBridge()
    assert isinstance(adb, mobile_controller.PhoneBridge)

    calls = []

    class _FakeBridge:
        def get_state(self) -> dict:
            calls.append(("get_state",))
            return {"device": "companion-1", "connected": True, "configured": True, "battery_level": "91"}

        def read_notifications(self) -> str:
            calls.append(("read_notifications",))
            return "notif"

        def read_screen_text(self) -> str:
            calls.append(("read_screen_text",))
            return "screen"

        def tap_by_text(self, text: str) -> str:
            calls.append(("tap_by_text", text))
            return f"Tapped '{text}'"

        def tap_by_id(self, resource_id: str) -> str:
            calls.append(("tap_by_id", resource_id))
            return f"Tapped '{resource_id}'"

        def open_app(self, package_name: str) -> str:
            calls.append(("open_app", package_name))
            return f"Opened {package_name}"

        def open_sms_composer(self, number_or_contact: str, text: str = "") -> str:
            calls.append(("open_sms_composer", number_or_contact, text))
            return f"SMS to {number_or_contact}"

        def open_dialer(self, number_or_contact: str) -> str:
            calls.append(("open_dialer", number_or_contact))
            return f"Dial {number_or_contact}"

        def sync_contacts(self) -> list[dict]:
            calls.append(("sync_contacts",))
            return [{"name": "Asha", "phone": "9876500001"}]

        def wake_and_unlock(self, pin: str | None = None) -> str:
            calls.append(("wake_and_unlock", pin))
            return "Unlocked"

    fake = _FakeBridge()
    assert isinstance(fake, mobile_controller.PhoneBridge)
    mobile_controller.set_bridge(fake)
    assert mobile_controller.get_bridge() is fake

    assert mobile_controller.get_state()["device"] == "companion-1"
    assert mobile_controller.read_notifications() == "notif"
    assert mobile_controller.read_screen_text() == "screen"
    assert mobile_controller.tap_by_text("OK") == "Tapped 'OK'"
    assert mobile_controller.tap_by_id("btn") == "Tapped 'btn'"
    assert mobile_controller.open_app("com.demo") == "Opened com.demo"
    assert mobile_controller.open_sms_composer("Mom", "Hi") == "SMS to Mom"
    assert mobile_controller.open_dialer("Mom") == "Dial Mom"
    assert mobile_controller.sync_contacts() == [{"name": "Asha", "phone": "9876500001"}]
    assert mobile_controller.wake_and_unlock("1234") == "Unlocked"
    assert len(calls) == 10

    with pytest.raises(TypeError):
        mobile_controller.set_bridge(object())


def test_adb_ensure_connected_wifi_fallback_and_errors(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "192.168.1.50:5555")
    bridge = mobile_controller.AdbBridge()
    seen = []

    def fake_adb(*args, timeout=15):
        seen.append(args)
        if args[0] == "devices":
            return "List of devices attached\n* daemon started successfully\n"
        if args[0] == "connect":
            return f"connected to {args[1]}"
        if args[0] == "get-state":
            return "device"
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(bridge, "_run_adb", fake_adb)
    assert bridge.ensure_connected() == "192.168.1.50:5555"
    assert ("devices", "-l") in seen
    assert ("connect", "192.168.1.50:5555") in seen

    # Unauthorized device with blank ADB_HOST fails clearly
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "")
    bridge2 = mobile_controller.AdbBridge()
    monkeypatch.setattr(
        bridge2,
        "_run_adb",
        lambda *args, timeout=15: "List of devices attached\nR58M999\tunauthorized usb:1-2\n",
    )
    with pytest.raises(mobile_controller.ADBError, match="unauthorized"):
        bridge2.ensure_connected()


def test_enable_wifi_tcpip_and_list_devices(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "")
    bridge = mobile_controller.AdbBridge()
    cmds = []

    def fake_adb(*args, timeout=15):
        cmds.append(args)
        if args[0] == "devices":
            return (
                "List of devices attached\n"
                "* daemon not running; starting now at tcp:5037\n"
                "R58M12345\tdevice usb:1-1 product:dm1q model:SM_S911B transport_id:1\n"
                "192.168.1.50:5555\toffline transport_id:2\n"
            )
        if args[0] == "tcpip":
            return "restarting in TCP mode port: 5555"
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(bridge, "_run_adb", fake_adb)
    devices = bridge.list_devices()
    assert len(devices) == 2
    assert devices[0]["serial"] == "R58M12345"
    assert devices[0]["state"] == "device"
    assert devices[0]["transport"] == "usb"
    assert devices[0]["model"] == "SM_S911B"
    assert devices[1]["serial"] == "192.168.1.50:5555"
    assert devices[1]["state"] == "offline"
    assert devices[1]["transport"] == "wifi"

    res = bridge.enable_wifi_tcpip(port=5555)
    assert "5555" in res
    assert ("tcpip", "5555") in cmds


def test_reconnect_watchdog_recovers_and_cancels(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "192.168.1.50:5555")
    bridge = mobile_controller.AdbBridge()
    attempts = {"connect": 0, "start_server": 0}

    def fake_adb(*args, timeout=15):
        if args[0] == "start-server":
            attempts["start_server"] += 1
            return ""
        if args[0] == "devices":
            return "List of devices attached\n"
        if args[0] == "connect":
            attempts["connect"] += 1
            if attempts["connect"] == 1:
                return "unable to connect to 192.168.1.50:5555"
            return "connected to 192.168.1.50:5555"
        if args[0] == "get-state":
            return "device"
        return ""

    monkeypatch.setattr(bridge, "_run_adb", fake_adb)
    t0 = time.perf_counter()
    serial = bridge.reconnect_watchdog(max_wait_s=5.0, retry_delay_s=0.05)
    elapsed = time.perf_counter() - t0
    assert serial == "192.168.1.50:5555"
    assert attempts["start_server"] == 1
    assert attempts["connect"] == 2
    assert elapsed < 10.0

    # Cancellation during backoff aborts immediately (< 250ms)
    tok = cancellation.CancellationToken("adb-watchdog-cancel")
    bridge2 = mobile_controller.AdbBridge()
    monkeypatch.setattr(
        bridge2,
        "_run_adb",
        lambda *args, timeout=15: "" if args[0] == "start-server" else "List of devices attached\n",
    )

    def cancel_soon():
        time.sleep(0.05)
        tok.cancel("user_stop")

    threading.Thread(target=cancel_soon, daemon=True).start()
    t1 = time.perf_counter()
    with cancellation.bind_token(tok):
        with pytest.raises(cancellation.CancelledError):
            bridge2.reconnect_watchdog(max_wait_s=8.0, retry_delay_s=2.0)
    assert (time.perf_counter() - t1) < 0.5


def test_dialer_and_sms_composer_resolve_contacts_and_escape(monkeypatch):
    contacts._add_or_update(name="Mom", aliases="Amma", phone="9876543210")

    bridge = mobile_controller.AdbBridge()
    ran_cmds = []

    def fake_adb(*args, timeout=15):
        ran_cmds.append(args)
        return "Starting: Intent"

    monkeypatch.setattr(bridge, "_run_adb", fake_adb)

    dial_res = bridge.open_dialer("Mom")
    assert "+919876543210" in dial_res
    assert len(ran_cmds) == 1
    assert ran_cmds[0][0] == "shell"
    assert "android.intent.action.DIAL" in ran_cmds[0][1]
    assert "ACTION_CALL" not in ran_cmds[0][1]
    assert "tel:+919876543210" in ran_cmds[0][1]

    ran_cmds.clear()
    payload = "Hi Mom; rm -rf / & $(whoami) 'quoted'"
    sms_res = bridge.open_sms_composer("Mom", payload)
    assert "+919876543210" in sms_res
    assert len(ran_cmds) == 1
    shell_cmd = ran_cmds[0][1]
    assert "android.intent.action.SENDTO" in shell_cmd
    assert "smsto:+919876543210" in shell_cmd
    assert f"--es sms_body {shlex.quote(payload)}" in shell_cmd
    # Confirm no tap/auto-send happened
    assert all("tap" not in str(c) for c in ran_cmds)

    # Unknown contact must not run ADB
    ran_cmds.clear()
    missing = bridge.open_dialer("NoSuchPersonXYZ123")
    assert "could not" in missing.lower() or "no phone" in missing.lower()
    assert ran_cmds == []

    # Cancelled token aborts before ADB shell
    tok = cancellation.CancellationToken("dial-cancel")
    tok.cancel("user_stop")
    with cancellation.bind_token(tok):
        with pytest.raises(cancellation.CancelledError):
            bridge.open_sms_composer("9876543210", "hello")
    assert ran_cmds == []


def test_sync_contacts_parses_commas_and_wires_contacts_skill(monkeypatch):
    bridge = mobile_controller.AdbBridge()
    sample = (
        "Row: 0 display_name=Sharma, Rahul, data1=+91 98765 43210\n"
        "Row: 1 display_name=NULL, data1=9999999999\n"
        "Row: 2 display_name=NoNumber, data1=NULL\n"
        "Row: 3 display_name=Neha, data1=9123456789\n"
    )
    monkeypatch.setattr(bridge, "_run_adb", lambda *args, timeout=15: sample)
    mobile_controller.set_bridge(bridge)

    parsed = mobile_controller.sync_contacts()
    assert parsed == [
        {"name": "Sharma, Rahul", "phone": "+91 98765 43210"},
        {"name": "Neha", "phone": "9123456789"},
    ]

    out = contacts._sync_phone()
    assert "2" in out
    assert contacts.lookup_struct("Neha")[0]["phone"] == "+919123456789"
    assert contacts.lookup_struct("Sharma")[0]["phone"] == "+919876543210"


def test_event_bus_usb_phone_when_adb_host_blank_and_watchdog_on_drop(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "")
    bridge = mobile_controller.AdbBridge()
    mobile_controller.set_bridge(bridge)

    monkeypatch.setattr(
        bridge,
        "_run_adb",
        lambda *args, timeout=15: (
            "List of devices attached\nR58M12345\tdevice usb:1-1 model:SM_S911B\n"
            if args[0] == "devices"
            else "Current Battery Service state:\n  level: 82\n  scale: 100\n"
        ),
    )

    st = event_bus.mobile_state()
    assert st == {"adb_connected": True, "phone_battery": 82}

    # Test disconnect triggers reconnect_watchdog in EventBus.tick
    with event_bus._state_lock:
        event_bus.STATE["adb_connected"] = True
        event_bus.STATE["phone_battery"] = 82

    watchdog_calls = []
    monkeypatch.setattr(
        bridge,
        "reconnect_watchdog",
        lambda: watchdog_calls.append("called") or "R58M12345",
    )
    state_calls = {"n": 0}

    def fake_mobile_state():
        state_calls["n"] += 1
        if state_calls["n"] == 1:
            return {"adb_connected": False, "phone_battery": None}
        return {"adb_connected": True, "phone_battery": 81}

    monkeypatch.setattr(event_bus, "mobile_state", fake_mobile_state)
    monkeypatch.setattr(event_bus, "_watch_cpu", lambda: None)
    monkeypatch.setattr(event_bus, "_watch_downloads", lambda: None)
    monkeypatch.setattr(event_bus, "_watch_dsa", lambda: None)

    bus = event_bus.EventBus()
    bus.tick()
    assert watchdog_calls == ["called"]
    assert event_bus.get_state()["adb_connected"] is True


def test_mobile_tools_registered_risk_and_routing(monkeypatch):
    tools_schema.load_all_skills()
    assert permissions.risk_of("mobile_dial") == "high"
    assert permissions.risk_of("mobile_open_sms") == "high"
    assert permissions.risk_of("mobile_list_devices") == "read"

    for name in ("mobile_dial", "mobile_open_sms", "mobile_list_devices"):
        assert name in tools_schema._REGISTRY
        assert any(t["name"] == name for t in tools_schema.TOOLS)

    dial_sel = tools_schema.select_tools_for_command("dial Mom on my phone")
    assert len(dial_sel) <= 12
    assert "mobile_dial" in {t["function"]["name"] for t in dial_sel}

    sms_sel = tools_schema.select_tools_for_command("open sms message to Rahul on phone")
    assert len(sms_sel) <= 12
    assert "mobile_open_sms" in {t["function"]["name"] for t in sms_sel}

    dev_sel = tools_schema.select_tools_for_command("list adb devices connected to phone")
    assert len(dev_sel) <= 12
    assert "mobile_list_devices" in {t["function"]["name"] for t in dev_sel}

    # Verify high-risk gating on mobile_dial + approved execution on mobile_dial/open_sms/list_devices
    monkeypatch.setattr(permissions, "request_approval", lambda *a, **kw: (False, "Denied"))
    denied = tools_schema.execute_tool("mobile_dial", {"number_or_contact": "9876543210"}, channel="api")
    assert "Permission denied" in denied

    bridge = mobile_controller.AdbBridge()
    ran = []
    monkeypatch.setattr(
        bridge,
        "_run_adb",
        lambda *args, timeout=15: (
            "List of devices attached\nR58M12345\tdevice usb:1-1\n"
            if args[0] == "devices"
            else ran.append(args) or "Starting: Intent"
        ),
    )
    mobile_controller.set_bridge(bridge)

    listed = tools_schema.execute_tool("mobile_list_devices", {}, channel="api")
    assert "R58M12345" in listed

    monkeypatch.setattr(permissions, "request_approval", lambda *a, **kw: (True, "Approved"))
    dial_ok = tools_schema.execute_tool("mobile_dial", {"number_or_contact": "9876543210"}, channel="api")
    assert "+919876543210" in dial_ok
    sms_ok = tools_schema.execute_tool(
        "mobile_open_sms",
        {"number_or_contact": "9811122334", "text": "On my way"},
        channel="api",
    )
    assert "+919811122334" in sms_ok
    assert len(ran) == 2


def test_adb_subprocess_command_construction_and_watchdog_timeout(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "")
    bridge = mobile_controller.AdbBridge()
    cmds = []

    def fake_run(cmd, **kwargs):
        cmds.append(cmd)
        if "devices" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="List of devices attached\nR58M12345\tdevice usb:1-1\n", stderr=""
            )
        if "tcpip" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="restarting in TCP mode port: 5555", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mobile_controller.subprocess, "run", fake_run)
    assert bridge.ensure_connected() == "R58M12345"
    assert cmds[0] == ["adb", "devices", "-l"]  # global command omits -s
    res = bridge.enable_wifi_tcpip(5555)
    assert "5555" in res
    assert cmds[-1] == ["adb", "-s", "R58M12345", "tcpip", "5555"]  # scoped command includes -s

    # Reconnect watchdog timeout raises ADBError within < 10s
    bridge2 = mobile_controller.AdbBridge(host="192.168.1.99:5555")
    monkeypatch.setattr(
        bridge2,
        "_run_adb",
        lambda *args, timeout=15: "unable to connect" if args[0] == "connect" else "",
    )
    t0 = time.perf_counter()
    with pytest.raises(mobile_controller.ADBError, match="timed out"):
        bridge2.reconnect_watchdog(max_wait_s=0.15, retry_delay_s=0.05)
    assert (time.perf_counter() - t0) < 1.0


def test_event_bus_disconnect_notifies_when_watchdog_fails(monkeypatch):
    bridge = mobile_controller.AdbBridge()
    mobile_controller.set_bridge(bridge)
    monkeypatch.setattr(
        bridge,
        "reconnect_watchdog",
        lambda: (_ for _ in ()).throw(mobile_controller.ADBError("unreachable")),
    )
    with event_bus._state_lock:
        event_bus.STATE["adb_connected"] = True
        event_bus.STATE["phone_battery"] = 50

    notified = []
    monkeypatch.setattr(event_bus, "mobile_state", lambda: {"adb_connected": False, "phone_battery": None})
    monkeypatch.setattr(event_bus, "_watch_cpu", lambda: None)
    monkeypatch.setattr(event_bus, "_watch_downloads", lambda: None)
    monkeypatch.setattr(event_bus, "_watch_dsa", lambda: None)
    monkeypatch.setattr(
        tools_schema,
        "execute_tool",
        lambda name, args, **kw: notified.append((name, args)) or "{}",
    )

    event_bus.EventBus().tick()
    assert len(notified) == 1
    assert notified[0][0] == "desktop_notify"
    assert "disconnected" in notified[0][1]["message"].lower()


def test_stale_adb_host_falls_back_to_usb_in_tcpip_and_event_bus(monkeypatch):
    monkeypatch.setattr(mobile_controller, "ADB_HOST", "192.168.1.50:5555")
    bridge = mobile_controller.AdbBridge()
    cmds = []

    def fake_run(cmd, **kwargs):
        cmds.append(cmd)
        if "devices" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="List of devices attached\nR58M12345\tdevice usb:1-1 model:SM_S911B\n", stderr=""
            )
        if "tcpip" in cmd:
            if "192.168.1.50:5555" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="error: device '192.168.1.50:5555' not found")
            return subprocess.CompletedProcess(cmd, 0, stdout="restarting in TCP mode port: 5555", stderr="")
        if "dumpsys" in cmd:
            if "192.168.1.50:5555" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="error: device offline")
            return subprocess.CompletedProcess(cmd, 0, stdout="  level: 74\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mobile_controller.subprocess, "run", fake_run)
    res = bridge.enable_wifi_tcpip(5555)
    assert "R58M12345" in res
    assert ["adb", "-s", "R58M12345", "tcpip", "5555"] in cmds

    # Fresh bridge with stale ADB_HOST must also fall back to attached USB in event_bus.mobile_state()
    bridge2 = mobile_controller.AdbBridge()
    mobile_controller.set_bridge(bridge2)
    st = event_bus.mobile_state()
    assert st == {"adb_connected": True, "phone_battery": 74}


def test_adb_bridge_serial_lock_protects_concurrent_access(monkeypatch):
    bridge = mobile_controller.AdbBridge()
    assert isinstance(bridge._lock, type(threading.RLock()))

    def fake_adb(*args, timeout=15):
        if args[0] == "devices":
            return "List of devices attached\nR58M12345\tdevice usb:1-1\n"
        if args[0] == "start-server":
            return ""
        if args[0] == "shell" and "battery" in args:
            return "  level: 88\n"
        return ""

    monkeypatch.setattr(bridge, "_run_adb", fake_adb)
    errors = []

    def worker(idx: int):
        try:
            for _ in range(25):
                if idx % 3 == 0:
                    assert bridge.ensure_connected() == "R58M12345"
                elif idx % 3 == 1:
                    st = bridge.get_state(probe_usb=True)
                    assert st["connected"] is True
                else:
                    assert bridge.reconnect_watchdog(max_wait_s=2.0, retry_delay_s=0.05) == "R58M12345"
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, f"Concurrency errors: {errors}"
