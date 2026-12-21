"""End-to-end tests for the AetherForge Glassmorphism v3 customer API routes."""

from __future__ import annotations

from fastapi.testclient import TestClient

from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import engine
from multi_agent_sdlc.main import app


def test_aetherforge_serves_html_and_assets():
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "AETHER" in r.text and "aetherforge.js" in r.text
        assert client.get("/app").status_code == 200
        assert client.get("/static/aetherforge.css").status_code == 200
        assert client.get("/static/aetherforge.js").status_code == 200


def test_aetherforge_full_authenticated_flow():
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as client:
        email = "af-test-owner@example.com"
        pw = "StrongTestPassword!123"
        reg = client.post(
            "/api/v1/customer/auth/register",
            json={
                "email": email,
                "password": pw,
                "full_name": "Test Owner",
                "company_name": "Test Forge Co.",
                "role": "Founder / Product Owner",
                "objective": "Build a modern portfolio and client booking website with clean UI.",
            },
            headers={"Origin": "http://testserver"},
        )
        if reg.status_code == 409:
            reg = client.post(
                "/api/v1/customer/auth/login",
                json={"email": email, "password": pw},
                headers={"Origin": "http://testserver"},
            )
        assert reg.status_code in {200, 201}, reg.text

        me = client.get("/api/v1/customer/auth/me")
        assert me.status_code == 200
        assert me.json()["customer"]["email"] == email

        # Profile GET & PUT
        prof = client.get("/api/v1/customer/profile")
        assert prof.status_code == 200
        assert prof.json()["profile"]["email"] == email
        prof_put = client.put(
            "/api/v1/customer/profile",
            json={
                "full_name": "Updated Owner",
                "company_name": "Updated Forge Co.",
                "role": "Engineering Lead",
            },
            headers={"Origin": "http://testserver"},
        )
        assert prof_put.status_code == 200
        assert prof_put.json()["customer"]["full_name"] == "Updated Owner"

        projs = client.get("/api/v1/customer/projects")
        assert projs.status_code == 200
        proj_list = projs.json()["projects"]
        if not proj_list:
            created = client.post(
                "/api/v1/customer/projects",
                json={
                    "name": "Test Forge Co.",
                    "requirements": (
                        "Build a modern portfolio and client booking website with clean UI."
                    ),
                },
                headers={"Origin": "http://testserver"},
            )
            assert created.status_code in {200, 201}, created.text
            pid = created.json()["tracking_code"]
        else:
            pid = proj_list[0]["tracking_code"]

        # Overview
        ov = client.get(f"/api/v1/customer/projects/{pid}/overview")
        assert ov.status_code == 200
        assert len(ov.json()["stages"]) == 6

        # Artifacts
        art = client.get(f"/api/v1/customer/projects/{pid}/artifacts")
        assert art.status_code == 200
        assert len(art.json()["folders"]) == 6

        # Archive
        arch = client.get("/api/v1/customer/archive")
        assert arch.status_code == 200
        assert arch.json()["kpis"]["total_projects"] >= 1

        # Billing
        bill = client.get("/api/v1/customer/billing")
        assert bill.status_code == 200
        assert bill.json()["subscription"]["stripe_configured"] is False
        upd_bill = client.post(
            "/api/v1/customer/billing/plan",
            json={"plan_code": "starter", "billing_cycle": "annual"},
            headers={"Origin": "http://testserver"},
        )
        assert upd_bill.status_code == 200

        # Swarm Config & RAG upload
        sw = client.get(f"/api/v1/customer/projects/{pid}/swarm-config")
        assert sw.status_code == 200
        assert len(sw.json()["bots"]) == 6
        sw_put = client.put(
            f"/api/v1/customer/projects/{pid}/swarm-config",
            json={
                "bots": {
                    "devbot": {
                        "model_name": "gpt-6-luna",
                        "temperature": 0.25,
                        "autonomy_level": 85,
                        "system_prompt": "Custom DevBot test prompt.",
                        "permissions": {"allow_file_mod": True},
                        "hitl_gate_enabled": False,
                    },
                    "deliverbot": {
                        "model_name": "gpt-6-luna",
                        "temperature": 0.1,
                        "autonomy_level": 50,
                        "system_prompt": "Mandatory HITL check.",
                        "permissions": {},
                        "hitl_gate_enabled": False,
                    },
                }
            },
            headers={"Origin": "http://testserver"},
        )
        assert sw_put.status_code == 200
        sw_after = client.get(f"/api/v1/customer/projects/{pid}/swarm-config").json()
        deliver_cfg = next(b for b in sw_after["bots"] if b["bot_code"] == "deliverbot")
        # DeliverBot MUST stay HITL-enabled per security guardrail!
        assert deliver_cfg["hitl_gate_enabled"] is True

        rag = client.post(
            f"/api/v1/customer/projects/{pid}/rag",
            content=b"Brand guidelines: deep midnight blue with neon cyan accents.",
            headers={
                "Origin": "http://testserver",
                "Content-Type": "text/plain",
                "X-Filename": "brand.txt",
            },
        )
        assert rag.status_code == 200
        assert rag.json()["word_count"] >= 6

        # Observability
        obs = client.get(f"/api/v1/customer/projects/{pid}/observability")
        assert obs.status_code == 200
        assert "scorecard" in obs.json()

        # IDE files (safe even before first build)
        ide = client.get(f"/api/v1/customer/projects/{pid}/ide/files")
        assert ide.status_code == 200

        # Handover config + invite
        ho = client.get(f"/api/v1/customer/projects/{pid}/handover")
        assert ho.status_code == 200
        ho_upd = client.put(
            f"/api/v1/customer/projects/{pid}/handover",
            json={
                "portal_title": "Test Forge Client Portal",
                "custom_domain": "client.testforge.local",
                "primary_color": "#22d3ee",
                "accent_color": "#8b5cf6",
                "typography": "Inter Tight",
                "logo_label": "Test Forge",
                "allow_cms_edit": True,
                "allow_view_artifacts": True,
                "allow_feedback": True,
                "allow_billing_transfer": False,
            },
            headers={"Origin": "http://testserver"},
        )
        assert ho_upd.status_code == 200

        # Chat upload (no host paths leaked)
        up = client.post(
            f"/api/v1/customer/projects/{pid}/chat/upload?channel=multi-agent-orchestrator",
            content=b"sample image bytes",
            headers={
                "Origin": "http://testserver",
                "Content-Type": "image/png",
                "X-Filename": "mockup.png",
            },
        )
        assert up.status_code == 200
        assert "C:\\" not in str(up.json())
        assert "Users" not in str(up.json())


