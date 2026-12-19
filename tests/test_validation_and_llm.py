from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents import contracts
from multi_agent_sdlc.agents.base import (
    BaseAgent,
    build_worker_task_contract,
    register_default_tools,
)
from multi_agent_sdlc.agents.contracts import (
    DeploymentWorkerResult,
    DevelopmentWorkerResult,
    JudgeLLMAnalysis,
    PlanningWorkerResult,
    SemanticEvaluationResult,
    SystemDesignWorkerResult,
    WorkerResult,
)
from multi_agent_sdlc.agents.graphs import (
    build_judge_graph,
    build_main_manager_graph,
    build_manager_graph,
)
from multi_agent_sdlc.agents.provider import (
    MockProvider,
    ModelGateway,
    OpenAIProvider,
    get_provider,
    strict_json_schema,
)
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.domain.models import Actor, Department, TaskAttempt
from multi_agent_sdlc.domain.services import (
    authorize_rework_plan,
    create_project,
    create_rework_plan,
    review_judge_report,
    review_submission,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    submit_task,
    transition_stage,
)
from multi_agent_sdlc.orchestration.scheduler import claim_ready_tasks
from multi_agent_sdlc.security.tool_gateway import ToolGateway
from multi_agent_sdlc.storage.artifact_store import LocalArtifactStore
from multi_agent_sdlc.validation.semantic import AISemanticEvaluator
from multi_agent_sdlc.validation.service import validate_department


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_strict_json_schema_and_openai_provider_request_format() -> None:
    schema_spec = strict_json_schema(WorkerResult, "worker_requirements_result")
    assert schema_spec["type"] == "json_schema"
    assert schema_spec["name"] == "worker_requirements_result"
    assert schema_spec["strict"] is True
    root = schema_spec["schema"]
    assert root["additionalProperties"] is False
    assert set(root["required"]) >= {"requirements", "evidence"}
    for def_schema in root.get("$defs", {}).values():
        if def_schema.get("type") == "object" or "properties" in def_schema:
            assert def_schema["additionalProperties"] is False
            assert set(def_schema["required"]) == set(def_schema.get("properties", {}).keys())

    # Verify SemanticEvaluationResult, JudgeLLMAnalysis, DevelopmentWorkerResult normalize.
    for cls, name in (
        (DevelopmentWorkerResult, "dev_schema"),
        (SemanticEvaluationResult, "semantic_schema"),
        (JudgeLLMAnalysis, "judge_schema"),
    ):
        spec = strict_json_schema(cls, name)
        assert spec["strict"] is True
        assert spec["schema"]["additionalProperties"] is False

    provider = OpenAIProvider("sk-secret-key-1234567890", "gpt-6-luna", "https://ep.test/openai/v1")
    req = provider._request(
        {
            "model": "gpt-6-luna",
            "max_output_tokens": 2500,
            "temperature": 0.2,
            "text_format": schema_spec,
            "messages": [{"role": "user", "content": "test"}],
        }
    )
    assert isinstance(req.data, (bytes, bytearray))
    body = json.loads(req.data)
    assert body["temperature"] == 0.2
    assert body["max_output_tokens"] == 4096  # Reasoning-token headroom applied
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["strict"] is True


_FORBIDDEN_STRICT_KEYWORDS = frozenset(
    {
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "contentEncoding",
        "contentMediaType",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "contains",
        "minContains",
        "maxContains",
        "unevaluatedItems",
        "minProperties",
        "maxProperties",
        "patternProperties",
        "propertyNames",
        "unevaluatedProperties",
        "dependencies",
        "dependentRequired",
        "dependentSchemas",
        "not",
        "if",
        "then",
        "else",
        "default",
        "examples",
        "$schema",
        "$id",
        "readOnly",
        "writeOnly",
        "deprecated",
        "const",
        "oneOf",
        "allOf",
    }
)


def _walk_schema_nodes(node: object) -> list[dict]:
    nodes: list[dict] = []
    if isinstance(node, list):
        for item in node:
            nodes.extend(_walk_schema_nodes(item))
    elif isinstance(node, dict):
        nodes.append(node)
        for key, value in node.items():
            if key in {"properties", "$defs"} and isinstance(value, dict):
                for prop_val in value.values():
                    nodes.extend(_walk_schema_nodes(prop_val))
            else:
                nodes.extend(_walk_schema_nodes(value))
    return nodes


