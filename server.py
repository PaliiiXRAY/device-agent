"""FastAPI server: brain API + dashboard + memory endpoints (Phases 1-5)."""

import asyncio
import hmac
import json
import os
import threading
import time
from urllib.parse import urlparse

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from sse_starlette.sse import EventSourceResponse

import agent_brain
import config
import memory
import mobile_controller
import tools_schema

app = FastAPI(title=f"{config.ASSISTANT_NAME.capitalize()} Control Center")
tools_schema.load_all_skills()


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return True
    host = (urlparse(origin).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _token_ok(supplied: str | None) -> bool:
    expected = config.API_TOKEN
    if not expected:
        return True
    if not supplied:
        return False
    return hmac.compare_digest(supplied, expected)


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key") or request.query_params.get("token")


@app.middleware("http")
async def security_guard(request: Request, call_next):
    origin = request.headers.get("origin")
    if origin and not _is_allowed_origin(origin):
        return JSONResponse({"detail": "Forbidden origin"}, status_code=403)
    if request.url.path != "/" and not _token_ok(_extract_token(request)):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)

# voice event buffer for the dashboard's live feed (SSE)
_voice_events: list = []
_voice_seq: int = 0
_voice_lock = threading.Lock()


class Command(BaseModel):
    text: str


class PinBody(BaseModel):
    pin: str | None = None


@app.get("/", response_class=HTMLResponse)
def dashboard():
    with open(os.path.join(os.path.dirname(__file__), "dashboard.html"),
              encoding="utf-8") as f:
        return f.read()


@app.post("/connect")
def connect_phone():
    try:
        return {"ok": True, "device": mobile_controller.ensure_connected()}
    except mobile_controller.ADBError as e:
        return {"ok": False, "error": str(e)}


@app.get("/phone/state")
def phone_state():
    return mobile_controller.get_state()


@app.post("/phone/unlock")
def unlock_phone(body: PinBody):
    try:
        return {"ok": True,
                "result": mobile_controller.wake_and_unlock(body.pin or config.PHONE_PIN)}
    except mobile_controller.ADBError as e:
        return {"ok": False, "error": str(e)}


@app.get("/tools")
def list_tools():
    return tools_schema.to_openai_schema()


@app.get("/memory/tasks")
def tasks():
    return memory.list_tasks("open")


@app.get("/memory/reminders")
def reminders():
    return memory.list_reminders()


@app.get("/memory/activity")
def activity():
    return memory.recent_activity(30)


@app.get("/memory/briefing")
def briefing():
    return {"briefing": memory.daily_briefing()}


@app.post("/memory/note")
def add_note(title: str, content: str, tags: str = ""):
    return {"id": memory.add_note(title, content, tags)}


# ---------- permission system ----------
@app.get("/permissions/pending")
def pending():
    return memory.pending_approvals()


@app.post("/permissions/{approval_id}/{decision}")
def decide(approval_id: int, decision: str):
    if decision not in ("approved", "denied"):
        return {"ok": False, "error": "decision must be approved|denied"}
    return {"ok": memory.resolve_approval(approval_id, decision)}


@app.post("/permissions/latest/{decision}")
def decide_latest(decision: str):
    import permissions
    ok, msg = permissions.resolve_latest_pending(decision)
    return {"ok": ok, "message": msg}


@app.get("/health")
def health():
    import os
    import urllib.request
    import modes
    import voice_service
    wal = None
    try:
        wal = memory._db().execute("PRAGMA journal_mode").fetchone()[0]
    except Exception:
        pass
    ollama_ok, ollama_models = False, []
    try:
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=1.5) as r:
            data = json.loads(r.read())
            ollama_ok = True
            ollama_models = [m.get("name") for m in data.get("models", []) if m.get("name")]
    except Exception:
        pass
    return {
        "status": "ok",
        "assistant": config.ASSISTANT_NAME,
        "provider": config.LLM_PROVIDER,
        "model": config.GROQ_MODEL if (config.LLM_PROVIDER == "groq" or (config.GROQ_API_KEY and config.LLM_PROVIDER == "auto")) else config.LLM_MODEL,
        "brain_backend": agent_brain.active_backend_label(),
        "stt_backend": voice_service.active_stt_label(),
        "speaker_lock": __import__("speaker_id").status(),
        "base_url": os.getenv("OPENAI_BASE_URL", ""),
        "ollama_online": ollama_ok,
        "ollama_models": ollama_models,
        "sqlite_journal_mode": wal,
        "mode": modes.current_mode(),
        "tools_registered": len(tools_schema.TOOLS),
        "pending_approvals": len(memory.pending_approvals()),
        "phone": mobile_controller.get_state(),
    }


