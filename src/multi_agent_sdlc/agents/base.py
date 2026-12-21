import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.graphs import build_worker_graph
from multi_agent_sdlc.agents.provider import ModelGateway, ModelProvider
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.domain.models import (
    Actor,
    Artifact,
    ArtifactVersion,
    Department,
    Review,
    ReworkPlan,
    ReworkPlanTask,
    Submission,
    Task,
    TaskAttempt,
    TaskDependency,
    ValidationRun,
)
from multi_agent_sdlc.domain.services import create_artifact_version
from multi_agent_sdlc.security.tool_gateway import ToolGateway
from multi_agent_sdlc.storage.artifact_store import LocalArtifactStore

ALL_WORKER_ROLES = {
    "requirements_worker_analyst",
    "requirements_worker_traceability",
    "planning_worker_estimator",
    "planning_worker_risk",
    "system_design_worker_architecture",
    "system_design_worker_data",
    "system_design_worker_api_security",
    "development_worker_frontend",
    "development_worker_backend",
    "development_worker_database",
    "development_worker_auth_security",
    "development_worker_integration_review",
    "testing_worker_functional",
    "testing_worker_integration_api",
    "testing_worker_security",
    "testing_worker_performance_reliability_regression",
    "deployment_worker_infrastructure_cicd",
    "deployment_worker_release_verification",
}

ALL_MANAGER_ROLES = {
    "main_manager",
    "requirements_manager",
    "planning_manager",
    "system_design_manager",
    "development_manager",
    "testing_manager",
    "deployment_manager",
}


def _compact_preview(parsed_preview: Any, max_chars: int) -> Any:
    """Compact an artifact preview so its serialized JSON stays within max_chars."""
    if max_chars <= 0:
        return ""
    if len(json.dumps(parsed_preview, default=str)) <= max_chars:
        return parsed_preview
    if isinstance(parsed_preview, dict):
        compacted: dict[str, Any] = {}
        for key, val in parsed_preview.items():
            if key in {"provider", "evidence"}:
                continue
            if key == "proposed_changes" and isinstance(val, list):
                compacted[key] = [
                    {
                        "path": item.get("path", ""),
                        "summary": str(item.get("summary", ""))[:160],
                        "content": (
                            str(item.get("content", ""))[:120] + "..."
                            if len(str(item.get("content", ""))) > 120
                            else item.get("content", "")
                        ),
                    }
                    if isinstance(item, dict)
                    else item
                    for item in val[:8]
                ]
            elif isinstance(val, str) and len(val) > 240:
                compacted[key] = val[:237] + "..."
            else:
                compacted[key] = val
        if len(json.dumps(compacted, default=str)) <= max_chars:
            return compacted
        source_text = json.dumps(compacted, separators=(",", ":"), default=str)
    else:
        source_text = str(parsed_preview)

    if len(json.dumps(source_text, default=str)) <= max_chars:
        return source_text
    if max_chars <= 5:
        return ""
    candidate = source_text[: max(0, max_chars - 5)] + "..."
    while candidate and len(json.dumps(candidate, default=str)) > max_chars:
        trim_to = max(0, len(candidate) - 24)
        if trim_to <= 3:
            return ""
        candidate = candidate[: trim_to - 3] + "..."
    return candidate


