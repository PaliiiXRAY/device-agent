"""FastAPI server: brain API + dashboard + memory endpoints (Phases 1-5)."""

import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
import uuid
from urllib.parse import urlparse

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from sse_starlette.sse import EventSourceResponse

import agent_brain
import cancellation
import config
import event_bus
import guard
import memory
import mobile_controller
import permissions
import tools_schema

app = FastAPI(title=f"{config.ASSISTANT_NAME.capitalize()} Control Center")
tools_schema.load_all_skills()

MOBILE_WS_HEARTBEAT_TIMEOUT_S: float = 60.0
MOBILE_WS_ACK_TIMEOUT_S: float = 5.0
_MOBILE_ALLOWED_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
)
_MOBILE_ALLOWED_MSG_TYPES = frozenset({
    "ping",
    "pong",
    "notify_stream",
    "ui_dump",
    "tap_text",
    "tap_id",
    "open_app",
    "sms_compose",
    "dial_open",
    "contact_sync",
    "voice_audio",
    "voice_reply",
    "approval_request",
    "approval_response",
    "ack",
    "error",
})


def _is_loopback_host(host: str | None) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    if "%" in h:
        h = h.split("%", 1)[0]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_bind_security() -> None:
    """Refuse to bind non-loopback SERVER_HOST without JARVIS_API_TOKEN / config.API_TOKEN."""
    host = getattr(config, "SERVER_HOST", "127.0.0.1")
    token = (getattr(config, "API_TOKEN", "") or "").strip()
    if not _is_loopback_host(host) and not token:
        raise RuntimeError(
            f"Refusing to bind non-loopback SERVER_HOST={host!r} without API_TOKEN configured."
        )


def _is_allowed_mobile_ip(host: str | None) -> bool:
    if not host:
        return False
    h = host.strip().lower().strip("[]")
    if h in ("testclient", "localhost"):
        return True
    if "%" in h:
        h = h.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _MOBILE_ALLOWED_NETWORKS)
    return False


