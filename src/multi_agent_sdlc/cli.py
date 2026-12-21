"""Unified `sdlc` CLI supporting both HTTP (--api-url) and local SQLAlchemy DB modes."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import uvicorn
from sqlalchemy import select

from multi_agent_sdlc import autopilot, bootstrap, demo, dispatcher, worker
from multi_agent_sdlc.core.settings import get_settings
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
    ReworkPlanTask,
    Submission,
    Task,
    TaskAssignment,
    TaskAttempt,
)
from multi_agent_sdlc.domain.services import (
    add_dependency,
    answer_clarification,
    authorize_rework_plan,
    block_task,
    close_rework_plan,
    create_project,
    create_rework_plan,
    decide_approval,
    get_emergency_stop_state,
    get_project_audit_events,
    is_emergency_stop_active,
    project_tasks,
    request_approval,
    request_clarification,
    review_judge_report,
    review_submission,
    set_emergency_stop,
    start_deployment,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    submit_task,
    transition_stage,
)
from multi_agent_sdlc.orchestration.project_builder import build_and_persist_project
from multi_agent_sdlc.security.policy import Denied, authorize, authorize_system_action
from multi_agent_sdlc.validation.service import validate_department


def _to_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, list):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if hasattr(obj, "model_dump"):
        return _to_jsonable(obj.model_dump())
    if hasattr(obj, "__table__"):
        return {col.name: _to_jsonable(getattr(obj, col.name)) for col in obj.__table__.columns}
    return str(obj)


def _print_out(data: Any, *, pretty: bool = False) -> None:
    print(json.dumps(_to_jsonable(data), indent=2 if pretty else None, default=str))


def _api_request(
    api_url: str,
    method: str,
    path: str,
    *,
    actor_id: str | None = None,
    payload: Any = None,
    query: dict[str, Any] | None = None,
) -> Any:
    base = api_url.rstrip("/")
    url = f"{base}{path}"
    if query:
        clean_q = {k: v for k, v in query.items() if v is not None}
        if clean_q:
            url = f"{url}?{urlencode(clean_q)}"
    headers: dict[str, str] = {}
    if actor_id:
        headers["X-Actor-Id"] = actor_id
    body_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body_bytes, headers=headers, method=method.upper())
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {err_body}") from None
    except URLError as exc:
        raise RuntimeError(f"Connection error: {exc.reason}") from None


def _require_actor(actor_id: str | None) -> str:
    if not actor_id:
        raise ValueError("Missing --actor-id (or SDLC_ACTOR_ID environment variable)")
    return actor_id


def _load_json_arg(raw_json: str | None, file_path: str | None) -> Any:
    if file_path:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    if raw_json:
        return json.loads(raw_json)
    raise ValueError("Provide JSON input")


def _local_session():
    if get_settings().app_env == "development":
        Base.metadata.create_all(engine)
    return SessionLocal()


def _local_deny_commit(
    db, exc: Exception, actor_id: str, action: str, resource_type: str, resource_id: str
):
    pending = [
        {
            "actor_id": o.actor_id,
            "action": o.action,
            "resource_type": o.resource_type,
            "resource_id": o.resource_id,
            "decision": o.decision,
            "reason": o.reason,
            "project_id": o.project_id,
            "task_id": o.task_id,
            "approval_id": o.approval_id,
            "metadata_json": dict(o.metadata_json or {}),
        }
        for o in db.new
        if isinstance(o, AuditEvent) and o.decision == "DENY"
    ]
    db.rollback()
    if pending:
        for item in pending:
            db.add(AuditEvent(**item))
    else:
        db.add(
            AuditEvent(
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                decision="DENY",
                reason=str(exc)[:500],
            )
        )
    db.commit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sdlc", description="Multi-Agent SDLC unified CLI")
    parser.add_argument("--api-url", default=os.environ.get("SDLC_API_URL"))
    parser.add_argument("--actor-id", default=os.environ.get("SDLC_ACTOR_ID"))
    parser.add_argument("--pretty", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    # 1. serve
    p_serve = sub.add_parser("serve", help="Run the FastAPI + Web UI server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--reload", action="store_true")

    # 2. bootstrap
    sub.add_parser("bootstrap", help="Initialize database schema")

    # 3. demo
    p_demo = sub.add_parser("demo", help="Run full 6-department showcase workflow in mock mode")
    p_demo.add_argument("--no-sandbox", action="store_true")

    # 4. worker
    p_worker = sub.add_parser("worker", help="Run worker process for a specific actor")
    p_worker.add_argument("--actor-id", dest="worker_actor_id", required=True)
    p_worker.add_argument("--once", action="store_true")

    # 4b. worker-loop
    p_wloop = sub.add_parser(
        "worker-loop", help="Run multi-project worker loop across all active worker actors"
    )
    p_wloop.add_argument("--once", action="store_true")
    p_wloop.add_argument("--poll-seconds", type=float, default=2.0)

    # 5. dispatcher
    p_disp = sub.add_parser("dispatcher", help="Run outbox dispatcher")
    p_disp.add_argument("--once", action="store_true")
    p_disp.add_argument("--poll-seconds", type=float, default=2.0)

    # 5b. autopilot
    p_auto = sub.add_parser(
        "autopilot",
        help="Auto-advance customer projects (pauses at human release approval)",
    )
    p_auto.add_argument("--once", action="store_true")
    p_auto.add_argument("--poll-seconds", type=float, default=3.0)
    p_auto.add_argument("--all-projects", action="store_true")
    p_auto.add_argument("--no-sandbox", action="store_true")

    # 6. project
    p_proj = sub.add_parser("project", help="Project operations")
    proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)
    proj_sub.add_parser("list")
    p_pc = proj_sub.add_parser("create")
    p_pc.add_argument("--name", required=True)
    p_pc.add_argument("--description", default="")
    for cmd_name in ("get", "status", "start", "actors", "builds"):
        sp = proj_sub.add_parser(cmd_name)
        sp.add_argument("--project-id", required=True)
    p_pa = proj_sub.add_parser("audit")
    p_pa.add_argument("--project-id", required=True)
    p_pa.add_argument("--decision", choices=["ALLOW", "DENY"])
    p_pb = proj_sub.add_parser("build")
    p_pb.add_argument("--project-id", required=True)
    p_pb.add_argument("--sandbox", action="store_true")

    # 7. department
    p_dept = sub.add_parser("department", help="Department stage operations")
    dept_sub = p_dept.add_subparsers(dest="dept_cmd", required=True)
    p_dl = dept_sub.add_parser("list")
    p_dl.add_argument("--project-id", required=True)
    p_ds = dept_sub.add_parser("start")
    p_ds.add_argument("--project-id", required=True)
    p_ds.add_argument(
        "--department",
        required=True,
        choices=[
            "requirements",
            "planning",
            "system-design",
            "development",
            "testing",
            "deployment",
        ],
    )
    p_dv = dept_sub.add_parser("validate")
    p_dv.add_argument("--project-id", required=True)
    p_dt = dept_sub.add_parser("transition")
    p_dt.add_argument("--project-id", required=True)
    p_dt.add_argument("--approval-id")

    # 8. task
    p_task = sub.add_parser("task", help="Task operations")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)
    p_tl = task_sub.add_parser("list")
    p_tl.add_argument("--project-id", required=True)
    for cmd_name in ("get", "submissions"):
        sp = task_sub.add_parser(cmd_name)
        sp.add_argument("--task-id", required=True)
    p_ts = task_sub.add_parser("submit")
    p_ts.add_argument("--task-id", required=True)
    p_ts.add_argument("--summary", required=True)
    p_ts.add_argument("--result-json")
    p_ts.add_argument("--result-file")
    p_ts.add_argument("--artifact-version-id", action="append", default=[])
    p_tr = task_sub.add_parser("review")
    p_tr.add_argument("--task-id", required=True)
    p_tr.add_argument("--decision", required=True, choices=["ACCEPT", "REVISE"])
    p_tr.add_argument("--feedback", default="")
    p_tb = task_sub.add_parser("block")
    p_tb.add_argument("--task-id", required=True)
    p_tb.add_argument("--reason", required=True)
    p_tcl = task_sub.add_parser("clarify")
    p_tcl.add_argument("--task-id", required=True)
    p_tcl.add_argument("--question", required=True)
    p_tca = task_sub.add_parser("answer-clarification")
    p_tca.add_argument("--task-id", required=True)
    p_tca.add_argument("--response", required=True)
    p_tdep = task_sub.add_parser("add-dependency")
    p_tdep.add_argument("--task-id", required=True)
    p_tdep.add_argument("--depends-on", required=True)
    p_tdep.add_argument(
        "--type",
        default="FINISH_TO_START",
        choices=["FINISH_TO_START", "BLOCKING", "INFORMATIONAL"],
    )

    # 9. approval
    p_app = sub.add_parser("approval", help="HITL approval operations")
    app_sub = p_app.add_subparsers(dest="approval_cmd", required=True)
    app_sub.add_parser("pending")
    p_areq = app_sub.add_parser("request")
    p_areq.add_argument("--project-id", required=True)
    p_areq.add_argument("--action-type", required=True)
    p_areq.add_argument("--resource-id", required=True)
    p_areq.add_argument("--target-version", required=True)
    p_areq.add_argument("--approver-id", required=True)
    p_areq.add_argument("--payload-json", default="{}")
    p_adec = app_sub.add_parser("decide")
    p_adec.add_argument("--approval-id", required=True)
    p_adec.add_argument("--decision", required=True, choices=["APPROVE", "REJECT"])
    p_adec.add_argument("--target-version", required=True)
    p_adec.add_argument("--reason", required=True)

    # 10. rework
    p_rew = sub.add_parser("rework", help="Judge & rework DAG operations")
    rew_sub = p_rew.add_subparsers(dest="rework_cmd", required=True)
    p_rl = rew_sub.add_parser("list")
    p_rl.add_argument("--project-id", required=True)
    p_rg = rew_sub.add_parser("get")
    p_rg.add_argument("--plan-id", required=True)
    p_rc = rew_sub.add_parser("create")
    p_rc.add_argument("--project-id", required=True)
    p_rc.add_argument("--task-id", action="append", required=True)
    p_rc.add_argument("--dependencies-json", default="{}")
    p_rc.add_argument("--evidence-json", default="[]")
    p_rr = rew_sub.add_parser("review")
    p_rr.add_argument("--plan-id", required=True)
    p_rr.add_argument("--decision", required=True, choices=["APPROVE", "REJECT"])
    p_rr.add_argument("--reason", required=True)
    p_ra = rew_sub.add_parser("authorize")
    p_ra.add_argument("--plan-id", required=True)
    p_rcl = rew_sub.add_parser("close")
    p_rcl.add_argument("--plan-id", required=True)
    p_rcl.add_argument("--validation-id")

    # 11. system
    p_sys = sub.add_parser("system", help="System health & emergency stop controls")
    sys_sub = p_sys.add_subparsers(dest="system_cmd", required=True)
    sys_sub.add_parser("health")
    p_es = sys_sub.add_parser("emergency-stop")
    es_sub = p_es.add_subparsers(dest="estop_cmd", required=True)
    es_sub.add_parser("status")
    for es_act in ("enable", "disable"):
        sp = es_sub.add_parser(es_act)
        sp.add_argument("--reason", required=True)

    return parser


def _dispatch_api(args: argparse.Namespace) -> Any:
    api_url = args.api_url
    actor_id = args.actor_id

    if args.command == "project":
        c = args.project_cmd
        if c == "list":
            return _api_request(api_url, "GET", "/api/v1/projects", actor_id=actor_id)
        if c == "create":
            return _api_request(
                api_url,
                "POST",
                "/api/v1/projects",
                payload={"name": args.name, "description": args.description},
            )
        if c == "get":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}",
                actor_id=_require_actor(actor_id),
            )
        if c == "status":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}/status",
                actor_id=_require_actor(actor_id),
            )
        if c == "start":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/start",
                actor_id=_require_actor(actor_id),
            )
        if c == "actors":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}/actors",
                actor_id=_require_actor(actor_id),
            )
        if c == "audit":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}/audit",
                actor_id=_require_actor(actor_id),
                query={"decision": args.decision},
            )
        if c == "build":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/build",
                actor_id=_require_actor(actor_id),
                query={"run_sandbox": str(bool(args.sandbox)).lower()},
            )
        if c == "builds":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}/builds",
                actor_id=_require_actor(actor_id),
            )

    if args.command == "department":
        c = args.dept_cmd
        if c == "list":
            return _api_request(
                api_url,
                "GET",
                f"/api/v1/projects/{args.project_id}/departments",
                actor_id=_require_actor(actor_id),
            )
        if c == "start":
            if args.department == "requirements":
                return _api_request(
                    api_url,
                    "POST",
                    f"/api/v1/projects/{args.project_id}/start",
                    actor_id=_require_actor(actor_id),
                )
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/departments/{args.department}/start",
                actor_id=_require_actor(actor_id),
            )
        if c == "validate":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/validate",
                actor_id=_require_actor(actor_id),
            )
        if c == "transition":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/transition",
                actor_id=_require_actor(actor_id),
                payload={"approval_id": args.approval_id} if args.approval_id else {},
            )

    if args.command == "task":
        c = args.task_cmd
        aid = _require_actor(actor_id)
        if c == "list":
            return _api_request(
                api_url, "GET", f"/api/v1/projects/{args.project_id}/tasks", actor_id=aid
            )
        if c == "get":
            return _api_request(api_url, "GET", f"/api/v1/tasks/{args.task_id}", actor_id=aid)
        if c == "submissions":
            return _api_request(
                api_url, "GET", f"/api/v1/tasks/{args.task_id}/submissions", actor_id=aid
            )
        if c == "submit":
            result_obj = _load_json_arg(args.result_json, args.result_file)
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/submit",
                actor_id=aid,
                payload={
                    "summary": args.summary,
                    "result": result_obj,
                    "artifact_version_ids": args.artifact_version_id,
                },
            )
        if c == "review":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/review",
                actor_id=aid,
                payload={"decision": args.decision, "feedback": args.feedback},
            )
        if c == "block":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/block",
                actor_id=aid,
                payload={"question": args.reason},
            )
        if c == "clarify":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/clarification",
                actor_id=aid,
                payload={"question": args.question},
            )
        if c == "answer-clarification":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/clarification/answer",
                actor_id=aid,
                payload={"response": args.response},
            )
        if c == "add-dependency":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/tasks/{args.task_id}/dependencies",
                actor_id=aid,
                payload={
                    "depends_on_task_id": args.depends_on,
                    "dependency_type": args.type,
                },
            )

    if args.command == "approval":
        c = args.approval_cmd
        aid = _require_actor(actor_id)
        if c == "pending":
            return _api_request(api_url, "GET", "/api/v1/approvals/pending", actor_id=aid)
        if c == "request":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/approvals",
                actor_id=aid,
                payload={
                    "action_type": args.action_type,
                    "target_resource_id": args.resource_id,
                    "target_version": args.target_version,
                    "approver_id": args.approver_id,
                    "request_payload": json.loads(args.payload_json),
                },
            )
        if c == "decide":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/approvals/{args.approval_id}/decision",
                actor_id=aid,
                payload={
                    "decision": args.decision,
                    "target_version": args.target_version,
                    "reason": args.reason,
                },
            )

    if args.command == "rework":
        c = args.rework_cmd
        aid = _require_actor(actor_id)
        if c == "list":
            return _api_request(
                api_url, "GET", f"/api/v1/projects/{args.project_id}/rework-plans", actor_id=aid
            )
        if c == "get":
            return _api_request(
                api_url, "GET", f"/api/v1/rework-plans/{args.plan_id}", actor_id=aid
            )
        if c == "create":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/projects/{args.project_id}/rework-requests",
                actor_id=aid,
                payload={
                    "task_ids": args.task_id,
                    "dependencies": json.loads(args.dependencies_json),
                    "evidence": json.loads(args.evidence_json),
                },
            )
        if c == "review":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/rework-plans/{args.plan_id}/human-review",
                actor_id=aid,
                payload={"decision": args.decision, "reason": args.reason},
            )
        if c == "authorize":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/rework-plans/{args.plan_id}/authorize",
                actor_id=aid,
            )
        if c == "close":
            return _api_request(
                api_url,
                "POST",
                f"/api/v1/rework-plans/{args.plan_id}/close",
                actor_id=aid,
                payload={"validation_id": args.validation_id} if args.validation_id else {},
            )

    if args.command == "system":
        c = args.system_cmd
        if c == "health":
            return _api_request(api_url, "GET", "/health")
        if c == "emergency-stop":
            aid = _require_actor(actor_id)
            if args.estop_cmd == "status":
                return _api_request(api_url, "GET", "/api/v1/system/emergency-stop", actor_id=aid)
            return _api_request(
                api_url,
                "POST",
                "/api/v1/system/emergency-stop",
                actor_id=aid,
                payload={"enabled": args.estop_cmd == "enable", "reason": args.reason},
            )

    raise ValueError("Unsupported command")


def _dispatch_local(args: argparse.Namespace) -> Any:
    actor_id = args.actor_id
    with _local_session() as db:
        try:
            if args.command == "project":
                c = args.project_cmd
                if c == "list":
                    return list(
                        db.scalars(select(Project).order_by(Project.created_at.desc())).all()
                    )
                if c == "create":
                    proj, ids = create_project(db, args.name, args.description)
                    db.commit()
                    return {"project": proj, "identities": ids}
                aid = _require_actor(actor_id)
                if c == "get":
                    authorize(db, aid, "read", args.project_id)
                    proj = db.get(Project, args.project_id)
                    db.commit()
                    return proj
                if c == "status":
                    authorize(db, aid, "read", args.project_id)
                    proj = db.get(Project, args.project_id)
                    if not proj:
                        raise LookupError("Project not found")
                    depts = list(
                        db.scalars(
                            select(Department)
                            .where(Department.project_id == args.project_id)
                            .order_by(Department.sequence)
                        ).all()
                    )
                    db.commit()
                    return {
                        "project_id": args.project_id,
                        "status": proj.status,
                        "current_stage": proj.current_stage,
                        "departments": [
                            {"code": d.department_code, "status": d.status} for d in depts
                        ],
                    }
                if c == "start":
                    tasks = start_project(db, args.project_id, aid)
                    db.commit()
                    return {"tasks": tasks}
                if c == "actors":
                    authorize(db, aid, "read", args.project_id)
                    rows = list(
                        db.scalars(
                            select(Actor)
                            .where(Actor.project_id == args.project_id)
                            .order_by(Actor.role)
                        ).all()
                    )
                    db.commit()
                    return rows
                if c == "audit":
                    authorize(db, aid, "read", args.project_id)
                    rows = get_project_audit_events(db, args.project_id, decision=args.decision)
                    db.commit()
                    return rows
                if c == "build":
                    res = build_and_persist_project(
                        db, args.project_id, aid, run_sandbox=bool(args.sandbox)
                    )
                    db.commit()
                    return res
                if c == "builds":
                    authorize(db, aid, "read", args.project_id)
                    rows = list(
                        db.scalars(
                            select(ProjectBuild)
                            .where(ProjectBuild.project_id == args.project_id)
                            .order_by(ProjectBuild.created_at.desc())
                        ).all()
                    )
                    db.commit()
                    return rows

            if args.command == "department":
                c = args.dept_cmd
                aid = _require_actor(actor_id)
                if c == "list":
                    authorize(db, aid, "read", args.project_id)
                    depts = list(
                        db.scalars(
                            select(Department)
                            .where(Department.project_id == args.project_id)
                            .order_by(Department.sequence)
                        ).all()
                    )
                    db.commit()
                    return depts
                if c == "start":
                    starters = {
                        "requirements": start_project,
                        "planning": start_planning,
                        "system-design": start_system_design,
                        "development": start_development,
                        "testing": start_testing,
                        "deployment": start_deployment,
                    }
                    res = starters[args.department](db, args.project_id, aid)
                    db.commit()
                    return res
                if c == "validate":
                    proj = db.get(Project, args.project_id)
                    if not proj:
                        raise LookupError("Project not found")
                    run = validate_department(db, args.project_id, proj.current_stage, aid)
                    db.commit()
                    return run
                if c == "transition":
                    proj = transition_stage(db, args.project_id, aid, approval_id=args.approval_id)
                    db.commit()
                    return proj

            if args.command == "task":
                c = args.task_cmd
                aid = _require_actor(actor_id)
                if c == "list":
                    proj = db.get(Project, args.project_id)
                    if not proj:
                        raise LookupError("Project not found")
                    actor = db.get(Actor, aid)
                    if not actor:
                        db.add(
                            AuditEvent(
                                actor_id=aid,
                                project_id=args.project_id,
                                action="read_tasks",
                                resource_type="project",
                                resource_id=args.project_id,
                                decision="DENY",
                                reason="Unknown actor",
                            )
                        )
                        raise PermissionError("Unknown actor")
                    if "_worker_" in actor.role:
                        if actor.status != "ACTIVE":
                            db.add(
                                AuditEvent(
                                    actor_id=actor.id,
                                    project_id=args.project_id,
                                    action="read_tasks",
                                    resource_type="project",
                                    resource_id=args.project_id,
                                    decision="DENY",
                                    reason="Inactive worker actor",
                                )
                            )
                            raise PermissionError("Inactive worker actor")
                        assigned = set(
                            db.scalars(
                                select(TaskAssignment.task_id).where(
                                    TaskAssignment.actor_id == actor.id,
                                    TaskAssignment.ended_at.is_(None),
                                    TaskAssignment.delivery_status == "DELIVERED",
                                )
                            ).all()
                        )
                        rows = [
                            task
                            for task in project_tasks(db, args.project_id)
                            if task.id in assigned
                        ]
                        if not rows:
                            db.add(
                                AuditEvent(
                                    actor_id=actor.id,
                                    project_id=args.project_id,
                                    action="read_tasks",
                                    resource_type="project",
                                    resource_id=args.project_id,
                                    decision="DENY",
                                    reason="no assigned task in project",
                                )
                            )
                            raise PermissionError("No task access in project")
                        db.add(
                            AuditEvent(
                                actor_id=actor.id,
                                project_id=args.project_id,
                                action="read_tasks",
                                resource_type="project",
                                resource_id=args.project_id,
                                decision="ALLOW",
                                reason="assigned task context",
                            )
                        )
                        db.commit()
                        return rows
                    authorize(db, aid, "read", args.project_id)
                    rows = project_tasks(db, args.project_id)
                    db.commit()
                    return rows
                if c == "get":
                    authorize(db, aid, "read_task", task_id=args.task_id)
                    t = db.get(Task, args.task_id)
                    db.commit()
                    return t
                if c == "submissions":
                    authorize(db, aid, "review", task_id=args.task_id)
                    rows = db.execute(
                        select(Submission, TaskAttempt)
                        .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
                        .where(TaskAttempt.task_id == args.task_id)
                        .order_by(TaskAttempt.attempt_number)
                    ).all()
                    db.commit()
                    return [{"submission": s, "attempt": a} for s, a in rows]
                if c == "submit":
                    res = submit_task(
                        db,
                        args.task_id,
                        aid,
                        args.summary,
                        _load_json_arg(args.result_json, args.result_file),
                        args.artifact_version_id,
                    )
                    db.commit()
                    return res
                if c == "review":
                    sub = db.scalar(
                        select(Submission)
                        .join(TaskAttempt)
                        .where(TaskAttempt.task_id == args.task_id)
                        .order_by(TaskAttempt.attempt_number.desc())
                    )
                    if not sub:
                        raise LookupError("Submission not found")
                    t = review_submission(db, sub.id, aid, args.decision, args.feedback)
                    db.commit()
                    return t
                if c == "block":
                    t = block_task(db, args.task_id, aid, args.reason)
                    db.commit()
                    return t
                if c == "clarify":
                    msg = request_clarification(db, args.task_id, aid, args.question)
                    db.commit()
                    return msg
                if c == "answer-clarification":
                    msg = answer_clarification(db, args.task_id, aid, args.response)
                    db.commit()
                    return msg
                if c == "add-dependency":
                    dep = add_dependency(db, args.task_id, args.depends_on, args.type, actor_id=aid)
                    db.commit()
                    return dep

            if args.command == "approval":
                c = args.approval_cmd
                aid = _require_actor(actor_id)
                if c == "pending":
                    actor = db.get(Actor, aid)
                    if not actor or actor.status != "ACTIVE" or actor.role != "human_admin":
                        db.add(
                            AuditEvent(
                                actor_id=aid,
                                project_id=actor.project_id if actor else None,
                                action="read_pending_approvals",
                                resource_type="project",
                                resource_id=(
                                    actor.project_id if actor and actor.project_id else "unknown"
                                ),
                                decision="DENY",
                                reason=(
                                    "Only a human project administrator can view pending approvals"
                                ),
                            )
                        )
                        raise PermissionError(
                            "Only a human project administrator can view pending approvals"
                        )
                    rows = list(
                        db.scalars(
                            select(Approval).where(
                                Approval.project_id == actor.project_id,
                                Approval.approver_id == actor.id,
                                Approval.status == "PENDING",
                            )
                        ).all()
                    )
                    db.add(
                        AuditEvent(
                            actor_id=actor.id,
                            project_id=actor.project_id,
                            action="read_pending_approvals",
                            resource_type="project",
                            resource_id=actor.project_id or "unknown",
                            decision="ALLOW",
                            reason="project-scoped approvals",
                        )
                    )
                    db.commit()
                    return rows
                if c == "request":
                    row = request_approval(
                        db,
                        args.project_id,
                        aid,
                        args.action_type,
                        args.resource_id,
                        args.target_version,
                        args.approver_id,
                        json.loads(args.payload_json),
                    )
                    db.commit()
                    return row
                if c == "decide":
                    row = decide_approval(
                        db, args.approval_id, aid, args.decision, args.target_version, args.reason
                    )
                    db.commit()
                    return row

            if args.command == "rework":
                c = args.rework_cmd
                aid = _require_actor(actor_id)
                if c == "list":
                    authorize(db, aid, "read", args.project_id)
                    plans = list(
                        db.scalars(
                            select(ReworkPlan)
                            .where(ReworkPlan.project_id == args.project_id)
                            .order_by(ReworkPlan.created_at.desc())
                        ).all()
                    )
                    db.commit()
                    return plans
                if c == "get":
                    plan = db.get(ReworkPlan, args.plan_id)
                    if not plan:
                        raise LookupError("Rework plan not found")
                    authorize(db, aid, "read", plan.project_id)
                    items = list(
                        db.scalars(
                            select(ReworkPlanTask).where(ReworkPlanTask.rework_plan_id == plan.id)
                        ).all()
                    )
                    db.commit()
                    return {"plan": plan, "tasks": items}
                if c == "create":
                    plan = create_rework_plan(
                        db,
                        args.project_id,
                        aid,
                        args.task_id,
                        json.loads(args.dependencies_json),
                        json.loads(args.evidence_json),
                    )
                    db.commit()
                    return plan
                if c == "review":
                    plan = review_judge_report(db, args.plan_id, aid, args.decision, args.reason)
                    db.commit()
                    return plan
                if c == "authorize":
                    plan = authorize_rework_plan(db, args.plan_id, aid)
                    db.commit()
                    return plan
                if c == "close":
                    plan = close_rework_plan(
                        db, args.plan_id, aid, validation_id=args.validation_id
                    )
                    db.commit()
                    return plan

            if args.command == "system":
                c = args.system_cmd
                if c == "health":
                    provider = get_settings().llm_provider
                    return {
                        "status": "ok",
                        "provider": provider,
                        "llm_provider": provider,
                        "emergency_stop": is_emergency_stop_active(db),
                    }
                if c == "emergency-stop":
                    aid = _require_actor(actor_id)
                    if args.estop_cmd == "status":
                        authorize_system_action(db, aid, "emergency_stop_read")
                        state = get_emergency_stop_state(db)
                        db.commit()
                        return state
                    state = set_emergency_stop(db, aid, args.estop_cmd == "enable", args.reason)
                    db.commit()
                    return state

            raise ValueError("Unsupported command")
        except (Denied, PermissionError) as exc:
            _local_deny_commit(
                db,
                exc,
                actor_id or "unknown",
                args.command,
                "system",
                "cli",
            )
            raise
        except Exception:
            db.rollback()
            raise


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "serve":
            uvicorn.run(
                "multi_agent_sdlc.main:app",
                host=args.host,
                port=args.port,
                reload=args.reload,
            )
            return 0
        if args.command == "bootstrap":
            bootstrap.main()
            return 0
        if args.command == "demo":
            _print_out(demo.run_demo(run_sandbox=not args.no_sandbox), pretty=True)
            return 0
        if args.command == "worker":
            sys.argv = [
                "sdlc-worker",
                "--actor-id",
                args.worker_actor_id,
                *(["--once"] if args.once else []),
            ]
            worker.main()
            return 0
        if args.command == "worker-loop":
            worker.run_loop(once=args.once, poll_seconds=args.poll_seconds)
            return 0
        if args.command == "dispatcher":
            sys.argv = [
                "sdlc-dispatcher",
                "--poll-seconds",
                str(args.poll_seconds),
                *(["--once"] if args.once else []),
            ]
            dispatcher.main()
            return 0
        if args.command == "autopilot":
            autopilot.run_loop(
                once=args.once,
                poll_seconds=args.poll_seconds,
                include_all_projects=args.all_projects,
                run_sandbox=not args.no_sandbox,
            )
            return 0

        result = _dispatch_api(args) if args.api_url else _dispatch_local(args)
        _print_out(result, pretty=args.pretty)
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
