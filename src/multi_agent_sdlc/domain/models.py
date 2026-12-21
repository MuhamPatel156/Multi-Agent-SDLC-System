from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from multi_agent_sdlc.database.base import Base


def uid() -> str:
    return str(uuid4())


def now() -> datetime:
    return datetime.now(UTC)


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class CustomerAccount(Timestamped, Base):
    __tablename__ = "customer_accounts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    full_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    company_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    role: Mapped[str | None] = mapped_column(String(80), nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CustomerToken(Base):
    __tablename__ = "customer_tokens"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    customer_account_id: Mapped[str] = mapped_column(
        ForeignKey("customer_accounts.id", ondelete="CASCADE"), index=True
    )
    token_type: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    bucket_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hit_count: Mapped[int] = mapped_column(Integer, default=1)


class CustomerSession(Base):
    __tablename__ = "customer_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    customer_account_id: Mapped[str] = mapped_column(
        ForeignKey("customer_accounts.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Project(Timestamped, Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    customer_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("customer_accounts.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), default="DRAFT")
    current_stage: Mapped[str] = mapped_column(String(32), default="REQUIREMENTS")


class Department(Timestamped, Base):
    __tablename__ = "project_departments"
    __table_args__ = (UniqueConstraint("project_id", "department_code"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    department_code: Mapped[str] = mapped_column(String(32))
    sequence: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="NOT_STARTED")
    manager_actor_id: Mapped[str | None] = mapped_column(
        ForeignKey("actors.id", name="fk_project_departments_manager_actor_id", use_alter=True),
        nullable=True,
    )


class Actor(Timestamped, Base):
    __tablename__ = "actors"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    actor_type: Mapped[str] = mapped_column(String(16), default="agent")
    role: Mapped[str] = mapped_column(String(64))
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    department_id: Mapped[str | None] = mapped_column(
        ForeignKey("project_departments.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    actor_id: Mapped[str] = mapped_column(ForeignKey("actors.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("tasks.id"), nullable=True, index=True)
    graph_type: Mapped[str] = mapped_column(String(48))
    thread_id: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="RUNNING")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)


class WorkPackage(Timestamped, Base):
    __tablename__ = "work_packages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    department_id: Mapped[str] = mapped_column(ForeignKey("project_departments.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="OPEN")


