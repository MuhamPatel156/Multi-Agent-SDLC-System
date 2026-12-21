from __future__ import annotations

import os
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.domain import models  # noqa: F401


class ApiEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp_dir = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="sdlc-api-e2e-"))
        root = Path(tmp_dir)
        art_root = root / "artifacts"
        gen_root = root / "generated"
        art_root.mkdir(parents=True, exist_ok=True)
        gen_root.mkdir(parents=True, exist_ok=True)

        self._db_url = f"sqlite:///{(root / 'api.sqlite').as_posix()}"
        self._art_root = art_root
        self._gen_root = gen_root

        self._stack.callback(get_settings.cache_clear)
        self._stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "APP_ENV": "development",
                    "DATABASE_URL": self._db_url,
                    "ARTIFACT_ROOT": str(art_root),
                    "GENERATED_PROJECT_ROOT": str(gen_root),
                    "LLM_PROVIDER": "mock",
                    "EMERGENCY_STOP": "false",
                },
            )
        )
        get_settings.cache_clear()

        import multi_agent_sdlc.bootstrap as bootstrap_mod
        import multi_agent_sdlc.cli as cli_mod
        import multi_agent_sdlc.database.session as session_mod
        import multi_agent_sdlc.demo as demo_mod
        import multi_agent_sdlc.dispatcher as dispatcher_mod
        import multi_agent_sdlc.main as main_mod
        import multi_agent_sdlc.worker as worker_mod

        self._engine = session_mod.make_engine(self._db_url)
        self._stack.callback(self._engine.dispose)
        Base.metadata.create_all(self._engine)
        test_session_local = sessionmaker(bind=self._engine, expire_on_commit=False, class_=Session)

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
                self._stack.enter_context(patch.object(mod, "engine", self._engine))
            if hasattr(mod, "SessionLocal"):
                self._stack.enter_context(patch.object(mod, "SessionLocal", test_session_local))

        def _override_get_db() -> Iterator[Session]:
            with test_session_local() as session:
                yield session

        previous_overrides = dict(main_mod.app.dependency_overrides)

        def _restore_overrides() -> None:
            main_mod.app.dependency_overrides.clear()
            main_mod.app.dependency_overrides.update(previous_overrides)

        self._stack.callback(_restore_overrides)
        main_mod.app.dependency_overrides[session_mod.get_db] = _override_get_db

        self.app = main_mod.app
        self.dispatch_once = dispatcher_mod.run_once
        self.session_mod = session_mod
        self.main_mod = main_mod
        self.dispatcher_mod = dispatcher_mod

    def tearDown(self) -> None:
        self._stack.close()

    def test_runtime_is_isolated_to_temp_sqlite_and_temp_directories(self) -> None:
        settings = get_settings()
        self.assertEqual(self.session_mod.engine.url.drivername, "sqlite")
        self.assertEqual(str(self.session_mod.engine.url), self._db_url)
        self.assertIs(self.main_mod.engine, self._engine)
        self.assertIs(self.dispatcher_mod.engine, self._engine)
        self.assertEqual(settings.database_url, self._db_url)
        self.assertEqual(settings.artifact_root, self._art_root)
        self.assertEqual(settings.generated_project_root, self._gen_root)

    def test_http_mvs_from_project_creation_through_stage_transition(self) -> None:
        self.assertIs(self.session_mod.engine, self._engine)
        with TestClient(self.app) as client:
            health = client.get(
                "/health", headers={"X-Correlation-ID": "22222222-2222-4222-8222-222222222222"}
            )
            self.assertEqual(health.json()["status"], "ok")
            self.assertEqual(
                health.headers["X-Correlation-ID"], "22222222-2222-4222-8222-222222222222"
            )
            created = client.post(
                "/api/v1/projects",
                json={
                    "name": "HTTP MVS",
                    "description": "Track orders from submission through delivery",
                },
            )
            self.assertEqual(created.status_code, 201, created.text)
            data = created.json()
            project_id, ids = data["project"]["id"], data["identities"]
            gated_build = client.post(
                f"/api/v1/projects/{project_id}/build",
                headers={"X-Actor-Id": ids["human_admin"]},
            )
            self.assertEqual(gated_build.status_code, 409)
            status = client.get(
                f"/api/v1/projects/{project_id}/status", headers={"X-Actor-Id": ids["human_admin"]}
            )
            self.assertEqual(len(status.json()["departments"]), 6)
            self.assertEqual(
                client.post(
                    f"/api/v1/projects/{project_id}/start",
                    headers={"X-Actor-Id": ids["human_admin"]},
                ).status_code,
                200,
            )
            self.assertGreaterEqual(self.dispatch_once(), 2)
            tasks = client.get(
                f"/api/v1/projects/{project_id}/tasks", headers={"X-Actor-Id": ids["main_manager"]}
            ).json()
            self.assertEqual(len(tasks), 2)
            worker_tasks = client.get(
                f"/api/v1/projects/{project_id}/tasks", headers={"X-Actor-Id": ids["workers"][0]}
            ).json()
            self.assertEqual(len(worker_tasks), 1)
            denied = client.post(
                f"/api/v1/tasks/{tasks[0]['id']}/submit",
                headers={"X-Actor-Id": ids["workers"][1]},
                json={"summary": "attempt", "result": {}},
            )
            self.assertEqual(denied.status_code, 403)
            for task, worker in zip(tasks, ids["workers"], strict=True):
                submit = client.post(
                    f"/api/v1/tasks/{task['id']}/submit",
                    headers={"X-Actor-Id": worker},
                    json={
                        "summary": "Requirements drafted",
                        "result": {
                            "requirements": [
                                {
                                    "id": f"REQ-{task['id'][:4]}",
                                    "statement": "The user can verify the requested outcome",
                                    "source": "Project brief",
                                    "acceptance_criteria": ["A repeatable test proves the outcome"],
                                    "verification_method": "TEST",
                                }
                            ],
                            "evidence": [{"type": "source", "ref": "project.description"}],
                        },
                    },
                )
                self.assertEqual(submit.status_code, 201, submit.text)
                submissions = client.get(
                    f"/api/v1/tasks/{task['id']}/submissions",
                    headers={"X-Actor-Id": ids["requirements_manager"]},
                )
                self.assertEqual(submissions.status_code, 200, submissions.text)
                self.assertEqual(submissions.json()[0]["summary"], "Requirements drafted")
                self.assertTrue(submissions.json()[0]["result"]["requirements"])
                worker_denied = client.get(
                    f"/api/v1/tasks/{task['id']}/submissions", headers={"X-Actor-Id": worker}
                )
                self.assertEqual(worker_denied.status_code, 403)
                review = client.post(
                    f"/api/v1/tasks/{task['id']}/review",
                    headers={"X-Actor-Id": ids["requirements_manager"]},
                    json={"decision": "ACCEPT", "feedback": "Reviewed"},
                )
                self.assertEqual(review.status_code, 200, review.text)
            validation = client.post(
                f"/api/v1/projects/{project_id}/validate", headers={"X-Actor-Id": ids["validator"]}
            )
            self.assertEqual(validation.json()["status"], "PASS")
            transition = client.post(
                f"/api/v1/projects/{project_id}/transition",
                headers={"X-Actor-Id": ids["main_manager"]},
            )
            self.assertEqual(transition.json()["current_stage"], "PLANNING")
            planning_start = client.post(
                f"/api/v1/projects/{project_id}/departments/planning/start",
                headers={"X-Actor-Id": ids["planning_manager"]},
            )
            self.assertEqual(planning_start.status_code, 200, planning_start.text)
            self.assertEqual(len(planning_start.json()["tasks"]), 2)
            early_design = client.post(
                f"/api/v1/projects/{project_id}/departments/system-design/start",
                headers={"X-Actor-Id": ids["system_design_manager"]},
            )
            self.assertEqual(early_design.status_code, 409)
            early_development = client.post(
                f"/api/v1/projects/{project_id}/departments/development/start",
                headers={"X-Actor-Id": ids["development_manager"]},
            )
            self.assertEqual(early_development.status_code, 409)
            early_testing = client.post(
                f"/api/v1/projects/{project_id}/departments/testing/start",
                headers={"X-Actor-Id": ids["testing_manager"]},
            )
            self.assertEqual(early_testing.status_code, 409)
            early_deployment = client.post(
                f"/api/v1/projects/{project_id}/departments/deployment/start",
                headers={"X-Actor-Id": ids["deployment_manager"]},
            )
            self.assertEqual(early_deployment.status_code, 409)

            # Customer flow submits and tracks without actor IDs.
            landing = client.get("/")
            self.assertIn('id="auth-form"', landing.text)
            self.assertIn('id="new-project-form"', landing.text)
            self.assertIn("AETHER", landing.text)
            operator = client.get("/operator")
            self.assertIn("Operator Access", operator.text)
            anonymous_create = client.post(
                "/api/v1/customer/projects",
                json={
                    "name": "Private",
                    "requirements": "A sufficiently long customer product brief.",
                },
            )
            self.assertEqual(anonymous_create.status_code, 401)
            self.assertEqual(client.get("/api/v1/customer/projects").status_code, 401)
            cross_origin_registration = client.post(
                "/api/v1/customer/auth/register",
                headers={"Origin": "https://example.invalid"},
                json={"email": "blocked@example.com", "password": "A secure demo passphrase 42!"},
            )
            self.assertEqual(cross_origin_registration.status_code, 403)
            registration = client.post(
                "/api/v1/customer/auth/register",
                json={"email": "Customer@Example.com", "password": "A secure demo passphrase 42!"},
            )
            self.assertEqual(registration.status_code, 201, registration.text)
            self.assertEqual(registration.json()["customer"]["email"], "customer@example.com")
            self.assertTrue(client.cookies.get("sdlc_customer_session"))
            self.assertIn("httponly", registration.headers["set-cookie"].lower())
            self.assertIn("samesite=lax", registration.headers["set-cookie"].lower())
            me = client.get("/api/v1/customer/auth/me")
            self.assertEqual(me.status_code, 200)
            customer_created = client.post(
                "/api/v1/customer/projects",
                json={
                    "name": "Customer Portal Shop",
                    "requirements": (
                        "Build a football shirt shop with a searchable catalog, a shopping cart, "
                        "and a test checkout."
                    ),
                },
            )
            self.assertEqual(customer_created.status_code, 201, customer_created.text)
            customer_data = customer_created.json()
            self.assertEqual(
                set(customer_data), {"tracking_code", "name", "current_stage", "status"}
            )
            self.assertEqual(customer_data["current_stage"], "REQUIREMENTS")
            tracking = client.get(f"/api/v1/customer/projects/{customer_data['tracking_code']}")
            self.assertEqual(tracking.status_code, 200, tracking.text)
            self.assertNotIn("identities", tracking.json())
            self.assertEqual(len(tracking.json()["departments"]), 6)
            self.assertEqual(len(tracking.json()["current_work"]), 2)
            self.assertEqual(tracking.json()["current_work"][0]["status"], "ASSIGNED")
            listed = client.get("/api/v1/customer/projects")
            self.assertEqual(len(listed.json()["projects"]), 1)
            logout = client.post("/api/v1/customer/auth/logout")
            self.assertEqual(logout.status_code, 204)
            self.assertEqual(client.get("/api/v1/customer/auth/me").status_code, 401)
            self.assertEqual(
                client.get(
                    f"/api/v1/customer/projects/{customer_data['tracking_code']}"
                ).status_code,
                404,
            )
            bad_login = client.post(
                "/api/v1/customer/auth/login",
                json={"email": "customer@example.com", "password": "Incorrect password"},
            )
            self.assertEqual(bad_login.status_code, 401)
            login = client.post(
                "/api/v1/customer/auth/login",
                json={"email": "CUSTOMER@example.com", "password": "A secure demo passphrase 42!"},
            )
            self.assertEqual(login.status_code, 200, login.text)
            self.assertEqual(
                client.get(
                    f"/api/v1/customer/projects/{customer_data['tracking_code']}"
                ).status_code,
                200,
            )
            client.post(
                "/api/v1/customer/auth/logout",
            )
            other = client.post(
                "/api/v1/customer/auth/register",
                json={"email": "other@example.com", "password": "Another secure passphrase 42!"},
            )
            self.assertEqual(other.status_code, 201)
            self.assertEqual(
                client.get(
                    f"/api/v1/customer/projects/{customer_data['tracking_code']}"
                ).status_code,
                404,
            )


if __name__ == "__main__":
    unittest.main()
