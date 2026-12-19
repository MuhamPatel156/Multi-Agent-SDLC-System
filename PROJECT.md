# Project: multi-agent-sdlc (M1–M5 Implementation and Hardening)

## Architecture
`multi-agent-sdlc` is a modular monolith implementing a Hierarchical, Judge-Governed Multi-Agent SDLC System across 6 sequential departments (`REQUIREMENTS -> PLANNING -> SYSTEM_DESIGN -> DEVELOPMENT -> TESTING -> DEPLOYMENT`) and 26 logical agent roles (18 department workers, 6 department managers, `Main Manager`, and `Judge-Agent`). Human administrators/approvers and the independent validator are supporting actor identities, not additional agent roles.

- **Orchestration & State**: Deterministic state machines (`orchestration/state_transitions.py`), transactional outbox (`communication/outbox.py`), PostgreSQL advisory-lock lease scheduler (`orchestration/scheduler.py`), and `worker.py` / `dispatcher.py` execution loops.
- **Agents & LLM**: `BaseAgent` (`agents/base.py`), LangGraph graphs (`agents/graphs.py`), Pydantic output contracts (`agents/contracts.py`), PostgreSQL checkpointer (`agents/checkpointing.py`), and `ModelGateway` (`agents/provider.py`) supporting deterministic `mock` mode and strict-schema `openai` live mode.
- **Governance & Validation**: RBAC + ABAC (`security/policy.py`), `ToolGateway` (`security/tool_gateway.py`), 3-layer validation (`validation/`), Judge-Agent & DAG rework (`domain/services.py`), single-use version-bound `Approval`, immutable `AuditEvent` (ORM + DB triggers), and runtime `emergency_stop`.
- **Interfaces & Delivery**: FastAPI `/api/v1` backend (`main.py`, `api/schemas.py`), FastAPI-served Web UI dashboard (`web/`), unified `sdlc` CLI (`cli.py`), persistent build materializer (`orchestration/project_builder.py`), and isolated sandbox verifier (`orchestration/sandbox.py`).

## Feature Inventory
Every approved feature from `REVIEW_AND_PLAN.md` (P0–P4) and `ORIGINAL_REQUEST.md` (R1–R4) mapped to its milestone:

| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | PostgreSQL `sdlc` migration reconciliation | Safely bring `localhost:5433/sdlc` to current Alembic head without harming existing data (`2` projects, `18` tasks, `98` audits, `100` checkpoints) | M1 | R3, P1 |
| 2 | Isolated `sdlc_test` DB & `.env` cleanup | Verify/use `sdlc_test` on `localhost:5433` via `SDLC_POSTGRES_TEST_URL`; default `.env` to `LLM_PROVIDER=mock` (no duplicate line, preserve `OPENAI_*`); update `.env.example` & `compose.yaml` docs | M1 | R2, R3, P1 |
| 3 | Schema & Alembic `0003_governance_and_builds` | Add `project_builds`, `system_flags` (runtime emergency stop), `tasks.execution_budget`, `task_dependencies.dependency_type`, `audit_events.project_id`, `agent_runs` telemetry columns, FKs on `Department.manager_actor_id` & `TaskAttempt.lease_owner`, and PostgreSQL `BEFORE UPDATE OR DELETE` trigger on `audit_events` | M1 | R2, R3, R4, P1 |
| 4 | Rework & scheduler correctness fixes | Fix `refresh_rework_plan()` parallel `READY` crash & `FAILED` handling; unblock normal `TaskDependency` tasks in `review_submission()`; fix `claim_ready_tasks()` `REVISION_REQUIRED` & `IN_PROGRESS` handling; fix `outbox.py` `ended_at.is_(None)` | M2 | R1, R4, P0 |
| 5 | Worker lifecycle & lease safety | Route `worker.py` through `BaseAgent.execute()`, fail/release `TaskAttempt` immediately on error (no 300s stranded lease), record `AgentRun` telemetry, enforce `Task.version` & `task_max_attempts` | M2 | R1, R4, P0 |
| 6 | RBAC, Audit & 403 atomicity hardening | Restrict `transition` to `main_manager` only; enforce `actor.department_id == dept.id` in `_start_department`/`policy.py`; fix `*_worker_*` review check; rollback mutations before committing `DENY` audit on 403; audit `/build`, `/tasks`, `/approvals/pending`, and `ToolGateway` denies; include approvals/rework/builds in `GET /projects/{id}/audit` | M2 | R4, P0 |
| 7 | Approval gate, Emergency Stop & `ToolGateway` wiring | Wire `consume_approval()` into `transition_stage()` (`DEPLOYMENT -> RELEASE_READY`); add DB-backed runtime `emergency_stop` enforced across all mutating services/routes/workers/dispatcher; wire `ToolGateway` into `BaseAgent`/worker context & artifact calls; enforce manager-mediated `queue_message()` rules & missing `MessageType` emissions | M2 | R4, P0 |
| 8 | Empty-dept & lifecycle state guards | Guard all 6 department validations against 0 tasks (`FAIL`); transition `Department.status` via `SUBMITTED -> VALIDATING -> APPROVED` | M2 | R1, R4, P0 |
| 9 | Modular `validation/` package & AI semantic evaluator | Extract validators from `domain/services.py` into `src/multi_agent_sdlc/validation/` (`service.py`, `deterministic.py`, `semantic.py`); add cross-stage deterministic traceability checks, preserve `evidence_ref`, and add `AISemanticEvaluator` (`mock` + `openai` returning `WARNING`/`NEEDS_HUMAN_REVIEW`) | M3 | R2, R4, P2 |
| 10 | `OpenAIProvider` strict structured output | Forward `temperature`, enforce strict `json_schema` (`text.format`) from Pydantic contracts, add reasoning-token headroom, code-fence stripping, retry, full Pydantic validation, and sanitized HTTP error diagnostics | M3 | R2, P2 |
| 11 | `BaseAgent` context builder & upgraded graphs | Inject full task contract + `APPROVED` upstream `ArtifactVersion` summaries/refs into workers; upgrade `build_manager_graph` (objective-aware + dependencies), `build_main_manager_graph` (gate/approval/finding inspection), and `build_judge_graph` (evidence/finding/DAG root-cause classification in mock & live modes) | M3 | R2, P2 |
| 12 | Backward rework propagation & universal closure | Revert target/downstream `Department.status` (`APPROVED -> ACTIVE`) & `Project.current_stage` in `authorize_rework_plan()`; generalize `ReworkPlan` closure (`INTEGRATION -> CLOSED`) across all 6 departments; expose `POST /rework-plans/{id}/close` | M3 | R1, R2, R4, P2 |
| 13 | Complete `/api/v1` endpoints & error mapping | Add `GET /projects`, `/projects/{id}/actors`, `/projects/{id}/artifacts`, `/artifacts/{id}`, `/artifacts/{id}/content`, `/projects/{id}/validations`, `/projects/{id}/rework-plans`, `/rework-plans/{id}`, `/projects/{id}/builds`, `/projects/{id}/messages`, `POST /tasks/{id}/dependencies`, `POST/GET /system/emergency-stop`, `POST /rework-plans/{id}/close`; fix `/health` provider & 404/409/422 error mapping; persist `ProjectBuild` rows | M4 | R2, P3 |
| 14 | Web UI dashboard | FastAPI-served interactive Web UI (`/` / `/ui`, static HTML/CSS/JS) for creating/starting projects, viewing 6-department pipeline, tasks, artifacts, validations, builds, audit logs, emergency stop, and resolving HITL approvals & Judge rework | M4 | R2, P3 |
| 15 | Unified `sdlc` CLI | Add `[project.scripts]` `sdlc` CLI (`src/multi_agent_sdlc/cli.py`) with full subcommand parity (`serve`, `demo`, `project`, `department`, `task`, `approval`, `rework`, `system`, `worker`, `dispatcher`, `bootstrap`) | M4 | R2, P3 |
| 16 | Sandboxed build verification & showcase `demo.py` | Use non-executing host AST/JSON checks and optional networkless, resource-limited Docker pytest for exported builds; keep build verification `SKIPPED` until isolated tests pass; showcase all 6 departments + Judge backward rework + `/build` | M4 | R2, R4, P3 |
| 17 | Workspace hygiene & docs alignment | Remove 26 `.tmp-*` root artifacts, `mvs-demo.sqlite`, empty `src/multi_agent_sdlc/shop/`, stale `tests/__pycache__/test_shop*.pyc`; update `.gitignore`, `pyproject.toml` (Ruff excludes + script), `README.md`; annotate `engine: Engine` in `tests/test_postgres_scheduler_integration.py` | M4 | R2, R3, P3, P4 |
| 18 | Full E2E & Tier 5 Verification Suite | Pass 100% E2E Tiers 1–4 + Tier 5 adversarial coverage hardening; pass `pytest` (with `SDLC_POSTGRES_TEST_URL` on `sdlc_test`), `ruff check .`, `mypy src tests`, `compileall src tests` inside `.venv` | M5 | R3, R4, P4 |

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Schema, Migrations, `.env` & PostgreSQL (`localhost:5433`) Foundation | Features 1–3 (`models.py`, `0003_governance_and_builds.py`, `.env`, `.env.example`, `compose.yaml`, `sdlc` reconciliation & `sdlc_test` check) | none | DONE (worker_impl_1) |
| M2 | Governance, Security, State-Machine, Scheduler & Rework Integrity | Features 4–8 (`security/`, `core/settings.py`, `orchestration/`, `communication/outbox.py`, `domain/services.py` core) | M1 | DONE (worker_impl_1) |
| M3 | Validation Package, Judge-Agent/Rework & `ModelGateway`/`OpenAIProvider` | Features 9–12 (`validation/`, `agents/`, `worker.py`, `domain/services.py` validation/rework/context) | M2 | DONE (worker_impl_1) |
| M4 | API Parity, Web UI Dashboard, Unified CLI, Sandbox & Hygiene | Features 13–17 (`main.py`, `api/schemas.py`, `web/`, `cli.py`, `project_builder.py`, `sandbox.py`, `demo.py`, `pyproject.toml`, `.gitignore`, `README.md`, root cleanup) | M3 | DONE (worker_impl_1) |
| E2E | E2E Testing Track (Opaque-Box Tiers 1–4) | Independent requirement-driven E2E test infra + Tiers 1–4 suite (`tests/e2e/`, `TEST_INFRA.md`, `TEST_READY.md`) | none (runs parallel with M1–M4) | DONE (test_writer_1 & test_writer_2) |
| M5 | Final Milestone: E2E Pass (Tiers 1–4) + Tier 5 Coverage Hardening | Feature 18 (full E2E pass, adversarial hardening, PostgreSQL `sdlc_test` suite, `ruff`/`mypy`/`compileall`) | M4, E2E | IN_PROGRESS — hardening changes packaged; final independent challenge/audit and local PostgreSQL verification remain |

