import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.contracts import JudgeReport, StageDecision
from multi_agent_sdlc.agents.graphs import (
    build_judge_graph,
    build_main_manager_graph,
    build_manager_graph,
)
from multi_agent_sdlc.communication.contracts import MessageEnvelope, MessageType
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.domain.models import (
    Actor,
    Approval,
    Artifact,
    ArtifactVersion,
    AuditEvent,
    Department,
    Message,
    OutboxEvent,
    Project,
    ProjectBuild,
    Review,
    ReworkPlan,
    ReworkPlanTask,
    Submission,
    SubmissionArtifact,
    SystemFlag,
    Task,
    TaskAssignment,
    TaskAttempt,
    TaskDependency,
    ValidationRun,
    WorkflowEvent,
    WorkPackage,
)
from multi_agent_sdlc.orchestration.state_transitions import (
    transition_department,
    transition_project_stage,
    transition_project_status,
    transition_task,
)
from multi_agent_sdlc.security.policy import authorize, authorize_system_action
from multi_agent_sdlc.storage.artifact_store import LocalArtifactStore
from multi_agent_sdlc.validation.service import (
    validate_department,
    validate_deployment,
    validate_development,
    validate_planning,
    validate_requirements,
    validate_system_design,
    validate_testing,
)

STAGES = ["REQUIREMENTS", "PLANNING", "SYSTEM_DESIGN", "DEVELOPMENT", "TESTING", "DEPLOYMENT"]
DEPARTMENTS = ["REQUIREMENTS", "PLANNING", "SYSTEM_DESIGN", "DEVELOPMENT", "TESTING", "DEPLOYMENT"]

__all__ = [
    "DEPARTMENTS",
    "HIGH_IMPACT_ACTIONS",
    "STAGES",
    "add_dependency",
    "answer_clarification",
    "authorize_rework_plan",
    "block_task",
    "close_rework_after_validation",
    "close_rework_plan",
    "consume_approval",
    "create_artifact_version",
    "create_project",
    "create_rework_plan",
    "decide_approval",
    "ensure_department_team",
    "ensure_running",
    "get_emergency_stop_state",
    "get_project_audit_events",
    "is_emergency_stop_active",
    "project_tasks",
    "queue_message",
    "record",
    "refresh_rework_plan",
    "request_approval",
    "request_clarification",
    "require_row",
    "review_judge_report",
    "review_submission",
    "set_emergency_stop",
    "start_deployment",
    "start_development",
    "start_planning",
    "start_project",
    "start_system_design",
    "start_testing",
    "submit_task",
    "transition_stage",
    "validate_department",
    "validate_deployment",
    "validate_development",
    "validate_planning",
    "validate_requirements",
    "validate_system_design",
    "validate_testing",
]


def require_row[Row](row: Row | None, message: str) -> Row:
    """Turn a missing database reference into a domain error at the lookup boundary."""
    if row is None:
        raise LookupError(message)
    return row


def is_emergency_stop_active(db: Session | None = None) -> bool:
    if getattr(get_settings(), "emergency_stop", False):
        return True
    if db is not None:
        flag = db.get(SystemFlag, "emergency_stop")
        if flag is not None and isinstance(flag.value_json, dict):
            return bool(flag.value_json.get("enabled", False))
    return False


def get_emergency_stop_state(db: Session) -> dict:
    env_forced = bool(getattr(get_settings(), "emergency_stop", False))
    flag = db.get(SystemFlag, "emergency_stop")
    flag_json = flag.value_json if flag and isinstance(flag.value_json, dict) else {}
    return {
        "enabled": env_forced or bool(flag_json.get("enabled", False)),
        "env_forced": env_forced,
        "reason": str(flag_json.get("reason", "")) if flag_json else "",
        "updated_by_actor_id": flag.updated_by_actor_id if flag else None,
        "updated_at": flag.updated_at if flag else None,
    }


def set_emergency_stop(db: Session, actor_id: str, enabled: bool, reason: str = "") -> dict:
    actor = authorize_system_action(db, actor_id, "emergency_stop_write")
    flag = db.get(SystemFlag, "emergency_stop")
    now = datetime.now(UTC)
    payload = {"enabled": bool(enabled), "reason": reason}
    if flag is None:
        flag = SystemFlag(
            key="emergency_stop",
            value_json=payload,
            updated_by_actor_id=actor.id,
            updated_at=now,
        )
        db.add(flag)
    else:
        flag.value_json = payload
        flag.updated_by_actor_id = actor.id
        flag.updated_at = now
    record(
        db,
        actor.id,
        "set_emergency_stop",
        "system",
        "emergency_stop",
        "ALLOW",
        f"enabled={enabled}; {reason}".strip(),
        project_id=actor.project_id,
    )
    db.flush()
    return get_emergency_stop_state(db)


def ensure_running(db: Session | None = None):
    if is_emergency_stop_active(db):
        raise PermissionError("Emergency stop is active; new work is paused")


def record(
    db: Session,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    decision: str = "ALLOW",
    reason: str = "",
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    approval_id: str | None = None,
    metadata: dict | None = None,
):
    db.add(
        AuditEvent(
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason=reason,
            project_id=project_id,
            task_id=task_id,
            approval_id=approval_id,
            metadata_json=metadata or {},
        )
    )


def _deny_message(db: Session, sender_id: str, receiver_id: str, project_id: str, reason: str):
    record(
        db,
        sender_id,
        "queue_message",
        "message",
        receiver_id,
        "DENY",
        reason,
        project_id=project_id,
    )
    db.flush()
    raise PermissionError(reason)


def queue_message(
    db: Session,
    project_id: str,
    sender_id: str,
    receiver_id: str,
    correlation_id: str,
    message_type: str,
    payload: dict,
    requires_acknowledgement=False,
    outbox_type="MESSAGE_QUEUED",
    idempotency_key: str | None = None,
):
    sender = require_row(db.get(Actor, sender_id), "Message sender not found")
    receiver = require_row(db.get(Actor, receiver_id), "Message receiver not found")
    if sender.status != "ACTIVE" or receiver.status != "ACTIVE":
        _deny_message(db, sender_id, receiver_id, project_id, "Message actors must be ACTIVE")
    if sender.project_id != project_id or receiver.project_id != project_id:
        _deny_message(
            db,
            sender_id,
            receiver_id,
            project_id,
            "Messages cannot cross project boundaries",
        )
    if "_worker_" in sender.role:
        if "_worker_" in receiver.role:
            _deny_message(
                db,
                sender_id,
                receiver_id,
                project_id,
                "Workers cannot communicate directly with other workers",
            )
        if (
            not receiver.role.endswith("_manager")
            or receiver.role == "main_manager"
            or receiver.department_id != sender.department_id
        ):
            _deny_message(
                db,
                sender_id,
                receiver_id,
                project_id,
                "Workers may only message their own department manager",
            )
    if (
        sender.role.endswith("_manager")
        and sender.role != "main_manager"
        and "_worker_" in receiver.role
        and receiver.department_id != sender.department_id
    ):
        _deny_message(
            db,
            sender_id,
            receiver_id,
            project_id,
            "Department managers cannot message workers in another department",
        )

    envelope = MessageEnvelope(
        project_id=UUID(project_id),
        sender_id=UUID(sender_id),
        receiver_id=UUID(receiver_id),
        correlation_id=UUID(correlation_id),
        message_type=MessageType(message_type),
        payload=payload,
        requires_acknowledgement=requires_acknowledgement,
    )
    row = Message(
        id=str(envelope.message_id),
        schema_version=envelope.schema_version,
        correlation_id=str(envelope.correlation_id),
        causation_id=str(envelope.causation_id) if envelope.causation_id else None,
        project_id=str(envelope.project_id),
        sender_id=str(envelope.sender_id),
        receiver_id=str(envelope.receiver_id),
        message_type=envelope.message_type.value,
        priority=envelope.priority,
        payload=envelope.payload,
        requires_acknowledgement=envelope.requires_acknowledgement,
        created_at=envelope.timestamp,
    )
    db.add(row)
    db.flush()
    db.add(
        OutboxEvent(
            event_type=outbox_type,
            aggregate_id=row.id,
            idempotency_key=idempotency_key or f"message:{row.id}",
            payload={**payload, "message_id": row.id},
        )
    )
    return row