@pytest.mark.parametrize(
    ("contract_cls", "schema_name"),
    [
        (WorkerResult, "worker_requirements_result"),
        (PlanningWorkerResult, "worker_planning_result"),
        (SystemDesignWorkerResult, "worker_system_design_result"),
        (DevelopmentWorkerResult, "worker_development_result"),
        (contracts.TestingWorkerResult, "worker_testing_result"),
        (DeploymentWorkerResult, "worker_deployment_result"),
        (SemanticEvaluationResult, "semantic_evaluation_result"),
        (JudgeLLMAnalysis, "judge_llm_analysis"),
    ],
)
def test_strict_json_schema_all_8_contracts_are_openai_strict_compatible(
    contract_cls: type, schema_name: str
) -> None:
    spec = strict_json_schema(contract_cls, schema_name)
    assert spec["type"] == "json_schema"
    assert spec["name"] == schema_name
    assert spec["strict"] is True

    root = spec["schema"]
    assert root["type"] == "object"
    assert root["additionalProperties"] is False
    assert set(root["required"]) == set(root["properties"].keys())

    for node in _walk_schema_nodes(root):
        assert _FORBIDDEN_STRICT_KEYWORDS.isdisjoint(node.keys()), (
            f"{schema_name} has forbidden strict keywords: "
            f"{_FORBIDDEN_STRICT_KEYWORDS & set(node.keys())}"
        )
        if "$ref" in node:
            assert set(node.keys()) == {"$ref"}
        if node.get("type") == "object" or "properties" in node:
            assert node.get("additionalProperties") is False
            assert set(node.get("required", [])) == set(node.get("properties", {}).keys())

    if contract_cls is contracts.TestingWorkerResult:
        exec_prop = root["properties"]["execution_status"]
        assert exec_prop["enum"] == ["NOT_RUN"]
        assert "const" not in exec_prop
    elif contract_cls is DeploymentWorkerResult:
        assert root["properties"]["execution_status"]["enum"] == ["NOT_RUN"]
        rel_status = root["$defs"]["ReleaseCheckProposal"]["properties"]["status"]
        assert rel_status["enum"] == ["NOT_RUN"]
    elif contract_cls is PlanningWorkerResult:
        est_hours = root["$defs"]["EstimateItem"]["properties"]["effort_hours"]["description"]
        assert "exclusiveMinimum=0" in est_hours
        assert "maximum=100000" in est_hours
        risk_like = root["$defs"]["RiskItem"]["properties"]["likelihood"]["description"]
        assert "minimum=1" in risk_like
        assert "maximum=5" in risk_like
    elif contract_cls is WorkerResult:
        stmt_desc = root["$defs"]["RequirementItem"]["properties"]["statement"]["description"]
        assert "minLength=8" in stmt_desc
        assert "maxLength=4000" in stmt_desc
        assert "minItems=1" in root["properties"]["requirements"]["description"]