## Interface Contracts

### Database & Migration Contracts (`M1`)
- `ProjectBuild` (`project_builds`): `id (UUID PK)`, `project_id (FK projects.id)`, `build_id (str, unique per project)`, `directory (str)`, `status (str)`, `manifest_json (JSON)`, `source_artifact_versions (JSON)`, `sandbox_report_json (JSON nullable)`, `created_by_actor_id (FK actors.id nullable)`, `created_at (datetime)`.
- `SystemFlag` (`system_flags`): `key (str PK)`, `value_json (JSON)`, `updated_by_actor_id (str nullable)`, `updated_at (datetime)`. Used for runtime `emergency_stop` (`key="emergency_stop"`).
- `AuditEvent` (`audit_events`): adds nullable indexed `project_id (FK projects.id nullable)` plus PostgreSQL `BEFORE UPDATE OR DELETE` trigger `prevent_audit_events_mutation()` raising an exception on mutation attempts.
- `Task.execution_budget (JSON nullable)`, `TaskDependency.dependency_type (str default "FINISH_TO_START")`, `AgentRun` (`provider`, `model`, `input_tokens`, `output_tokens`, `latency_ms`, `cost_usd`).

### Validation & LLM Contracts (`M3`)
- `src/multi_agent_sdlc/validation/service.py`: `validate_department(db, project_id, department_code, actor_id)` orchestrates deterministic validators (`validation/deterministic.py`) + `AISemanticEvaluator` (`validation/semantic.py`), runs `SUBMITTED -> VALIDATING -> APPROVED` (or `ACTIVE` on `FAIL`) transitions, and invokes `close_rework_after_validation` across all 6 departments.
- `AISemanticEvaluator`: Uses `ModelGateway` (`mock` deterministic semantic rules or `openai` strict JSON schema); emits `WARNING` / `INFORMATIONAL` / `NEEDS_HUMAN_REVIEW` findings without overriding deterministic `CRITICAL` blockers.
- `OpenAIProvider._request(body)`: Forwards `temperature`, enforces `text.format = {"type": "json_schema", "name": ..., "strict": True, "schema": ...}`, strips markdown fences if needed, retries transient/schema issues up to bounded retry count, and validates against Pydantic contract models.

