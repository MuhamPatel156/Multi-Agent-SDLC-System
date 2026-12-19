# Local Website and Testing Guide (Windows 11)

This repository already includes a browser-based dashboard served by FastAPI. It does not require a separate React/Vite development server.

## 1. Start the website

Open PowerShell in the extracted project folder and run:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
.\run-local.ps1
```

The first run creates `.env` from `.env.example` (SQLite + deterministic mock provider), creates `.venv`, installs the locked dependencies using `uv` when available (otherwise pip), applies migrations, and starts the local server.

Open these pages:

- Dashboard: <http://127.0.0.1:8000/>
- Interactive API/testing page (Swagger UI): <http://127.0.0.1:8000/docs>
- Health check: <http://127.0.0.1:8000/health>

Keep the PowerShell window open while using the website. Press `Ctrl+C` in that window to stop the server.

## 2. Populate the dashboard with a complete sample workflow

Open a second PowerShell window in the same project folder and run:

```powershell
.\run-demo.ps1
```

This creates a new sample project and exercises the six departments, manager reviews, validation, backward rework, build materialization, and the single-use human approval flow using the mock provider. It does not call a paid LLM or deploy anything. The generated sample build contains no product test suite, so its sandbox result is correctly reported as `SKIPPED` until a project with tests is verified in Docker.

Return to the dashboard and press **Refresh**. Select the sample project from the Project dropdown. The dashboard is the SDLC platform website; the football-shop files are a generated demo output under `.generated-projects/`, not a second site served by the platform. Generated output is never automatically executed on the host.

## 3. Explore the dashboard

The dashboard includes:

- Six-stage pipeline and project status.
- Department tasks, assignments, dependencies, submissions, and reviews.
- Artifact versions and content previews.
- Validation runs and Judge-Agent rework plans.
- Human-in-the-loop approvals.
- Materialized builds and sandbox reports.
- Messages and audit events.

The dashboard's actor selector is a local development identity switch, not authentication. Do not expose this application to the public internet.

## 4. Run the automated tests

Keep the server running; the tests use isolated temporary SQLite databases by default. In a second PowerShell window run:

```powershell
.\run-tests.ps1
```

This runs pytest, Ruff, mypy, and Python compilation. PostgreSQL concurrency tests are skipped unless you explicitly opt in using the isolated `sdlc_test` database; never point the test URL at your main `sdlc` database.

## 5. Optional Docker-isolated generated-project tests

Install/start Docker Desktop, then build the sandbox image once:

```powershell
.\scripts\build-sandbox-image.ps1
```

A generated build's tests will run only inside this container. Without Docker or the local sandbox image, static checks still run, but the overall verification status remains `SKIPPED`; it will not be reported as a verified build.

## Troubleshooting

- If Python is not found, install Python 3.13 or 3.14 and make sure the Windows `py` launcher is available.
- If dependency installation fails, check network access and whether your organization permits package installation into a project-local virtual environment. The launcher prefers `uv` when installed and falls back to pip. Do not disable Windows security controls to get around a policy block.
- If port 8000 is occupied, run `.\run-local.ps1 -Port 8010` and open `http://127.0.0.1:8010/`.
- If the launcher reports a non-SQLite database, it is deliberately refusing to migrate a possibly valuable PostgreSQL database. Use a new local SQLite `.env` for the first run, or explicitly verify a separate development database before opting in.