@app.get("/goals")
def list_goals(status: str = "active"):
    return memory.list_goals(status)


@app.get("/macros")
def list_macros():
    import macros
    return {"macros": macros.list_macros()}


@app.post("/macros/{name}/run")
def run_macro_endpoint(name: str):
    import macros
    return {"result": macros.run_macro(name)}


@app.get("/vault/names")
def vault_names():
    try:
        import vault
        return {"ok": True, "secrets": vault.list_names()}
    except Exception as e:
        return {"ok": False, "secrets": [], "error": str(e)}


@app.get("/voice/speaker")
def voice_speaker_status():
    import speaker_id
    return speaker_id.status()


@app.post("/voice/enroll")
def voice_speaker_enroll():
    import numpy as np
    import sounddevice as sd
    import speaker_id
    import voice_service
    clip = voice_service._capture(sd, np, 16000, 16000 * 4, timeout=5.0)
    if clip is None or clip.size == 0:
        return {"ok": False, "error": "Microphone busy or unavailable."}
    return speaker_id.enroll_samples([clip], sr=16000)


@app.post("/voice/clear")
def voice_speaker_clear():
    import speaker_id
    return {"ok": True, "message": speaker_id.clear()}


@app.get("/logs")
def read_logs(lines: int = 80):
    import guard
    log_path = os.path.join(config.DATA_DIR, "aarvi.log")
    n = max(1, min(500, int(lines)))
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8", errors="replace") as f:
            tail = f.read().splitlines()[-n:]
        return {"source": "aarvi.log", "lines": [guard.redact(ln) for ln in tail]}
    acts = memory.recent_activity(min(n, 50))
    return {"source": "activity", "lines": [guard.redact(f"{a['ts']} [{a['kind']}] {a['detail']}") for a in acts]}


# ---------- modes ----------
@app.get("/mode")
def get_mode():
    import modes
    return {"mode": modes.current_mode(), "available": list(modes.MODES)}


@app.post("/mode/{mode}")
def set_mode(mode: str):
    import modes
    return {"ok": modes.set_mode(mode)}


# ---------- event rules ----------
@app.get("/events/state")
def events_state():
    import event_bus
    return event_bus.get_state()


@app.get("/events/rules")
def events_rules():
    return memory.list_rules(enabled_only=False)


@app.post("/events/rules")
def add_rule(name: str, when_expr: str, then_cmd: str, cooldown_s: int = 300):
    import event_bus
    rid, msg = event_bus.add_rule_checked(name, when_expr, then_cmd, cooldown_s)
    return {"id": rid, "message": msg}


@app.post("/events/rules/{rule_id}/toggle")
def toggle_rule(rule_id: int, enabled: bool = True):
    memory.set_rule_enabled(rule_id, enabled)
    return {"ok": True}


# ---------- DSA learning OS ----------
@app.get("/dsa/roadmap")
def dsa_roadmap():
    import dsa
    return dsa.roadmap()


@app.get("/dsa/profile")
def dsa_profile():
    import dsa
    return dsa.skill_profile()


@app.get("/dsa/reviews")
def dsa_reviews():
    import dsa
    return dsa.due_reviews(limit=50)


@app.get("/dsa/mistakes")
def dsa_mistakes():
    import dsa
    return dsa.list_mistakes(limit=30)


@app.get("/dsa/recommendation")
def dsa_recommendation():
    import dsa
    return {"recommendation": dsa.recommend_next()}


class DsaAttempt(BaseModel):
    title: str
    concept: str
    passed: bool
    score: int
    difficulty: str = "medium"
    time_min: float | None = None
    hints_used: int = 0
    mistake: str = ""
    detail: str = ""


@app.post("/dsa/attempt")
def dsa_attempt(a: DsaAttempt):
    import dsa
    return {"message": dsa.log_attempt(
        a.title, a.concept, a.passed, a.score, a.difficulty, a.time_min,
        a.hints_used, mistake=a.mistake, detail=a.detail)}


# ---------- DSA session (unified learning loop) ----------
@app.get("/dsa/session")
def dsa_session_state():
    import dsa_session
    sess = dsa_session.current_session()
    if not sess:
        return {"stage": "idle", "mode": None, "problem": None}
    state = dsa_session._session_state(sess)
    p = dsa_session._problem(sess["problem_id"]) if sess["problem_id"] else None
    return {"session": sess["id"], "stage": sess["stage"], "mode": sess["mode"],
            "hints_revealed": sess["hints_revealed"],
            "problem": {k: p[k] for k in ("id", "title", "concept", "difficulty",
                                          "statement")} if p else None,
            "skeleton": p["skeleton"] if p else None,
            "state": state}