def create_project(db: Session, name: str, description: str = ""):
    p = Project(name=name, description=description)
    db.add(p)
    db.flush()
    admin = Actor(role="human_admin", actor_type="human", project_id=p.id)
    approver = Actor(role="human_admin", actor_type="human", project_id=p.id)
    main = Actor(role="main_manager", project_id=p.id)
    validator = Actor(role="independent_validator", actor_type="system", project_id=p.id)
    judge = Actor(role="judge_agent", project_id=p.id)
    db.add_all([admin, approver, main, validator, judge])
    db.flush()
    requirements_manager_id = None
    requirements_worker_ids = []
    for seq, code in enumerate(DEPARTMENTS, 1):
        dept = Department(
            project_id=p.id,
            department_code=code,
            sequence=seq,
            status="ACTIVE" if seq == 1 else "NOT_STARTED",
        )
        db.add(dept)
        db.flush()
        if code == "REQUIREMENTS":
            manager = Actor(role="requirements_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(role="requirements_worker_analyst", department_id=dept.id, project_id=p.id),
                Actor(
                    role="requirements_worker_traceability", department_id=dept.id, project_id=p.id
                ),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
            requirements_manager_id = manager.id
            requirements_worker_ids = [worker.id for worker in workers]
        elif code == "PLANNING":
            manager = Actor(role="planning_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(role="planning_worker_estimator", department_id=dept.id, project_id=p.id),
                Actor(role="planning_worker_risk", department_id=dept.id, project_id=p.id),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
        elif code == "SYSTEM_DESIGN":
            manager = Actor(role="system_design_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(
                    role="system_design_worker_architecture",
                    department_id=dept.id,
                    project_id=p.id,
                ),
                Actor(
                    role="system_design_worker_data",
                    department_id=dept.id,
                    project_id=p.id,
                ),
                Actor(
                    role="system_design_worker_api_security",
                    department_id=dept.id,
                    project_id=p.id,
                ),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
        elif code == "DEVELOPMENT":
            manager = Actor(role="development_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(role="development_worker_frontend", department_id=dept.id, project_id=p.id),
                Actor(role="development_worker_backend", department_id=dept.id, project_id=p.id),
                Actor(role="development_worker_database", department_id=dept.id, project_id=p.id),
                Actor(
                    role="development_worker_auth_security",
                    department_id=dept.id,
                    project_id=p.id,
                ),
                Actor(
                    role="development_worker_integration_review",
                    department_id=dept.id,
                    project_id=p.id,
                ),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
        elif code == "TESTING":
            manager = Actor(role="testing_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(role="testing_worker_functional", department_id=dept.id, project_id=p.id),
                Actor(
                    role="testing_worker_integration_api", department_id=dept.id, project_id=p.id
                ),
                Actor(role="testing_worker_security", department_id=dept.id, project_id=p.id),
                Actor(
                    role="testing_worker_performance_reliability_regression",
                    department_id=dept.id,
                    project_id=p.id,
                ),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
        elif code == "DEPLOYMENT":
            manager = Actor(role="deployment_manager", department_id=dept.id, project_id=p.id)
            workers = [
                Actor(
                    role="deployment_worker_infrastructure_cicd",
                    department_id=dept.id,
                    project_id=p.id,
                ),
                Actor(
                    role="deployment_worker_release_verification",
                    department_id=dept.id,
                    project_id=p.id,
                ),
            ]
            db.add_all([manager, *workers])
            db.flush()
            dept.manager_actor_id = manager.id
    db.add(
        OutboxEvent(
            event_type="PROJECT_CREATED",
            aggregate_id=p.id,
            idempotency_key=f"project-created:{p.id}",
            payload={"project_id": p.id},
        )
    )
    db.flush()
    return p, {
        "human_admin": admin.id,
        "approver": approver.id,
        "main_manager": main.id,
        "judge_agent": judge.id,
        "validator": validator.id,
        "requirements_manager": requirements_manager_id,
        "workers": requirements_worker_ids,
        "planning_manager": db.scalar(
            select(Actor.id).where(Actor.project_id == p.id, Actor.role == "planning_manager")
        ),
        "planning_workers": db.scalars(
            select(Actor.id)
            .where(Actor.project_id == p.id, Actor.role.like("planning_worker_%"))
            .order_by(Actor.role)
        ).all(),
        "system_design_manager": db.scalar(
            select(Actor.id).where(Actor.project_id == p.id, Actor.role == "system_design_manager")
        ),
        "system_design_workers": db.scalars(
            select(Actor.id)
            .where(Actor.project_id == p.id, Actor.role.like("system_design_worker_%"))
            .order_by(Actor.role)
        ).all(),
        "development_manager": db.scalar(
            select(Actor.id).where(Actor.project_id == p.id, Actor.role == "development_manager")
        ),
        "development_workers": db.scalars(
            select(Actor.id)
            .where(Actor.project_id == p.id, Actor.role.like("development_worker_%"))
            .order_by(Actor.role)
        ).all(),
        "testing_manager": db.scalar(
            select(Actor.id).where(Actor.project_id == p.id, Actor.role == "testing_manager")
        ),
        "testing_workers": db.scalars(
            select(Actor.id)
            .where(Actor.project_id == p.id, Actor.role.like("testing_worker_%"))
            .order_by(Actor.role)
        ).all(),
        "deployment_manager": db.scalar(
            select(Actor.id).where(Actor.project_id == p.id, Actor.role == "deployment_manager")
        ),
        "deployment_workers": db.scalars(
            select(Actor.id)
            .where(Actor.project_id == p.id, Actor.role.like("deployment_worker_%"))
            .order_by(Actor.role)
        ).all(),
    }


def ensure_department_team(db: Session, project_id: str, department_code: str):
    """Create the configured team's project identities on demand for older projects."""
    definitions = {
        "PLANNING": ("planning_manager", ["planning_worker_estimator", "planning_worker_risk"]),
        "SYSTEM_DESIGN": (
            "system_design_manager",
            [
                "system_design_worker_architecture",
                "system_design_worker_data",
                "system_design_worker_api_security",
            ],
        ),
        "DEVELOPMENT": (
            "development_manager",
            [
                "development_worker_frontend",
                "development_worker_backend",
                "development_worker_database",
                "development_worker_auth_security",
                "development_worker_integration_review",
            ],
        ),
        "TESTING": (
            "testing_manager",
            [
                "testing_worker_functional",
                "testing_worker_integration_api",
                "testing_worker_security",
                "testing_worker_performance_reliability_regression",
            ],
        ),
        "DEPLOYMENT": (
            "deployment_manager",
            [
                "deployment_worker_infrastructure_cicd",
                "deployment_worker_release_verification",
            ],
        ),
    }
    try:
        manager_role, worker_roles = definitions[department_code]
    except KeyError:
        raise ValueError(f"No runtime team is configured for {department_code}") from None
    dept = require_row(
        db.scalar(
            select(Department).where(
                Department.project_id == project_id,
                Department.department_code == department_code,
            )
        ),
        f"{department_code.title()} department not found",
    )
    manager = db.get(Actor, dept.manager_actor_id) if dept.manager_actor_id else None
    if manager is None:
        manager = db.scalar(
            select(Actor).where(Actor.project_id == project_id, Actor.role == manager_role)
        )
    if manager is None:
        manager = Actor(role=manager_role, department_id=dept.id, project_id=project_id)
        db.add(manager)
        db.flush()
    dept.manager_actor_id = manager.id
    workers = []
    for role in worker_roles:
        worker = db.scalar(select(Actor).where(Actor.project_id == project_id, Actor.role == role))
        if worker is None:
            worker = Actor(role=role, department_id=dept.id, project_id=project_id)
            db.add(worker)
            db.flush()
        workers.append(worker)
    return dept, manager, workers


def project_tasks(db: Session, project_id: str, department_code: str | None = None):
    query = (
        select(Task).join(WorkPackage).join(Department).where(Department.project_id == project_id)
    )
    if department_code is not None:
        query = query.where(Department.department_code == department_code)
    return list(db.scalars(query.order_by(Task.created_at)))


def _upstream_department_summary(db: Session, project_id: str, current_sequence: int) -> dict:
    approved = list(
        db.scalars(
            select(Department)
            .where(
                Department.project_id == project_id,
                Department.sequence < current_sequence,
                Department.status == "APPROVED",
            )
            .order_by(Department.sequence)
        )
    )
    if not approved:
        return {}
    return {"summary": ", ".join(d.department_code for d in approved)}


def start_project(db: Session, project_id: str, actor_id: str):
    ensure_running(db)
    p = db.get(Project, project_id)
    if not p:
        raise LookupError("Project not found")
    dept = require_row(
        db.scalar(
            select(Department).where(
                Department.project_id == project_id, Department.department_code == "REQUIREMENTS"
            )
        ),
        "Requirements department not found",
    )
    authorize(db, actor_id, "start", project_id, department_id=dept.id)
    if p.status != "DRAFT":
        raise ValueError("Project can only be started once")
    manager_plan = build_manager_graph().invoke({"objective": p.description})["plan"]
    if not manager_plan["valid"]:
        raise ValueError("Requirement manager needs a non-empty project objective")
    manager_id = require_row(dept.manager_actor_id, "Requirements manager is not configured")
    pkg = WorkPackage(
        department_id=dept.id, title=manager_plan["work_package"], description=p.description
    )
    db.add(pkg)
    db.flush()
    tasks = [
        Task(
            work_package_id=pkg.id,
            title=spec["title"],
            objective=p.description,
            scope=spec.get("scope", ""),
            acceptance_criteria=spec["acceptance_criteria"],
            execution_budget={"max_model_calls": 1, "max_steps": 4},
        )
        for spec in manager_plan["tasks"]
    ]
    db.add_all(tasks)
    db.flush()
    actors = list(
        db.scalars(
            select(Actor)
            .where(Actor.department_id == dept.id, Actor.role.like("requirements_worker_%"))
            .order_by(Actor.role)
        )
    )
    for task, worker in zip(tasks, actors, strict=True):
        transition_task(task, "ASSIGNED")
        db.add(TaskAssignment(task_id=task.id, actor_id=worker.id, assigned_by=manager_id))
        queue_message(
            db,
            p.id,
            manager_id,
            worker.id,
            task.id,
            "TASK_ASSIGNMENT",
            {
                "task_id": task.id,
                "actor_id": worker.id,
                "objective": task.objective,
                "scope": task.scope,
                "expected_outputs": ["structured requirements"],
                "acceptance_criteria": task.acceptance_criteria,
                "dependencies": [],
                "assigned_role": worker.role,
                "attempt_number": 1,
                "permitted_tools": [
                    "read_task_contract",
                    "read_approved_upstream_artifacts",
                    "propose_artifact_version",
                ],
            },
            True,
            "TASK_ASSIGNMENT",
            f"assign:{task.id}:{worker.id}",
        )
    transition_project_status(p, "ACTIVE")
    db.flush()
    return tasks


def _start_department(db: Session, project_id: str, actor_id: str, department_code: str):
    """Create and assign configured work after the Main Manager stage handoff."""
    ensure_running(db)
    project = require_row(db.get(Project, project_id), "Project not found")
    dept, manager, workers = ensure_department_team(db, project_id, department_code)
    authorize(db, actor_id, "start", project_id, department_id=dept.id)
    if project.current_stage != department_code:
        raise ValueError(f"{department_code} can only start after that stage is active")
    if dept.status != "ACTIVE":
        raise ValueError(f"{department_code} department is not active")
    existing = db.scalar(select(WorkPackage.id).where(WorkPackage.department_id == dept.id))
    if existing:
        raise ValueError(f"{department_code} work has already been created")
    upstream_ctx = _upstream_department_summary(db, project_id, dept.sequence)
    plan = build_manager_graph(department_code).invoke(
        {"objective": project.description, "upstream_context": upstream_ctx}
    )["plan"]
    if not plan["valid"]:
        raise ValueError(f"{department_code.title()} manager needs a non-empty project objective")
    package = WorkPackage(
        department_id=dept.id, title=plan["work_package"], description=project.description
    )
    db.add(package)
    db.flush()
    tasks = [
        Task(
            work_package_id=package.id,
            title=spec["title"],
            objective=project.description,
            scope=spec.get("scope", ""),
            acceptance_criteria=spec["acceptance_criteria"],
            execution_budget={"max_model_calls": 1, "max_steps": 4},
        )
        for spec in plan["tasks"]
    ]
    db.add_all(tasks)
    db.flush()
    for idx, (task, worker, spec) in enumerate(zip(tasks, workers, plan["tasks"], strict=True)):
        dep_indices = [
            dep_idx
            for dep_idx in spec.get("dependencies", [])
            if isinstance(dep_idx, int) and 0 <= dep_idx < len(tasks) and dep_idx != idx
        ]
        dep_ids = [tasks[dep_idx].id for dep_idx in dep_indices]
        for dep_id in dep_ids:
            db.add(
                TaskDependency(
                    task_id=task.id,
                    depends_on_task_id=dep_id,
                    dependency_type="FINISH_TO_START",
                )
            )
        transition_task(task, "WAITING_DEPENDENCIES" if dep_ids else "ASSIGNED")
        db.add(TaskAssignment(task_id=task.id, actor_id=worker.id, assigned_by=manager.id))
        queue_message(
            db,
            project.id,
            manager.id,
            worker.id,
            task.id,
            "TASK_ASSIGNMENT",
            {
                "task_id": task.id,
                "actor_id": worker.id,
                "objective": task.objective,
                "scope": task.scope,
                "expected_outputs": [f"{department_code.lower()} structured deliverable"],
                "acceptance_criteria": task.acceptance_criteria,
                "dependencies": dep_ids,
                "assigned_role": worker.role,
                "attempt_number": 1,
                "permitted_tools": [
                    "read_task_contract",
                    "read_approved_upstream_artifacts",
                    "propose_artifact_version",
                ],
            },
            True,
            "TASK_ASSIGNMENT",
            f"assign:{task.id}:{worker.id}",
        )
    db.flush()
    return {"tasks": tasks, "manager_id": manager.id, "worker_ids": [w.id for w in workers]}


def start_planning(db: Session, project_id: str, actor_id: str):
    return _start_department(db, project_id, actor_id, "PLANNING")


def start_system_design(db: Session, project_id: str, actor_id: str):
    return _start_department(db, project_id, actor_id, "SYSTEM_DESIGN")


def start_development(db: Session, project_id: str, actor_id: str):
    return _start_department(db, project_id, actor_id, "DEVELOPMENT")


def start_testing(db: Session, project_id: str, actor_id: str):
    return _start_department(db, project_id, actor_id, "TESTING")


def start_deployment(db: Session, project_id: str, actor_id: str):
    return _start_department(db, project_id, actor_id, "DEPLOYMENT")


def submit_task(
    db: Session,
    task_id: str,
    actor_id: str,
    summary: str,
    result: dict,
    artifact_version_ids: list[str] | None = None,
    expected_version: int | None = None,
):
    ensure_running(db)
    # Serialize submission against lease recovery and competing worker attempts.
    # Both paths acquire locks in the same Task -> TaskAttempt order.
    task = db.scalar(select(Task).where(Task.id == task_id).with_for_update())
    if not task:
        raise LookupError("Task not found")
    actor = authorize(db, actor_id, "submit", task_id=task_id)
    if expected_version is not None and task.version != expected_version:
        raise ValueError("Stale task version")
    if task.status not in {"READY", "ASSIGNED", "IN_PROGRESS", "REVISION_REQUIRED"}:
        raise ValueError(f"Cannot submit task in {task.status}")

    task_package = require_row(db.get(WorkPackage, task.work_package_id), "Work package not found")
    task_department = require_row(
        db.get(Department, task_package.department_id), "Department not found"
    )

    # Pre-validate supplied artifact versions before mutating task, attempt, or submission rows.
    validated_versions: list[ArtifactVersion] = []
    for version_id in artifact_version_ids or []:
        version = require_row(db.get(ArtifactVersion, version_id), "Artifact version not found")
        artifact = require_row(db.get(Artifact, version.artifact_id), "Artifact not found")
        if artifact.project_id != task_department.project_id:
            raise PermissionError("Submission artifact version is outside the task project")
        if "_worker_" in actor.role and artifact.created_by_task_id != task.id:
            raise PermissionError(
                "Worker may only submit artifacts created in its assigned task context"
            )
        validated_versions.append(version)

    attempt = db.scalar(
        select(TaskAttempt)
        .where(
            TaskAttempt.task_id == task.id,
            TaskAttempt.lease_owner == actor_id,
            TaskAttempt.status == "RUNNING",
        )
        .order_by(TaskAttempt.attempt_number.desc())
        .with_for_update()
    )
    if attempt is not None and attempt.lease_expires_at is not None:
        lease_expires = attempt.lease_expires_at
        if lease_expires.tzinfo is None:
            lease_expires = lease_expires.replace(tzinfo=UTC)
        if lease_expires <= datetime.now(UTC):
            raise ValueError("Task attempt lease has expired; submit a new attempt")

    max_attempts = getattr(get_settings(), "task_max_attempts", 3)
    if attempt is None and task.attempt_count >= max_attempts:
        if task.status == "REVISION_REQUIRED":
            transition_task(task, "READY")
        transition_task(task, "FAILED")
        raise ValueError("Task has exceeded maximum attempts")

    if task.status == "REVISION_REQUIRED":
        transition_task(task, "READY")
    if task.status == "READY":
        transition_task(task, "ASSIGNED")
    if task.status == "ASSIGNED":
        transition_task(task, "IN_PROGRESS")

    if attempt is None:
        task.attempt_count += 1
        attempt = TaskAttempt(
            task_id=task.id,
            attempt_number=task.attempt_count,
            status="RUNNING",
            lease_owner=actor_id,
            lease_expires_at=datetime.now(UTC),
        )
        db.add(attempt)
        db.flush()

    attempt.status = "SUBMITTED"
    attempt.completed_at = datetime.now(UTC)
    sub = Submission(attempt_id=attempt.id, summary=summary, result=result)
    db.add(sub)
    db.flush()

    for version in validated_versions:
        db.add(SubmissionArtifact(submission_id=sub.id, artifact_version_id=version.id))

    if not artifact_version_ids:
        logical_name = f"task-output-{task.id}"
        existing_artifact = db.scalar(
            select(Artifact).where(
                Artifact.project_id == task_department.project_id,
                Artifact.logical_name == logical_name,
            )
        )
        latest = (
            db.scalar(
                select(ArtifactVersion)
                .where(ArtifactVersion.artifact_id == existing_artifact.id)
                .order_by(ArtifactVersion.version_number.desc())
            )
            if existing_artifact
            else None
        )
        _, version = create_artifact_version(
            db,
            task_department.project_id,
            actor_id,
            logical_name,
            "task_result",
            json.dumps(result, sort_keys=True, separators=(",", ":")),
            artifact_id=existing_artifact.id if existing_artifact else None,
            parent_version_id=latest.id if latest else None,
            task_id=task.id,
        )
        db.add(SubmissionArtifact(submission_id=sub.id, artifact_version_id=version.id))

    transition_task(task, "SUBMITTED")
    transition_task(task, "UNDER_REVIEW")
    db.add(
        OutboxEvent(
            event_type="TASK_SUBMITTED",
            aggregate_id=task.id,
            idempotency_key=f"submit:{attempt.id}",
            payload={"submission_id": sub.id, "task_id": task.id},
        )
    )
    manager_id = require_row(
        task_department.manager_actor_id, "Department manager is not configured"
    )
    queue_message(
        db,
        task_department.project_id,
        actor_id,
        manager_id,
        task.id,
        "TASK_COMPLETION",
        {
            "task_id": task.id,
            "submission_id": sub.id,
            "summary": summary,
            "evidence": result.get("evidence", []),
        },
        True,
    )
    db.flush()
    return sub


def block_task(db: Session, task_id: str, actor_id: str, reason: str):
    ensure_running(db)
    task = db.get(Task, task_id)
    if not task:
        raise LookupError("Task not found")
    actor = authorize(db, actor_id, "read_task", task_id=task_id)
    if task.status not in {"ASSIGNED", "IN_PROGRESS"}:
        raise ValueError("Only assigned or running tasks can be blocked")
    transition_task(task, "BLOCKED")
    record(
        db,
        actor_id,
        "block_task",
        "task",
        task_id,
        reason=reason,
        project_id=actor.project_id,
        task_id=task_id,
    )
    return task


def request_clarification(db: Session, task_id: str, actor_id: str, question: str):
    ensure_running(db)
    task = db.get(Task, task_id)
    if not task:
        raise LookupError("Task not found")
    actor = authorize(db, actor_id, "read_task", task_id=task_id)
    wp = require_row(db.get(WorkPackage, task.work_package_id), "Work package not found")
    dept = require_row(db.get(Department, wp.department_id), "Department not found")
    manager_id = require_row(dept.manager_actor_id, "Department manager is not configured")
    if task.status in {"ASSIGNED", "IN_PROGRESS"}:
        transition_task(task, "BLOCKED")
    if task.status != "BLOCKED":
        raise ValueError("Clarification can only be requested for an active task")
    return queue_message(
        db,
        dept.project_id,
        actor.id,
        manager_id,
        task.id,
        "CLARIFICATION_REQUEST",
        {"task_id": task.id, "question": question},
        True,
    )


def answer_clarification(db: Session, task_id: str, actor_id: str, response: str):
    ensure_running(db)
    task = db.get(Task, task_id)
    if not task:
        raise LookupError("Task not found")
    actor = authorize(db, actor_id, "review", task_id=task_id)
    if not actor.role.endswith("_manager"):
        raise PermissionError("Only the department manager may answer this clarification")
    if task.status != "BLOCKED":
        raise ValueError("Task is not awaiting clarification")
    worker = require_row(
        db.scalar(
            select(TaskAssignment.actor_id).where(
                TaskAssignment.task_id == task.id, TaskAssignment.ended_at.is_(None)
            )
        ),
        "Task has no active worker assignment",
    )
    message = queue_message(
        db,
        require_row(actor.project_id, "Actor has no project"),
        actor_id,
        worker,
        task.id,
        "PROGRESS_UPDATE",
        {"task_id": task.id, "answer": response},
    )
    transition_task(task, "IN_PROGRESS")
    return message


def review_submission(
    db: Session, submission_id: str, actor_id: str, decision: str, feedback: str = ""
):
    ensure_running(db)
    sub = require_row(db.get(Submission, submission_id), "Submission not found")
    task = db.scalar(select(Task).join(TaskAttempt).where(TaskAttempt.id == sub.attempt_id))
    if not task or decision not in {"ACCEPT", "REVISE"}:
        raise ValueError("Invalid submission or review decision")
    reviewer = authorize(db, actor_id, "review", task_id=task.id)
    if "_worker_" in reviewer.role:
        raise PermissionError("Workers cannot review or accept tasks")
    db.add(
        Review(
            submission_id=sub.id,
            reviewer_id=actor_id,
            decision="MANAGER_ACCEPTED" if decision == "ACCEPT" else "REVISION_REQUIRED",
            feedback=feedback,
        )
    )
    transition_task(task, "MANAGER_ACCEPTED" if decision == "ACCEPT" else "REVISION_REQUIRED")
    links = db.scalars(
        select(SubmissionArtifact).where(SubmissionArtifact.submission_id == sub.id)
    ).all()
    for link in links:
        version = require_row(
            db.get(ArtifactVersion, link.artifact_version_id), "Artifact version not found"
        )
        if decision == "ACCEPT":
            older = db.scalars(
                select(ArtifactVersion).where(
                    ArtifactVersion.artifact_id == version.artifact_id,
                    ArtifactVersion.status == "APPROVED",
                    ArtifactVersion.id != version.id,
                )
            ).all()
            for old_version in older:
                old_version.status = "SUPERSEDED"
            version.status, version.approved_by = "APPROVED", actor_id
        else:
            version.status = "REJECTED"
    assignment = require_row(
        db.scalar(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task.id, TaskAssignment.ended_at.is_(None)
            )
        ),
        "Task has no active worker assignment",
    )
    task_package = require_row(db.get(WorkPackage, task.work_package_id), "Work package not found")
    department = require_row(db.get(Department, task_package.department_id), "Department not found")
    queue_message(
        db,
        department.project_id,
        actor_id,
        assignment.actor_id,
        task.id,
        "TASK_ACCEPTED" if decision == "ACCEPT" else "REVISION_REQUEST",
        {"task_id": task.id, "decision": decision, "feedback": feedback},
        True,
    )
    if decision == "ACCEPT":
        # Unblock normal TaskDependency tasks waiting on this task when all prerequisites pass.
        dependent_links = list(
            db.scalars(
                select(TaskDependency).where(
                    TaskDependency.depends_on_task_id == task.id,
                    TaskDependency.dependency_type != "INFORMATIONAL",
                )
            )
        )
        for dep_link in dependent_links:
            dep_task = db.get(Task, dep_link.task_id)
            if dep_task is None or dep_task.status != "WAITING_DEPENDENCIES":
                continue
            prereq_ids = list(
                db.scalars(
                    select(TaskDependency.depends_on_task_id).where(
                        TaskDependency.task_id == dep_task.id,
                        TaskDependency.dependency_type != "INFORMATIONAL",
                    )
                )
            )
            prereqs_done = all(
                (pt := db.get(Task, pid)) is not None and pt.status == "MANAGER_ACCEPTED"
                for pid in prereq_ids
            )
            rework_waiting = (
                db.scalar(
                    select(ReworkPlanTask.id)
                    .join(ReworkPlan, ReworkPlanTask.rework_plan_id == ReworkPlan.id)
                    .where(
                        ReworkPlanTask.task_id == dep_task.id,
                        ReworkPlanTask.status == "WAITING",
                        ReworkPlan.status == "EXECUTING",
                    )
                )
                is not None
            )
            if prereqs_done and not rework_waiting:
                transition_task(dep_task, "READY")

        plans = list(
            db.scalars(
                select(ReworkPlan)
                .join(ReworkPlanTask)
                .where(ReworkPlanTask.task_id == task.id, ReworkPlan.status == "EXECUTING")
            )
        )
        for plan in plans:
            refresh_rework_plan(db, plan.id)
    return task


def transition_stage(db: Session, project_id: str, actor_id: str, approval_id: str | None = None):
    ensure_running(db)
    p = db.get(Project, project_id)
    if not p:
        raise LookupError("Project not found")
    actor = authorize(db, actor_id, "transition", project_id)
    if actor.role != "main_manager":
        raise PermissionError("Only Main Manager may transition workflow stages")
    if p.status == "RELEASE_READY":
        raise ValueError("Project is already release ready")
    idx = STAGES.index(p.current_stage)
    current = require_row(
        db.scalar(
            select(Department).where(
                Department.project_id == project_id, Department.department_code == p.current_stage
            )
        ),
        "Current department not found",
    )
    latest_validation = db.scalar(
        select(ValidationRun)
        .where(ValidationRun.department_id == current.id)
        .order_by(ValidationRun.created_at.desc())
    )
    tasks = project_tasks(db, project_id, p.current_stage)
    open_rework = list(
        db.scalars(
            select(ReworkPlan).where(
                ReworkPlan.project_id == project_id,
                ReworkPlan.status.notin_(["CLOSED", "REJECTED", "CANCELLED", "FAILED"]),
            )
        )
    )
    blocking_rework: list[ReworkPlan] = []
    for plan in open_rework:
        if plan.status != "EXECUTING":
            blocking_rework.append(plan)
            continue
        plan_rows = db.execute(
            select(ReworkPlanTask.status, Department.sequence)
            .join(Task, ReworkPlanTask.task_id == Task.id)
            .join(WorkPackage, Task.work_package_id == WorkPackage.id)
            .join(Department, WorkPackage.department_id == Department.id)
            .where(ReworkPlanTask.rework_plan_id == plan.id)
        ).all()
        has_incomplete_here = any(
            row_status != "COMPLETE" and seq <= current.sequence for row_status, seq in plan_rows
        )
        has_downstream_tasks = any(seq > current.sequence for _st, seq in plan_rows)
        if has_incomplete_here or not has_downstream_tasks or idx + 1 >= len(STAGES):
            blocking_rework.append(plan)

    resolved_approval: Approval | None = None
    human_approvals_present = True
    if p.current_stage == "DEPLOYMENT":
        human_approvals_present = False
        if latest_validation and latest_validation.status == "PASS":
            if approval_id is not None:
                resolved_approval = db.get(Approval, approval_id)
            else:
                resolved_approval = db.scalar(
                    select(Approval)
                    .where(
                        Approval.project_id == p.id,
                        Approval.action_type == "PRODUCTION_DEPLOYMENT",
                        Approval.status == "APPROVED",
                    )
                    .order_by(Approval.decided_at.desc())
                )
            if resolved_approval is not None:
                expires = resolved_approval.expires_at
                if expires and expires.tzinfo is None:
                    expires = expires.replace(tzinfo=UTC)
                not_expired = expires is None or expires > datetime.now(UTC)
                human_approvals_present = bool(
                    resolved_approval.project_id == p.id
                    and resolved_approval.action_type == "PRODUCTION_DEPLOYMENT"
                    and resolved_approval.status == "APPROVED"
                    and resolved_approval.target_resource_id in {p.id, current.id}
                    and resolved_approval.target_version == latest_validation.id
                    and not_expired
                )

    gates = StageDecision.model_validate(
        build_main_manager_graph().invoke(
            {
                "stage_approved": current.status == "APPROVED",
                "validation_passed": bool(latest_validation and latest_validation.status == "PASS"),
                "all_tasks_accepted": not any(t.status != "MANAGER_ACCEPTED" for t in tasks),
                "human_approvals_present": human_approvals_present,
                "current_stage": p.current_stage,
                "tasks_count": len(tasks),
                "latest_validation_findings": (
                    latest_validation.findings if latest_validation else []
                ),
                "active_rework_plans": [{"id": r.id, "status": r.status} for r in blocking_rework],
            }
        )["decision"]
    )
    if not gates.transition_permitted:
        raise ValueError("Stage gates are not satisfied")
    latest_validation = require_row(latest_validation, "Validation run not found")
    if idx + 1 >= len(STAGES):
        assert resolved_approval is not None
        consume_approval(
            db,
            resolved_approval.id,
            actor_id,
            "PRODUCTION_DEPLOYMENT",
            resolved_approval.target_resource_id,
            resolved_approval.target_version,
        )
        transition_project_status(p, "RELEASE_READY")
        record(
            db,
            actor_id,
            "mark_release_ready",
            "project",
            p.id,
            reason="Deployment plan validated and human approval consumed; no release was executed",
            project_id=p.id,
            approval_id=resolved_approval.id,
        )
        db.add(
            OutboxEvent(
                event_type="PROJECT_RELEASE_READY",
                aggregate_id=p.id,
                idempotency_key=f"release-ready:{p.id}:{resolved_approval.id}",
                payload={
                    "project_id": p.id,
                    "stage": p.current_stage,
                    "validation_id": latest_validation.id,
                    "approval_id": resolved_approval.id,
                    "execution_status": "NOT_RUN",
                },
            )
        )
        # Auto-package completed project build ZIP when valid Development deliverables exist.
        from multi_agent_sdlc.orchestration.project_builder import (
            ensure_completed_project_zip,
        )

        try:
            with db.begin_nested():
                ensure_completed_project_zip(db, p.id, actor_id)
        except (ValueError, LookupError, PermissionError, OSError):
            pass
        return p
    target = STAGES[idx + 1]
    next_dept = require_row(
        db.scalar(
            select(Department).where(
                Department.project_id == project_id, Department.department_code == target
            )
        ),
        "Next department not found",
    )
    db.add(
        WorkflowEvent(
            project_id=project_id,
            from_stage=p.current_stage,
            to_stage=target,
            authorized_by=actor_id,
            evidence_refs=[latest_validation.id],
        )
    )
    if next_dept.status != "ACTIVE":
        transition_department(next_dept, "ACTIVE")
    transition_project_stage(p, current.department_code, target)
    db.add(
        OutboxEvent(
            event_type="STAGE_TRANSITIONED",
            aggregate_id=p.id,
            idempotency_key=f"stage:{p.id}:{target}:{latest_validation.id}",
            payload={"from": current.department_code, "to": target},
        )
    )
    if next_dept.manager_actor_id:
        queue_message(
            db,
            project_id,
            actor_id,
            next_dept.manager_actor_id,
            latest_validation.id,
            "ARTIFACT_HANDOFF",
            {
                "from_stage": current.department_code,
                "to_stage": target,
                "validation_id": latest_validation.id,
                "approved_artifact_versions": latest_validation.input_versions,
            },
            requires_acknowledgement=False,
        )
    return p


def add_dependency(
    db: Session,
    task_id: str,
    dependency_id: str,
    dependency_type: str = "FINISH_TO_START",
    actor_id: str | None = None,
) -> TaskDependency:
    ensure_running(db)
    if dependency_type not in {"FINISH_TO_START", "BLOCKING", "INFORMATIONAL"}:
        raise ValueError(f"Unsupported dependency type: {dependency_type}")
    if task_id == dependency_id:
        raise ValueError("A task cannot depend on itself")
    tasks = {t.id: t for t in db.scalars(select(Task))}
    if task_id not in tasks or dependency_id not in tasks:
        raise LookupError("Task not found")
    task_projects = {}
    for item_id in (task_id, dependency_id):
        item = tasks[item_id]
        package = require_row(db.get(WorkPackage, item.work_package_id), "Work package not found")
        department = require_row(db.get(Department, package.department_id), "Department not found")
        task_projects[item_id] = department.project_id
    if task_projects[task_id] != task_projects[dependency_id]:
        raise PermissionError("Task dependencies cannot cross project boundaries")
    if actor_id is not None:
        authorize(
            db,
            actor_id,
            "create_task",
            project_id=task_projects[task_id],
            task_id=task_id,
        )
    existing = db.scalar(
        select(TaskDependency).where(
            TaskDependency.task_id == task_id,
            TaskDependency.depends_on_task_id == dependency_id,
        )
    )
    if existing is not None:
        raise ValueError("Task dependency already exists")

    graph: dict[str, set[str]] = {}
    for d in db.scalars(select(TaskDependency)):
        graph.setdefault(d.task_id, set()).add(d.depends_on_task_id)
    graph.setdefault(task_id, set()).add(dependency_id)

    def reaches(node, target, seen):
        if node == target:
            return True
        if node in seen:
            return False
        seen.add(node)
        return any(reaches(n, target, seen) for n in graph.get(node, ()))

    if reaches(dependency_id, task_id, set()):
        raise ValueError("Dependency cycle rejected")
    dep = TaskDependency(
        task_id=task_id,
        depends_on_task_id=dependency_id,
        dependency_type=dependency_type,
    )
    db.add(dep)
    db.flush()
    return dep


def create_rework_plan(
    db: Session,
    project_id: str,
    actor_id: str,
    task_ids: list[str],
    dependencies: dict,
    evidence: list[dict] | None = None,
):
    ensure_running(db)
    authorize(db, actor_id, "rework", project_id)
    if not task_ids:
        raise ValueError("Rework plan must include at least one task")
    if set(dependencies) - set(task_ids):
        raise ValueError("Rework dependency list contains an unknown task")
    selected_tasks: dict[str, Task] = {}
    affected_depts: dict[str, Department] = {}
    for task_id in task_ids:
        rework_task = require_row(db.get(Task, task_id), "Rework task not found")
        pkg = require_row(
            db.get(WorkPackage, rework_task.work_package_id), "Work package not found"
        )
        dept = require_row(db.get(Department, pkg.department_id), "Department not found")
        if dept.project_id != project_id:
            raise PermissionError("Rework tasks must belong to the requested project")
        if rework_task.status not in {
            "ASSIGNED",
            "READY",
            "MANAGER_ACCEPTED",
            "REVISION_REQUIRED",
            "FAILED",
        }:
            raise ValueError(f"Task {task_id} must be quiescent before rework planning")
        selected_tasks[task_id] = rework_task
        affected_depts[dept.id] = dept
    graph = {task: set(dependencies.get(task, [])) for task in task_ids}
    for task, deps in graph.items():
        if task in deps or any(dep not in graph for dep in deps):
            raise ValueError("Invalid rework dependency graph")
    visiting, visited = set(), set()

    def visit(n):
        if n in visiting:
            raise ValueError("Rework dependency cycle rejected")
        if n not in visited:
            visiting.add(n)
            for d in graph[n]:
                visit(d)
            visiting.remove(n)
            visited.add(n)

    for n in graph:
        visit(n)

    evidence_refs = list(evidence or [])
    for task_id, selected_task in selected_tasks.items():
        evidence_refs.append(
            {
                "kind": "task_state",
                "task_id": selected_task.id,
                "status": selected_task.status,
                "version": selected_task.version,
                "attempt_count": selected_task.attempt_count,
            }
        )
        for dep_row in db.scalars(
            select(TaskDependency).where(
                or_(
                    TaskDependency.task_id == task_id,
                    TaskDependency.depends_on_task_id == task_id,
                )
            )
        ):
            evidence_refs.append(
                {
                    "kind": "task_dependency",
                    "task_id": dep_row.task_id,
                    "depends_on_task_id": dep_row.depends_on_task_id,
                    "dependency_type": dep_row.dependency_type,
                }
            )
        attempts = list(
            db.scalars(
                select(TaskAttempt)
                .where(TaskAttempt.task_id == task_id)
                .order_by(TaskAttempt.attempt_number)
            )
        )
        for attempt in attempts:
            evidence_refs.append(
                {
                    "kind": "task_attempt",
                    "task_id": task_id,
                    "attempt_id": attempt.id,
                    "attempt_number": attempt.attempt_number,
                    "status": attempt.status,
                }
            )
            submission = db.scalar(select(Submission).where(Submission.attempt_id == attempt.id))
            if submission is None:
                continue
            evidence_refs.append(
                {
                    "kind": "submission",
                    "task_id": task_id,
                    "attempt_number": attempt.attempt_number,
                    "submission_id": submission.id,
                }
            )
            reviews = db.scalars(
                select(Review)
                .where(Review.submission_id == submission.id)
                .order_by(Review.reviewed_at)
            )
            evidence_refs.extend(
                {
                    "kind": "review",
                    "task_id": task_id,
                    "submission_id": submission.id,
                    "review_id": review.id,
                    "decision": review.decision,
                    "reviewer_id": review.reviewer_id,
                }
                for review in reviews
            )
            links = db.scalars(
                select(SubmissionArtifact).where(SubmissionArtifact.submission_id == submission.id)
            )
            for link in links:
                version = require_row(
                    db.get(ArtifactVersion, link.artifact_version_id), "Artifact version not found"
                )
                evidence_refs.append(
                    {
                        "kind": "artifact_version",
                        "task_id": task_id,
                        "submission_id": submission.id,
                        "artifact_version_id": version.id,
                        "version_number": version.version_number,
                        "content_hash": version.content_hash,
                        "status": version.status,
                    }
                )

    validation_findings: list[dict] = []
    for dept in affected_depts.values():
        latest_val = db.scalar(
            select(ValidationRun)
            .where(ValidationRun.department_id == dept.id)
            .order_by(ValidationRun.created_at.desc())
        )
        if latest_val is None:
            continue
        for finding in latest_val.findings or []:
            if isinstance(finding, dict) and finding.get("status") in {
                "FAIL",
                "NEEDS_HUMAN_REVIEW",
            }:
                item = {
                    "kind": "validation_finding",
                    "department_code": dept.department_code,
                    "check_id": finding.get("check_id", ""),
                    "severity": finding.get("severity", ""),
                    "status": finding.get("status", ""),
                    "description": finding.get("description", ""),
                }
                validation_findings.append(item)
                evidence_refs.append(item)

    report = build_judge_graph().invoke(
        {
            "evidence": evidence_refs,
            "dependencies": {key: list(val) for key, val in graph.items()},
            "findings": validation_findings,
        }
    )["report"]
    judge_report = JudgeReport.model_validate(
        {
            **report,
            "task_ids": task_ids,
            "evidence_refs": evidence_refs,
        }
    )
    if not judge_report.dependency_graph_valid:
        raise ValueError("Judge rejected an invalid dependency graph")
    plan_status = "HUMAN_REVIEW_REQUIRED" if judge_report.human_review_required else "PLAN_PROPOSED"
    plan = ReworkPlan(
        project_id=project_id,
        requested_by=actor_id,
        strategy=judge_report.strategy,
        judge_report=judge_report.model_dump(),
        status=plan_status,
    )
    db.add(plan)
    db.flush()
    for planned_task_id in task_ids:
        db.add(
            ReworkPlanTask(
                rework_plan_id=plan.id,
                task_id=planned_task_id,
                depends_on=list(graph[planned_task_id]),
                status="WAITING" if graph[planned_task_id] else "READY",
            )
        )

    judge_id = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project_id,
            Actor.role == "judge_agent",
            Actor.status == "ACTIVE",
        )
    )
    main_mgr_id = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project_id,
            Actor.role == "main_manager",
            Actor.status == "ACTIVE",
        )
    )
    human_admin_id = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project_id,
            Actor.role == "human_admin",
            Actor.status == "ACTIVE",
        )
    )
    if judge_id and main_mgr_id:
        queue_message(
            db,
            project_id,
            judge_id,
            main_mgr_id,
            plan.id,
            "JUDGEMENT_REPORT",
            {
                "rework_plan_id": plan.id,
                "responsibility": judge_report.responsibility,
                "strategy": judge_report.strategy,
                "human_review_required": judge_report.human_review_required,
            },
        )
    if judge_report.human_review_required and main_mgr_id and human_admin_id:
        queue_message(
            db,
            project_id,
            main_mgr_id,
            human_admin_id,
            plan.id,
            "HUMAN_ESCALATION",
            {
                "rework_plan_id": plan.id,
                "responsibility": judge_report.responsibility,
                "reason": judge_report.analysis_summary,
            },
        )
    return plan


