from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.graphs import build_judge_graph
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.domain.models import Actor, Task, TaskAttempt
from multi_agent_sdlc.domain.services import (
    authorize_rework_plan,
    consume_approval,
    create_project,
    create_rework_plan,
    decide_approval,
    request_approval,
    review_judge_report,
    start_project,
)
from multi_agent_sdlc.orchestration.scheduler import recover_expired_leases


def _settings(artifact_root: Path) -> Settings:
    return Settings(artifact_root=artifact_root, llm_provider="mock")


def test_judge_classifies_dependency_graph_frontiers() -> None:
    graph = build_judge_graph()
    chain = graph.invoke({"dependencies": {"a": [], "b": ["a"], "c": ["b"]}})
    parallel = graph.invoke({"dependencies": {"a": [], "b": [], "c": []}})
    branching = graph.invoke({"dependencies": {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}})
    cyclic = graph.invoke({"dependencies": {"a": ["b"], "b": ["a"]}})

    assert chain["report"]["strategy"] == "SEQUENTIAL"
    assert parallel["report"]["strategy"] == "PARALLEL"
    assert branching["report"]["strategy"] == "HYBRID"
    assert cyclic["report"]["dependency_graph_valid"] is False
    assert cyclic["report"]["strategy"] == "SEQUENTIAL"


def test_inactive_approver_cannot_decide_approval(mem_db: tuple[Session, Path]) -> None:
    db, artifact_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
    ):
        project, identities = create_project(db, "Inactive approver", "Permission regression")
        approval = request_approval(
            db,
            project.id,
            identities["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            "validation-v1",
            identities["approver"],
            {},
        )
        approver = db.get(Actor, identities["approver"])
        assert approver is not None
        approver.status = "INACTIVE"
        db.commit()

        with pytest.raises(PermissionError, match="active named project administrator"):
            decide_approval(
                db, approval.id, identities["approver"], "APPROVE", "validation-v1", "Approve"
            )


def test_inactive_main_manager_cannot_consume_approval(mem_db: tuple[Session, Path]) -> None:
    db, artifact_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
    ):
        project, identities = create_project(db, "Inactive main manager", "Permission regression")
        approval = request_approval(
            db,
            project.id,
            identities["main_manager"],
            "PRODUCTION_DEPLOYMENT",
            project.id,
            "validation-v1",
            identities["approver"],
            {},
        )
        decide_approval(
            db, approval.id, identities["approver"], "APPROVE", "validation-v1", "Approved"
        )
        manager = db.get(Actor, identities["main_manager"])
        assert manager is not None
        manager.status = "INACTIVE"
        db.commit()

        with pytest.raises(PermissionError, match="active Main Manager"):
            consume_approval(
                db,
                approval.id,
                identities["main_manager"],
                "PRODUCTION_DEPLOYMENT",
                project.id,
                "validation-v1",
            )


def test_inactive_human_admin_cannot_review_judge_report(mem_db: tuple[Session, Path]) -> None:
    db, artifact_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
    ):
        project, identities = create_project(db, "Inactive judge reviewer", "Permission regression")
        tasks = start_project(db, project.id, identities["human_admin"])
        plan = create_rework_plan(
            db,
            project.id,
            identities["requirements_manager"],
            [tasks[0].id],
            {},
            evidence=[{"ref": "approved-requirements-artifact"}],
        )
        assert plan.status == "HUMAN_REVIEW_REQUIRED"
        admin = db.get(Actor, identities["human_admin"])
        assert admin is not None
        admin.status = "INACTIVE"
        db.commit()

        with pytest.raises(PermissionError, match="human project administrator"):
            review_judge_report(db, plan.id, identities["human_admin"], "APPROVE", "Reviewed")


def test_judge_report_review_is_single_use(mem_db: tuple[Session, Path]) -> None:
    db, artifact_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
    ):
        project, identities = create_project(db, "Single-use Judge review", "Review race guard")
        tasks = start_project(db, project.id, identities["human_admin"])
        plan = create_rework_plan(
            db,
            project.id,
            identities["requirements_manager"],
            [tasks[0].id],
            {},
            evidence=[{"ref": "approved-requirements-artifact"}],
        )
        review_judge_report(db, plan.id, identities["human_admin"], "APPROVE", "Reviewed")
        with pytest.raises(ValueError, match="not awaiting a valid human review"):
            review_judge_report(db, plan.id, identities["human_admin"], "REJECT", "Second decision")
        assert plan.status == "PLAN_PROPOSED"
        assert plan.judge_report["human_review"] == "APPROVE"


def test_main_manager_cannot_authorize_invalid_judge_dependency_graph(
    mem_db: tuple[Session, Path],
) -> None:
    db, artifact_root = mem_db
    with patch(
        "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
    ):
        project, identities = create_project(db, "Invalid Judge DAG", "Authorization regression")
        tasks = start_project(db, project.id, identities["human_admin"])
        plan = create_rework_plan(
            db,
            project.id,
            identities["requirements_manager"],
            [tasks[0].id],
            {},
            evidence=[{"ref": "judge-dag-test"}],
        )
        review_judge_report(db, plan.id, identities["human_admin"], "APPROVE", "Reviewed")
        plan.judge_report = {**plan.judge_report, "dependency_graph_valid": False}
        db.commit()

        with pytest.raises(ValueError, match="valid Judge dependency graph"):
            authorize_rework_plan(db, plan.id, identities["main_manager"])

        assert plan.status == "PLAN_PROPOSED"
        assert plan.authorized_by is None


def test_expired_lease_recovery_does_not_rewind_non_running_task(
    mem_db: tuple[Session, Path],
) -> None:
    db, artifact_root = mem_db
    with (
        patch(
            "multi_agent_sdlc.domain.services.get_settings", return_value=_settings(artifact_root)
        ),
        patch(
            "multi_agent_sdlc.orchestration.scheduler.get_settings",
            return_value=Settings(task_max_attempts=3, task_concurrency=2),
        ),
    ):
        project, identities = create_project(db, "Lease recovery", "Stale recovery regression")
        tasks = start_project(db, project.id, identities["human_admin"])
        task = db.get(Task, tasks[0].id)
        assert task is not None
        task.status = "READY"
        attempt = TaskAttempt(
            task_id=task.id,
            attempt_number=1,
            status="RUNNING",
            lease_owner=identities["workers"][0],
            lease_expires_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        db.add(attempt)
        db.commit()

        recovered = recover_expired_leases(db)
        db.commit()

        assert [item.id for item in recovered] == [attempt.id]
        attempt_row = db.get(TaskAttempt, attempt.id)
        task_row = db.get(Task, task.id)
        assert attempt_row is not None
        assert task_row is not None
        assert attempt_row.status == "EXPIRED"
        assert task_row.status == "READY"
