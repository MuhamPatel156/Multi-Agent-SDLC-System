from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.domain import models  # noqa: F401

_GUARD_ENV_KEYS = (
    "APP_ENV",
    "DATABASE_URL",
    "ARTIFACT_ROOT",
    "GENERATED_PROJECT_ROOT",
    "LLM_PROVIDER",
    "EMERGENCY_STOP",
)
_SESSION_GUARD_DIR: tempfile.TemporaryDirectory[str] | None = None
_SAVED_ENV: dict[str, str | None] = {}


def pytest_configure(config: pytest.Config) -> None:
    """Ensure no test module ever binds default engine/settings to a live DB or root dirs."""
    global _SESSION_GUARD_DIR
    if _SESSION_GUARD_DIR is not None:
        return

    _SESSION_GUARD_DIR = tempfile.TemporaryDirectory(prefix="sdlc-pytest-session-")
    root = Path(_SESSION_GUARD_DIR.name)
    art_root = root / "artifacts"
    gen_root = root / "generated"
    art_root.mkdir(parents=True, exist_ok=True)
    gen_root.mkdir(parents=True, exist_ok=True)

    for key in _GUARD_ENV_KEYS:
        _SAVED_ENV[key] = os.environ.get(key)

    os.environ["APP_ENV"] = "development"
    os.environ["DATABASE_URL"] = f"sqlite:///{(root / 'session-guard.sqlite').as_posix()}"
    os.environ["ARTIFACT_ROOT"] = str(art_root)
    os.environ["GENERATED_PROJECT_ROOT"] = str(gen_root)
    os.environ["LLM_PROVIDER"] = "mock"
    os.environ["EMERGENCY_STOP"] = "false"
    get_settings.cache_clear()


def pytest_unconfigure(config: pytest.Config) -> None:
    global _SESSION_GUARD_DIR
    session_mod = sys.modules.get("multi_agent_sdlc.database.session")
    if session_mod is not None and hasattr(session_mod, "engine"):
        session_mod.engine.dispose()

    for key, previous in _SAVED_ENV.items():
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
    _SAVED_ENV.clear()
    get_settings.cache_clear()

    if _SESSION_GUARD_DIR is not None:
        _SESSION_GUARD_DIR.cleanup()
        _SESSION_GUARD_DIR = None


class IsolatedRuntime:
    def __init__(
        self,
        engine: Engine,
        session_factory: sessionmaker[Session],
        artifact_root: Path,
        generated_root: Path,
        db_url: str,
    ) -> None:
        self.engine = engine
        self.session_factory = session_factory
        self.artifact_root = artifact_root
        self.generated_root = generated_root
        self.db_url = db_url


@pytest.fixture
def mem_db() -> Iterator[tuple[Session, Path]]:
    """Fast in-memory SQLite session with isolated temporary artifact directory."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sdlc-mem-art-") as art_dir:
        art_path = Path(art_dir)
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session = Session(engine, expire_on_commit=False)
        try:
            yield session, art_path
        finally:
            session.close()
            engine.dispose()


@pytest.fixture
def isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[IsolatedRuntime]:
    """Full isolated SQLite + artifact + generated_project_root runtime across API/CLI/worker."""
    import multi_agent_sdlc.bootstrap as bootstrap_mod
    import multi_agent_sdlc.cli as cli_mod
    import multi_agent_sdlc.database.session as session_mod
    import multi_agent_sdlc.demo as demo_mod
    import multi_agent_sdlc.dispatcher as dispatcher_mod
    import multi_agent_sdlc.main as main_mod
    import multi_agent_sdlc.worker as worker_mod

    db_path = tmp_path / "runtime.sqlite"
    art_root = tmp_path / "artifacts"
    gen_root = tmp_path / "generated"
    art_root.mkdir(parents=True, exist_ok=True)
    gen_root.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{db_path.as_posix()}"

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ARTIFACT_ROOT", str(art_root))
    monkeypatch.setenv("GENERATED_PROJECT_ROOT", str(gen_root))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("EMERGENCY_STOP", "false")
    get_settings.cache_clear()

    test_engine = session_mod.make_engine(db_url)
    Base.metadata.create_all(test_engine)
    test_session_local = sessionmaker(bind=test_engine, expire_on_commit=False, class_=Session)

    for mod in (
        session_mod,
        main_mod,
        worker_mod,
        dispatcher_mod,
        cli_mod,
        demo_mod,
        bootstrap_mod,
    ):
        if hasattr(mod, "engine"):
            monkeypatch.setattr(mod, "engine", test_engine)
        if hasattr(mod, "SessionLocal"):
            monkeypatch.setattr(mod, "SessionLocal", test_session_local)

    def _override_get_db() -> Iterator[Session]:
        with test_session_local() as session:
            yield session

    previous_overrides: dict[Any, Any] = dict(main_mod.app.dependency_overrides)
    main_mod.app.dependency_overrides[session_mod.get_db] = _override_get_db

    runtime = IsolatedRuntime(
        engine=test_engine,
        session_factory=test_session_local,
        artifact_root=art_root,
        generated_root=gen_root,
        db_url=db_url,
    )
    try:
        yield runtime
    finally:
        main_mod.app.dependency_overrides.clear()
        main_mod.app.dependency_overrides.update(previous_overrides)
        test_engine.dispose()
        get_settings.cache_clear()
