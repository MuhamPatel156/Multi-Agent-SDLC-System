# Multi-Agent SDLC Platform

A governed, locally runnable Hierarchical, Judge-Governed Multi-Agent SDLC System. It uses a FastAPI modular monolith (`src/multi_agent_sdlc`), SQLAlchemy-backed authoritative business state, LangGraph role workflows across 6 departments (`REQUIREMENTS -> PLANNING -> SYSTEM_DESIGN -> DEVELOPMENT -> TESTING -> DEPLOYMENT`), a PostgreSQL transactional outbox and advisory-lock lease scheduler, 3-layer validation (`validation/`), Judge-Agent DAG rework coordinator, immutable filesystem artifact versions, persistent build/sandbox verification, a customer portal at `/` plus the team dashboard at `/operator` and `/ui`, and a unified `sdlc` CLI.

This is development software. The API's `X-Actor-Id` header is a local identity selector, not authentication. The development dashboard is intended for local demonstrations and testing, not public hosting. Keep the service bound to localhost; add real authentication, RBAC/SSO integration, backup/restore procedures, operational monitoring, and a production threat review before exposing it to external users. The Deployment department generates release-readiness artefacts; it does not deploy to a cloud provider. Development currently demonstrates project export with a deterministic football-shirt shop template; this is not a promise of arbitrary general-purpose code generation. The Testing department produces traceable test plans, while generated test files are executed only by the optional isolated Docker runner.

## Requirements

- Windows 11 with Python 3.13 or 3.14.
- `uv` or `pip` inside `.venv`.
- Local PostgreSQL (configured on `localhost:5433/sdlc` in `.env`, or Docker Compose on `5432`). SQLite (`sqlite:///./sdlc.db`) is the zero-service fallback when `.env` is absent.

The platform defaults to `LLM_PROVIDER=mock` (deterministic local mode). Hosted model calls are only made if you explicitly set `LLM_PROVIDER=openai` and provide `OPENAI_API_KEY` (and `OPENAI_ENDPOINT` for Azure Foundry `gpt-6-luna`) in `.env`.

## Quick start on Windows 11

The simplest local launch is:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
.\run-local.ps1
```

The launcher creates `.env` from `.env.example` when needed, creates a Python 3.13/3.14 virtual environment, installs the locked project and test dependencies (`uv sync --locked` when uv is available, otherwise pip), applies Alembic migrations to the configured development database, and starts the server bound to `127.0.0.1`.

Open the website in your browser:

- **Customer portal:** http://127.0.0.1:8000/
- **Team operations dashboard:** http://127.0.0.1:8000/operator
- **Interactive API testing (Swagger):** http://127.0.0.1:8000/docs
- **Health check:** http://127.0.0.1:8000/health

The default `.env.example` uses local SQLite and `LLM_PROVIDER=mock`; no PostgreSQL service or paid API key is required for the basic website and mock workflow. Keep the server bound to localhost. The launcher refuses to migrate a non-SQLite database unless you explicitly pass `-AllowNonSqliteDatabase` after verifying that it is a development database.

To choose a different port, use `.\run-local.ps1 -Port 8010` and open `http://127.0.0.1:8010/`.

For a complete sample dataset and a deterministic six-department showcase, open a second PowerShell window in the project folder and run:

```powershell
.\run-demo.ps1
```

Then press **Refresh** in the dashboard and select the sample project. See [`docs/LOCAL_TESTING_GUIDE.md`](docs/LOCAL_TESTING_GUIDE.md) for API/testing details and [`docs/VERIFICATION_REPORT.md`](docs/VERIFICATION_REPORT.md) for verification notes.

## Customer Portal

Open `http://127.0.0.1:8000/` to register or sign in. Customer accounts use an email and a password of at least 12 characters. Passwords are stored as salted scrypt hashes; sessions use an expiring, revocable HttpOnly cookie. After sign-in, describe a project in the chat-style composer (supports **20,000+ words**, up to `250,000` characters) or attach a `.txt`/`.md`/`.pdf` brief (up to 20 MB). Uploaded PDFs extract both selectable text and **Tesseract OCR text** from embedded images/diagrams and scanned pages (`POST /api/v1/customer/extract-pdf` and `POST /api/v1/operator/extract-pdf`). The customer sees their own projects, current stage, and current team tasks. No actor IDs or team controls are shown. Email verification and password reset are supported via SMTP (with a local dev outbox fallback when `SMTP_HOST` is unset).

Account project endpoints require a signed-in customer and only show projects owned by that account. Projects created before account ownership are not automatically attached to a new account; an import/claim screen for legacy projects is not yet included. Run the normal Alembic migration before using a database from an earlier version. The UI includes animated transitions and a light/dark theme toggle, and respects the operating system reduced-motion preference.

The operations dashboard remains at `/operator` (also `/ui`). Dispatcher and worker processes must be running for queued department work to progress.

## Team Operations Dashboard