def _is_allowed_mobile_origin(origin: str | None) -> bool:
    if origin is None or origin == "":
        return True
    parsed = urlparse(origin)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https", "ws", "wss") or not host:
        return False
    if _is_allowed_mobile_ip(host):
        return True
    if scheme in ("https", "wss") and (host.endswith(".ts.net") or host == "ts.net"):
        return True
    return False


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
    import model_registry
    import modes
    import voice_service
    wal = None
    try:
        wal = memory._db().execute("PRAGMA journal_mode").fetchone()[0]
    except Exception:
        pass
    reg_status = model_registry.status_snapshot(refresh_ollama_live=True)
    ollama_models = reg_status["ollama_models"]
    ollama_ok = reg_status["ollama_online"]
    backend_label = agent_brain.active_backend_label()
    active_model = backend_label.split("/", 1)[1] if "/" in backend_label else config.LLM_MODEL
    return {
        "status": "ok",
        "assistant": config.ASSISTANT_NAME,
        "provider": config.LLM_PROVIDER,
        "model": active_model,
        "brain_backend": backend_label,
        "stt_backend": voice_service.active_stt_label(),
        "speaker_lock": __import__("speaker_id").status(),
        "base_url": os.getenv("OPENAI_BASE_URL", ""),
        "ollama_online": ollama_ok,
        "ollama_models": ollama_models,
        "models": reg_status["aliases"],
        "model_registry": reg_status,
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


# ---------- mobile companion pairing & /mobile/ws ----------
class PairStartBody(BaseModel):
    device_name: str = ""


class PairCompleteBody(BaseModel):
    code: str
    device_id: str = ""
    device_name: str = ""


_pair_fail_lock = threading.Lock()
_pair_failures: dict[str, list[float]] = {}
_companion_lock = threading.Lock()
_active_companion = None


def _build_mobile_ws_url(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").lower()
    ws_scheme = "wss" if proto == "https" else "ws"
    host_hdr = (request.headers.get("host") or "").strip()
    if host_hdr and not host_hdr.startswith(("0.0.0.0", "[::]")):
        ws_host = host_hdr
    else:
        cfg_host = (getattr(config, "SERVER_HOST", "127.0.0.1") or "127.0.0.1").strip()
        if cfg_host in ("0.0.0.0", "::", ""):
            cfg_host = "127.0.0.1"
        ws_host = f"{cfg_host}:{config.SERVER_PORT}"
    return f"{ws_scheme}://{ws_host}/mobile/ws"


def _check_pair_rate_limit(client_host: str) -> None:
    now = time.monotonic()
    with _pair_fail_lock:
        recent = [ts for ts in _pair_failures.get(client_host, []) if now - ts < 60.0]
        _pair_failures[client_host] = recent
        if len(recent) >= 10:
            raise HTTPException(status_code=429, detail="Too many failed pairing attempts.")


def _record_pair_failure(client_host: str) -> None:
    now = time.monotonic()
    with _pair_fail_lock:
        recent = [ts for ts in _pair_failures.get(client_host, []) if now - ts < 60.0]
        recent.append(now)
        _pair_failures[client_host] = recent


def _clear_pair_failures(client_host: str) -> None:
    with _pair_fail_lock:
        _pair_failures.pop(client_host, None)


@app.post("/mobile/pair/start")
def mobile_pair_start(request: Request, body: PairStartBody | None = Body(default=None)):
    client_host = request.client.host if request.client else ""
    if not _is_allowed_mobile_ip(client_host):
        raise HTTPException(status_code=403, detail="Forbidden client IP")
    device_name = (body.device_name if body else "") or ""
    code = f"{secrets.randbelow(1_000_000):06d}"
    meta = memory.create_pairing_code(code, device_name=device_name, ttl_seconds=300)
    ws_url = _build_mobile_ws_url(request)
    qr_payload = json.dumps({
        "v": 1,
        "code": code,
        "ws_url": ws_url,
        "assistant": config.ASSISTANT_NAME,
    })
    return {
        "ok": True,
        "code": code,
        "expires_in": meta["ttl_seconds"],
        "expires_ts": meta["expires_ts"],
        "ws_url": ws_url,
        "qr_payload": qr_payload,
    }


@app.post("/mobile/pair/complete")
def mobile_pair_complete(request: Request, body: PairCompleteBody):
    client_host = request.client.host if request.client else ""
    if not _is_allowed_mobile_ip(client_host):
        raise HTTPException(status_code=403, detail="Forbidden client IP")
    _check_pair_rate_limit(client_host)
    consumed = memory.consume_pairing_code(body.code)
    if consumed is None:
        _record_pair_failure(client_host)
        raise HTTPException(status_code=401, detail="Invalid or expired pairing code.")
    _clear_pair_failures(client_host)
    device_id = (body.device_id or "").strip() or f"android-{secrets.token_hex(6)}"
    device_name = (body.device_name or consumed.get("device_name") or "Android Companion").strip()
    raw_token = secrets.token_urlsafe(32)
    memory.register_paired_device(device_id, raw_token, device_name=device_name)
    memory.log_activity("pairing", f"Paired device {device_id} ({device_name})")
    return {
        "ok": True,
        "device_id": device_id,
        "device_name": device_name,
        "device_token": raw_token,
        "ws_url": _build_mobile_ws_url(request),
    }


def _extract_ws_bearer(ws: WebSocket) -> str | None:
    auth = ws.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _authenticate_mobile_ws(ws: WebSocket) -> dict | None:
    api_key_hdr = ws.headers.get("x-api-key") or ws.query_params.get("api_token")
    dev_hdr = ws.headers.get("x-device-token") or ws.query_params.get("device_token")
    bearer = _extract_ws_bearer(ws)
    q_token = ws.query_params.get("token")
    dev_id = ws.headers.get("x-device-id") or ws.query_params.get("device_id")

    if (getattr(config, "API_TOKEN", "") or "").strip():
        if api_key_hdr:
            if not _token_ok(api_key_hdr):
                return None
        elif dev_hdr:
            if not _token_ok(bearer or q_token):
                return None
        else:
            return None

    dev_token = dev_hdr or bearer or q_token
    if not dev_token:
        return None
    return memory.verify_paired_device(dev_token, device_id=dev_id)


class _CompanionSession:
    def __init__(self, ws: WebSocket, loop: asyncio.AbstractEventLoop, device: dict):
        self.ws = ws
        self.loop = loop
        self.device_id = str(device["device_id"])
        self.device_name = str(device.get("device_name") or "")
        self.send_lock = asyncio.Lock()
        self.connected = True
        self.last_seen = time.monotonic()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self.bg_tasks: set[asyncio.Task] = set()
        self.bridge = mobile_controller.CompanionBridge(
            self,
            device_id=self.device_id,
            device_name=self.device_name,
            ack_timeout=float(MOBILE_WS_ACK_TIMEOUT_S),
            max_retries=1,
        )

    def is_connected(self) -> bool:
        return self.connected

    async def async_send_envelope(self, envelope: dict) -> None:
        async with self.send_lock:
            if not self.connected:
                raise mobile_controller.ADBError("Companion WebSocket disconnected.")
            await self.ws.send_text(json.dumps(envelope))

    def push_envelope_nowait(self, envelope: dict) -> None:
        if not self.connected:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.async_send_envelope(envelope), self.loop)
        except Exception:
            pass

    def send_envelope(
        self,
        envelope: dict,
        expect_ack: bool = True,
        timeout: float = 5.0,
        retries: int = 1,
        cancel_token=None,
    ) -> dict:
        tok = cancel_token or cancellation.current_token()
        req_id = str(envelope.get("id") or uuid.uuid4())
        payload_env = {**envelope, "id": req_id}

        if not expect_ack:
            if tok is not None:
                tok.throw_if_cancelled()
            fut = asyncio.run_coroutine_threadsafe(self.async_send_envelope(payload_env), self.loop)
            fut.result(timeout=float(timeout))
            return {"id": req_id, "type": "ack", "payload": {"ok": True}}

        for _attempt in range(int(retries) + 1):
            if tok is not None:
                tok.throw_if_cancelled()
            if not self.connected:
                raise mobile_controller.ADBError("Companion WebSocket disconnected.")
            ev = threading.Event()
            slot = {"event": ev, "response": None}
            with self._pending_lock:
                self._pending[req_id] = slot
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self.async_send_envelope(payload_env), self.loop
                )
                fut.result(timeout=min(float(timeout), 5.0))
                deadline = time.monotonic() + float(timeout)
                while not ev.is_set():
                    if tok is not None and tok.is_cancelled:
                        tok.throw_if_cancelled()
                    if not self.connected:
                        raise mobile_controller.ADBError("Companion WebSocket disconnected.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    step = min(0.05, remaining)
                    if tok is not None:
                        if tok.wait(step):
                            tok.throw_if_cancelled()
                    else:
                        ev.wait(timeout=step)
                if ev.is_set() and slot["response"] is not None:
                    return slot["response"]
            finally:
                with self._pending_lock:
                    self._pending.pop(req_id, None)

        raise mobile_controller.ADBError(
            f"Companion request '{payload_env.get('type')}' timed out waiting for ack."
        )

    def resolve_pending(self, msg: dict) -> bool:
        msg_id = str(msg.get("id") or "")
        if not msg_id and isinstance(msg.get("payload"), dict):
            msg_id = str(msg["payload"].get("request_id") or "")
        if not msg_id:
            return False
        with self._pending_lock:
            slot = self._pending.get(msg_id)
            if slot is None:
                return False
            slot["response"] = msg
            slot["event"].set()
            return True

    def close(self) -> None:
        self.connected = False
        with self._pending_lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            if slot["response"] is None:
                slot["response"] = {
                    "id": "",
                    "type": "error",
                    "payload": {"error": "disconnected", "message": "Companion WebSocket disconnected."},
                }
            slot["event"].set()
        for task in list(self.bg_tasks):
            try:
                task.cancel()
            except Exception:
                pass


def _make_error_envelope(msg_id: str, error: str, message: str) -> dict:
    return {
        "id": msg_id,
        "type": "error",
        "payload": {"error": error, "message": message},
        "ack_required": False,
    }


def _handle_notify_stream(session: _CompanionSession, payload: dict) -> int:
    items = payload.get("notifications")
    if isinstance(items, list):
        raw_list = [it for it in items if isinstance(it, dict)]
    else:
        raw_list = [payload]
    for item in raw_list:
        sanitized = session.bridge.record_notification(item)
        event_bus.push_phone_notification(sanitized)
    return len(raw_list)


async def _safe_mobile_send(session: _CompanionSession, envelope: dict) -> None:
    try:
        await session.async_send_envelope(envelope)
    except (mobile_controller.ADBError, WebSocketDisconnect, RuntimeError):
        pass


async def _handle_mobile_voice_audio(session: _CompanionSession, msg_id: str, payload: dict) -> None:
    import voice_service

    b64_str = payload.get("audio_b64") or payload.get("wav_b64") or payload.get("data") or ""
    if not isinstance(b64_str, str) or not b64_str.strip():
        await _safe_mobile_send(
            session,
            _make_error_envelope(msg_id, "invalid_audio", "Missing audio_b64 WAV payload."),
        )
        return
    try:
        wav_bytes = base64.b64decode(b64_str.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        await _safe_mobile_send(
            session,
            _make_error_envelope(msg_id, "invalid_audio", f"Invalid base64 audio: {exc}"),
        )
        return

    try:
        transcript = await asyncio.to_thread(voice_service.transcribe_wav_bytes, wav_bytes)
    except ValueError as exc:
        await _safe_mobile_send(
            session,
            _make_error_envelope(msg_id, "invalid_audio", str(exc)),
        )
        return
    except Exception as exc:
        await _safe_mobile_send(
            session,
            _make_error_envelope(msg_id, "stt_error", f"{type(exc).__name__}: {exc}"),
        )
        return

    clean_transcript = (transcript or "").strip()
    if not clean_transcript:
        await _safe_mobile_send(session, {
            "id": msg_id,
            "type": "voice_reply",
            "payload": {"transcript": "", "text": "I didn't catch anything.", "tts_mp3_b64": ""},
            "ack_required": False,
        })
        return

    res = await asyncio.to_thread(agent_brain.run_agent, clean_transcript, "mobile")
    summary = guard.redact(str((res or {}).get("summary") or "(done)"))
    tts_b64 = ""
    try:
        mp3_bytes = await asyncio.to_thread(voice_service.synthesize_tts_mp3, summary)
        if mp3_bytes:
            tts_b64 = base64.b64encode(mp3_bytes).decode("ascii")
    except Exception:
        tts_b64 = ""

    await _safe_mobile_send(session, {
        "id": msg_id,
        "type": "voice_reply",
        "payload": {
            "transcript": clean_transcript,
            "text": summary,
            "tts_mp3_b64": tts_b64,
        },
        "ack_required": False,
    })


@app.websocket("/mobile/ws")
async def mobile_ws(ws: WebSocket):
    global _active_companion
    client_host = ws.client.host if ws.client else ""
    if not _is_allowed_mobile_ip(client_host):
        await ws.close(code=1008)
        return
    origin = ws.headers.get("origin")
    if origin is not None and not _is_allowed_mobile_origin(origin):
        await ws.close(code=1008)
        return
    device = _authenticate_mobile_ws(ws)
    if device is None:
        await ws.close(code=1008)
        return

    await ws.accept()
    loop = asyncio.get_running_loop()
    session = _CompanionSession(ws, loop, device)

    with _companion_lock:
        prev = _active_companion
        _active_companion = session
    if prev is not None and prev is not session:
        prev.close()

    mobile_controller.set_bridge(session.bridge)

    def _push_approval(req: dict) -> None:
        if session.connected:
            session.push_envelope_nowait({
                "id": f"appr-{req.get('approval_id')}",
                "type": "approval_request",
                "payload": req,
                "ack_required": True,
            })

    permissions.set_approval_hook("companion", _push_approval)
    memory.log_activity("companion", f"Connected {session.device_id} ({session.device_name})")

    try:
        while session.connected:
            timeout = max(0.02, float(MOBILE_WS_HEARTBEAT_TIMEOUT_S))
            try:
                raw_text = await asyncio.wait_for(ws.receive_text(), timeout=timeout)
            except asyncio.TimeoutError:
                if time.monotonic() - session.last_seen >= timeout:
                    memory.log_activity(
                        "companion",
                        f"Heartbeat timeout ({timeout}s) for {session.device_id}",
                    )
                    try:
                        await ws.close(code=1001, reason="Heartbeat timeout")
                    except Exception:
                        pass
                    break
                continue
            except WebSocketDisconnect:
                break

            try:
                msg = json.loads(raw_text)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                await session.async_send_envelope(
                    _make_error_envelope("", "invalid_json", f"Malformed JSON: {exc}")
                )
                continue

            if not isinstance(msg, dict):
                await session.async_send_envelope(
                    _make_error_envelope("", "invalid_envelope", "Envelope must be a JSON object.")
                )
                continue

            msg_id = str(msg.get("id") or "")
            msg_type = msg.get("type")
            if not isinstance(msg_type, str) or msg_type not in _MOBILE_ALLOWED_MSG_TYPES:
                await session.async_send_envelope(
                    _make_error_envelope(
                        msg_id,
                        "unknown_type" if isinstance(msg_type, str) else "missing_type",
                        f"Unsupported or missing message type: {msg_type!r}",
                    )
                )
                continue

            raw_payload = msg.get("payload")
            if raw_payload is None:
                payload = {}
            elif isinstance(raw_payload, dict):
                payload = raw_payload
            else:
                await session.async_send_envelope(
                    _make_error_envelope(msg_id, "invalid_payload", "Envelope 'payload' must be an object.")
                )
                continue

            session.last_seen = time.monotonic()
            ack_req = bool(msg.get("ack_required", False))

            if session.resolve_pending(msg):
                continue

            if msg_type == "ping":
                session.bridge.update_state(
                    battery_level=payload.get("battery_level"),
                    locked=payload.get("locked"),
                )
                await session.async_send_envelope({
                    "id": msg_id,
                    "type": "pong",
                    "payload": {"ts": time.time()},
                    "ack_required": False,
                })
            elif msg_type == "pong":
                session.bridge.update_state(
                    battery_level=payload.get("battery_level"),
                    locked=payload.get("locked"),
                )
            elif msg_type == "notify_stream":
                count = _handle_notify_stream(session, payload)
                if ack_req:
                    await session.async_send_envelope({
                        "id": msg_id,
                        "type": "ack",
                        "payload": {"ok": True, "count": count},
                        "ack_required": False,
                    })
            elif msg_type == "approval_response":
                decision = str(payload.get("decision") or payload.get("status") or "").strip().lower()
                try:
                    aid = int(payload.get("approval_id"))
                except (TypeError, ValueError):
                    aid = -1
                if aid <= 0 or decision not in ("approved", "denied"):
                    await session.async_send_envelope(
                        _make_error_envelope(
                            msg_id,
                            "invalid_approval_response",
                            "approval_response requires valid approval_id and decision (approved|denied).",
                        )
                    )
                    continue
                ok = memory.resolve_approval(aid, decision)
                if ack_req:
                    await session.async_send_envelope({
                        "id": msg_id,
                        "type": "ack",
                        "payload": {"ok": ok, "approval_id": aid, "decision": decision},
                        "ack_required": False,
                    })
            elif msg_type == "voice_audio":
                task = asyncio.create_task(_handle_mobile_voice_audio(session, msg_id, payload))
                session.bg_tasks.add(task)
                task.add_done_callback(lambda t: session.bg_tasks.discard(t))
    finally:
        session.close()
        with _companion_lock:
            is_current = _active_companion is session
            if is_current:
                _active_companion = None
        if is_current:
            permissions.clear_approval_hook("companion")
        mobile_controller.restore_adb_bridge(expected_bridge=session.bridge)
        memory.log_activity("companion", f"Disconnected {session.device_id}")