class DsaSessionAction(BaseModel):
    action: str
    payload: dict = {}
    mode: str = "assisted"
    concept: str = ""


@app.post("/dsa/session")
def dsa_session_action(a: DsaSessionAction):
    import dsa_session
    if a.action == "start":
        return dsa_session.start(a.mode, a.concept)
    sess = dsa_session.current_session()
    if not sess:
        return {"stage": "idle", "message": "No active session — start one."}
    return dsa_session.advance(sess["id"], a.action, a.payload)


class DsaRun(BaseModel):
    code: str
    tests: list[dict]
    timeout_ms: int = 5000


@app.post("/dsa/run")
def dsa_run(r: DsaRun):
    import sandbox
    bounded_timeout = max(100, min(15000, int(r.timeout_ms)))
    bounded_tests = (r.tests or [])[:20]
    return sandbox.run_tests(r.code, bounded_tests, timeout_ms=bounded_timeout, trace=True)


# ---------- Phase 6: state / projects / benchmarks ----------
@app.get("/state")
def full_state():
    import jarvis_state
    return jarvis_state.get_state(force=True)


@app.get("/projects")
def projects_index():
    import projects
    return projects.get_index()


@app.post("/projects/scan")
def projects_scan():
    import projects
    return projects.scan_index()


@app.get("/bench/tasks")
def bench_tasks():
    import benchmarks
    return {"tasks": [{"id": t["id"], "category": t["category"],
                       "prompt": t["prompt"], "safe": t["safe"]}
                      for t in benchmarks.GOLDEN_TASKS]}


@app.get("/bench/report")
def bench_report():
    import benchmarks
    return benchmarks.report()


class BenchRun(BaseModel):
    mode: str = "probe"
    category: str = ""
    task_ids: list[str] | None = None


@app.post("/bench/run")
def bench_run(b: BenchRun):
    import benchmarks
    return benchmarks.run(task_ids=b.task_ids, mode=b.mode, category=b.category)


# ---------- voice events ----------
def _voice_hook(ev_json: str):
    global _voice_seq
    try:
        data = json.loads(ev_json) if isinstance(ev_json, str) else ev_json
        with _voice_lock:
            _voice_seq += 1
            _voice_events.append({
                "seq": _voice_seq,
                "data": json.dumps(data),
                "ts": time.time(),
            })
            if len(_voice_events) > 50:
                _voice_events.pop(0)
    except Exception:
        pass

agent_brain.set_speak_hook("hud", _voice_hook)


@app.get("/events/stream")
async def events_stream():
    async def gen():
        last_seq = 0
        while True:
            batch = []
            with _voice_lock:
                for ev in _voice_events:
                    if ev["seq"] > last_seq:
                        batch.append(ev["data"])
                        last_seq = ev["seq"]
            for item in batch:
                yield {"event": "message", "data": item}
            await asyncio.sleep(0.25)
    return EventSourceResponse(gen())


# ---------- tools / skills ----------
@app.get("/skills")
def list_skills():
    import tools_schema
    return [{"name": t["name"], "description": t["description"],
             "risk": __import__("permissions").risk_of(t["name"])}
            for t in tools_schema.TOOLS]


@app.post("/agent")
def run_agent_cmd(body: Command):
    return agent_brain.run_agent(body.text, channel="api")


@app.post("/agent/stop")
def stop_agent(reason: str = "user_stop"):
    import cancellation
    cancelled = cancellation.cancel_active(reason)
    try:
        import voice_service
        voice_service.stop_speaking()
    except Exception:
        pass
    return {"ok": True, "cancelled": cancelled, "reason": reason}


@app.websocket("/agent/ws")
async def agent_ws(ws: WebSocket):
    origin = ws.headers.get("origin")
    if origin and not _is_allowed_origin(origin):
        await ws.close(code=1008)
        return
    token = ws.query_params.get("token") or ws.headers.get("x-api-key")
    if not _token_ok(token):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        while True:
            text = await ws.receive_text()
            await ws.send_text(json.dumps({"status": "started", "command": text}))
            result = await asyncio.to_thread(agent_brain.run_agent, text, "dashboard")
            await ws.send_text(json.dumps(result))
    except WebSocketDisconnect:
        pass
