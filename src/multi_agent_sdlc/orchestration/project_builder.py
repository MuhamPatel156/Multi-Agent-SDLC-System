"""Safely materialize reviewed development proposals as a separate project."""

from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session


class GeneratedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=1000)
    content: str = Field(min_length=1, max_length=100_000)


class GeneratedManifestEntry(BaseModel):
    path: str
    sha256: str
    bytes: int


def _strip_code_fence_if_source(path: str, content: str) -> str:
    """Remove accidental outer ```lang markdown fences (and trailing prose) from source files."""
    if path.lower().endswith((".md", ".markdown")):
        return content
    stripped = content.strip()
    if not stripped.startswith("```"):
        return content
    match = re.match(r"^```[A-Za-z0-9_+-]*\r?\n(.*?)\r?\n```(?:\s|$)", stripped, re.DOTALL)
    if match:
        return match.group(1).strip() + "\n"
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return ("\n".join(lines).strip() + "\n") if lines else content


def _validated_path(value: str) -> PurePosixPath:
    if "\\" in value or "\x00" in value or re.match(r"^[A-Za-z]:", value):
        raise ValueError("Generated file path must be a safe relative POSIX path")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("Generated file path must be a safe relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Generated file path must be a safe relative POSIX path")
    if not path.parts:
        raise ValueError("Generated file path is empty")
    reserved = {"con", "prn", "aux", "nul"}
    for part in path.parts:
        stem = part.split(".", 1)[0].casefold()
        if (
            part[-1:] in {" ", "."}
            or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
            or stem in reserved
            or re.fullmatch(r"(?:com|lpt)[1-9¹²³]", stem)
            or (part.casefold().startswith(".env") and part.casefold() != ".env.example")
        ):
            raise ValueError("Generated file path uses a reserved or unsafe Windows name")
    return path


