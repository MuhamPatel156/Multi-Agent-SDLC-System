"""AetherForge Glassmorphism v3 Customer Workspace API router.

Provides real, PostgreSQL-backed endpoints for all 10 AetherForge pages:
- Dashboard (SDLC Workflow Orchestrator)
- Agent Chat (multi-channel + file/image attachments)
- Artifacts & Code Explorer (real immutable ArtifactVersions + build files)
- Previous Projects & Client Delivery Archive
- Subscriptions & Resource Usage (real DB usage + local plan management)
- Swarm Configuration & Prompt Engineering Lab + RAG Knowledge Base
- Observability & Autonomous Telemetry Dashboard
- Sandbox IDE (read-only code viewer + isolated Docker TestBot runner)
- White-Label Client Handover Portal & Ownership Transfer Guardrails

Security invariants:
- Every route requires an authenticated customer session (require_customer).
- Every project route verifies project.customer_account_id == account.id.
- Host filesystem paths, usernames, and secrets are NEVER returned.
- Generated code is NEVER executed on the host — TestBot uses Docker sandbox only.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.core.limits import MAX_UPLOAD_BYTES
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.session import get_db
from multi_agent_sdlc.documents.pdf_extractor import PdfExtractionError, extract_pdf_text_and_ocr
from multi_agent_sdlc.domain.models import (
    Actor,
    AgentRun,
    Approval,
    Artifact,
    ArtifactVersion,
    AuditEvent,
    CustomerAccount,
    Department,
    Project,
    ProjectBuild,
    ProjectChatAttachment,
    ReworkPlan,
    Task,
    TaskAttempt,
    TaskDependency,
    ValidationRun,
    WorkPackage,
    WorkspaceAgentConfig,
    WorkspaceHandoverConfig,
    WorkspaceRagDocument,
    WorkspaceSubscription,
)
from multi_agent_sdlc.domain.services import (
    project_tasks,
    request_approval,
    set_emergency_stop,
)
from multi_agent_sdlc.orchestration.sandbox import verify_build_in_sandbox
from multi_agent_sdlc.security.customer_auth import require_customer

router = APIRouter(prefix="/api/v1/customer", tags=["aetherforge"])

# Canonical mapping between the 6 SDLC departments and AetherForge bot personas.
BOT_DEFS: list[dict[str, Any]] = [
    {
        "bot_code": "reqbot",
        "name": "ReqBot",
        "department": "REQUIREMENTS",
        "stage_num": "01",
        "stage_title": "Requirement Gathering",
        "subtitle": "Requirements & Scope Specialist",
        "default_prompt": (
            "You are ReqBot, requirements specialist. Extract clear functional and "
            "non-functional requirements, user personas, acceptance criteria, and scope "
            "boundaries from the customer brief."
        ),
        "default_desc": "PRD, User Personas, Feature Scope",
    },
    {
        "bot_code": "planbot",
        "name": "PlanBot",
        "department": "PLANNING",
        "stage_num": "02",
        "stage_title": "Planning",
        "subtitle": "Sprint & Feasibility Planner",
        "default_prompt": (
            "You are PlanBot, delivery planner. Produce sprint backlog, realistic effort "
            "estimates, dependency graph, and risk mitigations aligned to requirements."
        ),
        "default_desc": "Sprint backlog, timeline, risks",
    },
    {
        "bot_code": "archbot",
        "name": "ArchBot",
        "department": "SYSTEM_DESIGN",
        "stage_num": "03",
        "stage_title": "System Design",
        "subtitle": "Architecture & Data Modeler",
        "default_prompt": (
            "You are ArchBot, systems architect. Define technology decisions, normalized "
            "database schema, API contracts, and security controls before implementation."
        ),
        "default_desc": "Architecture, DB schema, API contracts",
    },
    {
        "bot_code": "devbot",
        "name": "DevBot",
        "department": "DEVELOPMENT",
        "stage_num": "04",
        "stage_title": "Development",
        "subtitle": "Code & Frontend Specialist",
        "default_prompt": (
            "You are DevBot, lead autonomous software engineer. Produce clean, modular, "
            "accessible, secure code matching System Design contracts. Self-heal lint or "
            "validation errors before reporting back to Orchestrator."
        ),
        "default_desc": "Frontend, backend, DB, auth & integration",
    },
    {
        "bot_code": "testbot",
        "name": "TestBot",
        "department": "TESTING",
        "stage_num": "05",
        "stage_title": "Testing & QA",
        "subtitle": "QA & Security Validator",
        "default_prompt": (
            "You are TestBot, QA and security engineer. Verify functional behavior, API "
            "contracts, security controls, and regression cases inside isolated sandboxes."
        ),
        "default_desc": "Unit, API, security & regression checks",
    },
    {
        "bot_code": "deliverbot",
        "name": "DeliverBot",
        "department": "DEPLOYMENT",
        "stage_num": "06",
        "stage_title": "Final Product",
        "subtitle": "Release & Client Handover Specialist",
        "default_prompt": (
            "You are DeliverBot, release manager. Prepare CI/CD, verification checklists, "
            "rollback plans, and client handover documentation pending human release approval."
        ),
        "default_desc": "Release verification & client handover",
    },
]

BOT_BY_DEPT = {b["department"]: b for b in BOT_DEFS}
BOT_BY_CODE = {b["bot_code"]: b for b in BOT_DEFS}

PLAN_CATALOG: dict[str, dict[str, Any]] = {
    "starter": {
        "code": "starter",
        "name": "Starter Agent",
        "subtitle": "Single site builder",
        "monthly_price_usd": 49,
        "annual_price_usd": 39,
        "compute_hours_limit": 30,
        "tokens_limit": 2_000_000,
        "deliveries_limit": 5,
        "features": [
            "2 Active Agents (ReqBot, DevBot)",
            "30 Compute Hours/mo",
            "2M Tokens/mo",
            "Standard Staging Preview",
            "ZIP Source Export",
        ],
    },
    "pro": {
        "code": "pro",
        "name": "Agent Pro Swarm",
        "subtitle": "Full 6-stage SDLC swarm",
        "monthly_price_usd": 149,
        "annual_price_usd": 119,
        "compute_hours_limit": 150,
        "tokens_limit": 10_000_000,
        "deliveries_limit": 25,
        "popular": True,
        "features": [
            "All 6 SDLC Agents (Req → Deliver)",
            "150 Compute Hours/mo",
            "10M Tokens/mo",
            "25 Autonomous Deliveries/mo",
            "Isolated Docker Sandbox Verification",
            "Client Handover Portal",
        ],
    },
    "enterprise": {
        "code": "enterprise",
        "name": "Enterprise Agency",
        "subtitle": "Multi-workspace autonomous delivery",
        "monthly_price_usd": 499,
        "annual_price_usd": 399,
        "compute_hours_limit": 1000,
        "tokens_limit": 50_000_000,
        "deliveries_limit": 200,
        "features": [
            "Unlimited Logical SDLC Roles",
            "1,000 Compute Hours/mo",
            "50M+ Tokens/mo",
            "Custom Agent Prompts & RAG Docs",
            "White-Label Client Portals",
            "Human-in-the-Loop Release Governance",
        ],
    },
}

DEFAULT_HANDOVER_CHECKLIST = [
    {"id": "repo", "label": "Source code package built & verified", "done": False},
    {"id": "schema", "label": "Database & schema artifacts reviewed", "done": False},
    {"id": "security", "label": "Sandbox & security audit reviewed", "done": False},
    {"id": "branding", "label": "White-label portal branding configured", "done": False},
    {"id": "owner_signoff", "label": "Human release approval signed off", "done": False},
]

_SAFE_UPLOAD_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_CHAT_CHANNELS = {
    "multi-agent-orchestrator",
    "requirements-gathering",
    "architecture-design",
    "development-logs",
    "test-results",
}


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _owned_project(
    db: Session,
    project_id: str,
    account: CustomerAccount,
    *,
    include_removed: bool = False,
) -> Project:
    stmt = select(Project).where(
        Project.id == project_id,
        Project.customer_account_id == account.id,
    )
    if not include_removed:
        stmt = stmt.where(Project.status != "REMOVED")
    project = db.scalar(stmt)
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


def _project_runs(db: Session, project_id: str) -> list[AgentRun]:
    actor_ids = list(db.scalars(select(Actor.id).where(Actor.project_id == project_id)).all())
    if not actor_ids:
        return []
    return list(
        db.scalars(
            select(AgentRun)
            .where(AgentRun.actor_id.in_(actor_ids))
            .order_by(AgentRun.started_at.desc())
        ).all()
    )


def _scrub_path(text: str, directory: str | None) -> str:
    if not text:
        return ""
    out = text
    if directory:
        out = out.replace(directory, "<build>")
        out = out.replace(directory.replace("\\", "/"), "<build>")
    return out


def _get_or_create_subscription(db: Session, account: CustomerAccount) -> WorkspaceSubscription:
    sub = db.scalar(
        select(WorkspaceSubscription).where(WorkspaceSubscription.customer_account_id == account.id)
    )
    if sub is None:
        plan = PLAN_CATALOG["pro"]
        sub = WorkspaceSubscription(
            customer_account_id=account.id,
            plan_code=plan["code"],
            billing_cycle="monthly",
            status="LOCAL_ACTIVE",
            monthly_price_usd=plan["monthly_price_usd"],
            compute_hours_limit=plan["compute_hours_limit"],
            tokens_limit=plan["tokens_limit"],
            deliveries_limit=plan["deliveries_limit"],
        )
        db.add(sub)
        db.commit()
        db.refresh(sub)
    return sub


def _fmt_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}h {rem_m}m"


def _fmt_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _stage_percent(tasks: list[Task], dept_status: str) -> int:
    if dept_status == "APPROVED":
        return 100
    if not tasks:
        return 0
    done = sum(1 for t in tasks if t.status == "MANAGER_ACCEPTED")
    active = sum(1 for t in tasks if t.status in {"IN_PROGRESS", "UNDER_REVIEW", "SUBMITTED"})
    return min(99, int(round(((done + active * 0.5) / len(tasks)) * 100)))


# ---------------------------------------------------------------------------
# 0. Customer Profile & Account Settings
# ---------------------------------------------------------------------------
class ProfileUpdateInput(BaseModel):
    full_name: str = Field(default="", max_length=160)
    company_name: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=80)


@router.get("/profile")
def get_customer_profile(
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    projects = list(
        db.scalars(
            select(Project).where(
                Project.customer_account_id == account.id,
                Project.status != "REMOVED",
            )
        ).all()
    )
    delivered = sum(1 for p in projects if p.status == "RELEASE_READY")
    total_tokens = 0
    for p in projects:
        for r in _project_runs(db, p.id):
            total_tokens += (r.input_tokens or 0) + (r.output_tokens or 0)
    sub = _get_or_create_subscription(db, account)
    return {
        "profile": {
            "id": account.id,
            "email": account.email,
            "full_name": account.full_name or "",
            "company_name": account.company_name or "",
            "role": account.role or "Founder / Product Owner",
            "status": account.status,
            "email_verified": account.email_verified_at is not None,
            "created_at": account.created_at.isoformat() if account.created_at else None,
            "plan_code": sub.plan_code,
        },
        "stats": {
            "total_projects": len(projects),
            "delivered_projects": delivered,
            "active_projects": sum(1 for p in projects if p.status == "ACTIVE"),
            "total_tokens": total_tokens,
        },
    }


@router.put("/profile")
def update_customer_profile(
    body: ProfileUpdateInput,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    account.full_name = body.full_name.strip() or None
    account.company_name = body.company_name.strip() or None
    account.role = body.role.strip() or None
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_profile_updated",
            resource_type="customer_account",
            resource_id=account.id,
            decision="ALLOW",
            reason="Updated account profile details",
        )
    )
    db.commit()
    return {
        "status": "SAVED",
        "customer": {
            "email": account.email,
            "full_name": account.full_name,
            "company_name": account.company_name,
            "role": account.role,
            "email_verified": account.email_verified_at is not None,
        },
    }


# ---------------------------------------------------------------------------
# 1. Orchestrator Dashboard Overview
# ---------------------------------------------------------------------------
@router.get("/projects/{project_id}/overview")
def get_project_overview(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    depts = list(
        db.scalars(
            select(Department)
            .where(Department.project_id == project.id)
            .order_by(Department.sequence)
        ).all()
    )
    dept_by_code = {d.department_code: d for d in depts}
    runs = _project_runs(db, project.id)
    total_tokens = sum((r.input_tokens or 0) + (r.output_tokens or 0) for r in runs)
    total_latency_s = sum((r.latency_ms or 0) for r in runs) / 1000.0
    total_cost_usd = round(sum((r.cost_usd or 0.0) for r in runs), 4)

    artifacts = list(db.scalars(select(Artifact).where(Artifact.project_id == project.id)).all())
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    open_rework = db.scalar(
        select(ReworkPlan).where(
            ReworkPlan.project_id == project.id,
            ReworkPlan.status.notin_(["CLOSED", "REJECTED", "CANCELLED", "FAILED"]),
        )
    )
    pending_approval = db.scalar(
        select(Approval).where(
            Approval.project_id == project.id,
            Approval.status == "PENDING",
        )
    )

    stages_out: list[dict[str, Any]] = []
    total_tasks_all = 0
    done_tasks_all = 0
    active_bots = 0
    for b in BOT_DEFS:
        code = b["department"]
        dept = dept_by_code.get(code)
        tasks = project_tasks(db, project.id, code)
        total_tasks_all += len(tasks)
        done = sum(1 for t in tasks if t.status == "MANAGER_ACCEPTED")
        done_tasks_all += done
        d_status = dept.status if dept else "NOT_STARTED"
        pct = _stage_percent(tasks, d_status)
        if d_status == "ACTIVE" or any(t.status == "IN_PROGRESS" for t in tasks):
            active_bots += 1
        latest_val = (
            db.scalar(
                select(ValidationRun)
                .where(ValidationRun.department_id == dept.id)
                .order_by(ValidationRun.created_at.desc())
            )
            if dept
            else None
        )
        stages_out.append(
            {
                "bot_code": b["bot_code"],
                "bot_name": b["name"],
                "stage_num": b["stage_num"],
                "stage_title": b["stage_title"],
                "department": code,
                "status": d_status,
                "validation_status": latest_val.status if latest_val else None,
                "progress_percent": pct,
                "completed_tasks": done,
                "total_tasks": len(tasks),
                "description": b["default_desc"],
                "active_task": next(
                    (
                        t.title
                        for t in tasks
                        if t.status in {"IN_PROGRESS", "UNDER_REVIEW", "READY"}
                    ),
                    None,
                ),
            }
        )

    approved_count = sum(1 for d in depts if d.status == "APPROVED")
    overall_pct = (
        100
        if project.status == "RELEASE_READY"
        else int(
            round(
                (done_tasks_all / total_tasks_all) * 100
                if total_tasks_all
                else (approved_count / 6) * 100
            )
        )
    )

    # Test pass rate computed from real sandbox checks & latest validations.
    checks = (latest_build.sandbox_report_json or {}).get("checks", []) if latest_build else []
    scored_checks = [
        c for c in checks if isinstance(c, dict) and c.get("status") in {"PASS", "FAIL"}
    ]
    if scored_checks:
        passed_checks = sum(1 for c in scored_checks if c.get("status") == "PASS")
        test_pass_rate = int(round((passed_checks / len(scored_checks)) * 100))
    else:
        val_runs = list(
            db.scalars(
                select(ValidationRun)
                .join(Department, Department.id == ValidationRun.department_id)
                .where(Department.project_id == project.id)
            ).all()
        )
        if val_runs:
            passed_vals = sum(1 for v in val_runs if v.status == "PASS")
            test_pass_rate = int(round((passed_vals / len(val_runs)) * 100))
        else:
            test_pass_rate = None

    recent_audits = list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.project_id == project.id)
            .order_by(AuditEvent.timestamp.desc())
            .limit(12)
        ).all()
    )
    activity_stream = [
        {
            "id": e.id,
            "action": e.action,
            "resource_type": e.resource_type,
            "decision": e.decision,
            "message": _scrub_path(
                e.reason or e.action.replace("_", " "),
                latest_build.directory if latest_build else None,
            ),
            "created_at": e.timestamp.isoformat() if e.timestamp else None,
        }
        for e in recent_audits
    ]

    rag_count = len(
        list(
            db.scalars(
                select(WorkspaceRagDocument.id).where(WorkspaceRagDocument.project_id == project.id)
            ).all()
        )
    )
    auto_rework_count = len(
        list(
            db.scalars(
                select(AuditEvent.id).where(
                    AuditEvent.project_id == project.id,
                    AuditEvent.action == "autopilot_auto_rework_loop",
                )
            ).all()
        )
    )
    from multi_agent_sdlc.tools.web_search import get_search_status

    search_st = get_search_status()

    return {
        "project": {
            "id": project.id,
            "name": project.name,
            "status": project.status,
            "current_stage": project.current_stage,
            "description_excerpt": (project.description or "")[:360],
            "created_at": project.created_at.isoformat() if project.created_at else None,
            "updated_at": project.updated_at.isoformat() if project.updated_at else None,
        },
        "kpis": {
            "overall_progress": overall_pct,
            "execution_time_seconds": round(total_latency_s, 1),
            "execution_time_label": _fmt_duration(total_latency_s),
            "tokens_used": total_tokens,
            "tokens_label": _fmt_tokens(total_tokens),
            "cost_usd": total_cost_usd,
            "artifacts_count": len(artifacts)
            + (len(latest_build.manifest_json or []) if latest_build else 0),
            "test_pass_rate": test_pass_rate,
            "approved_stages": approved_count,
            "active_bots": active_bots,
            "total_bots": 6,
            "auto_rework_rounds": auto_rework_count,
            "max_auto_rework_rounds": get_settings().max_auto_rework_rounds,
            "rag_docs_count": rag_count,
            "web_search_provider": search_st["provider"],
            "web_search_enabled": search_st["enabled"],
            "llm_provider": get_settings().llm_provider,
            "llm_model": (
                f"hybrid ({get_settings().openai_model} + {get_settings().groq_model_default}"
                f" / {get_settings().groq_model_coding})"
                if get_settings().llm_provider == "hybrid"
                else get_settings().groq_model_default
                if get_settings().llm_provider == "groq"
                else get_settings().openai_model
                if get_settings().llm_provider == "openai"
                else "mock"
            ),
        },
        "stages": stages_out,
        "activity_stream": activity_stream,
        "open_rework": (
            {"id": open_rework.id, "status": open_rework.status} if open_rework else None
        ),
        "pending_approval": (
            {
                "id": pending_approval.id,
                "action_type": pending_approval.action_type,
                "status": pending_approval.status,
            }
            if pending_approval
            else None
        ),
        "latest_build": (
            {
                "build_id": latest_build.build_id,
                "status": latest_build.status,
                "file_count": len(latest_build.manifest_json or []),
                "sandbox_status": (latest_build.sandbox_report_json or {}).get("status"),
                "preview_url": f"/api/v1/customer/projects/{project.id}/preview/",
                "download_url": f"/api/v1/customer/projects/{project.id}/download",
            }
            if latest_build
            else None
        ),
    }


@router.post("/projects/{project_id}/pipeline/stop")
def post_customer_stop_pipeline(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    human_admin = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project.id, Actor.role == "human_admin", Actor.status == "ACTIVE"
        )
    )
    if not human_admin:
        raise HTTPException(409, "No human_admin actor available for this project.")
    set_emergency_stop(db, human_admin, True, f"Paused by customer {account.email}")
    db.commit()
    return {
        "status": "STOPPED",
        "message": "Emergency stop activated. Resume via Operator Console.",
    }


# ---------------------------------------------------------------------------
# 2. Artifacts & Technical Explorer
# ---------------------------------------------------------------------------
@router.get("/projects/{project_id}/artifacts")
def get_project_artifacts(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    artifacts = list(
        db.scalars(
            select(Artifact)
            .where(Artifact.project_id == project.id)
            .order_by(Artifact.created_at.asc())
        ).all()
    )
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )

    folders: dict[str, list[dict[str, Any]]] = {
        "01. Requirements": [],
        "02. Sprint Planning": [],
        "03. System Architecture": [],
        "04. Code Repository": [],
        "05. Testing & QA": [],
        "06. Client Delivery": [],
    }
    type_to_folder = {
        "requirements": "01. Requirements",
        "planning": "02. Sprint Planning",
        "system_design": "03. System Architecture",
        "design": "03. System Architecture",
        "development": "04. Code Repository",
        "code": "04. Code Repository",
        "testing": "05. Testing & QA",
        "deployment": "06. Client Delivery",
    }

    history: list[dict[str, Any]] = []
    for art in artifacts:
        versions = list(
            db.scalars(
                select(ArtifactVersion)
                .where(ArtifactVersion.artifact_id == art.id)
                .order_by(ArtifactVersion.version_number.desc())
            ).all()
        )
        latest = versions[0] if versions else None
        folder = type_to_folder.get((art.artifact_type or "").lower(), "03. System Architecture")
        latest_size = 0
        if latest and latest.storage_key:
            store_root = Path(get_settings().artifact_root).resolve()
            cand = (store_root / latest.storage_key).resolve()
            if store_root in cand.parents and cand.is_file():
                latest_size = cand.stat().st_size
        folders[folder].append(
            {
                "id": art.id,
                "kind": "artifact",
                "name": art.logical_name,
                "artifact_type": art.artifact_type,
                "version": latest.version_number if latest else 1,
                "status": latest.status if latest else "DRAFT",
                "size_bytes": latest_size,
                "sha256": (latest.content_hash or "")[:12] if latest else "",
                "created_at": latest.created_at.isoformat()
                if latest and latest.created_at
                else None,
            }
        )
        for v in versions[:3]:
            history.append(
                {
                    "id": v.id,
                    "label": f"{art.logical_name} v{v.version_number}",
                    "status": v.status,
                    "created_at": v.created_at.isoformat() if v.created_at else None,
                }
            )

    if latest_build:
        for entry in latest_build.manifest_json or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            rel = str(entry["path"])
            target_folder = (
                "05. Testing & QA" if rel.startswith("tests/") else "04. Code Repository"
            )
            folders[target_folder].append(
                {
                    "id": f"build:{rel}",
                    "kind": "build_file",
                    "name": rel,
                    "artifact_type": Path(rel).suffix.lstrip(".") or "file",
                    "version": 1,
                    "status": latest_build.status,
                    "size_bytes": int(entry.get("bytes") or 0),
                    "sha256": str(entry.get("sha256") or "")[:12],
                    "created_at": latest_build.created_at.isoformat()
                    if latest_build.created_at
                    else None,
                }
            )

    history.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    # Extract real schema/architecture entities from latest ValidationRun / design tasks
    depts = list(db.scalars(select(Department).where(Department.project_id == project.id)).all())
    design_dept = next((d for d in depts if d.department_code == "SYSTEM_DESIGN"), None)
    val_runs = (
        list(
            db.scalars(
                select(ValidationRun).where(ValidationRun.department_id.in_([d.id for d in depts]))
            ).all()
        )
        if depts
        else []
    )
    failed_findings = sum(
        1
        for vr in val_runs
        for f in (vr.findings or [])
        if isinstance(f, dict) and f.get("status") == "FAIL"
    )
    return {
        "folders": [{"name": k, "items": v} for k, v in folders.items()],
        "total_items": sum(len(v) for v in folders.values()),
        "metrics": {
            "design_status": design_dept.status if design_dept else "NOT_STARTED",
            "build_files": len(latest_build.manifest_json or []) if latest_build else 0,
            "artifact_versions": len(history),
            "deterministic_errors": failed_findings,
            "sandbox_status": (latest_build.sandbox_report_json or {}).get("status")
            if latest_build
            else None,
        },
        "history": history[:20],
    }


def _unused_val_runs_noop() -> None:
    return None


@router.get("/projects/{project_id}/artifacts/content")
def get_project_artifact_content(
    project_id: str,
    item_id: str = Query(..., min_length=1, max_length=500),
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    if item_id.startswith("build:"):
        rel = item_id[len("build:") :].lstrip("/").replace("\\", "/")
        latest_build = db.scalar(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project.id)
            .order_by(ProjectBuild.created_at.desc())
        )
        if not latest_build or not latest_build.directory:
            raise HTTPException(404, "Build not found")
        root = Path(latest_build.directory).resolve()
        candidate = (root / rel).resolve()
        if root not in candidate.parents or not candidate.is_file():
            raise HTTPException(403, "Access denied")
        text = candidate.read_text(encoding="utf-8", errors="replace")[:100_000]
        return {
            "name": rel,
            "kind": "build_file",
            "content": text,
            "language": candidate.suffix.lstrip("."),
        }

    art = db.scalar(
        select(Artifact).where(Artifact.id == item_id, Artifact.project_id == project.id)
    )
    if not art:
        raise HTTPException(404, "Artifact not found")
    latest = db.scalar(
        select(ArtifactVersion)
        .where(ArtifactVersion.artifact_id == art.id)
        .order_by(ArtifactVersion.version_number.desc())
    )
    if not latest:
        return {"name": art.logical_name, "kind": "artifact", "content": "", "language": "markdown"}
    store_root = Path(get_settings().artifact_root).resolve()
    content = ""
    if latest.storage_key:
        candidate = (store_root / latest.storage_key).resolve()
        if store_root in candidate.parents and candidate.is_file():
            content = candidate.read_text(encoding="utf-8", errors="replace")[:100_000]
    return {
        "name": art.logical_name,
        "kind": "artifact",
        "version": latest.version_number,
        "status": latest.status,
        "content": content,
        "language": "json" if content.lstrip().startswith(("{", "[")) else "markdown",
    }


# ---------------------------------------------------------------------------
# 3. Previous Projects & Delivery Archive
# ---------------------------------------------------------------------------
@router.get("/archive")
def get_customer_archive(
    filter_status: str = Query(default="all"),
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    projects = list(
        db.scalars(
            select(Project)
            .where(
                Project.customer_account_id == account.id,
                Project.status != "REMOVED",
            )
            .order_by(Project.updated_at.desc())
        ).all()
    )
    cards: list[dict[str, Any]] = []
    delivered_count = 0
    total_runtime_s = 0.0
    delivery_durations_s: list[float] = []

    for p in projects:
        depts = list(db.scalars(select(Department).where(Department.project_id == p.id)).all())
        approved = sum(1 for d in depts if d.status == "APPROVED")
        latest_build = db.scalar(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == p.id)
            .order_by(ProjectBuild.created_at.desc())
        )
        handover = db.scalar(
            select(WorkspaceHandoverConfig).where(WorkspaceHandoverConfig.project_id == p.id)
        )
        runs = _project_runs(db, p.id)
        p_runtime_s = sum((r.latency_ms or 0) for r in runs) / 1000.0
        total_runtime_s += p_runtime_s
        is_delivered = p.status == "RELEASE_READY" or (
            handover is not None and handover.handover_status == "TRANSFERRED"
        )
        if is_delivered:
            delivered_count += 1
            if p.created_at and p.updated_at:
                delivery_durations_s.append(
                    max(0.0, (_utc(p.updated_at) - _utc(p.created_at)).total_seconds())  # type: ignore[operator]
                )
        bucket = (
            "archived"
            if p.status == "ARCHIVED"
            else ("delivered" if is_delivered else "in_development")
        )
        cards.append(
            {
                "id": p.id,
                "name": p.name,
                "status": p.status,
                "bucket": bucket,
                "current_stage": p.current_stage,
                "approved_stages": approved,
                "progress_percent": 100 if is_delivered else int(round((approved / 6) * 100)),
                "client_email": account.email,
                "custom_domain": handover.custom_domain if handover else "",
                "handover_status": handover.handover_status
                if handover
                else ("READY" if is_delivered else "PENDING"),
                "build_id": latest_build.build_id[:8] if latest_build else None,
                "build_status": latest_build.status if latest_build else None,
                "preview_url": f"/api/v1/customer/projects/{p.id}/preview/"
                if latest_build
                else None,
                "download_url": f"/api/v1/customer/projects/{p.id}/download"
                if latest_build
                else None,
                "created_at": p.created_at.isoformat() if p.created_at else None,
                "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            }
        )

    filt = filter_status.lower().strip()
    if filt in {"delivered", "in_development", "archived"}:
        visible = [c for c in cards if c["bucket"] == filt]
    else:
        visible = cards

    avg_delivery_s = (
        sum(delivery_durations_s) / len(delivery_durations_s) if delivery_durations_s else None
    )
    return {
        "kpis": {
            "total_projects": len(projects),
            "delivered": delivered_count,
            "agent_hours": round(total_runtime_s / 3600.0, 2),
            "agent_runtime_label": _fmt_duration(total_runtime_s),
            "avg_delivery_label": _fmt_duration(avg_delivery_s)
            if avg_delivery_s is not None
            else "—",
        },
        "projects": visible,
    }


# ---------------------------------------------------------------------------
# 4. Subscriptions & Billing (Real DB Usage + Honest Local Mode)
# ---------------------------------------------------------------------------
class PlanChangeInput(BaseModel):
    plan_code: str = Field(pattern="^(starter|pro|enterprise)$")
    billing_cycle: str = Field(default="monthly", pattern="^(monthly|annual)$")


@router.get("/billing")
def get_customer_billing(
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    sub = _get_or_create_subscription(db, account)
    projects = list(
        db.scalars(
            select(Project).where(
                Project.customer_account_id == account.id,
                Project.status != "REMOVED",
            )
        ).all()
    )
    all_tokens = 0
    total_runtime_s = 0.0
    total_cost_usd = 0.0
    for p in projects:
        for r in _project_runs(db, p.id):
            all_tokens += (r.input_tokens or 0) + (r.output_tokens or 0)
            total_runtime_s += (r.latency_ms or 0) / 1000.0
            total_cost_usd += r.cost_usd or 0.0
    delivered = sum(1 for p in projects if p.status == "RELEASE_READY")
    plan = PLAN_CATALOG.get(sub.plan_code, PLAN_CATALOG["pro"])
    price_now = (
        plan["annual_price_usd"] if sub.billing_cycle == "annual" else plan["monthly_price_usd"]
    )
    return {
        "subscription": {
            "plan_code": sub.plan_code,
            "plan_name": plan["name"],
            "billing_cycle": sub.billing_cycle,
            "status": sub.status,
            "price_usd": price_now,
            "stripe_configured": False,
        },
        "usage": {
            "compute_hours_used": round(total_runtime_s / 3600.0, 2),
            "compute_hours_limit": sub.compute_hours_limit,
            "deliveries_used": delivered,
            "deliveries_total_projects": len(projects),
            "deliveries_limit": sub.deliveries_limit,
            "tokens_used": all_tokens,
            "tokens_limit": sub.tokens_limit,
            "estimated_llm_cost_usd": round(total_cost_usd, 4),
        },
        "plans": list(PLAN_CATALOG.values()),
        "invoices": [
            {
                "id": f"LOCAL-{sub.id[:8].upper()}",
                "date": sub.updated_at.strftime("%b %d, %Y") if sub.updated_at else "Today",
                "plan": f"{plan['name']} ({sub.billing_cycle.title()} · Local Mode)",
                "amount": f"${price_now}.00",
                "status": "Local Mode (No Charge)",
            }
        ],
    }


@router.post("/billing/plan")
def update_customer_plan(
    body: PlanChangeInput,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    sub = _get_or_create_subscription(db, account)
    plan = PLAN_CATALOG[body.plan_code]
    sub.plan_code = body.plan_code
    sub.billing_cycle = body.billing_cycle
    sub.monthly_price_usd = plan["monthly_price_usd"]
    sub.compute_hours_limit = plan["compute_hours_limit"]
    sub.tokens_limit = plan["tokens_limit"]
    sub.deliveries_limit = plan["deliveries_limit"]
    sub.status = "LOCAL_ACTIVE"
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_plan_changed",
            resource_type="workspace_subscription",
            resource_id=sub.id,
            decision="ALLOW",
            reason=f"Switched local plan to {plan['name']} ({body.billing_cycle})",
        )
    )
    db.commit()
    return {"status": "UPDATED", "plan_code": sub.plan_code, "billing_cycle": sub.billing_cycle}


# ---------------------------------------------------------------------------
# 5. Swarm Configuration, Prompt Lab & RAG Knowledge Base
# ---------------------------------------------------------------------------
class BotConfigUpdate(BaseModel):
    model_name: str = Field(default="default", max_length=128)
    temperature: float = Field(default=0.2, ge=0.0, le=1.5)
    autonomy_level: int = Field(default=85, ge=0, le=100)
    system_prompt: str = Field(default="", max_length=12000)
    permissions: dict[str, bool] = Field(default_factory=dict)
    hitl_gate_enabled: bool = False


class SwarmConfigPayload(BaseModel):
    bots: dict[str, BotConfigUpdate]


@router.get("/projects/{project_id}/swarm-config")
def get_project_swarm_config(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    existing = {
        c.bot_code: c
        for c in db.scalars(
            select(WorkspaceAgentConfig).where(WorkspaceAgentConfig.project_id == project.id)
        ).all()
    }
    rag_docs = list(
        db.scalars(
            select(WorkspaceRagDocument)
            .where(WorkspaceRagDocument.project_id == project.id)
            .order_by(WorkspaceRagDocument.created_at.desc())
        ).all()
    )
    settings = get_settings()
    from multi_agent_sdlc.agents.provider import describe_agent_routing

    routing = describe_agent_routing(settings)
    if settings.llm_provider == "hybrid":
        active_model = f"hybrid ({settings.openai_model} + {settings.groq_model_default})"
        bot_default_models = {
            "reqbot": settings.groq_model_default,
            "planbot": settings.groq_model_default,
            "archbot": f"{settings.openai_model} + {settings.groq_model_default}",
            "devbot": settings.groq_model_coding,
            "testbot": settings.groq_model_default,
            "deliverbot": settings.groq_model_default,
        }
    elif settings.llm_provider == "groq":
        active_model = settings.groq_model_default
        bot_default_models = {
            "devbot": settings.groq_model_coding,
        }
    elif settings.llm_provider == "openai":
        active_model = settings.openai_model
        bot_default_models = {}
    else:
        active_model = "mock-deterministic"
        bot_default_models = {}
    bots_out = []
    for b in BOT_DEFS:
        cfg = existing.get(b["bot_code"])
        bots_out.append(
            {
                "bot_code": b["bot_code"],
                "name": b["name"],
                "stage_num": b["stage_num"],
                "stage_title": b["stage_title"],
                "subtitle": b["subtitle"],
                "model_name": (
                    cfg.model_name if cfg else bot_default_models.get(b["bot_code"], active_model)
                ),
                "temperature": cfg.temperature if cfg else 0.2,
                "autonomy_level": cfg.autonomy_level
                if cfg
                else (75 if b["bot_code"] in {"archbot", "deliverbot"} else 90),
                "system_prompt": (
                    cfg.system_prompt if cfg and cfg.system_prompt else b["default_prompt"]
                ),
                "permissions": (
                    cfg.permissions_json
                    if cfg and cfg.permissions_json
                    else {
                        "allow_file_mod": b["bot_code"] == "devbot",
                        "allow_db_migration": b["bot_code"] in {"archbot", "devbot"},
                        "allow_api_integration": b["bot_code"] in {"archbot", "devbot"},
                        "allow_debugging": b["bot_code"] in {"devbot", "testbot"},
                    }
                ),
                "hitl_gate_enabled": (
                    cfg.hitl_gate_enabled
                    if cfg is not None
                    else b["bot_code"] in {"archbot", "deliverbot"}
                ),
            }
        )
    return {
        "active_model": active_model,
        "provider": settings.llm_provider,
        "routing": routing,
        "bots": bots_out,
        "rag_documents": [
            {
                "id": d.id,
                "filename": d.filename,
                "content_type": d.content_type,
                "size_bytes": d.size_bytes,
                "word_count": d.word_count,
                "status": d.status,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in rag_docs
        ],
    }


@router.put("/projects/{project_id}/swarm-config")
def update_project_swarm_config(
    project_id: str,
    body: SwarmConfigPayload,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    updated = 0
    for code, cfg_in in body.bots.items():
        if code not in BOT_BY_CODE:
            continue
        row = db.scalar(
            select(WorkspaceAgentConfig).where(
                WorkspaceAgentConfig.project_id == project.id,
                WorkspaceAgentConfig.bot_code == code,
            )
        )
        # DeliverBot (PRODUCTION_DEPLOYMENT) strictly enforces HITL per AGENTS.md.
        hitl = True if code == "deliverbot" else bool(cfg_in.hitl_gate_enabled)
        if row is None:
            row = WorkspaceAgentConfig(
                project_id=project.id,
                bot_code=code,
                model_name=cfg_in.model_name,
                temperature=cfg_in.temperature,
                autonomy_level=cfg_in.autonomy_level,
                system_prompt=cfg_in.system_prompt,
                permissions_json=cfg_in.permissions,
                hitl_gate_enabled=hitl,
            )
            db.add(row)
        else:
            row.model_name = cfg_in.model_name
            row.temperature = cfg_in.temperature
            row.autonomy_level = cfg_in.autonomy_level
            row.system_prompt = cfg_in.system_prompt
            row.permissions_json = cfg_in.permissions
            row.hitl_gate_enabled = hitl
        updated += 1
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_swarm_config_updated",
            resource_type="project",
            resource_id=project.id,
            project_id=project.id,
            decision="ALLOW",
            reason=f"Updated {updated} bot configuration(s)",
        )
    )
    db.commit()
    return {"status": "SAVED", "updated_count": updated}


@router.post("/projects/{project_id}/rag")
async def upload_project_rag_document(
    project_id: str,
    request: Request,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    raw = await request.body()
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            400, f"Upload must be between 1 byte and {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    filename_hdr = request.headers.get("X-Filename", "document.txt")
    safe_name = _SAFE_UPLOAD_RE.sub("_", Path(filename_hdr).name)[:180] or "document.txt"
    ctype = (request.headers.get("Content-Type") or "text/plain").split(";")[0].strip().lower()

    extracted = ""
    status = "Indexed"
    if ctype == "application/pdf" or safe_name.lower().endswith(".pdf"):
        try:
            pdf_res = extract_pdf_text_and_ocr(raw, filename=safe_name)
            extracted = pdf_res.text or ""
        except PdfExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        extracted = raw.decode("utf-8", errors="replace")

    doc = WorkspaceRagDocument(
        project_id=project.id,
        filename=safe_name,
        content_type=ctype,
        size_bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        status=status,
        word_count=len(extracted.split()),
        text_excerpt=extracted[:8000],
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_rag_ingested",
            resource_type="workspace_rag_document",
            resource_id=doc.id,
            project_id=project.id,
            decision="ALLOW",
            reason=f"Ingested {safe_name} ({doc.word_count} words)",
        )
    )
    db.commit()
    return {
        "id": doc.id,
        "filename": doc.filename,
        "size_bytes": doc.size_bytes,
        "word_count": doc.word_count,
        "status": doc.status,
    }


# ---------------------------------------------------------------------------
# 6. Observability & Autonomous Telemetry
# ---------------------------------------------------------------------------
@router.get("/projects/{project_id}/observability")
def get_project_observability(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    runs = _project_runs(db, project.id)
    depts = list(
        db.scalars(
            select(Department)
            .where(Department.project_id == project.id)
            .order_by(Department.sequence)
        ).all()
    )
    tasks = list(
        db.scalars(
            select(Task)
            .join(WorkPackage, WorkPackage.id == Task.work_package_id)
            .join(Department, Department.id == WorkPackage.department_id)
            .where(Department.project_id == project.id)
        ).all()
    )
    attempts = (
        list(
            db.scalars(
                select(TaskAttempt).where(TaskAttempt.task_id.in_([t.id for t in tasks]))
            ).all()
        )
        if tasks
        else []
    )
    deps = (
        list(
            db.scalars(
                select(TaskDependency).where(TaskDependency.task_id.in_([t.id for t in tasks]))
            ).all()
        )
        if tasks
        else []
    )
    total_tokens = sum((r.input_tokens or 0) + (r.output_tokens or 0) for r in runs)
    total_cost = round(sum((r.cost_usd or 0.0) for r in runs), 4)
    total_latency_s = sum((r.latency_ms or 0) for r in runs) / 1000.0
    succeeded = sum(1 for r in runs if r.status in {"COMPLETED", "SUCCEEDED", "PASS", "OK"})
    autonomy_rate = round((succeeded / len(runs)) * 100, 1) if runs else 0.0
    rework_plans = list(
        db.scalars(select(ReworkPlan).where(ReworkPlan.project_id == project.id)).all()
    )
    closed_reworks = sum(1 for rp in rework_plans if rp.status == "CLOSED")

    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    checks = (latest_build.sandbox_report_json or {}).get("checks", []) if latest_build else []
    val_runs = (
        list(
            db.scalars(
                select(ValidationRun).where(ValidationRun.department_id.in_([d.id for d in depts]))
            ).all()
        )
        if depts
        else []
    )
    det_fails = sum(
        1
        for vr in val_runs
        for f in (vr.findings or [])
        if isinstance(f, dict) and f.get("method") == "deterministic" and f.get("status") == "FAIL"
    )
    sem_reviews = sum(
        1
        for vr in val_runs
        for f in (vr.findings or [])
        if isinstance(f, dict) and f.get("status") == "NEEDS_HUMAN_REVIEW"
    )
    quality_score = max(
        0,
        min(
            100,
            100
            - det_fails * 15
            - sem_reviews * 4
            - (10 if latest_build and latest_build.status == "SANDBOX_FAILED" else 0),
        ),
    )

    stage_timeline = []
    for d in depts:
        b = BOT_BY_DEPT.get(
            d.department_code, {"name": d.department_code, "stage_num": str(d.sequence)}
        )
        st_tasks = [t.id for t in project_tasks(db, project.id, d.department_code)]
        st_runs = [r for r in runs if r.task_id in st_tasks]
        st_sec = round(sum((r.latency_ms or 0) for r in st_runs) / 1000.0, 1)
        stage_timeline.append(
            {
                "stage_num": b["stage_num"],
                "bot_name": b["name"],
                "department": d.department_code,
                "status": d.status,
                "duration_seconds": st_sec,
                "duration_label": _fmt_duration(st_sec),
                "runs_count": len(st_runs),
            }
        )

    traces = [
        {
            "id": a.id,
            "time": a.started_at.isoformat() if a.started_at else None,
            "status": a.status,
            "attempt": a.attempt_number,
            "message": f"Task attempt #{a.attempt_number} ({a.status})",
        }
        for a in sorted(
            attempts, key=lambda x: x.started_at or datetime.min.replace(tzinfo=UTC), reverse=True
        )[:18]
    ]

    return {
        "kpis": {
            "autonomy_rate": autonomy_rate,
            "total_runs": len(runs),
            "total_cost_usd": total_cost,
            "total_tokens": total_tokens,
            "tokens_label": _fmt_tokens(total_tokens),
            "avg_cost_per_1k": round((total_cost / (total_tokens / 1000.0)), 4)
            if total_tokens
            else 0.0,
            "rework_closed": closed_reworks,
            "rework_total": len(rework_plans),
            "mttd_label": _fmt_duration(total_latency_s),
            "dependencies_count": len(deps),
        },
        "stage_timeline": stage_timeline,
        "traces": traces,
        "scorecard": {
            "quality_score": quality_score,
            "grade": "A+"
            if quality_score >= 95
            else ("A" if quality_score >= 88 else ("B" if quality_score >= 75 else "C")),
            "deterministic_fails": det_fails,
            "semantic_reviews": sem_reviews,
            "sandbox_checks": [
                {"name": c.get("name"), "status": c.get("status")}
                for c in checks
                if isinstance(c, dict)
            ],
        },
    }


# ---------------------------------------------------------------------------
# 7. Sandbox IDE (Read-Only Code Viewer + Isolated Docker TestBot)
# ---------------------------------------------------------------------------
@router.get("/projects/{project_id}/ide/files")
def get_ide_files(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    if not latest_build:
        return {
            "build_id": None,
            "status": "NO_BUILD",
            "files": [],
            "checks": [],
            "preview_url": None,
        }
    checks = [
        {
            "name": str(c.get("name", "")),
            "status": str(c.get("status", "")),
            "duration_ms": c.get("duration_ms"),
            "stdout": _scrub_path(str(c.get("stdout", ""))[:3000], latest_build.directory),
            "stderr": _scrub_path(str(c.get("stderr", ""))[:1500], latest_build.directory),
            "detail": _scrub_path(str(c.get("detail", "")), latest_build.directory),
        }
        for c in (latest_build.sandbox_report_json or {}).get("checks", [])
        if isinstance(c, dict)
    ]
    return {
        "build_id": latest_build.build_id,
        "status": latest_build.status,
        "files": [
            {"path": str(f.get("path", "")), "bytes": int(f.get("bytes") or 0)}
            for f in (latest_build.manifest_json or [])
            if isinstance(f, dict) and f.get("path")
        ],
        "checks": checks,
        "preview_url": f"/api/v1/customer/projects/{project.id}/preview/",
        "download_url": f"/api/v1/customer/projects/{project.id}/download",
    }


@router.get("/projects/{project_id}/ide/file")
def get_ide_file(
    project_id: str,
    path: str = Query(..., min_length=1, max_length=300),
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    if not latest_build or not latest_build.directory:
        raise HTTPException(404, "No build available")
    root = Path(latest_build.directory).resolve()
    rel = path.lstrip("/").replace("\\", "/")
    candidate = (root / rel).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise HTTPException(403, "Access denied")
    return {
        "path": rel,
        "language": candidate.suffix.lstrip("."),
        "content": candidate.read_text(encoding="utf-8", errors="replace")[:120_000],
    }


@router.post("/projects/{project_id}/ide/test")
def run_ide_testbot_sandbox(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Execute generated tests strictly inside the isolated Docker sandbox."""
    project = _owned_project(db, project_id, account)
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    if not latest_build or not latest_build.directory:
        raise HTTPException(404, "No build available to test.")
    report = verify_build_in_sandbox(Path(latest_build.directory), timeout_seconds=45)
    latest_build.sandbox_report_json = report
    if report.get("status") == "PASS":
        latest_build.status = "VERIFIED"
    elif report.get("status") == "FAIL":
        latest_build.status = "SANDBOX_FAILED"
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_testbot_sandbox_run",
            resource_type="project_build",
            resource_id=latest_build.id,
            project_id=project.id,
            decision="ALLOW",
            reason=f"Sandbox run status={report.get('status')} mode={report.get('execution_mode')}",
        )
    )
    db.commit()
    return {
        "build_id": latest_build.build_id,
        "status": latest_build.status,
        "execution_mode": report.get("execution_mode"),
        "checks": [
            {
                "name": str(c.get("name", "")),
                "status": str(c.get("status", "")),
                "duration_ms": c.get("duration_ms"),
                "stdout": _scrub_path(str(c.get("stdout", ""))[:3000], latest_build.directory),
                "stderr": _scrub_path(str(c.get("stderr", ""))[:1500], latest_build.directory),
                "detail": _scrub_path(str(c.get("detail", "")), latest_build.directory),
            }
            for c in report.get("checks", [])
            if isinstance(c, dict)
        ],
    }


