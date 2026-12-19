from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.domain.models import Message, OutboxEvent, TaskAssignment


def dispatch_pending(db: Session, handler, max_events: int = 100):
    events = list(
        db.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.status == "PENDING")
            .order_by(OutboxEvent.created_at)
            .limit(max_events)
            .with_for_update(skip_locked=True)
        )
    )
    delivered = 0
    for event in events:
        event.attempts += 1
        try:
            handler(event.event_type, event.aggregate_id, event.payload, event.idempotency_key)
        except Exception:
            if event.attempts >= 5:
                event.status = "FAILED"
            continue
        event.published_at = datetime.now(UTC)
        event.status = "PUBLISHED"
        delivered += 1
    return delivered


def database_consumer(
    db: Session, event_type: str, aggregate_id: str, payload: dict, idempotency_key: str
):
    """Local outbox consumer; delivery is idempotently reflected in authoritative rows."""
    if event_type == "TASK_ASSIGNMENT":
        assignment = db.scalar(
            select(TaskAssignment)
            .where(
                TaskAssignment.task_id == payload["task_id"],
                TaskAssignment.actor_id == payload["actor_id"],
                TaskAssignment.ended_at.is_(None),
            )
            .order_by(TaskAssignment.assigned_at.desc())
        )
        if assignment:
            assignment.delivery_status = "DELIVERED"
    message_id = payload.get("message_id")
    if event_type == "MESSAGE_QUEUED" and not message_id:
        message_id = payload.get("message_id") or aggregate_id
    if message_id:
        message = db.get(Message, message_id)
        if message:
            message.delivery_status = "DELIVERED"
