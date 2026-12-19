"""Static checks and opt-in Docker-isolated tests for generated builds.

Generated build code is untrusted. This module never executes it on the host.
Python/JSON syntax checks are performed by the host process without importing or
executing generated modules. Test files run only inside a locked-down Docker
container when the configured sandbox image is already present locally.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

SANDBOX_MAX_OUTPUT_CHARS = 8192
SANDBOX_DEFAULT_TIMEOUT_SECONDS = 15
SANDBOX_DEFAULT_IMAGE = "multi-agent-sdlc-sandbox:python313"
SANDBOX_MAX_FILES = 2_000
SANDBOX_MAX_FILE_BYTES = 2_000_000
SANDBOX_MAX_TOTAL_BYTES = 20_000_000


class SandboxCheckResult(BaseModel):
    name: str
    status: Literal["PASS", "FAIL", "SKIPPED"]
    exit_code: int | None = None
    duration_ms: int = 0
    stdout: str = ""
    stderr: str = ""
    detail: str = ""


class SandboxReport(BaseModel):
    status: Literal["PASS", "FAIL", "SKIPPED"]
    executed: bool
    timeout_seconds: int
    duration_ms: int
    env_scrubbed: bool = True
    isolated_workdir: bool = False
    execution_isolated: bool = False
    execution_mode: Literal["DOCKER", "STATIC_ONLY", "NONE"] = "STATIC_ONLY"
    sandbox_image: str | None = None
    checks: list[SandboxCheckResult]


def _bounded_output(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return (value or "")[:SANDBOX_MAX_OUTPUT_CHARS]


def _docker_image_status(image: str) -> tuple[bool, str]:
    """Check only the local Docker image store; never pull images implicitly."""
    docker = shutil.which("docker")
    if not docker:
        return False, "Docker CLI is unavailable; generated tests were not executed."
    try:
        proc = subprocess.run(
            [docker, "image", "inspect", image],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "Docker daemon is unavailable; generated tests were not executed."
    if proc.returncode != 0:
        return (
            False,
            "Sandbox image is not built locally. Run scripts/build-sandbox-image.ps1; "
            "generated tests were not executed.",
        )
    return True, "Docker sandbox image is available."


def _run_container_tests(
    workdir: Path,
    temp_root: Path,
    image: str,
    timeout_seconds: int,
) -> tuple[int, str, str, int]:
    """Run untrusted pytest files in a constrained, networkless container."""
    docker = shutil.which("docker")
    if not docker:
        return 125, "", "Docker CLI is unavailable.", 0

    cidfile = temp_root / f"container-{uuid4().hex}.cid"
    container_name = f"sdlc-build-check-{uuid4().hex[:12]}"
    mount_source = str(workdir.resolve())
    command = [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        container_name,
        "--cidfile",
        str(cidfile),
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=64",
        "--memory=512m",
        "--memory-swap=512m",
        "--cpus=1.0",
        "--user=65532:65532",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
        "--env",
        "HOME=/tmp",
        "--env",
        "TMPDIR=/tmp",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "PYTHONNOUSERSITE=1",
        "--env",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "--env",
        "PYTHONPATH=/workspace",
        "--mount",
        f"type=bind,source={mount_source},target=/workspace,readonly",
        "--workdir",
        "/workspace",
        image,
        "-o",
        "pythonpath=.",
        "-p",
        "no:cacheprovider",
        "-q",
    ]

    started = perf_counter()
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            shell=False,
            check=False,
        )
        elapsed = int((perf_counter() - started) * 1000)
        return proc.returncode, _bounded_output(proc.stdout), _bounded_output(proc.stderr), elapsed
    except subprocess.TimeoutExpired as exc:
        # Killing the Docker CLI does not guarantee that the daemon stopped the
        # container, so explicitly remove the named container on timeout.
        try:
            subprocess.run(
                [docker, "rm", "--force", container_name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        elapsed = int((perf_counter() - started) * 1000)
        return -1, _bounded_output(exc.stdout), f"Timed out after {timeout_seconds}s", elapsed
    except OSError as exc:
        elapsed = int((perf_counter() - started) * 1000)
        return 125, "", f"Could not start Docker sandbox: {type(exc).__name__}", elapsed
    finally:
        try:
            cidfile.unlink(missing_ok=True)
        except OSError:
            pass


def _validate_tree(build_dir: Path) -> tuple[list[Path], list[str]]:
    """Inspect the source tree without following links or executing project code."""
    errors: list[str] = []
    files: list[Path] = []
    total_bytes = 0
    entries = 0
    for entry in build_dir.rglob("*"):
        entries += 1
        if entries > SANDBOX_MAX_FILES * 2:
            errors.append(f"Build contains more than {SANDBOX_MAX_FILES} filesystem entries")
            break
        if entry.is_symlink():
            errors.append(f"Symlink entry rejected: {entry.relative_to(build_dir).as_posix()}")
            continue
        if entry.is_file():
            if entry.name.lower().startswith(".env") and entry.name.lower() != ".env.example":
                errors.append(f"Disallowed .env file: {entry.name}")
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                errors.append(f"Could not inspect file: {entry.name}")
                continue
            if size > SANDBOX_MAX_FILE_BYTES:
                errors.append(f"File exceeds {SANDBOX_MAX_FILE_BYTES} bytes: {entry.name}")
                continue
            total_bytes += size
            if total_bytes > SANDBOX_MAX_TOTAL_BYTES:
                errors.append(f"Build exceeds {SANDBOX_MAX_TOTAL_BYTES} total bytes")
                break
            files.append(entry)
            if len(files) > SANDBOX_MAX_FILES:
                errors.append(f"Build contains more than {SANDBOX_MAX_FILES} files")
                break
    return files, errors


def verify_build_in_sandbox(
    build_dir: Path, *, timeout_seconds: int = SANDBOX_DEFAULT_TIMEOUT_SECONDS
) -> dict:
    """Check a generated build; only Docker may execute generated test code."""
    if build_dir.is_symlink():
        raise ValueError("Build directory cannot be a symbolic link")
    if not build_dir.is_dir():
        raise ValueError(f"Build directory does not exist: {build_dir}")
    build_dir = build_dir.resolve(strict=True)
    bounded_timeout = max(1, min(int(timeout_seconds), 60))
    overall_start = perf_counter()
    checks: list[SandboxCheckResult] = []
    execution_mode: Literal["DOCKER", "STATIC_ONLY", "NONE"] = "STATIC_ONLY"
    image = os.environ.get("SDLC_SANDBOX_IMAGE", SANDBOX_DEFAULT_IMAGE).strip()

    files, hygiene_errors = _validate_tree(build_dir)
    if hygiene_errors:
        checks.append(
            SandboxCheckResult(
                name="hygiene_check",
                status="FAIL",
                detail="; ".join(hygiene_errors[:5]),
            )
        )
        total_ms = int((perf_counter() - overall_start) * 1000)
        return SandboxReport(
            status="FAIL",
            executed=True,
            timeout_seconds=bounded_timeout,
            duration_ms=total_ms,
            execution_mode="STATIC_ONLY",
            sandbox_image=image or None,
            checks=checks,
        ).model_dump()

    checks.append(
        SandboxCheckResult(
            name="hygiene_check",
            status="PASS",
            detail=f"Inspected {len(files)} file(s); no symlinks or disallowed .env files",
        )
    )

    # Static parsing does not import or execute generated Python modules.
    python_files = [path for path in files if path.suffix.lower() == ".py"]
    syntax_errors: list[str] = []
    syntax_start = perf_counter()
    for path in python_files:
        try:
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=path.relative_to(build_dir).as_posix())
        except (OSError, UnicodeError, SyntaxError, RecursionError) as exc:
            syntax_errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
    checks.append(
        SandboxCheckResult(
            name="python_syntax",
            status="FAIL" if syntax_errors else "PASS" if python_files else "SKIPPED",
            duration_ms=int((perf_counter() - syntax_start) * 1000),
            detail="; ".join(syntax_errors[:5])
            if syntax_errors
            else f"Parsed {len(python_files)} Python file(s) without executing them"
            if python_files
            else "No Python files present in build",
        )
    )

    json_files = [path for path in files if path.suffix.lower() == ".json"]
    json_failures: list[str] = []
    json_start = perf_counter()
    for path in json_files:
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            json_failures.append(f"{path.name}: {type(exc).__name__}: {exc}")
    checks.append(
        SandboxCheckResult(
            name="json_syntax",
            status="FAIL" if json_failures else "PASS" if json_files else "SKIPPED",
            duration_ms=int((perf_counter() - json_start) * 1000),
            detail="; ".join(json_failures[:5])
            if json_failures
            else f"Validated {len(json_files)} JSON file(s)"
            if json_files
            else "No JSON files present in build",
        )
    )

    test_files = [
        path
        for path in python_files
        if path.name.startswith("test_") or path.name.endswith("_test.py")
    ]
    docker_ready, docker_detail = _docker_image_status(image) if test_files else (False, "")
    if not test_files:
        checks.append(
            SandboxCheckResult(
                name="pytest_suite",
                status="SKIPPED",
                detail="No test files present in build",
            )
        )
    elif not docker_ready:
        checks.append(
            SandboxCheckResult(
                name="pytest_suite",
                status="SKIPPED",
                detail=docker_detail,
            )
        )
        execution_mode = "STATIC_ONLY"
    else:
        execution_mode = "DOCKER"
        with tempfile.TemporaryDirectory(prefix="sdlc-sandbox-") as tmp:
            temp_root = Path(tmp)
            workdir = temp_root / "workspace"
            shutil.copytree(build_dir, workdir, symlinks=True)
            _, copied_tree_errors = _validate_tree(workdir)
            if copied_tree_errors:
                checks.append(
                    SandboxCheckResult(
                        name="pytest_suite",
                        status="FAIL",
                        detail="Build tree changed during sandbox preparation: "
                        + "; ".join(copied_tree_errors[:5]),
                    )
                )
            else:
                code, out, err, elapsed = _run_container_tests(
                    workdir, temp_root, image, bounded_timeout
                )
                checks.append(
                    SandboxCheckResult(
                        name="pytest_suite",
                        status="PASS" if code == 0 else "FAIL",
                        exit_code=code,
                        duration_ms=elapsed,
                        stdout=out,
                        stderr=err,
                        detail=(
                            f"Executed {len(test_files)} test file(s) in a networkless, "
                            "read-only, resource-limited Docker container"
                        )
                        if code == 0
                        else "Generated tests failed or the isolated runner could not execute them",
                    )
                )

    has_fail = any(check.status == "FAIL" for check in checks)
    pytest_check = next(check for check in checks if check.name == "pytest_suite")
    has_pass = any(check.status == "PASS" for check in checks)
    if has_fail:
        status: Literal["PASS", "FAIL", "SKIPPED"] = "FAIL"
    elif pytest_check.status == "SKIPPED":
        # A structural-only check is not a complete build verification. Keep the
        # static results, but do not label a build verified when no pytest run occurred.
        status = "SKIPPED"
    else:
        status = "PASS" if has_pass else "SKIPPED"

    total_ms = int((perf_counter() - overall_start) * 1000)
    return SandboxReport(
        status=status,
        executed=True,
        timeout_seconds=bounded_timeout,
        duration_ms=total_ms,
        execution_isolated=execution_mode == "DOCKER",
        isolated_workdir=execution_mode == "DOCKER",
        execution_mode=execution_mode if has_pass or test_files else "NONE",
        sandbox_image=image or None,
        checks=checks,
    ).model_dump()