def review_judge_report(db: Session, plan_id: str, actor_id: str, decision: str, reason: str):
    ensure_running(db)
    plan = db.scalar(select(ReworkPlan).where(ReworkPlan.id == plan_id).with_for_update())
    actor = db.get(Actor, actor_id)
    if not plan or not actor:
        raise LookupError("Plan or actor not found")
    if (
        actor.role != "human_admin"
        or actor.status != "ACTIVE"
        or actor.project_id != plan.project_id
    ):
        record(
            db,
            actor_id,
            "review_judge_report",
            "rework_plan",
            plan_id,
            "DENY",
            "Human project administrator required",
            project_id=plan.project_id,
        )
        raise PermissionError("A human project administrator must review inconclusive judgment")
    if plan.status != "HUMAN_REVIEW_REQUIRED" or decision not in {"APPROVE", "REJECT"}:
        raise ValueError("Plan is not awaiting a valid human review")
    new_status = "PLAN_PROPOSED" if decision == "APPROVE" else "REJECTED"
    revised_report = {
        **plan.judge_report,
        "human_review": decision,
        "human_review_reason": reason,
    }
    # The status predicate is a second-line guard for databases that do not
    # support row-level SELECT FOR UPDATE (for example SQLite test databases).
    result = cast(
        CursorResult[Any],
        db.execute(
            update(ReworkPlan)
            .where(
                ReworkPlan.id == plan.id,
                ReworkPlan.status == "HUMAN_REVIEW_REQUIRED",
            )
            .values(status=new_status, judge_report=revised_report)
            .execution_options(synchronize_session=False)
        ),
    )
    if result.rowcount != 1:
        raise ValueError("Judge report was already reviewed by another administrator")
    plan.judge_report = revised_report
    plan.status = new_status
    db.add(
        Approval(
            project_id=plan.project_id,
            requested_by=plan.requested_by,
            approver_id=actor_id,
            action_type="REVIEW_REWORK_JUDGEMENT",
            target_resource_id=plan.id,
            target_version="1",
            request_payload={"reason": reason},
            status=decision,
            decided_at=datetime.now(UTC),
            decision_reason=reason,
        )
    )
    record(
        db,
        actor_id,
        "review_judge_report",
        "rework_plan",
        plan_id,
        "ALLOW",
        decision,
        project_id=plan.project_id,
    )
    return plan