def test_openai_provider_enforces_stripped_bounds_locally_and_retries() -> None:
    provider = OpenAIProvider(
        "sk-live-secret-abcdef123456",
        "gpt-6-luna",
        "https://ep.test/openai/v1",
        max_retries=2,
    )
    bad_planning_payload = {
        "estimates": [{"work_item": "Core API", "effort_hours": 0, "confidence": 0.8}],
        "milestones": [{"name": "M1", "duration_days": 5}],
        "risks": [
            {
                "id": "RISK-1",
                "description": "Schedule slip risk on core API delivery",
                "likelihood": 9,
                "impact": 4,
                "mitigation": "Add buffer",
            }
        ],
        "dependencies": [],
        "feasibility": {"status": "FEASIBLE", "rationale": "Feasible within sprint"},
        "evidence": [{"type": "source", "ref": "project.description"}],
    }
    valid_planning_payload = {
        "estimates": [{"work_item": "Core API", "effort_hours": 16, "confidence": 0.8}],
        "milestones": [{"name": "M1", "duration_days": 5}],
        "risks": [
            {
                "id": "RISK-1",
                "description": "Schedule slip risk on core API delivery",
                "likelihood": 3,
                "impact": 4,
                "mitigation": "Add buffer",
            }
        ],
        "dependencies": [],
        "feasibility": {"status": "FEASIBLE", "rationale": "Feasible within sprint"},
        "evidence": [{"type": "source", "ref": "project.description"}],
    }
    responses = [
        _FakeHTTPResponse({"status": "completed", "output_text": json.dumps(bad_planning_payload)}),
        _FakeHTTPResponse(
            {"status": "completed", "output_text": json.dumps(valid_planning_payload)}
        ),
    ]
    with patch("multi_agent_sdlc.agents.provider.urlopen", side_effect=responses) as mock_open:
        result = provider.generate_planning("Build shop", "Plan task")

    assert mock_open.call_count == 2
    assert result["provider"] == "openai"
    assert result["estimates"][0]["effort_hours"] == 16

    req1_body = json.loads(mock_open.call_args_list[0].args[0].data)
    for node in _walk_schema_nodes(req1_body["text"]["format"]["schema"]):
        assert _FORBIDDEN_STRICT_KEYWORDS.isdisjoint(node.keys())

    req2_body = json.loads(mock_open.call_args_list[1].args[0].data)
    retry_prompt = req2_body["input"][-1]["content"]
    assert "effort_hours" in retry_prompt
    assert "likelihood" in retry_prompt

    # Local Pydantic validation still rejects non-NOT_RUN execution_status on TestingWorkerResult.
    bad_testing_payload = {
        "test_cases": [
            {
                "id": "TC-1",
                "category": "FUNCTIONAL",
                "requirement_ref": "REQ-1",
                "scenario": "Health endpoint returns ok",
                "expected_result": "200 OK",
                "defect_severity_if_failed": "MAJOR",
            }
        ],
        "execution_status": "PASS",
        "evidence": [{"type": "source", "ref": "project.description"}],
    }
    single_provider = OpenAIProvider(
        "sk-live-secret-abcdef123456",
        "gpt-6-luna",
        "https://ep.test/openai/v1",
        max_retries=0,
    )
    with patch(
        "multi_agent_sdlc.agents.provider.urlopen",
        return_value=_FakeHTTPResponse(
            {"status": "completed", "output_text": json.dumps(bad_testing_payload)}
        ),
    ):
        with pytest.raises(RuntimeError, match="execution_status"):
            single_provider.generate_testing("Build shop", "Testing task")


