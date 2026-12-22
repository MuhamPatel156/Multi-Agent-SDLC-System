import re
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.contracts import (
    DeploymentWorkerResult,
    DevelopmentWorkerResult,
    PlanningWorkerResult,
    SystemDesignWorkerResult,
    TestingWorkerResult,
    WorkerResult,
)
from multi_agent_sdlc.domain.models import (
    ArtifactVersion,
    Department,
    Review,
    Submission,
    SubmissionArtifact,
    Task,
    TaskAttempt,
    TaskDependency,
    WorkPackage,
)

SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def _finding(
    check_id: str,
    severity: str,
    status: str,
    description: str,
    evidence_ref: str,
) -> dict[str, str]:
    return {
        "check_id": check_id,
        "method": "deterministic",
        "severity": severity,
        "status": status,
        "description": description,
        "evidence_ref": evidence_ref or "validation/input-versions",
    }


def _latest_submission_for_task(db: Session, task_id: str) -> Submission | None:
    return db.scalar(
        select(Submission)
        .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
        .where(TaskAttempt.task_id == task_id)
        .order_by(TaskAttempt.attempt_number.desc())
    )


def _accepted_submission_for_task(db: Session, task_id: str) -> Submission | None:
    return db.scalar(
        select(Submission)
        .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
        .join(Review, Review.submission_id == Submission.id)
        .where(
            TaskAttempt.task_id == task_id,
            Review.decision == "MANAGER_ACCEPTED",
        )
        .order_by(TaskAttempt.attempt_number.desc(), Review.reviewed_at.desc())
    )


def _department_tasks(db: Session, project_id: str, department_code: str) -> list[Task]:
    return list(
        db.scalars(
            select(Task)
            .join(WorkPackage, Task.work_package_id == WorkPackage.id)
            .join(Department, WorkPackage.department_id == Department.id)
            .where(
                Department.project_id == project_id,
                Department.department_code == department_code,
            )
            .order_by(Task.created_at)
        )
    )


def _collect_common_task_checks[ContractT: BaseModel](
    db: Session,
    dept: Department,
    tasks: list[Task],
    contract_cls: type[ContractT],
    schema_check_id: str,
    source_check_id: str,
) -> tuple[list[dict[str, str]], list[str], list[tuple[Task, Submission, ContractT]]]:
    findings: list[dict[str, str]] = []
    inputs: list[str] = []
    parsed_items: list[tuple[Task, Submission, ContractT]] = []

    if not tasks:
        findings.append(
            _finding(
                "department_tasks_present",
                "CRITICAL",
                "FAIL",
                f"{dept.department_code} department has no tasks to validate",
                f"department:{dept.id}",
            )
        )
        return findings, inputs, parsed_items

    for task in tasks:
        if task.status != "MANAGER_ACCEPTED":
            findings.append(
                _finding(
                    "all_tasks_accepted",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} is {task.status}",
                    f"task:{task.id}",
                )
            )
            continue
        submission = _latest_submission_for_task(db, task.id)
        if submission is None:
            findings.append(
                _finding(
                    "submission_required",
                    "MAJOR",
                    "FAIL",
                    f"Accepted task {task.id} has no submission history",
                    f"task:{task.id}",
                )
            )
            continue
        parsed: ContractT | None = None
        try:
            parsed = contract_cls.model_validate(submission.result)
        except ValidationError:
            findings.append(
                _finding(
                    schema_check_id,
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} does not meet {dept.department_code.lower()} output contract",
                    f"submission:{submission.id}",
                )
            )
        if parsed is not None:
            evidence = getattr(parsed, "evidence", [])
            if not any(item.type == "source" for item in evidence):
                findings.append(
                    _finding(
                        source_check_id,
                        "MAJOR",
                        "FAIL",
                        f"Task {task.id} has no source evidence reference",
                        f"submission:{submission.id}",
                    )
                )
            parsed_items.append((task, submission, parsed))

        links = db.scalars(
            select(SubmissionArtifact).where(SubmissionArtifact.submission_id == submission.id)
        ).all()
        if not links:
            findings.append(
                _finding(
                    "approved_artifact_required",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} has no submitted artifact",
                    f"submission:{submission.id}",
                )
            )
        for link in links:
            version = db.get(ArtifactVersion, link.artifact_version_id)
            if version is None:
                raise LookupError("Artifact version not found")
            inputs.append(version.id)
            if version.status != "APPROVED":
                findings.append(
                    _finding(
                        "artifact_approval",
                        "MAJOR",
                        "FAIL",
                        f"Artifact {version.id} is not approved",
                        f"artifact_version:{version.id}",
                    )
                )
    return findings, inputs, parsed_items


