from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.domain.models import (
    Approval,
    AuditEvent,
    Department,
    Submission,
    Task,
    TaskAttempt,
)
from multi_agent_sdlc.domain.services import (
    create_project,
    decide_approval,
    get_project_audit_events,
    queue_message,
    request_approval,
    review_submission,
    set_emergency_stop,
    start_deployment,
    start_planning,
    start_project,
    submit_task,
    transition_stage,
)
from multi_agent_sdlc.orchestration.scheduler import claim_ready_tasks
from multi_agent_sdlc.orchestration.state_transitions import transition_task
from multi_agent_sdlc.security.policy import Denied
from multi_agent_sdlc.security.tool_gateway import ToolGateway
from multi_agent_sdlc.validation.service import validate_department
from tests.conftest import IsolatedRuntime


def _valid_requirements_result(req_id: str = "REQ-GOV-1") -> dict:
    return {
        "requirements": [
            {
                "id": req_id,
                "statement": "System enforces strict governance gates and audit trails",
                "source": "Project brief",
                "acceptance_criteria": ["Governance gates reject unauthorized actors"],
                "verification_method": "TEST",
            }
        ],
        "evidence": [{"type": "source", "ref": "project.description"}],
    }


def _complete_requirements(db: Session, project_id: str, ids: dict) -> list[Task]:
    tasks = start_project(db, project_id, ids["human_admin"])
    dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
    db.commit()
    for idx, (task, worker_id) in enumerate(zip(tasks, ids["workers"], strict=True), 1):
        sub = submit_task(
            db, task.id, worker_id, f"Req {idx}", _valid_requirements_result(f"REQ-00{idx}")
        )
        db.commit()
        review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "OK")
        db.commit()
    return tasks


def test_transition_restricted_strictly_to_main_manager(mem_db: tuple[Session, Path]) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Gov Transition", "Verify main_manager only transition")
        db.commit()
        _complete_requirements(db, project.id, ids)
        run = validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        db.commit()
        assert run.status == "PASS"

        for role_key in (
            "human_admin",
            "requirements_manager",
            "planning_manager",
            "judge_agent",
            "validator",
        ):
            with pytest.raises((Denied, PermissionError)):
                transition_stage(db, project.id, ids[role_key])
            db.commit()

        with pytest.raises((Denied, PermissionError)):
            transition_stage(db, project.id, ids["workers"][0])
        db.commit()

        denies = list(db.scalars(select(AuditEvent).where(AuditEvent.decision == "DENY")).all())
        assert len(denies) >= 6

        moved = transition_stage(db, project.id, ids["main_manager"])
        db.commit()
        assert moved.current_stage == "PLANNING"


