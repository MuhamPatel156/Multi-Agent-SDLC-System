from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from multi_agent_sdlc.core.limits import MAX_REQUIREMENTS_CHARS


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=MAX_REQUIREMENTS_CHARS)


class CustomerRegister(BaseModel):
    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=12, max_length=128)
    full_name: str | None = Field(default=None, max_length=160)
    company_name: str | None = Field(default=None, max_length=200)
    role: str | None = Field(default=None, max_length=80)
    objective: str | None = Field(default=None, max_length=MAX_REQUIREMENTS_CHARS)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        import re

        normalized = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
            raise ValueError("Enter a valid email address")
        return normalized


class CustomerLogin(BaseModel):
    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class CustomerVerifyConfirm(BaseModel):
    token: str = Field(min_length=16, max_length=256)


class CustomerPasswordResetRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class CustomerPasswordResetConfirm(BaseModel):
    token: str = Field(min_length=16, max_length=256)
    new_password: str = Field(min_length=12, max_length=128)


class OperatorLogin(BaseModel):
    actor_id: str = Field(min_length=1, max_length=64)
    api_key: str = Field(min_length=1, max_length=256)


class CustomerProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    requirements: str = Field(min_length=20, max_length=MAX_REQUIREMENTS_CHARS)


class CustomerHumanReviewInput(BaseModel):
    decision: str = Field(pattern="^(APPROVE|REQUEST_CHANGES)$")
    comment: str = Field(default="", max_length=4000)


class SubmitTask(BaseModel):
    summary: str = Field(min_length=1)
    result: dict = Field(default_factory=dict)
    artifact_version_ids: list[str] = Field(default_factory=list)


class ClarificationInput(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


class ClarificationReply(BaseModel):
    response: str = Field(min_length=1, max_length=4000)


class ReviewInput(BaseModel):
    decision: str
    feedback: str = ""


class ArtifactInput(BaseModel):
    logical_name: str
    artifact_type: str = "requirements"
    content: str
    artifact_id: str | None = None
    parent_version_id: str | None = None
    task_id: str | None = None


class ReworkInput(BaseModel):
    task_ids: list[str]
    dependencies: dict[str, list[str]] = Field(default_factory=dict)
    evidence: list[dict] = Field(default_factory=list)


class JudgeReview(BaseModel):
    decision: str
    reason: str = Field(min_length=1)


class ApprovalRequest(BaseModel):
    action_type: str
    target_resource_id: str = Field(min_length=1)
    target_version: str = Field(min_length=1)
    approver_id: str
    request_payload: dict = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    decision: str
    target_version: str
    reason: str = Field(min_length=1)


class TaskDependencyInput(BaseModel):
    depends_on_task_id: str = Field(min_length=1)
    dependency_type: Literal["FINISH_TO_START", "BLOCKING", "INFORMATIONAL"] = "FINISH_TO_START"


class ReworkCloseInput(BaseModel):
    validation_id: str | None = None


class TransitionInput(BaseModel):
    approval_id: str | None = None


class EmergencyStopInput(BaseModel):
    enabled: bool
    reason: str = Field(min_length=1, max_length=1000)


class HealthOut(BaseModel):
    status: str
    provider: str
    llm_provider: str
    emergency_stop: bool


class EmergencyStopOut(BaseModel):
    enabled: bool
    env_forced: bool
    reason: str = ""
    updated_by_actor_id: str | None = None
    updated_at: datetime | None = None


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    description: str
    status: str
    current_stage: str
    created_at: datetime
    updated_at: datetime


class ActorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    actor_type: str
    role: str
    project_id: str | None
    department_id: str | None
    status: str


class TaskDependencyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    task_id: str
    depends_on_task_id: str
    dependency_type: str


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    work_package_id: str
    title: str
    objective: str
    scope: str
    acceptance_criteria: list
    execution_budget: dict | None = None
    status: str
    priority: int
    version: int
    attempt_count: int
    created_at: datetime
    updated_at: datetime
    department_id: str | None = None
    department_code: str | None = None


class ArtifactVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    artifact_id: str
    version_number: int
    parent_version_id: str | None
    storage_key: str
    content_hash: str
    status: str
    created_by: str
    approved_by: str | None
    created_at: datetime


class ArtifactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    created_by_task_id: str | None
    artifact_type: str
    logical_name: str
    owner_department_id: str
    created_at: datetime
    updated_at: datetime
    latest_version: ArtifactVersionOut | None = None


class ArtifactDetailOut(BaseModel):
    artifact: ArtifactOut
    versions: list[ArtifactVersionOut]


class ArtifactContentOut(BaseModel):
    artifact_id: str
    logical_name: str
    version_id: str
    version_number: int
    content_hash: str
    status: str
    content: str


class ValidationRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    department_id: str
    department_code: str | None = None
    validator_version: str
    status: str
    input_versions: list[str]
    findings: list[dict]
    created_at: datetime
    completed_at: datetime | None


class ReworkPlanTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    rework_plan_id: str
    task_id: str
    depends_on: list[str]
    status: str


class ReworkPlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    requested_by: str
    judge_report: dict
    strategy: str
    status: str
    authorized_by: str | None
    created_at: datetime
    tasks: list[ReworkPlanTaskOut] = Field(default_factory=list)


class ProjectBuildOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    build_id: str
    directory: str
    status: str
    manifest_json: list[dict]
    source_artifact_versions: list[str]
    sandbox_report_json: dict | None
    created_by_actor_id: str | None
    created_at: datetime


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    schema_version: str
    correlation_id: str
    causation_id: str | None
    project_id: str
    sender_id: str
    receiver_id: str
    message_type: str
    priority: str
    payload: dict
    requires_acknowledgement: bool
    delivery_status: str
    created_at: datetime