def test_aetherforge_remove_project_soft_deletes_and_preserves_audit():
    from sqlalchemy import select

    from multi_agent_sdlc.database.session import SessionLocal
    from multi_agent_sdlc.domain.models import AuditEvent, Project, ReworkPlan

    Base.metadata.create_all(bind=engine)
    with TestClient(app) as client:
        email = "af-remove-owner@example.com"
        pw = "StrongTestPassword!123"
        reg = client.post(
            "/api/v1/customer/auth/register",
            json={
                "email": email,
                "password": pw,
                "full_name": "Remove Test Owner",
                "company_name": "Disposable Co.",
                "role": "Founder",
                "objective": "Create a disposable site to verify workspace removal behavior.",
            },
            headers={"Origin": "http://testserver"},
        )
        if reg.status_code == 409:
            reg = client.post(
                "/api/v1/customer/auth/login",
                json={"email": email, "password": pw},
                headers={"Origin": "http://testserver"},
            )
        assert reg.status_code in {200, 201}, reg.text

        from multi_agent_sdlc.domain.models import Actor

        before_count = len(client.get("/api/v1/customer/projects").json()["projects"])
        created = client.post(
            "/api/v1/customer/projects",
            json={
                "name": "Temp Removal Project",
                "requirements": (
                    "Build a small demo landing page to test safe project removal."
                ),
            },
            headers={"Origin": "http://testserver"},
        )
        assert created.status_code in {200, 201}, created.text
        pid = created.json()["tracking_code"]

        with SessionLocal() as db:
            actor = db.scalar(select(Actor).where(Actor.project_id == pid))
            assert actor is not None
            rp = ReworkPlan(
                project_id=pid,
                requested_by=actor.id,
                strategy="TARGETED",
                status="PLAN_PROPOSED",
            )
            db.add(rp)
            db.commit()
            rp_id = rp.id

        rm = client.delete(
            f"/api/v1/customer/projects/{pid}",
            headers={"Origin": "http://testserver"},
        )
        assert rm.status_code == 200, rm.text
        assert rm.json()["status"] == "REMOVED"

        # Repeated DELETE is idempotent; detail/overview endpoints return 404
        assert (
            client.delete(
                f"/api/v1/customer/projects/{pid}",
                headers={"Origin": "http://testserver"},
            ).status_code
            == 200
        )
        assert client.get(f"/api/v1/customer/projects/{pid}").status_code == 404
        assert client.get(f"/api/v1/customer/projects/{pid}/overview").status_code == 404

        # Hidden from customer project list, archive, and profile KPIs
        listed = client.get("/api/v1/customer/projects").json()["projects"]
        assert all(p["tracking_code"] != pid for p in listed)
        assert len(listed) == before_count
        archive = client.get("/api/v1/customer/archive").json()["projects"]
        assert all(p["id"] != pid for p in archive)
        prof_kpis = client.get("/api/v1/customer/profile").json()["stats"]
        assert prof_kpis["total_projects"] == before_count

        # Preserved in DB with status=REMOVED, rework plan cancelled, immutable audit logged
        with SessionLocal() as db:
            proj = db.get(Project, pid)
            assert proj is not None and proj.status == "REMOVED"
            rp_after = db.get(ReworkPlan, rp_id)
            assert rp_after is not None and rp_after.status == "CANCELLED"
            audit = db.scalar(
                select(AuditEvent).where(
                    AuditEvent.project_id == pid,
                    AuditEvent.action == "customer_project_removed",
                )
            )
            assert audit is not None and audit.decision == "ALLOW"