def run_requirements_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db, dept, tasks, WorkerResult, "requirements_present", "source_traceability"
    )
    seen_ids: set[str] = set()
    req_summaries: list[dict[str, Any]] = []
    for _task, sub, parsed in parsed_items:
        for req in parsed.requirements:
            if req.id in seen_ids:
                findings.append(
                    _finding(
                        "unique_requirement_ids",
                        "MAJOR",
                        "FAIL",
                        f"Duplicate ID {req.id}",
                        f"submission:{sub.id}",
                    )
                )
            seen_ids.add(req.id)
            req_summaries.append(
                {
                    "id": req.id,
                    "statement": req.statement[:300],
                    "verification_method": req.verification_method,
                }
            )
    semantic_ctx = {"requirements": req_summaries} if req_summaries else {}
    return findings, inputs, semantic_ctx


def run_planning_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db,
        dept,
        tasks,
        PlanningWorkerResult,
        "planning_result_schema",
        "planning_source_traceability",
    )
    risk_ids: set[str] = set()
    dep_graph: dict[str, list[str]] = {}
    estimates_summary: list[dict[str, Any]] = []
    milestones_summary: list[dict[str, Any]] = []
    risks_summary: list[dict[str, Any]] = []
    dependencies_summary: list[dict[str, str]] = []
    feasibility_payload: dict[str, str] = {}

    for task, sub, parsed in parsed_items:
        estimates_summary.extend(
            {"work_item": e.work_item, "effort_hours": e.effort_hours, "confidence": e.confidence}
            for e in parsed.estimates
        )
        milestones_summary.extend(
            {"name": m.name, "duration_days": m.duration_days} for m in parsed.milestones
        )
        feasibility_payload = {
            "status": parsed.feasibility.status,
            "rationale": parsed.feasibility.rationale[:1200],
        }
        if parsed.feasibility.status == "NOT_FEASIBLE":
            findings.append(
                _finding(
                    "planning_feasibility",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} assessed plan as NOT_FEASIBLE",
                    f"submission:{sub.id}",
                )
            )
        for risk in parsed.risks:
            if risk.id in risk_ids:
                findings.append(
                    _finding(
                        "unique_risk_ids",
                        "MAJOR",
                        "FAIL",
                        f"Duplicate risk ID {risk.id}",
                        f"submission:{sub.id}",
                    )
                )
            risk_ids.add(risk.id)
            risks_summary.append(
                {
                    "id": risk.id,
                    "description": risk.description[:250],
                    "mitigation": risk.mitigation[:250],
                }
            )
        for dep in parsed.dependencies:
            dep_graph.setdefault(dep.work_item, []).append(dep.depends_on)
            dependencies_summary.append({"work_item": dep.work_item, "depends_on": dep.depends_on})

    # Include DB TaskDependency edges for Planning tasks in cycle check.
    task_id_set = {t.id for t in tasks}
    if task_id_set:
        for row in db.scalars(
            select(TaskDependency).where(TaskDependency.task_id.in_(list(task_id_set)))
        ):
            dep_graph.setdefault(row.task_id, []).append(row.depends_on_task_id)

    visiting: set[str] = set()
    done: set[str] = set()
    cycle_nodes: list[str] = []

    def _visit(node: str) -> None:
        if node in done:
            return
        if node in visiting:
            cycle_nodes.append(node)
            return
        visiting.add(node)
        for nxt in dep_graph.get(node, []):
            _visit(nxt)
        visiting.remove(node)
        done.add(node)

    for node in list(dep_graph.keys()):
        _visit(node)
    if cycle_nodes:
        findings.append(
            _finding(
                "planning_dependency_acyclic",
                "CRITICAL",
                "FAIL",
                f"Cycle detected in planning dependency graph involving {cycle_nodes[0]}",
                f"department:{dept.id}",
            )
        )

    semantic_ctx = (
        {
            "estimates": estimates_summary[:30],
            "milestones": milestones_summary[:20],
            "risks": risks_summary[:20],
            "dependencies": dependencies_summary[:20],
            "feasibility": feasibility_payload,
        }
        if parsed_items
        else {}
    )
    return findings, inputs, semantic_ctx


