from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.base import build_worker_task_contract, register_default_tools
from multi_agent_sdlc.agents.provider import MockProvider
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.domain.models import (
    Actor,
    AgentRun,
    ArtifactVersion,
    AuditEvent,
    Department,
    Message,
    ReworkPlan,
    ReworkPlanTask,
    Task,
    TaskAssignment,
    TaskAttempt,
)
from multi_agent_sdlc.domain.services import (
    add_dependency,
    authorize_rework_plan,
    close_rework_plan,
    create_project,
    create_rework_plan,
    refresh_rework_plan,
    review_judge_report,
    review_submission,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    submit_task,
    transition_stage,
)
from multi_agent_sdlc.orchestration.scheduler import claim_ready_tasks, recover_expired_leases
from multi_agent_sdlc.orchestration.state_transitions import transition_task
from multi_agent_sdlc.security.tool_gateway import ToolGateway
from multi_agent_sdlc.validation.service import validate_department
from tests.conftest import IsolatedRuntime


def _req_result(req_id: str = "REQ-SCH-1") -> dict:
    return {
        "requirements": [
            {
                "id": req_id,
                "statement": "Scheduler and worker lifecycle must be deterministic",
                "source": "Project brief",
                "acceptance_criteria": ["Task attempts and dependencies advance cleanly"],
                "verification_method": "TEST",
            }
        ],
        "evidence": [{"type": "source", "ref": "project.description"}],
    }


