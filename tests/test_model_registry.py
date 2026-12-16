"""Tests for config-driven model registry, live discovery, token bucket, and 429 circuit breaker."""

import http.client
import json
from pathlib import Path
import threading
import time

import pytest
import yaml

import agent_brain
import cancellation
import config
import model_registry
import runner
import server


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _fake_resp(content: str = "ok", tool_calls=None, prompt_tokens: int = 10, completion_tokens: int = 5):
    msg = type("Msg", (), {"role": "assistant", "content": content, "tool_calls": tool_calls})()
    choice = type("Choice", (), {"message": msg})()
    usage = type("Usage", (), {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens})()
    return type("Resp", (), {"choices": [choice], "usage": usage})()


def _fake_tool_call(cid: str, name: str, arguments: str):
    fn = type("Fn", (), {"name": name, "arguments": arguments})()
    return type("Call", (), {"id": cid, "type": "function", "function": fn})()


@pytest.fixture(autouse=True)
def _reset_registry_state():
    model_registry.reset_registry()
    yield
    model_registry.reset_registry()


def test_startup_discovery_prunes_dead_models_and_keeps_live(monkeypatch):
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    snap = model_registry.refresh_models("gsk_test", "http://localhost:11434")
    assert snap["fast"][0] == "openai/gpt-oss-20b"
    assert snap["fast"][-1] == "ollama:llama3.2:3b"
    assert "llama-3.1-8b-instant" not in snap["fast"]


def test_circuit_breaker_429_degrades_to_ollama_and_recovers_after_3_successes():
    cb = model_registry.CircuitBreaker(recovery_threshold=3)
    cb.record_rate_limit("fast")
    assert cb.prefer_local("fast") is True
    cb.record_cloud_success("fast")
    cb.record_cloud_success("fast")
    assert cb.prefer_local("fast") is True   # hysteresis holds until 3rd success
    cb.record_cloud_success("fast")
    assert cb.prefer_local("fast") is False


def test_models_yaml_structure_and_zero_hardcoded_model_ids():
    root = Path(__file__).resolve().parents[1]
    data = yaml.safe_load((root / "models.yaml").read_text(encoding="utf-8"))
    assert set(data["aliases"].keys()) >= {"stt", "fast", "reasoning"}
    assert data["behavior"]["health_check_on_startup"] is True
    assert set(data["behavior"]["fallback_on"]) >= {"timeout", "429", "5xx", "malformed_json"}
    # Never configure thinking model qwen3.5:4b in real-time fallback aliases
    all_cands = [c for vals in data["aliases"].values() for c in vals]
    assert all("qwen3.5:4b" not in c for c in all_cands)

    forbidden_ids = [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "llama-3.1-8b-instant",
        "llama-3.3-70b-versatile",
        "qwen/qwen3.8-27b",
        "whisper-large-v3-turbo",
        "llama3.2:3b",
        "llama3.1",
        "qwen3.5:4b",
    ]
    for fname in ("config.py", "model_registry.py", "agent_brain.py", "runner.py", "server.py"):
        src = (root / fname).read_text(encoding="utf-8")
        for mid in forbidden_ids:
            assert mid not in src, f"Hardcoded model ID {mid!r} found in {fname}"


def test_429_tries_next_cloud_model_and_skips_backed_off_model(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b", "llama-3.1-8b-instant"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    calls = []
    notices = []

    class _FakeClient:
        def __init__(self, api_key, base_url, timeout):
            self.base_url = base_url

        class chat:
            pass

        def _make_chat(self):
            base_url = self.base_url

            class _Comp:
                @staticmethod
                def create(**kwargs):
                    calls.append((base_url, kwargs))
                    if kwargs["model"] == "openai/gpt-oss-20b":
                        err = RuntimeError("Error code: 429 - rate_limit_exceeded")
                        err.status_code = 429
                        raise err
                    return _fake_resp(f"handled by {kwargs['model']}")

            return type("Chat", (), {"completions": _Comp})()

    def client_factory(api_key, base_url, timeout):
        c = _FakeClient(api_key, base_url, timeout)
        c.chat = c._make_chat()
        return c

    cb = model_registry.CircuitBreaker(recovery_threshold=3, backoff_seconds=5.0, clock=clock, on_local_fallback=notices.append)
    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        circuit_breaker=cb,
        client_factory=client_factory,
        clock=clock,
    )

    msg1, backend1, _ = pc.complete("fast", [{"role": "user", "content": "hi"}], tools=[])
    assert isinstance(msg1, dict)
    assert msg1["content"] == "handled by llama-3.1-8b-instant"
    assert backend1 == "groq/llama-3.1-8b-instant"
    assert notices == []  # next cloud model succeeded, no local fallback notice
    assert cb.prefer_local("fast") is False
    assert "tools" not in calls[0][1]

    # Within 5s backoff, primary 429'd model is skipped directly to second cloud model
    clock.advance(1.0)
    calls.clear()
    msg2, _, _ = pc.complete("fast", [{"role": "user", "content": "hi again"}], tools=[])
    assert msg2["content"] == "handled by llama-3.1-8b-instant"
    assert [c[1]["model"] for c in calls] == ["llama-3.1-8b-instant"]


