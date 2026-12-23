import re
from typing import Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from multi_agent_sdlc.agents.contracts import (
    DeploymentWorkerResult,
    DevelopmentWorkerResult,
    PlanningWorkerResult,
    SystemDesignWorkerResult,
    TestingWorkerResult,
    WorkerResult,
)
from multi_agent_sdlc.agents.provider import MockProvider, ModelGateway, ModelProvider
from multi_agent_sdlc.orchestration.dependency_analysis import analyze_dependency_graph


class WorkerState(TypedDict, total=False):
    task: dict
    context: dict | None
    result: dict
    summary: str
    valid: bool
    errors: list[str]
    telemetry: dict | None


def build_worker_graph(
    provider: ModelProvider | None = None,
    checkpointer=None,
    model_gateway: ModelGateway | None = None,
):
    model = model_gateway or ModelGateway(provider)
    checkpointer = checkpointer or InMemorySaver()

    def validate(state: WorkerState):
        task = state.get("task", {})
        errors = [key for key in ("id", "title", "objective") if not task.get(key)]
        return {"errors": errors, "valid": not errors}

    def build_context(state: WorkerState):
        task = state.get("task", {})
        ctx: dict[str, Any] = {}
        if task.get("assigned_role"):
            ctx["assigned_role"] = str(task["assigned_role"])[:80]
        if task.get("scope"):
            ctx["scope"] = str(task["scope"])[:1000]
        if task.get("dependencies"):
            deps = task["dependencies"]
            ctx["dependencies"] = deps[:50] if isinstance(deps, list) else deps
        if task.get("upstream_artifacts"):
            ctx["upstream_artifacts"] = task["upstream_artifacts"]
        if task.get("latest_review_feedback"):
            ctx["latest_review_feedback"] = str(task["latest_review_feedback"])[:1000]
        if task.get("rework_context"):
            ctx["rework_context"] = task["rework_context"]
        if task.get("custom_agent_config"):
            ctx["custom_agent_config"] = task["custom_agent_config"]
        if task.get("rag_knowledge_untrusted"):
            ctx["rag_knowledge_untrusted"] = task["rag_knowledge_untrusted"]
        if task.get("external_research_untrusted"):
            ctx["external_research_untrusted"] = task["external_research_untrusted"]
        return {"context": ctx or None}

    def execute(state: WorkerState):
        task = state["task"]
        department = task.get("department_code")
        context = state.get("context")
        generate = (
            model.generate_deployment
            if department == "DEPLOYMENT"
            else model.generate_testing
            if department == "TESTING"
            else model.generate_development
            if department == "DEVELOPMENT"
            else model.generate_planning
            if department == "PLANNING"
            else model.generate_system_design
            if department == "SYSTEM_DESIGN"
            else model.generate_requirements
        )
        result = (
            generate(task["objective"], task["title"], context=context)
            if context is not None
            else generate(task["objective"], task["title"])
        )
        return {
            "result": result,
            "summary": f"Prepared structured output for {task['title']}",
            "telemetry": model.last_usage,
        }

    def verify(state: WorkerState):
        try:
            department = state.get("task", {}).get("department_code")
            result = state.get("result", {})
            if department == "PLANNING":
                parsed: Any = PlanningWorkerResult.model_validate(result)
            elif department == "DEVELOPMENT":
                parsed = DevelopmentWorkerResult.model_validate(result)
            elif department == "TESTING":
                parsed = TestingWorkerResult.model_validate(result)
            elif department == "DEPLOYMENT":
                parsed = DeploymentWorkerResult.model_validate(result)
            elif department == "SYSTEM_DESIGN":
                parsed = SystemDesignWorkerResult.model_validate(result)
            else:
                parsed = WorkerResult.model_validate(result)
            errors: list[str] = []
            if not any(ref.type == "source" for ref in parsed.evidence):
                errors.append("missing_source_evidence")
            if department == "DEVELOPMENT":
                for proposal in parsed.proposed_changes:
                    normalized = proposal.path.replace("\\", "/")
                    parts = normalized.split("/")
                    if (
                        normalized.startswith("/")
                        or ":" in normalized
                        or any(part in {"", ".", ".."} for part in parts)
                    ):
                        errors.append(f"unsafe_path:{normalized}")
            if department in {"TESTING", "DEPLOYMENT"} and parsed.execution_status != "NOT_RUN":
                errors.append("execution_status_must_be_NOT_RUN")
            return {"valid": not errors, "errors": errors}
        except ValidationError as exc:
            return {
                "valid": False,
                "errors": [str(error["loc"][-1]) for error in exc.errors()],
            }

    graph = StateGraph(WorkerState)
    graph.add_node("validate_contract", validate)
    graph.add_node("build_context", build_context)
    graph.add_node("execute_authorized_work", execute)
    graph.add_node("verify_output", verify)
    graph.add_edge(START, "validate_contract")
    graph.add_conditional_edges(
        "validate_contract", lambda s: "build_context" if s["valid"] else END
    )
    graph.add_edge("build_context", "execute_authorized_work")
    graph.add_edge("execute_authorized_work", "verify_output")
    graph.add_edge("verify_output", END)
    return graph.compile(checkpointer=checkpointer)


