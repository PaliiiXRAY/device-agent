"""Config-driven model registry, live endpoint discovery, token bucket, and 429 circuit breaker."""

from dataclasses import dataclass
import http.client
import json
import os
import socket
import threading
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.request

import yaml

import cancellation
import config

ErrorKind = Literal["RATE_LIMITED", "UNAVAILABLE", "MALFORMED", "TIMEOUT"]

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
LOCAL_NOTICE_TEXT = "Switching to local mode"

_DEFAULT_BEHAVIOR: dict[str, Any] = {
    "health_check_on_startup": True,
    "fallback_on": ["timeout", "429", "5xx", "malformed_json"],
    "timeouts": {"stt": 10.0, "fast": 8.0, "reasoning": 20.0},
    "max_retries": 2,
    "retry_base_delay_s": 0.25,
    "ollama_num_ctx": 4096,
    "ollama_max_tools": 12,
    "rate_limit_backoff_s": 5.0,
    "recovery_threshold": 3,
    "bucket_max_wait_s": 3.0,
    "limits": {
        "stt": {"rpm": 20, "tpm": 100000},
        "fast": {"rpm": 30, "tpm": 6000},
        "reasoning": {"rpm": 30, "tpm": 6000},
    },
}


class ProviderError(RuntimeError):
    """Typed provider failure for routing, retries, and circuit-breaker fallback."""

    def __init__(
        self,
        kind: ErrorKind,
        message: str = "",
        *,
        model: str = "",
        status_code: int | None = None,
        cause: Exception | None = None,
    ):
        self.kind: ErrorKind = kind
        self.model = model
        self.status_code = status_code
        self.cause = cause
        super().__init__(message or kind)


def _sleep_with_cancel(delay: float, cancel_token: cancellation.CancellationToken | None) -> None:
    """Wait for `delay` seconds while remaining cooperatively cancellable."""
    if cancel_token is not None:
        cancel_token.throw_if_cancelled()
        if delay > 0 and cancel_token.wait(delay):
            raise cancellation.CancelledError(cancel_token.reason or "user_stop")
        return
    if delay > 0:
        time.sleep(delay)


def classify_error(exc: Exception, model: str = "") -> ProviderError:
    """Map an arbitrary SDK/HTTP/JSON exception to a typed `ProviderError`."""
    if isinstance(exc, ProviderError):
        return exc
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    name = type(exc).__name__.lower()
    msg = str(exc)
    low = msg.lower()

    if (
        status_code == 429
        or "ratelimit" in name
        or "429" in low
        or "rate limit" in low
        or "rate_limit" in low
        or "too many requests" in low
    ):
        return ProviderError("RATE_LIMITED", msg, model=model, status_code=status_code or 429, cause=exc)

    if (
        isinstance(exc, (TimeoutError, socket.timeout))
        or "timeout" in name
        or "timed out" in low
        or "timeout" in low
    ):
        return ProviderError("TIMEOUT", msg, model=model, status_code=status_code, cause=exc)

    if (
        isinstance(exc, json.JSONDecodeError)
        or (
            status_code == 400
            and any(k in low for k in ("tool_use_failed", "json_validate_failed", "failed_generation", "malformed", "invalid json"))
        )
        or any(k in low for k in ("malformed", "invalid json", "empty choices", "missing choices"))
    ):
        return ProviderError("MALFORMED", msg, model=model, status_code=status_code, cause=exc)

    return ProviderError("UNAVAILABLE", msg, model=model, status_code=status_code, cause=exc)


def normalize_ollama_url(ollama_url: str | None = None) -> str:
    """Normalize an Ollama base URL (stripping trailing slashes and `/v1`)."""
    base = (ollama_url or config.OLLAMA_URL or "http://localhost:11434").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def load_models_config(path: str | None = None) -> dict[str, Any]:
    """Load `models.yaml` merged with operational defaults from `_DEFAULT_BEHAVIOR`."""
    cfg_path = path or getattr(config, "MODELS_YAML_PATH", os.path.join(os.path.dirname(__file__), "models.yaml"))
    data: dict[str, Any] = {}
    if cfg_path and os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    aliases = {
        str(k): [str(c).strip() for c in (v or []) if str(c).strip()]
        for k, v in (data.get("aliases") or {}).items()
    }
    raw_behavior = data.get("behavior") or {}
    behavior = dict(_DEFAULT_BEHAVIOR)
    for k, v in raw_behavior.items():
        if k == "fallback_on" and isinstance(v, list):
            behavior[k] = [str(item) for item in v]
        elif isinstance(v, dict) and isinstance(behavior.get(k), dict):
            merged = dict(behavior[k])
            merged.update(v)
            behavior[k] = merged
        else:
            behavior[k] = v
    return {"aliases": aliases, "behavior": behavior}


