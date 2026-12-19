"""Opt-in concurrency verification against an isolated PostgreSQL test database."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.domain import models  # noqa: F401
from multi_agent_sdlc.domain.models import Approval, Task, TaskAttempt
from multi_agent_sdlc.domain.services import (
    consume_approval,
    create_project,
    decide_approval,
    request_approval,
    start_project,
    submit_task,
)
from multi_agent_sdlc.orchestration.scheduler import claim_ready_tasks, recover_expired_leases

POSTGRES_TEST_URL = os.environ.get("SDLC_POSTGRES_TEST_URL")


@unittest.skipUnless(POSTGRES_TEST_URL, "Set SDLC_POSTGRES_TEST_URL to an isolated test database")
class PostgresSchedulerConcurrencyTests(unittest.TestCase):
    engine: Engine

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(POSTGRES_TEST_URL, pool_size=4, max_overflow=0)
        Base.metadata.create_all(cls.engine)
        # This database is dedicated to this opt-in test; expire leases from prior runs.
        with Session(cls.engine) as db:
            for attempt in db.scalars(select(TaskAttempt).where(TaskAttempt.status == "RUNNING")):
                attempt.status = "EXPIRED"
                attempt.completed_at = datetime.now(UTC)
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def test_concurrent_workers_observe_the_global_active_attempt_limit(self):
        settings = SimpleNamespace(
            emergency_stop=False,
            task_concurrency=1,
            task_max_attempts=3,
            task_lease_seconds=300,
        )
        with (
            patch("multi_agent_sdlc.domain.services.get_settings", return_value=settings),
            patch("multi_agent_sdlc.orchestration.scheduler.get_settings", return_value=settings),
        ):
            with Session(self.engine, expire_on_commit=False) as db:
                project, identities = create_project(
                    db, f"PostgreSQL scheduler test {uuid4()}", "Isolated concurrency check"
                )
                db.commit()
                tasks = start_project(db, project.id, identities["human_admin"])
                dispatch_pending(
                    db,
                    lambda kind, aggregate, payload, key: database_consumer(
                        db, kind, aggregate, payload, key
                    ),
                )
                db.commit()

            barrier = Barrier(2)

            def claim(worker_id: str) -> list[str]:
                with Session(self.engine, expire_on_commit=False) as db:
                    barrier.wait(timeout=10)
                    attempts = claim_ready_tasks(db, worker_id, limit=1)
                    db.commit()
                    return [attempt.task_id for attempt in attempts]

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(claim, worker_id) for worker_id in identities["workers"]]
                claimed = [task_id for future in futures for task_id in future.result(timeout=20)]

            with Session(self.engine) as db:
                active = list(
                    db.scalars(select(TaskAttempt).where(TaskAttempt.status == "RUNNING"))
                )

        self.assertEqual(len(claimed), 1)
        self.assertIn(claimed[0], {task.id for task in tasks})
        self.assertEqual(len(active), 1)

    def test_single_use_approval_has_only_one_concurrent_consumer(self):
        with Session(self.engine, expire_on_commit=False) as db:
            project, identities = create_project(
                db, f"PostgreSQL approval race {uuid4()}", "Single-use approval concurrency"
            )
            approval = request_approval(
                db,
                project.id,
                identities["main_manager"],
                "PRODUCTION_DEPLOYMENT",
                project.id,
                "validation-race-v1",
                identities["approver"],
                {},
            )
            decide_approval(
                db,
                approval.id,
                identities["approver"],
                "APPROVE",
                "validation-race-v1",
                "Approved for race test",
            )
            db.commit()
            approval_id = approval.id
            project_id = project.id
            main_manager_id = identities["main_manager"]

        barrier = Barrier(2)

        def consume() -> str:
            with Session(self.engine, expire_on_commit=False) as db:
                barrier.wait(timeout=10)
                try:
                    consume_approval(
                        db,
                        approval_id,
                        main_manager_id,
                        "PRODUCTION_DEPLOYMENT",
                        project_id,
                        "validation-race-v1",
                    )
                    db.commit()
                    return "CONSUMED"
                except PermissionError:
                    db.rollback()
                    return "REJECTED"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(consume) for _ in range(2)]
            outcomes = [future.result(timeout=20) for future in futures]

        self.assertCountEqual(outcomes, ["CONSUMED", "REJECTED"])
        with Session(self.engine) as db:
            approval_row = db.get(Approval, approval_id)
            self.assertIsNotNone(approval_row)
            self.assertEqual(approval_row.status, "CONSUMED")

    def test_expired_worker_submission_serializes_with_lease_recovery(self):
        settings = SimpleNamespace(
            emergency_stop=False,
            task_concurrency=10,
            task_max_attempts=3,
            task_lease_seconds=300,
        )
        with (
            patch("multi_agent_sdlc.domain.services.get_settings", return_value=settings),
            patch("multi_agent_sdlc.orchestration.scheduler.get_settings", return_value=settings),
        ):
            with Session(self.engine, expire_on_commit=False) as db:
                project, identities = create_project(
                    db, f"PostgreSQL submit lease race {uuid4()}", "Expired worker submission"
                )
                start_project(db, project.id, identities["human_admin"])
                dispatch_pending(
                    db,
                    lambda kind, aggregate, payload, key: database_consumer(
                        db, kind, aggregate, payload, key
                    ),
                )
                attempts = claim_ready_tasks(db, identities["workers"][0], limit=1)
                self.assertEqual(len(attempts), 1)
                attempt_id = attempts[0].id
                task_id = attempts[0].task_id
                task = db.get(Task, task_id)
                self.assertIsNotNone(task)
                expected_version = task.version
                attempt = db.get(TaskAttempt, attempt_id)
                self.assertIsNotNone(attempt)
                attempt.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
                db.commit()

            barrier = Barrier(2)

            def submit_expired_task() -> str:
                with Session(self.engine, expire_on_commit=False) as db:
                    barrier.wait(timeout=10)
                    try:
                        submit_task(
                            db,
                            task_id,
                            identities["workers"][0],
                            "Late worker result",
                            {"evidence": []},
                            expected_version=expected_version,
                        )
                        db.commit()
                        return "SUBMITTED"
                    except ValueError:
                        db.rollback()
                        return "REJECTED"

            def recover_expired_task() -> int:
                with Session(self.engine, expire_on_commit=False) as db:
                    barrier.wait(timeout=10)
                    recovered = recover_expired_leases(db)
                    db.commit()
                    return len(recovered)

            with ThreadPoolExecutor(max_workers=2) as executor:
                submit_future = executor.submit(submit_expired_task)
                recovery_future = executor.submit(recover_expired_task)
                submit_result = submit_future.result(timeout=20)
                recovered_count = recovery_future.result(timeout=20)

        self.assertEqual(submit_result, "REJECTED")
        self.assertEqual(recovered_count, 1)
        with Session(self.engine) as db:
            self.assertEqual(db.get(TaskAttempt, attempt_id).status, "EXPIRED")
            self.assertEqual(db.get(Task, task_id).status, "READY")

    def test_expired_lease_recovery_is_single_winner_across_processes(self):
        with Session(self.engine, expire_on_commit=False) as db:
            project, identities = create_project(
                db, f"PostgreSQL lease recovery race {uuid4()}", "Concurrent lease recovery"
            )
            tasks = start_project(db, project.id, identities["human_admin"])
            task = tasks[0]
            task.status = "IN_PROGRESS"
            task.attempt_count = 1
            attempt = TaskAttempt(
                task_id=task.id,
                attempt_number=1,
                status="RUNNING",
                lease_owner=identities["workers"][0],
                lease_expires_at=datetime.now(UTC) - timedelta(seconds=10),
            )
            db.add(attempt)
            db.flush()
            db.commit()
            attempt_id = attempt.id
            task_id = task.id

        barrier = Barrier(2)

        def recover() -> int:
            with Session(self.engine, expire_on_commit=False) as db:
                barrier.wait(timeout=10)
                recovered = recover_expired_leases(db)
                db.commit()
                return len(recovered)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(recover) for _ in range(2)]
            outcomes = [future.result(timeout=20) for future in futures]

        self.assertEqual(sum(outcomes), 1)
        with Session(self.engine) as db:
            self.assertEqual(db.get(TaskAttempt, attempt_id).status, "EXPIRED")
            self.assertEqual(db.get(Task, task_id).status, "READY")