def test_429_all_cloud_exhausted_falls_back_to_ollama_with_num_ctx_4096_tool_cap_and_hysteresis(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    cloud_ok = {"enabled": False}
    calls = []
    notices = []

    def client_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                calls.append((base_url, kwargs))
                if "groq.com" in base_url:
                    if not cloud_ok["enabled"]:
                        err = RuntimeError("429 Too Many Requests")
                        err.status_code = 429
                        raise err
                    return _fake_resp("cloud ok")
                return _fake_resp("local ok")

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    cb = model_registry.CircuitBreaker(recovery_threshold=3, backoff_seconds=5.0, clock=clock, on_local_fallback=notices.append)
    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        circuit_breaker=cb,
        client_factory=client_factory,
        clock=clock,
    )

    tools_20 = [{"type": "function", "function": {"name": f"t_{i}"}} for i in range(20)]
    msg, backend, usage = pc.complete("fast", [{"role": "user", "content": "open app"}], tools=tools_20)
    assert msg["content"] == "local ok"
    assert backend == "ollama/llama3.2:3b"
    assert usage == {"prompt_tokens": 10, "completion_tokens": 5}
    assert len(notices) == 1
    assert "local" in notices[0].lower()
    assert cb.prefer_local("fast") is True

    # Verify RTX 3050 num_ctx=4096 and <= 12 tool cap on Ollama call
    ollama_call_kwargs = calls[-1][1]
    assert ollama_call_kwargs["extra_body"] == {"options": {"num_ctx": 4096}}
    assert len(ollama_call_kwargs["tools"]) == 12

    # During 5s backoff: goes straight to Ollama without calling Groq or repeating notice
    calls.clear()
    clock.advance(2.0)
    msg2, backend2, _ = pc.complete("fast", [{"role": "user", "content": "again"}], tools=[])
    assert backend2 == "ollama/llama3.2:3b"
    assert all("groq.com" not in url for url, _ in calls)
    assert len(notices) == 1

    # After 5s backoff expires, 2 successes keep prefer_local=True, then a 429 resets count without re-announcing
    clock.advance(4.0)
    cloud_ok["enabled"] = True
    pc.complete("fast", [{"role": "user", "content": "probe 1"}], tools=[])
    assert cb.prefer_local("fast") is True
    pc.complete("fast", [{"role": "user", "content": "probe 2"}], tools=[])
    assert cb.prefer_local("fast") is True

    cloud_ok["enabled"] = False
    pc.complete("fast", [{"role": "user", "content": "probe fail"}], tools=[])
    assert cb.prefer_local("fast") is True
    assert len(notices) == 1  # never re-announced while still degraded

    # Advance past backoff and achieve 3 consecutive successes -> recovers silently
    clock.advance(6.0)
    cloud_ok["enabled"] = True
    pc.complete("fast", [{"role": "user", "content": "rec 1"}], tools=[])
    assert cb.prefer_local("fast") is True
    pc.complete("fast", [{"role": "user", "content": "rec 2"}], tools=[])
    assert cb.prefer_local("fast") is True
    msg_rec, backend_rec, _ = pc.complete("fast", [{"role": "user", "content": "rec 3"}], tools=[])
    assert backend_rec == "groq/openai/gpt-oss-20b"
    assert cb.prefer_local("fast") is False
    assert len(notices) == 1


