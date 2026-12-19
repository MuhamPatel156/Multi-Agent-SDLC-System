from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.domain.models import (
    Actor,
    AuditEvent,
    Department,
    Task,
    TaskAssignment,
    WorkPackage,
)


class Denied(PermissionError):
    pass


def authorize(
    db: Session,
    actor_id: str,
    action: str,
    project_id: str | None = None,
    task_id: str | None = None,
    department_id: str | None = None,
) -> Actor:
    actor = db.get(Actor, actor_id)
    allowed = False
    resolved_project_id = project_id
    dept: Department | None = None

    if task_id:
        task = db.get(Task, task_id)
        wp = db.get(WorkPackage, task.work_package_id) if task else None
        dept = db.get(Department, wp.department_id) if wp else None
        if resolved_project_id is None and dept is not None:
            resolved_project_id = dept.project_id
    elif department_id:
        dept = db.get(Department, department_id)
        if resolved_project_id is None and dept is not None:
            resolved_project_id = dept.project_id

    if resolved_project_id is None and actor is not None:
        resolved_project_id = actor.project_id

    if actor and actor.status == "ACTIVE":
        project_ok = project_id is None or actor.project_id == project_id
        if actor.role == "human_admin" and project_ok:
            allowed = action in {
                "read",
                "read_task",
                "start",
                "review",
                "rework",
                "build",
                "create_task",
                "emergency_stop",
            }
            if task_id and allowed:
                allowed = bool(dept and dept.project_id == actor.project_id)
        elif actor.role == "main_manager" and project_ok:
            allowed = action in {
                "read",
                "read_task",
                "start",
                "transition",
                "review",
                "rework",
                "build",
                "create_task",
                "emergency_stop",
            }
            if task_id and allowed:
                allowed = bool(dept and dept.project_id == actor.project_id)
        elif actor.role == "independent_validator" and project_ok:
            allowed = action in {"read", "validate"}
        elif actor.role == "judge_agent" and project_ok:
            allowed = action in {"read", "read_task", "rework"}
            if task_id and allowed:
                allowed = bool(dept and dept.project_id == actor.project_id)
        elif actor.role.endswith("_manager") and project_ok:
            allowed = action in {"read", "read_task", "start", "create_task", "review", "rework"}
            if department_id is not None and allowed:
                allowed = bool(
                    dept
                    and dept.id == actor.department_id
                    and (project_id is None or dept.project_id == project_id)
                )
            if task_id and allowed:
                allowed = bool(
                    dept
                    and dept.id == actor.department_id
                    and (project_id is None or dept.project_id == project_id)
                )
        elif "_worker_" in actor.role and action in {"read_task", "submit"} and task_id:
            assigned = (
                db.scalar(
                    select(TaskAssignment.id).where(
                        TaskAssignment.task_id == task_id,
                        TaskAssignment.actor_id == actor_id,
                        TaskAssignment.ended_at.is_(None),
                        TaskAssignment.delivery_status == "DELIVERED",
                    )
                )
                is not None
            )
            allowed = bool(
                assigned
                and dept
                and actor.project_id == dept.project_id
                and project_ok
                and (actor.department_id is None or actor.department_id == dept.id)
            )
    reason = (
        "role, project, department, or assignment policy denied action"
        if not allowed
        else "policy allowed"
    )
    resource_type = (
        "task" if task_id else "department" if department_id and not project_id else "project"
    )
    db.add(
        AuditEvent(
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=task_id or project_id or department_id or "unknown",
            project_id=resolved_project_id,
            task_id=task_id,
            decision="ALLOW" if allowed else "DENY",
            reason=reason,
        )
    )
    db.flush()
    if not allowed:
        raise Denied(reason)
    if actor is None:
        raise Denied("unknown actor")
    return actor


def authorize_system_action(db: Session, actor_id: str, action: str) -> Actor:
    actor = db.get(Actor, actor_id)
    allowed = False
    if actor and actor.status == "ACTIVE":
        if action == "emergency_stop_read":
            allowed = True
        elif action == "emergency_stop_write":
            allowed = actor.role in {"human_admin", "main_manager"}
    reason = "policy allowed" if allowed else "role or actor status denied system action"
    db.add(
        AuditEvent(
            actor_id=actor_id,
            project_id=actor.project_id if actor else None,
            action=action,
            resource_type="system",
            resource_id="emergency_stop",
            decision="ALLOW" if allowed else "DENY",
            reason=reason,
        )
    )
    db.flush()
    if not allowed or actor is None:
        raise Denied(reason)
    return actor
