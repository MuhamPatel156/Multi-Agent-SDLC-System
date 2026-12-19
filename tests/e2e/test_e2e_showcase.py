from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from multi_agent_sdlc.demo import run_demo
from tests.conftest import IsolatedRuntime


def _run_workers_for_stage(
    client: TestClient,
    project_id: str,
    worker_ids: list[str],
    manager_id: str,
    validator_id: str,
    main_manager_id: str,
    *,
    do_transition: bool = True,
) -> dict:
    from multi_agent_sdlc.dispatcher import run_once as dispatch_once
    from multi_agent_sdlc.worker import run_once as worker_once

    dispatch_once()
    # Run worker_once repeatedly until all unblocked department tasks are submitted (handles DAGs).
    for _ in range(len(worker_ids) + 1):
        worked = 0
        for wid in worker_ids:
            worked += worker_once(wid)
        tasks = client.get(
            f"/api/v1/projects/{project_id}/tasks", headers={"X-Actor-Id": main_manager_id}
        ).json()
        for t in tasks:
            if t["status"] == "UNDER_REVIEW":
                rev = client.post(
                    f"/api/v1/tasks/{t['id']}/review",
                    headers={"X-Actor-Id": manager_id},
                    json={"decision": "ACCEPT", "feedback": "E2E accepted"},
                )
                assert rev.status_code == 200, rev.text
        if worked == 0 and all(
            t["status"] == "MANAGER_ACCEPTED"
            for t in client.get(
                f"/api/v1/projects/{project_id}/tasks", headers={"X-Actor-Id": main_manager_id}
            ).json()
        ):
            break

    val = client.post(
        f"/api/v1/projects/{project_id}/validate", headers={"X-Actor-Id": validator_id}
    )
    assert val.status_code == 200, val.text
    val_json = val.json()
    assert val_json["status"] == "PASS", val_json
    if do_transition:
        trans = client.post(
            f"/api/v1/projects/{project_id}/transition",
            headers={"X-Actor-Id": main_manager_id},
        )
        assert trans.status_code == 200, trans.text
    return val_json