def test_openai_provider_retries_fence_stripping_usage_and_sanitized_errors() -> None:
    provider = OpenAIProvider(
        "sk-live-secret-abcdef123456",
        "gpt-6-luna",
        "https://ep.test/openai/v1",
        max_retries=2,
    )
    valid_payload = {
        "requirements": [
            {
                "id": "REQ-1",
                "statement": "System validates strict structured output",
                "source": "Project brief",
                "acceptance_criteria": ["Valid schema returned"],
                "verification_method": "TEST",
            }
        ],
        "evidence": [{"type": "source", "ref": "project.description"}],
    }

    # Attempt 1: incomplete max_output_tokens; Attempt 2: markdown fenced JSON -> succeeds.
    responses = [
        _FakeHTTPResponse(
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 100, "output_tokens": 50},
            }
        ),
        _FakeHTTPResponse(
            {
                "status": "completed",
                "output_text": f"```json\n{json.dumps(valid_payload)}\n```",
                "usage": {"input_tokens": 120, "output_tokens": 220},
            }
        ),
    ]
    with patch("multi_agent_sdlc.agents.provider.urlopen", side_effect=responses) as mock_open:
        result = provider.generate_requirements("Build shop", "Req task")

    assert mock_open.call_count == 2
    assert result["provider"] == "openai"
    assert result["requirements"][0]["id"] == "REQ-1"
    assert provider.last_usage is not None
    assert provider.last_usage["input_tokens"] == 120
    assert provider.last_usage["output_tokens"] == 220

    # HTTP 400 with unsupported temperature retries without temperature, then succeeds.
    err_400 = HTTPError(
        "https://ep.test/openai/v1/responses",
        400,
        "Bad Request",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b'{"error": "Unsupported parameter: temperature"}'),
    )
    with patch(
        "multi_agent_sdlc.agents.provider.urlopen",
        side_effect=[
            err_400,
            _FakeHTTPResponse({"status": "completed", "output_text": json.dumps(valid_payload)}),
        ],
    ) as mock_open2:
        res2 = provider.generate_requirements("Build shop", "Req task")
        assert res2["requirements"][0]["id"] == "REQ-1"
        second_body = json.loads(mock_open2.call_args_list[1].args[0].data)
        assert "temperature" not in second_body

    # HTTP 401/500 sanitizes Bearer / sk- keys in raised RuntimeError.
    err_401 = HTTPError(
        "https://ep.test/openai/v1/responses",
        401,
        "Unauthorized",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b"Invalid Bearer my-top-secret and sk-1234567890abcdef123456"),
    )
    with patch("multi_agent_sdlc.agents.provider.urlopen", side_effect=err_401):
        with pytest.raises(RuntimeError) as exc_info:
            provider.generate_requirements("Build shop", "Req task")
        msg = str(exc_info.value)
        assert "my-top-secret" not in msg
        assert "sk-1234567890abcdef123456" not in msg
        assert "[REDACTED]" in msg

    # Schema ValidationError retries with corrective user message and fails cleanly when exhausted.
    bad_json_resp = [
        _FakeHTTPResponse({"status": "completed", "output_text": '{"requirements": []}'}),
        _FakeHTTPResponse({"status": "completed", "output_text": '{"requirements": []}'}),
        _FakeHTTPResponse({"status": "completed", "output_text": '{"requirements": []}'}),
    ]
    with patch("multi_agent_sdlc.agents.provider.urlopen", side_effect=bad_json_resp):
        with pytest.raises(RuntimeError, match="structured validation failed"):
            provider.generate_requirements("Build shop", "Req task")


def test_model_gateway_provider_switching_and_budget_enforcement() -> None:
    mock_prov = get_provider(Settings(llm_provider="mock"))
    assert isinstance(mock_prov, MockProvider)

    oai_prov = get_provider(
        Settings(
            llm_provider="openai",
            openai_api_key="sk-test-123",
            openai_model="gpt-4o-mini",
            openai_endpoint="https://api.openai.com/v1",
        )
    )
    assert isinstance(oai_prov, OpenAIProvider)

    from multi_agent_sdlc.core.limits import MAX_REQUIREMENTS_CHARS

    gateway = ModelGateway(MockProvider(), max_calls=1, max_context_chars=200)
    with pytest.raises(ValueError, match="budget"):
        gateway.generate_requirements("x" * (MAX_REQUIREMENTS_CHARS + 1), "Title")
    with pytest.raises(ValueError, match="budget"):
        gateway.generate_requirements("Objective", "Title", context={"big": "a" * 300})

    out = gateway.generate_requirements("Track orders", "Req task")
    assert out["provider"] == "mock"
    assert gateway.last_usage is not None
    with pytest.raises(RuntimeError, match="budget exhausted"):
        gateway.generate_requirements("Track orders", "Second call")