def test_scheduler_reclaims_revision_required_skips_in_progress_and_enforces_max_attempts(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    settings = Settings(
        artifact_root=art_root,
        llm_provider="mock",
        task_max_attempts=2,
        task_concurrency=4,
        task_lease_seconds=300,
    )
    with (
        patch("multi_agent_sdlc.domain.services.get_settings", return_value=settings),
        patch("multi_agent_sdlc.orchestration.scheduler.get_settings", return_value=settings),
    ):
        project, ids = create_project(db, "Scheduler Edge", "Verify scheduler state transitions")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        # Submit and request revision on tasks[0] -> attempt_count == 1, REVISION_REQUIRED.
        sub1 = submit_task(db, tasks[0].id, ids["workers"][0], "Attempt 1", _req_result())
        db.commit()
        review_submission(db, sub1.id, ids["requirements_manager"], "REVISE", "Needs refinement")
        db.commit()
        assert tasks[0].status == "REVISION_REQUIRED"
        assert tasks[0].attempt_count == 1

        # claim_ready_tasks moves REVISION_REQUIRED -> READY -> IN_PROGRESS (attempt 2).
        claimed = claim_ready_tasks(db, ids["workers"][0], limit=1)
        db.commit()
        assert len(claimed) == 1
        assert claimed[0].attempt_number == 2
        assert tasks[0].status == "IN_PROGRESS"

        # Calling claim_ready_tasks again while IN_PROGRESS does not trigger illegal transition.
        assert claim_ready_tasks(db, ids["workers"][0], limit=1) == []

        # Force tasks[0] back to REVISION_REQUIRED at attempt_count == 2 (== task_max_attempts).
        claimed[0].status = "FAILED"
        claimed[0].completed_at = datetime.now(UTC)
        transition_task(tasks[0], "SUBMITTED")
        transition_task(tasks[0], "UNDER_REVIEW")
        transition_task(tasks[0], "REVISION_REQUIRED")
        db.commit()

        # Next claim sees attempt_count >= task_max_attempts -> FAILED + TASK_FAILURE message.
        exhausted = claim_ready_tasks(db, ids["workers"][0], limit=1)
        db.commit()
        assert exhausted == []
        assert tasks[0].status == "FAILED"
        failure_msg = db.scalar(
            select(Message).where(
                Message.project_id == project.id, Message.message_type == "TASK_FAILURE"
            )
        )
        assert failure_msg is not None
        assert failure_msg.payload["task_id"] == tasks[0].id


def test_review_submission_unblocks_normal_task_dependency(mem_db: tuple[Session, Path]) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Dep Unblock", "Verify TaskDependency unblocking")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        add_dependency(db, tasks[1].id, tasks[0].id)
        db.commit()
        # Claim tasks[1] -> moves to WAITING_DEPENDENCIES.
        assert claim_ready_tasks(db, ids["workers"][1], limit=1) == []
        db.commit()
        assert tasks[1].status == "WAITING_DEPENDENCIES"

        # Complete and accept tasks[0] -> tasks[1] automatically unblocks to READY.
        sub0 = submit_task(db, tasks[0].id, ids["workers"][0], "Done 0", _req_result("REQ-001"))
        db.commit()
        review_submission(db, sub0.id, ids["requirements_manager"], "ACCEPT", "Accepted")
        db.commit()
        assert tasks[1].status == "READY"

        # Now worker[1] can claim tasks[1].
        claimed1 = claim_ready_tasks(db, ids["workers"][1], limit=1)
        db.commit()
        assert len(claimed1) == 1
        assert claimed1[0].task_id == tasks[1].id


def test_outbox_database_consumer_ignores_ended_task_assignments(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Outbox Ended", "Filter ended_at IS NULL")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        db.commit()

        old_assign = db.scalar(select(TaskAssignment).where(TaskAssignment.task_id == tasks[0].id))
        assert old_assign is not None
        old_assign.ended_at = datetime.now(UTC)
        new_assign = TaskAssignment(
            task_id=tasks[0].id,
            actor_id=ids["workers"][0],
            assigned_by=ids["requirements_manager"],
            delivery_status="QUEUED",
        )
        db.add(new_assign)
        db.commit()

        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        assert old_assign.delivery_status == "QUEUED"
        assert new_assign.delivery_status == "DELIVERED"


def test_worker_run_once_executes_via_base_agent_and_clears_lease_on_error(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.dispatcher import run_once as dispatch_once
    from multi_agent_sdlc.worker import run_once as worker_once

    with isolated_runtime.session_factory() as db:
        project, ids = create_project(
            db, "Worker Test", "Verify worker execution and failure cleanup"
        )
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        db.commit()
    assert dispatch_once() >= 2

    # Happy path for worker[0] -> records AgentRun SUCCEEDED + ToolGateway audits + submission.
    processed = worker_once(ids["workers"][0])
    assert processed == 1

    with isolated_runtime.session_factory() as db:
        t0 = db.get(Task, tasks[0].id)
        assert t0 is not None
        assert t0.status == "UNDER_REVIEW"
        run0 = db.scalar(select(AgentRun).where(AgentRun.task_id == tasks[0].id))
        assert run0 is not None
        assert run0.status == "SUCCEEDED"
        assert run0.provider == "mock"
        assert run0.latency_ms is not None and run0.latency_ms >= 0
        ack = db.scalar(
            select(Message).where(
                Message.correlation_id == tasks[0].id,
                Message.message_type == "TASK_ACKNOWLEDGEMENT",
            )
        )
        assert ack is not None
        tool_allows = list(
            db.scalars(
                select(AuditEvent).where(
                    AuditEvent.task_id == tasks[0].id,
                    AuditEvent.action.like("tool:%"),
                    AuditEvent.decision == "ALLOW",
                )
            ).all()
        )
        assert {ev.action for ev in tool_allows} >= {
            "tool:read_task_contract",
            "tool:read_approved_upstream_artifacts",
            "tool:propose_artifact_version",
        }

    # Failure path for worker[1] -> immediate FAILED TaskAttempt + READY task (no stranded lease).
    with patch(
        "multi_agent_sdlc.worker.BaseAgent.execute",
        side_effect=RuntimeError("Simulated provider crash"),
    ):
        with pytest.raises(RuntimeError, match="Simulated provider crash"):
            worker_once(ids["workers"][1])

    with isolated_runtime.session_factory() as db:
        t1 = db.get(Task, tasks[1].id)
        assert t1 is not None
        assert t1.status == "READY"
        assert t1.attempt_count == 1
        attempt1 = db.scalar(select(TaskAttempt).where(TaskAttempt.task_id == tasks[1].id))
        assert attempt1 is not None
        assert attempt1.status == "FAILED"
        assert attempt1.completed_at is not None
        run1 = db.scalar(select(AgentRun).where(AgentRun.task_id == tasks[1].id))
        assert run1 is not None
        assert run1.status == "FAILED"
        assert run1.error_code == "RuntimeError"

    # Second attempt succeeds after provider recovers.
    assert worker_once(ids["workers"][1]) == 1
    with isolated_runtime.session_factory() as db:
        t1_after = db.get(Task, tasks[1].id)
        assert t1_after is not None
        assert t1_after.status == "UNDER_REVIEW"
        assert t1_after.attempt_count == 2


def test_parallel_rework_does_not_crash_on_sibling_in_progress_or_under_review(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Parallel Rework", "Verify sibling task safety")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        for idx, (t, w) in enumerate(zip(tasks, ids["workers"], strict=True), 1):
            sub = submit_task(db, t.id, w, "Init", _req_result(f"REQ-{idx}"))
            db.commit()
            review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "OK")
            db.commit()

        # Create parallel rework plan (no dependencies between tasks[0] and tasks[1]).
        plan = create_rework_plan(
            db,
            project.id,
            ids["requirements_manager"],
            [tasks[0].id, tasks[1].id],
            {},
            evidence=[{"ref": "parallel-rework"}],
        )
        review_judge_report(db, plan.id, ids["human_admin"], "APPROVE", "Parallel OK")
        authorize_rework_plan(db, plan.id, ids["main_manager"])
        db.commit()

        # Claim both tasks; submit tasks[0] (UNDER_REVIEW) and leave tasks[1] IN_PROGRESS.
        claim_ready_tasks(db, ids["workers"][0], limit=1)
        claim_ready_tasks(db, ids["workers"][1], limit=1)
        db.commit()
        sub0 = submit_task(db, tasks[0].id, ids["workers"][0], "Rework 0", _req_result("REQ-1"))
        db.commit()

        # Accepting tasks[0] calls refresh_rework_plan while tasks[1] is IN_PROGRESS -> no crash!
        review_submission(db, sub0.id, ids["requirements_manager"], "ACCEPT", "Done 0")
        db.commit()
        assert plan.status == "EXECUTING"
        assert tasks[1].status == "IN_PROGRESS"

        # Now submit & accept tasks[1] -> plan transitions to INTEGRATION.
        sub1 = submit_task(db, tasks[1].id, ids["workers"][1], "Rework 1", _req_result("REQ-2"))
        db.commit()
        review_submission(db, sub1.id, ids["requirements_manager"], "ACCEPT", "Done 1")
        db.commit()
        assert plan.status == "INTEGRATION"

        # Verify FAILED rework task handling in refresh_rework_plan.
        plan2 = create_rework_plan(
            db,
            project.id,
            ids["requirements_manager"],
            [tasks[0].id],
            {},
            evidence=[{"ref": "fail-check"}],
        )
        review_judge_report(db, plan2.id, ids["human_admin"], "APPROVE", "Test fail")
        authorize_rework_plan(db, plan2.id, ids["main_manager"])
        transition_task(tasks[0], "FAILED")
        db.commit()
        refreshed = refresh_rework_plan(db, plan2.id)
        db.commit()
        assert refreshed.status == "FAILED"


def test_backward_rework_propagation_and_universal_closure_across_departments(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Cross Stage Rework", "Verify backward propagation")
        db.commit()
        # Complete REQUIREMENTS -> PLANNING -> SYSTEM_DESIGN -> DEVELOPMENT.
        req_tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(req_tasks, ids["workers"], strict=True):
            out = MockProvider().generate_requirements(project.description, t.title)
            sub = submit_task(db, t.id, w, "Req", out)
            review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "OK")
        validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        plan_start = start_planning(db, project.id, ids["planning_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(plan_start["tasks"], plan_start["worker_ids"], strict=True):
            out = MockProvider().generate_planning(project.description, t.title)
            sub = submit_task(db, t.id, w, "Plan", out)
            review_submission(db, sub.id, plan_start["manager_id"], "ACCEPT", "OK")
        val_plan = validate_department(db, project.id, "PLANNING", ids["validator"])
        assert val_plan.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # Verify universal ReworkPlan closure in PLANNING via close_rework_plan.
        plan_rework = create_rework_plan(
            db,
            project.id,
            ids["planning_manager"],
            [plan_start["tasks"][0].id],
            {},
            evidence=[{"ref": "planning-rework"}],
        )
        review_judge_report(db, plan_rework.id, ids["human_admin"], "APPROVE", "Rework plan")
        authorize_rework_plan(db, plan_rework.id, ids["main_manager"])
        db.commit()

        # Backward propagation reverted SYSTEM_DESIGN & PLANNING to ACTIVE and stage to PLANNING.
        assert project.current_stage == "PLANNING"
        sd_dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id, Department.department_code == "SYSTEM_DESIGN"
            )
        )
        assert sd_dept is not None and sd_dept.status == "ACTIVE"

        # Complete rework task -> INTEGRATION -> validate_department closes plan to CLOSED!
        t_rework = plan_start["tasks"][0]
        out = MockProvider().generate_planning(project.description, t_rework.title)
        sub = submit_task(db, t_rework.id, plan_start["worker_ids"][0], "Reworked plan", out)
        review_submission(db, sub.id, plan_start["manager_id"], "ACCEPT", "OK")
        db.commit()
        assert plan_rework.status == "INTEGRATION"

        val_plan2 = validate_department(db, project.id, "PLANNING", ids["validator"])
        db.commit()
        assert val_plan2.status == "PASS"
        assert plan_rework.status == "CLOSED"

        # Also verify explicit close_rework_plan() on a DEVELOPMENT INTEGRATION plan.
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()
        # Quick check of artifact version superseding on rework.
        art_versions = list(db.scalars(select(ArtifactVersion)).all())
        assert any(v.status == "SUPERSEDED" for v in art_versions)

        # Verify close_rework_plan denies worker and closes INTEGRATION plan when authorized.
        sd_dept.status = "APPROVED"
        dev_dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id, Department.department_code == "DEVELOPMENT"
            )
        )
        assert dev_dept is not None
        project.current_stage = "DEVELOPMENT"
        dev_dept.status = "ACTIVE"
        dev_start = start_development(db, project.id, ids["development_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(dev_start["tasks"], dev_start["worker_ids"], strict=True):
            out = MockProvider().generate_development(project.description, t.title)
            sub = submit_task(db, t.id, w, "Dev", out)
            review_submission(db, sub.id, dev_start["manager_id"], "ACCEPT", "OK")
        val_dev = validate_department(db, project.id, "DEVELOPMENT", ids["validator"])
        db.commit()
        assert val_dev.status == "PASS"

        manual_plan = ReworkPlan(
            project_id=project.id,
            requested_by=ids["development_manager"],
            strategy="SEQUENTIAL",
            judge_report={"responsibility": "A_AT_FAULT"},
            status="INTEGRATION",
        )
        db.add(manual_plan)
        db.flush()
        db.add(
            ReworkPlanTask(
                rework_plan_id=manual_plan.id,
                task_id=dev_start["tasks"][0].id,
                depends_on=[],
                status="COMPLETE",
            )
        )
        db.commit()

        with pytest.raises((PermissionError, Exception)):
            close_rework_plan(db, manual_plan.id, ids["development_manager"], val_dev.id)
        db.rollback()

        closed = close_rework_plan(db, manual_plan.id, ids["main_manager"], val_dev.id)
        db.commit()
        assert closed.status == "CLOSED"


def test_worker_stale_lease_error_does_not_clobber_reclaimed_task(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.dispatcher import run_once as dispatch_once
    from multi_agent_sdlc.worker import run_once as worker_once

    with isolated_runtime.session_factory() as db:
        project, ids = create_project(
            db, "Stale Lease Race", "Verify expired worker error does not clobber reclaimed task"
        )
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        db.commit()
    assert dispatch_once() >= 2

    def _stale_lease_during_execute(self, task_contract: dict, **_kwargs: object) -> dict:
        with isolated_runtime.session_factory() as other_db:
            a1 = other_db.scalar(
                select(TaskAttempt).where(
                    TaskAttempt.task_id == tasks[0].id,
                    TaskAttempt.attempt_number == 1,
                )
            )
            assert a1 is not None
            a1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=60)
            other_db.commit()

            recover_expired_leases(other_db)
            reclaimed = claim_ready_tasks(other_db, ids["workers"][0], limit=1)
            other_db.commit()
            assert len(reclaimed) == 1
            assert reclaimed[0].attempt_number == 2

        out = MockProvider().generate_requirements("Stale Lease Race", task_contract["title"])
        return {
            "summary": "Stale attempt result",
            "result": out,
            "evidence": out.get("evidence", []),
            "telemetry": {"provider": "mock", "model": "mock"},
        }

    with patch("multi_agent_sdlc.worker.BaseAgent.execute", new=_stale_lease_during_execute):
        with pytest.raises(ValueError, match="Stale task version"):
            worker_once(ids["workers"][0])

    with isolated_runtime.session_factory() as db:
        attempts = list(
            db.scalars(
                select(TaskAttempt)
                .where(TaskAttempt.task_id == tasks[0].id)
                .order_by(TaskAttempt.attempt_number)
            ).all()
        )
        assert len(attempts) == 2
        assert attempts[0].status == "EXPIRED"
        assert attempts[1].status == "RUNNING"

        t0 = db.get(Task, tasks[0].id)
        assert t0 is not None
        assert t0.status == "IN_PROGRESS"
        assert t0.attempt_count == 2
        expected_v_after_claim = t0.version

        # Also test exception inside BaseAgent.execute when lease already expired & reclaimed.
        run1 = db.scalar(
            select(AgentRun).where(
                AgentRun.task_id == tasks[0].id,
                AgentRun.thread_id == attempts[0].id,
            )
        )
        assert run1 is not None
        assert run1.status == "FAILED"
        assert run1.error_code == "ValueError"

        failure_msgs = list(
            db.scalars(
                select(Message).where(
                    Message.project_id == project.id,
                    Message.message_type == "TASK_FAILURE",
                )
            ).all()
        )
        assert failure_msgs == []

    # Simulate task[1] failing with RuntimeError after its lease was already expired & reclaimed.
    def _stale_crash_during_execute(self, _task_contract: dict, **_kwargs: object) -> dict:
        with isolated_runtime.session_factory() as other_db:
            a1 = other_db.scalar(
                select(TaskAttempt).where(
                    TaskAttempt.task_id == tasks[1].id,
                    TaskAttempt.attempt_number == 1,
                )
            )
            assert a1 is not None
            a1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=60)
            other_db.commit()
            recover_expired_leases(other_db)
            reclaimed = claim_ready_tasks(other_db, ids["workers"][1], limit=1)
            other_db.commit()
            assert len(reclaimed) == 1
        raise RuntimeError("Late worker crash after lease expiry")

    with patch("multi_agent_sdlc.worker.BaseAgent.execute", new=_stale_crash_during_execute):
        with pytest.raises(RuntimeError, match="Late worker crash after lease expiry"):
            worker_once(ids["workers"][1])

    with isolated_runtime.session_factory() as db:
        t1 = db.get(Task, tasks[1].id)
        assert t1 is not None
        assert t1.status == "IN_PROGRESS"
        assert t1.attempt_count == 2
        attempts1 = list(
            db.scalars(
                select(TaskAttempt)
                .where(TaskAttempt.task_id == tasks[1].id)
                .order_by(TaskAttempt.attempt_number)
            ).all()
        )
        assert attempts1[0].status == "EXPIRED"
        assert attempts1[1].status == "RUNNING"
        t0_check = db.get(Task, tasks[0].id)
        assert t0_check is not None and t0_check.version == expected_v_after_claim


def test_informational_task_dependency_does_not_block_claiming_or_unblocking(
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
            db, "Informational Dep", "Verify INFORMATIONAL dependencies are non-blocking"
        )
        db.commit()
        req_tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        # 1. Pure INFORMATIONAL edge does NOT block claim_ready_tasks.
        add_dependency(db, req_tasks[1].id, req_tasks[0].id, dependency_type="INFORMATIONAL")
        db.commit()
        claimed1 = claim_ready_tasks(db, ids["workers"][1], limit=1)
        db.commit()
        assert len(claimed1) == 1
        assert claimed1[0].task_id == req_tasks[1].id
        assert req_tasks[1].status == "IN_PROGRESS"

        req_dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id,
                Department.department_code == "REQUIREMENTS",
            )
        )
        worker1 = db.get(Actor, ids["workers"][1])
        assert req_dept is not None and worker1 is not None
        gateway = register_default_tools(ToolGateway(), db)
        contract1 = build_worker_task_contract(
            db, req_tasks[1], claimed1[0], req_dept, worker1, gateway
        )
        assert {
            "depends_on_task_id": req_tasks[0].id,
            "dependency_type": "INFORMATIONAL",
        } in contract1["dependencies"]

        # Complete REQUIREMENTS to test mixed edges on 3-task SYSTEM_DESIGN department.
        sub1 = submit_task(db, req_tasks[1].id, ids["workers"][1], "Req 1", _req_result("REQ-2"))
        review_submission(db, sub1.id, ids["requirements_manager"], "ACCEPT", "OK")
        sub0 = submit_task(db, req_tasks[0].id, ids["workers"][0], "Req 0", _req_result("REQ-1"))
        review_submission(db, sub0.id, ids["requirements_manager"], "ACCEPT", "OK")
        val_req = validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        assert val_req.status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        plan = start_planning(db, project.id, ids["planning_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for t, w in zip(plan["tasks"], plan["worker_ids"], strict=True):
            out = MockProvider().generate_planning(project.description, t.title)
            sub = submit_task(db, t.id, w, "Plan", out)
            review_submission(db, sub.id, plan["manager_id"], "ACCEPT", "OK")
        assert validate_department(db, project.id, "PLANNING", ids["validator"]).status == "PASS"
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        sd = start_system_design(db, project.id, ids["system_design_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        t0, t1, t2 = sd["tasks"][0], sd["tasks"][1], sd["tasks"][2]
        w0, w2 = sd["worker_ids"][0], sd["worker_ids"][2]

        # 2. Mixed FINISH_TO_START (t2 -> t0) and INFORMATIONAL (t2 -> t1).
        add_dependency(db, t2.id, t0.id, dependency_type="FINISH_TO_START")
        add_dependency(db, t2.id, t1.id, dependency_type="INFORMATIONAL")
        db.commit()

        # Blocked by FINISH_TO_START t0 -> moves to WAITING_DEPENDENCIES.
        assert claim_ready_tasks(db, w2, limit=1) == []
        db.commit()
        assert t2.status == "WAITING_DEPENDENCIES"

        # Accept t0 while t1 remains incomplete -> t2 unblocks to READY!
        sd_out0 = MockProvider().generate_system_design(project.description, t0.title)
        sub_t0 = submit_task(db, t0.id, w0, "SD 0", sd_out0)
        review_submission(db, sub_t0.id, sd["manager_id"], "ACCEPT", "OK")
        db.commit()
        assert t1.status == "ASSIGNED"
        assert t2.status == "READY"

        claimed2 = claim_ready_tasks(db, w2, limit=1)
        db.commit()
        assert len(claimed2) == 1
        assert claimed2[0].task_id == t2.id
        assert t2.status == "IN_PROGRESS"