def authorize_rework_plan(db: Session, plan_id: str, actor_id: str):
    ensure_running(db)
    plan = db.scalar(select(ReworkPlan).where(ReworkPlan.id == plan_id).with_for_update())
    if not plan:
        raise LookupError("Rework plan not found")
    authorize(db, actor_id, "rework", plan.project_id)
    actor = require_row(db.get(Actor, actor_id), "Actor not found")
    if actor.role != "main_manager":
        raise PermissionError("Only Main Manager may authorize a rework plan")
    if plan.status != "PLAN_PROPOSED":
        raise ValueError("Human review must pass before Main Manager authorization")
    if (plan.judge_report or {}).get("dependency_graph_valid") is not True:
        raise ValueError("Rework plan cannot be authorized without a valid Judge dependency graph")
    authorization_result = cast(
        CursorResult[Any],
        db.execute(
            update(ReworkPlan)
            .where(
                ReworkPlan.id == plan.id,
                ReworkPlan.status == "PLAN_PROPOSED",
            )
            .values(status="PLAN_AUTHORIZED", authorized_by=actor_id)
            .execution_options(synchronize_session=False)
        ),
    )
    if authorization_result.rowcount != 1:
        raise ValueError("Rework plan was already authorized by another request")
    plan.authorized_by = actor_id
    plan.status = "PLAN_AUTHORIZED"

    affected_depts: list[Department] = []
    items = list(db.scalars(select(ReworkPlanTask).where(ReworkPlanTask.rework_plan_id == plan_id)))
    for item in items:
        t = require_row(db.get(Task, item.task_id), "Rework task not found")
        pkg = require_row(db.get(WorkPackage, t.work_package_id), "Work package not found")
        dept = require_row(db.get(Department, pkg.department_id), "Department not found")
        if dept not in affected_depts:
            affected_depts.append(dept)
        if item.depends_on:
            item.status = "WAITING"
            if t.status in {"FAILED", "REVISION_REQUIRED"}:
                transition_task(t, "READY")
            if t.status != "WAITING_DEPENDENCIES":
                transition_task(t, "WAITING_DEPENDENCIES")
        else:
            item.status = "READY"
            if t.status in {"MANAGER_ACCEPTED", "FAILED", "REVISION_REQUIRED", "BLOCKED"}:
                transition_task(t, "READY")
            elif t.status not in {"READY", "ASSIGNED", "IN_PROGRESS"}:
                raise ValueError(f"Task {t.id} is not eligible for rework scheduling")
        budget = dict(t.execution_budget or {})
        rework_rounds = int(budget.get("rework_rounds", 0)) + 1
        if rework_rounds > 5:
            raise ValueError(f"Task {t.id} exceeded maximum authorized rework rounds (5)")
        budget["rework_rounds"] = rework_rounds
        budget["rework_attempt_offset"] = t.attempt_count
        t.execution_budget = budget

    # Backward rework propagation across departments and project stage/status.
    if affected_depts:
        earliest_dept = min(affected_depts, key=lambda d: d.sequence)
        all_project_depts = list(
            db.scalars(
                select(Department)
                .where(Department.project_id == plan.project_id)
                .order_by(Department.sequence)
            )
        )
        for dept in all_project_depts:
            if dept.sequence >= earliest_dept.sequence and dept.status in {
                "APPROVED",
                "SUBMITTED",
                "VALIDATING",
            }:
                transition_department(dept, "ACTIVE")
        project = require_row(db.get(Project, plan.project_id), "Project not found")
        if project.status == "RELEASE_READY":
            transition_project_status(project, "ACTIVE")
        if project.current_stage != earliest_dept.department_code:
            db.add(
                WorkflowEvent(
                    project_id=project.id,
                    from_stage=project.current_stage,
                    to_stage=earliest_dept.department_code,
                    authorized_by=actor_id,
                    evidence_refs=[plan.id],
                )
            )
            transition_project_stage(project, project.current_stage, earliest_dept.department_code)
        record(
            db,
            actor_id,
            "backward_rework_propagation",
            "rework_plan",
            plan.id,
            "ALLOW",
            f"Reverted stage to {earliest_dept.department_code}",
            project_id=plan.project_id,
        )

    plan.status = "EXECUTING"
    db.add(
        OutboxEvent(
            event_type="REWORK_PLAN_AUTHORIZED",
            aggregate_id=plan.id,
            idempotency_key=f"rework-authorized:{plan.id}",
            payload={"plan_id": plan.id},
        )
    )
    for dept in affected_depts:
        if dept.manager_actor_id:
            queue_message(
                db,
                plan.project_id,
                actor_id,
                dept.manager_actor_id,
                plan.id,
                "PARALLELISM_DECISION",
                {
                    "rework_plan_id": plan.id,
                    "strategy": plan.strategy,
                    "department_code": dept.department_code,
                },
            )
    return plan