def test_tier1_http_discovery_and_error_mapping(isolated_runtime: IsolatedRuntime) -> None:
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/ui").status_code == 200
        assert client.get("/api/v1/projects").status_code == 200

        created = client.post(
            "/api/v1/projects",
            json={"name": "Tier1 Error Map", "description": "Verify 404/409/422 mapping"},
        ).json()
        pid, ids = created["project"]["id"], created["identities"]

        # 404 on missing resources.
        missing = "00000000-0000-4000-8000-000000000099"
        for path in (
            f"/api/v1/projects/{missing}",
            f"/api/v1/projects/{missing}/status",
            f"/api/v1/projects/{missing}/actors",
            f"/api/v1/projects/{missing}/artifacts",
            f"/api/v1/projects/{missing}/validations",
            f"/api/v1/projects/{missing}/rework-plans",
            f"/api/v1/projects/{missing}/builds",
            f"/api/v1/projects/{missing}/messages",
            f"/api/v1/tasks/{missing}",
            f"/api/v1/artifacts/{missing}",
            f"/api/v1/artifacts/{missing}/content",
            f"/api/v1/rework-plans/{missing}",
            f"/api/v1/validations/{missing}",
        ):
            assert client.get(path, headers={"X-Actor-Id": ids["human_admin"]}).status_code == 404

        # 422 on invalid payload schema.
        bad_payload = client.post("/api/v1/projects", json={"name": "", "description": "x"})
        assert bad_payload.status_code == 422

        # 409 on premature validation / transition / duplicate dependency / cycle.
        client.post(f"/api/v1/projects/{pid}/start", headers={"X-Actor-Id": ids["human_admin"]})
        assert (
            client.post(
                f"/api/v1/projects/{pid}/transition",
                headers={"X-Actor-Id": ids["main_manager"]},
            ).status_code
            == 409
        )
        tasks = client.get(
            f"/api/v1/projects/{pid}/tasks", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert (
            client.post(
                f"/api/v1/tasks/{tasks[1]['id']}/dependencies",
                headers={"X-Actor-Id": ids["requirements_manager"]},
                json={"depends_on_task_id": tasks[0]["id"], "dependency_type": "FINISH_TO_START"},
            ).status_code
            == 201
        )
        # Duplicate dependency -> 409.
        assert (
            client.post(
                f"/api/v1/tasks/{tasks[1]['id']}/dependencies",
                headers={"X-Actor-Id": ids["requirements_manager"]},
                json={"depends_on_task_id": tasks[0]["id"], "dependency_type": "FINISH_TO_START"},
            ).status_code
            == 409
        )
        # Dependency cycle -> 409.
        assert (
            client.post(
                f"/api/v1/tasks/{tasks[0]['id']}/dependencies",
                headers={"X-Actor-Id": ids["requirements_manager"]},
                json={"depends_on_task_id": tasks[1]["id"], "dependency_type": "FINISH_TO_START"},
            ).status_code
            == 409
        )


def test_tier2_and_tier3_full_6_dept_http_e2e_with_rework_build_sandbox_and_hitl(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={
                "name": "HTTP Showcase Shop",
                "description": "Build a governed football shirt shop with catalog and checkout",
            },
        ).json()
        pid, ids = created["project"]["id"], created["identities"]

        # Actors & project listing discovery.
        projects_list = client.get("/api/v1/projects").json()
        assert any(p["id"] == pid for p in projects_list)
        actors = client.get(
            f"/api/v1/projects/{pid}/actors", headers={"X-Actor-Id": ids["human_admin"]}
        ).json()
        assert len(actors) == 29

        # 1. REQUIREMENTS
        assert (
            client.post(
                f"/api/v1/projects/{pid}/start", headers={"X-Actor-Id": ids["human_admin"]}
            ).status_code
            == 200
        )
        _run_workers_for_stage(
            client,
            pid,
            ids["workers"],
            ids["requirements_manager"],
            ids["validator"],
            ids["main_manager"],
        )

        # 2. PLANNING
        assert (
            client.post(
                f"/api/v1/projects/{pid}/departments/planning/start",
                headers={"X-Actor-Id": ids["planning_manager"]},
            ).status_code
            == 200
        )
        _run_workers_for_stage(
            client,
            pid,
            ids["planning_workers"],
            ids["planning_manager"],
            ids["validator"],
            ids["main_manager"],
        )

        # 3. SYSTEM_DESIGN
        assert (
            client.post(
                f"/api/v1/projects/{pid}/departments/system-design/start",
                headers={"X-Actor-Id": ids["system_design_manager"]},
            ).status_code
            == 200
        )
        _run_workers_for_stage(
            client,
            pid,
            ids["system_design_workers"],
            ids["system_design_manager"],
            ids["validator"],
            ids["main_manager"],
        )

        # 4. DEVELOPMENT + Build + Sandbox
        dev_started = client.post(
            f"/api/v1/projects/{pid}/departments/development/start",
            headers={"X-Actor-Id": ids["development_manager"]},
        )
        assert dev_started.status_code == 200
        dev_tasks = dev_started.json()["tasks"]
        _run_workers_for_stage(
            client,
            pid,
            ids["development_workers"],
            ids["development_manager"],
            ids["validator"],
            ids["main_manager"],
            do_transition=False,
        )

        build_resp = client.post(
            f"/api/v1/projects/{pid}/build?run_sandbox=true",
            headers={"X-Actor-Id": ids["main_manager"]},
        )
        assert build_resp.status_code == 200, build_resp.text
        build_data = build_resp.json()
        assert build_data["status"] == "MATERIALIZED"
        assert build_data["sandbox_report"]["status"] == "SKIPPED"
        assert build_data["sandbox_report"]["execution_mode"] == "STATIC_ONLY"
        assert Path(build_data["directory"]).is_dir()

        builds_list = client.get(
            f"/api/v1/projects/{pid}/builds", headers={"X-Actor-Id": ids["human_admin"]}
        ).json()
        assert len(builds_list) == 1
        assert builds_list[0]["build_id"] == build_data["build_id"]

        reverify = client.post(
            f"/api/v1/projects/{pid}/builds/{build_data['build_id']}/verify",
            headers={"X-Actor-Id": ids["human_admin"]},
        )
        assert reverify.status_code == 200
        assert reverify.json()["status"] == "MATERIALIZED"
        assert reverify.json()["sandbox_report_json"]["status"] == "SKIPPED"

        # Transition DEVELOPMENT -> TESTING
        assert (
            client.post(
                f"/api/v1/projects/{pid}/transition",
                headers={"X-Actor-Id": ids["main_manager"]},
            ).status_code
            == 200
        )

        # 5. TESTING + Tier 3 Cross-Stage Judge Backward Rework (DEVELOPMENT -> TESTING)
        test_started = client.post(
            f"/api/v1/projects/{pid}/departments/testing/start",
            headers={"X-Actor-Id": ids["testing_manager"]},
        )
        assert test_started.status_code == 200
        test_tasks = test_started.json()["tasks"]
        _run_workers_for_stage(
            client,
            pid,
            ids["testing_workers"],
            ids["testing_manager"],
            ids["validator"],
            ids["main_manager"],
            do_transition=False,
        )

        dev_backend_id = dev_tasks[1]["id"]
        test_int_id = test_tasks[1]["id"]
        rw_create = client.post(
            f"/api/v1/projects/{pid}/rework-requests",
            headers={"X-Actor-Id": ids["testing_manager"]},
            json={
                "task_ids": [dev_backend_id, test_int_id],
                "dependencies": {test_int_id: [dev_backend_id]},
                "evidence": [{"ref": "e2e-integration-rework"}],
            },
        )
        assert rw_create.status_code == 201, rw_create.text
        plan_id = rw_create.json()["id"]

        rw_list = client.get(
            f"/api/v1/projects/{pid}/rework-plans", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert len(rw_list) == 1
        rw_detail = client.get(
            f"/api/v1/rework-plans/{plan_id}", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert len(rw_detail["tasks"]) == 2

        assert (
            client.post(
                f"/api/v1/rework-plans/{plan_id}/human-review",
                headers={"X-Actor-Id": ids["human_admin"]},
                json={"decision": "APPROVE", "reason": "E2E backward rework approved"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/rework-plans/{plan_id}/authorize",
                headers={"X-Actor-Id": ids["main_manager"]},
            ).status_code
            == 200
        )

        # Verify backward propagation reverted current_stage to DEVELOPMENT.
        status_after_rw = client.get(
            f"/api/v1/projects/{pid}/status", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert status_after_rw["current_stage"] == "DEVELOPMENT"

        # Re-execute DEVELOPMENT backend task -> validate DEVELOPMENT -> transition to TESTING.
        _run_workers_for_stage(
            client,
            pid,
            [ids["development_workers"][1]],
            ids["development_manager"],
            ids["validator"],
            ids["main_manager"],
        )

        # Re-execute unblocked TESTING integration task -> validate TESTING -> closes ReworkPlan!
        _run_workers_for_stage(
            client,
            pid,
            [ids["testing_workers"][1]],
            ids["testing_manager"],
            ids["validator"],
            ids["main_manager"],
        )
        rw_closed = client.get(
            f"/api/v1/rework-plans/{plan_id}", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert rw_closed["status"] == "CLOSED"

        # 6. DEPLOYMENT + HITL PRODUCTION_DEPLOYMENT Approval Gate
        assert (
            client.post(
                f"/api/v1/projects/{pid}/departments/deployment/start",
                headers={"X-Actor-Id": ids["deployment_manager"]},
            ).status_code
            == 200
        )
        val_dep = _run_workers_for_stage(
            client,
            pid,
            ids["deployment_workers"],
            ids["deployment_manager"],
            ids["validator"],
            ids["main_manager"],
            do_transition=False,
        )

        # Transition without approval fails with 409.
        assert (
            client.post(
                f"/api/v1/projects/{pid}/transition",
                headers={"X-Actor-Id": ids["main_manager"]},
            ).status_code
            == 409
        )

        app_req = client.post(
            f"/api/v1/projects/{pid}/approvals",
            headers={"X-Actor-Id": ids["human_admin"]},
            json={
                "action_type": "PRODUCTION_DEPLOYMENT",
                "target_resource_id": pid,
                "target_version": val_dep["id"],
                "approver_id": ids["approver"],
                "request_payload": {"env": "prod"},
            },
        )
        assert app_req.status_code == 201, app_req.text
        approval_id = app_req.json()["id"]

        pending = client.get(
            "/api/v1/approvals/pending", headers={"X-Actor-Id": ids["approver"]}
        ).json()
        assert any(p["id"] == approval_id for p in pending)

        assert (
            client.post(
                f"/api/v1/approvals/{approval_id}/decision",
                headers={"X-Actor-Id": ids["approver"]},
                json={
                    "decision": "APPROVE",
                    "target_version": val_dep["id"],
                    "reason": "E2E release approved",
                },
            ).status_code
            == 200
        )

        final_trans = client.post(
            f"/api/v1/projects/{pid}/transition",
            headers={"X-Actor-Id": ids["main_manager"]},
            json={"approval_id": approval_id},
        )
        assert final_trans.status_code == 200, final_trans.text
        assert final_trans.json()["status"] == "RELEASE_READY"

        # Inspect artifacts, validations, messages, and audit endpoints.
        artifacts = client.get(
            f"/api/v1/projects/{pid}/artifacts", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert len(artifacts) >= 18
        art_detail = client.get(
            f"/api/v1/artifacts/{artifacts[0]['id']}", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert art_detail["versions"]
        art_content = client.get(
            f"/api/v1/artifacts/{artifacts[0]['id']}/content",
            headers={"X-Actor-Id": ids["main_manager"]},
        ).json()
        assert json.loads(art_content["content"])

        validations = client.get(
            f"/api/v1/projects/{pid}/validations", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        assert len(validations) >= 8

        messages = client.get(
            f"/api/v1/projects/{pid}/messages", headers={"X-Actor-Id": ids["main_manager"]}
        ).json()
        msg_types = {m["message_type"] for m in messages}
        assert {
            "TASK_ASSIGNMENT",
            "TASK_ACKNOWLEDGEMENT",
            "TASK_COMPLETION",
            "TASK_ACCEPTED",
            "VALIDATION_REPORT",
            "ARTIFACT_HANDOFF",
            "JUDGEMENT_REPORT",
            "HUMAN_ESCALATION",
            "PARALLELISM_DECISION",
            "APPROVAL_REQUEST",
        } <= msg_types

        audits = client.get(
            f"/api/v1/projects/{pid}/audit?limit=500",
            headers={"X-Actor-Id": ids["main_manager"]},
        ).json()
        audit_actions = {a["action"] for a in audits}
        assert {
            "start",
            "submit",
            "review",
            "validate",
            "transition",
            "materialize_approved_project",
            "verify_build_sandbox",
            "review_judge_report",
            "backward_rework_propagation",
            "decide_approval",
            "consume_approval",
            "mark_release_ready",
        } <= audit_actions


def test_tier4_demo_showcase_completes_all_6_departments_and_rework(
    isolated_runtime: IsolatedRuntime,
) -> None:
    result = run_demo(run_sandbox=True)
    assert result["project_status"] == "RELEASE_READY"
    assert result["current_stage"] == "DEPLOYMENT"
    assert all(status == "APPROVED" for status in result["departments"].values())
    assert len(result["departments"]) == 6
    assert result["revision_attempts_preserved"] == 2
    assert result["rework_status"] == "CLOSED"
    assert result["rework_tasks"] == ["COMPLETE", "COMPLETE"]
    assert result["sandbox_status"] == "SKIPPED"
    assert result["approval_status"] == "CONSUMED"