def test_token_bucket_short_circuits_over_budget_to_ollama(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    # Exhausted bucket: 1 req/min means next call must wait 60s (> 3s max wait) -> short-circuits!
    bucket = model_registry.TokenBucket(rpm=1.0, tpm=1000.0, clock=clock)
    assert bucket.acquire(tokens=10, max_wait=3.0) is True
    assert bucket.acquire(tokens=10, max_wait=3.0) is False

    seen_urls = []

    def client_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                seen_urls.append(base_url)
                return _fake_resp("ollama bypass")

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        buckets={"fast": bucket},
        client_factory=client_factory,
        clock=clock,
    )
    msg, backend, _ = pc.complete("fast", [{"role": "user", "content": "hi"}], tools=[])
    assert msg["content"] == "ollama bypass"
    assert backend == "ollama/llama3.2:3b"
    assert all("groq.com" not in u for u in seen_urls)


def test_typed_provider_errors_and_retries(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: set())
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    # 1. Timeout retries max_retries times then raises ProviderError("TIMEOUT")
    attempts = {"n": 0}

    def timeout_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                attempts["n"] += 1
                raise TimeoutError("request timed out")

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        client_factory=timeout_factory,
        clock=clock,
        retry_base_delay=0.0,
        max_retries=2,
    )
    with pytest.raises(model_registry.ProviderError) as exc_info:
        pc.complete("fast", [{"role": "user", "content": "hi"}], tools=[])
    assert exc_info.value.kind == "TIMEOUT"
    assert attempts["n"] == 3  # 1 initial + 2 retries

    # 2. Malformed tool call JSON raises ProviderError("MALFORMED")
    def malformed_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                return _fake_resp(tool_calls=[_fake_tool_call("c1", "desktop_open_app", "{not valid json")])

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    pc_bad = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        client_factory=malformed_factory,
        clock=clock,
        retry_base_delay=0.0,
    )
    with pytest.raises(model_registry.ProviderError) as exc_bad:
        pc_bad.complete("fast", [{"role": "user", "content": "hi"}], tools=[])
    assert exc_bad.value.kind == "MALFORMED"


def test_provider_client_respects_cancellation_token_during_retry(monkeypatch):
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    tok = cancellation.CancellationToken("cancel-retry")
    calls = []

    def fail_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                calls.append(base_url)
                raise RuntimeError("503 service unavailable")

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        client_factory=fail_factory,
        retry_base_delay=2.0,
        max_retries=2,
    )

    def cancel_soon():
        time.sleep(0.05)
        tok.cancel("user_stop")

    threading.Thread(target=cancel_soon, daemon=True).start()
    t0 = time.perf_counter()
    with pytest.raises(cancellation.CancelledError):
        pc.complete("fast", [{"role": "user", "content": "hi"}], tools=[], cancel_token=tok)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 300
    # Must abort immediately during retry wait without falling back to Ollama
    assert all("11434" not in u for u in calls)


def test_agent_brain_routes_fast_and_reasoning_via_provider_client(monkeypatch):
    seen = []

    class _SpyProvider(model_registry.ProviderClient):
        def complete(self, alias, messages, tools=None, cancel_token=None):
            seen.append((alias, tools, cancel_token))
            if alias == "fast" and not tools:
                return {"role": "assistant", "content": "1. Open app\n2. Reply"}, "groq/test-fast", {
                    "prompt_tokens": 5, "completion_tokens": 5
                }
            return {"role": "assistant", "content": f"done via {alias}"}, f"groq/test-{alias}", {
                "prompt_tokens": 10, "completion_tokens": 5
            }

    spy = _SpyProvider(groq_key="gsk_test", ollama_url="http://localhost:11434")
    monkeypatch.setattr(agent_brain, "get_provider_client", lambda: spy)
    monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_test")

    # Short single command -> "fast" alias, with active CancellationToken
    res_short = agent_brain.run_agent("open notepad", channel="api")
    assert res_short["summary"] == "done via fast"
    assert seen[-1][0] == "fast"
    assert isinstance(seen[-1][2], cancellation.CancellationToken)

    # Multi-step long command -> "fast" for _plan + "reasoning" for execute
    seen.clear()
    res_long = agent_brain.run_agent(
        "please analyze my open workspace files and summarize every single module carefully today",
        channel="api",
    )
    assert res_long["summary"] == "done via reasoning"
    assert [entry[0] for entry in seen] == ["fast", "reasoning"]
    assert all(isinstance(entry[2], cancellation.CancellationToken) for entry in seen)