def refresh_rework_plan(db: Session, plan_id: str):
    plan = db.get(ReworkPlan, plan_id)
    if not plan or plan.status != "EXECUTING":
        raise ValueError("Rework plan is not executing")
    items = list(db.scalars(select(ReworkPlanTask).where(ReworkPlanTask.rework_plan_id == plan_id)))
    states = {item.task_id: item for item in items}
    task_map: dict[str, Task] = {}

    for item in items:
        task = require_row(db.get(Task, item.task_id), "Rework task not found")
        task_map[item.task_id] = task
        if task.status == "MANAGER_ACCEPTED":
            item.status = "COMPLETE"
        elif task.status == "FAILED":
            item.status = "FAILED"

    if any(item.status == "FAILED" for item in items):
        plan.status = "FAILED"
        return plan

    for item in items:
        task = task_map[item.task_id]
        if item.status == "WAITING" and all(
            dep in states and states[dep].status == "COMPLETE" for dep in item.depends_on
        ):
            item.status = "READY"
            if task.status != "READY":
                transition_task(task, "READY")

    if items and all(item.status == "COMPLETE" for item in items):
        plan.status = "INTEGRATION"
    return plan


def close_rework_after_validation(db: Session, plan_id: str, validation_id: str):
    plan = db.get(ReworkPlan, plan_id)
    validation = db.get(ValidationRun, validation_id)
    if not plan or not validation or plan.status != "INTEGRATION":
        raise ValueError("Rework integration or validation run is unavailable")
    plan.status = "REVALIDATION"
    if validation.status == "PASS":
        plan.status = "CLOSED"
    elif validation.status == "NEEDS_HUMAN_REVIEW":
        plan.status = "HUMAN_REVIEW_REQUIRED"
    else:
        plan.status = "FAILED"
    return plan


