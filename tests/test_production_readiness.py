"""Production-readiness tests: config validation, operator auth, rate limiting, /ready, email."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.communication.email import clear_dev_outbox, get_dev_outbox
from multi_agent_sdlc.core.settings import Settings, get_settings, validate_production_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import get_db, make_engine
from multi_agent_sdlc.main import app
from multi_agent_sdlc.security.operator_auth import issue_operator_token, verify_operator_token
from multi_agent_sdlc.security.rate_limit import rate_limiter


def _extract_token_from_email(body: str) -> str:
    match = re.search(r"Token:\s*(\S+)", body)
    if not match:
        raise AssertionError(f"Token not found in email body: {body}")
    return match.group(1)


class ProductionReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp_dir = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="sdlc-prod-"))
        root = Path(tmp_dir)
        self._db_url = f"sqlite:///{(root / 'prod_test.sqlite').as_posix()}"
        self._stack.callback(get_settings.cache_clear)
        self._stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "APP_ENV": "development",
                    "DATABASE_URL": self._db_url,
                    "LLM_PROVIDER": "mock",
                    "ARTIFACT_ROOT": str(root / "artifacts"),
                    "GENERATED_PROJECT_ROOT": str(root / "generated"),
                    "OPERATOR_AUTH_SECRET": "x" * 40,
                    "OPERATOR_API_KEY": "k" * 24,
                },
            )
        )
        get_settings.cache_clear()
        self._engine = make_engine(self._db_url)
        self._stack.callback(self._engine.dispose)
        Base.metadata.create_all(self._engine)
        test_session_local = sessionmaker(bind=self._engine, expire_on_commit=False, class_=Session)

        def _override_db() -> Iterator[Session]:
            with test_session_local() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        self._stack.callback(app.dependency_overrides.clear)
        rate_limiter.reset()
        clear_dev_outbox()

    def tearDown(self) -> None:
        rate_limiter.reset()
        clear_dev_outbox()
        self._stack.close()

    def test_validate_production_settings_fail_closed(self) -> None:
        bad_sqlite = Settings(
            app_env="production",
            database_url="sqlite:///./sdlc.db",
            operator_auth_secret="x" * 32,
            operator_api_key="k" * 16,
        )
        with self.assertRaises(ValueError):
            validate_production_settings(bad_sqlite)

        bad_secret = Settings(
            app_env="production",
            database_url="postgresql+psycopg://sdlc:pw@localhost:5432/sdlc",
            operator_auth_secret="short",
            operator_api_key="k" * 16,
        )
        with self.assertRaises(ValueError):
            validate_production_settings(bad_secret)

        valid = Settings(
            app_env="production",
            database_url="postgresql+psycopg://sdlc:pw@localhost:5432/sdlc",
            operator_auth_secret="x" * 32,
            operator_api_key="k" * 16,
        )
        validate_production_settings(valid)

    def test_operator_token_roundtrip_and_tamper_rejected(self) -> None:
        settings = get_settings()
        token = issue_operator_token("actor-123", settings)
        self.assertEqual(verify_operator_token(token, settings), "actor-123")
        tampered = token[:-1] + ("a" if token[-1] != "a" else "b")
        self.assertIsNone(verify_operator_token(tampered, settings))

    def test_readiness_and_security_headers(self) -> None:
        with TestClient(app) as client:
            resp = client.get("/ready")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "ready")
            self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(resp.headers["X-Frame-Options"], "DENY")

            health = client.get("/health")
            self.assertEqual(health.status_code, 200)

    def test_production_mode_requires_operator_token(self) -> None:
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/projects",
                json={"name": "Prod Auth Demo", "description": "Verify operator token auth"},
            )
            self.assertEqual(created.status_code, 201)
            admin_id = created.json()["identities"]["human_admin"]

            # Simulate production mode (mocking validate_production_settings for SQLite test DB)
            with (
                patch.dict(os.environ, {"APP_ENV": "production"}),
                patch("multi_agent_sdlc.main.validate_production_settings"),
            ):
                get_settings.cache_clear()
                raw_header_resp = client.get(
                    "/api/v1/projects",
                    headers={"X-Actor-Id": admin_id},
                )
                self.assertEqual(raw_header_resp.status_code, 401)

                login_resp = client.post(
                    "/api/v1/operator/auth/login",
                    json={"actor_id": admin_id, "api_key": "k" * 24},
                )
                self.assertEqual(login_resp.status_code, 200)
                token = login_resp.json()["access_token"]

                bearer_resp = client.get(
                    "/api/v1/projects",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(bearer_resp.status_code, 200)
                self.assertEqual(len(bearer_resp.json()), 1)
            get_settings.cache_clear()

    def test_customer_email_verification_and_password_reset(self) -> None:
        with TestClient(app) as client:
            reg = client.post(
                "/api/v1/customer/auth/register",
                json={"email": "alice@example.com", "password": "StrongPassword123!"},
            )
            self.assertEqual(reg.status_code, 201)
            self.assertFalse(reg.json()["customer"]["email_verified"])

            outbox = get_dev_outbox()
            self.assertEqual(len(outbox), 1)
            verify_token = _extract_token_from_email(outbox[0].body_text)

            confirm = client.post(
                "/api/v1/customer/auth/verify-email/confirm",
                json={"token": verify_token},
            )
            self.assertEqual(confirm.status_code, 200)
            me = client.get("/api/v1/customer/auth/me")
            self.assertTrue(me.json()["customer"]["email_verified"])

            # Request password reset
            reset_req = client.post(
                "/api/v1/customer/auth/password-reset/request",
                json={"email": "alice@example.com"},
            )
            self.assertEqual(reset_req.status_code, 200)
            outbox = get_dev_outbox()
            self.assertEqual(len(outbox), 2)
            reset_token = _extract_token_from_email(outbox[1].body_text)

            reset_confirm = client.post(
                "/api/v1/customer/auth/password-reset/confirm",
                json={"token": reset_token, "new_password": "NewStrongPassword456!"},
            )
            self.assertEqual(reset_confirm.status_code, 200)

            # Old session must be revoked after password reset
            me_after = client.get("/api/v1/customer/auth/me")
            self.assertEqual(me_after.status_code, 401)

            # New password works
            login_new = client.post(
                "/api/v1/customer/auth/login",
                json={"email": "alice@example.com", "password": "NewStrongPassword456!"},
            )
            self.assertEqual(login_new.status_code, 200)

    def test_auth_rate_limiting(self) -> None:
        with patch.dict(os.environ, {"RATE_LIMIT_AUTH_PER_MINUTE": "3"}):
            get_settings.cache_clear()
            with TestClient(app) as client:
                for _ in range(3):
                    resp = client.post(
                        "/api/v1/customer/auth/login",
                        json={"email": "nobody@example.com", "password": "wrongpassword"},
                    )
                    self.assertEqual(resp.status_code, 401)
                limited = client.post(
                    "/api/v1/customer/auth/login",
                    json={"email": "nobody@example.com", "password": "wrongpassword"},
                )
                self.assertEqual(limited.status_code, 429)
                self.assertIn("Retry-After", limited.headers)
        get_settings.cache_clear()

    def test_api_rate_limiting_and_operator_csrf(self) -> None:
        with patch.dict(
            os.environ,
            {
                "RATE_LIMIT_API_PER_MINUTE": "2",
                "CORS_ORIGINS": "https://allowed.example.com",
            },
        ):
            get_settings.cache_clear()
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/v1/projects").status_code, 200)
                self.assertEqual(client.get("/api/v1/projects").status_code, 200)
                limited = client.get("/api/v1/projects")
                self.assertEqual(limited.status_code, 429)
                self.assertIn("Retry-After", limited.headers)

                bad_origin = client.post(
                    "/api/v1/operator/auth/login",
                    json={"actor_id": "x", "api_key": "k" * 24},
                    headers={"Origin": "https://evil.example.com"},
                )
                self.assertEqual(bad_origin.status_code, 403)

                allowed_origin = client.post(
                    "/api/v1/operator/auth/login",
                    json={"actor_id": "nonexistent", "api_key": "k" * 24},
                    headers={"Origin": "https://allowed.example.com"},
                )
                self.assertEqual(allowed_origin.status_code, 401)
        get_settings.cache_clear()

    def test_headless_production_settings_validation(self) -> None:
        headless = Settings(
            app_env="production",
            database_url="postgresql+psycopg://sdlc:pw@postgres:5432/sdlc",
            operator_auth_secret="",
            operator_api_key="",
        )
        validate_production_settings(headless, require_http_auth=False)
        with self.assertRaises(ValueError):
            validate_production_settings(headless, require_http_auth=True)

    def test_rework_context_injected_and_budget_reset_safely(self) -> None:
        from sqlalchemy import select

        from multi_agent_sdlc.agents.base import build_worker_task_contract, register_default_tools
        from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
        from multi_agent_sdlc.domain.models import (
            Actor,
            Department,
            ReworkPlan,
            ReworkPlanTask,
            Task,
            TaskAssignment,
            TaskAttempt,
            ValidationRun,
            WorkPackage,
        )
        from multi_agent_sdlc.domain.services import (
            authorize_rework_plan,
            create_project,
            create_rework_plan,
            review_judge_report,
            start_project,
        )
        from multi_agent_sdlc.orchestration.scheduler import effective_attempt_count
        from multi_agent_sdlc.security.tool_gateway import ToolGateway

        session_factory = sessionmaker(bind=self._engine, expire_on_commit=False, class_=Session)
        with session_factory() as db:
            project, ids = create_project(db, "Rework Ctx Test", "Verify rework context injection")
            start_project(db, project.id, ids["human_admin"])
            db.flush()
            task = db.scalars(
                select(Task)
                .join(WorkPackage, Task.work_package_id == WorkPackage.id)
                .join(Department, WorkPackage.department_id == Department.id)
                .where(Department.project_id == project.id)
            ).first()
            assert task is not None
            pkg = db.get(WorkPackage, task.work_package_id)
            assert pkg is not None
            dept = db.get(Department, pkg.department_id)
            assert dept is not None
            dispatch_pending(
                db,
                lambda kind, aggregate, payload, key: database_consumer(
                    db, kind, aggregate, payload, key
                ),
            )
            assignment = db.scalar(
                select(TaskAssignment).where(
                    TaskAssignment.task_id == task.id, TaskAssignment.ended_at.is_(None)
                )
            )
            assert assignment is not None
            worker_id = assignment.actor_id
            worker_actor = db.get(Actor, worker_id)
            assert worker_actor is not None

            # Simulate 3 prior attempts + a non-PASS validation finding + EXECUTING rework plan.
            task.attempt_count = 3
            task.status = "FAILED"
            db.add(
                ValidationRun(
                    department_id=dept.id,
                    validator_version="test-v1",
                    status="NEEDS_HUMAN_REVIEW",
                    findings=[
                        {
                            "check_id": "CONTRACT_ROUTE_ALIGNMENT",
                            "severity": "MAJOR",
                            "status": "NEEDS_HUMAN_REVIEW",
                            "description": "Align /api/health/db contract with backend/app.py",
                        }
                    ],
                )
            )
            plan = create_rework_plan(
                db,
                project.id,
                ids["judge_agent"],
                [task.id],
                {},
                [{"kind": "finding", "ref": "route-align"}],
            )
            review_judge_report(db, plan.id, ids["human_admin"], "APPROVE", "Fix route alignment")
            authorize_rework_plan(db, plan.id, ids["main_manager"])
            db.flush()

            # Monotonic attempt_count preserved; effective count reset to 0 for rework retries.
            self.assertEqual(task.attempt_count, 3)
            self.assertEqual(effective_attempt_count(task), 0)
            self.assertEqual(plan.status, "EXECUTING")
            self.assertIsNotNone(
                db.scalar(
                    select(ReworkPlanTask.id).where(
                        ReworkPlanTask.rework_plan_id == plan.id,
                        ReworkPlanTask.task_id == task.id,
                    )
                )
            )
            from datetime import UTC, datetime, timedelta

            attempt = TaskAttempt(
                task_id=task.id,
                attempt_number=4,
                status="RUNNING",
                lease_owner=worker_id,
                lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            db.add(attempt)
            db.flush()
            gateway = register_default_tools(ToolGateway(), db)
            contract = build_worker_task_contract(db, task, attempt, dept, worker_actor, gateway)
            self.assertIn("rework_context", contract)
            rctx = contract["rework_context"]
            self.assertIn("rework_evidence", rctx)
            self.assertIn("latest_validation_findings", rctx)
            self.assertEqual(
                rctx["latest_validation_findings"][0]["check_id"], "CONTRACT_ROUTE_ALIGNMENT"
            )
            self.assertIsNotNone(db.get(ReworkPlan, plan.id))

    def test_cli_worker_loop_parser(self) -> None:
        from multi_agent_sdlc.cli import build_parser

        args = build_parser().parse_args(["worker-loop", "--once", "--poll-seconds", "1.5"])
        self.assertEqual(args.command, "worker-loop")
        self.assertTrue(args.once)
        self.assertEqual(args.poll_seconds, 1.5)

    def test_operator_auth_me_reflects_session(self) -> None:
        with TestClient(app) as client:
            anon = client.get("/api/v1/operator/auth/me")
            self.assertEqual(anon.status_code, 200)
            self.assertFalse(anon.json()["authenticated"])

            created = client.post(
                "/api/v1/projects",
                json={"name": "Me Demo", "description": "Verify operator auth/me"},
            )
            admin_id = created.json()["identities"]["human_admin"]

            login = client.post(
                "/api/v1/operator/auth/login",
                json={"actor_id": admin_id, "api_key": "k" * 24},
            )
            self.assertEqual(login.status_code, 200)

            me = client.get("/api/v1/operator/auth/me")
            self.assertEqual(me.status_code, 200)
            self.assertTrue(me.json()["authenticated"])
            self.assertEqual(me.json()["actor_id"], admin_id)
            self.assertEqual(me.json()["role"], "human_admin")

            logout = client.post("/api/v1/operator/auth/logout")
            self.assertEqual(logout.status_code, 204)
            after = client.get("/api/v1/operator/auth/me")
            self.assertFalse(after.json()["authenticated"])