def run_system_design_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db,
        dept,
        tasks,
        SystemDesignWorkerResult,
        "system_design_result_schema",
        "system_design_source_traceability",
    )
    decision_ids: set[str] = set()
    explicit_req_refs: set[str] = set()
    design_decisions_summary: list[dict[str, Any]] = []
    api_contracts: list[dict[str, str]] = []
    data_entities: list[dict[str, Any]] = []
    security_controls: list[dict[str, str]] = []

    req_dept = db.scalar(
        select(Department).where(
            Department.project_id == project_id,
            Department.department_code == "REQUIREMENTS",
        )
    )
    req_tasks = _department_tasks(db, project_id, "REQUIREMENTS")
    if req_tasks and req_dept and req_dept.status != "APPROVED":
        findings.append(
            _finding(
                "upstream_requirements_approved",
                "MAJOR",
                "FAIL",
                "Requirements department must be APPROVED before System Design validation",
                f"department:{req_dept.id}",
            )
        )
    accepted_req_ids: set[str] = set()
    for req_task in req_tasks:
        if req_task.status != "MANAGER_ACCEPTED":
            continue
        req_sub = _accepted_submission_for_task(db, req_task.id)
        if req_sub:
            for item in req_sub.result.get("requirements") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    accepted_req_ids.add(item["id"])

    for _task, sub, parsed in parsed_items:
        for decision in parsed.design_decisions:
            if decision.id in decision_ids:
                findings.append(
                    _finding(
                        "unique_design_decision_ids",
                        "MAJOR",
                        "FAIL",
                        f"Duplicate design decision ID {decision.id}",
                        f"submission:{sub.id}",
                    )
                )
            decision_ids.add(decision.id)
            explicit_req_refs.update(decision.requirement_refs)
            design_decisions_summary.append(
                {
                    "id": decision.id,
                    "decision": decision.decision[:1000],
                    "requirement_refs": decision.requirement_refs,
                }
            )

        extra_refs = sub.result.get("requirement_refs")
        if isinstance(extra_refs, list):
            for ref in extra_refs:
                if isinstance(ref, str) and ref.strip():
                    explicit_req_refs.add(ref.strip())

        if explicit_req_refs and accepted_req_ids:
            for ref in sorted(explicit_req_refs):
                if ref not in accepted_req_ids:
                    findings.append(
                        _finding(
                            "system_design_requirement_traceability",
                            "MAJOR",
                            "FAIL",
                            f"Design references unknown requirement {ref}",
                            f"submission:{sub.id}",
                        )
                    )
        api_contracts.extend(
            {"method": c.method, "path": c.path, "purpose": c.purpose[:1000]}
            for c in parsed.api_contracts
        )
        data_entities.extend({"name": e.name, "fields": e.fields} for e in parsed.data_entities)
        security_controls.extend(
            {"control": s.control, "threat": s.threat[:500]} for s in parsed.security_controls
        )

    if explicit_req_refs and accepted_req_ids:
        missing_reqs = sorted(accepted_req_ids - explicit_req_refs)
        if missing_reqs:
            findings.append(
                _finding(
                    "system_design_requirements_coverage",
                    "MAJOR",
                    "FAIL",
                    f"System design omits accepted requirements: {', '.join(missing_reqs)}",
                    f"department:{dept.id}",
                )
            )

    semantic_ctx = (
        {
            "design_decision_ids": sorted(decision_ids),
            "design_decisions": design_decisions_summary[:20],
            "accepted_requirements": sorted(accepted_req_ids),
            "explicit_requirement_refs": sorted(explicit_req_refs),
            "api_contracts": api_contracts[:20],
            "data_entities": data_entities[:20],
            "security_controls": security_controls[:20],
        }
        if parsed_items
        else {}
    )
    return findings, inputs, semantic_ctx