class JudgeState(TypedDict, total=False):
    evidence: list[dict]
    dependencies: dict[str, list[str]]
    findings: list[dict]
    dag_analysis: dict
    report: dict


def build_judge_graph(
    provider: ModelProvider | None = None,
    model_gateway: ModelGateway | None = None,
):
    gateway = model_gateway or ModelGateway(provider)

    def analyse_dag(state: JudgeState):
        return {"dag_analysis": analyze_dependency_graph(state.get("dependencies", {}))}

    def analyse_root_cause(state: JudgeState):
        evidence = state.get("evidence", [])
        deps = state.get("dependencies", {})
        findings = state.get("findings", [])
        dag = state.get("dag_analysis", {})
        try:
            analysis = gateway.analyse_dispute(evidence, deps, findings=findings)
        except Exception:
            analysis = MockProvider().analyse_dispute(evidence, deps, findings=findings)

        affected_depts: list[str] = []
        for item in [*evidence, *findings]:
            if isinstance(item, dict) and item.get("department_code"):
                code = str(item["department_code"])
                if code not in affected_depts:
                    affected_depts.append(code)

        return {
            "report": {
                "responsibility": analysis.get("responsibility", "INCONCLUSIVE"),
                "strategy": dag.get("strategy", "PARALLEL"),
                "dependency_graph_valid": dag.get("dependency_graph_valid", False),
                "human_review_required": bool(analysis.get("human_review_required", True)),
                "root_cause": str(analysis.get("root_cause", "")),
                "affected_departments": affected_depts,
                "recommended_order": dag.get("recommended_order", []),
                "evidence_count": len(evidence),
                "analysis_summary": str(
                    analysis.get(
                        "analysis_summary",
                        "Metadata-only evidence requires human review.",
                    )
                ),
            }
        }

    graph = StateGraph(JudgeState)
    graph.add_node("analyse_dag", analyse_dag)
    graph.add_node("analyse_root_cause", analyse_root_cause)
    graph.add_edge(START, "analyse_dag")
    graph.add_edge("analyse_dag", "analyse_root_cause")
    graph.add_edge("analyse_root_cause", END)
    return graph.compile()


class ManagerState(TypedDict, total=False):
    objective: str
    upstream_context: dict
    plan: dict


def _objective_focus(objective: str) -> str:
    cleaned = re.sub(r"\s+", " ", objective).strip()
    return cleaned[:220]