def close_rework_plan(
    db: Session, plan_id: str, actor_id: str, validation_id: str | None = None
) -> ReworkPlan:
    ensure_running(db)
    plan = db.get(ReworkPlan, plan_id)
    if not plan:
        raise LookupError("Rework plan not found")
    actor = authorize(db, actor_id, "rework", plan.project_id)
    if actor.role not in {"main_manager", "human_admin", "independent_validator"}:
        raise PermissionError("Actor cannot close rework plans")

    resolved_validation_id = validation_id
    if resolved_validation_id is None:
        dept_ids = list(
            db.scalars(
                select(WorkPackage.department_id)
                .join(Task, Task.work_package_id == WorkPackage.id)
                .join(ReworkPlanTask, ReworkPlanTask.task_id == Task.id)
                .where(ReworkPlanTask.rework_plan_id == plan.id)
            )
        )
        latest_val = (
            db.scalar(
                select(ValidationRun)
                .where(ValidationRun.department_id.in_(dept_ids))
                .order_by(ValidationRun.created_at.desc())
            )
            if dept_ids
            else None
        )
        if latest_val is None:
            raise ValueError("No validation run available to close rework plan")
        resolved_validation_id = latest_val.id

    closed = close_rework_after_validation(db, plan.id, resolved_validation_id)
    record(
        db,
        actor_id,
        "close_rework_plan",
        "rework_plan",
        plan.id,
        "ALLOW",
        f"status={closed.status}",
        project_id=plan.project_id,
    )
    return closed