def ollama_num_ctx() -> int:
    """Return configured RTX 3050 Ollama context window size (default 4096)."""
    return int(load_models_config()["behavior"].get("ollama_num_ctx", 4096))


def _fetch_groq_models(groq_key: str) -> set[str]:
    """Query Groq `GET /openai/v1/models` and return live model IDs."""
    if not groq_key:
        return set()
    req = urllib.request.Request(
        f"{GROQ_BASE_URL}/models",
        headers={
            "Authorization": f"Bearer {groq_key}",
            "Accept": "application/json",
            "User-Agent": "aarvi/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return {
            str(item["id"]).strip()
            for item in (payload.get("data") or [])
            if isinstance(item, dict) and item.get("id")
        }
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ValueError, OSError):
        return set()


def _fetch_ollama_models(ollama_url: str) -> set[str]:
    """Query Ollama `GET /api/tags` and return locally installed model names."""
    base = normalize_ollama_url(ollama_url)
    if not base:
        return set()
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return {
            str(item["name"]).strip()
            for item in (payload.get("models") or [])
            if isinstance(item, dict) and item.get("name")
        }
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ValueError, OSError):
        return set()


_state_lock = threading.Lock()
_has_refreshed: bool = False
_live_snapshot: dict[str, list[str]] = {}
_discovered_groq: set[str] = set()
_discovered_ollama: set[str] = set()
_last_refresh_ts: float = 0.0
_default_cb: "CircuitBreaker | None" = None
_default_client: "ProviderClient | None" = None


def _is_candidate_live(cand: str, groq_models: set[str], ollama_models: set[str]) -> bool:
    if cand.startswith("local:"):
        return True
    if cand.startswith("ollama:"):
        tag = cand[len("ollama:"):]
        return tag in ollama_models or (":" not in tag and f"{tag}:latest" in ollama_models)
    return cand in groq_models


def refresh_models(groq_key: str | None = None, ollama_url: str | None = None) -> dict[str, list[str]]:
    """Discover live Groq + Ollama models, prune unavailable candidates, and cache snapshot."""
    global _has_refreshed, _live_snapshot, _discovered_groq, _discovered_ollama, _last_refresh_ts

    eff_groq_key = config.GROQ_API_KEY if groq_key is None else groq_key
    eff_ollama_url = config.OLLAMA_URL if ollama_url is None else ollama_url
    cfg = load_models_config()

    groq_models = _fetch_groq_models(eff_groq_key)
    ollama_models = _fetch_ollama_models(eff_ollama_url)

    snapshot: dict[str, list[str]] = {}
    for alias, candidates in cfg["aliases"].items():
        snapshot[alias] = [
            c for c in candidates if _is_candidate_live(c, groq_models, ollama_models)
        ]

    with _state_lock:
        _live_snapshot = snapshot
        _discovered_groq = set(groq_models)
        _discovered_ollama = set(ollama_models)
        _last_refresh_ts = time.time()
        _has_refreshed = True

    return {k: list(v) for k, v in snapshot.items()}


def resolve_alias(alias: str) -> list[str]:
    """Return ordered candidate list for `alias` (live pruned snapshot if refreshed)."""
    with _state_lock:
        if _has_refreshed:
            return list(_live_snapshot.get(alias, []))
    cfg = load_models_config()
    return list(cfg["aliases"].get(alias, []))


def resolve_ollama_model(preferred_alias: str = "fast") -> str:
    """Resolve the local Ollama model tag from env or `models.yaml` (never hardcoded)."""
    env_override = os.getenv("OLLAMA_MODEL", "").strip()
    if env_override:
        return env_override
    for alias in (preferred_alias, "fast", "reasoning"):
        for cand in resolve_alias(alias):
            if cand.startswith("ollama:"):
                return cand[len("ollama:"):]
    cfg = load_models_config()
    for alias in (preferred_alias, "fast", "reasoning"):
        for cand in cfg["aliases"].get(alias, []):
            if cand.startswith("ollama:"):
                return cand[len("ollama:"):]
    return ""