def run_development_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db,
        dept,
        tasks,
        DevelopmentWorkerResult,
        "development_result_schema",
        "development_source_traceability",
    )
    proposal_paths: set[str] = set()
    proposed_contents: list[str] = []
    proposed_file_entries: list[dict[str, str]] = []

    design_tasks = [
        t
        for t in _department_tasks(db, project_id, "SYSTEM_DESIGN")
        if t.status == "MANAGER_ACCEPTED"
    ]
    design_decision_ids: set[str] = set()
    design_api_contracts: list[dict[str, str]] = []
    design_data_entities: list[str] = []
    design_security_controls: list[str] = []
    for d_task in design_tasks:
        d_sub = _accepted_submission_for_task(db, d_task.id)
        if d_sub:
            try:
                d_parsed = SystemDesignWorkerResult.model_validate(d_sub.result)
                design_decision_ids.update(d.id for d in d_parsed.design_decisions)
                design_api_contracts.extend(
                    {
                        "method": c.method,
                        "path": c.path,
                        "purpose": c.purpose[:400],
                    }
                    for c in d_parsed.api_contracts
                )
                design_data_entities.extend(e.name for e in d_parsed.data_entities)
                design_security_controls.extend(s.control for s in d_parsed.security_controls)
            except ValidationError:
                pass

    for task, sub, parsed in parsed_items:
        if not any(
            check.name == "proposal_structure" and check.status == "PASS" for check in parsed.checks
        ):
            findings.append(
                _finding(
                    "proposal_structure_check",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} has no passing proposal structure check",
                    f"submission:{sub.id}",
                )
            )
        for check in parsed.checks:
            if check.status == "FAIL":
                findings.append(
                    _finding(
                        "reported_check_failure",
                        "MAJOR",
                        "FAIL",
                        f"Task {task.id} reports a failed check: {check.name}",
                        f"submission:{sub.id}",
                    )
                )
        extra_design_refs = sub.result.get("design_refs")
        if isinstance(extra_design_refs, list) and design_decision_ids:
            for ref in extra_design_refs:
                if isinstance(ref, str) and ref not in design_decision_ids:
                    findings.append(
                        _finding(
                            "development_design_traceability",
                            "MAJOR",
                            "FAIL",
                            f"Development task {task.id} references unknown design decision {ref}",
                            f"submission:{sub.id}",
                        )
                    )
        for proposal in parsed.proposed_changes:
            normalized = proposal.path.replace("\\", "/")
            parts = normalized.split("/")
            if (
                normalized.startswith("/")
                or ":" in normalized
                or any(part in {"", ".", ".."} for part in parts)
            ):
                findings.append(
                    _finding(
                        "proposal_path_scope",
                        "CRITICAL",
                        "FAIL",
                        f"Task {task.id} proposes an unsafe path",
                        f"submission:{sub.id}:path:{normalized}",
                    )
                )
            if normalized in proposal_paths:
                findings.append(
                    _finding(
                        "unique_proposal_paths",
                        "MAJOR",
                        "FAIL",
                        f"Multiple tasks propose the same path: {normalized}",
                        f"submission:{sub.id}:path:{normalized}",
                    )
                )
            proposal_paths.add(normalized)
            proposed_contents.append(proposal.content[:4000])
            proposed_file_entries.append(
                {
                    "path": normalized,
                    "summary": proposal.summary[:240],
                    "content": proposal.content,
                }
            )
            if any(pattern.search(proposal.content) for pattern in SECRET_PATTERNS):
                findings.append(
                    _finding(
                        "proposal_secret_scan",
                        "CRITICAL",
                        "FAIL",
                        f"Task {task.id} proposal resembles a credential",
                        f"submission:{sub.id}:path:{normalized}",
                    )
                )

    if design_tasks and parsed_items:
        all_paths_lower = [p.lower() for p in proposal_paths]
        joined_content = "\n".join(proposed_contents)
        if design_api_contracts and not (
            any(
                p.startswith(("backend/", "src/", "api/")) or p.endswith(".py")
                for p in all_paths_lower
            )
            and any(tok in joined_content for tok in ("@app.", "@router.", "FastAPI", "def "))
        ):
            findings.append(
                _finding(
                    "development_api_coverage",
                    "MAJOR",
                    "FAIL",
                    (
                        "System design defines API contracts but no API implementation "
                        "proposal was provided"
                    ),
                    f"department:{dept.id}",
                )
            )
        if design_data_entities and not any(
            p.endswith(".sql") or "schema" in p or "models" in p or "migration" in p
            for p in all_paths_lower
        ):
            findings.append(
                _finding(
                    "development_data_coverage",
                    "MAJOR",
                    "FAIL",
                    (
                        "System design defines data entities but no database/schema "
                        "proposal was provided"
                    ),
                    f"department:{dept.id}",
                )
            )
        if design_security_controls and not any(
            "security" in p or "auth" in p or "policy" in p for p in all_paths_lower
        ):
            findings.append(
                _finding(
                    "development_security_coverage",
                    "MAJOR",
                    "FAIL",
                    (
                        "System design defines security controls but no security/auth "
                        "proposal was provided"
                    ),
                    f"department:{dept.id}",
                )
            )

    # Full-content deterministic quality gates for real, scalable, interactive apps.
    backend_full = "\n".join(
        item["content"]
        for item in proposed_file_entries
        if item["path"].lower().endswith(".py") and not item["path"].lower().startswith("tests/")
    )
    if design_api_contracts and backend_full:
        missing_prefixes: list[str] = []
        seen_prefixes: set[str] = set()
        for contract in design_api_contracts:
            raw_path = str(contract.get("path", "")).split("?", 1)[0].strip()
            if not raw_path.startswith("/api/"):
                continue
            segs = [s for s in raw_path.split("/") if s and not s.startswith("{")]
            if len(segs) < 2:
                continue
            # Ignore infrastructure health/config routes.
            if segs[1] in {"health", "config", "ready"}:
                continue
            # Check primary resource prefix (e.g. /api/rooms, /api/v1/projects).
            prefix = "/" + "/".join(segs[:3] if segs[1] == "v1" and len(segs) >= 3 else segs[:2])
            if prefix in seen_prefixes:
                continue
            seen_prefixes.add(prefix)
            # Require actual FastAPI route decorator registration OR APIRouter/include_router
            # with the matching prefix (supporting modular scalable FastAPI routers).
            decorator_re = re.compile(
                rf"@(?:app|router)\.(?:get|post|put|patch|delete)"
                rf"\(\s*['\"]{re.escape(prefix)}(?:['\"/])"
            )
            router_prefix_re = re.compile(
                rf"(?:APIRouter|include_router)\([^)]*prefix\s*=\s*['\"]"
                rf"{re.escape(prefix)}(?:['\"/])",
                re.DOTALL,
            )
            has_route_decorator = bool(
                re.search(r"@(?:app|router)\.(?:get|post|put|patch|delete)\s*\(", backend_full)
            )
            if not decorator_re.search(backend_full) and not (
                has_route_decorator and router_prefix_re.search(backend_full)
            ):
                missing_prefixes.append(prefix)
        if missing_prefixes:
            findings.append(
                _finding(
                    "development_api_route_coverage",
                    "MAJOR",
                    "FAIL",
                    (
                        "Backend omits registered domain API route(s) defined in System Design: "
                        + ", ".join(missing_prefixes[:8])
                    ),
                    f"department:{dept.id}",
                )
            )

    # Strict scalability & security gates across generated code.
    sql_injection_re = re.compile(
        r"\.execute\(\s*f['\"]\s*(?:SELECT|INSERT|UPDATE|DELETE)", re.IGNORECASE
    )
    dangerous_exec_re = re.compile(r"(?<![.\w])(?:eval|exec)\s*\(")
    cors_wildcard_creds = (
        'allow_origins=["*"]' in backend_full or "allow_origins=['*']" in backend_full
    ) and "allow_credentials=True" in backend_full
    if cors_wildcard_creds:
        findings.append(
            _finding(
                "backend_insecure_cors",
                "CRITICAL",
                "FAIL",
                "Backend combines wildcard CORS allow_origins=['*'] with allow_credentials=True",
                f"department:{dept.id}",
            )
        )

    sql_files = [i for i in proposed_file_entries if i["path"].lower().endswith(".sql")]
    if design_data_entities and sql_files:
        all_sql = "\n".join(i["content"].upper() for i in sql_files)
        if "CREATE TABLE" not in all_sql or "PRIMARY KEY" not in all_sql:
            findings.append(
                _finding(
                    "database_schema_integrity",
                    "MAJOR",
                    "FAIL",
                    "SQL schema must define CREATE TABLE statements with explicit PRIMARY KEYs",
                    f"path:{sql_files[0]['path']}",
                )
            )
        elif len(design_data_entities) >= 2 and "INDEX" not in all_sql:
            findings.append(
                _finding(
                    "database_scalability_indexes",
                    "MINOR",
                    "WARNING",
                    (
                        "Multi-entity SQL schema defines no CREATE INDEX statements "
                        "(recommended for query scalability)"
                    ),
                    f"path:{sql_files[0]['path']}",
                )
            )

    test_files = [
        i
        for i in proposed_file_entries
        if i["path"].lower().startswith("tests/") and i["path"].lower().endswith(".py")
    ]
    if design_api_contracts and test_files:
        all_tests = "\n".join(i["content"] for i in test_files)
        test_count = len(re.findall(r"(?m)^(?:async\s+)?def\s+test_", all_tests))
        if test_count < 2:
            findings.append(
                _finding(
                    "development_test_depth",
                    "MAJOR",
                    "FAIL",
                    (
                        f"Generated test suite defines only {test_count} test(s); "
                        "minimum 2 tests required when API contracts exist"
                    ),
                    f"path:{test_files[0]['path']}",
                )
            )

    html_has_controls = any(
        i["path"].lower().endswith(".html")
        and any(tok in i["content"].lower() for tok in ("<button", "<form"))
        for i in proposed_file_entries
    )
    js_files = [i for i in proposed_file_entries if i["path"].lower().endswith(".js")]
    if html_has_controls and js_files:
        all_js = "\n".join(i["content"] for i in js_files)
        if not any(tok in all_js for tok in ("addEventListener", ".onclick", ".onsubmit")):
            findings.append(
                _finding(
                    "frontend_interactivity_wired",
                    "MAJOR",
                    "FAIL",
                    "HTML contains buttons/forms but JS registers zero event handlers",
                    f"path:{js_files[0]['path']}",
                )
            )

    # Strict rule: no hardcoded dead, empty, or alert()/console.log() stub buttons or links.
    dead_link_re = re.compile(
        r"<a\b[^>]*\bhref\s*=\s*['\"](?:#|javascript\s*:\s*void\(0\)|)['\"]",
        re.IGNORECASE,
    )
    dead_onclick_re = re.compile(
        r"\bonclick\s*=\s*['\"]\s*(?:|return\s+false\s*;?|void\(0\)\s*;?"
        r"|alert\s*\(|console\.log\s*\()",
        re.IGNORECASE,
    )
    for item in proposed_file_entries:
        p_low = item["path"].lower()
        body = item["content"]
        if p_low.endswith((".html", ".js")):
            if dead_link_re.search(body) or dead_onclick_re.search(body):
                findings.append(
                    _finding(
                        "frontend_no_hardcoded_dead_buttons",
                        "MAJOR",
                        "FAIL",
                        (
                            f"{item['path']} contains hardcoded dead or stub button/link "
                            "(href='#', empty/no-op onclick, alert(), or console.log() handler)"
                        ),
                        f"path:{item['path']}",
                    )
                )

    for item in proposed_file_entries:
        p_low = item["path"].lower()
        body = item["content"]
        if p_low.endswith(".py") and not p_low.startswith("tests/"):
            if sql_injection_re.search(body):
                findings.append(
                    _finding(
                        "backend_sql_injection_risk",
                        "CRITICAL",
                        "FAIL",
                        f"{item['path']} uses f-string SQL inside .execute() (use parameters)",
                        f"path:{item['path']}",
                    )
                )
            if dangerous_exec_re.search(body):
                findings.append(
                    _finding(
                        "backend_unsafe_eval_exec",
                        "CRITICAL",
                        "FAIL",
                        f"{item['path']} calls eval() or exec() (disallowed for security)",
                        f"path:{item['path']}",
                    )
                )
        if p_low.endswith(".js") and "history.pushState(" in body:
            has_safe_guard = (
                "location.hash" in body
                or "try { history.pushState" in body
                or ("try{history.pushState" in body)
            )
            if not has_safe_guard:
                findings.append(
                    _finding(
                        "frontend_sandbox_routing_safety",
                        "MAJOR",
                        "FAIL",
                        (
                            f"{item['path']} calls history.pushState without a try/catch or "
                            "location.hash fallback (breaks clicks in sandboxed previews)"
                        ),
                        f"path:{item['path']}",
                    )
                )
        if any(marker in body for marker in ("NotImplementedError", "TODO:", "FIXME:")):
            findings.append(
                _finding(
                    "development_no_stub_markers",
                    "MINOR",
                    "WARNING",
                    f"{item['path']} contains stub/TODO markers (NotImplementedError/TODO/FIXME)",
                    f"path:{item['path']}",
                )
            )

    per_file_cap = max(450, min(900, 7_500 // max(1, len(proposed_file_entries))))
    proposed_files_preview = [
        {
            "path": item["path"],
            "summary": item["summary"],
            "snippet": item["content"][:per_file_cap],
        }
        for item in proposed_file_entries
    ]
    semantic_ctx = (
        {
            "proposal_paths": sorted(proposal_paths),
            "proposed_files": proposed_files_preview,
            "system_design_contracts": design_api_contracts[:20],
        }
        if parsed_items
        else {}
    )
    return findings, inputs, semantic_ctx


def run_testing_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db,
        dept,
        tasks,
        TestingWorkerResult,
        "testing_result_schema",
        "test_plan_source_traceability",
    )
    all_req_tasks = _department_tasks(db, project_id, "REQUIREMENTS")
    requirement_ids: set[str] = set()
    for req_task in all_req_tasks:
        if req_task.status != "MANAGER_ACCEPTED":
            continue
        req_sub = _accepted_submission_for_task(db, req_task.id)
        if req_sub:
            raw_reqs = req_sub.result.get("requirements", [])
            if isinstance(raw_reqs, list):
                requirement_ids.update(
                    item["id"]
                    for item in raw_reqs
                    if isinstance(item, dict) and isinstance(item.get("id"), str)
                )
    if tasks and all_req_tasks and not requirement_ids:
        findings.append(
            _finding(
                "accepted_requirements_baseline",
                "MAJOR",
                "FAIL",
                "No manager-accepted requirements baseline available for test traceability",
                f"department:{dept.id}",
            )
        )

    required_categories = {
        "FUNCTIONAL",
        "INTEGRATION",
        "SECURITY",
        "PERFORMANCE",
        "RELIABILITY",
        "REGRESSION",
    }
    seen_ids: set[str] = set()
    observed_categories: set[str] = set()
    test_case_count = 0
    test_case_summaries: list[dict[str, str]] = []

    for task, sub, parsed in parsed_items:
        for case in parsed.test_cases:
            test_case_count += 1
            test_case_summaries.append(
                {
                    "id": case.id,
                    "category": case.category,
                    "requirement_ref": case.requirement_ref,
                    "scenario": case.scenario[:300],
                }
            )
            if case.requirement_ref not in requirement_ids:
                findings.append(
                    _finding(
                        "requirement_test_traceability",
                        "MAJOR",
                        "FAIL",
                        (
                            f"Test case {case.id} references unknown requirement "
                            f"{case.requirement_ref}"
                        ),
                        f"submission:{sub.id}",
                    )
                )
            if case.id in seen_ids:
                findings.append(
                    _finding(
                        "unique_test_case_ids",
                        "MAJOR",
                        "FAIL",
                        f"Duplicate test case ID {case.id}",
                        f"submission:{sub.id}",
                    )
                )
            seen_ids.add(case.id)
            observed_categories.add(case.category)
        findings.append(
            _finding(
                "product_test_execution",
                "INFO",
                "NOT_RUN",
                f"Task {task.id} contains test plans only; product-code execution is not run.",
                f"submission:{sub.id}",
            )
        )

    if tasks:
        missing_categories = sorted(required_categories - observed_categories)
        if missing_categories:
            findings.append(
                _finding(
                    "required_test_category_coverage",
                    "MAJOR",
                    "FAIL",
                    f"Test plan is missing categories: {', '.join(missing_categories)}",
                    f"department:{dept.id}",
                )
            )

    semantic_ctx = (
        {
            "test_case_count": test_case_count,
            "categories": sorted(observed_categories),
            "requirement_ids": sorted(requirement_ids),
            "test_cases": test_case_summaries[:100],
        }
        if parsed_items
        else {}
    )
    return findings, inputs, semantic_ctx


def run_deployment_checks(
    db: Session, project_id: str, dept: Department, tasks: list[Task]
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    findings, inputs, parsed_items = _collect_common_task_checks(
        db,
        dept,
        tasks,
        DeploymentWorkerResult,
        "deployment_result_schema",
        "deployment_source_traceability",
    )
    secret_placeholders = ("not configured", "placeholder", "secret manager", "external secret")
    rollback_count = 0
    rollback_summaries: list[dict[str, Any]] = []
    approval_gates: list[str] = []
    config_keys: list[str] = []

    for task, sub, parsed in parsed_items:
        approval_gates.extend(parsed.required_approvals)
        rollback_summaries.extend(
            {"order": s.order, "action": s.action[:160]} for s in parsed.rollback_steps
        )
        config_keys.extend(c.name for c in parsed.infrastructure_config)
        if "PRODUCTION_DEPLOYMENT" not in parsed.required_approvals:
            findings.append(
                _finding(
                    "production_approval_required",
                    "CRITICAL",
                    "FAIL",
                    f"Task {task.id} omits human production approval",
                    f"submission:{sub.id}",
                )
            )
        if not parsed.rollback_steps:
            findings.append(
                _finding(
                    "rollback_plan_required",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} has no rollback plan",
                    f"submission:{sub.id}",
                )
            )
        rollback_count += len(parsed.rollback_steps)
        orders = [step.order for step in parsed.rollback_steps]
        if len(orders) != len(set(orders)):
            findings.append(
                _finding(
                    "unique_rollback_order",
                    "MAJOR",
                    "FAIL",
                    f"Task {task.id} has duplicate rollback step order values",
                    f"submission:{sub.id}",
                )
            )
        for config in parsed.infrastructure_config:
            sensitive_key = any(
                keyword in config.name.lower()
                for keyword in ("secret", "password", "token", "api_key", "credential")
            )
            placeholder_value = any(
                marker in config.value.lower() for marker in secret_placeholders
            )
            token_value = any(pattern.search(config.value) for pattern in SECRET_PATTERNS)
            if token_value or (sensitive_key and not placeholder_value):
                findings.append(
                    _finding(
                        "deployment_secret_safety",
                        "CRITICAL",
                        "FAIL",
                        f"Task {task.id} configuration contains a secret-like value",
                        f"submission:{sub.id}",
                    )
                )
        findings.append(
            _finding(
                "deployment_execution",
                "INFO",
                "NOT_RUN",
                (
                    f"Task {task.id} is a release plan; infrastructure and release checks "
                    "were not executed."
                ),
                f"submission:{sub.id}",
            )
        )

    semantic_ctx = (
        {
            "rollback_count": rollback_count,
            "rollback_steps": rollback_summaries[:20],
            "required_approvals": sorted(set(approval_gates)),
            "infrastructure_keys": config_keys[:20],
            "tasks_checked": len(parsed_items),
        }
        if parsed_items
        else {}
    )
    return findings, inputs, semantic_ctx
