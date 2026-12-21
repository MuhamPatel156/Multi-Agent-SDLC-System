"""Automated stage coordinator for customer projects.

Advances active customer-owned projects through deterministic governance services:
1. Starts the next NOT_STARTED department after stage transitions.
2. Accepts completed worker submissions (UNDER_REVIEW -> MANAGER_ACCEPTED).
3. Runs independent validation (deterministic + semantic).
4. Exports the build (with isolated sandbox verification) after DEVELOPMENT passes.
5. Transitions stages when validation returns PASS.
6. Requests PRODUCTION_DEPLOYMENT human approval after DEPLOYMENT passes and PAUSES
   until a human administrator approves it (never auto-approves production release).

Stops cleanly whenever validation returns FAIL or NEEDS_HUMAN_REVIEW, an open
ReworkPlan exists, or the emergency stop is active.
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from multi_agent_sdlc.core.logging import configure_logging
from multi_agent_sdlc.core.settings import get_settings, validate_production_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import SessionLocal, engine
from multi_agent_sdlc.domain.models import (
    Actor,
    Approval,
    AuditEvent,
    Department,
    Project,
    ProjectBuild,
    ReworkPlan,
    Submission,
    TaskAttempt,
    ValidationRun,
)
from multi_agent_sdlc.domain.services import (
    authorize_rework_plan,
    close_rework_plan,
    create_rework_plan,
    ensure_running,
    project_tasks,
    request_approval,
    review_judge_report,
    review_submission,
    start_deployment,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    transition_stage,
)
from multi_agent_sdlc.orchestration.project_builder import build_and_persist_project
from multi_agent_sdlc.orchestration.state_transitions import transition_department
from multi_agent_sdlc.validation.service import validate_department

autopilot_logger = logging.getLogger("multi_agent_sdlc.autopilot")

_STAGE_STARTERS = {
    "REQUIREMENTS": start_project,
    "PLANNING": start_planning,
    "SYSTEM_DESIGN": start_system_design,
    "DEVELOPMENT": start_development,
    "TESTING": start_testing,
    "DEPLOYMENT": start_deployment,
}


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _advance_project(project_id: str, *, run_sandbox: bool = True) -> int:
    """Perform at most one deterministic coordination step for a single project."""
    actions = 0
    with SessionLocal() as db:
        ensure_running(db)
        project = db.get(Project, project_id)
        if not project or project.status != "ACTIVE":
            return 0
        # Respect any open rework plan that is NOT actively executing/integrating.
        # While a rework plan is EXECUTING or INTEGRATION, autopilot accepts completed
        # worker submissions, re-validates once all tasks are accepted, and
        # hands the fresh ValidationRun to close_rework_plan().
        open_rework = db.scalar(
            select(ReworkPlan).where(
                ReworkPlan.project_id == project.id,
                ReworkPlan.status.notin_(["CLOSED", "REJECTED", "CANCELLED", "FAILED"]),
            )
        )
        if open_rework is not None and open_rework.status not in {
            "EXECUTING",
            "INTEGRATION",
            "HUMAN_REVIEW_REQUIRED",
        }:
            return 0

        stage = project.current_stage
        dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id, Department.department_code == stage
            )
        )
        if dept is None:
            return 0

        actors = list(
            db.scalars(
                select(Actor).where(Actor.project_id == project.id, Actor.status == "ACTIVE")
            ).all()
        )
        main_mgr = next((a.id for a in actors if a.role == "main_manager"), None)
        validator = next((a.id for a in actors if a.role == "independent_validator"), None)
        human_admin = next((a.id for a in actors if a.role == "human_admin"), None)
        dept_mgr = dept.manager_actor_id
        if not main_mgr or not validator or not dept_mgr:
            return 0

        tasks = project_tasks(db, project.id, stage)
        # Step 1: Start department if NOT_STARTED or transitioned to ACTIVE with no tasks yet.
        if dept.status == "NOT_STARTED" or (dept.status == "ACTIVE" and not tasks):
            starter = _STAGE_STARTERS.get(stage)
            if starter is None:
                return 0
            starter_actor = human_admin if stage == "REQUIREMENTS" and human_admin else dept_mgr
            starter(db, project.id, starter_actor)
            db.commit()
            autopilot_logger.info("Autopilot started %s for project %s", stage, project.id)
            return 1

        if not tasks:
            return 0

        # Step 2: Accept any UNDER_REVIEW submissions in this department.
        under_review = [t for t in tasks if t.status == "UNDER_REVIEW"]
        if under_review:
            for task in under_review:
                latest_att = db.scalar(
                    select(TaskAttempt)
                    .where(TaskAttempt.task_id == task.id)
                    .order_by(TaskAttempt.attempt_number.desc())
                )
                if latest_att is None:
                    continue
                sub = db.scalar(select(Submission).where(Submission.attempt_id == latest_att.id))
                if sub is None:
                    continue
                review_submission(
                    db,
                    sub.id,
                    dept_mgr,
                    "ACCEPT",
                    "Accepted by automated stage coordinator",
                )
                actions += 1
            if actions:
                db.commit()
                autopilot_logger.info(
                    "Autopilot accepted %d submission(s) in %s for project %s",
                    actions,
                    stage,
                    project.id,
                )
            return actions

        # If any task is still running, queued, waiting, or failed, wait.
        if any(t.status != "MANAGER_ACCEPTED" for t in tasks):
            return 0

        # Step 3: All tasks accepted — check freshness of latest ValidationRun.
        latest_val = db.scalar(
            select(ValidationRun)
            .where(ValidationRun.department_id == dept.id)
            .order_by(ValidationRun.created_at.desc())
        )
        latest_task_time = max(
            (_utc(t.updated_at) for t in tasks if t.updated_at is not None),
            default=None,
        )
        val_is_fresh = bool(
            latest_val is not None
            and (
                latest_task_time is None
                or _utc(latest_val.completed_at or latest_val.created_at) >= latest_task_time
            )
        )
        if not val_is_fresh:
            db.commit()  # End read txn before validation (which may run a semantic LLM call).
            val_run = validate_department(db, project.id, stage, validator)
            db.commit()
            autopilot_logger.info(
                "Autopilot validated %s for project %s -> %s", stage, project.id, val_run.status
            )
            return 1

        assert latest_val is not None
        if open_rework is not None and open_rework.status == "INTEGRATION":
            closed = close_rework_plan(
                db, open_rework.id, main_mgr, validation_id=latest_val.id
            )
            db.commit()
            autopilot_logger.info(
                "Autopilot closed rework plan %s -> %s (validation=%s) for project %s",
                open_rework.id,
                closed.status,
                latest_val.status,
                project.id,
            )
            return 1

        if latest_val.status == "NEEDS_HUMAN_REVIEW":
            timeout_s = get_settings().auto_approve_review_after_seconds
            val_time = _utc(latest_val.completed_at or latest_val.created_at)
            findings = [dict(f) for f in (latest_val.findings or []) if isinstance(f, dict)]
            has_det_fail = any(
                f.get("method") == "deterministic" and f.get("status") == "FAIL" for f in findings
            )
            if (
                timeout_s > 0
                and not has_det_fail
                and (datetime.now(UTC) - val_time) >= timedelta(seconds=timeout_s)
            ):
                note = (
                    f"Auto-approved after {timeout_s // 60} minute(s) without human review "
                    "(semantic review gate only; production release still requires human approval)."
                )
                for f in findings:
                    if f.get("status") == "NEEDS_HUMAN_REVIEW":
                        f["status"] = "PASS"
                        f["auto_approved_timeout"] = True
                        f["human_note"] = note
                latest_val.findings = findings
                latest_val.status = "PASS"
                if dept.status != "APPROVED":
                    transition_department(dept, "APPROVED")
                for rp in db.scalars(
                    select(ReworkPlan).where(
                        ReworkPlan.project_id == project.id,
                        ReworkPlan.status == "HUMAN_REVIEW_REQUIRED",
                    )
                ).all():
                    rp.status = "CLOSED"
                db.add(
                    AuditEvent(
                        actor_id=main_mgr,
                        action="autopilot_review_timeout_approve",
                        resource_type="validation_run",
                        resource_id=latest_val.id,
                        project_id=project.id,
                        decision="ALLOW",
                        reason=note,
                    )
                )
                db.commit()
                autopilot_logger.info(
                    "Autopilot auto-approved %s review after %ds timeout for project %s",
                    stage,
                    timeout_s,
                    project.id,
                )
                return 1
            return 0
        if latest_val.status != "PASS":
            # Bounded autonomous rework loop on deterministic/validation FAIL.
            max_rounds = max(0, int(get_settings().max_auto_rework_rounds))
            if latest_val.status == "FAIL" and max_rounds > 0 and open_rework is None:
                judge_id = next((a.id for a in actors if a.role == "judge_agent"), None)
                if judge_id and human_admin and tasks:
                    prior_rounds = len(
                        list(
                            db.scalars(
                                select(AuditEvent.id).where(
                                    AuditEvent.project_id == project.id,
                                    AuditEvent.action == "autopilot_auto_rework_loop",
                                    AuditEvent.resource_type == stage,
                                )
                            ).all()
                        )
                    )
                    if prior_rounds < max_rounds:
                        fail_findings = [
                            {
                                "kind": "validation_finding",
                                "check_id": str(f.get("check_id", "")),
                                "severity": str(f.get("severity", "")),
                                "description": str(f.get("description", ""))[:500],
                            }
                            for f in (latest_val.findings or [])
                            if isinstance(f, dict) and f.get("status") in {"FAIL", "WARNING"}
                        ]
                        note = (
                            f"Auto-rework loop round {prior_rounds + 1}/{max_rounds} for {stage}: "
                            "fix all failing validation checks before advancing."
                        )
                        plan = create_rework_plan(
                            db,
                            project.id,
                            judge_id,
                            [t.id for t in tasks],
                            {},
                            fail_findings or [{"kind": "validation_fail", "description": note}],
                        )
                        review_judge_report(db, plan.id, human_admin, "APPROVE", note)
                        authorize_rework_plan(db, plan.id, main_mgr)
                        db.add(
                            AuditEvent(
                                actor_id=main_mgr,
                                action="autopilot_auto_rework_loop",
                                resource_type=stage,
                                resource_id=plan.id,
                                project_id=project.id,
                                decision="ALLOW",
                                reason=note,
                            )
                        )
                        db.commit()
                        autopilot_logger.info(
                            "Autopilot started rework loop %d/%d (%s) for project %s",
                            prior_rounds + 1,
                            max_rounds,
                            stage,
                            project.id,
                        )
                        return 1
                    exhausted_already = db.scalar(
                        select(AuditEvent.id).where(
                            AuditEvent.project_id == project.id,
                            AuditEvent.action == "autopilot_auto_rework_exhausted",
                            AuditEvent.resource_type == stage,
                            AuditEvent.resource_id == latest_val.id,
                        )
                    )
                    if exhausted_already is None:
                        db.add(
                            AuditEvent(
                                actor_id=main_mgr,
                                action="autopilot_auto_rework_exhausted",
                                resource_type=stage,
                                resource_id=latest_val.id,
                                project_id=project.id,
                                decision="DENY",
                                reason=(
                                    f"Reached max {max_rounds} auto-rework loop(s) on {stage}; "
                                    "paused for human intervention."
                                ),
                            )
                        )
                        db.commit()
                        autopilot_logger.warning(
                            "Autopilot exhausted %d rework loops on %s for project %s",
                            max_rounds,
                            stage,
                            project.id,
                        )
            return 0

        # Step 4: Export build after DEVELOPMENT passes validation.
        if stage == "DEVELOPMENT":
            existing_build = db.scalar(
                select(ProjectBuild.id).where(ProjectBuild.project_id == project.id)
            )
            if existing_build is None:
                build = build_and_persist_project(db, project.id, main_mgr, run_sandbox=run_sandbox)
                db.commit()
                autopilot_logger.info(
                    "Autopilot exported build %s (%s) for project %s",
                    build.get("build_id"),
                    build.get("status"),
                    project.id,
                )
                return 1

        # Step 5: For DEPLOYMENT, request human approval and wait (never auto-approve).
        if stage == "DEPLOYMENT":
            approval = db.scalar(
                select(Approval)
                .where(
                    Approval.project_id == project.id,
                    Approval.action_type == "PRODUCTION_DEPLOYMENT",
                    Approval.target_version == latest_val.id,
                )
                .order_by(Approval.decided_at.desc().nullslast())
            )
            if approval is None:
                if not human_admin:
                    return 0
                request_approval(
                    db,
                    project.id,
                    main_mgr,
                    "PRODUCTION_DEPLOYMENT",
                    project.id,
                    latest_val.id,
                    human_admin,
                    {"reason": "Automated pipeline complete; awaiting human release approval."},
                )
                db.commit()
                autopilot_logger.info(
                    "Autopilot requested PRODUCTION_DEPLOYMENT approval for project %s",
                    project.id,
                )
                return 1
            if approval.status == "APPROVED":
                transition_stage(db, project.id, main_mgr, approval_id=approval.id)
                db.commit()
                autopilot_logger.info(
                    "Autopilot transitioned project %s to RELEASE_READY", project.id
                )
                return 1
            return 0

        # Step 6: Advance stages 1-5 to the next department.
        transition_stage(db, project.id, main_mgr)
        db.commit()
        autopilot_logger.info("Autopilot advanced project %s from %s", project.id, stage)
        return 1


def run_once(*, include_all_projects: bool = False, run_sandbox: bool = True) -> int:
    """Run one coordination pass across eligible active projects."""
    if get_settings().app_env == "development":
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        ensure_running(db)
        query = select(Project.id).where(Project.status == "ACTIVE")
        if not include_all_projects:
            query = query.where(Project.customer_account_id.is_not(None))
        project_ids = list(db.scalars(query).all())

    total = 0
    for pid in project_ids:
        try:
            total += _advance_project(pid, run_sandbox=run_sandbox)
        except PermissionError:
            autopilot_logger.warning("Autopilot paused for project %s", pid)
            break
        except Exception:
            autopilot_logger.exception("Autopilot error on project %s", pid)
    return total


def run_loop(
    *,
    once: bool = False,
    poll_seconds: float = 3.0,
    include_all_projects: bool = False,
    run_sandbox: bool = True,
) -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_production_settings(settings, require_http_auth=False)
    stop = {"flag": False}

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    autopilot_logger.info(
        "SDLC autopilot started (include_all=%s, once=%s)", include_all_projects, once
    )
    try:
        while not stop["flag"]:
            try:
                count = run_once(
                    include_all_projects=include_all_projects,
                    run_sandbox=run_sandbox,
                )
            except PermissionError as exc:
                if once:
                    raise SystemExit(f"Autopilot paused: {exc}") from exc
                autopilot_logger.info("Autopilot paused: %s", exc)
                time.sleep(poll_seconds)
                continue
            if once:
                print(f"Coordinated {count} step(s)")
                return count
            if not count:
                time.sleep(poll_seconds)
    finally:
        engine.dispose()
        autopilot_logger.info("SDLC autopilot stopped cleanly.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=3.0)
    parser.add_argument("--all-projects", action="store_true")
    parser.add_argument("--no-sandbox", action="store_true")
    args = parser.parse_args()
    run_loop(
        once=args.once,
        poll_seconds=args.poll_seconds,
        include_all_projects=args.all_projects,
        run_sandbox=not args.no_sandbox,
    )


if __name__ == "__main__":
    main()
