"""Separate worker process: claim assigned tasks, run bounded graphs, submit results."""

import argparse
import json
import logging
import signal
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

from sqlalchemy import select

from multi_agent_sdlc.agents.base import (
    BaseAgent,
    build_worker_task_contract,
    register_default_tools,
)
from multi_agent_sdlc.agents.checkpointing import postgres_checkpointer
from multi_agent_sdlc.core.logging import configure_logging
from multi_agent_sdlc.core.settings import get_settings, validate_production_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import SessionLocal, engine
from multi_agent_sdlc.domain.models import (
    Actor,
    AgentRun,
    Artifact,
    ArtifactVersion,
    Department,
    ReworkPlan,
    ReworkPlanTask,
    Task,
    TaskAssignment,
    TaskAttempt,
    WorkPackage,
)
from multi_agent_sdlc.domain.services import (
    ensure_running,
    queue_message,
    refresh_rework_plan,
    require_row,
    submit_task,
)
from multi_agent_sdlc.orchestration.scheduler import (
    claim_ready_tasks,
    effective_attempt_count,
    recover_expired_leases,
)
from multi_agent_sdlc.orchestration.state_transitions import transition_task
from multi_agent_sdlc.security.tool_gateway import ToolGateway

worker_logger = logging.getLogger("multi_agent_sdlc.worker")


def run_once(actor_id: str) -> int:
    if get_settings().app_env == "development":
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        ensure_running(db)
        recover_expired_leases(db)
        attempts = claim_ready_tasks(db, actor_id)
        db.commit()

    attempt_ids = [a.id for a in attempts]
    for attempt_id in attempt_ids:
        with SessionLocal() as db:
            ensure_running(db)
            attempt = require_row(
                db.get(TaskAttempt, attempt_id), "Claimed task attempt disappeared"
            )
            task = require_row(db.get(Task, attempt.task_id), "Claimed task disappeared")
            package = require_row(
                db.get(WorkPackage, task.work_package_id), "Work package disappeared"
            )
            department = require_row(
                db.get(Department, package.department_id), "Department disappeared"
            )
            actor = require_row(db.get(Actor, actor_id), "Worker actor disappeared")
            run = AgentRun(
                actor_id=actor_id,
                task_id=task.id,
                graph_type="worker",
                thread_id=attempt_id,
                status="RUNNING",
            )
            db.add(run)
            if department.manager_actor_id:
                queue_message(
                    db,
                    department.project_id,
                    actor_id,
                    department.manager_actor_id,
                    task.id,
                    "TASK_ACKNOWLEDGEMENT",
                    {
                        "task_id": task.id,
                        "attempt_id": attempt_id,
                        "attempt_number": attempt.attempt_number,
                    },
                )
            gateway = register_default_tools(ToolGateway(), db)
            contract = build_worker_task_contract(db, task, attempt, department, actor, gateway)
            db.commit()
            run_id = run.id
            task_id = task.id
            project_id = department.project_id
            department_manager_id = department.manager_actor_id
            expected_task_version = task.version

        started = perf_counter()
        try:
            budget = contract.get("execution_budget") or {}
            budget_calls = int(budget.get("max_model_calls", 1))
            budget_steps = int(budget.get("max_steps", 4))
            budget_context_chars = int(budget.get("max_context_chars", 16_000))
            checkpoint_context = (
                postgres_checkpointer()
                if get_settings().database_url.startswith(
                    ("postgresql://", "postgresql+psycopg://", "postgres://")
                )
                else nullcontext(None)
            )
            with checkpoint_context as saver:
                agent = BaseAgent(
                    max_steps=budget_steps,
                    checkpointer=saver,
                    max_model_calls=budget_calls,
                    max_context_chars=budget_context_chars,
                )
                execution = agent.execute(contract, checkpointer=saver, thread_id=attempt_id)
            latency_ms = int((perf_counter() - started) * 1000)

            with SessionLocal() as db:
                ensure_running(db)
                gateway = register_default_tools(ToolGateway(), db)
                logical_name = f"task-output-{task_id}"
                existing_artifact = db.scalar(
                    select(Artifact).where(
                        Artifact.project_id == project_id,
                        Artifact.logical_name == logical_name,
                    )
                )
                latest_version = (
                    db.scalar(
                        select(ArtifactVersion)
                        .where(ArtifactVersion.artifact_id == existing_artifact.id)
                        .order_by(ArtifactVersion.version_number.desc())
                    )
                    if existing_artifact
                    else None
                )
                proposed: Any = gateway.invoke(
                    db,
                    actor_id,
                    "propose_artifact_version",
                    project_id=project_id,
                    task_id=task_id,
                    target_project_id=project_id,
                    proposer_actor_id=actor_id,
                    logical_name=logical_name,
                    artifact_type="task_result",
                    content=json.dumps(execution["result"], sort_keys=True, separators=(",", ":")),
                    target_task_id=task_id,
                    artifact_id=existing_artifact.id if existing_artifact else None,
                    parent_version_id=latest_version.id if latest_version else None,
                )
                _, version = proposed
                submit_task(
                    db,
                    task_id,
                    actor_id,
                    execution["summary"],
                    execution["result"],
                    artifact_version_ids=[version.id],
                    expected_version=expected_task_version,
                )
                run = require_row(db.get(AgentRun, run_id), "Agent run disappeared")
                telemetry = execution.get("telemetry") or {}
                run.status = "SUCCEEDED"
                run.completed_at = datetime.now(UTC)
                run.provider = telemetry.get("provider")
                run.model = telemetry.get("model")
                run.input_tokens = telemetry.get("input_tokens")
                run.output_tokens = telemetry.get("output_tokens")
                run.latency_ms = latency_ms
                run.cost_usd = telemetry.get("cost_usd")
                db.commit()
        except Exception as exc:
            latency_ms = int((perf_counter() - started) * 1000)
            with SessionLocal() as db:
                now = datetime.now(UTC)
                run_row = db.get(AgentRun, run_id)
                if run_row is not None:
                    run_row.status = "FAILED"
                    run_row.completed_at = now
                    run_row.error_code = type(exc).__name__[:64]
                    run_row.latency_ms = latency_ms
                task_row = db.scalar(select(Task).where(Task.id == task_id).with_for_update())
                attempt_row = db.get(TaskAttempt, attempt_id)
                attempt_was_running = attempt_row is not None and attempt_row.status == "RUNNING"
                if attempt_was_running and attempt_row is not None:
                    attempt_row.status = "FAILED"
                    attempt_row.completed_at = now
                if (
                    attempt_was_running
                    and task_row is not None
                    and task_row.status == "IN_PROGRESS"
                    and task_row.version == expected_task_version
                ):
                    next_status = (
                        "READY"
                        if effective_attempt_count(task_row) < get_settings().task_max_attempts
                        else "FAILED"
                    )
                    transition_task(task_row, next_status)
                    if next_status == "FAILED":
                        if department_manager_id:
                            queue_message(
                                db,
                                project_id,
                                actor_id,
                                department_manager_id,
                                task_id,
                                "TASK_FAILURE",
                                {
                                    "task_id": task_id,
                                    "attempt_id": attempt_id,
                                    "error": str(exc)[:300],
                                },
                            )
                        active_plans = list(
                            db.scalars(
                                select(ReworkPlan)
                                .join(ReworkPlanTask)
                                .where(
                                    ReworkPlanTask.task_id == task_id,
                                    ReworkPlan.status == "EXECUTING",
                                )
                            )
                        )
                        for plan in active_plans:
                            refresh_rework_plan(db, plan.id)
                db.commit()
            raise
    return len(attempt_ids)


