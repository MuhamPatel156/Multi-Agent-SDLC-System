"""Tests for multi-key Groq rate limiting, GroqProvider, and hybrid Azure+Groq routing."""

from __future__ import annotations

import io
import json
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from multi_agent_sdlc.agents.graphs import (
    build_judge_graph,
    build_main_manager_graph,
    build_worker_graph,
)
from multi_agent_sdlc.agents.groq_provider import (
    GroqKeyRateLimiter,
    GroqProvider,
    clear_shared_groq_limiters,
)
from multi_agent_sdlc.agents.provider import (
    HybridRoutedProvider,
    MockProvider,
    ModelGateway,
    describe_agent_routing,
    get_provider,
)
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.validation.semantic import AISemanticEvaluator


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def test_settings_parses_and_deduplicates_groq_keys() -> None:
    cfg = Settings(
        _env_file=None,
        groq_api_keys=" gsk_key_a , gsk_key_b , gsk_key_a ",
        groq_api_key_1="gsk_key_b",
        groq_api_key_2="gsk_key_c",
        groq_api_key_3="gsk_key_d",
        groq_api_key="gsk_key_e",
    )
    assert cfg.parsed_groq_api_keys() == [
        "gsk_key_a",
        "gsk_key_b",
        "gsk_key_c",
        "gsk_key_d",
        "gsk_key_e",
    ]


def test_groq_rate_limiter_rotates_keys_and_waits_for_remaining_minute() -> None:
    clock = _FakeClock(start=1000.0)
    keys = ["gsk_secret_1", "gsk_secret_2", "gsk_secret_3", "gsk_secret_4"]
    limiter = GroqKeyRateLimiter(
        keys,
        requests_per_minute=2,
        window_seconds=60.0,
        max_wait_seconds=90.0,
        clock=clock.now,
        sleep_fn=clock.sleep,
    )

    # First 8 calls (4 keys * 2 RPM) succeed immediately in round-robin order.
    picked = [limiter.acquire()[0] for _ in range(8)]
    assert picked == [0, 1, 2, 3, 0, 1, 2, 3]
    assert clock.sleeps == []

    # Advance 18 seconds into the 60s window; 9th call MUST wait ~42s until earliest slot resets.
    clock.t += 18.0
    idx, key = limiter.acquire()
    assert idx == 0 and key == "gsk_secret_1"
    assert len(clock.sleeps) == 1
    assert abs(clock.sleeps[0] - 42.0) < 0.01

    # stats() MUST NEVER expose raw API keys or prefixes.
    stats_json = json.dumps(limiter.stats())
    for k in keys:
        assert k not in stats_json
    assert limiter.stats()["key_count"] == 4
    assert limiter.stats()["total_waits"] == 1


def test_groq_rate_limiter_429_cooldown_rotates_to_healthy_key() -> None:
    clock = _FakeClock(start=500.0)
    limiter = GroqKeyRateLimiter(
        ["gsk_one", "gsk_two", "gsk_three"],
        requests_per_minute=10,
        window_seconds=60.0,
        clock=clock.now,
        sleep_fn=clock.sleep,
    )
    i1, _ = limiter.acquire()
    assert i1 == 0
    limiter.record_rate_limit(i1, retry_after_seconds=30.0)
    # Next 2 calls skip key 0 completely without sleeping!
    i2, _ = limiter.acquire()
    i3, _ = limiter.acquire()
    assert {i2, i3} == {1, 2}
    assert clock.sleeps == []


def test_groq_rate_limiter_tpm_enforcement_waits_for_window() -> None:
    clock = _FakeClock(start=200.0)
    limiter = GroqKeyRateLimiter(
        ["gsk_tpm_only"],
        requests_per_minute=60,
        tokens_per_minute=1000,
        window_seconds=60.0,
        max_wait_seconds=90.0,
        clock=clock.now,
        sleep_fn=clock.sleep,
    )
    idx, _ = limiter.acquire(estimated_tokens=600)
    limiter.record_usage(idx, 900)
    clock.t += 20.0
    # Needs 500 more tokens -> exceeds 1000 TPM -> waits remaining 40s.
    limiter.acquire(estimated_tokens=500)
    assert len(clock.sleeps) == 1
    assert abs(clock.sleeps[0] - 40.0) < 0.01