def register_default_tools(gateway: ToolGateway, db: Session) -> ToolGateway:
    """Register bounded, non-shell application tools on a ToolGateway."""

    def _read_task_contract(target_task_id: str, attempt_number: int) -> dict[str, Any]:
        task = db.get(Task, target_task_id)
        if task is None:
            raise LookupError("Task not found")
        deps = list(
            db.scalars(select(TaskDependency).where(TaskDependency.task_id == task.id)).all()
        )
        latest_review = db.scalar(
            select(Review)
            .join(Submission, Review.submission_id == Submission.id)
            .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
            .where(TaskAttempt.task_id == task.id)
            .order_by(Review.reviewed_at.desc())
        )
        return {
            "id": task.id,
            "title": task.title,
            "objective": task.objective,
            "scope": task.scope,
            "acceptance_criteria": task.acceptance_criteria,
            "dependencies": [
                {"depends_on_task_id": d.depends_on_task_id, "dependency_type": d.dependency_type}
                for d in deps
            ],
            "execution_budget": task.execution_budget or {"max_model_calls": 1, "max_steps": 4},
            "attempt_number": attempt_number,
            "latest_review_feedback": latest_review.feedback if latest_review else "",
        }

    def _read_approved_upstream_artifacts(
        target_project_id: str,
        current_sequence: int,
        max_total_chars: int = 42_000,
    ) -> list[dict[str, Any]]:
        if max_total_chars <= 0:
            return []
        approved_depts = list(
            db.scalars(
                select(Department)
                .where(
                    Department.project_id == target_project_id,
                    Department.sequence < current_sequence,
                    Department.status == "APPROVED",
                )
                .order_by(Department.sequence)
            ).all()
        )
        if not approved_depts:
            return []
        dept_map = {d.id: d.department_code for d in approved_depts}
        artifacts = list(
            db.scalars(
                select(Artifact)
                .where(
                    Artifact.project_id == target_project_id,
                    Artifact.owner_department_id.in_(list(dept_map.keys())),
                )
                .order_by(Artifact.created_at)
            ).all()
        )
        approved_items: list[tuple[Artifact, ArtifactVersion]] = []
        for artifact in artifacts:
            version = db.scalar(
                select(ArtifactVersion)
                .where(
                    ArtifactVersion.artifact_id == artifact.id,
                    ArtifactVersion.status == "APPROVED",
                )
                .order_by(ArtifactVersion.version_number.desc())
            )
            if version is not None:
                approved_items.append((artifact, version))
        if not approved_items:
            return []

        store = LocalArtifactStore(get_settings().artifact_root.resolve())
        summaries: list[dict[str, Any]] = []
        total_items = len(approved_items)
        for idx, (artifact, version) in enumerate(approved_items):
            raw_preview: Any = ""
            try:
                raw_bytes = store.get(version.storage_key)
                snippet = raw_bytes[:65_536].decode("utf-8", errors="replace")
                if snippet:
                    try:
                        raw_preview = json.loads(snippet)
                    except json.JSONDecodeError:
                        raw_preview = snippet
            except OSError:
                raw_preview = ""

            entry_base: dict[str, Any] = {
                "artifact_id": artifact.id,
                "artifact_version_id": version.id,
                "department_code": dept_map.get(artifact.owner_department_id, ""),
                "logical_name": artifact.logical_name,
                "artifact_type": artifact.artifact_type,
                "version_number": version.version_number,
                "content_hash": version.content_hash,
                "preview": "",
            }
            used_with_empty = len(json.dumps([*summaries, entry_base], default=str))
            if used_with_empty > max_total_chars:
                break

            remaining_items = total_items - idx
            remaining_budget = max_total_chars - used_with_empty
            reserved_for_rest = (remaining_items - 1) * 520
            if remaining_budget > reserved_for_rest:
                preview_budget = min(4_500, remaining_budget - reserved_for_rest)
            else:
                preview_budget = max(0, (remaining_budget // remaining_items) - 340)

            compact_source = raw_preview
            if isinstance(raw_preview, dict) and isinstance(raw_preview.get("requirements"), list):
                compact_source = {
                    "requirements": [
                        {
                            "id": item.get("id"),
                            "statement": str(item.get("statement", ""))[:160],
                            "verification_method": item.get("verification_method"),
                        }
                        for item in raw_preview["requirements"]
                        if isinstance(item, dict)
                    ],
                    "evidence": raw_preview.get("evidence", [])[:3],
                }
            entry = {
                **entry_base,
                "preview": _compact_preview(compact_source, preview_budget),
            }
            if len(json.dumps([*summaries, entry], default=str)) > max_total_chars:
                fallback_budget = max(0, max_total_chars - used_with_empty)
                entry["preview"] = _compact_preview(compact_source, fallback_budget)
            if len(json.dumps([*summaries, entry], default=str)) <= max_total_chars:
                summaries.append(entry)
        return summaries

    def _propose_artifact_version(
        target_project_id: str,
        proposer_actor_id: str,
        logical_name: str,
        artifact_type: str,
        content: str,
        target_task_id: str,
        artifact_id: str | None = None,
        parent_version_id: str | None = None,
    ):
        return create_artifact_version(
            db,
            project_id=target_project_id,
            actor_id=proposer_actor_id,
            logical_name=logical_name,
            artifact_type=artifact_type,
            content=content,
            artifact_id=artifact_id,
            parent_version_id=parent_version_id,
            task_id=target_task_id,
        )

    def _web_search(query: str, max_results: int = 3) -> dict[str, Any]:
        from multi_agent_sdlc.tools.web_search import WebSearchError, perform_web_search

        try:
            return perform_web_search(query[:200], max_results=min(max_results, 3))
        except WebSearchError as exc:
            return {"provider": "error", "results": [], "error": str(exc)}

    gateway.register(
        "read_task_contract", ALL_WORKER_ROLES | ALL_MANAGER_ROLES, _read_task_contract
    )
    gateway.register(
        "read_approved_upstream_artifacts",
        ALL_WORKER_ROLES | ALL_MANAGER_ROLES | {"independent_validator"},
        _read_approved_upstream_artifacts,
    )
    gateway.register("propose_artifact_version", ALL_WORKER_ROLES, _propose_artifact_version)
    gateway.register(
        "web_search",
        {
            "requirements_worker_elicitation",
            "system_design_worker_architecture",
            "system_design_worker_api_security",
        },
        _web_search,
    )
    return gateway


def build_worker_task_contract(
    db: Session,
    task: Task,
    attempt: TaskAttempt,
    department: Department,
    actor: Actor,
    gateway: ToolGateway,
) -> dict[str, Any]:
    base_contract = gateway.invoke(
        db,
        actor.id,
        "read_task_contract",
        project_id=department.project_id,
        task_id=task.id,
        target_task_id=task.id,
        attempt_number=attempt.attempt_number,
    )
    assert isinstance(base_contract, dict)
    budget = base_contract.get("execution_budget") or {}
    max_context_chars = int(budget.get("max_context_chars", 48_000))

    rework_context: dict[str, Any] = {}
    rework_plans = db.scalars(
        select(ReworkPlan)
        .join(ReworkPlanTask, ReworkPlanTask.rework_plan_id == ReworkPlan.id)
        .where(
            ReworkPlanTask.task_id == task.id,
            ReworkPlan.status.in_(
                [
                    "PLAN_AUTHORIZED",
                    "EXECUTING",
                    "INTEGRATION",
                    "REVALIDATION",
                    "HUMAN_REVIEW_REQUIRED",
                ]
            ),
        )
        .order_by(ReworkPlan.created_at.desc())
    ).all()
    if rework_plans:
        report = rework_plans[0].judge_report or {}
        rework_entry: dict[str, Any] = {}
        summary = report.get("analysis_summary")
        if summary:
            rework_entry["analysis_summary"] = str(summary)[:500]
        refs = report.get("evidence_refs") or report.get("evidence")
        if refs:
            rework_entry["evidence_refs"] = [str(r)[:200] for r in list(refs)[:10]]
        hr_reason = report.get("human_review_reason")
        if hr_reason:
            rework_entry["human_review_reason"] = str(hr_reason)[:400]
        if rework_entry:
            rework_context["rework_evidence"] = rework_entry

    latest_review = db.scalar(
        select(Review)
        .join(Submission, Submission.id == Review.submission_id)
        .join(TaskAttempt, TaskAttempt.id == Submission.attempt_id)
        .where(TaskAttempt.task_id == task.id)
        .order_by(Review.reviewed_at.desc())
    )
    if latest_review and latest_review.feedback:
        rework_context["latest_review_feedback"] = {
            "decision": latest_review.decision,
            "feedback": str(latest_review.feedback)[:400],
        }

    latest_validation = db.scalar(
        select(ValidationRun)
        .where(ValidationRun.department_id == department.id)
        .order_by(ValidationRun.created_at.desc())
    )
    if latest_validation and latest_validation.status != "PASS":
        findings = [
            {
                "check_id": str(f.get("check_id", ""))[:80],
                "severity": str(f.get("severity", ""))[:24],
                "status": str(f.get("status", ""))[:24],
                "description": str(f.get("description", ""))[:350],
            }
            for f in (latest_validation.findings or [])
            if isinstance(f, dict) and f.get("status") != "PASS"
        ][:6]
        if findings:
            rework_context["latest_validation_findings"] = findings

    rework_chars = len(json.dumps(rework_context, default=str)) if rework_context else 0
    max_upstream_chars = max(0, min(max_context_chars, max_context_chars - 3_500 - rework_chars))
    upstream_artifacts = gateway.invoke(
        db,
        actor.id,
        "read_approved_upstream_artifacts",
        project_id=department.project_id,
        task_id=task.id,
        target_project_id=department.project_id,
        current_sequence=department.sequence,
        max_total_chars=max_upstream_chars,
    )

    result = {
        **base_contract,
        "project_id": department.project_id,
        "department_code": department.department_code,
        "assigned_role": actor.role,
        "permitted_tools": [
            "read_task_contract",
            "read_approved_upstream_artifacts",
            "propose_artifact_version",
        ],
        "upstream_artifacts": upstream_artifacts,
    }
    if rework_context:
        result["rework_context"] = rework_context
    # Wire live Swarm Customization (WorkspaceAgentConfig) and RAG docs into agent execution.
    dept_to_bot = {
        "REQUIREMENTS": "reqbot",
        "PLANNING": "planbot",
        "SYSTEM_DESIGN": "archbot",
        "DEVELOPMENT": "devbot",
        "TESTING": "testbot",
        "DEPLOYMENT": "deliverbot",
    }
    bot_code = dept_to_bot.get(department.department_code)
    if bot_code:
        from multi_agent_sdlc.domain.models import WorkspaceAgentConfig, WorkspaceRagDocument

        bot_cfg = db.scalar(
            select(WorkspaceAgentConfig).where(
                WorkspaceAgentConfig.project_id == department.project_id,
                WorkspaceAgentConfig.bot_code == bot_code,
            )
        )
        if bot_cfg is not None:
            result["custom_agent_config"] = {
                "bot_code": bot_code,
                "autonomy_level": bot_cfg.autonomy_level,
                "temperature": bot_cfg.temperature,
                "custom_instructions": (bot_cfg.system_prompt or "")[:1500],
            }
        rag_docs = list(
            db.scalars(
                select(WorkspaceRagDocument)
                .where(WorkspaceRagDocument.project_id == department.project_id)
                .order_by(WorkspaceRagDocument.created_at.desc())
                .limit(4)
            ).all()
        )
        if rag_docs:
            result["rag_knowledge_untrusted"] = [
                {
                    "filename": d.filename,
                    "excerpt": (d.text_excerpt or "")[:900],
                }
                for d in rag_docs
                if d.text_excerpt
            ]
    # Optional, read-only Tavily/web reference lookup for early architecture/requirements tasks.
    if actor.role in {
        "requirements_worker_elicitation",
        "system_design_worker_architecture",
        "system_design_worker_api_security",
    }:
        from multi_agent_sdlc.tools.web_search import get_search_status

        st = get_search_status()
        if st["enabled"] and st["provider"] != "mock":
            dept_label = department.department_code.lower().replace("_", " ")
            q = f"{dept_label} best practices {(task.objective or '')[:100]}"
            try:
                research = gateway.invoke(
                    db,
                    actor.id,
                    "web_search",
                    project_id=department.project_id,
                    task_id=task.id,
                    query=q,
                    max_results=3,
                )
                if isinstance(research, dict) and isinstance(research.get("results"), list):
                    result["external_research_untrusted"] = [
                        {
                            "title": str(r.get("title", ""))[:140],
                            "url": str(r.get("url", ""))[:240],
                            "snippet": str(r.get("snippet", ""))[:280],
                        }
                        for r in research["results"][:3]
                        if isinstance(r, dict)
                    ]
            except Exception:
                pass
    return result


class BaseAgent:
    """Bounded reusable worker runner; graph state contains summaries and evidence only."""

    def __init__(
        self,
        provider: ModelProvider | None = None,
        max_steps: int = 4,
        checkpointer=None,
        max_model_calls: int = 1,
        max_context_chars: int = 48_000,
        tool_gateway: ToolGateway | None = None,
    ):
        if max_steps < 1 or max_steps > 8:
            raise ValueError("max_steps must be between 1 and 8")
        if max_context_chars < 1:
            raise ValueError("max_context_chars must be positive")
        self.provider = provider
        self.model_gateway = ModelGateway(
            provider, max_calls=max_model_calls, max_context_chars=max_context_chars
        )
        self.tool_gateway = tool_gateway
        self.graph = build_worker_graph(
            provider=self.model_gateway.provider,
            checkpointer=checkpointer,
            model_gateway=self.model_gateway,
        )
        self.max_steps = max_steps

    def execute(
        self,
        task_contract: dict,
        *,
        checkpointer=None,
        thread_id: str | None = None,
    ) -> dict:
        required = {"id", "title", "objective", "acceptance_criteria", "attempt_number"}
        missing = required - task_contract.keys()
        if missing:
            raise ValueError(f"Task contract missing fields: {', '.join(sorted(missing))}")
        resolved_thread = thread_id or f"{task_contract['id']}:{task_contract['attempt_number']}"
        graph = (
            build_worker_graph(
                provider=self.model_gateway.provider,
                checkpointer=checkpointer,
                model_gateway=self.model_gateway,
            )
            if checkpointer is not None
            else self.graph
        )
        result = graph.invoke(
            {"task": task_contract},
            config={
                "recursion_limit": self.max_steps + 2,
                "configurable": {"thread_id": resolved_thread},
            },
        )
        if not result.get("valid"):
            errors = result.get("errors") or ["unknown schema error"]
            raise ValueError("Worker output failed structured self-review: " + ", ".join(errors))
        return {
            "summary": result["summary"],
            "result": result["result"],
            "evidence": result["result"].get("evidence", []),
            "telemetry": result.get("telemetry") or self.model_gateway.last_usage,
        }
