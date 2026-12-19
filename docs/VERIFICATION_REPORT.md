# Verification Report — 2026-12-12

## Checks run in the packaging environment

| Check | Result | Notes |
|---|---|---|
| `python -m compileall -q src tests` | PASS | All Python source and test files compile. |
| `UV_CACHE_DIR=.uv-cache uv lock --check` | PASS | Lockfile resolves 70 packages. |
| Focused pytest: dependency analysis, project builder, sandbox security | PASS — 21 tests | Includes DAG classification, generated-code host non-execution, Docker command restrictions, timeout cleanup, symlink-root rejection, and project builder behavior. |
| SQLite Alembic migration | PASS | A fresh temporary SQLite database migrated to `0003_governance_and_builds (head)`. |
| `node --check src/multi_agent_sdlc/web/app.js` | PASS | Dashboard JavaScript syntax check. |
| Python HTML parser on `src/multi_agent_sdlc/web/index.html` | PASS | Dashboard markup parsed successfully. |
| Manual malicious-test sandbox smoke check | PASS | A generated test intended to write a host marker was not executed; report was `SKIPPED` without a Docker sandbox image. |

## Checks not completed in this environment

- Full pytest suite: incomplete because LangGraph is not installed in the available Python runtime. The full run's collection/import failures trace to `ModuleNotFoundError: langgraph`; this is an environment dependency gap, not a passing full-suite result.
- Ruff lint/format and mypy: executables are not installed in this runtime, so the revised source was not rechecked with those tools here.
- PostgreSQL concurrency tests: not run because no PostgreSQL service/test database is accessible in this environment. On Windows, run them only against a separate `sdlc_test` database using `run-tests.ps1 -WithPostgres`.
- Docker sandbox image and actual isolated generated-project pytest: not run because Docker is unavailable in this runtime. On Windows with Docker Desktop, build it explicitly using `scripts/build-sandbox-image.ps1`.
- Live OpenAI/Azure model calls and real cloud deployment: not run. The default mock provider requires no paid credentials.

## Application boundaries

The Windows launcher prefers `uv sync --locked --extra dev` when `uv` is installed and falls back to pip. The delivered website is the local FastAPI-served SDLC dashboard at `/`, with Swagger API testing at `/docs`. All six department workflows run in deterministic mock mode. Development's generated project is currently a sample football-shirt shop template, not arbitrary general-purpose code generation. Testing produces a traceable test plan; it does not claim the generated product passed tests unless those tests actually run in the optional isolated Docker sandbox. Deployment produces release-readiness artifacts and does not deploy to a real cloud provider.

This is a local development/demo release, not production-ready software. The API's `X-Actor-Id` header is a local actor selector, not authentication. Keep the service bound to `127.0.0.1`.