def test_groq_rate_limiter_exceeds_max_wait_raises() -> None:
    clock = _FakeClock(start=0.0)
    limiter = GroqKeyRateLimiter(
        ["gsk_only"],
        requests_per_minute=1,
        window_seconds=60.0,
        max_wait_seconds=10.0,
        clock=clock.now,
        sleep_fn=clock.sleep,
    )
    limiter.acquire()
    with pytest.raises(RuntimeError, match="max_wait_seconds"):
        limiter.acquire()


def test_groq_provider_strips_think_rotates_on_429_and_falls_back_model() -> None:
    clock = _FakeClock(start=0.0)
    limiter = GroqKeyRateLimiter(
        ["gsk_alpha_123456", "gsk_beta_123456"],
        requests_per_minute=30,
        clock=clock.now,
        sleep_fn=clock.sleep,
    )
    provider = GroqProvider(
        limiter=limiter,
        model="openai/gpt-oss-120b",
        fallback_models=["qwen/qwen3.8-27b"],
    )

    valid_req_payload = {
        "requirements": [
            {
                "id": "REQ-001",
                "statement": "Users can sign in securely.",
                "source": "Project brief",
                "acceptance_criteria": ["Login succeeds with valid password."],
                "verification_method": "TEST",
            }
        ],
        "evidence": [{"type": "source", "ref": "project.description"}],
    }
    seen_models: list[str] = []
    seen_auth: list[str] = []
    call_count = 0

    def _fake_urlopen(req, timeout=150.0):
        nonlocal call_count
        call_count += 1
        body = json.loads(req.data)
        seen_models.append(body["model"])
        seen_auth.append(req.get_header("Authorization"))
        if call_count == 1:
            # First key hits 429 -> should rotate to second key.
            raise HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                {"Retry-After": "15"},
                io.BytesIO(b'{"error": {"message": "rate limit reached"}}'),
            )
        if call_count == 2:
            # Primary coding model unavailable -> should fall back to qwen/qwen3.8-27b.
            raise HTTPError(
                req.full_url,
                404,
                "Not Found",
                {},
                io.BytesIO(b'{"error": {"code": "model_not_found"}}'),
            )
        content = (
            "<think>reasoning step</think>\n```json\n" + json.dumps(valid_req_payload) + "\n```"
        )
        return _FakeHTTPResponse(
            {
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80},
            }
        )

    with patch("multi_agent_sdlc.agents.groq_provider.urlopen", side_effect=_fake_urlopen):
        out = provider.generate_requirements("Build auth portal", "Elicit requirements")

    assert out["provider"] == "groq"
    assert out["requirements"][0]["id"] == "REQ-001"
    assert seen_auth[0] == "Bearer gsk_alpha_123456"
    assert seen_auth[1] == "Bearer gsk_beta_123456"
    assert seen_models == [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
    ]
    assert provider.last_usage is not None
    assert provider.last_usage["provider"] == "groq"
    assert provider.last_usage["model"] == "qwen/qwen3.8-27b"


def test_groq_provider_redacts_secrets_in_errors() -> None:
    limiter = GroqKeyRateLimiter(["gsk_super_secret_key_value"])
    provider = GroqProvider(limiter=limiter, model="qwen/qwen3.8-27b", max_retries=0)

    def _fake_urlopen(req, timeout=150.0):
        raise HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b"Invalid api_key=gsk_super_secret_key_value Bearer gsk_other_secret"),
        )

    with patch("multi_agent_sdlc.agents.groq_provider.urlopen", side_effect=_fake_urlopen):
        with pytest.raises(RuntimeError) as exc_info:
            provider.generate_requirements("obj", "title")
    msg = str(exc_info.value)
    assert "gsk_super_secret_key_value" not in msg
    assert "gsk_other_secret" not in msg
    assert "[REDACTED]" in msg