def materialize_project(root: Path, project_id: str, files: list[GeneratedFile]) -> dict:
    """Write bounded files to a content-addressed directory without overwriting."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", project_id):
        raise ValueError("Invalid project identifier")
    if not files or len(files) > 100:
        raise ValueError("Generated project must contain between 1 and 100 files")
    paths: set[str] = set()
    total = 0
    encoded: list[tuple[str, bytes]] = []
    for file in files:
        safe_path = _validated_path(file.path)
        normalized = safe_path.as_posix()
        if normalized in paths:
            raise ValueError(f"Duplicate generated file path: {normalized}")
        paths.add(normalized)
        cleaned_text = _strip_code_fence_if_source(normalized, file.content)
        content = cleaned_text.encode("utf-8")
        total += len(content)
        if len(content) > 100_000 or total > 2_000_000:
            raise ValueError("Generated project exceeds configured size limits")
        encoded.append((normalized, content))
    ordered_paths = sorted(paths)
    if any(
        current.startswith(previous + "/")
        for previous, current in zip(ordered_paths, ordered_paths[1:], strict=False)
    ):
        raise ValueError("A generated file path conflicts with a parent directory")

    identity = hashlib.sha256()
    for name, content in sorted(encoded):
        identity.update(name.encode("utf-8"))
        identity.update(b"\0")
        identity.update(content)
        identity.update(b"\0")
    build_id = identity.hexdigest()[:20]
    safe_root = root.resolve()
    safe_root.mkdir(parents=True, exist_ok=True)
    project_root = safe_root / project_id
    if project_root.is_symlink():
        raise ValueError("Generated project directory cannot be a symbolic link")
    project_root.mkdir(exist_ok=True)
    if project_root.resolve().parent != safe_root:
        raise ValueError("Generated project path escapes configured root")
    target = project_root / build_id
    if target.is_symlink():
        raise ValueError("Generated build directory cannot be a symbolic link")
    target.mkdir(exist_ok=True)
    if safe_root not in target.resolve().parents:
        raise ValueError("Generated project path escapes configured root")

    manifest = []
    resolved_target = target.resolve()
    for name, content in encoded:
        path = target.joinpath(*PurePosixPath(name).parts)
        parent = target
        for component in PurePosixPath(name).parts[:-1]:
            parent = parent / component
            if parent.is_symlink():
                raise ValueError("Generated file path cannot traverse a symbolic link")
            parent.mkdir(exist_ok=True)
            if (
                parent.resolve() != resolved_target
                and resolved_target not in parent.resolve().parents
            ):
                raise ValueError("Generated file path escapes project directory")
        digest = hashlib.sha256(content).hexdigest()
        try:
            with path.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != content:
                raise ValueError(
                    "Generated project file already exists with different content"
                ) from None
        manifest.append(GeneratedManifestEntry(path=name, sha256=digest, bytes=len(content)))
    return {"build_id": build_id, "directory": str(target), "files": manifest}


def _project_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").casefold()).strip("-")
    return slug[:60] or "project"


def _generated_readme(
    project_name: str, project_description: str, build_id: str, rel_paths: list[str]
) -> str:
    file_lines = "\n".join(f"- `{p}`" for p in rel_paths)
    return (
        f"# {project_name}\n\n"
        f"{project_description}\n\n"
        f"**Build ID:** `{build_id}`\n\n"
        "## Included Files\n"
        f"{file_lines}\n\n"
        "## Running Locally\n"
        "1. Extract this archive into a working folder.\n"
        "2. Create a Python virtual environment and install required dependencies "
        "(e.g. `fastapi`, `uvicorn`, `pytest`, `httpx`).\n"
        "3. Start the app entry point (such as `uvicorn integration.main:app "
        "--host 127.0.0.1 --port 8001` or `uvicorn backend.app:app "
        "--host 127.0.0.1 --port 8001`) or open `frontend/index.html` if static.\n"
    )


def _zip_path_for_build(build_dir: Path) -> Path:
    parent = build_dir.parent.resolve()
    candidate = (parent / f"{build_dir.name}.zip").resolve()
    if candidate.parent != parent:
        raise ValueError("Zip archive path escapes build parent directory")
    return candidate


def create_project_zip(
    build_dir: Path,
    *,
    project_name: str,
    project_description: str,
    build_id: str,
) -> Path:
    """Create an immutable downloadable ZIP archive alongside the materialized build."""
    if not build_dir.exists() or not build_dir.is_dir() or build_dir.is_symlink():
        raise ValueError("Generated build directory is missing or invalid")
    resolved_dir = build_dir.resolve()
    zip_path = _zip_path_for_build(resolved_dir)
    if zip_path.exists():
        if zip_path.is_symlink() or not zip_path.is_file():
            raise ValueError("Existing build archive path is invalid")
        return zip_path

    slug = _project_slug(project_name)
    skip_parts = {".venv", "__pycache__", ".pytest_cache", ".git"}
    files_to_pack: list[tuple[Path, str]] = []
    for item in sorted(resolved_dir.rglob("*")):
        rel = item.relative_to(resolved_dir)
        if any(part in skip_parts for part in rel.parts):
            continue
        if item.is_symlink() or not item.is_file():
            continue
        files_to_pack.append((item, rel.as_posix()))

    if not files_to_pack:
        raise ValueError("Generated build contains no packable files")

    tmp_path = zip_path.with_suffix(".zip.tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            rel_names = [rel_posix for _, rel_posix in files_to_pack]
            lower_names = {r.casefold() for r in rel_names}
            if "readme.md" not in lower_names:
                zf.writestr(
                    f"{slug}/README.md",
                    _generated_readme(project_name, project_description, build_id, rel_names),
                )
            has_py = any(r.endswith(".py") for r in lower_names)
            if has_py and "requirements.txt" not in lower_names:
                reqs = ["fastapi>=0.115", "uvicorn[standard]>=0.32", "pydantic>=2.9"]
                if any(r.startswith("tests/") for r in lower_names):
                    reqs.extend(["pytest>=8.0", "httpx>=0.27"])
                zf.writestr(f"{slug}/requirements.txt", "\n".join(reqs) + "\n")
            if has_py and "dockerfile" not in lower_names:
                entry = (
                    "integration.main:app"
                    if "integration/main.py" in lower_names
                    else "backend.app:app"
                )
                zf.writestr(
                    f"{slug}/Dockerfile",
                    (
                        "FROM python:3.13-slim\n"
                        "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1\n"
                        "RUN useradd --uid 10001 --create-home appuser\n"
                        "WORKDIR /app\n"
                        "COPY requirements.txt ./\n"
                        "RUN pip install --no-cache-dir -r requirements.txt\n"
                        "COPY --chown=appuser:appuser . .\n"
                        "USER appuser\n"
                        "EXPOSE 8000\n"
                        f'CMD ["uvicorn", "{entry}", "--host", "0.0.0.0", "--port", "8000"]\n'
                    ),
                )
            if ".env.example" not in lower_names:
                zf.writestr(
                    f"{slug}/.env.example",
                    (
                        "# Copy to .env and fill in values for your environment.\n"
                        "DATABASE_URL=sqlite:///./app.db\n"
                        "APP_ENV=development\n"
                    ),
                )
            for src_file, rel_posix in files_to_pack:
                zf.write(src_file, f"{slug}/{rel_posix}")
        tmp_path.replace(zip_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    return zip_path


def build_and_persist_project(
    db: Session,
    project_id: str,
    actor_id: str,
    *,
    run_sandbox: bool = False,
    generated_project_root: Path | None = None,
) -> dict:
    from multi_agent_sdlc.agents.contracts import DevelopmentWorkerResult
    from multi_agent_sdlc.core.settings import get_settings
    from multi_agent_sdlc.domain.models import (
        AuditEvent,
        Department,
        Project,
        ProjectBuild,
        Review,
        Submission,
        SubmissionArtifact,
        TaskAttempt,
    )
    from multi_agent_sdlc.domain.services import ensure_running, project_tasks
    from multi_agent_sdlc.orchestration.sandbox import verify_build_in_sandbox
    from multi_agent_sdlc.security.policy import authorize

    ensure_running(db)
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError("Project not found")
    actor = authorize(db, actor_id, "build", project_id)

    department = db.scalar(
        select(Department).where(
            Department.project_id == project_id, Department.department_code == "DEVELOPMENT"
        )
    )
    if not department or department.status != "APPROVED":
        raise ValueError("Development must pass its independent validation gate first")
    tasks = project_tasks(db, project_id, "DEVELOPMENT")
    if not tasks or any(task.status != "MANAGER_ACCEPTED" for task in tasks):
        raise ValueError("Every Development task must be manager-accepted")

    files: list[GeneratedFile] = []
    source_versions: list[str] = []
    seen_versions: set[str] = set()
    for task in tasks:
        accepted = db.scalar(
            select(Submission)
            .join(Review, Review.submission_id == Submission.id)
            .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
            .where(TaskAttempt.task_id == task.id, Review.decision == "MANAGER_ACCEPTED")
            .order_by(Review.reviewed_at.desc())
            .limit(1)
        )
        if accepted is None:
            raise ValueError(f"Accepted task {task.id} has no accepted submission")
        try:
            output = DevelopmentWorkerResult.model_validate(accepted.result)
        except Exception as exc:
            raise ValueError(f"Accepted task {task.id} has invalid development output") from exc
        files.extend(
            GeneratedFile(path=item.path, summary=item.summary, content=item.content)
            for item in output.proposed_changes
        )
        for ver_id in db.scalars(
            select(SubmissionArtifact.artifact_version_id)
            .where(SubmissionArtifact.submission_id == accepted.id)
            .order_by(SubmissionArtifact.artifact_version_id)
        ):
            if ver_id not in seen_versions:
                seen_versions.add(ver_id)
                source_versions.append(ver_id)

    root = generated_project_root or get_settings().generated_project_root
    result = materialize_project(root, project_id, files)
    zip_path = create_project_zip(
        Path(result["directory"]),
        project_name=project.name,
        project_description=project.description,
        build_id=result["build_id"],
    )

    sandbox_report: dict
    if run_sandbox:
        sandbox_report = verify_build_in_sandbox(Path(result["directory"]))
    else:
        sandbox_report = {"status": "NOT_RUN", "executed": False, "checks": []}

    build_status = (
        "VERIFIED"
        if sandbox_report["status"] == "PASS"
        else "SANDBOX_FAILED"
        if sandbox_report["status"] == "FAIL"
        else "MATERIALIZED"
    )
    existing = db.scalar(
        select(ProjectBuild).where(
            ProjectBuild.project_id == project_id,
            ProjectBuild.build_id == result["build_id"],
        )
    )
    if existing is None:
        build_row = ProjectBuild(
            project_id=project_id,
            build_id=result["build_id"],
            directory=result["directory"],
            status=build_status,
            manifest_json=[m.model_dump() for m in result["files"]],
            source_artifact_versions=source_versions,
            sandbox_report_json=sandbox_report,
            created_by_actor_id=actor.id,
        )
        db.add(build_row)
        db.flush()
    else:
        build_row = existing
        if run_sandbox:
            build_row.sandbox_report_json = sandbox_report
            build_row.status = build_status
            db.flush()

    db.add(
        AuditEvent(
            actor_id=actor.id,
            project_id=project_id,
            action="materialize_approved_project",
            resource_type="project",
            resource_id=project_id,
            decision="ALLOW",
            reason=f"Materialized immutable generated build {result['build_id']}",
        )
    )
    db.flush()
    return {
        **result,
        "id": build_row.id,
        "project_id": project_id,
        "status": build_row.status,
        "zip_path": str(zip_path),
        "source_artifact_versions": build_row.source_artifact_versions,
        "sandbox_report": build_row.sandbox_report_json,
        "created_at": build_row.created_at,
    }


def verify_existing_build(db: Session, project_id: str, build_id: str, actor_id: str):
    from multi_agent_sdlc.domain.models import AuditEvent, Project, ProjectBuild
    from multi_agent_sdlc.domain.services import ensure_running
    from multi_agent_sdlc.orchestration.sandbox import verify_build_in_sandbox
    from multi_agent_sdlc.security.policy import authorize

    ensure_running(db)
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError("Project not found")
    actor = authorize(db, actor_id, "build", project_id)
    build = db.scalar(
        select(ProjectBuild).where(
            ProjectBuild.project_id == project_id,
            ProjectBuild.build_id == build_id,
        )
    )
    if build is None:
        raise LookupError("Project build not found")
    report = verify_build_in_sandbox(Path(build.directory))
    build.sandbox_report_json = report
    build.status = (
        "VERIFIED"
        if report["status"] == "PASS"
        else "SANDBOX_FAILED"
        if report["status"] == "FAIL"
        else build.status
    )
    db.add(
        AuditEvent(
            actor_id=actor.id,
            project_id=project_id,
            action="verify_build_sandbox",
            resource_type="project",
            resource_id=build.id,
            decision="ALLOW",
            reason=f"Sandbox verification {report['status']} for build {build.build_id}",
        )
    )
    db.flush()
    return build


def ensure_completed_project_zip(
    db: Session,
    project_id: str,
    actor_id: str,
    *,
    build_id: str | None = None,
    generated_project_root: Path | None = None,
) -> tuple[Path, str]:
    """Authorize read access and return (zip_path, filename) for a completed build."""
    from multi_agent_sdlc.core.settings import get_settings
    from multi_agent_sdlc.domain.models import Project, ProjectBuild
    from multi_agent_sdlc.security.policy import authorize

    project = db.get(Project, project_id)
    if project is None:
        raise LookupError("Project not found")
    authorize(db, actor_id, "read", project_id)

    if build_id:
        target_build = db.scalar(
            select(ProjectBuild).where(
                ProjectBuild.project_id == project_id,
                ProjectBuild.build_id == build_id,
            )
        )
        if target_build is None:
            raise LookupError("Project build not found")
    else:
        target_build = db.scalar(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project_id)
            .order_by(ProjectBuild.created_at.desc())
            .limit(1)
        )
        if target_build is None:
            if project.status != "RELEASE_READY":
                raise ValueError("Project ZIP is available after the product reaches RELEASE_READY")
            build_and_persist_project(
                db,
                project_id,
                actor_id,
                run_sandbox=False,
                generated_project_root=generated_project_root,
            )
            target_build = db.scalar(
                select(ProjectBuild)
                .where(ProjectBuild.project_id == project_id)
                .order_by(ProjectBuild.created_at.desc())
                .limit(1)
            )
            if target_build is None:
                raise LookupError("Project build not found")

    safe_root = (generated_project_root or get_settings().generated_project_root).resolve()
    build_dir = Path(target_build.directory).resolve()
    if safe_root not in build_dir.parents:
        raise ValueError("Generated project path escapes configured root")

    zip_path = create_project_zip(
        build_dir,
        project_name=project.name,
        project_description=project.description,
        build_id=target_build.build_id,
    )
    download_name = f"{_project_slug(project.name)}-{target_build.build_id}.zip"
    return zip_path, download_name
