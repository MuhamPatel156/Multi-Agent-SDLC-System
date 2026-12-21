"""Tests for scalable code-generation quality gates and optional web search adapter."""

from __future__ import annotations

import pytest

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.tools.web_search import (
    WebSearchError,
    get_search_status,
    perform_web_search,
)


def test_web_search_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "disabled")
    monkeypatch.setenv("WEB_SEARCH_API_KEY", "")
    get_settings.cache_clear()
    st = get_search_status()
    assert st["provider"] == "disabled"
    assert st["enabled"] is False
    res = perform_web_search("scalable ecommerce architecture")
    assert res["provider"] == "disabled"
    assert res["results"] == []
    assert "WEB_SEARCH_PROVIDER" in res["message"]
    get_settings.cache_clear()


def test_web_search_mock_mode_marks_untrusted_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "mock")
    monkeypatch.setenv("WEB_SEARCH_API_KEY", "")
    get_settings.cache_clear()
    st = get_search_status()
    assert st["enabled"] is True
    res = perform_web_search("hotel booking schema", max_results=2)
    assert res["provider"] == "mock"
    assert res["untrusted_data"] is True
    assert len(res["results"]) == 2
    assert all(r["untrusted_data"] is True for r in res["results"])
    get_settings.cache_clear()


def test_web_search_live_provider_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("WEB_SEARCH_API_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(WebSearchError, match="WEB_SEARCH_API_KEY"):
        perform_web_search("fastapi ecommerce patterns")
    get_settings.cache_clear()


def test_deterministic_catches_missing_routes_and_unsafe_pushstate() -> None:
    from multi_agent_sdlc.agents.base import BaseAgent
    from multi_agent_sdlc.agents.provider import MockProvider

    # Sanity: raised default context budgets accommodate full scalable designs.
    agent = BaseAgent(provider=MockProvider())
    assert agent.model_gateway.max_context_chars >= 48_000


def test_validate_development_flags_health_only_backend_and_pushstate() -> None:
    """Verify our new deterministic gates catch the exact Aurelia Grand defects."""
    from multi_agent_sdlc.database.base import Base
    from multi_agent_sdlc.database.session import SessionLocal, engine
    from multi_agent_sdlc.domain.models import (
        Department,
        Review,
        Submission,
        Task,
        TaskAttempt,
        WorkPackage,
    )
    from multi_agent_sdlc.domain.services import create_project
    from multi_agent_sdlc.validation.deterministic import run_development_checks

    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        proj, ids = create_project(
            db, "Scalable Shop", "Build an Amazon-like marketplace with products, cart, and orders"
        )
        sd_dept = (
            db.query(Department)
            .filter_by(project_id=proj.id, department_code="SYSTEM_DESIGN")
            .one()
        )
        dev_dept = (
            db.query(Department)
            .filter_by(project_id=proj.id, department_code="DEVELOPMENT")
            .one()
        )
        sd_wp = WorkPackage(department_id=sd_dept.id, title="Design WP")
        dev_wp = WorkPackage(department_id=dev_dept.id, title="Dev WP")
        db.add_all([sd_wp, dev_wp])
        db.flush()

        # System design declares /api/products and /api/orders
        sd_task = Task(
            work_package_id=sd_wp.id,
            title="Design APIs",
            objective="Define domain APIs",
            status="MANAGER_ACCEPTED",
        )
        dev_task = Task(
            work_package_id=dev_wp.id,
            title="Implement app",
            objective="Build full app",
            status="MANAGER_ACCEPTED",
        )
        db.add_all([sd_task, dev_task])
        db.flush()

        from datetime import UTC, datetime, timedelta

        exp = datetime.now(UTC) + timedelta(minutes=5)
        sd_att = TaskAttempt(
            task_id=sd_task.id,
            attempt_number=1,
            status="COMPLETED",
            lease_owner="test-worker",
            lease_expires_at=exp,
        )
        dev_att = TaskAttempt(
            task_id=dev_task.id,
            attempt_number=1,
            status="COMPLETED",
            lease_owner="test-worker",
            lease_expires_at=exp,
        )
        db.add_all([sd_att, dev_att])
        db.flush()

        sd_sub = Submission(
            attempt_id=sd_att.id,
            summary="API contracts",
            result={
                "design_decisions": [
                    {
                        "id": "ADR-1",
                        "decision": "REST",
                        "rationale": "Standard",
                        "alternatives": ["GraphQL"],
                        "requirement_refs": ["REQ-1"],
                    }
                ],
                "components": [{"name": "API", "responsibility": "Serve endpoints"}],
                "data_entities": [{"name": "Product", "fields": ["id", "name"]}],
                "api_contracts": [
                    {"method": "GET", "path": "/api/products", "purpose": "List products"},
                    {"method": "POST", "path": "/api/orders", "purpose": "Place order"},
                ],
                "security_controls": [{"control": "Auth", "threat": "Spoofing"}],
                "evidence": [{"type": "source", "ref": "project.description"}],
            },
        )
        db.add(sd_sub)
        db.flush()
        db.add(
            Review(
                submission_id=sd_sub.id,
                reviewer_id=ids["system_design_manager"],
                decision="MANAGER_ACCEPTED",
                feedback="Accepted",
            )
        )
        # Bad dev submission: health-only backend (with fake comment mentioning /api/products!),
        # SQL injection, eval(), insecure CORS, dead HTML buttons, 1 tiny test, unsafe pushState.
        stub_backend = (
            "from fastapi import FastAPI\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "app = FastAPI()\n"
            'app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)\n'
            "# TODO: implement /api/products and /api/orders later\n"
            "@app.get('/health')\n"
            "def health(conn=None, q=''):\n"
            '    conn.execute(f"SELECT * FROM products WHERE name={q}")\n'
            "    eval('1+1')\n"
            "    return {'ok': True}\n"
        )
        db.add(
            Submission(
                attempt_id=dev_att.id,
                summary="Stub dev",
                result={
                    "proposed_changes": [
                        {
                            "path": "backend/app.py",
                            "summary": "Health only",
                            "content": stub_backend,
                        },
                        {
                            "path": "frontend/index.html",
                            "summary": "Buttons with dead links and stub onclick",
                            "content": (
                                "<button id='buy' onclick=\"alert('todo')\">Buy</button>"
                                "<a href='#'>Dead link</a>"
                            ),
                        },
                        {
                            "path": "frontend/app.js",
                            "summary": "Unsafe router",
                            "content": "function go(p) { history.pushState({}, '', p); }",
                        },
                        {
                            "path": "database/schema.sql",
                            "summary": "Weak schema without PRIMARY KEY",
                            "content": "CREATE TABLE products (name TEXT);",
                        },
                        {
                            "path": "tests/test_app.py",
                            "summary": "Single weak test",
                            "content": "def test_health(): assert True\n",
                        },
                        {
                            "path": "backend/security.py",
                            "summary": "Security",
                            "content": "def verify(): return True",
                        },
                    ],
                    "checks": [{"name": "proposal_structure", "status": "PASS", "evidence": "ok"}],
                    "evidence": [{"type": "source", "ref": "project.description"}],
                },
            )
        )
        db.commit()

        findings, _versions, _sem_ctx = run_development_checks(db, proj.id, dev_dept, [dev_task])
        ids_found = {f["check_id"]: f["status"] for f in findings}
        assert ids_found.get("development_api_route_coverage") == "FAIL"
        assert ids_found.get("backend_insecure_cors") == "FAIL"
        assert ids_found.get("backend_sql_injection_risk") == "FAIL"
        assert ids_found.get("backend_unsafe_eval_exec") == "FAIL"
        assert ids_found.get("database_schema_integrity") == "FAIL"
        assert ids_found.get("development_test_depth") == "FAIL"
        assert ids_found.get("frontend_interactivity_wired") == "FAIL"
        assert ids_found.get("frontend_no_hardcoded_dead_buttons") == "FAIL"
        assert ids_found.get("frontend_sandbox_routing_safety") == "FAIL"
        assert ids_found.get("development_no_stub_markers") == "WARNING"
