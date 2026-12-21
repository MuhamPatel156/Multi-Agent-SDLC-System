from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.request import urlopen

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import select

from multi_agent_sdlc.agents.provider import MockProvider
from multi_agent_sdlc.cli import main as cli_main
from multi_agent_sdlc.domain.models import AuditEvent
from tests.conftest import IsolatedRuntime


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, object]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    stdout = captured.out.strip()
    if not stdout:
        return code, captured.err.strip()
    return code, json.loads(stdout)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _live_api_server() -> Iterator[str]:
    from multi_agent_sdlc.main import app

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urlopen(f"{base_url}/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            raise RuntimeError("Live test uvicorn server failed to become healthy")
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_web_ui_routes_and_static_assets(isolated_runtime: IsolatedRuntime) -> None:
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        for path in ("/operator", "/ui"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "text/html" in resp.headers["content-type"]
            html = resp.text
            assert "Multi-Agent SDLC" in html
            assert 'id="stepper"' in html
            assert 'id="error-section"' in html
            assert 'id="errors-list"' in html
            assert 'id="dept-detail-title"' in html
            assert 'id="advanced-panel"' in html
            assert 'id="btn-download-zip"' in html
            assert 'id="form-new-project"' in html
            assert 'id="btn-estop"' in html
            assert "/static/app.js" in html
            assert "/static/styles.css" in html
            # Zero external CDN dependencies.
            assert "https://" not in html and "http://" not in html

        customer = client.get("/")
        assert customer.status_code == 200
        assert 'id="auth-form"' in customer.text
        assert 'id="new-project-form"' in customer.text
        assert "AETHER" in customer.text
        assert "actor-id" not in customer.text.lower()
        assert 'id="actor-input"' not in customer.text
        assert "/static/aetherforge.js" in customer.text
        assert "/static/aetherforge.css" in customer.text
        assert client.get("/static/aetherforge.js").status_code == 200
        customer_js = client.get("/static/customer.js")
        assert customer_js.status_code == 200
        assert "/api/v1/customer/projects" in customer_js.text
        assert "/api/v1/customer/auth/" in customer_js.text
        assert 'id:"DEVELOPMENT"' in customer_js.text
        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert "/api/v1/projects" in js.text
        assert "/api/v1/system/emergency-stop" in js.text
        assert "task-dept-filter" in js.text
        assert "department_code" in js.text
        assert "renderErrorsSection" in js.text
        assert "renderDepartmentDetails" in js.text
        assert "/download" in js.text
        assert "Promise.allSettled" in js.text
        assert "Promise.all(" not in js.text
        assert "Human REJECT" in js.text
        assert 'decision: "REJECT"' in js.text
        assert "innerHTML" not in js.text  # XSS-safe DOM rendering
        assert "outerHTML" not in js.text
        assert "insertAdjacentHTML" not in js.text

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert ".stepper" in css.text
        assert ".diagram-step-wrap" in css.text
        assert ".error-panel" in css.text

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["provider"] == "mock"
        assert health.json()["llm_provider"] == "mock"
        assert health.json()["emergency_stop"] is False


def test_unified_cli_local_mode_subcommands(
    isolated_runtime: IsolatedRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    # bootstrap + system health
    assert cli_main(["bootstrap"]) == 0
    capsys.readouterr()

    code, health = _run_cli(["system", "health"], capsys)
    assert code == 0
    assert isinstance(health, dict) and health["provider"] == "mock"

    # project create -> list -> get -> status -> actors -> start
    code, created = _run_cli(
        ["project", "create", "--name", "CLI Local", "--description", "CLI local test"], capsys
    )
    assert code == 0
    assert isinstance(created, dict)
    pid = created["project"]["id"]
    ids = created["identities"]

    code, listed = _run_cli(["project", "list"], capsys)
    assert code == 0 and isinstance(listed, list) and any(p["id"] == pid for p in listed)

    code, proj = _run_cli(
        ["--actor-id", ids["human_admin"], "project", "get", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(proj, dict) and proj["id"] == pid

    code, status = _run_cli(
        ["--actor-id", ids["human_admin"], "project", "status", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(status, dict) and len(status["departments"]) == 6

    code, actors = _run_cli(
        ["--actor-id", ids["human_admin"], "project", "actors", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(actors, list) and len(actors) == 29

    code, started = _run_cli(
        ["--actor-id", ids["human_admin"], "project", "start", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(started, dict) and len(started["tasks"]) == 2

    # dispatcher --once -> worker --once on worker[0]
    assert cli_main(["dispatcher", "--once"]) == 0
    capsys.readouterr()
    assert cli_main(["worker", "--actor-id", ids["workers"][0], "--once"]) == 0
    capsys.readouterr()

    # task list -> get -> submissions -> review
    code, tasks = _run_cli(
        ["--actor-id", ids["main_manager"], "task", "list", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(tasks, list) and len(tasks) == 2

    code, t0 = _run_cli(
        ["--actor-id", ids["main_manager"], "task", "get", "--task-id", tasks[0]["id"]], capsys
    )
    assert code == 0 and isinstance(t0, dict) and t0["status"] == "UNDER_REVIEW"

    code, subs = _run_cli(
        [
            "--actor-id",
            ids["requirements_manager"],
            "task",
            "submissions",
            "--task-id",
            tasks[0]["id"],
        ],
        capsys,
    )
    assert code == 0 and isinstance(subs, list) and len(subs) == 1

    code, reviewed0 = _run_cli(
        [
            "--actor-id",
            ids["requirements_manager"],
            "task",
            "review",
            "--task-id",
            tasks[0]["id"],
            "--decision",
            "ACCEPT",
            "--feedback",
            "CLI accepted",
        ],
        capsys,
    )
    assert code == 0 and isinstance(reviewed0, dict) and reviewed0["status"] == "MANAGER_ACCEPTED"

    # task clarify -> answer-clarification -> submit -> review on tasks[1]
    code, _clar = _run_cli(
        [
            "--actor-id",
            ids["workers"][1],
            "task",
            "clarify",
            "--task-id",
            tasks[1]["id"],
            "--question",
            "Confirm scope?",
        ],
        capsys,
    )
    assert code == 0
    code, _ans = _run_cli(
        [
            "--actor-id",
            ids["requirements_manager"],
            "task",
            "answer-clarification",
            "--task-id",
            tasks[1]["id"],
            "--response",
            "Confirmed",
        ],
        capsys,
    )
    assert code == 0
    req_out = MockProvider().generate_requirements("CLI local test", tasks[1]["title"])
    code, _sub1 = _run_cli(
        [
            "--actor-id",
            ids["workers"][1],
            "task",
            "submit",
            "--task-id",
            tasks[1]["id"],
            "--summary",
            "CLI submit",
            "--result-json",
            json.dumps(req_out),
        ],
        capsys,
    )
    assert code == 0
    code, _rev1 = _run_cli(
        [
            "--actor-id",
            ids["requirements_manager"],
            "task",
            "review",
            "--task-id",
            tasks[1]["id"],
            "--decision",
            "ACCEPT",
        ],
        capsys,
    )
    assert code == 0

    # department list -> validate -> transition -> start planning
    code, depts = _run_cli(
        ["--actor-id", ids["main_manager"], "department", "list", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(depts, list) and len(depts) == 6

    code, val = _run_cli(
        ["--actor-id", ids["validator"], "department", "validate", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(val, dict) and val["status"] == "PASS"

    code, trans = _run_cli(
        ["--actor-id", ids["main_manager"], "department", "transition", "--project-id", pid],
        capsys,
    )
    assert code == 0 and isinstance(trans, dict) and trans["current_stage"] == "PLANNING"

    code, plan_start = _run_cli(
        [
            "--actor-id",
            ids["planning_manager"],
            "department",
            "start",
            "--project-id",
            pid,
            "--department",
            "planning",
        ],
        capsys,
    )
    assert code == 0 and isinstance(plan_start, dict) and len(plan_start["tasks"]) == 2

    # task add-dependency + block + approval request/pending/decide + system emergency-stop
    pt0, pt1 = plan_start["tasks"][0]["id"], plan_start["tasks"][1]["id"]
    code, dep = _run_cli(
        [
            "--actor-id",
            ids["planning_manager"],
            "task",
            "add-dependency",
            "--task-id",
            pt1,
            "--depends-on",
            pt0,
        ],
        capsys,
    )
    assert code == 0 and isinstance(dep, dict) and dep["dependency_type"] == "FINISH_TO_START"

    code, app_req = _run_cli(
        [
            "--actor-id",
            ids["human_admin"],
            "approval",
            "request",
            "--project-id",
            pid,
            "--action-type",
            "SENSITIVE_DATA_EXPORT",
            "--resource-id",
            pid,
            "--target-version",
            "v1",
            "--approver-id",
            ids["approver"],
        ],
        capsys,
    )
    assert code == 0 and isinstance(app_req, dict)

    code, pending = _run_cli(["--actor-id", ids["approver"], "approval", "pending"], capsys)
    assert code == 0 and isinstance(pending, list) and len(pending) == 1

    code, decided = _run_cli(
        [
            "--actor-id",
            ids["approver"],
            "approval",
            "decide",
            "--approval-id",
            app_req["id"],
            "--decision",
            "APPROVE",
            "--target-version",
            "v1",
            "--reason",
            "CLI approved",
        ],
        capsys,
    )
    assert code == 0 and isinstance(decided, dict) and decided["status"] == "APPROVED"

    # rework create -> list -> get -> review -> authorize
    code, rplan = _run_cli(
        [
            "--actor-id",
            ids["requirements_manager"],
            "rework",
            "create",
            "--project-id",
            pid,
            "--task-id",
            tasks[0]["id"],
        ],
        capsys,
    )
    assert code == 0 and isinstance(rplan, dict)
    code, rlist = _run_cli(
        ["--actor-id", ids["main_manager"], "rework", "list", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(rlist, list) and len(rlist) == 1
    code, rget = _run_cli(
        ["--actor-id", ids["main_manager"], "rework", "get", "--plan-id", rplan["id"]], capsys
    )
    assert code == 0 and isinstance(rget, dict) and rget["plan"]["id"] == rplan["id"]
    code, rrev = _run_cli(
        [
            "--actor-id",
            ids["human_admin"],
            "rework",
            "review",
            "--plan-id",
            rplan["id"],
            "--decision",
            "APPROVE",
            "--reason",
            "CLI approve",
        ],
        capsys,
    )
    assert code == 0 and isinstance(rrev, dict) and rrev["status"] == "PLAN_PROPOSED"
    code, rauth = _run_cli(
        ["--actor-id", ids["main_manager"], "rework", "authorize", "--plan-id", rplan["id"]],
        capsys,
    )
    assert code == 0 and isinstance(rauth, dict) and rauth["status"] == "EXECUTING"

    # emergency-stop enable -> status -> disable
    code, es_on = _run_cli(
        [
            "--actor-id",
            ids["human_admin"],
            "system",
            "emergency-stop",
            "enable",
            "--reason",
            "CLI drill",
        ],
        capsys,
    )
    assert code == 0 and isinstance(es_on, dict) and es_on["enabled"] is True
    code, es_st = _run_cli(
        ["--actor-id", ids["human_admin"], "system", "emergency-stop", "status"], capsys
    )
    assert code == 0 and isinstance(es_st, dict) and es_st["enabled"] is True
    code, es_off = _run_cli(
        [
            "--actor-id",
            ids["human_admin"],
            "system",
            "emergency-stop",
            "disable",
            "--reason",
            "Drill complete",
        ],
        capsys,
    )
    assert code == 0 and isinstance(es_off, dict) and es_off["enabled"] is False

    # project audit + builds
    code, audit = _run_cli(
        ["--actor-id", ids["main_manager"], "project", "audit", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(audit, list) and len(audit) >= 1

    # demo --no-sandbox
    code, demo_out = _run_cli(["demo", "--no-sandbox"], capsys)
    assert code == 0 and isinstance(demo_out, dict)
    assert demo_out["project_status"] == "RELEASE_READY"
    assert demo_out["sandbox_status"] == "NOT_RUN"


def test_unified_cli_api_url_mode_against_live_http_server(
    isolated_runtime: IsolatedRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    with _live_api_server() as api_url:
        code, health = _run_cli(["--api-url", api_url, "system", "health"], capsys)
        assert code == 0 and isinstance(health, dict) and health["status"] == "ok"

        code, created = _run_cli(
            [
                "--api-url",
                api_url,
                "project",
                "create",
                "--name",
                "CLI HTTP",
                "--description",
                "HTTP CLI mode test",
            ],
            capsys,
        )
        assert code == 0 and isinstance(created, dict)
        pid = created["project"]["id"]
        ids = created["identities"]

        code, listed = _run_cli(["--api-url", api_url, "project", "list"], capsys)
        assert code == 0 and isinstance(listed, list) and any(p["id"] == pid for p in listed)

        code, started = _run_cli(
            [
                "--api-url",
                api_url,
                "--actor-id",
                ids["human_admin"],
                "project",
                "start",
                "--project-id",
                pid,
            ],
            capsys,
        )
        assert code == 0 and isinstance(started, dict) and len(started["tasks"]) == 2

        assert cli_main(["dispatcher", "--once"]) == 0
        capsys.readouterr()

        code, tasks = _run_cli(
            [
                "--api-url",
                api_url,
                "--actor-id",
                ids["main_manager"],
                "task",
                "list",
                "--project-id",
                pid,
            ],
            capsys,
        )
        assert code == 0 and isinstance(tasks, list) and len(tasks) == 2

        for t, wid in zip(tasks, ids["workers"], strict=True):
            out = MockProvider().generate_requirements("HTTP CLI mode test", t["title"])
            c_sub, _ = _run_cli(
                [
                    "--api-url",
                    api_url,
                    "--actor-id",
                    wid,
                    "task",
                    "submit",
                    "--task-id",
                    t["id"],
                    "--summary",
                    "HTTP submit",
                    "--result-json",
                    json.dumps(out),
                ],
                capsys,
            )
            assert c_sub == 0
            c_rev, _ = _run_cli(
                [
                    "--api-url",
                    api_url,
                    "--actor-id",
                    ids["requirements_manager"],
                    "task",
                    "review",
                    "--task-id",
                    t["id"],
                    "--decision",
                    "ACCEPT",
                ],
                capsys,
            )
            assert c_rev == 0

        code, val = _run_cli(
            [
                "--api-url",
                api_url,
                "--actor-id",
                ids["validator"],
                "department",
                "validate",
                "--project-id",
                pid,
            ],
            capsys,
        )
        assert code == 0 and isinstance(val, dict) and val["status"] == "PASS"

        code, es_on = _run_cli(
            [
                "--api-url",
                api_url,
                "--actor-id",
                ids["human_admin"],
                "system",
                "emergency-stop",
                "enable",
                "--reason",
                "HTTP CLI estop",
            ],
            capsys,
        )
        assert code == 0 and isinstance(es_on, dict) and es_on["enabled"] is True

        # Unauthorized CLI command returns non-zero exit code cleanly.
        bad_code, _ = _run_cli(
            [
                "--api-url",
                api_url,
                "--actor-id",
                ids["workers"][0],
                "department",
                "transition",
                "--project-id",
                pid,
            ],
            capsys,
        )
        assert bad_code == 1


def test_tasks_endpoint_department_filter_and_human_reject(
    isolated_runtime: IsolatedRuntime,
) -> None:
    from multi_agent_sdlc.dispatcher import run_once as dispatch_once
    from multi_agent_sdlc.main import app

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={"name": "Dept Filter UI", "description": "Department filter and reject test"},
        )
        assert created.status_code == 201
        pid = created.json()["project"]["id"]
        ids = created.json()["identities"]

        started = client.post(
            f"/api/v1/projects/{pid}/start",
            headers={"X-Actor-Id": ids["human_admin"]},
        )
        assert started.status_code == 200
        assert dispatch_once() >= 2

        req_tasks = client.get(
            f"/api/v1/projects/{pid}/tasks",
            headers={"X-Actor-Id": ids["main_manager"]},
        ).json()
        assert len(req_tasks) == 2
        assert all(t["department_code"] == "REQUIREMENTS" for t in req_tasks)

        for t, wid in zip(req_tasks, ids["workers"], strict=True):
            out = MockProvider().generate_requirements("Department filter test", t["title"])
            sub = client.post(
                f"/api/v1/tasks/{t['id']}/submit",
                headers={"X-Actor-Id": wid},
                json={"summary": "Req done", "result": out},
            )
            assert sub.status_code == 201
            rev = client.post(
                f"/api/v1/tasks/{t['id']}/review",
                headers={"X-Actor-Id": ids["requirements_manager"]},
                json={"decision": "ACCEPT", "feedback": "OK"},
            )
            assert rev.status_code == 200

        val = client.post(
            f"/api/v1/projects/{pid}/validate",
            headers={"X-Actor-Id": ids["validator"]},
        )
        assert val.status_code == 200 and val.json()["status"] == "PASS"
        trans = client.post(
            f"/api/v1/projects/{pid}/transition",
            headers={"X-Actor-Id": ids["main_manager"]},
            json={},
        )
        assert trans.status_code == 200 and trans.json()["current_stage"] == "PLANNING"

        plan_start = client.post(
            f"/api/v1/projects/{pid}/departments/planning/start",
            headers={"X-Actor-Id": ids["planning_manager"]},
        )
        assert plan_start.status_code == 200
        assert dispatch_once() >= 2

        all_tasks = client.get(
            f"/api/v1/projects/{pid}/tasks",
            headers={"X-Actor-Id": ids["main_manager"]},
        )
        assert all_tasks.status_code == 200 and len(all_tasks.json()) == 4

        only_req = client.get(
            f"/api/v1/projects/{pid}/tasks?department_code=REQUIREMENTS",
            headers={"X-Actor-Id": ids["main_manager"]},
        )
        assert only_req.status_code == 200
        assert len(only_req.json()) == 2
        assert all(t["department_code"] == "REQUIREMENTS" for t in only_req.json())

        only_plan = client.get(
            f"/api/v1/projects/{pid}/tasks?department_code=PLANNING",
            headers={"X-Actor-Id": ids["main_manager"]},
        )
        assert only_plan.status_code == 200
        assert len(only_plan.json()) == 2
        assert all(t["department_code"] == "PLANNING" for t in only_plan.json())

        all_param = client.get(
            f"/api/v1/projects/{pid}/tasks?department_code=ALL",
            headers={"X-Actor-Id": ids["main_manager"]},
        )
        assert all_param.status_code == 200 and len(all_param.json()) == 4

        # Worker actor filtering another department gets 200 [], not a false 403.
        w_unfiltered = client.get(
            f"/api/v1/projects/{pid}/tasks",
            headers={"X-Actor-Id": ids["workers"][0]},
        )
        assert w_unfiltered.status_code == 200
        assert [t["id"] for t in w_unfiltered.json()] == [req_tasks[0]["id"]]

        w_req = client.get(
            f"/api/v1/projects/{pid}/tasks?department_code=REQUIREMENTS",
            headers={"X-Actor-Id": ids["workers"][0]},
        )
        assert w_req.status_code == 200
        assert [t["id"] for t in w_req.json()] == [req_tasks[0]["id"]]

        w_plan = client.get(
            f"/api/v1/projects/{pid}/tasks?department_code=PLANNING",
            headers={"X-Actor-Id": ids["workers"][0]},
        )
        assert w_plan.status_code == 200
        assert w_plan.json() == []

        w_unassigned = client.get(
            f"/api/v1/projects/{pid}/tasks",
            headers={"X-Actor-Id": ids["deployment_workers"][0]},
        )
        assert w_unassigned.status_code == 403

        # Human REJECT on rework plan.
        rework = client.post(
            f"/api/v1/projects/{pid}/rework-requests",
            headers={"X-Actor-Id": ids["planning_manager"]},
            json={
                "task_ids": [only_plan.json()[0]["id"]],
                "dependencies": {},
                "evidence": [{"ref": "ui-reject-test"}],
            },
        )
        assert rework.status_code == 201
        plan_id = rework.json()["id"]
        rejected = client.post(
            f"/api/v1/rework-plans/{plan_id}/human-review",
            headers={"X-Actor-Id": ids["human_admin"]},
            json={"decision": "REJECT", "reason": "Rejected via UI"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "REJECTED"


def test_cli_local_worker_task_list_and_approval_pending_audit(
    isolated_runtime: IsolatedRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    code, created = _run_cli(
        ["project", "create", "--name", "CLI Audit Parity", "--description", "Parity check"],
        capsys,
    )
    assert code == 0 and isinstance(created, dict)
    pid = created["project"]["id"]
    ids = created["identities"]

    code, started = _run_cli(
        ["--actor-id", ids["human_admin"], "project", "start", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(started, dict)
    assert cli_main(["dispatcher", "--once"]) == 0
    capsys.readouterr()

    # Worker with assigned task -> ALLOW + returns only assigned task.
    code, w_tasks = _run_cli(
        ["--actor-id", ids["workers"][0], "task", "list", "--project-id", pid], capsys
    )
    assert code == 0 and isinstance(w_tasks, list) and len(w_tasks) == 1
    assert w_tasks[0]["id"] == started["tasks"][0]["id"]

    # Unassigned planning worker -> DENY + exit 1.
    bad_code, _ = _run_cli(
        ["--actor-id", ids["planning_workers"][0], "task", "list", "--project-id", pid], capsys
    )
    assert bad_code == 1

    # Request approval for approver, then verify ALLOW/DENY audit parity on approval pending.
    code, _app = _run_cli(
        [
            "--actor-id",
            ids["human_admin"],
            "approval",
            "request",
            "--project-id",
            pid,
            "--action-type",
            "SENSITIVE_DATA_EXPORT",
            "--resource-id",
            pid,
            "--target-version",
            "v1",
            "--approver-id",
            ids["approver"],
        ],
        capsys,
    )
    assert code == 0

    code, pending = _run_cli(["--actor-id", ids["approver"], "approval", "pending"], capsys)
    assert code == 0 and isinstance(pending, list) and len(pending) == 1

    deny_app_code, _ = _run_cli(["--actor-id", ids["workers"][0], "approval", "pending"], capsys)
    assert deny_app_code == 1

    with isolated_runtime.session_factory() as db:
        allow_tasks = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "read_tasks",
                AuditEvent.decision == "ALLOW",
                AuditEvent.actor_id == ids["workers"][0],
                AuditEvent.project_id == pid,
            )
        )
        deny_tasks = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "read_tasks",
                AuditEvent.decision == "DENY",
                AuditEvent.actor_id == ids["planning_workers"][0],
                AuditEvent.project_id == pid,
            )
        )
        allow_approvals = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "read_pending_approvals",
                AuditEvent.decision == "ALLOW",
                AuditEvent.actor_id == ids["approver"],
                AuditEvent.project_id == pid,
            )
        )
        deny_approvals = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "read_pending_approvals",
                AuditEvent.decision == "DENY",
                AuditEvent.actor_id == ids["workers"][0],
                AuditEvent.project_id == pid,
            )
        )
        assert allow_tasks is not None
        assert deny_tasks is not None
        assert allow_approvals is not None
        assert deny_approvals is not None
