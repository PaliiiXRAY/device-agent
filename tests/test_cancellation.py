"""Tests for cooperative cancellation token, fast-path stop, approval abort, and /agent/stop."""

import threading
import time

from fastapi.testclient import TestClient

import agent_brain
import cancellation
import memory
import permissions
import server
import tools_schema


class _FakeFn:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _FakeCall:
    def __init__(self, cid, name, arguments):
        self.id = cid
        self.function = _FakeFn(name, arguments)


class _FakeMsg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


def test_cancel_active_aborts_pending_approval_under_250ms():
    tok = cancellation.begin_run()
    out = {}

    def waiter():
        out["res"] = permissions.request_approval(
            "whatsapp_send", {"to": "Mom"}, "voice", timeout=10, cancel_token=tok
        )

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.05)
    t0 = time.perf_counter()
    assert cancellation.cancel_active("user_stop") is True
    t.join(timeout=0.5)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    cancellation.end_run(tok)
    assert not t.is_alive()
    assert elapsed_ms < 250
    assert out["res"][0] is False
    assert "cancel" in out["res"][1].lower()
    # Pending approval in DB must be resolved (not left pending)
    assert all(a["tool"] != "whatsapp_send" for a in memory.pending_approvals())


def test_server_agent_stop_endpoint():
    client = TestClient(server.app)
    r = client.post("/agent/stop")
    assert r.status_code == 200
    assert "cancelled" in r.json()


def test_server_agent_stop_cancels_active_run():
    client = TestClient(server.app)
    tok = cancellation.begin_run()
    try:
        r = client.post("/agent/stop")
        assert r.status_code == 200
        data = r.json()
        assert data["cancelled"] is True
        assert tok.is_cancelled is True
    finally:
        cancellation.end_run(tok)


def test_cancellation_token_lifecycle_and_thread_local():
    assert cancellation.current_token() is None
    assert cancellation.cancel_active() is False

    tok = cancellation.begin_run("custom-run-1")
    try:
        assert tok.run_id == "custom-run-1"
        assert cancellation.current_token() is tok
        assert tok.is_cancelled is False
        assert tok.wait(0.01) is False

        tok.throw_if_cancelled()  # should not raise

        assert cancellation.cancel_active("manual_test") is True
        assert tok.is_cancelled is True
        assert tok.reason == "manual_test"
        assert tok.wait(0.01) is True

        try:
            tok.throw_if_cancelled()
            assert False, "Expected CancelledError"
        except cancellation.CancelledError as err:
            assert err.reason == "manual_test"
    finally:
        cancellation.end_run(tok)

    assert cancellation.current_token() is None
    assert cancellation.cancel_active() is False


def test_run_agent_stops_mid_loop_zero_further_tool_steps(monkeypatch):
    tools_schema.load_all_skills()
    executed = []

    def slow_or_cancelling_tool(note="hi"):
        executed.append(note)
        tok = cancellation.current_token()
        assert tok is not None
        cancellation.cancel_active("user_stop")
        return "step-1-done"

    monkeypatch.setitem(tools_schema._REGISTRY, "_test_cancel_probe", slow_or_cancelling_tool)
    monkeypatch.setitem(permissions.RISK_LEVELS, "_test_cancel_probe", "low")

    chat_calls = {"n": 0}

    def fake_chat(client, model, messages, tools=None):
        chat_calls["n"] += 1
        if chat_calls["n"] == 1:
            return _FakeMsg(
                tool_calls=[
                    _FakeCall("c1", "_test_cancel_probe", '{"note": "first"}'),
                    _FakeCall("c2", "_test_cancel_probe", '{"note": "second_never"}'),
                ]
            ), "mock", {"prompt_tokens": 5, "completion_tokens": 5}
        return _FakeMsg("should never reach step 2"), "mock", {
            "prompt_tokens": 5, "completion_tokens": 5
        }

    monkeypatch.setattr(agent_brain, "_chat", fake_chat)

    res = agent_brain.run_agent("run test probe", channel="test_cancel")
    assert res["cancelled"] is True
    assert res["summary"] == "Stopped."
    assert "Agent error" not in res["summary"]
    assert executed == ["first"]  # second tool call in same turn never ran
    assert chat_calls["n"] == 1     # second LLM turn never ran
    assert cancellation.current_token() is None
    assert cancellation.cancel_active() is False


def test_run_agent_cancels_if_cancelled_during_chat(monkeypatch):
    tools_schema.load_all_skills()
    executed = []
    monkeypatch.setitem(tools_schema._REGISTRY, "_test_never_run", lambda: executed.append(True) or "ok")
    monkeypatch.setitem(permissions.RISK_LEVELS, "_test_never_run", "low")

    def fake_chat(client, model, messages, tools=None):
        # Simulate /agent/stop arriving while waiting on LLM response
        cancellation.cancel_active("user_stop")
        return _FakeMsg(tool_calls=[_FakeCall("c1", "_test_never_run", "{}")]), "mock", {
            "prompt_tokens": 3, "completion_tokens": 3
        }

    monkeypatch.setattr(agent_brain, "_chat", fake_chat)
    res = agent_brain.run_agent("do something", channel="test_cancel_chat")
    assert res["cancelled"] is True
    assert res["summary"] == "Stopped."
    assert executed == []
    assert res["log"] == []


