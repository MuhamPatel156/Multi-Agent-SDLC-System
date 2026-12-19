from collections.abc import Callable

from sqlalchemy.orm import Session

from multi_agent_sdlc.domain.models import AuditEvent
from multi_agent_sdlc.domain.services import ensure_running
from multi_agent_sdlc.security.policy import authorize


class ToolGateway:
    """Allowlisted application tools. No shell or arbitrary SQL executor exists."""

    def __init__(self) -> None:
        self._tools: dict[str, tuple[set[str], Callable[..., object]]] = {}

    def register(self, name: str, required_roles: set[str], handler: Callable[..., object]) -> None:
        if not name or name in self._tools:
            raise ValueError("Tool name must be unique and non-empty")
        self._tools[name] = (required_roles, handler)

    def invoke(
        self,
        db: Session,
        actor_id: str,
        tool_name: str,
        *,
        project_id: str,
        task_id: str | None = None,
        **arguments: object,
    ) -> object:
        ensure_running(db)
        resource_type = "task" if task_id else "project"
        resource_id = task_id or project_id
        if tool_name not in self._tools:
            db.add(
                AuditEvent(
                    actor_id=actor_id,
                    action=f"tool:{tool_name}",
                    resource_type=resource_type,
                    resource_id=resource_id,
                    project_id=project_id,
                    task_id=task_id,
                    decision="DENY",
                    reason="Tool is not registered",
                )
            )
            db.flush()
            raise PermissionError("Tool is not registered")
        roles, handler = self._tools[tool_name]
        actor = authorize(db, actor_id, "read_task" if task_id else "read", project_id, task_id)
        if actor.role not in roles:
            db.add(
                AuditEvent(
                    actor_id=actor_id,
                    action=f"tool:{tool_name}",
                    resource_type=resource_type,
                    resource_id=resource_id,
                    project_id=project_id,
                    task_id=task_id,
                    decision="DENY",
                    reason="Actor role cannot invoke this tool",
                )
            )
            db.flush()
            raise PermissionError("Actor role cannot invoke this tool")
        db.add(
            AuditEvent(
                actor_id=actor_id,
                action=f"tool:{tool_name}",
                resource_type=resource_type,
                resource_id=resource_id,
                project_id=project_id,
                task_id=task_id,
                decision="ALLOW",
                reason="Tool invoked",
            )
        )
        db.flush()
        return handler(**arguments)
