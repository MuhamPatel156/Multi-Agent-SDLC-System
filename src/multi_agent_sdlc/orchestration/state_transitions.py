from multi_agent_sdlc.domain.models import Department, Project, Task

TASK_TRANSITIONS = {
    "DRAFT": {"WAITING_DEPENDENCIES", "READY", "CANCELLED"},
    "WAITING_DEPENDENCIES": {"READY", "CANCELLED", "FAILED"},
    "READY": {"ASSIGNED", "IN_PROGRESS", "WAITING_DEPENDENCIES", "CANCELLED", "FAILED"},
    "ASSIGNED": {"READY", "IN_PROGRESS", "BLOCKED", "WAITING_DEPENDENCIES", "CANCELLED", "FAILED"},
    "IN_PROGRESS": {"READY", "BLOCKED", "SUBMITTED", "FAILED", "CANCELLED"},
    "BLOCKED": {"IN_PROGRESS", "READY", "CANCELLED"},
    "SUBMITTED": {"UNDER_REVIEW", "FAILED"},
    "UNDER_REVIEW": {"MANAGER_ACCEPTED", "REVISION_REQUIRED"},
    "MANAGER_ACCEPTED": {"READY", "WAITING_DEPENDENCIES"},
    "REVISION_REQUIRED": {"READY", "IN_PROGRESS", "CANCELLED"},
    "FAILED": {"READY", "CANCELLED"},
    "CANCELLED": set(),
}

DEPARTMENT_TRANSITIONS = {
    "NOT_STARTED": {"READY", "ACTIVE"},
    "READY": {"ACTIVE", "NOT_STARTED"},
    "ACTIVE": {"SUBMITTED", "APPROVED"},
    "SUBMITTED": {"VALIDATING", "ACTIVE"},
    "VALIDATING": {"APPROVED", "ACTIVE"},
    "APPROVED": {"ACTIVE"},
}


def transition_task(task: Task, target: str):
    if target not in TASK_TRANSITIONS.get(task.status, set()):
        raise ValueError(f"Illegal task transition: {task.status} -> {target}")
    task.status = target
    task.version = (task.version or 1) + 1
    return task


def transition_department(department: Department, target: str):
    if target not in DEPARTMENT_TRANSITIONS.get(department.status, set()):
        raise ValueError(f"Illegal department transition: {department.status} -> {target}")
    department.status = target
    return department


def transition_project_stage(project: Project, expected: str, target: str):
    if project.current_stage != expected:
        raise ValueError(
            f"Stale workflow stage: expected {expected}, found {project.current_stage}"
        )
    project.current_stage = target
    return project


def transition_project_status(project: Project, target: str):
    allowed = {
        "DRAFT": {"ACTIVE", "CANCELLED"},
        "ACTIVE": {"PAUSED", "CANCELLED", "RELEASE_READY"},
        "PAUSED": {"ACTIVE", "CANCELLED"},
        "RELEASE_READY": {"ACTIVE"},
        "CANCELLED": set(),
    }
    if target not in allowed.get(project.status, set()):
        raise ValueError(f"Illegal project status transition: {project.status} -> {target}")
    project.status = target
    return project