def build_manager_graph(department_code: str = "REQUIREMENTS"):
    def decompose(state: ManagerState):
        objective = state.get("objective", "").strip()
        if not objective:
            return {"plan": {"valid": False, "tasks": []}}
        focus = _objective_focus(objective)
        upstream = state.get("upstream_context") or {}
        upstream_note = ""
        if isinstance(upstream, dict) and upstream.get("summary"):
            upstream_note = f" (aligned with {str(upstream['summary'])[:120]})"

        if department_code == "DEVELOPMENT":
            return {
                "plan": {
                    "valid": True,
                    "work_package": "Development implementation proposals",
                    "tasks": [
                        {
                            "title": "Prepare frontend implementation proposal",
                            "assigned_role": "development_worker_frontend",
                            "scope": f"Frontend UI and client behavior for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "frontend proposal follows approved design",
                                "proposal identifies user-visible behavior and evidence",
                            ],
                        },
                        {
                            "title": "Prepare backend implementation proposal",
                            "assigned_role": "development_worker_backend",
                            "scope": f"Backend API and domain logic for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "backend proposal follows approved API contracts",
                                "proposal identifies service behavior and evidence",
                            ],
                        },
                        {
                            "title": "Prepare database implementation proposal",
                            "assigned_role": "development_worker_database",
                            "scope": f"Database schema and migrations for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "database proposal follows approved data entities",
                                "proposal describes constraints and migration evidence",
                            ],
                        },
                        {
                            "title": "Prepare authentication and security proposal",
                            "assigned_role": "development_worker_auth_security",
                            "scope": (
                                f"Security boundaries and controls for: {focus}{upstream_note}"
                            ),
                            "dependencies": [],
                            "acceptance_criteria": [
                                "proposal addresses approved security controls",
                                "proposal contains no credentials or secrets",
                            ],
                        },
                        {
                            "title": "Prepare integration and code review proposal",
                            "assigned_role": "development_worker_integration_review",
                            "scope": f"Cross-component integration for: {focus}{upstream_note}",
                            "dependencies": [0, 1, 2, 3],
                            "acceptance_criteria": [
                                "proposal describes integration points and review criteria",
                                "test and scan execution status is reported accurately",
                            ],
                        },
                    ],
                }
            }
        if department_code == "TESTING":
            return {
                "plan": {
                    "valid": True,
                    "work_package": "Testing plan and traceability baseline",
                    "tasks": [
                        {
                            "title": "Define functional and requirements test cases",
                            "assigned_role": "testing_worker_functional",
                            "scope": f"Functional verification for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "functional cases trace to project requirements",
                                "expected outcomes and failure severity are defined",
                            ],
                        },
                        {
                            "title": "Define integration and API test cases",
                            "assigned_role": "testing_worker_integration_api",
                            "scope": f"API/integration verification for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "API and integration scenarios are traceable",
                                "expected outcomes cover valid and invalid behavior",
                            ],
                        },
                        {
                            "title": "Define security test cases",
                            "assigned_role": "testing_worker_security",
                            "scope": f"Security verification for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "security scenarios address approved threats",
                                "failure severity is assigned for each case",
                            ],
                        },
                        {
                            "title": "Define performance, reliability, and regression cases",
                            "assigned_role": "testing_worker_performance_reliability_regression",
                            "scope": f"Reliability and regression plan for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "performance and reliability scenarios are defined",
                                "regression coverage is recorded with expected outcomes",
                            ],
                        },
                    ],
                }
            }
        if department_code == "DEPLOYMENT":
            return {
                "plan": {
                    "valid": True,
                    "work_package": "Release readiness plan",
                    "tasks": [
                        {
                            "title": "Prepare infrastructure, CI/CD, and configuration plan",
                            "assigned_role": "deployment_worker_infrastructure_cicd",
                            "scope": f"Infrastructure & CI/CD plan for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "configuration contains placeholders, not real credentials",
                                "target and CI steps are documented without executing them",
                            ],
                        },
                        {
                            "title": "Prepare release verification, monitoring, and rollback plan",
                            "assigned_role": "deployment_worker_release_verification",
                            "scope": f"Monitoring & rollback plan for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "release checks are listed with honest execution status",
                                "monitoring signals and rollback triggers are defined",
                                "production deployment requires explicit human approval",
                            ],
                        },
                    ],
                }
            }
        if department_code == "SYSTEM_DESIGN":
            return {
                "plan": {
                    "valid": True,
                    "work_package": "System Design baseline",
                    "tasks": [
                        {
                            "title": "Define architecture and technology decisions",
                            "assigned_role": "system_design_worker_architecture",
                            "scope": f"System architecture for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "architecture decisions include rationale and alternatives",
                                "components have clear responsibilities",
                            ],
                        },
                        {
                            "title": "Design database and data architecture",
                            "assigned_role": "system_design_worker_data",
                            "scope": f"Data architecture for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "data entities identify fields",
                                "data architecture decisions are traceable",
                            ],
                        },
                        {
                            "title": "Design APIs, components, and security controls",
                            "assigned_role": "system_design_worker_api_security",
                            "scope": f"API and security architecture for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "API contracts specify method, path, and purpose",
                                "security controls address explicit threats",
                            ],
                        },
                    ],
                }
            }
        if department_code == "PLANNING":
            return {
                "plan": {
                    "valid": True,
                    "work_package": "Planning baseline",
                    "tasks": [
                        {
                            "title": "Estimate schedule and resources",
                            "assigned_role": "planning_worker_estimator",
                            "scope": f"Effort and milestone estimates for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "effort estimates include confidence",
                                "milestones have measurable durations",
                            ],
                        },
                        {
                            "title": "Assess risks, dependencies, and feasibility",
                            "assigned_role": "planning_worker_risk",
                            "scope": f"Risk and feasibility analysis for: {focus}{upstream_note}",
                            "dependencies": [],
                            "acceptance_criteria": [
                                "risks include likelihood, impact, and mitigation",
                                "feasibility and dependencies are documented",
                            ],
                        },
                    ],
                }
            }
        return {
            "plan": {
                "valid": True,
                "work_package": "Requirement discovery",
                "tasks": [
                    {
                        "title": "Elicit and structure requirements",
                        "assigned_role": "requirements_worker_analyst",
                        "scope": f"Functional & operational requirements for: {focus}",
                        "dependencies": [],
                        "acceptance_criteria": ["requirement statements", "testable criteria"],
                    },
                    {
                        "title": "Traceability and consistency review",
                        "assigned_role": "requirements_worker_traceability",
                        "scope": f"Source traceability & consistency for: {focus}",
                        "dependencies": [],
                        "acceptance_criteria": ["unique IDs", "source traceability"],
                    },
                ],
            }
        }

    graph = StateGraph(ManagerState)
    graph.add_node("decompose_objective", decompose)
    graph.add_edge(START, "decompose_objective")
    graph.add_edge("decompose_objective", END)
    return graph.compile()


