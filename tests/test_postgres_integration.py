"""Opt-in PostgreSQL integration tests for Alembic, triggers, PostgresSaver, and PG E2E."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.agents.base import BaseAgent
from multi_agent_sdlc.agents.checkpointing import postgres_checkpointer
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.domain.models import AgentRun, AuditEvent, Task
from multi_agent_sdlc.domain.services import (
    create_project,
    review_submission,
    start_project,
    transition_stage,
)
from multi_agent_sdlc.validation.service import validate_department

POSTGRES_TEST_URL = os.environ.get("SDLC_POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="Set SDLC_POSTGRES_TEST_URL to an isolated test database",
)


def _alembic_config(pg_url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg_url.replace("%", "%%"))
    return cfg


def test_postgres_alembic_upgrade_head_and_schema_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert POSTGRES_TEST_URL is not None
    monkeypatch.setenv("DATABASE_URL", POSTGRES_TEST_URL)
    get_settings.cache_clear()
    cfg = _alembic_config(POSTGRES_TEST_URL)
    engine = create_engine(POSTGRES_TEST_URL)
    try:
        command.upgrade(cfg, "head")

        insp = inspect(engine)
        tables = set(insp.get_table_names())
        assert {
            "project_builds",
            "system_flags",
            "audit_events",
            "agent_runs",
            "tasks",
            "customer_accounts",
            "customer_sessions",
            "customer_tokens",
            "rate_limit_buckets",
        } <= tables

        audit_cols = {c["name"] for c in insp.get_columns("audit_events")}
        assert "project_id" in audit_cols
        task_cols = {c["name"] for c in insp.get_columns("tasks")}
        assert "execution_budget" in task_cols
        dep_cols = {c["name"] for c in insp.get_columns("task_dependencies")}
        assert "dependency_type" in dep_cols
        run_cols = {c["name"] for c in insp.get_columns("agent_runs")}
        assert {
            "provider",
            "model",
            "input_tokens",
            "output_tokens",
            "latency_ms",
            "cost_usd",
        } <= run_cols

        fk_names = {
            fk["name"]
            for tbl in ("audit_events", "project_departments", "task_attempts")
            for fk in insp.get_foreign_keys(tbl)
        }
        assert {
            "fk_audit_events_project_id",
            "fk_project_departments_manager_actor_id",
            "fk_task_attempts_lease_owner",
        } <= fk_names

        with engine.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == "0007_aetherforge_platform"
            trig = conn.execute(
                text(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgname = 'trg_audit_events_immutable' AND NOT tgisinternal"
                )
            ).scalar_one_or_none()
            assert trig == "trg_audit_events_immutable"
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_postgres_alembic_downgrade_to_base_and_reupgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert POSTGRES_TEST_URL is not None
    monkeypatch.setenv("DATABASE_URL", POSTGRES_TEST_URL)
    get_settings.cache_clear()
    cfg = _alembic_config(POSTGRES_TEST_URL)
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
    finally:
        command.upgrade(cfg, "head")
        get_settings.cache_clear()


def test_postgres_audit_events_immutable_trigger_blocks_update_and_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert POSTGRES_TEST_URL is not None
    monkeypatch.setenv("DATABASE_URL", POSTGRES_TEST_URL)
    get_settings.cache_clear()
    cfg = _alembic_config(POSTGRES_TEST_URL)
    command.upgrade(cfg, "head")
    engine = create_engine(POSTGRES_TEST_URL)
    try:
        audit_id = str(uuid4())
        with Session(engine) as db:
            db.add(
                AuditEvent(
                    id=audit_id,
                    actor_id=str(uuid4()),
                    action="pg_trigger_probe",
                    resource_type="system",
                    resource_id="probe",
                    decision="ALLOW",
                    reason="initial",
                )
            )
            db.commit()

        with engine.begin() as conn:
            with pytest.raises(DBAPIError, match="immutable"):
                conn.execute(
                    text("UPDATE audit_events SET reason = 'tampered' WHERE id = :id"),
                    {"id": audit_id},
                )

        with engine.begin() as conn:
            with pytest.raises(DBAPIError, match="immutable"):
                conn.execute(
                    text("DELETE FROM audit_events WHERE id = :id"),
                    {"id": audit_id},
                )
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_postgres_saver_checkpointing_and_worker_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert POSTGRES_TEST_URL is not None
    import multi_agent_sdlc.database.session as session_mod
    import multi_agent_sdlc.worker as worker_mod

    art_root = tmp_path / "pg-artifacts"
    art_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", POSTGRES_TEST_URL)
    monkeypatch.setenv("ARTIFACT_ROOT", str(art_root))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("EMERGENCY_STOP", "false")
    get_settings.cache_clear()

    cfg = _alembic_config(POSTGRES_TEST_URL)
    command.upgrade(cfg, "head")
    pg_engine = create_engine(POSTGRES_TEST_URL)
    pg_session_local = sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    monkeypatch.setattr(session_mod, "engine", pg_engine)
    monkeypatch.setattr(session_mod, "SessionLocal", pg_session_local)
    monkeypatch.setattr(worker_mod, "engine", pg_engine)
    monkeypatch.setattr(worker_mod, "SessionLocal", pg_session_local)

    try:
        # 1. Direct PostgresSaver roundtrip via BaseAgent.
        thread_id = f"pg-ckpt-{uuid4()}"
        with postgres_checkpointer() as saver:
            agent = BaseAgent(max_steps=4, checkpointer=saver)
            out = agent.execute(
                {
                    "id": thread_id,
                    "title": "PG checkpoint verification",
                    "objective": "Verify LangGraph PostgresSaver checkpoint persistence",
                    "acceptance_criteria": ["Checkpoint persisted in PostgreSQL"],
                    "attempt_number": 1,
                    "department_code": "REQUIREMENTS",
                },
                checkpointer=saver,
                thread_id=thread_id,
            )
            assert out["result"]["requirements"]

        with pg_engine.connect() as conn:
            ckpt_count = conn.execute(
                text("SELECT COUNT(*) FROM checkpoints WHERE thread_id = :tid"),
                {"tid": thread_id},
            ).scalar_one()
            assert ckpt_count >= 1

        # 2. Full worker_once + review + validate + transition E2E on PostgreSQL.
        with pg_session_local() as db:
            project, ids = create_project(
                db, f"PG E2E {uuid4()}", "Verify worker + PostgresSaver + validation"
            )
            db.commit()
            tasks = start_project(db, project.id, ids["human_admin"])
            dispatch_pending(db, lambda k, a, p, key: database_consumer(db, k, a, p, key))
            db.commit()

        for worker_id in ids["workers"]:
            assert worker_mod.run_once(worker_id) == 1

        with pg_session_local() as db:
            for t in tasks:
                task_row = db.get(Task, t.id)
                assert task_row is not None and task_row.status == "UNDER_REVIEW"
                from multi_agent_sdlc.domain.models import Submission, TaskAttempt

                sub = db.scalar(
                    select(Submission)
                    .join(TaskAttempt)
                    .where(TaskAttempt.task_id == t.id)
                    .order_by(TaskAttempt.attempt_number.desc())
                )
                assert sub is not None
                review_submission(db, sub.id, ids["requirements_manager"], "ACCEPT", "PG OK")
            db.commit()

            val = validate_department(db, project.id, "REQUIREMENTS", ids["validator"])
            db.commit()
            assert val.status == "PASS"

            moved = transition_stage(db, project.id, ids["main_manager"])
            db.commit()
            assert moved.current_stage == "PLANNING"

            runs = list(
                db.scalars(
                    select(AgentRun).where(AgentRun.task_id.in_([t.id for t in tasks]))
                ).all()
            )
            assert len(runs) == 2
            assert all(r.status == "SUCCEEDED" for r in runs)
    finally:
        pg_engine.dispose()
        get_settings.cache_clear()
