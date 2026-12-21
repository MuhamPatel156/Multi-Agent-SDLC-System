"""Tests for the automated customer-project stage coordinator (autopilot)."""

from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import multi_agent_sdlc.autopilot as autopilot_mod
import multi_agent_sdlc.dispatcher as dispatcher_mod
import multi_agent_sdlc.worker as worker_mod
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import make_engine
from multi_agent_sdlc.domain.models import Approval, CustomerAccount, Project
from multi_agent_sdlc.domain.services import create_project, decide_approval, start_project


class AutopilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp_dir = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="sdlc-auto-"))
        root = Path(tmp_dir)
        self._db_url = f"sqlite:///{(root / 'auto.sqlite').as_posix()}"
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
                },
            )
        )
        get_settings.cache_clear()
        self._engine = make_engine(self._db_url)
        self._stack.callback(self._engine.dispose)
        Base.metadata.create_all(self._engine)
        self._session_local = sessionmaker(
            bind=self._engine, expire_on_commit=False, class_=Session
        )
        for mod in (autopilot_mod, dispatcher_mod, worker_mod):
            self._stack.enter_context(patch.object(mod, "SessionLocal", self._session_local))
            self._stack.enter_context(patch.object(mod, "engine", self._engine))

    def tearDown(self) -> None:
        self._stack.close()

    def test_autopilot_advances_customer_project_and_pauses_for_human_approval(self) -> None:
        with self._session_local() as db:
            cust = CustomerAccount(email="buyer@example.com", password_hash="x", status="ACTIVE")
            db.add(cust)
            db.flush()
            project, ids = create_project(db, "Autopilot Shop", "Build a football shirt shop")
            project.customer_account_id = cust.id
            start_project(db, project.id, ids["human_admin"])
            db.commit()
            pid = project.id
            admin_id = ids["human_admin"]

        # Drive dispatcher + worker-loop + autopilot until idle at DEPLOYMENT human gate.
        for _ in range(45):
            d = dispatcher_mod.run_once()
            w = worker_mod.run_all_once()
            a = autopilot_mod.run_once(run_sandbox=False)
            if d == 0 and w == 0 and a == 0:
                break

        with self._session_local() as db:
            proj = db.get(Project, pid)
            assert proj is not None
            # Pause at DEPLOYMENT awaiting human approval (never auto-approve).
            self.assertEqual(proj.current_stage, "DEPLOYMENT")
            self.assertEqual(proj.status, "ACTIVE")
            approval = db.scalar(
                select(Approval).where(
                    Approval.project_id == pid,
                    Approval.action_type == "PRODUCTION_DEPLOYMENT",
                )
            )
            assert approval is not None
            self.assertEqual(approval.status, "PENDING")
            decide_approval(
                db,
                approval.id,
                admin_id,
                "APPROVE",
                approval.target_version,
                "Human approved release",
            )
            db.commit()

        # Once human approves, autopilot finishes transition to RELEASE_READY.
        autopilot_mod.run_once(run_sandbox=False)
        with self._session_local() as db:
            proj = db.get(Project, pid)
            assert proj is not None
            self.assertEqual(proj.status, "RELEASE_READY")

    def test_autopilot_auto_rework_loop_is_bounded(self) -> None:
        from multi_agent_sdlc.domain.models import AuditEvent, Department, ReworkPlan, ValidationRun

        with self._session_local() as db:
            cust = CustomerAccount(email="loop@example.com", password_hash="x", status="ACTIVE")
            db.add(cust)
            db.flush()
            project, ids = create_project(db, "Loop Test", "Build a scalable storefront")
            project.customer_account_id = cust.id
            tasks = start_project(db, project.id, ids["human_admin"])
            for t in tasks:
                t.status = "MANAGER_ACCEPTED"
            req_dept = db.scalar(
                select(Department).where(
                    Department.project_id == project.id,
                    Department.department_code == "REQUIREMENTS",
                )
            )
            assert req_dept is not None
            db.add(
                ValidationRun(
                    department_id=req_dept.id,
                    validator_version="test",
                    status="FAIL",
                    input_versions={},
                    findings=[
                        {
                            "check_id": "development_api_route_coverage",
                            "severity": "MAJOR",
                            "status": "FAIL",
                            "description": "Missing /api/products route",
                        }
                    ],
                )
            )
            db.commit()
            pid = project.id

        with patch.dict(os.environ, {"MAX_AUTO_REWORK_ROUNDS": "1"}):
            get_settings.cache_clear()
            # Round 1: creates and authorizes a ReworkPlan automatically.
            self.assertEqual(autopilot_mod.run_once(run_sandbox=False), 1)
            with self._session_local() as db:
                plans = list(
                    db.scalars(select(ReworkPlan).where(ReworkPlan.project_id == pid)).all()
                )
                self.assertEqual(len(plans), 1)
                self.assertEqual(plans[0].status, "EXECUTING")
                # Simulate the rework plan failing and another FAIL validation.
                plans[0].status = "FAILED"
                req_dept = db.scalar(
                    select(Department).where(
                        Department.project_id == pid,
                        Department.department_code == "REQUIREMENTS",
                    )
                )
                assert req_dept is not None
                for t in tasks:
                    db_t = db.get(type(t), t.id)
                    if db_t:
                        db_t.status = "MANAGER_ACCEPTED"
                db.add(
                    ValidationRun(
                        department_id=req_dept.id,
                        validator_version="test",
                        status="FAIL",
                        input_versions={},
                        findings=[
                            {
                                "check_id": "still_failing",
                                "severity": "MAJOR",
                                "status": "FAIL",
                                "description": "Still failing",
                            }
                        ],
                    )
                )
                db.commit()

            # Round 2 exceeds max=1 -> must STOP cleanly and record exhausted event!
            self.assertEqual(autopilot_mod.run_once(run_sandbox=False), 0)
            with self._session_local() as db:
                exhausted = db.scalar(
                    select(AuditEvent).where(
                        AuditEvent.project_id == pid,
                        AuditEvent.action == "autopilot_auto_rework_exhausted",
                    )
                )
                self.assertIsNotNone(exhausted)
                plans = list(
                    db.scalars(select(ReworkPlan).where(ReworkPlan.project_id == pid)).all()
                )
                self.assertEqual(len(plans), 1)