def get_snapshot() -> dict[str, list[str]]:
    """Return current alias -> candidates snapshot (live if refreshed, else YAML defaults)."""
    with _state_lock:
        if _has_refreshed:
            return {k: list(v) for k, v in _live_snapshot.items()}
    cfg = load_models_config()
    return {k: list(v) for k, v in cfg["aliases"].items()}


def refresh_ollama(ollama_url: str | None = None) -> set[str]:
    """Probe live Ollama `/api/tags`, refresh discovery state, and keep live snapshot in sync."""
    global _live_snapshot, _discovered_ollama

    eff_ollama_url = config.OLLAMA_URL if ollama_url is None else ollama_url
    ollama_models = _fetch_ollama_models(eff_ollama_url)
    cfg = load_models_config()

    with _state_lock:
        _discovered_ollama = set(ollama_models)
        if _has_refreshed:
            _live_snapshot = {
                alias: [
                    c for c in candidates
                    if _is_candidate_live(c, _discovered_groq, _discovered_ollama)
                ]
                for alias, candidates in cfg["aliases"].items()
            }
    return set(ollama_models)


def status_snapshot(*, refresh_ollama_live: bool = False) -> dict[str, Any]:
    """Return full registry + discovery + circuit-breaker status for `/health`."""
    if refresh_ollama_live:
        refresh_ollama(config.OLLAMA_URL)
    aliases = get_snapshot()
    with _state_lock:
        refreshed = _has_refreshed
        groq_models = sorted(_discovered_groq)
        ollama_models = sorted(_discovered_ollama)
        last_ts = _last_refresh_ts
    cb = get_circuit_breaker()
    return {
        "refreshed": refreshed,
        "last_refresh_ts": last_ts,
        "aliases": aliases,
        "groq_online": bool(groq_models),
        "ollama_online": bool(ollama_models),
        "ollama_models": ollama_models,
        "discovered": {"groq": groq_models, "ollama": ollama_models},
        "circuit_breaker": cb.snapshot(),
    }


def reset_registry() -> None:
    """Reset module-level registry, discovery cache, and default client (for test isolation)."""
    global _has_refreshed, _live_snapshot, _discovered_groq, _discovered_ollama, _last_refresh_ts
    global _default_cb, _default_client
    with _state_lock:
        old_client = _default_client
        _has_refreshed = False
        _live_snapshot = {}
        _discovered_groq = set()
        _discovered_ollama = set()
        _last_refresh_ts = 0.0
        _default_cb = None
        _default_client = None
    if old_client is not None:
        old_client.close()


class TokenBucket:
    """Thread-safe RPM + TPM token bucket that waits up to `max_wait` or short-circuits."""

    def __init__(
        self,
        rpm: float = 30.0,
        tpm: float = 6000.0,
        clock: Callable[[], float] | None = None,
    ):
        self.rpm = float(rpm)
        self.tpm = float(tpm)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._req_tokens = float(rpm)
        self._tok_tokens = float(tpm)
        self._last_ts = self._clock()

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_ts)
        self._last_ts = now
        if self.rpm > 0:
            self._req_tokens = min(self.rpm, self._req_tokens + elapsed * (self.rpm / 60.0))
        if self.tpm > 0:
            self._tok_tokens = min(self.tpm, self._tok_tokens + elapsed * (self.tpm / 60.0))

    def _compute_wait_locked(self, tokens: float) -> float:
        req_wait = 0.0
        if self.rpm > 0 and self._req_tokens < 1.0:
            req_wait = (1.0 - self._req_tokens) / (self.rpm / 60.0)
        tok_wait = 0.0
        if self.tpm > 0 and tokens > 0 and self._tok_tokens < tokens:
            tok_wait = (tokens - self._tok_tokens) / (self.tpm / 60.0)
        return max(req_wait, tok_wait)

    def acquire(
        self,
        tokens: int = 1,
        max_wait: float = 3.0,
        cancel_token: cancellation.CancellationToken | None = None,
    ) -> bool:
        """Consume 1 request and `tokens` TPM tokens; return False if wait exceeds `max_wait`."""
        need_toks = float(max(0, tokens))
        if self.tpm > 0 and need_toks > self.tpm:
            return False

        deadline = self._clock() + max(0.0, max_wait)
        while True:
            if cancel_token is not None:
                cancel_token.throw_if_cancelled()
            with self._lock:
                now = self._clock()
                self._refill_locked(now)
                wait_s = self._compute_wait_locked(need_toks)
                if wait_s <= 0.0:
                    if self.rpm > 0:
                        self._req_tokens -= 1.0
                    if self.tpm > 0:
                        self._tok_tokens -= need_toks
                    return True
                remaining = deadline - now
                if wait_s > remaining:
                    return False
            _sleep_with_cancel(wait_s, cancel_token)

    def record_usage(self, estimated_tokens: int, actual_tokens: int) -> None:
        """Reconcile estimated prompt tokens with reported API token usage."""
        if self.tpm <= 0:
            return
        delta = float(estimated_tokens - actual_tokens)
        with self._lock:
            self._tok_tokens = max(-self.tpm, min(self.tpm, self._tok_tokens + delta))