### HTTP API, Web UI & CLI Contracts (`M4`)
- FastAPI `/api/v1` preserves all existing routes and adds:
  - `GET /api/v1/projects`, `GET /api/v1/projects/{id}/actors`, `GET /api/v1/projects/{id}/artifacts`, `GET /api/v1/artifacts/{id}`, `GET /api/v1/artifacts/{id}/content`, `GET /api/v1/projects/{id}/validations`, `GET /api/v1/projects/{id}/rework-plans`, `GET /api/v1/rework-plans/{id}`, `POST /api/v1/rework-plans/{id}/close`, `GET /api/v1/projects/{id}/builds`, `GET /api/v1/projects/{id}/messages`, `POST /api/v1/tasks/{id}/dependencies`, `GET /api/v1/system/emergency-stop`, `POST /api/v1/system/emergency-stop`.
  - `GET /health` returns `{"status": "ok", "provider": get_settings().llm_provider, "emergency_stop": ...}`.
- Web UI: Served at `GET /` and `GET /ui` (static assets under `/static` from `src/multi_agent_sdlc/web/`), consuming `/api/v1/*` for full showcase interaction.
- Unified CLI: `sdlc` console script (`multi_agent_sdlc.cli:main`) supporting `--api-url` / local DB modes across `serve`, `demo`, `project`, `department`, `task`, `approval`, `rework`, `system`, `worker`, `dispatcher`, `bootstrap`.

## Code Layout
```
src/multi_agent_sdlc/
  api/schemas.py
  agents/{base.py, checkpointing.py, contracts.py, graphs.py, provider.py}
  communication/{contracts.py, outbox.py}
  core/{logging.py, settings.py}
  database/{migrations/versions/{0001_initial.py,0002_storefront.py,0003_governance_and_builds.py}, session.py}
  domain/{models.py, services.py}
  orchestration/{dependency_analysis.py, project_builder.py, sandbox.py, scheduler.py, state_transitions.py}
  security/{policy.py, tool_gateway.py}
  storage/artifact_store.py
  validation/{__init__.py, deterministic.py, semantic.py, service.py}
  web/{index.html, app.js, styles.css}
  bootstrap.py, cli.py, demo.py, dispatcher.py, main.py, worker.py
tests/
  test_api_e2e.py, test_mvs.py, test_postgres_scheduler_integration.py, test_project_builder.py
  (plus new unit/integration/security/cli/ui/e2e test modules)
```
