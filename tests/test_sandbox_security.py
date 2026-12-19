from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from multi_agent_sdlc.orchestration import sandbox
from multi_agent_sdlc.orchestration.sandbox import verify_build_in_sandbox


def test_generated_test_is_not_executed_on_host_when_docker_is_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    build = tmp_path / "untrusted-build"
    build.mkdir()
    marker = tmp_path / "host-execution-marker.txt"
    (build / "test_generated.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sandbox,
        "_docker_image_status",
        lambda image: (False, "Docker image unavailable; generated tests were not executed."),
    )

    report = verify_build_in_sandbox(build)

    assert report["status"] == "SKIPPED"
    assert report["execution_mode"] == "STATIC_ONLY"
    assert report["execution_isolated"] is False
    assert not marker.exists()


def test_docker_test_command_uses_restricted_flags_and_no_host_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    workdir = tmp_path / "workspace"
    temp_root = tmp_path / "sandbox"
    workdir.mkdir()
    temp_root.mkdir()
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, "2 passed", "")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    code, stdout, stderr, elapsed = sandbox._run_container_tests(
        workdir, temp_root, "local-sandbox:test", 10
    )

    command = captured["command"]
    assert isinstance(command, list)
    joined = " ".join(str(part) for part in command)
    for required_flag in (
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=64",
        "--memory=512m",
        "--memory-swap=512m",
        "--cpus=1.0",
        "--user=65532:65532",
        "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
        "target=/workspace,readonly",
    ):
        assert required_flag in joined
    assert "OPENAI_API_KEY" not in joined
    assert "DATABASE_URL" not in joined
    assert code == 0
    assert stdout == "2 passed"
    assert stderr == ""
    assert elapsed >= 0
    assert not list(temp_root.glob("*.cid"))


def test_docker_test_timeout_removes_container(tmp_path: Path, monkeypatch) -> None:
    workdir = tmp_path / "workspace"
    temp_root = tmp_path / "sandbox"
    workdir.mkdir()
    temp_root.mkdir()
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, timeout=1, output="partial")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    code, stdout, stderr, _ = sandbox._run_container_tests(
        workdir, temp_root, "local-sandbox:test", 1
    )

    assert code == -1
    assert stdout == "partial"
    assert "Timed out" in stderr
    assert len(calls) == 2
    assert calls[1][:2] == ["/usr/bin/docker", "rm"]
    assert calls[1][2] == "--force"


def test_sandbox_rejects_a_symlink_build_root(tmp_path: Path) -> None:
    import pytest

    actual = tmp_path / "actual-build"
    actual.mkdir()
    (actual / "main.py").write_text("print('safe')\n", encoding="utf-8")
    link = tmp_path / "build-link"
    try:
        link.symlink_to(actual, target_is_directory=True)
    except OSError:
        link.mkdir()
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == link):
            with pytest.raises(ValueError, match="symbolic link"):
                verify_build_in_sandbox(link)
    else:
        with pytest.raises(ValueError, match="symbolic link"):
            verify_build_in_sandbox(link)