class MainManagerState(TypedDict, total=False):
    stage_approved: bool
    validation_passed: bool
    all_tasks_accepted: bool
    human_approvals_present: bool
    current_stage: str
    tasks_count: int
    latest_validation_findings: list[dict]
    active_rework_plans: list[dict]
    gate_checks: dict[str, bool]
    blocking_reasons: list[str]
    decision: dict


def build_main_manager_graph():
    def inspect_stage_gates(state: MainManagerState):
        blocking: list[str] = []
        tasks_count = state.get("tasks_count", 1)
        tasks_present = tasks_count > 0
        if not tasks_present:
            blocking.append("Department has no tasks")
        stage_approved = bool(state.get("stage_approved", False))
        if not stage_approved:
            blocking.append("Department status is not APPROVED")
        validation_passed = bool(state.get("validation_passed", False))
        findings = state.get("latest_validation_findings") or []
        has_blocking_finding = any(
            isinstance(f, dict) and f.get("status") in {"FAIL", "NEEDS_HUMAN_REVIEW"}
            for f in findings
        )
        if not validation_passed or has_blocking_finding:
            validation_passed = False
            blocking.append("Latest validation did not pass cleanly")
        all_tasks_accepted = bool(state.get("all_tasks_accepted", False))
        if not all_tasks_accepted:
            blocking.append("Not all department tasks are MANAGER_ACCEPTED")
        return {
            "gate_checks": {
                "tasks_present": tasks_present,
                "stage_approved": stage_approved,
                "validation_passed": validation_passed,
                "all_tasks_accepted": all_tasks_accepted,
            },
            "blocking_reasons": blocking,
        }

    def inspect_rework_and_approvals(state: MainManagerState):
        gate_checks = dict(state.get("gate_checks") or {})
        blocking = list(state.get("blocking_reasons") or [])
        active_rework = state.get("active_rework_plans") or []
        no_active_rework = len(active_rework) == 0
        if not no_active_rework:
            blocking.append("Active rework plan(s) remain open")
        human_approvals_present = bool(state.get("human_approvals_present", False))
        if not human_approvals_present:
            blocking.append("Required human approval is missing or unconsumed")
        gate_checks["no_active_rework"] = no_active_rework
        gate_checks["human_approvals_present"] = human_approvals_present
        return {"gate_checks": gate_checks, "blocking_reasons": blocking}

    def decide(state: MainManagerState):
        gate_checks = dict(state.get("gate_checks") or {})
        blocking = list(state.get("blocking_reasons") or [])
        permitted = all(gate_checks.values()) and not blocking
        return {
            "decision": {
                "transition_permitted": permitted,
                "gate_results": {
                    "stage_approved": gate_checks.get("stage_approved", False),
                    "validation_passed": gate_checks.get("validation_passed", False),
                    "all_tasks_accepted": gate_checks.get("all_tasks_accepted", False),
                    "human_approvals_present": gate_checks.get("human_approvals_present", False),
                    "tasks_present": gate_checks.get("tasks_present", True),
                    "no_active_rework": gate_checks.get("no_active_rework", True),
                },
                "blocking_reasons": blocking,
            }
        }

    graph = StateGraph(MainManagerState)
    graph.add_node("inspect_stage_gates", inspect_stage_gates)
    graph.add_node("inspect_rework_and_approvals", inspect_rework_and_approvals)
    graph.add_node("decide", decide)
    graph.add_edge(START, "inspect_stage_gates")
    graph.add_edge("inspect_stage_gates", "inspect_rework_and_approvals")
    graph.add_edge("inspect_rework_and_approvals", "decide")
    graph.add_edge("decide", END)
    return graph.compile()