def run_all_once() -> int:
    """Recover expired leases and process ready tasks across all active worker actors."""
    if get_settings().app_env == "development":
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        ensure_running(db)
        recover_expired_leases(db)
        worker_ids = list(
            db.scalars(
                select(TaskAssignment.actor_id)
                .join(Task, Task.id == TaskAssignment.task_id)
                .join(Actor, Actor.id == TaskAssignment.actor_id)
                .where(
                    Actor.status == "ACTIVE",
                    TaskAssignment.ended_at.is_(None),
                    TaskAssignment.delivery_status == "DELIVERED",
                    Task.status.in_(["READY", "ASSIGNED", "REVISION_REQUIRED"]),
                )
                .distinct()
            ).all()
        )
        db.commit()

    processed = 0
    for wid in worker_ids:
        try:
            processed += run_once(wid)
        except PermissionError:
            worker_logger.warning("Worker paused for actor %s", wid)
            break
        except Exception:
            worker_logger.exception("Worker error while processing tasks for actor %s", wid)
    return processed


def run_loop(*, actor_id: str | None = None, once: bool = False, poll_seconds: float = 2.0) -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_production_settings(settings, require_http_auth=False)
    stop = {"flag": False}

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    worker_logger.info("SDLC worker started (actor_id=%s, once=%s)", actor_id or "ALL", once)
    try:
        while not stop["flag"]:
            try:
                count = run_once(actor_id) if actor_id else run_all_once()
            except PermissionError as exc:
                if once:
                    raise SystemExit(f"Worker paused: {exc}") from exc
                worker_logger.info("Worker paused: %s", exc)
                time.sleep(poll_seconds)
                continue
            if once:
                print(f"Processed {count} task(s)")
                return count
            if not count:
                time.sleep(poll_seconds)
    finally:
        engine.dispose()
        worker_logger.info("SDLC worker stopped cleanly.")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--actor-id", default=None)
    parser.add_argument("--all", action="store_true", help="Poll all active worker actors")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    args = parser.parse_args()
    if not args.actor_id and not args.all:
        parser.error("Provide --actor-id <id> or --all")
    run_loop(actor_id=args.actor_id, once=args.once, poll_seconds=args.poll_seconds)


if __name__ == "__main__":
    main()