def test_start_department_scoped_to_matching_department_manager(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Dept Scope", "Verify department manager isolation")
        db.commit()
        _complete_requirements(db, project.id, ids)
        validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
        transition_stage(db, project.id, ids["main_manager"])
        db.commit()

        # Cross-department managers are denied starting PLANNING.
        for wrong_mgr in (
            "requirements_manager",
            "system_design_manager",
            "development_manager",
            "testing_manager",
            "deployment_manager",
        ):
            with pytest.raises(Denied):
                start_planning(db, project.id, ids[wrong_mgr])
            db.commit()

        # Matching planning_manager succeeds.
        started = start_planning(db, project.id, ids["planning_manager"])
        db.commit()
        assert len(started["tasks"]) == 2


def test_worker_roles_cannot_review_submissions(mem_db: tuple[Session, Path]) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Worker Review", "Workers denied review")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        sub = submit_task(db, tasks[0].id, ids["workers"][0], "Draft", _valid_requirements_result())
        db.commit()

        for worker_id in (*ids["workers"], *ids["planning_workers"], *ids["development_workers"]):
            with pytest.raises((Denied, PermissionError)):
                review_submission(db, sub.id, worker_id, "ACCEPT", "Self-approve attempt")
            db.commit()


def test_tool_gateway_enforces_roles_registration_estop_and_audits(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Tool Gateway", "Audit ALLOW and DENY")
        db.commit()
        tasks = start_project(db, project.id, ids["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        gateway = ToolGateway()
        gateway.register("read_summary", {"requirements_worker_analyst"}, lambda note: f"ok:{note}")

        # Duplicate / empty registration fails.
        with pytest.raises(ValueError):
            gateway.register("read_summary", {"requirements_worker_analyst"}, lambda: None)
        with pytest.raises(ValueError):
            gateway.register("", {"requirements_worker_analyst"}, lambda: None)

        # Allowed call writes ALLOW audit.
        res = gateway.invoke(
            db,
            ids["workers"][0],
            "read_summary",
            project_id=project.id,
            task_id=tasks[0].id,
            note="hello",
        )
        db.commit()
        assert res == "ok:hello"

        # Unregistered tool writes DENY audit and raises PermissionError.
        with pytest.raises(PermissionError, match="not registered"):
            gateway.invoke(db, ids["workers"][0], "shell_exec", project_id=project.id, cmd="ls")
        db.commit()

        # Role mismatch writes DENY audit for tool:* (and no ALLOW tool:* audit for that attempt).
        with pytest.raises(PermissionError, match="Actor role cannot invoke"):
            gateway.invoke(
                db,
                ids["requirements_manager"],
                "read_summary",
                project_id=project.id,
                task_id=tasks[0].id,
                note="nope",
            )
        db.commit()

        tool_denies = list(
            db.scalars(
                select(AuditEvent).where(
                    AuditEvent.action.like("tool:%"), AuditEvent.decision == "DENY"
                )
            ).all()
        )
        assert {ev.action for ev in tool_denies} == {"tool:shell_exec", "tool:read_summary"}
        wrong_role_allows = list(
            db.scalars(
                select(AuditEvent).where(
                    AuditEvent.actor_id == ids["requirements_manager"],
                    AuditEvent.action == "tool:read_summary",
                    AuditEvent.decision == "ALLOW",
                )
            ).all()
        )
        assert wrong_role_allows == []

        # Emergency stop blocks ToolGateway.invoke.
        set_emergency_stop(db, ids["human_admin"], True, "Pause tools")
        db.commit()
        with pytest.raises(PermissionError, match="Emergency stop"):
            gateway.invoke(
                db,
                ids["workers"][0],
                "read_summary",
                project_id=project.id,
                task_id=tasks[0].id,
                note="blocked",
            )


def test_atomic_403_rollback_on_foreign_artifact_and_http_denials(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        p1 = client.post(
            "/api/v1/projects", json={"name": "P1", "description": "Primary project"}
        ).json()
        p2 = client.post(
            "/api/v1/projects", json={"name": "P2", "description": "Foreign project"}
        ).json()
        p1_id, p1_ids = p1["project"]["id"], p1["identities"]
        p2_id, p2_ids = p2["project"]["id"], p2["identities"]

        client.post(
            f"/api/v1/projects/{p1_id}/start", headers={"X-Actor-Id": p1_ids["human_admin"]}
        )
        client.post(
            f"/api/v1/projects/{p2_id}/start", headers={"X-Actor-Id": p2_ids["human_admin"]}
        )
        with isolated_runtime.session_factory() as db:
            dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
            db.commit()

        p1_tasks = client.get(
            f"/api/v1/projects/{p1_id}/tasks", headers={"X-Actor-Id": p1_ids["main_manager"]}
        ).json()
        # Create an artifact in P2 and another artifact by task[1] in P1.
        foreign_art = client.post(
            "/api/v1/artifacts",
            headers={"X-Actor-Id": p2_ids["human_admin"], "project-id": p2_id},
            json={"logical_name": "foreign.txt", "artifact_type": "requirements", "content": "x"},
        ).json()
        other_task_art = client.post(
            "/api/v1/artifacts",
            headers={"X-Actor-Id": p1_ids["workers"][1], "project-id": p1_id},
            json={
                "logical_name": "other-task.txt",
                "artifact_type": "requirements",
                "content": "y",
                "task_id": p1_tasks[1]["id"],
            },
        ).json()

        # Attempt to submit task[0] with foreign project artifact -> 403 and zero partial DB rows.
        resp1 = client.post(
            f"/api/v1/tasks/{p1_tasks[0]['id']}/submit",
            headers={"X-Actor-Id": p1_ids["workers"][0]},
            json={
                "summary": "Foreign artifact injection",
                "result": _valid_requirements_result(),
                "artifact_version_ids": [foreign_art["version"]["id"]],
            },
        )
        assert resp1.status_code == 403

        # Attempt to submit task[0] with task[1]'s artifact -> 403 and zero partial DB rows.
        resp2 = client.post(
            f"/api/v1/tasks/{p1_tasks[0]['id']}/submit",
            headers={"X-Actor-Id": p1_ids["workers"][0]},
            json={
                "summary": "Cross-task artifact injection",
                "result": _valid_requirements_result(),
                "artifact_version_ids": [other_task_art["version"]["id"]],
            },
        )
        assert resp2.status_code == 403

        with isolated_runtime.session_factory() as db:
            t0 = db.get(Task, p1_tasks[0]["id"])
            assert t0 is not None
            assert t0.status == "ASSIGNED"
            assert t0.attempt_count == 0
            assert (
                list(
                    db.scalars(
                        select(TaskAttempt).where(TaskAttempt.task_id == p1_tasks[0]["id"])
                    ).all()
                )
                == []
            )
            assert list(db.scalars(select(Submission)).all()) == []

        # Denied /build, /tasks, /approvals/pending all persist DENY audit events.
        assert (
            client.post(
                f"/api/v1/projects/{p1_id}/build",
                headers={"X-Actor-Id": p1_ids["workers"][0]},
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/projects/{p1_id}/tasks",
                headers={"X-Actor-Id": "00000000-0000-4000-8000-000000000000"},
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/approvals/pending",
                headers={"X-Actor-Id": p1_ids["workers"][0]},
            ).status_code
            == 403
        )

        with isolated_runtime.session_factory() as db:
            deny_actions = {
                ev.action
                for ev in db.scalars(select(AuditEvent).where(AuditEvent.decision == "DENY")).all()
            }
            assert {"submit", "build", "read_tasks", "read_pending_approvals"} <= deny_actions


def test_runtime_emergency_stop_blocks_and_resumes_across_api_scheduler_and_worker(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.dispatcher import run_once as dispatch_once
    from multi_agent_sdlc.main import app
    from multi_agent_sdlc.worker import run_once as worker_once

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={"name": "EStop Test", "description": "Verify runtime emergency stop"},
        ).json()
        pid, ids = created["project"]["id"], created["identities"]
        client.post(f"/api/v1/projects/{pid}/start", headers={"X-Actor-Id": ids["human_admin"]})
        assert dispatch_once() >= 2

        # Workers/dept managers cannot toggle emergency stop.
        denied_toggle = client.post(
            "/api/v1/system/emergency-stop",
            headers={"X-Actor-Id": ids["workers"][0]},
            json={"enabled": True, "reason": "Unauthorized"},
        )
        assert denied_toggle.status_code == 403

        # human_admin enables runtime emergency stop.
        enabled = client.post(
            "/api/v1/system/emergency-stop",
            headers={"X-Actor-Id": ids["human_admin"]},
            json={"enabled": True, "reason": "Incident response"},
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        assert client.get("/health").json()["emergency_stop"] is True

        # Active actor can read emergency stop state.
        read_estop = client.get(
            "/api/v1/system/emergency-stop", headers={"X-Actor-Id": ids["workers"][0]}
        )
        assert read_estop.status_code == 200
        assert read_estop.json()["enabled"] is True

        # Mutating HTTP endpoints, scheduler, worker, and dispatcher are blocked.
        assert (
            client.post(
                "/api/v1/projects",
                json={"name": "Blocked", "description": "Should fail"},
            ).status_code
            == 403
        )
        tasks = client.get(
            f"/api/v1/projects/{pid}/tasks", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert (
            client.post(
                f"/api/v1/tasks/{tasks[0]['id']}/submit",
                headers={"X-Actor-Id": ids["workers"][0]},
                json={"summary": "Blocked", "result": _valid_requirements_result()},
            ).status_code
            == 403
        )
        with pytest.raises(PermissionError, match="Emergency stop"):
            worker_once(ids["workers"][0])
        with pytest.raises(PermissionError, match="Emergency stop"):
            dispatch_once()
        with isolated_runtime.session_factory() as db:
            with pytest.raises(PermissionError, match="Emergency stop"):
                claim_ready_tasks(db, ids["workers"][0])

        # main_manager disables emergency stop -> execution resumes cleanly.
        cleared = client.post(
            "/api/v1/system/emergency-stop",
            headers={"X-Actor-Id": ids["main_manager"]},
            json={"enabled": False, "reason": "All clear"},
        )
        assert cleared.status_code == 200
        assert cleared.json()["enabled"] is False
        assert client.get("/health").json()["emergency_stop"] is False
        assert worker_once(ids["workers"][0]) == 1


def test_empty_department_validation_fails_across_all_six_departments(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Empty Dept", "Guard against 0-task departments")
        db.commit()

        for dept_code in (
            "REQUIREMENTS",
            "PLANNING",
            "SYSTEM_DESIGN",
            "DEVELOPMENT",
            "TESTING",
            "DEPLOYMENT",
        ):
            dept = db.scalar(
                select(Department).where(
                    Department.project_id == project.id,
                    Department.department_code == dept_code,
                )
            )
            assert dept is not None
            dept.status = "ACTIVE"
            db.commit()

            run = validate_department(db, project.id, dept_code, ids["validator"])
            db.commit()
            assert run.status == "FAIL"
            assert dept.status == "ACTIVE"
            assert any(
                f["check_id"] == "department_tasks_present" and f["severity"] == "CRITICAL"
                for f in run.findings
            )


def test_manager_mediated_messaging_rules_and_task_optimistic_concurrency(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        p1, ids1 = create_project(db, "Msg P1", "Messaging rules")
        p2, ids2 = create_project(db, "Msg P2", "Other project")
        db.commit()
        tasks = start_project(db, p1.id, ids1["human_admin"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        # Worker -> worker forbidden.
        with pytest.raises(PermissionError, match="other workers"):
            queue_message(
                db,
                p1.id,
                ids1["workers"][0],
                ids1["workers"][1],
                tasks[0].id,
                "PROGRESS_UPDATE",
                {"note": "hi"},
            )
        # Worker -> main_manager forbidden.
        with pytest.raises(PermissionError, match="own department manager"):
            queue_message(
                db,
                p1.id,
                ids1["workers"][0],
                ids1["main_manager"],
                tasks[0].id,
                "PROGRESS_UPDATE",
                {"note": "bypass"},
            )
        # Worker -> wrong dept manager forbidden.
        with pytest.raises(PermissionError, match="own department manager"):
            queue_message(
                db,
                p1.id,
                ids1["workers"][0],
                ids1["planning_manager"],
                tasks[0].id,
                "PROGRESS_UPDATE",
                {"note": "wrong dept"},
            )
        # Dept manager -> worker in another department forbidden.
        with pytest.raises(PermissionError, match="another department"):
            queue_message(
                db,
                p1.id,
                ids1["planning_manager"],
                ids1["workers"][0],
                tasks[0].id,
                "TASK_ASSIGNMENT",
                {"note": "cross dept"},
            )
        # Cross-project forbidden.
        with pytest.raises(PermissionError, match="cross project"):
            queue_message(
                db,
                p1.id,
                ids1["main_manager"],
                ids2["main_manager"],
                tasks[0].id,
                "PROGRESS_UPDATE",
                {"note": "cross proj"},
            )

        # Worker -> own dept manager allowed.
        msg = queue_message(
            db,
            p1.id,
            ids1["workers"][0],
            ids1["requirements_manager"],
            tasks[0].id,
            "PROGRESS_UPDATE",
            {"note": "on track"},
        )
        assert msg.message_type == "PROGRESS_UPDATE"

        # Task.version increments and stale expected_version is rejected.
        current_ver = tasks[0].version
        transition_task(tasks[0], "IN_PROGRESS")
        assert tasks[0].version == current_ver + 1
        with pytest.raises(ValueError, match="Stale task version"):
            submit_task(
                db,
                tasks[0].id,
                ids1["workers"][0],
                "Stale submit",
                _valid_requirements_result(),
                expected_version=current_ver,
            )


def test_audit_immutability_and_project_audit_aggregation(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        project, ids = create_project(db, "Audit Scope", "Verify aggregated project audit")
        db.commit()

        # Approval audit + build audit + deny audit all appear in get_project_audit_events.
        app_row = request_approval(
            db,
            project.id,
            ids["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            "val-1",
            ids["approver"],
            {},
        )
        db.commit()
        decide_approval(db, app_row.id, ids["approver"], "APPROVE", "val-1", "Looks good")
        db.commit()

        # AuditEvent ORM delete & update are blocked.
        ev = db.scalars(select(AuditEvent).limit(1)).first()
        assert ev is not None
        ev.reason = "tamper"
        with pytest.raises(PermissionError, match="immutable"):
            db.commit()
        db.rollback()

        ev = db.scalars(select(AuditEvent).limit(1)).first()
        assert ev is not None
        db.delete(ev)
        with pytest.raises(PermissionError, match="immutable"):
            db.commit()
        db.rollback()

        events = get_project_audit_events(db, project.id)
        assert any(e.action == "decide_approval" for e in events)
        assert all(e.decision == "ALLOW" for e in get_project_audit_events(db, project.id, "ALLOW"))


def test_deployment_transition_requires_valid_unconsumed_approval(
    mem_db: tuple[Session, Path],
) -> None:
    db, art_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings",
        return_value=Settings(artifact_root=art_root, llm_provider="mock"),
    ):
        from multi_agent_sdlc.agents.provider import MockProvider

        project, ids = create_project(db, "Deploy Gate", "Test deployment approval gate")
        dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id,
                Department.department_code == "DEPLOYMENT",
            )
        )
        assert dept is not None
        project.current_stage = "DEPLOYMENT"
        project.status = "ACTIVE"
        dept.status = "ACTIVE"

        started = start_deployment(db, project.id, ids["deployment_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()
        for task, worker_id in zip(started["tasks"], started["worker_ids"], strict=True):
            res = MockProvider().generate_deployment(project.description, task.title)
            sub = submit_task(db, task.id, worker_id, "Release plan", res)
            db.commit()
            review_submission(db, sub.id, started["manager_id"], "ACCEPT", "OK")
            db.commit()
        val = validate_department(db, project.id, "DEPLOYMENT", ids["validator"])
        db.commit()
        assert val.status == "PASS"

        # Without approval -> blocked.
        with pytest.raises(ValueError, match="Stage gates"):
            transition_stage(db, project.id, ids["main_manager"])

        # Wrong target_version approval -> blocked.
        wrong_ver = request_approval(
            db,
            project.id,
            ids["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            "wrong-validation-id",
            ids["approver"],
            {},
        )
        decide_approval(
            db, wrong_ver.id, ids["approver"], "APPROVE", "wrong-validation-id", "Mismatch"
        )
        db.commit()
        with pytest.raises(ValueError, match="Stage gates"):
            transition_stage(db, project.id, ids["main_manager"], approval_id=wrong_ver.id)

        # Expired approval -> blocked.
        expired = request_approval(
            db,
            project.id,
            ids["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            val.id,
            ids["approver"],
            {},
        )
        decide_approval(db, expired.id, ids["approver"], "APPROVE", val.id, "Approved")
        expired.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        db.commit()
        with pytest.raises(ValueError, match="Stage gates"):
            transition_stage(db, project.id, ids["main_manager"], approval_id=expired.id)

        # Valid approval -> succeeds and marks approval CONSUMED.
        valid = request_approval(
            db,
            project.id,
            ids["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            val.id,
            ids["approver"],
            {},
        )
        decide_approval(db, valid.id, ids["approver"], "APPROVE", val.id, "Approved for release")
        db.commit()
        final_proj = transition_stage(db, project.id, ids["main_manager"], approval_id=valid.id)
        db.commit()
        assert final_proj.status == "RELEASE_READY"
        approved_row = db.get(Approval, valid.id)
        assert approved_row is not None
        assert approved_row.status == "CONSUMED"
