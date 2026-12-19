import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from multi_agent_sdlc.agents.base import BaseAgent
from multi_agent_sdlc.agents.contracts import WorkerResult
from multi_agent_sdlc.agents.graphs import build_judge_graph, build_worker_graph
from multi_agent_sdlc.agents.provider import MockProvider, OpenAIProvider
from multi_agent_sdlc.communication.contracts import MessageEnvelope, MessageType
from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.settings import Settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.domain.models import (
    Approval,
    ArtifactVersion,
    AuditEvent,
    Department,
    Message,
    OutboxEvent,
    ReworkPlanTask,
    Task,
    TaskAssignment,
)
from multi_agent_sdlc.domain.services import (
    add_dependency,
    answer_clarification,
    authorize_rework_plan,
    consume_approval,
    create_artifact_version,
    create_project,
    create_rework_plan,
    decide_approval,
    request_approval,
    request_clarification,
    review_judge_report,
    review_submission,
    start_deployment,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    submit_task,
    transition_stage,
    validate_deployment,
    validate_development,
    validate_planning,
    validate_requirements,
    validate_system_design,
    validate_testing,
)
from multi_agent_sdlc.orchestration.scheduler import claim_ready_tasks, recover_expired_leases
from multi_agent_sdlc.orchestration.state_transitions import transition_task
from multi_agent_sdlc.security.policy import Denied, authorize
from multi_agent_sdlc.security.tool_gateway import ToolGateway