def test_local_artifact_store_confinement_and_write_once(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    with pytest.raises(ValueError, match="escapes"):
        store.put("../outside.txt", b"bad")
    store.put("a/v1.txt", b"hello")
    store.put("a/v1.txt", b"hello")  # Identical content is idempotent.
    assert store.get("a/v1.txt") == b"hello"
    with pytest.raises(ValueError, match="immutable"):
        store.put("a/v1.txt", b"tampered")


def test_cross_stage_deterministic_validation_and_semantic_evaluator(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with (
        patch(
            "multi_agent_sdlc.domain.services.get_settings",
            return_value=Settings(artifact_root=art_root, llm_provider="mock"),
        ),
        patch(
            "multi_agent_sdlc.agents.base.get_settings",
            return_value=Settings(artifact_root=art_root, llm_provider="mock"),
        ),
    ):
        project, ids = create_project(
            db, "Traceability", "Build a fast seamless storefront with orders"
        )
        db.commit()

        # 1. REQUIREMENTS: semantic evaluator emits WARNING for vague "fast"/"seamless", still PASS.
        req_tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(req_tasks, ids["workers"], strict=True):
            out = MockProvider().generate_requirements(project.description, t.title)
            sub = submit_task(db, t.id, w, "Req", out)
            review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "OK")
        val_req = validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        db.commit()
        assert val_req.status == "PASS"
        assert any(
            f["check_id"] == "semantic_requirement_ambiguity" and f["status"] == "WARNING"
            for f in val_req.findings
        )
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # 2. PLANNING: DB TaskDependency cycle triggers CRITICAL planning_dependency_acyclic.
        plan = start_planning(db, project.id, ids["planning_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(plan["tasks"], plan["worker_ids"], strict=True):
            out = MockProvider().generate_planning(project.description, t.title)
            out["dependencies"] = [
                {"work_item": "TaskA", "depends_on": "TaskB"},
                {"work_item": "TaskB", "depends_on": "TaskA"},
            ]
            sub = submit_task(db, t.id, w, "Plan cycle", out)
            review_submission(db, sub.id, plan["manager_id"], "ACCEPT", "OK")
        val_plan_bad = validate_department(db, project.id, "PLANNING", ids["validator"])
        db.commit()
        assert val_plan_bad.status == "FAIL"
        assert any(
            f["check_id"] == "planning_dependency_acyclic" and f["severity"] == "CRITICAL"
            for f in val_plan_bad.findings
        )
        # Verify AI semantic does NOT override deterministic FAIL even if semantic passes.
        assert val_plan_bad.status == "FAIL"

        # Fix planning dependencies via governed rework -> PASS.
        rw_plan = create_rework_plan(
            db,
            project.id,
            ids["planning_manager"],
            [t.id for t in plan["tasks"]],
            {},
            evidence=[{"ref": "planning-cycle"}],
        )
        review_judge_report(db, rw_plan.id, ids["human_admin"], "APPROVE", "Fix cycle")
        authorize_rework_plan(db, rw_plan.id, ids["main_manager"])
        db.commit()
        for t, w in zip(plan["tasks"], plan["worker_ids"], strict=True):
            out = MockProvider().generate_planning(project.description, t.title)
            sub = submit_task(db, t.id, w, "Plan clean", out)
            review_submission(db, sub.id, plan["manager_id"], "ACCEPT", "OK")
        val_plan_ok = validate_department(db, project.id, "PLANNING", ids["validator"])
        db.commit()
        assert val_plan_ok.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # 3. SYSTEM_DESIGN: BaseAgent upstream APPROVED ArtifactVersion injection + unknown ref.
        sd = start_system_design(db, project.id, ids["system_design_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        sd_dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id, Department.department_code == "SYSTEM_DESIGN"
            )
        )
        assert sd_dept is not None
        claimed_sd = claim_ready_tasks(db, sd["worker_ids"][0], limit=1)
        db.commit()
        gateway = register_default_tools(ToolGateway(), db)
        worker0 = db.get(Actor, sd["worker_ids"][0])
        assert worker0 is not None
        contract = build_worker_task_contract(
            db, sd["tasks"][0], claimed_sd[0], sd_dept, worker0, gateway
        )
        assert len(contract["upstream_artifacts"]) >= 2
        assert all(
            a["department_code"] in {"REQUIREMENTS", "PLANNING"}
            for a in contract["upstream_artifacts"]
        )
        # Release claim cleanly by submitting with unknown REQ-999 ref first -> fails traceability.
        bad_sd = MockProvider().generate_system_design(
            project.description, sd["tasks"][0].title, context=contract
        )
        bad_sd["design_decisions"][0]["requirement_refs"] = ["REQ-999"]
        sub_sd_bad = submit_task(db, sd["tasks"][0].id, sd["worker_ids"][0], "Bad ref", bad_sd)
        review_submission(db, sub_sd_bad.id, sd["manager_id"], "ACCEPT", "OK")
        for t, w in zip(sd["tasks"][1:], sd["worker_ids"][1:], strict=True):
            out = MockProvider().generate_system_design(project.description, t.title)
            sub = submit_task(db, t.id, w, "SD", out)
            review_submission(db, sub.id, sd["manager_id"], "ACCEPT", "OK")
        val_sd_bad = validate_department(db, project.id, "SYSTEM_DESIGN", ids["validator"])
        db.commit()
        assert val_sd_bad.status == "FAIL"
        assert any(
            f["check_id"] == "system_design_requirement_traceability"
            and f["evidence_ref"].startswith("submission:")
            for f in val_sd_bad.findings
        )

        # Fix SD refs via rework using upstream contract -> PASS.
        rw_sd = create_rework_plan(
            db,
            project.id,
            ids["system_design_manager"],
            [sd["tasks"][0].id],
            {},
            evidence=[{"ref": "sd-traceability"}],
        )
        review_judge_report(db, rw_sd.id, ids["human_admin"], "APPROVE", "Fix SD ref")
        authorize_rework_plan(db, rw_sd.id, ids["main_manager"])
        db.commit()
        good_sd = MockProvider().generate_system_design(
            project.description, sd["tasks"][0].title, context=contract
        )
        sub_sd_ok = submit_task(db, sd["tasks"][0].id, sd["worker_ids"][0], "Good ref", good_sd)
        review_submission(db, sub_sd_ok.id, sd["manager_id"], "ACCEPT", "OK")
        val_sd_ok = validate_department(db, project.id, "SYSTEM_DESIGN", ids["validator"])
        db.commit()
        assert val_sd_ok.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # 4. DEVELOPMENT: secret scan CRITICAL finding + evidence_ref preserved.
        dev = start_development(db, project.id, ids["development_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for idx, (t, w) in enumerate(zip(dev["tasks"], dev["worker_ids"], strict=True)):
            out = MockProvider().generate_development(project.description, t.title)
            if idx == 0:
                out["proposed_changes"][0]["content"] += (
                    "\nSECRET = 'sk-abcdefghijklmnopqrstuvwx'\n"
                )
            sub = submit_task(db, t.id, w, "Dev", out)
            review_submission(db, sub.id, dev["manager_id"], "ACCEPT", "OK")
        val_dev_secret = validate_department(db, project.id, "DEVELOPMENT", ids["validator"])
        db.commit()
        assert val_dev_secret.status == "FAIL"
        secret_findings = [
            f for f in val_dev_secret.findings if f["check_id"] == "proposal_secret_scan"
        ]
        assert len(secret_findings) == 1
        assert secret_findings[0]["severity"] == "CRITICAL"
        assert ":path:" in secret_findings[0]["evidence_ref"]

        # Clean dev via rework -> PASS, then advance to TESTING.
        rw_dev = create_rework_plan(
            db,
            project.id,
            ids["development_manager"],
            [dev["tasks"][0].id],
            {},
            evidence=[{"ref": "dev-secret"}],
        )
        review_judge_report(db, rw_dev.id, ids["human_admin"], "APPROVE", "Remove secret")
        authorize_rework_plan(db, rw_dev.id, ids["main_manager"])
        db.commit()
        clean_0 = MockProvider().generate_development(project.description, dev["tasks"][0].title)
        sub_dev0 = submit_task(db, dev["tasks"][0].id, dev["worker_ids"][0], "Clean dev", clean_0)
        review_submission(db, sub_dev0.id, dev["manager_id"], "ACCEPT", "OK")
        val_dev_ok = validate_department(db, project.id, "DEVELOPMENT", ids["validator"])
        db.commit()
        assert val_dev_ok.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # 5. TESTING: unknown requirement_ref fails requirement_test_traceability.
        testing = start_testing(db, project.id, ids["testing_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for idx, (t, w) in enumerate(zip(testing["tasks"], testing["worker_ids"], strict=True)):
            out = MockProvider().generate_testing(project.description, t.title)
            if idx == 0:
                out["test_cases"][0]["requirement_ref"] = "REQ-UNKNOWN"
            sub = submit_task(db, t.id, w, "Test plan", out)
            review_submission(db, sub.id, testing["manager_id"], "ACCEPT", "OK")
        val_test_bad = validate_department(db, project.id, "TESTING", ids["validator"])
        db.commit()
        assert val_test_bad.status == "FAIL"
        assert any(f["check_id"] == "requirement_test_traceability" for f in val_test_bad.findings)


def test_ai_semantic_evaluator_mock_openai_and_fallback() -> None:
    # Mocked OpenAI semantic provider returns NEEDS_HUMAN_REVIEW without crashing.
    class _FakeOpenAISemantic:
        name = "openai"
        last_usage = {"provider": "openai", "model": "gpt-6-luna"}

        def evaluate_semantic(self, department_code: str, payload: dict) -> dict:
            return {
                "overall_status": "NEEDS_HUMAN_REVIEW",
                "summary": f"Review {department_code}",
                "findings": [
                    {
                        "check_id": "semantic_security_review",
                        "severity": "MINOR",
                        "status": "NEEDS_HUMAN_REVIEW",
                        "description": "Confirm auth token TTL with security lead.",
                        "evidence_ref": "department:DEVELOPMENT",
                    }
                ],
            }

    evaluator = AISemanticEvaluator(ModelGateway(_FakeOpenAISemantic(), max_calls=1))  # type: ignore[arg-type]
    findings = evaluator.evaluate("DEVELOPMENT", {"proposal_paths": ["backend/main.py"]})
    assert len(findings) == 1
    assert findings[0]["method"] == "ai_semantic"
    assert findings[0]["status"] == "NEEDS_HUMAN_REVIEW"

    # Provider error degrades gracefully to ai_semantic_unavailable NEEDS_HUMAN_REVIEW.
    class _BrokenSemantic:
        name = "openai"
        last_usage = None

        def evaluate_semantic(self, department_code: str, payload: dict) -> dict:
            raise RuntimeError("Upstream 503")

    broken_eval = AISemanticEvaluator(ModelGateway(_BrokenSemantic(), max_calls=1))  # type: ignore[arg-type]
    fallback = broken_eval.evaluate("REQUIREMENTS", {"requirements": [{"id": "REQ-1"}]})
    assert fallback[0]["check_id"] == "ai_semantic_unavailable"
    assert fallback[0]["status"] == "NEEDS_HUMAN_REVIEW"


def test_judge_manager_and_main_manager_graphs() -> None:
    # Metadata-only Judge -> INCONCLUSIVE.
    meta_only = build_judge_graph().invoke(
        {"evidence": [{"kind": "submission", "submission_id": "s1"}], "dependencies": {"t1": []}}
    )
    assert meta_only["report"]["responsibility"] == "INCONCLUSIVE"
    assert meta_only["report"]["human_review_required"] is True

    # Evidence with REVISION_REQUIRED on task A -> A_AT_FAULT + topological order.
    fault_a = build_judge_graph().invoke(
        {
            "evidence": [
                {
                    "kind": "review",
                    "task_id": "task-a",
                    "submission_id": "sub-a",
                    "decision": "REVISION_REQUIRED",
                },
                {
                    "kind": "validation_finding",
                    "department_code": "DEVELOPMENT",
                    "status": "FAIL",
                    "check_id": "c1",
                    "description": "Broken API",
                },
            ],
            "dependencies": {"task-b": ["task-a"], "task-a": []},
        }
    )
    assert fault_a["report"]["responsibility"] in {"A_AT_FAULT", "B_AT_FAULT"}
    assert fault_a["report"]["dependency_graph_valid"] is True
    assert fault_a["report"]["recommended_order"] == ["task-a", "task-b"]
    assert "DEVELOPMENT" in fault_a["report"]["affected_departments"]

    # Cyclic dependency graph -> dependency_graph_valid == False.
    cyclic = build_judge_graph().invoke(
        {"evidence": [], "dependencies": {"t1": ["t2"], "t2": ["t1"]}}
    )
    assert cyclic["report"]["dependency_graph_valid"] is False

    # Manager graph includes objective focus and DEVELOPMENT integration dependencies.
    dev_plan = build_manager_graph("DEVELOPMENT").invoke(
        {
            "objective": "Build football shop",
            "upstream_context": {"summary": "REQUIREMENTS, SYSTEM_DESIGN"},
        }
    )["plan"]
    assert dev_plan["valid"] is True
    assert dev_plan["tasks"][-1]["dependencies"] == [0, 1, 2, 3]
    assert "Build football shop" in dev_plan["tasks"][0]["scope"]

    # Main manager graph blocks on NEEDS_HUMAN_REVIEW validation finding or active rework.
    blocked = build_main_manager_graph().invoke(
        {
            "stage_approved": True,
            "validation_passed": True,
            "all_tasks_accepted": True,
            "human_approvals_present": True,
            "tasks_count": 2,
            "latest_validation_findings": [{"status": "NEEDS_HUMAN_REVIEW"}],
            "active_rework_plans": [{"id": "rp1", "status": "EXECUTING"}],
        }
    )["decision"]
    assert blocked["transition_permitted"] is False
    assert blocked["gate_results"]["validation_passed"] is False
    assert blocked["gate_results"]["no_active_rework"] is False


def test_build_worker_task_contract_respects_small_execution_budget(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with (
        patch(
            "multi_agent_sdlc.domain.services.get_settings",
            return_value=Settings(artifact_root=art_root, llm_provider="mock"),
        ),
        patch(
            "multi_agent_sdlc.agents.base.get_settings",
            return_value=Settings(artifact_root=art_root, llm_provider="mock"),
        ),
    ):
        project, ids = create_project(
            db, "Small Budget", "Verify upstream artifact budget floor respects tight budgets"
        )
        db.commit()
        req_tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for idx, (t, w) in enumerate(zip(req_tasks, ids["workers"], strict=True), 1):
            out = MockProvider().generate_requirements(project.description, t.title)
            if idx == 1:
                # Ensure approved upstream artifact exceeds 1,000 serialized characters.
                out["requirements"].extend(
                    [
                        {
                            "id": f"REQ-EXTRA-{n}",
                            "statement": (
                                f"Detailed requirement specification item number {n} "
                                "for budget test"
                            ),
                            "source": "Project brief",
                            "acceptance_criteria": ["Criterion verified"],
                            "verification_method": "TEST",
                        }
                        for n in range(1, 8)
                    ]
                )
            sub = submit_task(db, t.id, w, "Req", out)
            review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "OK")
        val_req = validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        assert val_req.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        plan = start_planning(db, project.id, ids["planning_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        plan_dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id,
                Department.department_code == "PLANNING",
            )
        )
        assert plan_dept is not None
        worker0 = db.get(Actor, plan["worker_ids"][0])
        assert worker0 is not None

        task0 = plan["tasks"][0]
        task0.execution_budget = {"max_model_calls": 1, "max_steps": 4, "max_context_chars": 2_000}
        task0.scope = "Custom tight budget scope"
        db.commit()

        claimed = claim_ready_tasks(db, worker0.id, limit=1)
        db.commit()
        assert len(claimed) == 1
        attempt0: TaskAttempt = claimed[0]
        gateway = register_default_tools(ToolGateway(), db)

        contract_small = build_worker_task_contract(
            db, task0, attempt0, plan_dept, worker0, gateway
        )
        assert contract_small["upstream_artifacts"] == []
        exec_small = BaseAgent(max_steps=4, max_model_calls=1, max_context_chars=2_000).execute(
            contract_small
        )
        assert exec_small["result"]["provider"] == "mock"

        # Intermediate budget (4,200): upstream capped at 4,200 - 3,500 = 700 (not 1,000).
        task0.execution_budget = {"max_model_calls": 1, "max_steps": 4, "max_context_chars": 4_200}
        db.commit()
        contract_mid = build_worker_task_contract(db, task0, attempt0, plan_dept, worker0, gateway)
        upstream_len = len(json.dumps(contract_mid["upstream_artifacts"], default=str))
        assert upstream_len <= 700
        exec_mid = BaseAgent(max_steps=4, max_model_calls=1, max_context_chars=4_200).execute(
            contract_mid
        )
        assert exec_mid["result"]["provider"] == "mock"