1. **Start the Website**
   - Open PowerShell inside this folder (`multi-agent-sdlc-completed`) and run:
     ```powershell
     .\run-local.ps1 -AllowNonSqliteDatabase
     ```
     *(If using SQLite instead of PostgreSQL, run `.\run-local.ps1` without the flag.)*
   - Open `http://127.0.0.1:8000/operator` in your browser for team operations. Customers use `/`.
   - To stop the website, press `Ctrl+C` in that PowerShell window.

2. **Order a Customer Product**
   - Click **`+ Order Product`** in the top-right bar, enter the **Product Name** and **Customer Specification**, and click **`Launch Pipeline`**.
   - The dashboard automatically saves and selects your project's **Human Admin (`X-Actor-Id`)** in local storage so you can control and inspect the project immediately.

3. **Run & Monitor the 6-Department SDLC Pipeline Diagram**
   - The central **6-Department SDLC Pipeline Diagram** highlights the ordered product's real-time stage across:
     1. **Requirement Gathering** (`1 Manager · 2 Workers`)
     2. **Planning** (`1 Manager · 2 Workers`)
     3. **System Design** (`1 Manager · 3 Workers`)
     4. **Development** (`1 Manager · 5 Workers`)
     5. **Testing** (`1 Manager · 4 Workers`)
     6. **Deployment** (`1 Manager · 2 Workers`)
   - Use **`Start Product`**, **`Run Current Dept`**, **`Validate`**, and **`Advance Stage`** to step the pipeline forward, or click any department node in the diagram to inspect its progress in **Selected Department** (`Tasks Accepted`, `Validation`, `Builds Exported`, tasks, and validator summary).
   - Active failures, validation blockers, Judge rework warnings, sandbox build errors, or API errors appear automatically in the **Pipeline Health — Errors & Blockers** panel.

4. **Download the Completed Project ZIP**
   - Once all 6 departments pass (`RELEASE READY`, or after exporting a build with **`Export Build`**), a green **`Download Project ZIP`** button appears in the product action bar.
   - Click **`Download Project ZIP`** (ensure an authorized actor such as `Human Admin` or `Main Manager` is active in **`Operator Access`**) to download `<project-name>-<build_id>.zip`, containing the generated source files and a `README.md`.
   - You can also download via API:
     - `GET /api/v1/projects/{project_id}/download` (header `X-Actor-Id: <actor_id>`)
     - `GET /api/v1/projects/{project_id}/builds/{build_id}/download` (header `X-Actor-Id: <actor_id>`)

5. **Operator Access & Advanced Governance Controls**
   - Click **`Operator Access`** (top right) to switch `X-Actor-Id` roles (`Human Admin`, `Main Manager`, Department Managers, `Validator`, `Judge Agent`) or toggle **Emergency Stop**.
   - Expand **`Advanced Operator & Governance Controls`** at the bottom only when needed for manual task dependencies, human approvals (`HUMAN_APPROVE` / `REJECT`), artifact inspection, rework plans, build sandbox re-verification, or raw audit logs.

## Manual setup (PowerShell)

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn multi_agent_sdlc.main:app --host 127.0.0.1 --port 8000
```

### PostgreSQL (`localhost:5433`) & Migrations

In `.env`, configure:

```ini
DATABASE_URL=postgresql+psycopg://sdlc:<password>@localhost:5433/sdlc
LLM_PROVIDER=mock
```

Run Alembic migrations:

```powershell
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\alembic.exe current
```

For isolated PostgreSQL concurrency/integration tests (`tests/test_postgres_scheduler_integration.py`), create an isolated database `sdlc_test` and set:

```powershell
$env:SDLC_POSTGRES_TEST_URL = "postgresql+psycopg://sdlc:<password>@localhost:5433/sdlc_test"
```

## Run the Server & Web UI

```powershell
.\.venv\Scripts\sdlc.exe serve --host 127.0.0.1 --port 8000
```

- Web UI Dashboard: [http://127.0.0.1:8000/](http://127.0.0.1:8000/) (or `/ui`)
- OpenAPI Docs: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- Health telemetry: [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)

## Unified `sdlc` CLI

`sdlc` supports both local DB mode (default) and remote HTTP mode (`--api-url http://127.0.0.1:8000`):

```powershell
.\.venv\Scripts\sdlc.exe --help
.\.venv\Scripts\sdlc.exe demo
.\.venv\Scripts\sdlc.exe project list --pretty
.\.venv\Scripts\sdlc.exe project create --name "Demo" --description "Track deliverables" --pretty
.\.venv\Scripts\sdlc.exe department list --project-id <id> --actor-id <actor>
.\.venv\Scripts\sdlc.exe system health
.\.venv\Scripts\sdlc.exe --actor-id <admin> system emergency-stop status
```

## Showcase Demo (6 Departments + Judge Backward Rework + Sandbox)

```powershell
.\.venv\Scripts\sdlc.exe demo
```