class PlatformTests(unittest.TestCase):
    def test_openai_compatible_endpoint_uses_configured_base_url(self):
        provider = OpenAIProvider(
            "unit-test-key", "gpt-6-luna", "https://azure.example.test/openai/v1/"
        )
        request = provider._request(
            {"model": provider.model, "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(
            request.full_url,
            "https://azure.example.test/openai/v1/responses",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer unit-test-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["input"][0]["content"], "hi")
        self.assertEqual(payload["text"]["format"]["type"], "json_object")

    def test_gpt6_luna_refuses_default_openai_endpoint(self):
        with self.assertRaisesRegex(ValueError, "OPENAI_ENDPOINT is required"):
            OpenAIProvider("unit-test-key", "gpt-6-luna")

    def test_azure_openai_uses_v1_bearer_key_header(self):
        provider = OpenAIProvider(
            "unit-test-key", "gpt-6-luna", "https://my-resource.openai.azure.com/openai/v1"
        )
        request = provider._request(
            {"model": provider.model, "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer unit-test-key")

    def test_responses_api_text_is_extracted_without_network(self):
        payload = {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"ok":true}'}],
                }
            ]
        }
        self.assertEqual(OpenAIProvider._response_text(payload), '{"ok":true}')

    def setUp(self):
        self.provider_settings_patch = patch(
            "multi_agent_sdlc.core.settings.get_settings",
            return_value=Settings(llm_provider="mock"),
        )
        self.provider_settings_patch.start()
        self.artifacts = tempfile.TemporaryDirectory(prefix="sdlc-artifacts-")
        self.settings_patch = patch(
            "multi_agent_sdlc.domain.services.get_settings",
            return_value=Settings(artifact_root=Path(self.artifacts.name)),
        )
        self.settings_patch.start()
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.project, self.ids = create_project(self.db, "Test Project", "Track requirements")
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.settings_patch.stop()
        self.provider_settings_patch.stop()
        self.artifacts.cleanup()

    def start(self):
        tasks = start_project(self.db, self.project.id, self.ids["human_admin"])
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        return tasks

    def complete(self, task, worker, *, good=True):
        result = {
            "requirements": [
                {
                    "id": "REQ-002" if "traceability" in task.title.lower() else "REQ-001",
                    "statement": "A testable behavior",
                    "source": "Project brief" if good else "",
                    "acceptance_criteria": ["repeatable test"],
                    "verification_method": "TEST",
                }
            ],
            "evidence": [{"type": "source", "ref": "project.description"}],
        }
        sub = submit_task(self.db, task.id, worker, "Done", result)
        self.db.commit()
        review_submission(self.db, sub.id, self.ids["requirements_manager"], "ACCEPT")
        self.db.commit()

    def test_project_has_all_departments_and_only_first_active(self):
        rows = list(
            self.db.scalars(select(Department).where(Department.project_id == self.project.id))
        )
        self.assertEqual(len(rows), 6)
        self.assertEqual(
            [d.department_code for d in rows if d.status == "ACTIVE"], ["REQUIREMENTS"]
        )

    def test_gate_blocks_transition_until_independent_validation_passes(self):
        tasks = self.start()
        with self.assertRaises(ValueError):
            transition_stage(self.db, self.project.id, self.ids["main_manager"])
        for task, worker in zip(tasks, self.ids["workers"], strict=True):
            self.complete(task, worker)
        run = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(run.status, "PASS")
        self.assertTrue(run.input_versions)
        self.assertTrue(all(len(version_id) == 36 for version_id in run.input_versions))
        self.assertEqual(
            transition_stage(self.db, self.project.id, self.ids["main_manager"]).current_stage,
            "PLANNING",
        )

    def test_planning_department_runs_and_passes_its_own_gates(self):
        with self.assertRaisesRegex(ValueError, "only start after"):
            start_planning(self.db, self.project.id, self.ids["planning_manager"])
        requirements_tasks = self.start()
        for task, worker in zip(requirements_tasks, self.ids["workers"], strict=True):
            self.complete(task, worker)
        validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        transition_stage(self.db, self.project.id, self.ids["main_manager"])
        self.db.commit()

        started = start_planning(self.db, self.project.id, self.ids["planning_manager"])
        tasks = started["tasks"]
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        provider = MockProvider()
        for task, worker_id in zip(tasks, started["worker_ids"], strict=True):
            output = build_worker_graph(provider).invoke(
                {
                    "task": {
                        "id": task.id,
                        "title": task.title,
                        "objective": task.objective,
                        "department_code": "PLANNING",
                    }
                },
                config={"configurable": {"thread_id": task.id}},
            )
            self.assertTrue(output["valid"], output.get("errors"))
            result = output["result"]
            submission = submit_task(self.db, task.id, worker_id, "Planning prepared", result)
            self.db.commit()
            review_submission(
                self.db, submission.id, started["manager_id"], "ACCEPT", "Planning reviewed"
            )
            self.db.commit()

        validation = validate_planning(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(validation.status, "PASS")
        self.assertTrue(validation.input_versions)
        self.assertEqual(
            transition_stage(self.db, self.project.id, self.ids["main_manager"]).current_stage,
            "SYSTEM_DESIGN",
        )
        self.db.commit()
        design = start_system_design(self.db, self.project.id, self.ids["system_design_manager"])
        self.assertEqual(len(design["tasks"]), 3)
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        for task, worker_id in zip(design["tasks"], design["worker_ids"], strict=True):
            output = build_worker_graph(provider).invoke(
                {
                    "task": {
                        "id": task.id,
                        "title": task.title,
                        "objective": task.objective,
                        "department_code": "SYSTEM_DESIGN",
                    }
                },
                config={"configurable": {"thread_id": task.id}},
            )
            self.assertTrue(output["valid"], output.get("errors"))
            submission = submit_task(
                self.db, task.id, worker_id, "System design prepared", output["result"]
            )
            self.db.commit()
            review_submission(
                self.db, submission.id, design["manager_id"], "ACCEPT", "Design reviewed"
            )
            self.db.commit()
        design_validation = validate_system_design(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(design_validation.status, "PASS")
        self.assertTrue(design_validation.input_versions)
        self.assertEqual(
            transition_stage(self.db, self.project.id, self.ids["main_manager"]).current_stage,
            "DEVELOPMENT",
        )
        self.db.commit()

        development = start_development(self.db, self.project.id, self.ids["development_manager"])
        self.assertEqual(len(development["tasks"]), 5)
        self.assertEqual(len(development["worker_ids"]), 5)
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        for task, worker_id in zip(development["tasks"], development["worker_ids"], strict=True):
            output = build_worker_graph(provider).invoke(
                {
                    "task": {
                        "id": task.id,
                        "title": task.title,
                        "objective": task.objective,
                        "department_code": "DEVELOPMENT",
                    }
                },
                config={"configurable": {"thread_id": task.id}},
            )
            self.assertTrue(output["valid"], output.get("errors"))
            submission = submit_task(
                self.db,
                task.id,
                worker_id,
                "Development proposal prepared",
                output["result"],
            )
            self.db.commit()
            review_submission(
                self.db,
                submission.id,
                development["manager_id"],
                "ACCEPT",
                "Proposal reviewed; executable tests remain for Testing stage.",
            )
            self.db.commit()

        development_validation = validate_development(
            self.db, self.project.id, self.ids["validator"]
        )
        self.db.commit()
        self.assertEqual(development_validation.status, "PASS")
        self.assertEqual(len(development_validation.input_versions), 5)
        from multi_agent_sdlc.main import post_build_project

        with (
            tempfile.TemporaryDirectory() as build_root,
            patch(
                "multi_agent_sdlc.main.get_settings",
                return_value=SimpleNamespace(generated_project_root=Path(build_root)),
            ),
        ):
            build = post_build_project(self.project.id, self.ids["main_manager"], self.db)
            self.assertEqual(len(build["files"]), 9)
            self.assertTrue((Path(build["directory"]) / "index.html").is_file())
            self.assertTrue((Path(build["directory"]) / "backend" / "main.py").is_file())
        self.assertEqual(
            transition_stage(self.db, self.project.id, self.ids["main_manager"]).current_stage,
            "TESTING",
        )
        self.db.commit()
        testing = start_testing(self.db, self.project.id, self.ids["testing_manager"])
        self.assertEqual(len(testing["tasks"]), 4)
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        for task, worker_id in zip(testing["tasks"], testing["worker_ids"], strict=True):
            output = build_worker_graph(provider).invoke(
                {
                    "task": {
                        "id": task.id,
                        "title": task.title,
                        "objective": task.objective,
                        "department_code": "TESTING",
                    }
                },
                config={"configurable": {"thread_id": task.id}},
            )
            self.assertTrue(output["valid"], output.get("errors"))
            self.assertEqual(output["result"]["execution_status"], "NOT_RUN")
            submission = submit_task(
                self.db,
                task.id,
                worker_id,
                "Traceable test plan prepared",
                output["result"],
            )
            self.db.commit()
            review_submission(
                self.db,
                submission.id,
                testing["manager_id"],
                "ACCEPT",
                "Test plan reviewed; product test execution is not part of mock mode.",
            )
            self.db.commit()
        testing_validation = validate_testing(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(testing_validation.status, "PASS")
        self.assertTrue(
            any(
                finding["check_id"] == "product_test_execution" and finding["status"] == "NOT_RUN"
                for finding in testing_validation.findings
            )
        )
        self.assertEqual(
            transition_stage(self.db, self.project.id, self.ids["main_manager"]).current_stage,
            "DEPLOYMENT",
        )
        self.db.commit()
        deployment = start_deployment(self.db, self.project.id, self.ids["deployment_manager"])
        self.assertEqual(len(deployment["tasks"]), 2)
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        for task, worker_id in zip(deployment["tasks"], deployment["worker_ids"], strict=True):
            output = build_worker_graph(provider).invoke(
                {
                    "task": {
                        "id": task.id,
                        "title": task.title,
                        "objective": task.objective,
                        "department_code": "DEPLOYMENT",
                    }
                },
                config={"configurable": {"thread_id": task.id}},
            )
            self.assertTrue(output["valid"], output.get("errors"))
            self.assertEqual(output["result"]["execution_status"], "NOT_RUN")
            submission = submit_task(
                self.db,
                task.id,
                worker_id,
                "Release-readiness plan prepared",
                output["result"],
            )
            self.db.commit()
            review_submission(
                self.db,
                submission.id,
                deployment["manager_id"],
                "ACCEPT",
                "Plan reviewed; no production release was executed.",
            )
            self.db.commit()
        deployment_validation = validate_deployment(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(deployment_validation.status, "PASS")
        self.assertTrue(
            any(
                finding["check_id"] == "deployment_execution" and finding["status"] == "NOT_RUN"
                for finding in deployment_validation.findings
            )
        )
        approval = request_approval(
            self.db,
            self.project.id,
            self.ids["main_manager"],
            "PRODUCTION_DEPLOYMENT",
            self.project.id,
            deployment_validation.id,
            self.ids["approver"],
            {"validation_id": deployment_validation.id},
        )
        self.db.commit()
        decide_approval(
            self.db,
            approval.id,
            self.ids["approver"],
            "APPROVE",
            deployment_validation.id,
            "Approved release readiness gate",
        )
        self.db.commit()
        completed = transition_stage(self.db, self.project.id, self.ids["main_manager"])
        self.db.commit()
        self.assertEqual(completed.current_stage, "DEPLOYMENT")
        self.assertEqual(completed.status, "RELEASE_READY")
        self.assertEqual(self.db.get(Approval, approval.id).status, "CONSUMED")

    def test_development_validation_rejects_out_of_scope_proposal_paths(self):
        department = self.db.scalar(
            select(Department).where(
                Department.project_id == self.project.id,
                Department.department_code == "DEVELOPMENT",
            )
        )
        self.project.current_stage = "DEVELOPMENT"
        department.status = "ACTIVE"
        started = start_development(self.db, self.project.id, self.ids["development_manager"])
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        result = MockProvider().generate_development(
            self.project.description, started["tasks"][0].title
        )
        result["proposed_changes"][0]["path"] = "../outside-workspace.py"
        submission = submit_task(
            self.db,
            started["tasks"][0].id,
            started["worker_ids"][0],
            "Unsafe path test case",
            result,
        )
        self.db.commit()
        review_submission(
            self.db,
            submission.id,
            started["manager_id"],
            "ACCEPT",
            "Validation remains independent of manager review.",
        )
        self.db.commit()
        validation = validate_development(self.db, self.project.id, self.ids["validator"])
        self.assertEqual(validation.status, "FAIL")
        self.assertTrue(
            any(finding["check_id"] == "proposal_path_scope" for finding in validation.findings)
        )

    def test_major_validation_failure_blocks_main_manager_transition(self):
        tasks = self.start()
        sub = submit_task(
            self.db,
            tasks[0].id,
            self.ids["workers"][0],
            "Bad draft",
            {
                "requirements": [
                    {
                        "id": "REQ-1",
                        "statement": "A testable statement",
                        "acceptance_criteria": ["test"],
                    }
                ]
            },
        )
        self.db.commit()
        review_submission(
            self.db, sub.id, self.ids["requirements_manager"], "ACCEPT", "Manager accepted"
        )
        self.db.commit()
        self.complete(tasks[1], self.ids["workers"][1])
        run = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(run.status, "FAIL")
        self.assertTrue(any(item["severity"] == "MAJOR" for item in run.findings))
        with self.assertRaises(ValueError):
            transition_stage(self.db, self.project.id, self.ids["main_manager"])

    def test_source_traceability_failure_blocks_stage_transition(self):
        tasks = self.start()
        result = {
            "requirements": [
                {
                    "id": "REQ-TRACE-1",
                    "statement": "The project exposes a traceable behavior",
                    "source": "Project brief",
                    "acceptance_criteria": ["A repeatable test proves the behavior"],
                    "verification_method": "TEST",
                }
            ],
            "evidence": [{"type": "artifact", "ref": "draft/version-1"}],
        }
        sub = submit_task(self.db, tasks[0].id, self.ids["workers"][0], "Draft", result)
        self.db.commit()
        review_submission(self.db, sub.id, self.ids["requirements_manager"], "ACCEPT")
        self.db.commit()
        self.complete(tasks[1], self.ids["workers"][1])

        run = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(run.status, "FAIL")
        self.assertIn("source_traceability", {finding["check_id"] for finding in run.findings})
        with self.assertRaises(ValueError):
            transition_stage(self.db, self.project.id, self.ids["main_manager"])

    def test_requirement_contract_requires_verification_method(self):
        with self.assertRaises(ValidationError):
            WorkerResult.model_validate(
                {
                    "requirements": [
                        {
                            "id": "REQ-TEST-1",
                            "statement": "A testable requirement with evidence",
                            "source": "Project brief",
                            "acceptance_criteria": ["A repeatable test proves the outcome"],
                        }
                    ],
                    "evidence": [{"type": "source", "ref": "project.description"}],
                }
            )

    def test_validator_rejects_accepted_task_without_submission_history(self):
        tasks = self.start()
        for status in ("IN_PROGRESS", "SUBMITTED", "UNDER_REVIEW", "MANAGER_ACCEPTED"):
            transition_task(tasks[0], status)
        self.db.commit()
        self.complete(tasks[1], self.ids["workers"][1])

        run = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(run.status, "FAIL")
        self.assertIn("submission_required", {finding["check_id"] for finding in run.findings})

    def test_worker_scope_denies_other_workers_and_audits(self):
        tasks = self.start()
        with self.assertRaises(Denied):
            authorize(self.db, self.ids["workers"][0], "submit", task_id=tasks[1].id)
        self.db.commit()
        denied = self.db.scalar(select(AuditEvent).where(AuditEvent.decision == "DENY"))
        self.assertIsNotNone(denied)

    def test_worker_cannot_review_or_accept_own_submission(self):
        task = self.start()[0]
        submission = submit_task(
            self.db,
            task.id,
            self.ids["workers"][0],
            "My submission",
            {
                "requirements": [
                    {
                        "id": "REQ-SELF-1",
                        "statement": "The worker submits a testable requirement",
                        "source": "Project brief",
                        "acceptance_criteria": ["A repeatable test checks the result"],
                        "verification_method": "TEST",
                    }
                ],
                "evidence": [{"type": "source", "ref": "project.description"}],
            },
        )
        self.db.commit()

        with self.assertRaises(Denied):
            review_submission(self.db, submission.id, self.ids["workers"][0], "ACCEPT")
        self.db.commit()
        self.assertEqual(task.status, "UNDER_REVIEW")
        self.assertEqual(
            self.db.scalar(select(AuditEvent).where(AuditEvent.decision == "DENY")).action,
            "review",
        )

    def test_cross_project_transition_denied_and_audited(self):
        other, _ = create_project(self.db, "Other Project", "No cross project access")
        self.db.commit()
        with self.assertRaises(Denied):
            authorize(self.db, self.ids["main_manager"], "transition", other.id)
        self.db.commit()
        self.assertIsNotNone(
            self.db.scalar(
                select(AuditEvent).where(
                    AuditEvent.decision == "DENY", AuditEvent.resource_id == other.id
                )
            )
        )

    def test_tool_gateway_only_invokes_registered_authorized_tools(self):
        tasks = self.start()
        gateway = ToolGateway()
        gateway.register(
            "read_task_summary", {"requirements_worker_analyst"}, lambda summary: summary
        )
        self.assertEqual(
            gateway.invoke(
                self.db,
                self.ids["workers"][0],
                "read_task_summary",
                project_id=self.project.id,
                task_id=tasks[0].id,
                summary="authorized",
            ),
            "authorized",
        )
        with self.assertRaises(PermissionError):
            gateway.invoke(
                self.db,
                self.ids["workers"][0],
                "run_shell",
                project_id=self.project.id,
                command="whoami",
            )

    def test_high_impact_approval_is_scoped_expires_and_is_single_use(self):
        approval = request_approval(
            self.db,
            self.project.id,
            self.ids["human_admin"],
            "PRODUCTION_DEPLOYMENT",
            "release-7",
            "sha256:abc",
            self.ids["approver"],
            {"environment": "prod"},
        )
        self.db.commit()
        with self.assertRaises(ValueError):
            decide_approval(
                self.db, approval.id, self.ids["approver"], "APPROVE", "sha256:other", "wrong"
            )
        self.db.rollback()
        decide_approval(
            self.db, approval.id, self.ids["approver"], "APPROVE", "sha256:abc", "approved"
        )
        self.db.commit()
        with self.assertRaises(PermissionError):
            consume_approval(
                self.db,
                approval.id,
                self.ids["main_manager"],
                "PRODUCTION_DEPLOYMENT",
                "release-8",
                "sha256:abc",
            )
        consume_approval(
            self.db,
            approval.id,
            self.ids["main_manager"],
            "PRODUCTION_DEPLOYMENT",
            "release-7",
            "sha256:abc",
        )
        self.db.commit()
        with self.assertRaises(PermissionError):
            consume_approval(
                self.db,
                approval.id,
                self.ids["main_manager"],
                "PRODUCTION_DEPLOYMENT",
                "release-7",
                "sha256:abc",
            )
        expired = request_approval(
            self.db,
            self.project.id,
            self.ids["human_admin"],
            "DESTRUCTIVE_DATABASE_CHANGE",
            "db-migration",
            "v2",
            self.ids["approver"],
            {},
        )
        expired.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        self.db.commit()
        with self.assertRaises(ValueError):
            decide_approval(self.db, expired.id, self.ids["approver"], "APPROVE", "v2", "late")
        self.db.commit()
        self.assertEqual(expired.status, "EXPIRED")

    def test_revision_attempt_history_and_critical_gate(self):
        tasks = self.start()
        sub = submit_task(
            self.db,
            tasks[0].id,
            self.ids["workers"][0],
            "bad",
            {
                "requirements": [
                    {"id": "REQ-1", "statement": "Missing source", "acceptance_criteria": ["test"]}
                ]
            },
        )
        self.db.commit()
        review_submission(
            self.db, sub.id, self.ids["requirements_manager"], "REVISE", "Needs source"
        )
        self.db.commit()
        valid = submit_task(
            self.db,
            tasks[0].id,
            self.ids["workers"][0],
            "fixed",
            {
                "requirements": [
                    {
                        "id": "REQ-1",
                        "statement": "Ready requirement statement",
                        "source": "brief",
                        "acceptance_criteria": ["test"],
                        "verification_method": "TEST",
                    }
                ],
                "evidence": [{"type": "source", "ref": "project.description"}],
            },
        )
        self.db.commit()
        self.assertEqual(self.db.get(Task, tasks[0].id).attempt_count, 2)
        self.assertNotEqual(valid.attempt_id, sub.attempt_id)
        review_submission(self.db, valid.id, self.ids["requirements_manager"], "ACCEPT")
        self.db.commit()
        self.complete(tasks[1], self.ids["workers"][1])
        run = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(run.status, "PASS")

    def test_stale_artifact_parent_is_rejected(self):
        a, v1 = create_artifact_version(
            self.db, self.project.id, self.ids["human_admin"], "brief", "requirements", "draft"
        )
        self.db.commit()
        _, v2 = create_artifact_version(
            self.db,
            self.project.id,
            self.ids["human_admin"],
            "brief",
            "requirements",
            "revised",
            a.id,
            v1.id,
        )
        self.db.commit()
        with self.assertRaises(ValueError):
            create_artifact_version(
                self.db,
                self.project.id,
                self.ids["human_admin"],
                "brief",
                "requirements",
                "stale",
                a.id,
                v1.id,
            )

    def test_worker_artifact_is_task_scoped_and_manager_approval_sets_version(self):
        tasks = self.start()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "multi_agent_sdlc.domain.services.get_settings",
                return_value=SimpleNamespace(artifact_root=Path(directory)),
            ),
        ):
            artifact, version = create_artifact_version(
                self.db,
                self.project.id,
                self.ids["workers"][0],
                "reqs.md",
                "requirements",
                "# Requirements\n",
                task_id=tasks[0].id,
            )
            self.db.commit()
            submission = submit_task(
                self.db,
                tasks[0].id,
                self.ids["workers"][0],
                "Draft ready",
                {
                    "requirements": [
                        {
                            "id": "REQ-100",
                            "statement": "A testable result",
                            "source": "brief",
                            "acceptance_criteria": ["passes a test"],
                            "verification_method": "TEST",
                        }
                    ],
                    "evidence": [{"type": "source", "ref": "project.description"}],
                },
                [version.id],
            )
            self.db.commit()
            review_submission(self.db, submission.id, self.ids["requirements_manager"], "ACCEPT")
            self.db.commit()
            self.assertEqual(self.db.get(ArtifactVersion, version.id).status, "APPROVED")

    def test_dependency_cycle_rejected_and_waiting_task_not_claimed(self):
        tasks = self.start()
        add_dependency(self.db, tasks[1].id, tasks[0].id)
        self.db.commit()
        with self.assertRaises(ValueError):
            add_dependency(self.db, tasks[0].id, tasks[1].id)
        worker = self.ids["workers"][1]
        claims = claim_ready_tasks(self.db, worker)
        self.assertEqual(claims, [])
        self.assertEqual(tasks[1].status, "WAITING_DEPENDENCIES")

    def test_rework_plan_requires_main_manager_and_waits_for_dependency(self):
        tasks = self.start()
        plan = create_rework_plan(
            self.db,
            self.project.id,
            self.ids["requirements_manager"],
            [t.id for t in tasks],
            {tasks[1].id: [tasks[0].id]},
            evidence=[{"ref": "evidence-1"}],
        )
        self.db.commit()
        self.assertEqual(plan.status, "HUMAN_REVIEW_REQUIRED")
        review_judge_report(
            self.db, plan.id, self.ids["human_admin"], "APPROVE", "Reviewed evidence"
        )
        self.db.commit()
        with self.assertRaises(PermissionError):
            authorize_rework_plan(self.db, plan.id, self.ids["human_admin"])
        authorize_rework_plan(self.db, plan.id, self.ids["main_manager"])
        self.db.commit()
        states = list(
            self.db.scalars(select(ReworkPlanTask).where(ReworkPlanTask.rework_plan_id == plan.id))
        )
        self.assertEqual(sorted(x.status for x in states), ["READY", "WAITING"])

    def test_rework_coordinator_runs_dependency_dag_and_revalidates(self):
        tasks = self.start()
        for task, worker in zip(tasks, self.ids["workers"], strict=True):
            self.complete(task, worker)
        plan = create_rework_plan(
            self.db,
            self.project.id,
            self.ids["requirements_manager"],
            [t.id for t in tasks],
            {tasks[1].id: [tasks[0].id]},
            evidence=[{"ref": "approved-test-report"}],
        )
        report = plan.judge_report
        evidence_kinds = {item["kind"] for item in report["evidence_refs"] if "kind" in item}
        self.assertEqual(report["responsibility"], "INCONCLUSIVE")
        self.assertTrue(report["human_review_required"])
        self.assertIn("submission", evidence_kinds)
        self.assertIn("review", evidence_kinds)
        self.assertIn("artifact_version", evidence_kinds)
        self.assertNotIn("result", {key for item in report["evidence_refs"] for key in item})
        self.db.commit()
        review_judge_report(self.db, plan.id, self.ids["human_admin"], "APPROVE", "Reviewed")
        self.db.commit()
        authorize_rework_plan(self.db, plan.id, self.ids["main_manager"])
        self.db.commit()
        self.assertEqual(tasks[1].status, "WAITING_DEPENDENCIES")
        first_attempt = claim_ready_tasks(self.db, self.ids["workers"][0], limit=1)
        self.db.commit()
        self.assertEqual(first_attempt[0].task_id, tasks[0].id)
        self.complete(tasks[0], self.ids["workers"][0])
        self.assertEqual(tasks[1].status, "READY")
        second_attempt = claim_ready_tasks(self.db, self.ids["workers"][1], limit=1)
        self.db.commit()
        self.assertEqual(second_attempt[0].task_id, tasks[1].id)
        self.complete(tasks[1], self.ids["workers"][1])
        self.assertEqual(plan.status, "INTEGRATION")
        report = validate_requirements(self.db, self.project.id, self.ids["validator"])
        self.db.commit()
        self.assertEqual(report.status, "PASS")
        self.assertEqual(plan.status, "CLOSED")

    def test_clarification_message_blocks_then_resumes_task(self):
        tasks = self.start()
        message = request_clarification(
            self.db, tasks[0].id, self.ids["workers"][0], "Which source applies?"
        )
        self.db.commit()
        self.assertEqual(message.message_type, "CLARIFICATION_REQUEST")
        self.assertEqual(tasks[0].status, "BLOCKED")
        response = answer_clarification(
            self.db, tasks[0].id, self.ids["requirements_manager"], "Project brief"
        )
        self.db.commit()
        self.assertEqual(response.message_type, "PROGRESS_UPDATE")
        self.assertEqual(tasks[0].status, "IN_PROGRESS")

    def test_mock_worker_and_judge_graphs_and_message_contract(self):
        task = {"id": "t", "title": "traceability", "objective": "Track a requirement"}
        result = build_worker_graph().invoke(
            {"task": task}, config={"configurable": {"thread_id": "worker-test"}}
        )
        self.assertTrue(result["valid"])
        judged = build_judge_graph().invoke(
            {"evidence": [{"ref": "test"}], "dependencies": {"a": [], "b": ["a"]}}
        )
        self.assertEqual(judged["report"]["strategy"], "SEQUENTIAL")
        self.assertTrue(judged["report"]["human_review_required"])
        parallel = build_judge_graph().invoke(
            {"evidence": [], "dependencies": {"a": [], "b": [], "c": []}}
        )
        self.assertEqual(parallel["report"]["strategy"], "PARALLEL")
        hybrid = build_judge_graph().invoke(
            {
                "evidence": [],
                "dependencies": {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]},
            }
        )
        self.assertEqual(hybrid["report"]["strategy"], "HYBRID")
        self.assertTrue(judged["report"]["analysis_summary"])
        envelope = MessageEnvelope(
            project_id=self.project.id,
            sender_id=self.ids["main_manager"],
            receiver_id=self.ids["requirements_manager"],
            correlation_id=self.project.id,
            message_type=MessageType.TASK_ASSIGNMENT,
            payload={"task_id": "x"},
        )
        self.assertEqual(envelope.schema_version, "1.0")

    def test_task_claim_is_unique_and_expired_lease_recovers(self):
        self.start()
        worker = self.ids["workers"][0]
        first = claim_ready_tasks(self.db, worker, limit=1)
        self.db.commit()
        self.assertEqual(len(first), 1)
        self.assertEqual(claim_ready_tasks(self.db, worker, limit=1), [])
        self.db.commit()
        second = claim_ready_tasks(self.db, self.ids["workers"][1], limit=1)
        self.db.commit()
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0].task_id, second[0].task_id)
        first[0].lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        self.db.commit()
        recovered = recover_expired_leases(self.db)
        self.db.commit()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].status, "EXPIRED")
        retry = claim_ready_tasks(self.db, worker, limit=1)
        self.db.commit()
        self.assertEqual(retry[0].attempt_number, 2)

    def test_global_scheduler_concurrency_cap(self):
        self.start()
        constrained = SimpleNamespace(
            task_concurrency=1, task_max_attempts=3, task_lease_seconds=300
        )
        with patch(
            "multi_agent_sdlc.orchestration.scheduler.get_settings", return_value=constrained
        ):
            claimed = claim_ready_tasks(self.db, self.ids["workers"][0], limit=1)
            self.db.commit()
            blocked = claim_ready_tasks(self.db, self.ids["workers"][1], limit=1)
            self.db.commit()
        self.assertEqual(len(claimed), 1)
        self.assertEqual(blocked, [])

    def test_postgres_claim_path_requests_transaction_advisory_lock(self):
        self.start()
        original_get_bind = self.db.get_bind
        original_execute = self.db.execute
        bind_calls = 0
        lock_queries = []

        def get_bind(*args, **kwargs):
            nonlocal bind_calls
            bind_calls += 1
            if bind_calls == 1:
                return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
            return original_get_bind(*args, **kwargs)

        def execute(statement, *args, **kwargs):
            if "pg_advisory_xact_lock" in str(statement):
                lock_queries.append(str(statement))
                return None
            return original_execute(statement, *args, **kwargs)

        with (
            patch.object(self.db, "get_bind", side_effect=get_bind),
            patch.object(self.db, "execute", side_effect=execute),
        ):
            claimed = claim_ready_tasks(self.db, self.ids["workers"][0], limit=1)
        self.db.commit()

        self.assertEqual(len(claimed), 1)
        self.assertEqual(len(lock_queries), 1)

    def test_outbox_releases_validated_task_assignment_before_worker_claim(self):
        tasks = start_project(self.db, self.project.id, self.ids["human_admin"])
        self.db.commit()
        self.assertEqual(claim_ready_tasks(self.db, self.ids["workers"][0]), [])
        self.db.commit()
        assignment = self.db.scalar(
            select(TaskAssignment).where(TaskAssignment.task_id == tasks[0].id)
        )
        message = self.db.scalar(select(Message).where(Message.message_type == "TASK_ASSIGNMENT"))
        self.assertEqual(assignment.delivery_status, "QUEUED")
        self.assertEqual(message.delivery_status, "QUEUED")
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        self.assertEqual(assignment.delivery_status, "DELIVERED")
        self.assertEqual(message.delivery_status, "DELIVERED")
        self.assertEqual(len(claim_ready_tasks(self.db, self.ids["workers"][0], limit=1)), 1)

    def test_outbox_delivery_is_idempotent_and_audit_rows_are_immutable(self):
        event = OutboxEvent(
            event_type="EXAMPLE",
            aggregate_id=self.project.id,
            idempotency_key="event-once",
            payload={"ok": True},
        )
        self.db.add(event)
        self.db.commit()
        seen = []

        def handler(*args):
            seen.append(args[-1])

        self.assertEqual(dispatch_pending(self.db, handler), 2)
        self.db.commit()
        self.assertEqual(dispatch_pending(self.db, handler), 0)
        self.db.commit()
        self.assertIn("event-once", seen)
        audit = AuditEvent(
            actor_id=self.ids["human_admin"],
            action="test",
            resource_type="project",
            resource_id=self.project.id,
            decision="ALLOW",
        )
        self.db.add(audit)
        self.db.commit()
        audit.reason = "tampered"
        with self.assertRaises(PermissionError):
            self.db.commit()
        self.db.rollback()

    def test_emergency_stop_blocks_new_work(self):
        with patch(
            "multi_agent_sdlc.domain.services.get_settings",
            return_value=SimpleNamespace(emergency_stop=True),
        ):
            with self.assertRaises(PermissionError):
                start_project(self.db, self.project.id, self.ids["human_admin"])

    def test_deployment_validation_blocks_secrets_and_missing_human_approval(self):
        department = self.db.scalar(
            select(Department).where(
                Department.project_id == self.project.id,
                Department.department_code == "DEPLOYMENT",
            )
        )
        self.project.current_stage = "DEPLOYMENT"
        self.project.status = "ACTIVE"
        department.status = "ACTIVE"
        deployment = start_deployment(self.db, self.project.id, self.ids["deployment_manager"])
        dispatch_pending(
            self.db,
            lambda kind, aggregate, payload, key: database_consumer(
                self.db, kind, aggregate, payload, key
            ),
        )
        self.db.commit()
        task = deployment["tasks"][0]
        result = MockProvider().generate_deployment(self.project.description, task.title)
        result["required_approvals"] = []
        result["infrastructure_config"].append({"name": "api_key", "value": "unsafe-example-value"})
        submission = submit_task(
            self.db,
            task.id,
            deployment["worker_ids"][0],
            "Unsafe deployment config test case",
            result,
        )
        self.db.commit()
        review_submission(
            self.db,
            submission.id,
            deployment["manager_id"],
            "ACCEPT",
            "Independent validator must block these findings.",
        )
        self.db.commit()
        validation = validate_deployment(self.db, self.project.id, self.ids["validator"])
        self.assertEqual(validation.status, "FAIL")
        failed_checks = {finding["check_id"] for finding in validation.findings}
        self.assertIn("production_approval_required", failed_checks)
        self.assertIn("deployment_secret_safety", failed_checks)
        with self.assertRaisesRegex(ValueError, "Stage gates"):
            transition_stage(self.db, self.project.id, self.ids["main_manager"])
        self.assertEqual(self.project.status, "ACTIVE")

    def test_base_agent_requires_bounded_task_contract(self):
        agent = BaseAgent(max_steps=4)
        with self.assertRaises(ValueError):
            agent.execute({"title": "missing fields"})


if __name__ == "__main__":
    unittest.main()