class _RecordingProvider(MockProvider):
    def __init__(self, label: str, model: str) -> None:
        super().__init__()
        self.name = label
        self.model = model
        self.calls: list[tuple[str, str]] = []

    def _mark(self, method: str, detail: str = "") -> None:
        self.calls.append((method, detail))
        self.last_usage = {
            "provider": self.name,
            "model": self.model,
            "input_tokens": 10,
            "output_tokens": 5,
            "latency_ms": 1,
            "cost_usd": None,
        }

    def generate_requirements(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_requirements(objective, task_title, context=context)
        self._mark("generate_requirements", task_title)
        return out

    def generate_planning(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_planning(objective, task_title, context=context)
        self._mark("generate_planning", task_title)
        return out

    def generate_system_design(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_system_design(objective, task_title, context=context)
        self._mark("generate_system_design", task_title)
        return out

    def generate_development(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_development(objective, task_title, context=context)
        self._mark("generate_development", task_title)
        return out

    def generate_testing(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_testing(objective, task_title, context=context)
        self._mark("generate_testing", task_title)
        return out

    def generate_deployment(
        self, objective: str, task_title: str, context: dict | None = None
    ) -> dict:
        out = super().generate_deployment(objective, task_title, context=context)
        self._mark("generate_deployment", task_title)
        return out

    def evaluate_semantic(self, department_code: str, payload: dict) -> dict:
        out = super().evaluate_semantic(department_code, payload)
        self._mark("evaluate_semantic", department_code)
        return out

    def analyse_dispute(
        self,
        evidence: list[dict],
        dependencies: dict[str, list[str]],
        findings: list[dict] | None = None,
    ) -> dict:
        out = super().analyse_dispute(evidence, dependencies, findings=findings)
        self._mark("analyse_dispute", "judge")
        return out


def test_hybrid_router_matches_exact_agent_model_matrix() -> None:
    azure = _RecordingProvider("openai", "gpt-6-luna")
    groq_qwen = _RecordingProvider("groq", "qwen/qwen3.8-27b")
    groq_code = _RecordingProvider("groq", "openai/gpt-oss-120b")
    router = HybridRoutedProvider(
        azure_provider=azure,
        groq_default_provider=groq_qwen,
        groq_coding_provider=groq_code,
    )

    # 1. Main Manager is pure Python deterministic (0 LLM calls).
    mm = build_main_manager_graph().invoke(
        {
            "stage_approved": True,
            "validation_passed": True,
            "all_tasks_accepted": True,
            "human_approvals_present": True,
            "tasks_count": 2,
        }
    )
    assert mm["decision"]["transition_permitted"] is True
    assert azure.calls == [] and groq_qwen.calls == [] and groq_code.calls == []

    # 2. Judge Agent -> Azure GPT-6 Luna
    judge_gw = ModelGateway(provider=router, max_calls=1)
    build_judge_graph(model_gateway=judge_gw).invoke(
        {"evidence": [], "dependencies": {"t1": []}, "findings": []}
    )
    assert azure.calls[-1] == ("analyse_dispute", "judge")
    assert router.last_usage is not None and router.last_usage["model"] == "gpt-6-luna"

    # 3. All 6 Department Managers (semantic evaluation) -> Azure GPT-6 Luna
    for dept in (
        "REQUIREMENTS",
        "PLANNING",
        "SYSTEM_DESIGN",
        "DEVELOPMENT",
        "TESTING",
        "DEPLOYMENT",
    ):
        evaluator = AISemanticEvaluator(gateway=ModelGateway(provider=router, max_calls=1))
        evaluator.evaluate(dept, {"summary": f"{dept} check"})
        assert azure.calls[-1] == ("evaluate_semantic", dept)

    # 4. Requirements / Planning / Testing / Deployment workers -> Groq Qwen 3.8 27B
    router.generate_requirements("obj", "Elicit requirements")
    assert groq_qwen.calls[-1][0] == "generate_requirements"
    router.generate_planning("obj", "Estimate schedule")
    assert groq_qwen.calls[-1][0] == "generate_planning"
    router.generate_testing("obj", "Functional tests")
    assert groq_qwen.calls[-1][0] == "generate_testing"
    router.generate_deployment("obj", "CI/CD plan")
    assert groq_qwen.calls[-1][0] == "generate_deployment"

    # 5. System Design split: Architecture -> Azure Luna; Data/API -> Groq Qwen
    arch_graph = build_worker_graph(model_gateway=ModelGateway(provider=router, max_calls=1))
    arch_out = arch_graph.invoke(
        {
            "task": {
                "id": "sd-arch",
                "department_code": "SYSTEM_DESIGN",
                "assigned_role": "system_design_worker_architecture",
                "title": "Define architecture and technology decisions",
                "objective": "Design a scalable e-commerce storefront.",
            }
        },
        config={"configurable": {"thread_id": "sd-arch-1"}},
    )
    assert arch_out["valid"] is True
    assert azure.calls[-1][0] == "generate_system_design"
    assert arch_out["telemetry"]["model"] == "gpt-6-luna"

    data_graph = build_worker_graph(model_gateway=ModelGateway(provider=router, max_calls=1))
    data_out = data_graph.invoke(
        {
            "task": {
                "id": "sd-data",
                "department_code": "SYSTEM_DESIGN",
                "assigned_role": "system_design_worker_data",
                "title": "Design database and data architecture",
                "objective": "Design normalized tables for products and orders.",
            }
        },
        config={"configurable": {"thread_id": "sd-data-1"}},
    )
    assert data_out["valid"] is True
    assert groq_qwen.calls[-1][0] == "generate_system_design"
    assert data_out["telemetry"]["model"] == "qwen/qwen3.8-27b"

    # 6. Development Workers -> Groq best coding model (openai/gpt-oss-120b)
    router.generate_development("Build full storefront", "Prepare backend implementation proposal")
    assert groq_code.calls[-1][0] == "generate_development"
    assert router.last_usage["model"] == "openai/gpt-oss-120b"


def test_get_provider_hybrid_and_describe_routing_no_secrets() -> None:
    clear_shared_groq_limiters()
    cfg = Settings(
        _env_file=None,
        llm_provider="hybrid",
        openai_api_key="sk-azure-secret-value",
        openai_model="gpt-6-luna",
        openai_endpoint="https://azure.example/openai/v1",
        groq_api_keys="gsk_111111,gsk_222222,gsk_333333",
        groq_model_default="qwen/qwen3.8-27b",
        groq_model_coding="openai/gpt-oss-120b",
        groq_rpm_per_key=20,
    )
    provider = get_provider(cfg)
    assert isinstance(provider, HybridRoutedProvider)
    assert isinstance(provider.groq_default_provider, GroqProvider)
    assert isinstance(provider.groq_coding_provider, GroqProvider)
    # Default & coding share the EXACT same limiter so key quotas are coordinated!
    assert provider.groq_default_provider.limiter is provider.groq_coding_provider.limiter

    desc = describe_agent_routing(cfg)
    blob = json.dumps(desc)
    assert "sk-azure-secret-value" not in blob
    assert "gsk_111111" not in blob
    assert desc["groq_key_count"] == 3
    assert desc["groq_model_default"] == "qwen/qwen3.8-27b"
    assert desc["groq_model_coding"] == "openai/gpt-oss-120b"
    assert len(desc["routing_matrix"]) == 10

    # Missing Groq keys fails closed clearly (ignore local .env).
    bad_cfg = Settings(
        _env_file=None,
        llm_provider="hybrid",
        openai_api_key="sk-azure-secret-value",
        openai_model="gpt-6-luna",
        openai_endpoint="https://azure.example/openai/v1",
    )
    with pytest.raises(ValueError, match="Groq API key"):
        get_provider(bad_cfg)


def test_gemini_fallback_provider_switches_to_groq_and_hf_when_busy() -> None:
    from multi_agent_sdlc.agents.provider import FallbackModelProvider

    class _BusyProvider(_RecordingProvider):
        def generate_requirements(
            self, objective: str, task_title: str, context: dict | None = None
        ) -> dict:
            raise RuntimeError(
                "gemini HTTP 503 (gemini-3.5-flash): This model is currently experiencing "
                "high demand (UNAVAILABLE)"
            )

    gemini_busy = _BusyProvider("gemini", "gemini-3.5-flash")
    groq_busy = _BusyProvider("groq", "openai/gpt-oss-120b")
    hf_ok = _RecordingProvider("huggingface", "Qwen/Qwen3-Coder-Next")

    chain = FallbackModelProvider(gemini_busy, [groq_busy, hf_ok])
    out = chain.generate_requirements("Build site", "Elicit requirements")
    assert out["provider"] == "huggingface"
    assert chain.last_usage is not None
    assert chain.last_usage["provider"] == "huggingface"
    assert hf_ok.calls[-1][0] == "generate_requirements"

    # Verify get_provider(llm_provider="gemini") wires Gemini -> Groq -> HF cleanly.
    clear_shared_groq_limiters()
    cfg = Settings(
        _env_file=None,
        llm_provider="gemini",
        gemini_api_key="AIzaFakeKeyValueForUnitTestOnly123",
        gemini_model_default="gemini-3.5-flash-lite",
        groq_api_keys="gsk_fallback_1",
        hf_token="hf_fallback_1",
    )
    built = get_provider(cfg)
    assert isinstance(built, FallbackModelProvider)
    assert built.primary.name == "gemini"
    assert [p.name for p in built.fallbacks] == ["groq", "huggingface"]
    desc = describe_agent_routing(cfg)
    assert desc["gemini_key_count"] == 1
    assert "fallback:" in desc["routing_matrix"][-1]["model"]
    assert "AIzaFakeKeyValueForUnitTestOnly123" not in json.dumps(desc)


def test_hybrid_best_of_breed_chains_fall_back_to_azure_gpt6_luna() -> None:
    class _AlwaysBusy(_RecordingProvider):
        def generate_requirements(self, objective, task_title, context=None):
            raise RuntimeError("429 quota exhausted")

        def generate_development(self, objective, task_title, context=None):
            raise RuntimeError("503 high demand UNAVAILABLE")

        def evaluate_semantic(self, department_code, payload):
            raise RuntimeError("503 overloaded")

    # Case 1: Both Gemini and Groq exhausted -> Requirements falls back to Azure gpt-6-luna!
    azure = _RecordingProvider("openai", "gpt-6-luna")
    gem_busy = _AlwaysBusy("gemini", "gemini-3.5-flash-lite")
    groq_busy = _AlwaysBusy("groq", "qwen/qwen3.8-27b")
    groq_code_busy = _AlwaysBusy("groq", "openai/gpt-oss-120b")
    router = HybridRoutedProvider(
        azure_provider=azure,
        groq_default_provider=groq_busy,
        groq_coding_provider=groq_code_busy,
        gemini_provider=gem_busy,
    )
    req_out = router.generate_requirements("Build app", "Elicit requirements")
    assert req_out["provider"] == "openai"
    assert router.last_usage is not None and router.last_usage["model"] == "gpt-6-luna"

    # Case 2: Both Groq coding and Gemini busy -> Development falls back to Azure gpt-6-luna!
    dev_out = router.generate_development("Build app", "Prepare frontend implementation proposal")
    assert dev_out["provider"] == "openai"
    assert router.last_usage["model"] == "gpt-6-luna"

    # Case 2b: Rework DEVELOPMENT automatically escalates to Azure gpt-6-luna!
    azure_rework = _RecordingProvider("openai", "gpt-6-luna")
    groq_ok = _RecordingProvider("groq", "openai/gpt-oss-120b")
    gem_ok_dev = _RecordingProvider("gemini", "gemini-3.5-flash-lite")
    router_rework = HybridRoutedProvider(
        azure_provider=azure_rework,
        groq_default_provider=groq_ok,
        groq_coding_provider=groq_ok,
        gemini_provider=gem_ok_dev,
    )
    first_pass = router_rework.generate_development("Build app", "Prepare backend")
    assert first_pass["provider"] == "groq"
    rework_pass = router_rework.generate_development(
        "Build app",
        "Prepare backend",
        context={"rework_context": {"latest_validation_findings": [{"check_id": "cors"}]}},
    )
    assert rework_pass["provider"] == "openai"
    assert router_rework.last_usage is not None
    assert router_rework.last_usage["model"] == "gpt-6-luna"

    # Case 3: When Azure is healthy, governance stays on Azure gpt-6-luna.
    router.evaluate_semantic("DEVELOPMENT", {"summary": "ok"})
    assert azure.calls[-1] == ("evaluate_semantic", "DEVELOPMENT")

    # Case 4: When Azure is busy, governance falls back to Gemini seamlessly.
    azure_busy = _AlwaysBusy("openai", "gpt-6-luna")
    gem_ok = _RecordingProvider("gemini", "gemini-3.5-flash-lite")
    router_gov_fb = HybridRoutedProvider(
        azure_provider=azure_busy,
        groq_default_provider=groq_busy,
        groq_coding_provider=groq_code_busy,
        gemini_provider=gem_ok,
    )
    sem_out = router_gov_fb.evaluate_semantic("DEVELOPMENT", {"summary": "ok"})
    assert sem_out["provider"] == "gemini"
    assert router_gov_fb.last_usage is not None
    assert router_gov_fb.last_usage["model"] == "gemini-3.5-flash-lite"

    # Case 5: get_provider(hybrid) with Gemini + Groq + Azure builds full chains.
    clear_shared_groq_limiters()
    cfg = Settings(
        _env_file=None,
        llm_provider="hybrid",
        openai_api_key="sk-azure-secret",
        openai_model="gpt-6-luna",
        openai_endpoint="https://azure.example/openai/v1",
        groq_api_keys="gsk_1,gsk_2",
        gemini_api_key="AIzaFakeKey123456",
    )
    built = get_provider(cfg)
    assert isinstance(built, HybridRoutedProvider)
    assert built.gemini_provider is not None
    matrix = {row["agent"]: row for row in describe_agent_routing(cfg)["routing_matrix"]}
    assert matrix["Requirement Workers"]["provider"] == "gemini"
    assert "gpt-6-luna" in matrix["Requirement Workers"]["model"]
    assert matrix["Development Workers"]["provider"] == "groq"
    assert "gemini-3.5-flash-lite" in matrix["Development Workers"]["model"]
    assert "gpt-6-luna" in matrix["Development Workers"]["model"]
    assert matrix["Judge Agent"]["provider"] == "azure"


def test_worker_graph_forwards_rework_context_and_escalates_dev_to_luna() -> None:
    azure_rw = _RecordingProvider("openai", "gpt-6-luna")
    groq_ok = _RecordingProvider("groq", "openai/gpt-oss-120b")
    router = HybridRoutedProvider(
        azure_provider=azure_rw,
        groq_default_provider=groq_ok,
        groq_coding_provider=groq_ok,
    )
    gw = ModelGateway(provider=router, max_calls=1)
    graph = build_worker_graph(model_gateway=gw)
    out = graph.invoke(
        {
            "task": {
                "id": "dev-rw-1",
                "department_code": "DEVELOPMENT",
                "assigned_role": "development_worker_backend",
                "title": "Prepare backend implementation proposal",
                "objective": "Fix CORS and missing /api/orders routes.",
                "rework_context": {
                    "latest_validation_findings": [
                        {"check_id": "backend_insecure_cors", "status": "FAIL"}
                    ]
                },
            }
        },
        config={"configurable": {"thread_id": "dev-rw-thread-1"}},
    )
    assert out["valid"] is True
    assert azure_rw.calls[-1][0] == "generate_development"
    assert out["telemetry"]["model"] == "gpt-6-luna"
    assert out["context"]["rework_context"]["latest_validation_findings"][0]["check_id"] == (
        "backend_insecure_cors"
    )


def test_gemini_provider_settings_routing_and_redaction() -> None:
    from multi_agent_sdlc.agents.groq_provider import _sanitize_groq_error

    clear_shared_groq_limiters()
    fake_key = "AIzaSyFakeGeminiKeyForUnitTest123456"
    assert fake_key not in _sanitize_groq_error(f"bad key={fake_key}")
    assert "[REDACTED]" in _sanitize_groq_error(f"bad key={fake_key}")

    cfg = Settings(
        _env_file=None,
        llm_provider="gemini",
        gemini_api_key=fake_key,
        gemini_api_keys=f" {fake_key} , AIzaSySecondFakeGeminiKey654321 ",
        gemini_model_default="gemini-2.5-flash",
        gemini_model_fallback_models="gemini-2.5-flash-lite",
        gemini_rpm_per_key=10,
    )
    assert cfg.parsed_gemini_api_keys() == [fake_key, "AIzaSySecondFakeGeminiKey654321"]
    provider = get_provider(cfg)
    assert isinstance(provider, GroqProvider)
    assert provider.name == "gemini"
    assert provider.model == "gemini-2.5-flash"
    assert provider.fallback_models == ["gemini-2.5-flash-lite"]
    assert provider.endpoint == "https://generativelanguage.googleapis.com/v1beta/openai"

    desc = describe_agent_routing(cfg)
    blob = json.dumps(desc)
    assert fake_key not in blob
    assert desc["gemini_key_count"] == 2
    assert desc["gemini_model_default"] == "gemini-2.5-flash"
    assert desc["routing_matrix"][0]["provider"] == "python"
    assert all(row["provider"] == "gemini" for row in desc["routing_matrix"][1:])

    bad_cfg = Settings(_env_file=None, llm_provider="gemini")
    with pytest.raises(ValueError, match="Gemini API key"):
        get_provider(bad_cfg)