# ---------------------------------------------------------------------------
# 8. White-Label Client Handover Portal
# ---------------------------------------------------------------------------
class HandoverUpdate(BaseModel):
    portal_title: str = Field(default="", max_length=200)
    custom_domain: str = Field(default="", max_length=200)
    primary_color: str = Field(default="#22d3ee", max_length=32)
    accent_color: str = Field(default="#8b5cf6", max_length=32)
    typography: str = Field(default="Inter Tight", max_length=80)
    logo_label: str = Field(default="", max_length=120)
    allow_cms_edit: bool = True
    allow_view_artifacts: bool = True
    allow_feedback: bool = True
    allow_billing_transfer: bool = False
    checklist: list[dict[str, Any]] | None = None


class HandoverInviteInput(BaseModel):
    email: str = Field(min_length=5, max_length=320)


@router.get("/projects/{project_id}/handover")
def get_project_handover(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    cfg = db.scalar(
        select(WorkspaceHandoverConfig).where(WorkspaceHandoverConfig.project_id == project.id)
    )
    if cfg is None:
        latest_build = db.scalar(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project.id)
            .order_by(ProjectBuild.created_at.desc())
        )
        checklist = [dict(x) for x in DEFAULT_HANDOVER_CHECKLIST]
        if latest_build and latest_build.status == "VERIFIED":
            checklist[0]["done"] = True
            checklist[2]["done"] = True
        if project.status == "RELEASE_READY":
            checklist[4]["done"] = True
        cfg = WorkspaceHandoverConfig(
            project_id=project.id,
            portal_title=f"{project.name} · Client Workspace",
            portal_url=f"/api/v1/customer/projects/{project.id}/preview/",
            logo_label=project.name,
            checklist_json=checklist,
            invited_emails_json=[account.email],
            handover_status="READY" if project.status == "RELEASE_READY" else "DRAFT",
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return {
        "portal_title": cfg.portal_title,
        "portal_url": cfg.portal_url,
        "custom_domain": cfg.custom_domain,
        "primary_color": cfg.primary_color,
        "accent_color": cfg.accent_color,
        "typography": cfg.typography,
        "logo_label": cfg.logo_label,
        "allow_cms_edit": cfg.allow_cms_edit,
        "allow_view_artifacts": cfg.allow_view_artifacts,
        "allow_feedback": cfg.allow_feedback,
        "allow_billing_transfer": cfg.allow_billing_transfer,
        "checklist": cfg.checklist_json or DEFAULT_HANDOVER_CHECKLIST,
        "invited_emails": cfg.invited_emails_json or [],
        "handover_status": cfg.handover_status,
        "project_status": project.status,
    }


@router.put("/projects/{project_id}/handover")
def update_project_handover(
    project_id: str,
    body: HandoverUpdate,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    cfg = db.scalar(
        select(WorkspaceHandoverConfig).where(WorkspaceHandoverConfig.project_id == project.id)
    )
    if cfg is None:
        cfg = WorkspaceHandoverConfig(project_id=project.id)
        db.add(cfg)
    cfg.portal_title = body.portal_title
    cfg.custom_domain = body.custom_domain
    cfg.primary_color = body.primary_color
    cfg.accent_color = body.accent_color
    cfg.typography = body.typography
    cfg.logo_label = body.logo_label
    cfg.allow_cms_edit = body.allow_cms_edit
    cfg.allow_view_artifacts = body.allow_view_artifacts
    cfg.allow_feedback = body.allow_feedback
    cfg.allow_billing_transfer = body.allow_billing_transfer
    if body.checklist is not None:
        cfg.checklist_json = body.checklist
    db.commit()
    return {"status": "SAVED", "handover_status": cfg.handover_status}


@router.post("/projects/{project_id}/handover/invite")
def invite_handover_collaborator(
    project_id: str,
    body: HandoverInviteInput,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(400, "Enter a valid email address.")
    cfg = db.scalar(
        select(WorkspaceHandoverConfig).where(WorkspaceHandoverConfig.project_id == project.id)
    )
    if cfg is None:
        cfg = WorkspaceHandoverConfig(
            project_id=project.id,
            portal_title=f"{project.name} · Client Workspace",
            checklist_json=DEFAULT_HANDOVER_CHECKLIST,
            invited_emails_json=[account.email],
        )
        db.add(cfg)
    emails = list(cfg.invited_emails_json or [])
    if email not in emails:
        emails.append(email)
    cfg.invited_emails_json = emails
    db.commit()
    return {"status": "INVITED", "invited_emails": emails}


@router.post("/projects/{project_id}/handover/transfer")
def request_handover_transfer(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Queue a PRODUCTION_DEPLOYMENT human-approval gate — never skips human sign-off."""
    project = _owned_project(db, project_id, account)
    main_mgr = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project.id, Actor.role == "main_manager", Actor.status == "ACTIVE"
        )
    )
    human_admin = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project.id, Actor.role == "human_admin", Actor.status == "ACTIVE"
        )
    )
    if not main_mgr or not human_admin:
        raise HTTPException(409, "Governance actors unavailable.")
    existing = db.scalar(
        select(Approval).where(
            Approval.project_id == project.id,
            Approval.action_type == "PRODUCTION_DEPLOYMENT",
            Approval.status == "PENDING",
        )
    )
    if existing:
        return {
            "status": "AWAITING_HUMAN_APPROVAL",
            "approval_id": existing.id,
            "message": "Transfer request is already awaiting human administrator approval.",
        }
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    approval = request_approval(
        db,
        project.id,
        main_mgr,
        "PRODUCTION_DEPLOYMENT",
        project.id,
        latest_build.build_id if latest_build else "pending",
        human_admin,
        {"reason": f"Client handover transfer requested by {account.email}."},
    )
    cfg = db.scalar(
        select(WorkspaceHandoverConfig).where(WorkspaceHandoverConfig.project_id == project.id)
    )
    if cfg:
        cfg.handover_status = "PENDING_APPROVAL"
    db.commit()
    return {
        "status": "AWAITING_HUMAN_APPROVAL",
        "approval_id": approval.id,
        "message": "Handover transfer queued for explicit human administrator approval.",
    }


# ---------------------------------------------------------------------------
# 9. Real Chat File/Image Upload (no host paths leaked)
# ---------------------------------------------------------------------------
@router.post("/projects/{project_id}/chat/upload")
async def upload_chat_attachment(
    project_id: str,
    request: Request,
    channel: str = Query(default="multi-agent-orchestrator"),
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    project = _owned_project(db, project_id, account)
    safe_channel = channel if channel in _ALLOWED_CHAT_CHANNELS else "multi-agent-orchestrator"
    raw = await request.body()
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            400, f"File must be between 1 byte and {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    filename_hdr = request.headers.get("X-Filename", "attachment.bin")
    safe_name = _SAFE_UPLOAD_RE.sub("_", Path(filename_hdr).name)[:180] or "attachment.bin"
    ctype = (
        (request.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip()
    )

    store_root = Path(get_settings().artifact_root).resolve()
    upload_dir = (store_root / "chat_uploads" / project.id).resolve()
    if store_root not in upload_dir.parents:
        raise HTTPException(403, "Invalid storage location.")
    upload_dir.mkdir(parents=True, exist_ok=True)
    storage_name = f"{uuid4().hex}_{safe_name}"
    dest = (upload_dir / storage_name).resolve()
    dest.write_bytes(raw)

    rec = ProjectChatAttachment(
        project_id=project.id,
        customer_account_id=account.id,
        channel=safe_channel,
        filename=safe_name,
        storage_key=f"chat_uploads/{project.id}/{storage_name}",
        content_type=ctype,
        size_bytes=len(raw),
    )
    db.add(rec)
    db.commit()
    return {
        "id": rec.id,
        "filename": rec.filename,
        "content_type": rec.content_type,
        "size_bytes": rec.size_bytes,
        "channel": rec.channel,
    }


# ---------------------------------------------------------------------------
# 10. Optional Safe Web Search Tool Gateway
# ---------------------------------------------------------------------------
class WebSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    max_results: int = Field(default=5, ge=1, le=10)


class StageReworkRequest(BaseModel):
    instructions: str = Field(min_length=5, max_length=4000)


@router.post("/projects/{project_id}/stages/{stage_code}/rework")
def request_stage_rework_loop(
    project_id: str,
    stage_code: str,
    body: StageReworkRequest,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Send any completed or active SDLC stage back through a Judge-governed rework loop."""
    from multi_agent_sdlc.domain.services import (
        authorize_rework_plan,
        create_rework_plan,
        review_judge_report,
    )

    project = _owned_project(db, project_id, account)
    code = stage_code.strip().upper()
    if code not in BOT_BY_DEPT:
        raise HTTPException(400, f"Invalid stage code: {stage_code}")
    tasks = project_tasks(db, project.id, code)
    if not tasks:
        raise HTTPException(409, f"Stage {code} has no tasks to rework yet.")
    actors = list(
        db.scalars(
            select(Actor).where(Actor.project_id == project.id, Actor.status == "ACTIVE")
        ).all()
    )
    by_role = {a.role: a.id for a in actors}
    judge_id = by_role.get("judge_agent")
    human_admin = by_role.get("human_admin")
    main_mgr = by_role.get("main_manager")
    if not judge_id or not human_admin or not main_mgr:
        raise HTTPException(409, "Project governance actors unavailable.")

    note = body.instructions.strip()
    evidence = [{"kind": "customer_stage_rework", "stage": code, "description": note[:1500]}]
    plan = create_rework_plan(db, project.id, judge_id, [t.id for t in tasks], {}, evidence)
    review_judge_report(db, plan.id, human_admin, "APPROVE", note[:500])
    authorize_rework_plan(db, plan.id, main_mgr)
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_stage_rework_loop",
            resource_type=code,
            resource_id=plan.id,
            project_id=project.id,
            decision="ALLOW",
            reason=note[:500],
        )
    )
    db.commit()
    return {
        "status": "REWORK_AUTHORIZED",
        "stage": code,
        "rework_plan_id": plan.id,
        "task_count": len(tasks),
        "message": f"Stage {code} sent back for rework ({len(tasks)} task(s) re-queued).",
    }


@router.delete("/projects/{project_id}")
def remove_customer_project(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Safely remove a project from the customer workspace while preserving immutable audits."""
    project = _owned_project(db, project_id, account, include_removed=True)
    project.status = "REMOVED"
    for rp in db.scalars(
        select(ReworkPlan).where(
            ReworkPlan.project_id == project.id,
            ReworkPlan.status.notin_(["CLOSED", "REJECTED", "CANCELLED", "FAILED"]),
        )
    ).all():
        rp.status = "CANCELLED"
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_project_removed",
            resource_type="project",
            resource_id=project.id,
            project_id=project.id,
            decision="ALLOW",
            reason=f"Removed project '{project.name}' from AetherForge workspace",
        )
    )
    db.commit()
    return {
        "status": "REMOVED",
        "project_id": project.id,
        "message": f"Project '{project.name}' removed from your workspace.",
    }


@router.get("/search/status")
def customer_web_search_status(account: CustomerAccount = Depends(require_customer)):
    from multi_agent_sdlc.tools.web_search import get_search_status

    _ = account
    return get_search_status()


@router.get("/routing")
def customer_agent_routing(account: CustomerAccount = Depends(require_customer)):
    """Return the active agent -> provider -> model routing matrix (no secrets exposed)."""
    from multi_agent_sdlc.agents.provider import describe_agent_routing

    _ = account
    return describe_agent_routing()


@router.post("/search")
def customer_web_search(
    body: WebSearchRequest,
    account: CustomerAccount = Depends(require_customer),
):
    from multi_agent_sdlc.tools.web_search import WebSearchError, perform_web_search

    _ = account
    try:
        return perform_web_search(body.query, max_results=body.max_results)
    except WebSearchError as exc:
        raise HTTPException(400, str(exc)) from exc