@dataclass
class _AliasBreakerState:
    prefer_local: bool = False
    cloud_successes: int = 0
    backoff_until: float = 0.0
    notice_sent: bool = False
    last_error: str = ""


class CircuitBreaker:
    """Per-alias 429 circuit breaker with 5s backoff, one-time notice, and hysteresis recovery."""

    def __init__(
        self,
        recovery_threshold: int = 3,
        backoff_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
        on_local_fallback: Callable[[str], None] | None = None,
    ):
        self.recovery_threshold = max(1, int(recovery_threshold))
        self.backoff_seconds = float(backoff_seconds)
        self._clock = clock or time.monotonic
        self._on_local_fallback = on_local_fallback
        self._lock = threading.Lock()
        self._aliases: dict[str, _AliasBreakerState] = {}
        self._model_backoff_until: dict[str, float] = {}

    def set_on_local_fallback(self, callback: Callable[[str], None] | None) -> None:
        with self._lock:
            self._on_local_fallback = callback

    def _state_locked(self, alias: str) -> _AliasBreakerState:
        st = self._aliases.get(alias)
        if st is None:
            st = _AliasBreakerState()
            self._aliases[alias] = st
        return st

    def prefer_local(self, alias: str) -> bool:
        with self._lock:
            return self._state_locked(alias).prefer_local

    def can_try_cloud(self, alias: str) -> bool:
        with self._lock:
            st = self._state_locked(alias)
            if not st.prefer_local:
                return True
            return self._clock() >= st.backoff_until

    def record_model_rate_limit(self, model: str) -> None:
        with self._lock:
            self._model_backoff_until[model] = self._clock() + self.backoff_seconds

    def is_model_backed_off(self, model: str) -> bool:
        with self._lock:
            return self._clock() < self._model_backoff_until.get(model, 0.0)

    def _trip_local(self, alias: str, reason: str) -> bool:
        cb = None
        should_notify = False
        with self._lock:
            st = self._state_locked(alias)
            st.prefer_local = True
            st.cloud_successes = 0
            st.backoff_until = self._clock() + self.backoff_seconds
            st.last_error = reason
            if not st.notice_sent:
                st.notice_sent = True
                should_notify = True
                cb = self._on_local_fallback
        if should_notify and cb is not None:
            try:
                cb(LOCAL_NOTICE_TEXT)
            except Exception:
                pass
        return should_notify

    def record_rate_limit(self, alias: str, reason: str = "RATE_LIMITED") -> bool:
        """Trip `alias` to local mode on 429 and invoke one-time notice callback."""
        return self._trip_local(alias, reason)

    def record_cloud_failure(self, alias: str, reason: str = "UNAVAILABLE") -> bool:
        """Trip `alias` to local mode on cloud exhaustion and invoke one-time notice callback."""
        return self._trip_local(alias, reason)

    def record_cloud_success(self, alias: str) -> bool:
        """Record a cloud success; recover silently only after `recovery_threshold` in a row."""
        with self._lock:
            st = self._state_locked(alias)
            if not st.prefer_local:
                st.cloud_successes = 0
                st.notice_sent = False
                return True
            st.cloud_successes += 1
            if st.cloud_successes >= self.recovery_threshold:
                st.prefer_local = False
                st.cloud_successes = 0
                st.backoff_until = 0.0
                st.notice_sent = False
                st.last_error = ""
                return True
            return False

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            now = self._clock()
            return {
                alias: {
                    "prefer_local": st.prefer_local,
                    "cloud_successes": st.cloud_successes,
                    "backoff_remaining_s": round(max(0.0, st.backoff_until - now), 2),
                    "last_error": st.last_error,
                }
                for alias, st in self._aliases.items()
            }


