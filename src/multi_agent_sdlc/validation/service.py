from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.domain.models import (
    Actor,
    Department,
    Project,
    ReworkPlan,
    ReworkPlanTask,
    Task,
    ValidationRun,
    WorkPackage,
)
from multi_agent_sdlc.orchestration.state_transitions import transition_department
from multi_agent_sdlc.security.policy import authorize
from multi_agent_sdlc.validation.deterministic import (
    _department_tasks,
    run_deployment_checks,
    run_development_checks,
    run_planning_checks,
    run_requirements_checks,
    run_system_design_checks,
    run_testing_checks,
)
from multi_agent_sdlc.validation.semantic import AISemanticEvaluator

VALIDATOR_VERSIONS: dict[str, str] = {
    "REQUIREMENTS": "requirements-v2",
    "PLANNING": "planning-v2",
    "SYSTEM_DESIGN": "system-design-v2",
    "DEVELOPMENT": "development-v2",
    "TESTING": "testing-plan-v2",
    "DEPLOYMENT": "deployment-plan-v2",
}

_CHECKERS = {
    "REQUIREMENTS": run_requirements_checks,
    "PLANNING": run_planning_checks,
    "SYSTEM_DESIGN": run_system_design_checks,
    "DEVELOPMENT": run_development_checks,
    "TESTING": run_testing_checks,
    "DEPLOYMENT": run_deployment_checks,
}


def validate_department(
    db: Session,
    project_id: str,
    department_code: str,
    actor_id: str,
    *,
    semantic_evaluator: AISemanticEvaluator | None = None,
) -> ValidationRun:
    from multi_agent_sdlc.domain.services import (
        close_rework_after_validation,
        ensure_running,
        queue_message,
        require_row,
    )

    ensure_running(db)
    authorize(db, actor_id, "validate", project_id)
    if department_code not in _CHECKERS:
        raise ValueError(f"Unsupported department code for validation: {department_code}")

    dept = require_row(
        db.scalar(
            select(Department).where(
                Department.project_id == project_id,
                Department.department_code == department_code,
            )
        ),
        f"{department_code.replace('_', ' ').title()} department not found",
    )

    if dept.status == "APPROVED":
        transition_department(dept, "ACTIVE")
    if dept.status not in {"ACTIVE", "SUBMITTED"}:
        raise ValueError(
            f"{department_code} department cannot be validated in status {dept.status}"
        )
    if dept.status == "ACTIVE":
        transition_department(dept, "SUBMITTED")
    transition_department(dept, "VALIDATING")

    tasks = _department_tasks(db, project_id, department_code)
    det_findings, input_versions, semantic_context = _CHECKERS[department_code](
        db, project_id, dept, tasks
    )

    findings = list(det_findings)
    if tasks and semantic_context:
        project_row = db.get(Project, project_id)
        enriched_ctx = dict(semantic_context)
        if project_row is not None and "project_objective" not in enriched_ctx:
            enriched_ctx["project_objective"] = project_row.description[:2000]
        evaluator = semantic_evaluator or AISemanticEvaluator()
        findings.extend(evaluator.evaluate(department_code, enriched_ctx))

    has_fail = any(f.get("status") == "FAIL" for f in findings)
    has_human_review = any(f.get("status") == "NEEDS_HUMAN_REVIEW" for f in findings)
    status = "FAIL" if has_fail else "NEEDS_HUMAN_REVIEW" if has_human_review else "PASS"

    run = ValidationRun(
        department_id=dept.id,
        validator_version=VALIDATOR_VERSIONS[department_code],
        status=status,
        input_versions=input_versions,
        findings=findings,
        completed_at=datetime.now(UTC),
    )
    db.add(run)
    db.flush()

    transition_department(dept, "APPROVED" if status == "PASS" else "ACTIVE")

    # Close any ReworkPlan in INTEGRATION whose departments are now validated.
    integration_plans = list(
        db.scalars(
            select(ReworkPlan).where(
                ReworkPlan.project_id == project_id,
                ReworkPlan.status == "INTEGRATION",
            )
        )
    )
    for plan in integration_plans:
        plan_dept_ids = set(
            db.scalars(
                select(WorkPackage.department_id)
                .join(Task, Task.work_package_id == WorkPackage.id)
                .join(ReworkPlanTask, ReworkPlanTask.task_id == Task.id)
                .where(ReworkPlanTask.rework_plan_id == plan.id)
            )
        )
        if dept.id in plan_dept_ids:
            all_plan_depts_approved = all(
                (d := db.get(Department, did)) is not None and d.status == "APPROVED"
                for did in plan_dept_ids
            )
            if status != "PASS" or all_plan_depts_approved:
                close_rework_after_validation(db, plan.id, run.id)

    recipient_id = (
        db.scalar(
            select(Actor.id).where(
                Actor.project_id == project_id,
                Actor.role == "main_manager",
                Actor.status == "ACTIVE",
            )
        )
        or dept.manager_actor_id
    )
    if recipient_id:
        queue_message(
            db,
            project_id,
            actor_id,
            recipient_id,
            run.id,
            "VALIDATION_REPORT",
            {
                "validation_id": run.id,
                "department_code": department_code,
                "status": status,
                "findings_count": len(findings),
                "input_versions": input_versions,
            },
            requires_acknowledgement=False,
        )

    db.flush()
    return run


def validate_requirements(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "REQUIREMENTS", actor_id)


def validate_planning(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "PLANNING", actor_id)


def validate_system_design(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "SYSTEM_DESIGN", actor_id)


def validate_development(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "DEVELOPMENT", actor_id)


def validate_testing(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "TESTING", actor_id)


def validate_deployment(db: Session, project_id: str, actor_id: str) -> ValidationRun:
    return validate_department(db, project_id, "DEPLOYMENT", actor_id)
