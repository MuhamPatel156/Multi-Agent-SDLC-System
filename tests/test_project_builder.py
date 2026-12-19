from pathlib import Path

import pytest

from multi_agent_sdlc.agents.mock_shop_template import files_for_role
from multi_agent_sdlc.orchestration.project_builder import GeneratedFile, materialize_project


def test_mock_development_roles_produce_a_complete_distinct_shop_project():
    roles = ("frontend", "backend", "database", "authentication", "integration")
    files = [
        GeneratedFile(**item)
        for role in roles
        for item in files_for_role(role, "Football shirt shop with a demo cart")
    ]
    names = {file.path for file in files}
    assert {
        "index.html",
        "app.js",
        "styles.css",
        "backend/main.py",
        "backend/schema.sql",
        "README.md",
    } <= names
    assert len(names) == len(files)
    assert "No payment is collected" in next(
        file.content for file in files if file.path == "index.html"
    )


def test_materialize_project_writes_manifest_and_is_idempotent(tmp_path: Path):
    files = [GeneratedFile(path="src/main.py", summary="Entry", content="print('safe')\n")]
    first = materialize_project(tmp_path, "project-1", files)
    second = materialize_project(tmp_path, "project-1", files)
    assert first == second
    output = Path(first["directory"]) / "src/main.py"
    assert output.read_text(encoding="utf-8") == "print('safe')\n"
    assert first["files"][0].bytes == len(b"print('safe')\n")


@pytest.mark.parametrize(
    "name",
    [
        "../escape.py",
        "a/../../escape.py",
        "C:/escape.py",
        "/escape.py",
        "a\\escape.py",
        "a//b.py",
        "NUL.txt",
        ".env",
    ],
)
def test_materializer_rejects_unsafe_paths(tmp_path: Path, name: str):
    file = GeneratedFile(path=name, summary="Unsafe", content="x")
    with pytest.raises(ValueError):
        materialize_project(tmp_path, "project-1", [file])


def test_materializer_rejects_duplicate_files(tmp_path: Path):
    files = [
        GeneratedFile(path="app.py", summary="A", content="one"),
        GeneratedFile(path="app.py", summary="B", content="two"),
    ]
    with pytest.raises(ValueError, match="Duplicate"):
        materialize_project(tmp_path, "project-1", files)


def test_materializer_rejects_file_directory_conflicts(tmp_path: Path):
    files = [
        GeneratedFile(path="backend", summary="File", content="not a directory"),
        GeneratedFile(path="backend/main.py", summary="Child", content="source"),
    ]
    with pytest.raises(ValueError, match="conflicts"):
        materialize_project(tmp_path, "project-1", files)


def test_materializer_keeps_prior_builds_immutable(tmp_path: Path):
    first = [GeneratedFile(path="app.py", summary="A", content="one")]
    result = materialize_project(tmp_path, "project-1", first)
    output = Path(result["directory"]) / "app.py"
    output.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="different content"):
        materialize_project(tmp_path, "project-1", first)