def test_run_agent_fast_path_stop_words():
    for phrase in ("stop", "cancel", "shut up"):
        tok = cancellation.begin_run()
        try:
            res = agent_brain.run_agent(phrase, channel="voice")
            assert res["backend"] == "fast_path"
            assert tok.is_cancelled is True
        finally:
            cancellation.end_run(tok)


def test_execute_tool_propagates_cancelled_error_inside_skill(monkeypatch):
    def skill_checking_token():
        tok = cancellation.current_token()
        assert tok is not None
        tok.cancel("pre_flight")
        tok.throw_if_cancelled()
        return "unreachable"

    monkeypatch.setitem(tools_schema._REGISTRY, "_test_skill_abort", skill_checking_token)
    monkeypatch.setitem(permissions.RISK_LEVELS, "_test_skill_abort", "low")

    tok = cancellation.CancellationToken("direct-exec")
    try:
        tools_schema.execute_tool("_test_skill_abort", {}, channel="api", cancel_token=tok)
        assert False, "Expected CancelledError"
    except cancellation.CancelledError as err:
        assert err.reason == "pre_flight"
    assert cancellation.current_token() is None


def test_request_approval_without_cancel_token_remains_compatible(monkeypatch):
    # Ensure notify doesn't shell out during test
    monkeypatch.setitem(tools_schema._REGISTRY, "desktop_notify", lambda title, msg: "ok")
    out = {}

    def waiter():
        out["res"] = permissions.request_approval(
            "desktop_run_command", {"cmd": "echo hi"}, "api", timeout=5
        )

    t = threading.Thread(target=waiter)
    t.start()
    deadline = time.time() + 2.0
    aid = None
    while time.time() < deadline:
        pending = [p for p in memory.pending_approvals() if p["tool"] == "desktop_run_command"]
        if pending:
            aid = pending[-1]["id"]
            memory.resolve_approval(aid, "approved")
            break
        time.sleep(0.02)
    t.join(timeout=2.0)
    assert aid is not None
    assert not t.is_alive()
    assert out["res"][0] is True


def test_run_agent_high_risk_approval_aborted_via_http_stop_under_250ms(monkeypatch):
    tools_schema.load_all_skills()
    executed = []
    monkeypatch.setitem(
        tools_schema._REGISTRY, "_test_high_risk", lambda: executed.append(True) or "sent"
    )
    monkeypatch.setitem(permissions.RISK_LEVELS, "_test_high_risk", "high")

    chat_calls = {"n": 0}

    def fake_chat(client, model, messages, tools=None):
        chat_calls["n"] += 1
        return _FakeMsg(
            tool_calls=[_FakeCall("c1", "_test_high_risk", "{}")]
        ), "mock", {"prompt_tokens": 5, "completion_tokens": 5}

    monkeypatch.setattr(agent_brain, "_chat", fake_chat)

    res_box = {}

    def runner():
        res_box["res"] = agent_brain.run_agent("send risky message", channel="api")

    t = threading.Thread(target=runner)
    t.start()

    # Wait until approval row appears in DB
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if any(p["tool"] == "_test_high_risk" for p in memory.pending_approvals()):
            break
        time.sleep(0.01)

    client = TestClient(server.app)
    t0 = time.perf_counter()
    r = client.post("/agent/stop")
    t.join(timeout=0.5)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert r.status_code == 200
    assert r.json()["cancelled"] is True
    assert not t.is_alive()
    assert elapsed_ms < 250
    assert executed == []
    assert chat_calls["n"] == 1
    assert res_box["res"]["cancelled"] is True
    assert res_box["res"]["summary"] == "Stopped."
    assert all(p["tool"] != "_test_high_risk" for p in memory.pending_approvals())


def test_run_agent_cancels_during_planning_phase(monkeypatch):
    tools_schema.load_all_skills()
    chat_calls = {"n": 0}

    def fake_plan(client, model, user_command):
        cancellation.cancel_active("stop_during_plan")
        return "1. step one"

    def fake_chat(client, model, messages, tools=None):
        chat_calls["n"] += 1
        return type("M", (), {"content": "done", "tool_calls": None})(), "mock", {
            "prompt_tokens": 1, "completion_tokens": 1
        }

    monkeypatch.setattr(agent_brain, "_plan", fake_plan)
    monkeypatch.setattr(agent_brain, "_chat", fake_chat)

    long_cmd = "please carefully plan and execute a very long multi step task today"
    res = agent_brain.run_agent(long_cmd, channel="api")
    assert res["cancelled"] is True
    assert res["summary"] == "Stopped."
    assert chat_calls["n"] == 0
    assert cancellation.current_token() is None