HIGH_IMPACT_ACTIONS = {
    "PRODUCTION_DEPLOYMENT",
    "DESTRUCTIVE_DATABASE_CHANGE",
    "SECURITY_POLICY_CHANGE",
    "PRIVILEGED_ACCESS",
    "SENSITIVE_DATA_EXPORT",
}


def request_approval(
    db: Session,
    project_id: str,
    actor_id: str,
    action_type: str,
    target_resource_id: str,
    target_version: str,
    approver_id: str,
    request_payload: dict,
):
    ensure_running(db)
    requester = authorize(db, actor_id, "read", project_id)
    approver = db.get(Actor, approver_id)
    if action_type not in HIGH_IMPACT_ACTIONS:
        raise ValueError("Approval action is not a recognized high-impact operation")
    if requester.role not in {"human_admin", "main_manager"}:
        raise PermissionError(
            "Only project administrators or Main Manager may request this approval"
        )
    if (
        not approver
        or approver.role != "human_admin"
        or approver.status != "ACTIVE"
        or approver.project_id != project_id
    ):
        raise PermissionError("An active project human administrator must approve the request")
    if approver.id == actor_id:
        raise PermissionError("Requester cannot approve their own high-impact request")
    row = Approval(
        project_id=project_id,
        requested_by=actor_id,
        approver_id=approver_id,
        action_type=action_type,
        target_resource_id=target_resource_id,
        target_version=target_version,
        request_payload=request_payload,
        status="PENDING",
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    db.add(row)
    db.flush()
    db.add(
        OutboxEvent(
            event_type="APPROVAL_REQUESTED",
            aggregate_id=row.id,
            idempotency_key=f"approval:{row.id}",
            payload={"approval_id": row.id, "action_type": action_type},
        )
    )
    queue_message(
        db,
        project_id,
        actor_id,
        approver_id,
        row.id,
        "APPROVAL_REQUEST",
        {
            "approval_id": row.id,
            "action_type": action_type,
            "target_resource_id": target_resource_id,
            "target_version": target_version,
        },
        requires_acknowledgement=True,
    )
    return row


def decide_approval(
    db: Session, approval_id: str, actor_id: str, decision: str, target_version: str, reason: str
):
    ensure_running(db)
    approval = db.scalar(select(Approval).where(Approval.id == approval_id).with_for_update())
    actor = db.get(Actor, actor_id)
    if not approval or not actor:
        raise LookupError("Approval or actor not found")
    if (
        actor.status != "ACTIVE"
        or actor.role != "human_admin"
        or actor.id != approval.approver_id
        or actor.project_id != approval.project_id
    ):
        record(
            db,
            actor_id,
            "decide_approval",
            "approval",
            approval_id,
            "DENY",
            "Active named project administrator required",
            project_id=approval.project_id,
            approval_id=approval_id,
        )
        raise PermissionError("An active named project administrator must decide this approval")
    if approval.status != "PENDING":
        raise ValueError("Approval is no longer pending")
    expires = approval.expires_at
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if expires and expires <= now:
        approval.status = "EXPIRED"
        raise ValueError("Approval request has expired")
    if target_version != approval.target_version:
        raise ValueError("Approval target version does not match")
    if decision not in {"APPROVE", "REJECT"}:
        raise ValueError("Decision must be APPROVE or REJECT")

    new_status = "APPROVED" if decision == "APPROVE" else "REJECTED"
    result = cast(
        CursorResult[Any],
        db.execute(
            update(Approval)
            .where(
                Approval.id == approval_id,
                Approval.status == "PENDING",
                Approval.approver_id == actor.id,
                Approval.project_id == actor.project_id,
                Approval.target_version == target_version,
                or_(Approval.expires_at.is_(None), Approval.expires_at > now),
            )
            .values(status=new_status, decided_at=now, decision_reason=reason)
            .execution_options(synchronize_session=False)
        ),
    )
    if result.rowcount != 1:
        raise ValueError("Approval was already decided or expired by another request")
    approval.status = new_status
    approval.decided_at = now
    approval.decision_reason = reason
    record(
        db,
        actor_id,
        "decide_approval",
        "approval",
        approval_id,
        "ALLOW",
        decision,
        project_id=approval.project_id,
        approval_id=approval_id,
    )
    return approval


def consume_approval(
    db: Session,
    approval_id: str,
    actor_id: str,
    action_type: str,
    target_resource_id: str,
    target_version: str,
):
    ensure_running(db)
    approval = db.scalar(select(Approval).where(Approval.id == approval_id).with_for_update())
    actor = db.get(Actor, actor_id)
    if not actor or actor.role != "main_manager" or actor.status != "ACTIVE":
        record(
            db,
            actor_id,
            "consume_approval",
            "approval",
            approval_id,
            "DENY",
            "Active Main Manager identity required",
            project_id=approval.project_id if approval else None,
            approval_id=approval_id,
        )
        raise PermissionError("Only an active Main Manager may consume a high-impact approval")
    if not approval or approval.status != "APPROVED":
        raise PermissionError("An approved, unused approval is required")
    if actor.project_id != approval.project_id:
        record(
            db,
            actor_id,
            "consume_approval",
            "approval",
            approval_id,
            "DENY",
            "Project scope mismatch",
            project_id=approval.project_id,
            approval_id=approval_id,
        )
        raise PermissionError("Approval belongs to another project")
    expires = approval.expires_at
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if expires and expires <= now:
        approval.status = "EXPIRED"
        raise PermissionError("Approval has expired")
    if (approval.action_type, approval.target_resource_id, approval.target_version) != (
        action_type,
        target_resource_id,
        target_version,
    ):
        raise PermissionError("Approval scope does not match the requested action")

    # The conditional UPDATE is the final single-use guard. It remains safe even
    # when callers race from separate application processes.
    result = cast(
        CursorResult[Any],
        db.execute(
            update(Approval)
            .where(
                Approval.id == approval_id,
                Approval.status == "APPROVED",
                Approval.project_id == actor.project_id,
                Approval.action_type == action_type,
                Approval.target_resource_id == target_resource_id,
                Approval.target_version == target_version,
                or_(Approval.expires_at.is_(None), Approval.expires_at > now),
            )
            .values(status="CONSUMED")
            .execution_options(synchronize_session=False)
        ),
    )
    if result.rowcount != 1:
        raise PermissionError("Approval was already consumed or expired by another request")
    approval.status = "CONSUMED"
    record(
        db,
        actor_id,
        "consume_approval",
        "approval",
        approval_id,
        "ALLOW",
        action_type,
        project_id=approval.project_id,
        approval_id=approval_id,
    )
    return approval


def create_artifact_version(
    db: Session,
    project_id: str,
    actor_id: str,
    logical_name: str,
    artifact_type: str,
    content: str,
    artifact_id: str | None = None,
    parent_version_id: str | None = None,
    task_id: str | None = None,
):
    ensure_running(db)
    actor = db.get(Actor, actor_id)
    if actor and "_worker_" in actor.role:
        if not task_id:
            raise PermissionError("Workers must bind proposed artifacts to an assigned task")
        authorize(db, actor_id, "submit", task_id=task_id)
        task = require_row(db.get(Task, task_id), "Task not found")
        task_package = require_row(
            db.get(WorkPackage, task.work_package_id), "Work package not found"
        )
        task_department = require_row(
            db.get(Department, task_package.department_id), "Department not found"
        )
        task_project = task_department.project_id
        if task_project != project_id:
            raise PermissionError("Task is outside the requested project")
    else:
        authorize(db, actor_id, "read", project_id)
    project = db.get(Project, project_id)
    if not project:
        raise LookupError("Project not found")
    if len(content.encode("utf-8")) > 1_000_000:
        raise ValueError("Artifact exceeds 1 MB limit")
    if artifact_id:
        artifact = db.get(Artifact, artifact_id)
        if not artifact or artifact.project_id != project_id:
            raise PermissionError("Artifact is outside project scope")
        if actor and "_worker_" in actor.role and artifact.created_by_task_id != task_id:
            raise PermissionError("Worker may only revise an artifact from its assigned task")
        latest = db.scalar(
            select(ArtifactVersion)
            .where(ArtifactVersion.artifact_id == artifact_id)
            .order_by(ArtifactVersion.version_number.desc())
        )
        if (latest.id if latest else None) != parent_version_id:
            raise ValueError("Stale artifact parent version")
        number = latest.version_number + 1 if latest else 1
    else:
        dept = require_row(
            db.scalar(
                select(Department).where(
                    Department.project_id == project_id,
                    Department.department_code == project.current_stage,
                )
            ),
            "Current department not found",
        )
        artifact = Artifact(
            project_id=project_id,
            artifact_type=artifact_type,
            logical_name=logical_name,
            owner_department_id=dept.id,
            created_by_task_id=task_id if actor and "_worker_" in actor.role else None,
        )
        db.add(artifact)
        db.flush()
        number = 1
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    root = get_settings().artifact_root.resolve()
    storage_key = f"{artifact.id}/{digest}.txt"
    LocalArtifactStore(root).put(storage_key, content.encode("utf-8"))
    version = ArtifactVersion(
        artifact_id=artifact.id,
        version_number=number,
        parent_version_id=parent_version_id,
        storage_key=storage_key,
        content_hash=digest,
        created_by=actor_id,
    )
    db.add(version)
    db.flush()
    return artifact, version


def get_project_audit_events(
    db: Session,
    project_id: str,
    decision: str | None = None,
    limit: int = 200,
) -> list[AuditEvent]:
    task_ids = (
        select(Task.id)
        .join(WorkPackage)
        .join(Department)
        .where(Department.project_id == project_id)
    )
    approval_ids = select(Approval.id).where(Approval.project_id == project_id)
    rework_ids = select(ReworkPlan.id).where(ReworkPlan.project_id == project_id)
    build_ids = select(ProjectBuild.id).where(ProjectBuild.project_id == project_id)
    dept_ids = select(Department.id).where(Department.project_id == project_id)

    stmt = select(AuditEvent).where(
        or_(
            AuditEvent.project_id == project_id,
            AuditEvent.resource_id == project_id,
            AuditEvent.resource_id.in_(task_ids),
            AuditEvent.resource_id.in_(approval_ids),
            AuditEvent.resource_id.in_(rework_ids),
            AuditEvent.resource_id.in_(build_ids),
            AuditEvent.resource_id.in_(dept_ids),
        )
    )
    if decision:
        stmt = stmt.where(AuditEvent.decision == decision)
    return list(db.scalars(stmt.order_by(AuditEvent.timestamp.asc()).limit(limit)))