def _estimate_tokens(messages: list[dict], tools: list | None) -> int:
    chars = sum(len(str(m.get("content", "") or "")) for m in messages if isinstance(m, dict))
    tool_chars = len(json.dumps(tools)) if tools else 0
    return max(1, (chars + tool_chars) // 4)


def _extract_usage(resp: Any) -> dict[str, int]:
    u = getattr(resp, "usage", None)
    if u is None:
        return {"prompt_tokens": 0, "completion_tokens": 0}
    if isinstance(u, dict):
        return {
            "prompt_tokens": int(u.get("prompt_tokens") or 0),
            "completion_tokens": int(u.get("completion_tokens") or 0),
        }
    return {
        "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
    }


def _normalize_message(msg: Any) -> dict[str, Any]:
    if isinstance(msg, dict):
        out: dict[str, Any] = {
            "role": msg.get("role", "assistant") or "assistant",
            "content": msg.get("content"),
        }
        tcs = msg.get("tool_calls")
    else:
        out = {
            "role": getattr(msg, "role", "assistant") or "assistant",
            "content": getattr(msg, "content", None),
        }
        tcs = getattr(msg, "tool_calls", None)

    if tcs:
        norm_calls: list[dict[str, Any]] = []
        for c in tcs:
            fn = c["function"] if isinstance(c, dict) else c.function
            fn_name = fn["name"] if isinstance(fn, dict) else fn.name
            raw_args = fn["arguments"] if isinstance(fn, dict) else fn.arguments
            if isinstance(raw_args, str):
                if raw_args.strip():
                    try:
                        json.loads(raw_args)
                    except Exception as exc:
                        raise ProviderError("MALFORMED", f"Malformed tool call JSON: {exc}", cause=exc)
                arg_str = raw_args
            else:
                arg_str = json.dumps(raw_args or {})
            norm_calls.append({
                "id": c["id"] if isinstance(c, dict) else c.id,
                "type": "function",
                "function": {"name": fn_name, "arguments": arg_str},
            })
        out["tool_calls"] = norm_calls
    return out


def _default_openai_client(api_key: str, base_url: str, timeout: float):
    from openai import OpenAI

    # max_retries=0 ensures SDK does not sleep silently on 429s behind the circuit breaker.
    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)