class Task(Timestamped, Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint("priority between 1 and 5"),
        CheckConstraint("attempt_count >= 0"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    work_package_id: Mapped[str] = mapped_column(ForeignKey("work_packages.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    objective: Mapped[str] = mapped_column(Text, default="")
    scope: Mapped[str] = mapped_column(Text, default="")
    acceptance_criteria: Mapped[list] = mapped_column(JSON, default=list)
    execution_budget: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="READY")
    priority: Mapped[int] = mapped_column(Integer, default=3)
    version: Mapped[int] = mapped_column(Integer, default=1)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)


class TaskDependency(Base):
    __tablename__ = "task_dependencies"
    __table_args__ = (
        UniqueConstraint("task_id", "depends_on_task_id"),
        CheckConstraint("task_id != depends_on_task_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    depends_on_task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    dependency_type: Mapped[str] = mapped_column(
        String(32), default="FINISH_TO_START", server_default="FINISH_TO_START"
    )


class TaskAssignment(Base):
    __tablename__ = "task_assignments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("actors.id"), index=True)
    assigned_by: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(24), default="QUEUED")


class TaskAttempt(Base):
    __tablename__ = "task_attempts"
    __table_args__ = (UniqueConstraint("task_id", "attempt_number"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="RUNNING")
    lease_owner: Mapped[str] = mapped_column(
        ForeignKey("actors.id", name="fk_task_attempts_lease_owner")
    )
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Submission(Timestamped, Base):
    __tablename__ = "task_submissions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    attempt_id: Mapped[str] = mapped_column(ForeignKey("task_attempts.id"), unique=True)
    summary: Mapped[str] = mapped_column(Text)
    result: Mapped[dict] = mapped_column(JSON, default=dict)


class SubmissionArtifact(Base):
    __tablename__ = "submission_artifacts"
    __table_args__ = (UniqueConstraint("submission_id", "artifact_version_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    submission_id: Mapped[str] = mapped_column(ForeignKey("task_submissions.id"), index=True)
    artifact_version_id: Mapped[str] = mapped_column(ForeignKey("artifact_versions.id"), index=True)


class Review(Base):
    __tablename__ = "task_reviews"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    submission_id: Mapped[str] = mapped_column(ForeignKey("task_submissions.id"), index=True)
    reviewer_id: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    decision: Mapped[str] = mapped_column(String(24))
    feedback: Mapped[str] = mapped_column(Text, default="")
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Artifact(Timestamped, Base):
    __tablename__ = "artifacts"
    __table_args__ = (UniqueConstraint("project_id", "logical_name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    created_by_task_id: Mapped[str | None] = mapped_column(
        ForeignKey("tasks.id"), nullable=True, index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(64))
    logical_name: Mapped[str] = mapped_column(String(200))
    owner_department_id: Mapped[str] = mapped_column(ForeignKey("project_departments.id"))


class ArtifactVersion(Base):
    __tablename__ = "artifact_versions"
    __table_args__ = (
        UniqueConstraint("artifact_id", "version_number"),
        CheckConstraint("version_number > 0"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"), index=True)
    version_number: Mapped[int] = mapped_column(Integer)
    parent_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifact_versions.id"), nullable=True
    )
    storage_key: Mapped[str] = mapped_column(String(500))
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="PROPOSED")
    created_by: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    approved_by: Mapped[str | None] = mapped_column(ForeignKey("actors.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ValidationRun(Base):
    __tablename__ = "validation_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    department_id: Mapped[str] = mapped_column(ForeignKey("project_departments.id"), index=True)
    validator_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    input_versions: Mapped[list] = mapped_column(JSON, default=list)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkflowEvent(Base):
    __tablename__ = "workflow_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    from_stage: Mapped[str] = mapped_column(String(32))
    to_stage: Mapped[str] = mapped_column(String(32))
    authorized_by: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    approver_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"), nullable=True)
    action_type: Mapped[str] = mapped_column(String(64))
    target_resource_id: Mapped[str] = mapped_column(String(36))
    target_version: Mapped[str] = mapped_column(String(64))
    request_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str] = mapped_column(Text, default="")


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    schema_version: Mapped[str] = mapped_column(String(16), default="1.0")
    correlation_id: Mapped[str] = mapped_column(String(36), index=True)
    causation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    sender_id: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    receiver_id: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    message_type: Mapped[str] = mapped_column(String(48))
    priority: Mapped[str] = mapped_column(String(16), default="NORMAL")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    requires_acknowledgement: Mapped[bool] = mapped_column(Boolean, default=False)
    delivery_status: Mapped[str] = mapped_column(String(24), default="QUEUED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    event_type: Mapped[str] = mapped_column(String(64))
    aggregate_id: Mapped[str] = mapped_column(String(36), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    actor_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(96))
    resource_type: Mapped[str] = mapped_column(String(48))
    resource_id: Mapped[str] = mapped_column(String(36))
    decision: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text, default="")
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", name="fk_audit_events_project_id"),
        nullable=True,
        index=True,
    )
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    metadata_json: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


@event.listens_for(AuditEvent, "before_update")
@event.listens_for(AuditEvent, "before_delete")
def prevent_audit_mutation(mapper, connection, target):
    raise PermissionError("Audit events are immutable")


class ReworkPlan(Base):
    __tablename__ = "rework_plans"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    judge_report: Mapped[dict] = mapped_column(JSON, default=dict)
    strategy: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(32), default="PLAN_PROPOSED")
    authorized_by: Mapped[str | None] = mapped_column(ForeignKey("actors.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ReworkPlanTask(Base):
    __tablename__ = "rework_plan_tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    rework_plan_id: Mapped[str] = mapped_column(ForeignKey("rework_plans.id"), index=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    depends_on: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="WAITING")


class ProjectBuild(Base):
    __tablename__ = "project_builds"
    __table_args__ = (
        UniqueConstraint("project_id", "build_id", name="uq_project_builds_project_build_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    build_id: Mapped[str] = mapped_column(String(64))
    directory: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(32), default="MATERIALIZED")
    manifest_json: Mapped[list | dict] = mapped_column(JSON, default=list)
    source_artifact_versions: Mapped[list] = mapped_column(JSON, default=list)
    sandbox_report_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by_actor_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SystemFlag(Base):
    __tablename__ = "system_flags"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_by_actor_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class WorkspaceAgentConfig(Timestamped, Base):
    __tablename__ = "workspace_agent_configs"
    __table_args__ = (
        UniqueConstraint("project_id", "bot_code", name="uq_workspace_agent_cfg_proj_bot"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    bot_code: Mapped[str] = mapped_column(String(32))
    model_name: Mapped[str] = mapped_column(String(128), default="default")
    temperature: Mapped[float] = mapped_column(Float, default=0.2)
    autonomy_level: Mapped[int] = mapped_column(Integer, default=85)
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    permissions_json: Mapped[dict] = mapped_column(JSON, default=dict)
    hitl_gate_enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class WorkspaceRagDocument(Base):
    __tablename__ = "workspace_rag_documents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(128), default="text/plain")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="Indexed")
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    text_excerpt: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WorkspaceHandoverConfig(Timestamped, Base):
    __tablename__ = "workspace_handover_configs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), unique=True, index=True
    )
    portal_title: Mapped[str] = mapped_column(String(200), default="")
    portal_url: Mapped[str] = mapped_column(String(300), default="")
    custom_domain: Mapped[str] = mapped_column(String(200), default="")
    primary_color: Mapped[str] = mapped_column(String(32), default="#22d3ee")
    accent_color: Mapped[str] = mapped_column(String(32), default="#8b5cf6")
    typography: Mapped[str] = mapped_column(String(80), default="Inter Tight")
    logo_label: Mapped[str] = mapped_column(String(120), default="")
    allow_cms_edit: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_view_artifacts: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_feedback: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_billing_transfer: Mapped[bool] = mapped_column(Boolean, default=False)
    checklist_json: Mapped[list] = mapped_column(JSON, default=list)
    invited_emails_json: Mapped[list] = mapped_column(JSON, default=list)
    handover_status: Mapped[str] = mapped_column(String(32), default="DRAFT")


class WorkspaceSubscription(Timestamped, Base):
    __tablename__ = "workspace_subscriptions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    customer_account_id: Mapped[str] = mapped_column(
        ForeignKey("customer_accounts.id", ondelete="CASCADE"), unique=True, index=True
    )
    plan_code: Mapped[str] = mapped_column(String(32), default="pro")
    billing_cycle: Mapped[str] = mapped_column(String(16), default="monthly")
    status: Mapped[str] = mapped_column(String(24), default="LOCAL_ACTIVE")
    monthly_price_usd: Mapped[int] = mapped_column(Integer, default=149)
    compute_hours_limit: Mapped[int] = mapped_column(Integer, default=150)
    tokens_limit: Mapped[int] = mapped_column(Integer, default=10_000_000)
    deliveries_limit: Mapped[int] = mapped_column(Integer, default=25)


class ProjectChatAttachment(Base):
    __tablename__ = "project_chat_attachments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    customer_account_id: Mapped[str] = mapped_column(
        ForeignKey("customer_accounts.id", ondelete="CASCADE"), index=True
    )
    channel: Mapped[str] = mapped_column(String(64), default="multi-agent-orchestrator")
    filename: Mapped[str] = mapped_column(String(255))
    storage_key: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