def test_runner_startup_and_server_health_expose_snapshot(monkeypatch):
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    monkeypatch.delenv("OLLAMA_FLASH_ATTENTION", raising=False)
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)

    snap = runner.init_models()
    assert snap["fast"] == ["openai/gpt-oss-20b", "ollama:llama3.2:3b"]
    assert runner.os.environ.get("OLLAMA_FLASH_ATTENTION") == "1"
    assert runner.os.environ.get("OLLAMA_KV_CACHE_TYPE") == "q8_0"

    h = server.health()
    assert h["status"] == "ok"
    assert h["models"] == snap
    assert h["model_registry"]["aliases"] == snap
    assert "circuit_breaker" in h["model_registry"]


def test_agent_brain_chat_alias_kwarg_probe_and_voice_notice(monkeypatch):
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    spoken = []
    agent_brain.set_speak_hook("voice", spoken.append)

    try:
        def fail_cloud_then_ollama(api_key, base_url, timeout):
            class _Comp:
                @staticmethod
                def create(**kwargs):
                    if "groq.com" in base_url:
                        err = RuntimeError("429 rate limited")
                        err.status_code = 429
                        raise err
                    return _fake_resp("local fallback reply")

            return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

        cb = model_registry.get_circuit_breaker()
        pc = model_registry.ProviderClient(
            groq_key="gsk_test",
            ollama_url="http://localhost:11434",
            circuit_breaker=cb,
            client_factory=fail_cloud_then_ollama,
        )
        monkeypatch.setattr(model_registry, "_default_client", pc)
        monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
        monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_test")

        tok = cancellation.CancellationToken("direct-chat")
        msg, backend, _ = agent_brain._chat(
            None, "fast", [{"role": "user", "content": "hi"}], tools=[], alias="fast", cancel_token=tok
        )
        assert msg.content == "local fallback reply"
        assert backend == "ollama/llama3.2:3b"
        assert spoken == ["Switching to local mode"]

        # Second call via tool_selection_probe stays local and does NOT repeat voice notice
        probe = agent_brain.tool_selection_probe("open notepad")
        assert probe["ok"] is True
        assert probe["backend"] == "ollama/llama3.2:3b"
        assert spoken == ["Switching to local mode"]
    finally:
        agent_brain.clear_speak_hook("voice")


