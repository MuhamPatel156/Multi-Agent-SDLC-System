# Production Deployment Runbook

## 1. Required Environment Variables (`APP_ENV=production`)

Set these in `.env` or your container secret store (never commit `.env`):

```ini
APP_ENV=production
DATABASE_URL=postgresql+psycopg://sdlc:<strong-password>@postgres:5432/sdlc
OPERATOR_AUTH_SECRET=<at-least-32-random-characters>
OPERATOR_API_KEY=<at-least-16-random-characters>
APP_PUBLIC_URL=https://sdlc.example.com
SITE_ADDRESS=sdlc.example.com
CORS_ORIGINS=https://sdlc.example.com
RATE_LIMIT_AUTH_PER_MINUTE=20
LOG_LEVEL=INFO

# SMTP for customer email verification and password reset
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=<smtp-user>
SMTP_PASSWORD=<smtp-password>
SMTP_FROM=noreply@example.com
SMTP_USE_TLS=true

# Optional hosted LLM
LLM_PROVIDER=mock
# LLM_PROVIDER=openai
# OPENAI_API_KEY=<key>
# OPENAI_MODEL=gpt-6-luna
# OPENAI_ENDPOINT=
```

The API fails closed on startup if `APP_ENV=production` is used with SQLite, a short `OPERATOR_AUTH_SECRET`, or a short `OPERATOR_API_KEY`.

## 2. Containerized Stack (Docker Compose + Caddy TLS)

```powershell
docker compose --profile prod up --build -d
```

Services started:
- `postgres` (PostgreSQL 18 with healthcheck and persistent volume)
- `api` (runs `alembic upgrade head`, then `uvicorn --proxy-headers` as non-root user `sdlc`, graceful 15s shutdown)
- `dispatcher` (`sdlc dispatcher`, graceful `SIGTERM`/`SIGINT` shutdown)
- `worker` (`sdlc worker-loop`, polls all active projects/workers with graceful `SIGTERM`/`SIGINT` shutdown)
- `proxy` (Caddy 2 TLS reverse proxy using `docker/caddy/Caddyfile`)

## 3. Probes & Monitoring

- **Liveness:** `GET /health`
- **Readiness:** `GET /ready` (verifies database `SELECT 1` and writable storage paths)
- **Logs:** Single-line structured JSON via `multi_agent_sdlc` loggers with `X-Correlation-ID` on every HTTP request.

## 4. Operator Authentication in Production

Raw `X-Actor-Id` headers are rejected (`401`) when `APP_ENV=production`. Operators sign in via:
- **Web UI (`/operator`):** Open **Operator Access**, enter `Actor ID` and `Operator API Key`, and click **Sign In** (sets `sdlc_operator_session` HttpOnly cookie).
- **API:** `POST /api/v1/operator/auth/login` with `{"actor_id": "...", "api_key": "..."}` and pass `Authorization: Bearer <access_token>`.

## 5. Database Backups & Restore

```powershell
.\scripts\backup-db.ps1 -OutputDir backups -Port 5433
.\scripts\restore-db.ps1 -BackupFile backups\sdlc-YYYYMMDD-HHMMSS.dump -Port 5433 -ConfirmRestore
```
