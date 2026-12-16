"""Tests for approval state machine, atomic execution claims, 24h idempotency,
voice 45s TTL expiry, spoken confirmation summaries, and SQLite read locking."""

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta

import pytest

import agent_brain
import cancellation
import config
import memory
import modes
import permissions
import tools_schema


def test_double_approve_executes_once_with_idempotency(monkeypatch):
    calls = []
    monkeypatch.setitem(
        tools_schema._REGISTRY,
        "dummy_high",
        lambda to, body: calls.append((to, body)) or "sent",
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_high", "high")

    aid = memory.add_approval(
        "dummy_high",
        {"to": "Mom", "body": "Hi"},
        "high",
        "voice",
        idempotency_key="wa:Mom:abc123",
        ttl_seconds=45,
    )
    assert memory.resolve_approval(aid, "approved") is True
    assert memory.claim_approval_execution(aid) is True
    assert memory.claim_approval_execution(aid) is False  # double-claim blocked
    assert memory.was_executed_recently("wa:Mom:abc123", hours=24) is True
    assert memory.was_executed_recently("", hours=24) is False


def test_concurrent_double_approve_claims_atomically():
    aid = memory.add_approval(
        "dummy_concurrent",
        {"to": "Mom", "body": "Ping"},
        "high",
        "voice",
        idempotency_key="concurrent:Mom:1",
        ttl_seconds=45,
    )
    assert memory.resolve_approval(aid, "approved") is True

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results = []
    res_lock = threading.Lock()

    def claimer():
        barrier.wait()
        ok = memory.claim_approval_execution(aid)
        with res_lock:
            results.append(ok)

    threads = [threading.Thread(target=claimer) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(results) == n_threads
    assert sum(1 for ok in results if ok) == 1
    assert memory.claim_approval_execution(aid) is False


def test_claim_requires_approved_status():
    aid_pending = memory.add_approval("dummy_high", {"x": 1}, "high", "api")
    assert memory.claim_approval_execution(aid_pending) is False

    aid_denied = memory.add_approval("dummy_high", {"x": 2}, "high", "api")
    assert memory.resolve_approval(aid_denied, "denied") is True
    assert memory.claim_approval_execution(aid_denied) is False

    assert memory.claim_approval_execution(99999999) is False


def test_make_idempotency_key_canonical_and_distinct():
    k1 = permissions.make_idempotency_key("whatsapp_send", {"to": "Mom", "body": "Hi"})
    k2 = permissions.make_idempotency_key("whatsapp_send", {"body": "Hi", "to": "Mom"})
    k3 = permissions.make_idempotency_key("whatsapp_send", {"to": "Mom", "body": "Bye"})
    k4 = permissions.make_idempotency_key("email_send", {"to": "Mom", "body": "Hi"})

    assert k1 and isinstance(k1, str)
    assert k1 == k2
    assert k1 != k3
    assert k1 != k4


def test_execute_tool_24h_deduplication_and_expiry(monkeypatch):
    calls = []
    monkeypatch.setitem(
        tools_schema._REGISTRY,
        "dummy_high_exec",
        lambda to, body: calls.append((to, body)) or f"sent to {to}",
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_high_exec", "high")
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")

    expected_key = permissions.make_idempotency_key(
        "dummy_high_exec", {"to": "Mom", "body": "Dinner at 8"}
    )

    stop_watcher = threading.Event()

    def auto_approver():
        deadline = time.time() + 3.0
        while time.time() < deadline and not stop_watcher.is_set():
            for row in memory.pending_approvals():
                if row["tool"] == "dummy_high_exec":
                    assert row["idempotency_key"] == expected_key
                    memory.resolve_approval(row["id"], "approved")
                    return
            time.sleep(0.02)

    t = threading.Thread(target=auto_approver)
    t.start()
    try:
        raw1 = tools_schema.execute_tool(
            "dummy_high_exec", {"to": "Mom", "body": "Dinner at 8"}, channel="voice"
        )
    finally:
        stop_watcher.set()
        t.join(timeout=2)

    res1 = json.loads(raw1)
    assert res1["ok"] is True
    assert res1["result"] == "sent to Mom"
    assert len(calls) == 1
    assert memory.was_executed_recently(expected_key, hours=24) is True

    # Re-executing with logically identical args (reordered dict keys) within 24h deduplicates
    raw2 = tools_schema.execute_tool(
        "dummy_high_exec", {"body": "Dinner at 8", "to": "Mom"}, channel="voice"
    )
    res2 = json.loads(raw2)
    assert res2["ok"] is True
    assert res2["deduplicated"] is True
    assert "Already executed within 24h" in res2["result"]
    assert len(calls) == 1

    # Backdate execution > 24h ago -> no longer deduplicated
    old_ts = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
    with memory._lock:
        memory._db().execute(
            "UPDATE approvals SET ts=?, resolved_ts=? WHERE idempotency_key=?",
            (old_ts, old_ts, expected_key),
        )
        memory._db().commit()

    assert memory.was_executed_recently(expected_key, hours=24) is False


def test_execute_tool_medium_tier_dedup_when_approval_required(monkeypatch):
    calls = []
    monkeypatch.setitem(
        tools_schema._REGISTRY,
        "dummy_med_exec",
        lambda target: calls.append(target) or f"done:{target}",
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_med_exec", "medium")
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")
    monkeypatch.setattr(config, "APPROVAL_TIMEOUT", 1)
    monkeypatch.setattr(permissions, "_APPROVAL_TIMEOUT", 1)
    prev_mode = modes.current_mode()
    modes.set_mode("meeting")  # min_risk = medium
    try:
        stop_watcher = threading.Event()

        def auto_approver():
            deadline = time.time() + 3.0
            while time.time() < deadline and not stop_watcher.is_set():
                for row in memory.pending_approvals():
                    if row["tool"] == "dummy_med_exec":
                        memory.resolve_approval(row["id"], "approved")
                        return
                time.sleep(0.02)

        t = threading.Thread(target=auto_approver)
        t.start()
        try:
            res1 = json.loads(
                tools_schema.execute_tool("dummy_med_exec", {"target": "btn"}, channel="api")
            )
        finally:
            stop_watcher.set()
            t.join(timeout=2)

        assert res1["ok"] is True
        assert len(calls) == 1

        res2 = json.loads(
            tools_schema.execute_tool("dummy_med_exec", {"target": "btn"}, channel="api")
        )
        assert res2["ok"] is True
        assert res2["deduplicated"] is True
        assert len(calls) == 1
    finally:
        modes.set_mode(prev_mode)


def test_execute_tool_never_executes_when_atomic_claim_fails(monkeypatch):
    calls = []
    monkeypatch.setitem(
        tools_schema._REGISTRY,
        "dummy_claim_race",
        lambda msg: calls.append(msg) or "sent",
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_claim_race", "high")
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")

    aid = memory.add_approval(
        "dummy_claim_race",
        {"msg": "hello"},
        "high",
        "voice",
        idempotency_key="race-unique-key",
        ttl_seconds=45,
    )
    assert memory.resolve_approval(aid, "approved") is True
    # Pre-claim before execute_tool attempts to claim it
    assert memory.claim_approval_execution(aid) is True

    def fake_request_approval(tool, args, channel, **kwargs):
        permissions._set_last_approval_id(aid)
        return True, f"Approved by user (request #{aid})."

    monkeypatch.setattr(permissions, "request_approval", fake_request_approval)
    # Force was_executed_recently False so we hit the atomic claim guard
    monkeypatch.setattr(memory, "was_executed_recently", lambda key, hours=24: False)

    res = json.loads(tools_schema.execute_tool("dummy_claim_race", {"msg": "hello"}, channel="voice"))
    assert "error" in res
    assert calls == []


def test_voice_channel_45s_ttl_default_and_expiry(monkeypatch):
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_ttl_tool", "high")

    captured = {}

    def waiter_voice():
        captured["voice"] = permissions.request_approval(
            "dummy_ttl_tool", {"to": "Mom"}, "voice"
        )

    t = threading.Thread(target=waiter_voice)
    t.start()
    deadline = time.time() + 2.0
    voice_row = None
    while time.time() < deadline:
        matches = [r for r in memory.pending_approvals() if r["tool"] == "dummy_ttl_tool"]
        if matches:
            voice_row = matches[-1]
            memory.resolve_approval(voice_row["id"], "denied")
            break
        time.sleep(0.02)
    t.join(timeout=2.0)

    assert voice_row is not None
    ts_dt = datetime.fromisoformat(voice_row["ts"])
    exp_dt = datetime.fromisoformat(voice_row["expires_ts"])
    delta = (exp_dt - ts_dt).total_seconds()
    assert 44.0 <= delta <= 46.5

    # API default uses config.APPROVAL_TIMEOUT (120s)
    captured_api = {}

    def waiter_api():
        captured_api["api"] = permissions.request_approval(
            "dummy_ttl_tool", {"to": "Dad"}, "api"
        )

    t2 = threading.Thread(target=waiter_api)
    t2.start()
    deadline = time.time() + 2.0
    api_row = None
    while time.time() < deadline:
        matches = [
            r for r in memory.pending_approvals()
            if r["tool"] == "dummy_ttl_tool" and r["channel"] == "api"
        ]
        if matches:
            api_row = matches[-1]
            memory.resolve_approval(api_row["id"], "denied")
            break
        time.sleep(0.02)
    t2.join(timeout=2.0)

    assert api_row is not None
    api_delta = (
        datetime.fromisoformat(api_row["expires_ts"]) - datetime.fromisoformat(api_row["ts"])
    ).total_seconds()
    assert (config.APPROVAL_TIMEOUT - 1.0) <= api_delta <= (config.APPROVAL_TIMEOUT + 1.5)

    # Short TTL expiry transitions row to timeout and blocks late approval
    aid_exp = memory.add_approval(
        "dummy_ttl_tool", {"to": "Late"}, "high", "voice", idempotency_key="exp-1", ttl_seconds=0.05
    )
    time.sleep(0.1)
    assert all(a["id"] != aid_exp for a in memory.pending_approvals())
    assert memory.get_approval(aid_exp)["status"] == "timeout"
    assert memory.resolve_approval(aid_exp, "approved") is False
    assert memory.claim_approval_execution(aid_exp) is False

    # request_approval times out cleanly when unanswered within TTL
    allowed, msg = permissions.request_approval(
        "dummy_ttl_tool", {"to": "Silent"}, "voice", ttl_seconds=0.06
    )
    assert allowed is False
    assert "timed out" in msg.lower()


def test_high_and_critical_spoken_confirmation_summary(monkeypatch):
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")
    monkeypatch.setitem(permissions.RISK_LEVELS, "whatsapp_send", "high")
    monkeypatch.setitem(permissions.RISK_LEVELS, "wipe_disk", "critical")

    spoken = []
    agent_brain.set_speak_hook("voice", spoken.append)
    try:
        args_hi = {"to": "Rahul", "body": "I'll be 10 mins late"}
        allowed, _ = permissions.request_approval(
            "whatsapp_send", args_hi, "voice", ttl_seconds=0.05
        )
        assert allowed is False
        assert spoken
        assert permissions.describe("whatsapp_send", args_hi) in spoken[-1]
        assert "Approve or deny?" in spoken[-1]

        args_crit = {"target": "archive"}
        allowed_c, _ = permissions.request_approval(
            "wipe_disk", args_crit, "voice", ttl_seconds=0.05
        )
        assert allowed_c is False
        assert permissions.describe("wipe_disk", args_crit) in spoken[-1]
        assert "Approve or deny?" in spoken[-1]
    finally:
        agent_brain.clear_speak_hook("voice")


def test_cancel_vs_approve_race_never_executes(monkeypatch):
    calls = []
    monkeypatch.setitem(
        tools_schema._REGISTRY,
        "dummy_race_high",
        lambda to: calls.append(to) or "sent",
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "dummy_race_high", "high")
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")

    tok = cancellation.begin_run("race-test")
    out = {}

    def runner():
        try:
            out["res"] = tools_schema.execute_tool(
                "dummy_race_high", {"to": "Mom"}, channel="voice", cancel_token=tok
            )
        except cancellation.CancelledError as err:
            out["cancelled"] = err.reason

    t = threading.Thread(target=runner)
    t.start()

    deadline = time.time() + 2.0
    aid = None
    while time.time() < deadline:
        pending = [p for p in memory.pending_approvals() if p["tool"] == "dummy_race_high"]
        if pending:
            aid = pending[-1]["id"]
            break
        time.sleep(0.01)
    assert aid is not None

    t0 = time.perf_counter()
    assert cancellation.cancel_active("user_stop") is True
    # Racing late approve immediately after stop
    memory.resolve_approval(aid, "approved")
    t.join(timeout=0.5)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    cancellation.end_run(tok)

    assert not t.is_alive()
    assert elapsed_ms < 250
    assert out.get("cancelled") == "user_stop"
    assert calls == []
    assert memory.get_approval(aid)["executed"] == 0


def test_sqlite_approvals_migration_and_locked_read_helpers(tmp_path):
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE approvals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, tool TEXT, args TEXT, risk TEXT,
            channel TEXT, status TEXT DEFAULT 'pending',
            resolved_ts TEXT
        );
        INSERT INTO approvals(ts, tool, args, risk, channel, status)
        VALUES('2026-10-18T10:00:00', 'desktop_run_command', '{"cmd":"echo old"}', 'high', 'api', 'pending');
        """
    )
    conn.commit()
    conn.close()

    orig_path = config.DB_PATH
    orig_cached = getattr(memory._tls, "db", None)
    config.DB_PATH = str(legacy_db)
    memory._tls.db = None
    try:
        cols = {
            r[1] for r in memory._db().execute("PRAGMA table_info(approvals)").fetchall()
        }
        assert {"idempotency_key", "expires_ts", "executed"} <= cols

        rows = memory.pending_approvals()
        assert len(rows) == 1
        assert rows[0]["tool"] == "desktop_run_command"
        assert rows[0]["executed"] == 0

        # Exercise all read helpers under concurrent writes
        errors = []

        def reader_writer(idx: int):
            try:
                for i in range(10):
                    memory.add_task(f"lk-{idx}-{i}")
                    memory.log_activity("lk", f"{idx}-{i}")
                    memory.add_rule(f"r-{idx}-{i}", "1==0", "noop")
                    memory.habit_done(f"h-{idx}")
                    memory.add_reminder(f"rem-{idx}-{i}", "2099-01-01T00:00:00")
                    memory.add_note(f"n-{idx}-{i}", "body")
                    memory.add_fact(f"f-{idx}-{i}")
                    memory.add_goal(f"g-{idx}-{i}")
                    _ = memory.pending_approvals()
                    _ = memory.get_approval(1)
                    _ = memory.list_tasks("open")
                    _ = memory.recent_activity(5)
                    _ = memory.list_rules(enabled_only=False)
                    _ = memory.list_habits()
                    _ = memory.list_reminders()
                    _ = memory.due_reminders()
                    _ = memory.search_notes("body")
                    _ = memory.all_facts()
                    _ = memory.list_goals("active")
                    _ = memory.current_session()
                    _ = memory.last_finished_session()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=reader_writer, args=(n,)) for n in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=15)
        assert errors == []
    finally:
        cur_cached = getattr(memory._tls, "db", None)
        if cur_cached is not None and cur_cached[0] == str(legacy_db):
            try:
                cur_cached[1].close()
            except Exception:
                pass
        config.DB_PATH = orig_path
        memory._tls.db = orig_cached
