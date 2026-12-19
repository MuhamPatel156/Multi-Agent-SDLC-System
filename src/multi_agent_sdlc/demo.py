"""Run the full 6-department + Judge backward-rework SDLC showcase in deterministic mock mode."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any

from sqlalchemy import select

from multi_agent_sdlc.agents.base import BaseAgent
from multi_agent_sdlc.agents.provider import MockProvider
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import SessionLocal, engine
from multi_agent_sdlc.domain.models import Approval, Department, ReworkPlanTask, Task
from multi_agent_sdlc.domain.services import (
    authorize_rework_plan,
    create_project,
    create_rework_plan,
    decide_approval,
    request_approval,
    require_row,
    review_judge_report,
    review_submission,
    start_deployment,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    submit_task,
    transition_stage,
    validate_deployment,
    validate_development,
    validate_planning,
    validate_requirements,
    validate_system_design,
    validate_testing,
)
from multi_agent_sdlc.orchestration.project_builder import build_and_persist_project


@contextmanager
def _forced_mock_env():
    prev_provider = os.environ.get("LLM_PROVIDER")
    os.environ["LLM_PROVIDER"] = "mock"
    get_settings.cache_clear()
    try:
        yield
    finally:
        if prev_provider is None:
            os.environ.pop("LLM_PROVIDER", None)
        else:
            os.environ["LLM_PROVIDER"] = prev_provider
        get_settings.cache_clear()


def _execute_mock_task(task: Task, department_code: str) -> dict[str, Any]:
    agent = BaseAgent(provider=MockProvider(), max_steps=4)
    contract = {
        "id": task.id,
        "title": task.title,
        "objective": task.objective,
        "scope": task.scope,
        "acceptance_criteria": task.acceptance_criteria or ["Deliver structured output"],
        "attempt_number": task.attempt_count + 1,
        "department_code": department_code,
    }
    return agent.execute(contract)


def run_demo(*, run_sandbox: bool = True) -> dict[str, Any]:
    with _forced_mock_env():
        Base.metadata.create_all(engine)
        with SessionLocal() as db:
            project, ids = create_project(
                db,
                "Touchline Football Shirt Shop",
                "Build a governed football shirt shop with catalog, orders, and release gates",
            )
            db.commit()

            # 1. REQUIREMENTS (with an intentional malformed submission + REVISE cycle)
            req_tasks = start_project(db, project.id, ids["human_admin"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()

            malformed = {
                "requirements": [
                    {
                        "id": "REQ-001",
                        "statement": "A testable requirement",
                        "acceptance_criteria": ["repeatable test"],
                    }
                ]
            }
            sub = submit_task(db, req_tasks[0].id, ids["workers"][0], "Initial draft", malformed)
            db.commit()
            review_submission(
                db, sub.id, ids["requirements_manager"], "REVISE", "Add source traceability"
            )
            db.commit()

            corrected = _execute_mock_task(req_tasks[0], "REQUIREMENTS")
            sub = submit_task(
                db,
                req_tasks[0].id,
                ids["workers"][0],
                corrected["summary"],
                corrected["result"],
            )
            db.commit()
            review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "Accepted")
            db.commit()

            for task, worker_id in zip(req_tasks[1:], ids["workers"][1:], strict=True):
                exec_out = _execute_mock_task(task, "REQUIREMENTS")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "Accepted")
                db.commit()

            val_req = validate_requirements(db, project.id, ids["validator"])
            db.commit()
            assert val_req.status == "PASS"
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            # 2. PLANNING
            planning = start_planning(db, project.id, ids["planning_manager"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()
            for task, worker_id in zip(planning["tasks"], planning["worker_ids"], strict=True):
                exec_out = _execute_mock_task(task, "PLANNING")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, planning["manager_id"], "ACCEPT", "Accepted")
                db.commit()
            val_plan = validate_planning(db, project.id, ids["validator"])
            db.commit()
            assert val_plan.status == "PASS"
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            # 3. SYSTEM_DESIGN
            design = start_system_design(db, project.id, ids["system_design_manager"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()
            for task, worker_id in zip(design["tasks"], design["worker_ids"], strict=True):
                exec_out = _execute_mock_task(task, "SYSTEM_DESIGN")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, design["manager_id"], "ACCEPT", "Accepted")
                db.commit()
            val_design = validate_system_design(db, project.id, ids["validator"])
            db.commit()
            assert val_design.status == "PASS"
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            # 4. DEVELOPMENT + Build + Sandbox
            development = start_development(db, project.id, ids["development_manager"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()
            for task, worker_id in zip(
                development["tasks"], development["worker_ids"], strict=True
            ):
                exec_out = _execute_mock_task(task, "DEVELOPMENT")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, development["manager_id"], "ACCEPT", "Accepted")
                db.commit()
            val_dev = validate_development(db, project.id, ids["validator"])
            db.commit()
            assert val_dev.status == "PASS"

            build = build_and_persist_project(
                db, project.id, ids["main_manager"], run_sandbox=run_sandbox
            )
            db.commit()
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            # 5. TESTING + Cross-Stage Judge Backward Rework (DEVELOPMENT -> TESTING)
            testing = start_testing(db, project.id, ids["testing_manager"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()
            for task, worker_id in zip(testing["tasks"], testing["worker_ids"], strict=True):
                exec_out = _execute_mock_task(task, "TESTING")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, testing["manager_id"], "ACCEPT", "Accepted")
                db.commit()
            val_test = validate_testing(db, project.id, ids["validator"])
            db.commit()
            assert val_test.status == "PASS"

            dev_backend_task = development["tasks"][1]
            dev_backend_worker = development["worker_ids"][1]
            testing_integration_task = testing["tasks"][1]
            testing_integration_worker = testing["worker_ids"][1]

            plan = create_rework_plan(
                db,
                project.id,
                ids["testing_manager"],
                [dev_backend_task.id, testing_integration_task.id],
                {testing_integration_task.id: [dev_backend_task.id]},
                evidence=[{"ref": "cross-stage-integration-gap"}],
            )
            db.commit()
            review_judge_report(
                db,
                plan.id,
                ids["human_admin"],
                "APPROVE",
                "Approved cross-stage backward rework from TESTING to DEVELOPMENT",
            )
            db.commit()
            authorize_rework_plan(db, plan.id, ids["main_manager"])
            db.commit()

            # Re-execute Development backend task -> unblocks Testing integration task
            dev_exec = _execute_mock_task(dev_backend_task, "DEVELOPMENT")
            dev_sub = submit_task(
                db,
                dev_backend_task.id,
                dev_backend_worker,
                dev_exec["summary"],
                dev_exec["result"],
            )
            db.commit()
            review_submission(
                db, dev_sub.id, development["manager_id"], "ACCEPT", "Reworked backend accepted"
            )
            db.commit()
            validate_development(db, project.id, ids["validator"])
            db.commit()
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            test_exec = _execute_mock_task(testing_integration_task, "TESTING")
            test_sub = submit_task(
                db,
                testing_integration_task.id,
                testing_integration_worker,
                test_exec["summary"],
                test_exec["result"],
            )
            db.commit()
            review_submission(
                db, test_sub.id, testing["manager_id"], "ACCEPT", "Reworked test plan accepted"
            )
            db.commit()
            validate_testing(db, project.id, ids["validator"])
            db.commit()
            transition_stage(db, project.id, ids["main_manager"])
            db.commit()

            # 6. DEPLOYMENT + Single-Use HITL Approval Gate
            deployment = start_deployment(db, project.id, ids["deployment_manager"])
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            db.commit()
            for task, worker_id in zip(deployment["tasks"], deployment["worker_ids"], strict=True):
                exec_out = _execute_mock_task(task, "DEPLOYMENT")
                sub = submit_task(db, task.id, worker_id, exec_out["summary"], exec_out["result"])
                db.commit()
                review_submission(db, sub.id, deployment["manager_id"], "ACCEPT", "Accepted")
                db.commit()
            val_dep = validate_deployment(db, project.id, ids["validator"])
            db.commit()
            assert val_dep.status == "PASS"

            approval = request_approval(
                db,
                project.id,
                ids["human_admin"],
                "PRODUCTION_DEPLOYMENT",
                project.id,
                val_dep.id,
                ids["approver"],
                {"target": "demo-release"},
            )
            db.commit()
            decide_approval(
                db,
                approval.id,
                ids["approver"],
                "APPROVE",
                val_dep.id,
                "Approved for showcase release readiness",
            )
            db.commit()
            transitioned = transition_stage(
                db, project.id, ids["main_manager"], approval_id=approval.id
            )
            db.commit()

            depts = list(
                db.scalars(
                    select(Department)
                    .where(Department.project_id == project.id)
                    .order_by(Department.sequence)
                )
            )
            rework_items = list(
                db.scalars(select(ReworkPlanTask).where(ReworkPlanTask.rework_plan_id == plan.id))
            )
            approval_row = require_row(db.get(Approval, approval.id), "Approval disappeared")
            return {
                "project_id": project.id,
                "project_status": transitioned.status,
                "current_stage": transitioned.current_stage,
                "departments": {d.department_code: d.status for d in depts},
                "revision_attempts_preserved": require_row(
                    db.get(Task, req_tasks[0].id), "Demonstration task not found"
                ).attempt_count,
                "rework_plan_id": plan.id,
                "rework_status": plan.status,
                "rework_tasks": [item.status for item in rework_items],
                "build_id": build["build_id"],
                "build_directory": build["directory"],
                "sandbox_status": (build.get("sandbox_report") or {}).get("status", "NOT_RUN"),
                "approval_status": approval_row.status,
                "identities": ids,
            }


def main():
    result = run_demo()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
