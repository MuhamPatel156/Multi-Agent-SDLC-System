from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.domain.models import (
    Actor,
    Department,
    ReworkPlan,
    ReworkPlanTask,
    Task,
    TaskAssignment,
    TaskAttempt,
    TaskDependency,
    WorkPackage,
)
from multi_agent_sdlc.domain.services import ensure_running, queue_message
from multi_agent_sdlc.orchestration.state_transitions import transition_task

SCHEDULER_CLAIM_LOCK_ID = 0x53444C43


def effective_attempt_count(task: Task) -> int:
    """Count attempts since the latest Judge-authorized rework cycle.

    Preserves monotonic task.attempt_count for TaskAttempt uniqueness and audit
    history while granting a bounded retry budget to each authorized rework.
    """
    offset = int((task.execution_budget or {}).get("rework_attempt_offset", 0))
    return max(0, task.attempt_count - max(0, offset))


def claim_ready_tasks(db: Session, worker_id: str, limit: int | None = None):
    ensure_running()
    settings = get_settings()
    cap = min(limit or settings.task_concurrency, settings.task_concurrency)
    now = datetime.now(UTC)
    # Serialize the global active-count check across independent PostgreSQL workers.
    # This lock lives only for the short claim transaction, never during agent execution.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(SCHEDULER_CLAIM_LOCK_ID)))
    ensure_running(db)
    active_count = len(
        db.scalars(
            select(TaskAttempt.id).where(
                TaskAttempt.status == "RUNNING", TaskAttempt.lease_expires_at > now
            )
        ).all()
    )
    cap = min(cap, max(0, settings.task_concurrency - active_count))
    if cap == 0:
        return []
    assigned = select(TaskAssignment.task_id).where(
        TaskAssignment.actor_id == worker_id,
        TaskAssignment.ended_at.is_(None),
        TaskAssignment.delivery_status == "DELIVERED",
    )
    statement = (
        select(Task)
        .where(Task.id.in_(assigned), Task.status.in_(["READY", "ASSIGNED", "REVISION_REQUIRED"]))
        .with_for_update(skip_locked=True)
        .limit(50)
    )
    candidates = list(db.scalars(statement))
    claimed = []
    for task in candidates:
        waiting_rework = db.scalar(
            select(ReworkPlanTask.id)
            .join(ReworkPlan, ReworkPlanTask.rework_plan_id == ReworkPlan.id)
            .where(
                ReworkPlanTask.task_id == task.id,
                ReworkPlanTask.status == "WAITING",
                ReworkPlan.status == "EXECUTING",
            )
        )
        if waiting_rework is not None:
            continue
        if task.status == "REVISION_REQUIRED":
            transition_task(task, "READY")
        dependencies = db.scalars(
            select(TaskDependency).where(
                TaskDependency.task_id == task.id,
                TaskDependency.dependency_type != "INFORMATIONAL",
            )
        ).all()
        dependency_blocked = False
        for dependency in dependencies:
            dependency_task = db.get(Task, dependency.depends_on_task_id)
            if dependency_task is None or dependency_task.status != "MANAGER_ACCEPTED":
                dependency_blocked = True
                break
        if dependency_blocked:
            if task.status != "WAITING_DEPENDENCIES":
                transition_task(task, "WAITING_DEPENDENCIES")
            continue
        if effective_attempt_count(task) >= settings.task_max_attempts:
            transition_task(task, "FAILED")
            package = db.get(WorkPackage, task.work_package_id)
            dept = db.get(Department, package.department_id) if package else None
            if dept and dept.manager_actor_id:
                main_mgr = db.scalar(
                    select(Actor.id).where(
                        Actor.project_id == dept.project_id,
                        Actor.role == "main_manager",
                        Actor.status == "ACTIVE",
                    )
                )
                if main_mgr:
                    queue_message(
                        db,
                        dept.project_id,
                        dept.manager_actor_id,
                        main_mgr,
                        task.id,
                        "TASK_FAILURE",
                        {
                            "task_id": task.id,
                            "reason": "Exceeded maximum task attempts",
                            "attempt_count": task.attempt_count,
                        },
                    )
            continue
        live = db.scalar(
            select(TaskAttempt.id).where(
                TaskAttempt.task_id == task.id,
                TaskAttempt.status == "RUNNING",
                TaskAttempt.lease_expires_at > now,
            )
        )
        if live:
            continue
        task.attempt_count += 1
        transition_task(task, "IN_PROGRESS")
        attempt = TaskAttempt(
            task_id=task.id,
            attempt_number=task.attempt_count,
            status="RUNNING",
            lease_owner=worker_id,
            lease_expires_at=now + timedelta(seconds=settings.task_lease_seconds),
        )
        db.add(attempt)
        db.flush()
        claimed.append(attempt)
        if len(claimed) >= cap:
            break
    return claimed


def recover_expired_leases(db: Session):
    """Expire abandoned leases without racing the worker's completion handler.

    Lock order matches worker.py: lock the Task row first, then its TaskAttempt.
    Candidate IDs are read optimistically; every candidate is rechecked after the
    locks are acquired because another worker may have completed or reclaimed it.
    """
    now = datetime.now(UTC)
    candidate_ids = list(
        db.scalars(
            select(TaskAttempt.id)
            .where(TaskAttempt.status == "RUNNING", TaskAttempt.lease_expires_at <= now)
            .order_by(TaskAttempt.id)
        )
    )
    settings = get_settings()
    recovered: list[TaskAttempt] = []
    for attempt_id in candidate_ids:
        task_id = db.scalar(select(TaskAttempt.task_id).where(TaskAttempt.id == attempt_id))
        if task_id is None:
            continue

        # Match the worker error/submit path's Task -> TaskAttempt lock order so
        # lease recovery serializes cleanly with an in-flight submit_task instead
        # of silently skipping an expired lease when submit_task rolls back.
        task = db.scalar(select(Task).where(Task.id == task_id).with_for_update())
        if task is None:
            continue
        attempt = db.scalar(
            select(TaskAttempt).where(TaskAttempt.id == attempt_id).with_for_update()
        )
        if attempt is None or attempt.status != "RUNNING" or attempt.lease_expires_at is None:
            continue
        lease_expires = attempt.lease_expires_at
        if lease_expires.tzinfo is None:
            lease_expires = lease_expires.replace(tzinfo=UTC)
        if lease_expires > now:
            continue

        attempt.status = "EXPIRED"
        attempt.completed_at = now
        recovered.append(attempt)
        if task.status == "IN_PROGRESS":
            transition_task(
                task,
                "READY" if effective_attempt_count(task) < settings.task_max_attempts else "FAILED",
            )
    return recovered
