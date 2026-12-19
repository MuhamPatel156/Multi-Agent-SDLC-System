from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.provider import MockProvider
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.domain.models import AuditEvent, Department, ProjectBuild
from multi_agent_sdlc.domain.services import (
    create_project,
    review_submission,
    start_development,
    submit_task,
)
from multi_agent_sdlc.orchestration.project_builder import (
    build_and_persist_project,
    verify_existing_build,
)
from multi_agent_sdlc.orchestration.sandbox import verify_build_in_sandbox
from multi_agent_sdlc.validation.service import validate_department


def test_sandbox_uses_static_checks_and_only_runs_pytest_in_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-leak-into-sandbox")
    monkeypatch.setenv("SDLC_HOST_SECRET", "top-secret-value")

    build_dir = tmp_path / "good_build"
    build_dir.mkdir()
    (build_dir / ".env.example").write_text("OPENAI_API_KEY=replace-me\n", encoding="utf-8")
    (build_dir / "config.json").write_text('{"ok": true}\n', encoding="utf-8")
    (build_dir / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (build_dir / "test_app.py").write_text(
        "import os\n"
        "from app import add\n"
        "def test_scrubbed_env_and_math():\n"
        "    assert 'OPENAI_API_KEY' not in os.environ\n"
        "    assert 'SDLC_HOST_SECRET' not in os.environ\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    # Mock only the Docker boundary. The generated test file must never be
    # executed by the host Python process during this unit test.
    import multi_agent_sdlc.orchestration.sandbox as sandbox

    monkeypatch.setattr(sandbox, "_docker_image_status", lambda image: (True, "ready"))
    seen: dict[str, str] = {}

    def fake_docker_tests(workdir, temp_root, image, timeout):
        seen["mode"] = "docker"
        assert (workdir / "test_app.py").is_file()
        return 0, "2 passed", "", 5

    monkeypatch.setattr(sandbox, "_run_container_tests", fake_docker_tests)
    report = verify_build_in_sandbox(build_dir, timeout_seconds=15)
    assert report["status"] == "PASS"
    assert report["executed"] is True
    assert report["env_scrubbed"] is True
    assert report["isolated_workdir"] is True
    assert report["execution_isolated"] is True
    assert report["execution_mode"] == "DOCKER"
    assert seen["mode"] == "docker"
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["hygiene_check"]["status"] == "PASS"
    assert checks["python_syntax"]["status"] == "PASS"
    assert checks["json_syntax"]["status"] == "PASS"
    assert checks["pytest_suite"]["status"] == "PASS"


def test_sandbox_rejects_env_file_symlinks_syntax_errors_and_timeouts(tmp_path: Path) -> None:
    # 1. Disallowed .env file -> hygiene_check FAIL.
    env_dir = tmp_path / "env_build"
    env_dir.mkdir()
    (env_dir / ".env").write_text("SECRET=123\n", encoding="utf-8")
    env_report = verify_build_in_sandbox(env_dir)
    assert env_report["status"] == "FAIL"
    assert env_report["checks"][0]["name"] == "hygiene_check"
    assert env_report["checks"][0]["status"] == "FAIL"

    # 2. Symlink rejection (mock is_symlink fallback if OS restricts symlinks).
    sym_dir = tmp_path / "sym_build"
    sym_dir.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    link_path = sym_dir / "escape.txt"
    try:
        os.symlink(target, link_path)
    except OSError:
        # Windows non-admin fallback: mock is_symlink only on link_path so build_dir stays normal.
        link_path.write_text("outside", encoding="utf-8")
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == link_path):
            sym_report = verify_build_in_sandbox(sym_dir)
            assert sym_report["status"] == "FAIL"
            assert sym_report["checks"][0]["name"] == "hygiene_check"
    else:
        sym_report = verify_build_in_sandbox(sym_dir)
        assert sym_report["status"] == "FAIL"
        assert sym_report["checks"][0]["name"] == "hygiene_check"

    # 3. Python syntax error + bad JSON -> FAIL.
    bad_dir = tmp_path / "bad_syntax"
    bad_dir.mkdir()
    (bad_dir / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    (bad_dir / "bad.json").write_text("{not valid json", encoding="utf-8")
    bad_report = verify_build_in_sandbox(bad_dir)
    assert bad_report["status"] == "FAIL"
    bad_checks = {c["name"]: c for c in bad_report["checks"]}
    assert bad_checks["python_syntax"]["status"] == "FAIL"
    assert bad_checks["json_syntax"]["status"] == "FAIL"
    assert bad_checks["pytest_suite"]["status"] == "SKIPPED"

    # 4. Timeout enforcement on infinite loop test.
    slow_dir = tmp_path / "slow_build"
    slow_dir.mkdir()
    (slow_dir / "test_hang.py").write_text(
        "import time\ndef test_hang():\n    time.sleep(5)\n", encoding="utf-8"
    )
    import multi_agent_sdlc.orchestration.sandbox as sandbox

    monkeypatch_docker = pytest.MonkeyPatch()
    try:
        monkeypatch_docker.setattr(sandbox, "_docker_image_status", lambda image: (True, "ready"))
        monkeypatch_docker.setattr(
            sandbox,
            "_run_container_tests",
            lambda workdir, temp_root, image, timeout: (
                -1,
                "partial output",
                "Timed out after 1s",
                1000,
            ),
        )
        slow_report = verify_build_in_sandbox(slow_dir, timeout_seconds=1)
    finally:
        monkeypatch_docker.undo()
    assert slow_report["status"] == "FAIL"
    slow_checks = {c["name"]: c for c in slow_report["checks"]}
    assert slow_checks["pytest_suite"]["status"] == "FAIL"
    assert "Timed out" in slow_checks["pytest_suite"]["stderr"]


def test_build_and_persist_project_and_verify_existing_build(
    mem_db: tuple[Session, Path], tmp_path: Path
) -> None:
    db, art_root = mem_db
    gen_root = tmp_path / "generated"
    settings = Settings(
        artifact_root=art_root, generated_project_root=gen_root, llm_provider="mock"
    )
    with patch("multi_agent_sdlc.domain.services.get_settings", return_value=settings):
        project, ids = create_project(db, "Persist Build", "Build football shirt shop")
        dept = db.scalar(
            select(Department).where(
                Department.project_id == project.id,
                Department.department_code == "DEVELOPMENT",
            )
        )
        assert dept is not None
        project.current_stage = "DEVELOPMENT"
        project.status = "ACTIVE"
        dept.status = "ACTIVE"

        dev = start_development(db, project.id, ids["development_manager"])
        dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
        db.commit()

        for task, worker_id in zip(dev["tasks"], dev["worker_ids"], strict=True):
            out = MockProvider().generate_development(project.description, task.title)
            sub = submit_task(db, task.id, worker_id, "Dev done", out)
            review_submission(db, sub.id, dev["manager_id"], "ACCEPT", "OK")
        val = validate_department(db, project.id, "DEVELOPMENT", ids["validator"])
        db.commit()
        assert val.status == "PASS"

        # 1. Materialize without sandbox -> status MATERIALIZED.
        build = build_and_persist_project(
            db,
            project.id,
            ids["main_manager"],
            run_sandbox=False,
            generated_project_root=gen_root,
        )
        db.commit()
        assert build["status"] == "MATERIALIZED"
        assert build["sandbox_report"]["executed"] is False
        zip_path = Path(build["zip_path"])
        assert zip_path.is_file()
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            assert any(name.endswith("/README.md") for name in names)
            for entry in build["files"]:
                assert any(name.endswith(f"/{entry.path}") for name in names)
        row = db.scalar(
            select(ProjectBuild).where(
                ProjectBuild.project_id == project.id,
                ProjectBuild.build_id == build["build_id"],
            )
        )
        assert row is not None
        assert len(row.source_artifact_versions) == 5

        # 2. Verification stays MATERIALIZED because no isolated test suite ran; audit logged.
        verified = verify_existing_build(db, project.id, build["build_id"], ids["human_admin"])
        db.commit()
        assert verified.status == "MATERIALIZED"
        assert verified.sandbox_report_json is not None
        assert verified.sandbox_report_json["status"] == "SKIPPED"
        assert any(
            ev.action == "verify_build_sandbox" for ev in db.scalars(select(AuditEvent)).all()
        )


def test_completed_project_zip_download_endpoints(isolated_runtime) -> None:
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={"name": "Customer App", "description": "Deliver downloadable zip"},
        )
        assert created.status_code == 201
        payload = created.json()
        project_id = payload["project"]["id"]
        human_admin = payload["identities"]["human_admin"]

        # Not ready yet before completion/build -> 409 Conflict
        not_ready = client.get(
            f"/api/v1/projects/{project_id}/download",
            headers={"X-Actor-Id": human_admin},
        )
        assert not_ready.status_code == 409

        # Complete via demo flow and verify both project and build ZIP downloads
        from multi_agent_sdlc.demo import run_demo

        demo_result = run_demo(run_sandbox=False)
        demo_id = demo_result["project_id"]
        demo_admin = demo_result["identities"]["human_admin"]
        demo_build_id = demo_result["build_id"]

        builds_resp = client.get(
            f"/api/v1/projects/{demo_id}/builds",
            headers={"X-Actor-Id": demo_admin},
        )
        assert builds_resp.status_code == 200
        manifest = builds_resp.json()[0]["manifest_json"]
        assert manifest

        dl_proj = client.get(
            f"/api/v1/projects/{demo_id}/download",
            headers={"X-Actor-Id": demo_admin},
        )
        assert dl_proj.status_code == 200
        assert dl_proj.headers["content-type"].startswith("application/zip")
        with zipfile.ZipFile(io.BytesIO(dl_proj.content), "r") as zf:
            names = zf.namelist()
            assert any(name.endswith("/README.md") for name in names)
            for item in manifest:
                assert any(name.endswith(f"/{item['path']}") for name in names)

        dl_build = client.get(
            f"/api/v1/projects/{demo_id}/builds/{demo_build_id}/download",
            headers={"X-Actor-Id": demo_admin},
        )
        assert dl_build.status_code == 200
        assert dl_build.headers["content-type"].startswith("application/zip")

        forbidden = client.get(
            f"/api/v1/projects/{demo_id}/download",
            headers={"X-Actor-Id": human_admin},
        )
        assert forbidden.status_code == 403
