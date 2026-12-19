from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator


class MessageType(StrEnum):
    TASK_ASSIGNMENT = "TASK_ASSIGNMENT"
    TASK_ACKNOWLEDGEMENT = "TASK_ACKNOWLEDGEMENT"
    PROGRESS_UPDATE = "PROGRESS_UPDATE"
    CLARIFICATION_REQUEST = "CLARIFICATION_REQUEST"
    TASK_COMPLETION = "TASK_COMPLETION"
    TASK_FAILURE = "TASK_FAILURE"
    REVISION_REQUEST = "REVISION_REQUEST"
    REVISION_SUBMISSION = "REVISION_SUBMISSION"
    TASK_ACCEPTED = "TASK_ACCEPTED"
    ARTIFACT_HANDOFF = "ARTIFACT_HANDOFF"
    ACCEPTANCE_REPORT = "ACCEPTANCE_REPORT"
    REJECTION_REPORT = "REJECTION_REPORT"
    DISPUTE_SUBMISSION = "DISPUTE_SUBMISSION"
    JUDGEMENT_REPORT = "JUDGEMENT_REPORT"
    PARALLELISM_DECISION = "PARALLELISM_DECISION"
    HUMAN_ESCALATION = "HUMAN_ESCALATION"
    APPROVAL_REQUEST = "APPROVAL_REQUEST"
    VALIDATION_REPORT = "VALIDATION_REPORT"


class MessagePriority(StrEnum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    URGENT = "URGENT"


class MessageEnvelope(BaseModel):
    schema_version: str = "1.0"
    message_id: UUID = Field(default_factory=uuid4)
    correlation_id: UUID
    causation_id: UUID | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    project_id: UUID
    sender_id: UUID
    receiver_id: UUID
    message_type: MessageType
    priority: MessagePriority = MessagePriority.NORMAL
    payload: dict
    requires_acknowledgement: bool = False

    @field_validator("timestamp")
    @classmethod
    def timezone_required(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        return value