def test_llm_provider_overrides_openai_auto_and_ollama(monkeypatch):
    # 1. Explicit LLM_PROVIDER="openai" with valid key must bypass model_registry even if GROQ_API_KEY is set
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-real-test-key-123456")
    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_also_present")
    monkeypatch.setattr(config, "LLM_MODEL", "gpt-4o")
    assert agent_brain._use_model_registry() is False
    assert agent_brain.active_backend_label() == "openai/gpt-4o"
    assert "groq.com" not in str(agent_brain._primary_client().base_url or "")

    # 2. LLM_PROVIDER="auto" with only valid OPENAI_API_KEY (no GROQ_API_KEY) must use OpenAI
    monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    assert agent_brain._use_model_registry() is False
    assert agent_brain.active_backend_label() == "openai/gpt-4o"
    assert "groq.com" not in str(agent_brain._primary_client().base_url or "")

    # 3. LLM_PROVIDER="ollama" must skip Groq cloud completely even when GROQ_API_KEY is set
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_also_present", "http://localhost:11434")

    monkeypatch.setattr(config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_also_present")
    seen_urls = []

    def fake_factory(api_key, base_url, timeout):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                seen_urls.append((base_url, kwargs))
                return _fake_resp("ollama-only ok")

        return type("C", (), {"base_url": base_url, "chat": type("Chat", (), {"completions": _Comp})()})()

    pc = model_registry.ProviderClient(client_factory=fake_factory)
    monkeypatch.setattr(model_registry, "_default_client", pc)

    assert agent_brain.active_backend_label() == "ollama/llama3.2:3b"
    assert "11434" in str(agent_brain._primary_client().base_url or "")
    res = agent_brain.run_agent("open notepad", channel="api")
    assert res["summary"] == "ollama-only ok"
    assert res["backend"] == "ollama/llama3.2:3b"
    assert seen_urls and all("groq.com" not in url and "11434" in url for url, _ in seen_urls)
    assert seen_urls[0][1]["extra_body"] == {"options": {"num_ctx": 4096}}


def test_provider_client_pools_clients_and_closes(monkeypatch):
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b", "openai/gpt-oss-120b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: {"llama3.2:3b"})
    model_registry.refresh_models("gsk_test", "http://localhost:11434")

    created = []
    closed = []

    def tracking_factory(api_key, base_url, timeout):
        idx = len(created) + 1
        created.append((api_key, base_url, timeout))

        class _Comp:
            @staticmethod
            def create(**kwargs):
                return _fake_resp(f"resp-{idx}")

        class _Pooled:
            def __init__(self):
                self.base_url = base_url
                self.chat = type("Chat", (), {"completions": _Comp})()

            def close(self):
                closed.append(idx)

        return _Pooled()

    pc = model_registry.ProviderClient(
        groq_key="gsk_test",
        ollama_url="http://localhost:11434",
        client_factory=tracking_factory,
    )

    # Repeated calls with same alias reuse the same pooled client
    pc.complete("fast", [{"role": "user", "content": "one"}], tools=[])
    pc.complete("fast", [{"role": "user", "content": "two"}], tools=[])
    assert len(created) == 1

    # Different timeout ("reasoning" 20s vs "fast" 8s) creates a distinct pooled entry
    pc.complete("reasoning", [{"role": "user", "content": "three"}], tools=[])
    assert len(created) == 2

    # close() closes all pooled clients and clears cache
    pc.close()
    assert closed == [1, 2]
    pc.complete("fast", [{"role": "user", "content": "four"}], tools=[])
    assert len(created) == 3


def test_discovery_handles_http_exception_and_health_stays_consistent(monkeypatch):
    def raise_bad_status(*args, **kwargs):
        raise http.client.BadStatusLine("corrupt status line")

    monkeypatch.setattr(model_registry.urllib.request, "urlopen", raise_bad_status)
    assert model_registry._fetch_groq_models("gsk_test") == set()
    assert model_registry._fetch_ollama_models("http://localhost:11434") == set()

    def raise_incomplete(*args, **kwargs):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(model_registry.urllib.request, "urlopen", raise_incomplete)
    assert model_registry._fetch_groq_models("gsk_test") == set()
    assert model_registry._fetch_ollama_models("http://localhost:11434") == set()

    # /health without prior runner.init_models() stays consistent between top-level and model_registry
    ollama_state = {"models": {"llama3.2:3b"}}
    monkeypatch.setattr(model_registry, "_fetch_groq_models", lambda k: {"openai/gpt-oss-20b"})
    monkeypatch.setattr(model_registry, "_fetch_ollama_models", lambda u: set(ollama_state["models"]))

    h_unrefreshed = server.health()
    assert h_unrefreshed["ollama_online"] is True
    assert h_unrefreshed["model_registry"]["ollama_online"] is True
    assert h_unrefreshed["ollama_models"] == ["llama3.2:3b"]
    assert h_unrefreshed["model_registry"]["ollama_models"] == ["llama3.2:3b"]

    # After refresh_models(), if Ollama goes offline, /health updates both top-level and model_registry consistently
    model_registry.refresh_models("gsk_test", "http://localhost:11434")
    ollama_state["models"] = set()
    h_down = server.health()
    assert h_down["ollama_online"] is False
    assert h_down["model_registry"]["ollama_online"] is False
    assert h_down["ollama_models"] == []
    assert h_down["model_registry"]["ollama_models"] == []
    assert "ollama:llama3.2:3b" not in h_down["models"]["fast"]

    # If Ollama comes back online, /health restores live consistency
    ollama_state["models"] = {"llama3.2:3b"}
    h_up = server.health()
    assert h_up["ollama_online"] is True
    assert h_up["model_registry"]["ollama_online"] is True
    assert "ollama:llama3.2:3b" in h_up["models"]["fast"]