class ProviderClient:
    """Unified alias-based LLM completion client with token bucket, retries, and 429 fallback."""

    def __init__(
        self,
        *,
        groq_key: str | None = None,
        ollama_url: str | None = None,
        local_only: bool | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        buckets: dict[str, TokenBucket] | None = None,
        on_local_fallback: Callable[[str], None] | None = None,
        client_factory: Callable[[str, str, float], Any] | None = None,
        clock: Callable[[], float] | None = None,
        max_retries: int | None = None,
        retry_base_delay: float | None = None,
    ):
        self._groq_key = groq_key
        self._ollama_url = ollama_url
        self._local_only = local_only
        self._clock = clock or time.monotonic
        self._client_factory = client_factory or _default_openai_client
        self._clients_lock = threading.Lock()
        self._clients: dict[tuple[str, str, float], Any] = {}

        behavior = load_models_config()["behavior"]
        self._max_retries = int(behavior["max_retries"] if max_retries is None else max_retries)
        self._retry_base_delay = float(
            behavior["retry_base_delay_s"] if retry_base_delay is None else retry_base_delay
        )
        self._ollama_num_ctx = int(behavior["ollama_num_ctx"])
        self._ollama_max_tools = int(behavior["ollama_max_tools"])
        self._bucket_max_wait = float(behavior["bucket_max_wait_s"])
        self._timeouts = dict(behavior.get("timeouts") or {})

        if circuit_breaker is not None:
            self.circuit_breaker = circuit_breaker
            if on_local_fallback is not None:
                self.circuit_breaker.set_on_local_fallback(on_local_fallback)
        else:
            self.circuit_breaker = CircuitBreaker(
                recovery_threshold=int(behavior["recovery_threshold"]),
                backoff_seconds=float(behavior["rate_limit_backoff_s"]),
                clock=self._clock,
                on_local_fallback=on_local_fallback,
            )

        self._buckets: dict[str, TokenBucket] = {}
        limits = behavior.get("limits") or {}
        for alias_name, lim in limits.items():
            self._buckets[alias_name] = TokenBucket(
                rpm=float(lim.get("rpm", 30)),
                tpm=float(lim.get("tpm", 6000)),
                clock=self._clock,
            )
        if buckets:
            self._buckets.update(buckets)

    @property
    def groq_key(self) -> str:
        return config.GROQ_API_KEY if self._groq_key is None else self._groq_key

    @property
    def ollama_url(self) -> str:
        return normalize_ollama_url(config.OLLAMA_URL if self._ollama_url is None else self._ollama_url)

    @property
    def local_only(self) -> bool:
        if self._local_only is not None:
            return self._local_only
        return getattr(config, "LLM_PROVIDER", "auto") == "ollama"

    def _get_client(self, api_key: str, base_url: str, timeout: float) -> Any:
        key = (api_key, base_url, float(timeout))
        with self._clients_lock:
            client = self._clients.get(key)
            if client is None:
                client = self._client_factory(api_key, base_url, float(timeout))
                self._clients[key] = client
            return client

    def close(self) -> None:
        """Close and clear all pooled provider clients."""
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _bucket_for(self, alias: str) -> TokenBucket:
        if alias not in self._buckets:
            self._buckets[alias] = TokenBucket(rpm=30.0, tpm=6000.0, clock=self._clock)
        return self._buckets[alias]

    def _timeout_for(self, alias: str) -> float:
        return float(self._timeouts.get(alias, 20.0 if alias == "reasoning" else 8.0))

    def _invoke(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        messages: list,
        tools: list | None,
        timeout: float,
        extra_body: dict | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        client = self._get_client(api_key, base_url, timeout)
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        if extra_body is not None:
            kwargs["extra_body"] = extra_body

        resp = client.chat.completions.create(**kwargs)
        choices = getattr(resp, "choices", None)
        if not choices:
            raise ProviderError("MALFORMED", "Empty choices in completion response", model=model)
        msg = getattr(choices[0], "message", None)
        if msg is None:
            raise ProviderError("MALFORMED", "Missing message in completion choice", model=model)
        return _normalize_message(msg), _extract_usage(resp)

    def _try_cloud_candidates(
        self,
        alias: str,
        cloud_candidates: list[str],
        messages: list,
        tools: list | None,
        timeout: float,
        cancel_token: cancellation.CancellationToken | None,
    ) -> tuple[dict[str, Any] | None, str | ProviderError | None, dict[str, int] | bool, bool]:
        bucket = self._bucket_for(alias)
        est_tokens = _estimate_tokens(messages, tools)
        last_err: ProviderError | None = None
        saw_rate_limit = False

        for model in cloud_candidates:
            if cancel_token is not None:
                cancel_token.throw_if_cancelled()
            if self.circuit_breaker.is_model_backed_off(model):
                saw_rate_limit = True
                continue
            if not bucket.acquire(est_tokens, max_wait=self._bucket_max_wait, cancel_token=cancel_token):
                return None, ProviderError("RATE_LIMITED", f"Token bucket over budget for '{alias}'", model=model), False, True

            for attempt in range(self._max_retries + 1):
                if cancel_token is not None:
                    cancel_token.throw_if_cancelled()
                try:
                    msg_dict, usage = self._invoke(
                        api_key=self.groq_key,
                        base_url=GROQ_BASE_URL,
                        model=model,
                        messages=messages,
                        tools=tools,
                        timeout=timeout,
                    )
                    bucket.record_usage(est_tokens, usage["prompt_tokens"] + usage["completion_tokens"])
                    self.circuit_breaker.record_cloud_success(alias)
                    return msg_dict, f"groq/{model}", usage, False
                except cancellation.CancelledError:
                    raise
                except Exception as exc:
                    err = classify_error(exc, model=model)
                    last_err = err
                    if err.kind == "RATE_LIMITED":
                        saw_rate_limit = True
                        self.circuit_breaker.record_model_rate_limit(model)
                        break
                    if err.kind == "MALFORMED":
                        break
                    if attempt < self._max_retries:
                        _sleep_with_cancel(self._retry_base_delay * (2 ** attempt), cancel_token)
                        continue
                    break

        return None, last_err, saw_rate_limit, False

    def complete(
        self,
        alias: str,
        messages: list,
        tools: list | None = None,
        cancel_token: cancellation.CancellationToken | None = None,
        *,
        local_only: bool = False,
    ) -> tuple[dict[str, Any], str, dict[str, int]]:
        """Execute a completion on `alias`, handling retries, 429 fallback, and local Ollama."""
        tok = cancel_token if cancel_token is not None else cancellation.current_token()
        if tok is not None:
            tok.throw_if_cancelled()

        candidates = resolve_alias(alias)
        if not candidates:
            raise ProviderError("UNAVAILABLE", f"No live models available for alias '{alias}'")

        cloud_candidates = [c for c in candidates if not c.startswith(("ollama:", "local:"))]
        ollama_candidates = [c for c in candidates if c.startswith("ollama:")]
        timeout = self._timeout_for(alias)
        force_local = self.local_only or local_only
        last_err: ProviderError | None = None

        if not force_local and cloud_candidates and self.groq_key and self.circuit_breaker.can_try_cloud(alias):
            res_msg, res_backend_or_err, res_usage_or_rl, bucket_limited = self._try_cloud_candidates(
                alias, cloud_candidates, messages, tools, timeout, tok
            )
            if res_msg is not None:
                return res_msg, res_backend_or_err, res_usage_or_rl  # type: ignore[return-value]
            last_err = res_backend_or_err  # type: ignore[assignment]
            saw_rl = bool(res_usage_or_rl)
            if saw_rl:
                self.circuit_breaker.record_rate_limit(alias, reason="RATE_LIMITED")
            elif not bucket_limited and last_err is not None:
                self.circuit_breaker.record_cloud_failure(alias, reason=last_err.kind)
        elif force_local and not ollama_candidates:
            last_err = ProviderError("UNAVAILABLE", f"No live Ollama model available for '{alias}'")
        elif not force_local and cloud_candidates and not self.groq_key and not ollama_candidates:
            last_err = ProviderError("UNAVAILABLE", f"GROQ_API_KEY not configured for '{alias}'")

        local_tools = list(tools)[: self._ollama_max_tools] if tools else None
        ollama_base = f"{self.ollama_url}/v1"
        for cand in ollama_candidates:
            if tok is not None:
                tok.throw_if_cancelled()
            ollama_model = cand[len("ollama:"):]
            try:
                msg_dict, usage = self._invoke(
                    api_key="ollama",
                    base_url=ollama_base,
                    model=ollama_model,
                    messages=messages,
                    tools=local_tools,
                    timeout=timeout,
                    extra_body={"options": {"num_ctx": self._ollama_num_ctx}},
                )
                return msg_dict, f"ollama/{ollama_model}", usage
            except cancellation.CancelledError:
                raise
            except Exception as exc:
                last_err = classify_error(exc, model=ollama_model)

        raise last_err or ProviderError("UNAVAILABLE", f"All providers failed for alias '{alias}'")

    def active_backend_label(self, alias: str = "fast") -> str:
        """Return human-readable label of the currently preferred backend for `alias`."""
        candidates = resolve_alias(alias)
        cloud = [c for c in candidates if not c.startswith(("ollama:", "local:"))]
        ollama = [c for c in candidates if c.startswith("ollama:")]
        if not self.local_only and self.groq_key and cloud and not self.circuit_breaker.prefer_local(alias):
            return f"groq/{cloud[0]}"
        if ollama:
            return f"ollama/{ollama[0][len('ollama:'):]}"
        if cloud and not self.local_only:
            return f"groq/{cloud[0]}"
        return f"ollama/{resolve_ollama_model(alias)}"


def get_circuit_breaker() -> CircuitBreaker:
    """Return the shared default `CircuitBreaker` instance."""
    global _default_cb
    with _state_lock:
        if _default_cb is None:
            behavior = load_models_config()["behavior"]
            _default_cb = CircuitBreaker(
                recovery_threshold=int(behavior["recovery_threshold"]),
                backoff_seconds=float(behavior["rate_limit_backoff_s"]),
            )
        return _default_cb


def get_default_client() -> ProviderClient:
    """Return the shared default `ProviderClient` backed by `get_circuit_breaker()`."""
    global _default_client
    cb = get_circuit_breaker()
    with _state_lock:
        if _default_client is None:
            _default_client = ProviderClient(circuit_breaker=cb)
        return _default_client