The showcase demo runs deterministically in `mock` mode across all 6 departments (`REQUIREMENTS` through `DEPLOYMENT`), demonstrates revision tracking, triggers a Judge-Agent cross-stage backward rework DAG (`TESTING -> DEVELOPMENT`), exports the generated build to `.generated-projects/`, runs non-executing Python/JSON syntax checks, and consumes a single-use `PRODUCTION_DEPLOYMENT` HITL approval to reach `RELEASE_READY`. Generated projects in the current showcase contain no test suite, so the static checks are recorded but the overall sandbox result is `SKIPPED` rather than falsely claiming full build verification.

## Isolated Build Export & Sandbox Verification

After `DEVELOPMENT` passes validation, `main_manager` or `human_admin` can materialize an immutable build:

- `POST /api/v1/projects/{project_id}/build` (or `?run_sandbox=true` to run isolated verification)
- `GET /api/v1/projects/{project_id}/builds`
- `POST /api/v1/projects/{project_id}/builds/{build_id}/verify`

Sandbox verification (`orchestration/sandbox.py`) never imports or executes generated Python code on the host. It performs bounded, non-executing AST and JSON parsing first. If generated test files exist, they are executed only when the local image `multi-agent-sdlc-sandbox:python313` is available. The Docker runner uses no network, a read-only workspace, a non-root user, dropped Linux capabilities, no-new-privileges, PID/memory/CPU limits, a temporary filesystem, and a bounded timeout. It receives no host environment variables or secrets. If Docker or the image is unavailable—or the build contains no test files—the report marks the test suite `SKIPPED` and the overall status `SKIPPED` rather than claiming the build was tested. The build remains `MATERIALIZED`, not `VERIFIED`, until an isolated test run succeeds.

Build the isolated test image once (requires Docker Desktop and internet access for the image build):

```powershell
.\scripts\build-sandbox-image.ps1
```

Runtime verification never pulls the image automatically. The sandbox is not registered on `ToolGateway` or callable by agents. Docker isolation reduces risk but is not a guarantee against every container-runtime or kernel vulnerability; review generated source before use.

## Optional Hosted LLM (`OpenAIProvider`)

Set `LLM_PROVIDER=openai`, `OPENAI_API_KEY`, `OPENAI_MODEL` (e.g. `gpt-6-luna`), and `OPENAI_ENDPOINT` in `.env` to enable live structured Responses API calls using strict JSON schemas (`strict: True`), reasoning-token headroom, fence stripping, bounded retries, and sanitized HTTP error diagnostics.

## Production Deployment & CI

See [`docs/PRODUCTION_DEPLOYMENT.md`](docs/PRODUCTION_DEPLOYMENT.md) for the full production runbook. Highlights:

- **Fail-closed production config (`APP_ENV=production`):** Requires non-SQLite `DATABASE_URL`, `OPERATOR_AUTH_SECRET` (32+ chars), and `OPERATOR_API_KEY` (16+ chars); rejects raw `X-Actor-Id` headers (`401`) and enforces signed Bearer/HttpOnly cookie auth (`POST /api/v1/operator/auth/login`, `GET /api/v1/operator/auth/me`, and **Operator Access → Sign In** in `/operator`).
- **Hardening & observability:** Database-backed rate limiting (`rate_limit_buckets`), CSRF origin checks, security response headers, sanitized HTTP 500 handler, structured JSON logs, `/health` + `/ready` probes, and graceful `SIGTERM`/`SIGINT` shutdown across `api`, `dispatcher`, and `worker-loop`.
- **Customer account emails:** SMTP-backed email verification and password reset (with session revocation on reset); falls back to an in-memory dev outbox when `SMTP_HOST` is unset.
- **Container stack (Docker Compose + Caddy TLS):**
  ```powershell
  docker compose --profile prod up --build -d
  ```
- **PostgreSQL backups & restore:** `.\scripts\backup-db.ps1` and `.\scripts\restore-db.ps1 -BackupFile <file> -ConfirmRestore`.
- **GitHub Actions CI:** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs `ruff format --check`, `ruff check`, `mypy src --check-untyped-defs`, `compileall`, `node --check`, and `pytest` on push/PR.

## Verification Suite

Run the standard local checks with:

```powershell
.\run-tests.ps1
```

For PostgreSQL concurrency/integration tests, first create a separate `sdlc_test` database and set `SDLC_POSTGRES_TEST_URL`, then run:

```powershell
.\run-tests.ps1 -WithPostgres
```

The script refuses to run PostgreSQL tests unless the configured URL ends in `/sdlc_test`; never target the primary `sdlc` database with tests.

Manual equivalents:

```powershell
.\.venv\Scripts\python.exe -m pytest -v -rs
.\.venv\Scripts\python.exe -m ruff format --check src tests
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m mypy src --check-untyped-defs
.\.venv\Scripts\python.exe -m compileall -q src tests
```
