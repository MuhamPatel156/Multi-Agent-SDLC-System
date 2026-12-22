import hmac
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import NoReturn
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from multi_agent_sdlc.api.aetherforge import router as aetherforge_router
from multi_agent_sdlc.api.schemas import (
    ActorOut,
    ApprovalDecision,
    ApprovalRequest,
    ArtifactContentOut,
    ArtifactDetailOut,
    ArtifactInput,
    ArtifactOut,
    ArtifactVersionOut,
    ClarificationInput,
    ClarificationReply,
    CustomerHumanReviewInput,
    CustomerLogin,
    CustomerPasswordResetConfirm,
    CustomerPasswordResetRequest,
    CustomerProjectCreate,
    CustomerRegister,
    CustomerVerifyConfirm,
    EmergencyStopInput,
    EmergencyStopOut,
    HealthOut,
    JudgeReview,
    MessageOut,
    OperatorLogin,
    ProjectBuildOut,
    ProjectCreate,
    ProjectOut,
    ReviewInput,
    ReworkCloseInput,
    ReworkInput,
    ReworkPlanOut,
    ReworkPlanTaskOut,
    SubmitTask,
    TaskDependencyInput,
    TaskDependencyOut,
    TaskOut,
    TransitionInput,
    ValidationRunOut,
)
from multi_agent_sdlc.communication.email import send_email
from multi_agent_sdlc.core.limits import MAX_UPLOAD_BYTES
from multi_agent_sdlc.core.logging import configure_logging
from multi_agent_sdlc.core.settings import get_settings, validate_production_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import engine, get_db
from multi_agent_sdlc.documents.pdf_extractor import PdfExtractionError, extract_pdf_text_and_ocr
from multi_agent_sdlc.domain.models import (
    Actor,
    AgentRun,
    Approval,
    Artifact,
    ArtifactVersion,
    AuditEvent,
    CustomerAccount,
    CustomerSession,
    Department,
    Message,
    Project,
    ProjectBuild,
    Review,
    ReworkPlan,
    ReworkPlanTask,
    Submission,
    SubmissionArtifact,
    Task,
    TaskAssignment,
    TaskAttempt,
    ValidationRun,
    WorkflowEvent,
    WorkPackage,
)
from multi_agent_sdlc.domain.services import (
    add_dependency,
    answer_clarification,
    authorize_rework_plan,
    block_task,
    close_rework_plan,
    create_artifact_version,
    create_project,
    create_rework_plan,
    decide_approval,
    ensure_running,
    get_emergency_stop_state,
    get_project_audit_events,
    is_emergency_stop_active,
    project_tasks,
    request_approval,
    request_clarification,
    review_judge_report,
    review_submission,
    set_emergency_stop,
    start_deployment,
    start_development,
    start_planning,
    start_project,
    start_system_design,
    start_testing,
    submit_task,
    transition_stage,
)
from multi_agent_sdlc.orchestration.project_builder import (
    build_and_persist_project,
    ensure_completed_project_zip,
    verify_existing_build,
)
from multi_agent_sdlc.orchestration.state_transitions import transition_department
from multi_agent_sdlc.security.customer_auth import (
    SESSION_COOKIE,
    consume_customer_token,
    get_optional_customer,
    issue_customer_token,
    issue_session,
    password_hash,
    require_customer,
    revoke_all_customer_sessions,
    token_digest,
    validate_same_origin,
    verify_password,
)
from multi_agent_sdlc.security.operator_auth import (
    OPERATOR_COOKIE,
    issue_operator_token,
    optional_operator_actor,
    require_operator_actor,
)
from multi_agent_sdlc.security.policy import Denied, authorize, authorize_system_action
from multi_agent_sdlc.security.rate_limit import check_rate_limit_db, rate_limiter
from multi_agent_sdlc.storage.artifact_store import LocalArtifactStore
from multi_agent_sdlc.validation.service import validate_department


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_production_settings(settings)
    if settings.app_env == "development":
        Base.metadata.create_all(engine)
    api_logger.info("Multi-Agent SDLC API started (env=%s).", settings.app_env)
    try:
        yield
    finally:
        engine.dispose()
        api_logger.info("Multi-Agent SDLC API shut down cleanly.")


app = FastAPI(title="Multi-Agent SDLC Platform", version="0.1.0", lifespan=lifespan)
app.include_router(aetherforge_router)
api_logger = logging.getLogger("multi_agent_sdlc.api")

_cors_origins = get_settings().parsed_cors_origins()
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Actor-Id", "X-Correlation-ID"],
    )

WEB_DIR = Path(__file__).resolve().parent / "web"
if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/", include_in_schema=False)
@app.get("/customer", include_in_schema=False)
@app.get("/app", include_in_schema=False)
def customer_index():
    af_path = WEB_DIR / "aetherforge.html"
    if af_path.is_file():
        return FileResponse(af_path)
    path = WEB_DIR / "customer.html"
    if not path.is_file():
        raise HTTPException(404, "Customer portal assets not found")
    return FileResponse(path)


@app.get("/operator", include_in_schema=False)
@app.get("/ui", include_in_schema=False)
def ui_index():
    index_path = WEB_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(404, "Team workspace assets not found")
    return FileResponse(index_path)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    trace_id = getattr(request.state, "correlation_id", str(uuid4()))
    api_logger.error(
        "Unhandled exception on %s %s (correlation_id=%s): %s",
        request.method,
        request.url.path,
        trace_id,
        type(exc).__name__,
        exc_info=exc,
    )
    return JSONResponse(
        {"detail": "Internal server error", "correlation_id": trace_id},
        status_code=500,
        headers={"X-Correlation-ID": trace_id},
    )


def _check_request_rate_limit(rl_key: str, limit: int) -> tuple[bool, int]:
    db_provider = app.dependency_overrides.get(get_db, get_db)
    db_gen = db_provider()
    try:
        rl_db = next(db_gen)
        return check_rate_limit_db(rl_db, rl_key, limit)
    except Exception:
        return rate_limiter.check(rl_key, limit)
    finally:
        try:
            db_gen.close()
        except Exception:
            pass


@app.middleware("http")
async def request_trace(request: Request, call_next):
    settings = get_settings()
    try:
        trace_id = str(UUID(request.headers.get("X-Correlation-ID", "")))
    except ValueError:
        trace_id = str(uuid4())
    request.state.correlation_id = trace_id

    client_ip = request.client.host if request.client else "unknown"
    path = request.url.path
    if path.startswith("/api/v1/customer/auth/") or path.startswith("/api/v1/operator/auth/"):
        allowed, retry_after = _check_request_rate_limit(
            f"auth:{client_ip}", settings.rate_limit_auth_per_minute
        )
        if not allowed:
            return JSONResponse(
                {"detail": "Too many authentication requests. Please retry shortly."},
                status_code=429,
                headers={"Retry-After": str(retry_after), "X-Correlation-ID": trace_id},
            )
    elif path.startswith("/api/"):
        allowed, retry_after = _check_request_rate_limit(
            f"api:{client_ip}", settings.rate_limit_api_per_minute
        )
        if not allowed:
            return JSONResponse(
                {"detail": "Rate limit exceeded. Please retry shortly."},
                status_code=429,
                headers={"Retry-After": str(retry_after), "X-Correlation-ID": trace_id},
            )

    started = perf_counter()
    response = await call_next(request)
    response.headers["X-Correlation-ID"] = trace_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    is_preview = path.startswith("/api/v1/customer/projects/") and "/preview" in path
    response.headers["X-Frame-Options"] = "SAMEORIGIN" if is_preview else "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/") or path in {"/", "/app", "/customer", "/operator", "/ui"}:
        response.headers["Cache-Control"] = "no-cache"
    if settings.app_env.lower() == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    api_logger.info(
        json.dumps(
            {
                "event": "http_request",
                "correlation_id": trace_id,
                "method": request.method,
                "path": path,
                "status_code": response.status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
            }
        )
    )
    return response


def _deny_and_commit(
    db: Session,
    exc: Exception,
    *,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    project_id: str | None = None,
    task_id: str | None = None,
) -> NoReturn:
    """Roll back any partial business writes, persist DENY audit(s), and raise HTTP 403."""
    pending_denies = [
        {
            "actor_id": obj.actor_id,
            "action": obj.action,
            "resource_type": obj.resource_type,
            "resource_id": obj.resource_id,
            "decision": obj.decision,
            "reason": obj.reason,
            "project_id": obj.project_id,
            "task_id": obj.task_id,
            "approval_id": obj.approval_id,
            "metadata_json": dict(obj.metadata_json or {}),
        }
        for obj in db.new
        if isinstance(obj, AuditEvent) and obj.decision == "DENY"
    ]
    db.rollback()
    if pending_denies:
        for entry in pending_denies:
            db.add(AuditEvent(**entry))
    else:
        db.add(
            AuditEvent(
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                project_id=project_id,
                task_id=task_id,
                decision="DENY",
                reason=str(exc)[:500],
            )
        )
    db.commit()
    raise HTTPException(403, str(exc)) from exc


@app.get("/health", response_model=HealthOut)
def health(db: Session = Depends(get_db)):
    provider = get_settings().llm_provider
    return HealthOut(
        status="ok",
        provider=provider,
        llm_provider=provider,
        emergency_stop=is_emergency_stop_active(db),
    )


@app.get("/ready")
def ready(db: Session = Depends(get_db)):
    """Readiness probe verifying database connectivity and storage directories."""
    settings = get_settings()
    try:
        db.execute(text("SELECT 1"))
        settings.artifact_root.mkdir(parents=True, exist_ok=True)
        settings.generated_project_root.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        api_logger.error("Readiness check failed: %s", exc)
        return JSONResponse({"status": "unavailable", "database": "error"}, status_code=503)
    return {"status": "ready", "database": "ok", "env": settings.app_env}


@app.post("/api/v1/operator/auth/login")
def operator_login(
    body: OperatorLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """Issue a signed operator token and HttpOnly session cookie."""
    validate_same_origin(request)
    settings = get_settings()
    expected_key = settings.operator_api_key.strip()
    if not expected_key:
        raise HTTPException(503, "Operator API key login is not configured.")
    if not hmac.compare_digest(body.api_key, expected_key):
        raise HTTPException(401, "Invalid operator credentials.")
    actor = db.get(Actor, body.actor_id)
    if not actor or actor.status != "ACTIVE":
        raise HTTPException(401, "Unknown or inactive operator actor.")
    token = issue_operator_token(actor.id, settings)
    response.set_cookie(
        OPERATOR_COOKIE,
        token,
        max_age=settings.operator_token_ttl_seconds,
        httponly=True,
        secure=settings.app_env.lower() not in {"development", "test"},
        samesite="lax",
        path="/",
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.operator_token_ttl_seconds,
        "actor_id": actor.id,
        "role": actor.role,
    }


@app.post("/api/v1/operator/auth/logout", status_code=204)
def operator_logout(request: Request, response: Response):
    validate_same_origin(request)
    response.delete_cookie(
        OPERATOR_COOKIE,
        path="/",
        httponly=True,
        secure=get_settings().app_env.lower() not in {"development", "test"},
        samesite="lax",
    )
    response.status_code = 204
    return response


@app.get("/api/v1/operator/auth/me")
def operator_me(
    actor_id: str | None = Depends(optional_operator_actor),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    if not actor_id:
        return {
            "authenticated": False,
            "app_env": settings.app_env,
            "actor_id": None,
            "role": None,
        }
    actor = db.get(Actor, actor_id)
    return {
        "authenticated": bool(actor and actor.status == "ACTIVE"),
        "app_env": settings.app_env,
        "actor_id": actor_id,
        "role": actor.role if actor else None,
    }


@app.get("/api/v1/system/emergency-stop", response_model=EmergencyStopOut)
def get_emergency_stop(
    x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    try:
        authorize_system_action(db, x_actor_id, "emergency_stop_read")
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="emergency_stop_read",
            resource_type="system",
            resource_id="emergency_stop",
        )
    return get_emergency_stop_state(db)


@app.post("/api/v1/system/emergency-stop", response_model=EmergencyStopOut)
def post_emergency_stop(
    body: EmergencyStopInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        state = set_emergency_stop(db, x_actor_id, body.enabled, body.reason)
        db.commit()
        return state
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="emergency_stop_write",
            resource_type="system",
            resource_id="emergency_stop",
        )


@app.get("/api/v1/projects", response_model=list[ProjectOut])
def list_projects(
    x_actor_id: str | None = Depends(optional_operator_actor),
    db: Session = Depends(get_db),
):
    if get_settings().app_env.lower() == "production" and not x_actor_id:
        raise HTTPException(401, "Operator authentication required.")
    if x_actor_id:
        actor = db.get(Actor, x_actor_id)
        if not actor or actor.status != "ACTIVE":
            _deny_and_commit(
                db,
                PermissionError("Unknown or inactive actor"),
                actor_id=x_actor_id,
                action="list_projects",
                resource_type="project",
                resource_id="all",
            )
        if actor.project_id:
            project = db.get(Project, actor.project_id)
            return [project] if project else []
        return []
    return list(db.scalars(select(Project).order_by(Project.created_at.desc())).all())


@app.post("/api/v1/projects", status_code=201)
def post_project(
    body: ProjectCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    settings = get_settings()
    if settings.app_env.lower() == "production":
        api_key = request.headers.get("X-Operator-API-Key", "")
        if not settings.operator_api_key or not hmac.compare_digest(
            api_key, settings.operator_api_key
        ):
            raise HTTPException(401, "Valid X-Operator-API-Key required in production.")
    try:
        ensure_running(db)
        project, identities = create_project(db, body.name, body.description)
        db.commit()
        return {"project": project, "identities": identities}
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id="system",
            action="create_project",
            resource_type="project",
            resource_id="new",
        )


def _set_customer_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        secure=get_settings().app_env.lower() not in {"development", "test"},
        samesite="lax",
        path="/",
    )


@app.post("/api/v1/customer/auth/register", status_code=201)
def register_customer(
    body: CustomerRegister,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    if db.scalar(select(CustomerAccount).where(CustomerAccount.email == body.email)):
        raise HTTPException(409, "An account with this email already exists.")
    account = CustomerAccount(
        email=body.email,
        password_hash=password_hash(body.password),
        full_name=(body.full_name or "").strip() or None,
        company_name=(body.company_name or "").strip() or None,
        role=(body.role or "").strip() or None,
    )
    db.add(account)
    try:
        db.flush()
        token = issue_session(db, account)
        verify_token = issue_customer_token(db, account, "EMAIL_VERIFY", ttl_minutes=60)
        created_project_id: str | None = None
        if body.objective and len(body.objective.strip()) >= 20:
            proj_name = (body.company_name or "").strip() or "My AetherForge Project"
            proj, _identities = create_project(
                db,
                proj_name[:200],
                body.objective.strip(),
            )
            proj.customer_account_id = account.id
            created_project_id = proj.id
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "An account with this email already exists.") from exc
    public_url = get_settings().app_public_url.rstrip("/")
    send_email(
        account.email,
        "Verify your AetherForge email",
        (
            "Use this verification token to confirm your email address:\n\n"
            f"Token: {verify_token}\n"
            f"Portal: {public_url}/\n"
        ),
    )
    _set_customer_cookie(response, token)
    return {
        "customer": {
            "email": account.email,
            "full_name": account.full_name,
            "company_name": account.company_name,
            "role": account.role,
            "email_verified": account.email_verified_at is not None,
        },
        "project_id": created_project_id,
    }


@app.post("/api/v1/customer/auth/login")
def login_customer(
    body: CustomerLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    account = db.scalar(select(CustomerAccount).where(CustomerAccount.email == body.email))
    if (
        not account
        or account.status != "ACTIVE"
        or not verify_password(body.password, account.password_hash)
    ):
        raise HTTPException(401, "Email or password is incorrect.")
    token = issue_session(db, account)
    db.commit()
    _set_customer_cookie(response, token)
    return {
        "customer": {
            "email": account.email,
            "full_name": account.full_name,
            "company_name": account.company_name,
            "role": account.role,
            "email_verified": account.email_verified_at is not None,
        }
    }


@app.post("/api/v1/customer/auth/logout", status_code=204)
def logout_customer(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        session = db.scalar(
            select(CustomerSession).where(CustomerSession.token_hash == token_digest(token))
        )
        if session and session.revoked_at is None:
            session.revoked_at = datetime.now(UTC)
            db.commit()
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=get_settings().app_env.lower() not in {"development", "test"},
        samesite="lax",
    )
    response.status_code = 204
    return response


@app.get("/api/v1/customer/auth/me")
def current_customer(account: CustomerAccount = Depends(require_customer)):
    return {
        "customer": {
            "email": account.email,
            "full_name": account.full_name,
            "company_name": account.company_name,
            "role": account.role,
            "email_verified": account.email_verified_at is not None,
        }
    }


@app.post("/api/v1/customer/auth/verify-email/request")
def request_customer_email_verification(
    request: Request,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    if account.email_verified_at is not None:
        return {"status": "already_verified"}
    verify_token = issue_customer_token(db, account, "EMAIL_VERIFY", ttl_minutes=60)
    db.commit()
    public_url = get_settings().app_public_url.rstrip("/")
    send_email(
        account.email,
        "Verify your Multi-Agent SDLC email",
        (
            "Use this verification token to confirm your email address:\n\n"
            f"Token: {verify_token}\n"
            f"Portal: {public_url}/\n"
        ),
    )
    return {"status": "verification_sent"}


@app.post("/api/v1/customer/auth/verify-email/confirm")
def confirm_customer_email_verification(
    body: CustomerVerifyConfirm,
    request: Request,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    account = consume_customer_token(db, body.token, "EMAIL_VERIFY")
    if account is None:
        raise HTTPException(400, "Invalid or expired verification token.")
    if account.email_verified_at is None:
        account.email_verified_at = datetime.now(UTC)
    db.commit()
    return {"status": "verified", "email": account.email}


@app.post("/api/v1/customer/auth/password-reset/request")
def request_customer_password_reset(
    body: CustomerPasswordResetRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    account = db.scalar(select(CustomerAccount).where(CustomerAccount.email == body.email))
    if account and account.status == "ACTIVE":
        reset_token = issue_customer_token(db, account, "PASSWORD_RESET", ttl_minutes=30)
        db.commit()
        public_url = get_settings().app_public_url.rstrip("/")
        send_email(
            account.email,
            "Reset your Multi-Agent SDLC password",
            (
                "Use this single-use token to reset your password (expires in 30 minutes):\n\n"
                f"Token: {reset_token}\n"
                f"Portal: {public_url}/\n"
            ),
        )
    # Always return a generic response to avoid account enumeration.
    return {
        "status": "reset_requested",
        "message": "If an active account exists for that email, a reset token has been sent.",
    }


@app.post("/api/v1/customer/auth/password-reset/confirm")
def confirm_customer_password_reset(
    body: CustomerPasswordResetConfirm,
    request: Request,
    db: Session = Depends(get_db),
):
    validate_same_origin(request)
    account = consume_customer_token(db, body.token, "PASSWORD_RESET")
    if account is None:
        raise HTTPException(400, "Invalid or expired password reset token.")
    account.password_hash = password_hash(body.new_password)
    revoke_all_customer_sessions(db, account.id)
    db.commit()
    return {"status": "password_updated"}


async def _read_pdf_upload(request: Request) -> tuple[bytes, str]:
    """Read raw application/pdf bytes (or multipart file upload) with a bounded size cap."""
    content_type = (request.headers.get("content-type") or "").lower()
    filename = request.headers.get("x-filename") or "requirements.pdf"
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(400, "Attach a PDF file under the 'file' form field.")
        filename = getattr(upload, "filename", None) or filename
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
    else:
        data = await request.body()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            413, f"PDF exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit."
        )
    return data, filename


@app.post("/api/v1/operator/extract-pdf")
async def operator_extract_pdf(
    request: Request,
    _x_actor_id: str = Depends(require_operator_actor),
):
    """Extract selectable text and OCR text from images/scanned pages in a PDF brief."""
    validate_same_origin(request)
    data, filename = await _read_pdf_upload(request)
    try:
        result = extract_pdf_text_and_ocr(data, filename=filename)
    except PdfExtractionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "text": result.text,
        "word_count": result.word_count,
        "char_count": result.char_count,
        "page_count": result.page_count,
        "ocr_pages": result.ocr_pages,
        "ocr_images": result.ocr_images,
        "ocr_available": result.ocr_available,
        "truncated": result.truncated,
        "warnings": result.warnings,
    }


@app.post("/api/v1/customer/extract-pdf")
async def customer_extract_pdf(
    request: Request,
    _account: CustomerAccount = Depends(require_customer),
):
    """Customer PDF text + image OCR extraction endpoint."""
    validate_same_origin(request)
    data, filename = await _read_pdf_upload(request)
    try:
        result = extract_pdf_text_and_ocr(data, filename=filename)
    except PdfExtractionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "text": result.text,
        "word_count": result.word_count,
        "char_count": result.char_count,
        "page_count": result.page_count,
        "ocr_pages": result.ocr_pages,
        "ocr_images": result.ocr_images,
        "ocr_available": result.ocr_available,
        "truncated": result.truncated,
        "warnings": result.warnings,
    }


@app.get("/api/v1/customer/projects")
def list_customer_projects(
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    projects = db.scalars(
        select(Project)
        .where(
            Project.customer_account_id == account.id,
            Project.status != "REMOVED",
        )
        .order_by(Project.updated_at.desc())
    ).all()
    return {
        "projects": [
            {
                "tracking_code": item.id,
                "name": item.name,
                "current_stage": item.current_stage,
                "status": item.status,
                "updated_at": item.updated_at.isoformat(),
            }
            for item in projects
        ]
    }


@app.post("/api/v1/customer/projects", status_code=201)
def post_customer_project(
    body: CustomerProjectCreate,
    request: Request,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Customer entry point. Keep internal actor identities out of the public response."""
    validate_same_origin(request)
    try:
        ensure_running(db)
        project, identities = create_project(db, body.name, body.requirements)
        project.customer_account_id = account.id
        start_project(db, project.id, identities["human_admin"])
        db.commit()
        return {
            "tracking_code": project.id,
            "name": project.name,
            "current_stage": project.current_stage,
            "status": project.status,
        }
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(503, "New projects are temporarily paused.") from exc
    except (LookupError, ValueError) as exc:
        db.rollback()
        raise HTTPException(
            409,
            "We could not start this project. Please review the brief and retry.",
        ) from exc


@app.get("/api/v1/customer/projects/{project_id}")
def get_customer_project(
    project_id: str,
    account: CustomerAccount | None = Depends(get_optional_customer),
    db: Session = Depends(get_db),
):
    """Read-only status; owned projects require the matching customer account."""
    project = db.get(Project, project_id)
    if not project or project.status == "REMOVED":
        raise HTTPException(404, "Project not found. Check the tracking code and try again.")
    if project.customer_account_id and (
        account is None or account.id != project.customer_account_id
    ):
        raise HTTPException(404, "Project not found. Check the tracking code and try again.")
    departments = list(
        db.scalars(
            select(Department)
            .where(Department.project_id == project_id)
            .order_by(Department.sequence)
        ).all()
    )
    current_department = next(
        (item for item in departments if item.department_code == project.current_stage), None
    )
    work = project_tasks(db, project_id, project.current_stage)
    dept_by_id = {d.id: d for d in departments}

    # Fetch all tasks across all 6 departments so the customer sees every step.
    all_task_rows = db.execute(
        select(Task, WorkPackage.department_id)
        .join(WorkPackage, Task.work_package_id == WorkPackage.id)
        .join(Department, WorkPackage.department_id == Department.id)
        .where(Department.project_id == project_id)
        .order_by(Department.sequence, Task.created_at)
    ).all()
    all_task_ids = [t.id for t, _did in all_task_rows]

    assignments_by_task: dict[str, TaskAssignment] = {}
    attempts_by_task: dict[str, list[TaskAttempt]] = {}
    runs_by_task: dict[str, list[AgentRun]] = {}
    subs_by_attempt: dict[str, Submission] = {}
    reviews_by_sub: dict[str, list[Review]] = {}
    if all_task_ids:
        for asg in db.scalars(
            select(TaskAssignment).where(
                TaskAssignment.task_id.in_(all_task_ids),
                TaskAssignment.ended_at.is_(None),
            )
        ).all():
            assignments_by_task[asg.task_id] = asg
        all_attempts = list(
            db.scalars(
                select(TaskAttempt)
                .where(TaskAttempt.task_id.in_(all_task_ids))
                .order_by(TaskAttempt.attempt_number)
            ).all()
        )
        attempt_ids = [a.id for a in all_attempts]
        for att in all_attempts:
            attempts_by_task.setdefault(att.task_id, []).append(att)
        for run in db.scalars(
            select(AgentRun).where(AgentRun.task_id.in_(all_task_ids)).order_by(AgentRun.started_at)
        ).all():
            if run.task_id is not None:
                runs_by_task.setdefault(run.task_id, []).append(run)
        if attempt_ids:
            all_subs = list(
                db.scalars(select(Submission).where(Submission.attempt_id.in_(attempt_ids))).all()
            )
            sub_ids = [s.id for s in all_subs]
            for s in all_subs:
                subs_by_attempt[s.attempt_id] = s
            if sub_ids:
                for rev in db.scalars(
                    select(Review)
                    .where(Review.submission_id.in_(sub_ids))
                    .order_by(Review.reviewed_at)
                ).all():
                    reviews_by_sub.setdefault(rev.submission_id, []).append(rev)

    # Validation runs per department
    all_validations = list(
        db.scalars(
            select(ValidationRun)
            .where(ValidationRun.department_id.in_(list(dept_by_id.keys())))
            .order_by(ValidationRun.created_at)
        ).all()
        if dept_by_id
        else []
    )
    latest_val_by_dept: dict[str, ValidationRun] = {}
    for v in all_validations:
        latest_val_by_dept[v.department_id] = v

    # Rework plans and builds
    rework_plans = list(
        db.scalars(
            select(ReworkPlan)
            .where(ReworkPlan.project_id == project_id)
            .order_by(ReworkPlan.created_at)
        ).all()
    )
    builds = list(
        db.scalars(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project_id)
            .order_by(ProjectBuild.created_at)
        ).all()
    )
    wf_events = list(
        db.scalars(
            select(WorkflowEvent)
            .where(WorkflowEvent.project_id == project_id)
            .order_by(WorkflowEvent.created_at)
        ).all()
    )

    # Build customer-safe per-step rows & chronological timeline (no actor IDs/secrets)
    all_steps: list[dict] = []
    timeline: list[dict] = [
        {
            "timestamp": project.created_at.isoformat(),
            "kind": "project",
            "stage": "REQUIREMENTS",
            "title": "Project created",
            "detail": f"Received brief ({len((project.description or '').split()):,} words).",
            "status": "DONE",
        }
    ]
    for ev in wf_events:
        timeline.append(
            {
                "timestamp": ev.created_at.isoformat(),
                "kind": "stage",
                "stage": ev.to_stage,
                "title": f"Moved from {ev.from_stage.replace('_', ' ').title()} to "
                f"{ev.to_stage.replace('_', ' ').title()}",
                "detail": "Quality checks passed and the next stage opened.",
                "status": "DONE",
            }
        )

    for task, dept_id in all_task_rows:
        dept = dept_by_id.get(dept_id)
        dept_code = dept.department_code if dept else project.current_stage
        asg_row = assignments_by_task.get(task.id)
        atts = attempts_by_task.get(task.id, [])
        runs = runs_by_task.get(task.id, [])
        latest_att = atts[-1] if atts else None
        latest_sub = subs_by_attempt.get(latest_att.id) if latest_att else None
        latest_revs = reviews_by_sub.get(latest_sub.id, []) if latest_sub else []
        latest_rev = latest_revs[-1] if latest_revs else None
        latest_run = runs[-1] if runs else None
        duration_s = (
            round(latest_run.latency_ms / 1000, 1)
            if latest_run and latest_run.latency_ms is not None
            else None
        )
        all_steps.append(
            {
                "id": task.id,
                "department": dept_code,
                "title": task.title,
                "status": task.status,
                "delivery_status": asg_row.delivery_status if asg_row else None,
                "attempt_count": task.attempt_count,
                "duration_seconds": duration_s,
                "summary": (latest_sub.summary or "")[:240] if latest_sub else "",
                "review_decision": latest_rev.decision if latest_rev else None,
                "updated_at": task.updated_at.isoformat() if task.updated_at else None,
            }
        )
        for att in atts:
            if att.started_at:
                timeline.append(
                    {
                        "timestamp": att.started_at.isoformat(),
                        "kind": "task_start",
                        "stage": dept_code,
                        "title": f"Started: {task.title}",
                        "detail": f"Attempt #{att.attempt_number}",
                        "status": "ACTIVE" if att.status == "RUNNING" else "DONE",
                    }
                )
            sub = subs_by_attempt.get(att.id)
            if sub and sub.created_at:
                timeline.append(
                    {
                        "timestamp": sub.created_at.isoformat(),
                        "kind": "submission",
                        "stage": dept_code,
                        "title": f"Finished work: {task.title}",
                        "detail": (sub.summary or "Draft submitted for review.")[:180],
                        "status": "DONE",
                    }
                )
                for rev in reviews_by_sub.get(sub.id, []):
                    timeline.append(
                        {
                            "timestamp": rev.reviewed_at.isoformat(),
                            "kind": "review",
                            "stage": dept_code,
                            "title": f"Reviewed ({rev.decision}): {task.title}",
                            "detail": (rev.feedback or "")[:160],
                            "status": "DONE" if rev.decision == "ACCEPT" else "WARN",
                        }
                    )

    for v in all_validations:
        dept = dept_by_id.get(v.department_id)
        dept_code = dept.department_code if dept else ""
        findings = [f for f in (v.findings or []) if isinstance(f, dict)]
        issue_count = sum(1 for f in findings if f.get("status") in {"FAIL", "NEEDS_HUMAN_REVIEW"})
        timeline.append(
            {
                "timestamp": (v.completed_at or v.created_at).isoformat(),
                "kind": "validation",
                "stage": dept_code,
                "title": f"Quality check ({dept_code.replace('_', ' ').title()}): {v.status}",
                "detail": (
                    f"{len(findings)} check(s) recorded"
                    + (f", {issue_count} requiring attention." if issue_count else ".")
                ),
                "status": "DONE" if v.status == "PASS" else "WARN",
            }
        )

    for plan in rework_plans:
        timeline.append(
            {
                "timestamp": plan.created_at.isoformat(),
                "kind": "rework",
                "stage": project.current_stage,
                "title": f"Rework plan: {plan.status.replace('_', ' ').title()}",
                "detail": f"Strategy: {plan.strategy}",
                "status": "DONE" if plan.status == "CLOSED" else "WARN",
            }
        )

    for b in builds:
        sb = b.sandbox_report_json or {}
        sb_status = sb.get("status") if isinstance(sb, dict) else None
        timeline.append(
            {
                "timestamp": b.created_at.isoformat(),
                "kind": "build",
                "stage": "DEVELOPMENT",
                "title": f"Build exported ({b.build_id[:8]}): {b.status}",
                "detail": (
                    f"{len(b.manifest_json or [])} file(s)"
                    + (f" · Sandbox tests: {sb_status}" if sb_status else "")
                ),
                "status": "DONE" if b.status in {"VERIFIED", "MATERIALIZED"} else "WARN",
            }
        )

    timeline.sort(key=lambda item: item["timestamp"], reverse=True)
    timeline = timeline[:60]

    completed_count = sum(1 for s in all_steps if s["status"] == "MANAGER_ACCEPTED")
    total_count = len(all_steps)
    percent = int(round((completed_count / total_count) * 100)) if total_count else 0

    current_tasks_pending = [t for t in work if t.status != "MANAGER_ACCEPTED"]
    if project.status == "RELEASE_READY":
        next_step = "All stages passed and approved. Your project is ready for release."
    elif any(t.status == "IN_PROGRESS" for t in current_tasks_pending):
        running = [t.title for t in current_tasks_pending if t.status == "IN_PROGRESS"]
        next_step = f"Working now: {', '.join(running[:2])}."
    elif any(t.status == "UNDER_REVIEW" for t in current_tasks_pending):
        cnt = sum(1 for t in current_tasks_pending if t.status == "UNDER_REVIEW")
        next_step = (
            f"{cnt} task(s) finished and awaiting manager review and quality check "
            "before advancing."
        )
    elif any(
        assignments_by_task.get(t.id) and assignments_by_task[t.id].delivery_status == "QUEUED"
        for t in current_tasks_pending
    ):
        next_step = "Tasks are queued for dispatch to workers."
    elif any(t.status in {"ASSIGNED", "READY"} for t in current_tasks_pending):
        next_step = "Tasks are delivered and waiting for the next available worker."
    elif current_tasks_pending:
        next_step = "Waiting on dependencies or review to continue."
    else:
        latest_val = latest_val_by_dept.get(current_department.id) if current_department else None
        if latest_val and latest_val.status == "PASS":
            next_step = "All tasks accepted and validated — ready to advance to the next stage."
        elif latest_val:
            next_step = f"Validation returned {latest_val.status}; review findings to continue."
        else:
            next_step = "All tasks accepted — awaiting independent quality validation."

    latest_build = builds[-1] if builds else None
    current_val = latest_val_by_dept.get(current_department.id) if current_department else None
    pending_review = None
    if current_val and current_val.status == "NEEDS_HUMAN_REVIEW":
        review_findings = [
            {
                "check_id": str(f.get("check_id", "")),
                "severity": str(f.get("severity", "")),
                "status": str(f.get("status", "")),
                "description": str(f.get("description", "")),
            }
            for f in (current_val.findings or [])
            if isinstance(f, dict) and f.get("status") in {"NEEDS_HUMAN_REVIEW", "WARNING", "FAIL"}
        ]
        pending_review = {
            "validation_id": current_val.id,
            "stage": project.current_stage,
            "status": current_val.status,
            "findings": review_findings,
        }
    update_times = [item.updated_at for item in work if item.updated_at is not None]
    if timeline:
        last_update = timeline[0]["timestamp"]
    elif update_times:
        last_update = max(update_times).isoformat()
    else:
        last_update = project.updated_at.isoformat()

    return {
        "tracking_code": project.id,
        "name": project.name,
        "status": project.status,
        "current_stage": project.current_stage,
        "current_department_status": (
            current_department.status if current_department else "NOT_STARTED"
        ),
        "overall_progress": {
            "completed_tasks": completed_count,
            "total_tasks": total_count,
            "percent": percent,
        },
        "next_step": next_step,
        "departments": [
            {
                "code": item.department_code,
                "status": item.status,
                "validation_status": (
                    latest_val_by_dept[item.id].status if item.id in latest_val_by_dept else None
                ),
            }
            for item in departments
        ],
        "current_work": [
            {
                "title": item.title,
                "status": item.status,
                "delivery_status": (
                    assignments_by_task[item.id].delivery_status
                    if item.id in assignments_by_task
                    else None
                ),
                "attempt_count": item.attempt_count,
            }
            for item in work
        ],
        "all_steps": all_steps,
        "pending_review": pending_review,
        "latest_build": (
            {
                "build_id": latest_build.build_id,
                "status": latest_build.status,
                "file_count": len(latest_build.manifest_json or []),
                "sandbox_status": (latest_build.sandbox_report_json or {}).get("status"),
                "download_url": f"/api/v1/customer/projects/{project.id}/download",
                "preview_url": f"/api/v1/customer/projects/{project.id}/preview/",
                "files": [
                    str(item.get("path", ""))
                    for item in (latest_build.manifest_json or [])
                    if isinstance(item, dict) and item.get("path")
                ],
                "sandbox_checks": [
                    {
                        "name": str(c.get("name", "")),
                        "status": str(c.get("status", "")),
                        "duration_ms": c.get("duration_ms"),
                        "detail": str(c.get("detail", "")).replace(
                            latest_build.directory or "__none__", "<build>"
                        ),
                        "stdout": str(c.get("stdout", ""))[:1500].replace(
                            latest_build.directory or "__none__", "<build>"
                        ),
                        "stderr": str(c.get("stderr", ""))[:800].replace(
                            latest_build.directory or "__none__", "<build>"
                        ),
                    }
                    for c in (latest_build.sandbox_report_json or {}).get("checks", [])
                    if isinstance(c, dict)
                ],
            }
            if latest_build
            else None
        ),
        "timeline": timeline,
        "updated_at": last_update,
    }


_PREVIEW_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".json": "application/json",
}


@app.get("/api/v1/customer/projects/{project_id}/preview/")
@app.get("/api/v1/customer/projects/{project_id}/preview/{asset_path:path}")
def get_customer_project_preview(
    project_id: str,
    asset_path: str = "index.html",
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Serve static frontend assets of a customer's latest build inside a sandboxed preview."""
    project = db.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.customer_account_id == account.id,
            Project.status != "REMOVED",
        )
    )
    if not project:
        raise HTTPException(404, "Project not found")
    latest_build = db.scalar(
        select(ProjectBuild)
        .where(ProjectBuild.project_id == project.id)
        .order_by(ProjectBuild.created_at.desc())
    )
    if not latest_build or not latest_build.directory:
        raise HTTPException(404, "No build available for preview.")
    build_root = Path(latest_build.directory).resolve()
    frontend_root = (build_root / "frontend").resolve()
    base_root = frontend_root if frontend_root.is_dir() else build_root
    rel = (asset_path or "index.html").lstrip("/")
    if not rel:
        rel = "index.html"
    candidate = (base_root / rel).resolve()
    if base_root not in candidate.parents and candidate != base_root:
        raise HTTPException(403, "Access denied")
    if candidate.is_dir():
        candidate = (candidate / "index.html").resolve()
    if not candidate.is_file():
        raise HTTPException(404, "Preview asset not found")
    media_type = _PREVIEW_MEDIA_TYPES.get(candidate.suffix.lower())
    if not media_type:
        raise HTTPException(403, "Unsupported preview file type")
    preview_headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            "default-src 'self' data:; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self' data:; object-src 'none'; base-uri 'none'"
        ),
    }
    if candidate.suffix.lower() == ".html":
        import re as _re

        html = candidate.read_text(encoding="utf-8", errors="replace")

        def _inline_css(match: _re.Match[str]) -> str:
            ref = match.group(1).lstrip("/").split("?", 1)[0]
            target = (base_root / ref).resolve()
            if base_root in target.parents and target.is_file() and target.suffix.lower() == ".css":
                css_text = target.read_text(encoding="utf-8", errors="replace")
                return f"<style>{css_text}</style>"
            return match.group(0)

        def _inline_js(match: _re.Match[str]) -> str:
            ref = match.group(1).lstrip("/").split("?", 1)[0]
            target = (base_root / ref).resolve()
            if base_root in target.parents and target.is_file() and target.suffix.lower() == ".js":
                js_text = target.read_text(encoding="utf-8", errors="replace").replace(
                    "</script", "<\\/script"
                )
                return f"<script>{js_text}</script>"
            return match.group(0)

        html = _re.sub(
            r'<link[^>]+rel=["\']stylesheet["\'][^>]+href=["\']([^"\']+)["\'][^>]*>',
            _inline_css,
            html,
            flags=_re.IGNORECASE,
        )
        html = _re.sub(
            r'<script[^>]+src=["\']([^"\']+)["\'][^>]*>\s*</script>',
            _inline_js,
            html,
            flags=_re.IGNORECASE,
        )
        # Guard history.pushState/replaceState inside opaque-origin sandboxed preview
        # so SPA navigation buttons never crash with SecurityError.
        shim = (
            "<script>(function(){try{"
            "var _ps=history.pushState.bind(history),_rs=history.replaceState.bind(history);"
            "history.pushState=function(s,t,u){try{_ps(s,t,u)}catch(e){"
            "try{location.hash='#'+String(u||'').replace(/^\\//,'')}catch(_){}}};"
            "history.replaceState=function(s,t,u){try{_rs(s,t,u)}catch(e){"
            "try{location.hash='#'+String(u||'').replace(/^\\//,'')}catch(_){}}};"
            "}catch(_){}})();</script>"
        )
        if "<head>" in html.lower():
            html = _re.sub(r"(<head[^>]*>)", r"\1" + shim, html, count=1, flags=_re.IGNORECASE)
        else:
            html = shim + html
        return HTMLResponse(content=html, headers=preview_headers)
    return FileResponse(path=candidate, media_type=media_type, headers=preview_headers)


class CustomerChatInput(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    request_rework: bool = False


@app.get("/api/v1/customer/projects/{project_id}/chat")
def get_customer_project_chat(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Return customer project chat and change-request history."""
    project = db.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.customer_account_id == account.id,
            Project.status != "REMOVED",
        )
    )
    if not project:
        raise HTTPException(404, "Project not found")
    events = list(
        db.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.project_id == project.id,
                AuditEvent.action.in_(["customer_chat_message", "customer_chat_reply"]),
            )
            .order_by(AuditEvent.timestamp.asc())
        ).all()
    )
    return {
        "messages": [
            {
                "id": e.id,
                "role": "user" if e.action == "customer_chat_message" else "assistant",
                "kind": e.resource_type,
                "text": e.reason or "",
                "created_at": e.timestamp.isoformat() if e.timestamp else None,
            }
            for e in events
        ]
    }


@app.post("/api/v1/customer/projects/{project_id}/chat")
def post_customer_project_chat(
    project_id: str,
    body: CustomerChatInput,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Post a chat message or dispatch a change request to the project's AI team."""
    project = db.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.customer_account_id == account.id,
            Project.status != "REMOVED",
        )
    )
    if not project:
        raise HTTPException(404, "Project not found")
    msg = body.message.strip()
    if not msg:
        raise HTTPException(400, "Message cannot be empty.")

    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_chat_message",
            resource_type="change_request" if body.request_rework else "chat",
            resource_id=project.id,
            project_id=project.id,
            decision="ALLOW",
            reason=msg[:4000],
        )
    )

    rework_plan_id = None
    if body.request_rework:
        actors = list(
            db.scalars(
                select(Actor).where(Actor.project_id == project.id, Actor.status == "ACTIVE")
            ).all()
        )
        by_role = {a.role: a.id for a in actors}
        judge_id = by_role.get("judge_agent")
        human_admin = by_role.get("human_admin")
        main_mgr = by_role.get("main_manager")
        if not judge_id or not human_admin or not main_mgr:
            raise HTTPException(409, "Project governance actors are unavailable.")

        # Target DEVELOPMENT tasks for completed/late-stage projects so code/UI changes rebuild.
        target_stage = (
            "DEVELOPMENT"
            if project.current_stage in {"TESTING", "DEPLOYMENT"}
            or project.status == "RELEASE_READY"
            else project.current_stage
        )
        tasks = project_tasks(db, project.id, target_stage)
        if not tasks:
            tasks = project_tasks(db, project.id, project.current_stage)
        if not tasks:
            raise HTTPException(409, "No tasks are available yet to apply changes.")

        evidence = [{"kind": "customer_change_request", "description": msg[:1500]}]
        plan = create_rework_plan(db, project.id, judge_id, [t.id for t in tasks], {}, evidence)
        review_judge_report(db, plan.id, human_admin, "APPROVE", msg[:500])
        authorize_rework_plan(db, plan.id, main_mgr)
        rework_plan_id = plan.id
        reply_text = (
            f"Change request accepted (Rework {plan.id[:8]}) for {target_stage}. "
            "The AI team will re-run those tasks with your requested updates and re-validate."
        )
        reply_kind = "rework_authorized"
    else:
        stage_tasks = project_tasks(db, project.id, project.current_stage)
        done_count = sum(1 for t in stage_tasks if t.status == "MANAGER_ACCEPTED")
        latest_build = db.scalar(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project.id)
            .order_by(ProjectBuild.created_at.desc())
        )
        build_note = (
            f" Latest build {latest_build.build_id[:8]} is {latest_build.status}."
            if latest_build
            else ""
        )
        reply_text = (
            f"Project '{project.name}' is currently in {project.current_stage} "
            f"({done_count}/{len(stage_tasks)} steps accepted in this stage).{build_note} "
            "To have the AI team implement changes, click 'Request change' with your instructions."
        )
        reply_kind = "status_reply"

    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_chat_reply",
            resource_type=reply_kind,
            resource_id=rework_plan_id or project.id,
            project_id=project.id,
            decision="ALLOW",
            reason=reply_text[:4000],
        )
    )
    db.commit()
    return {
        "status": "REWORK_AUTHORIZED" if rework_plan_id else "REPLIED",
        "rework_plan_id": rework_plan_id,
        "reply": reply_text,
    }


@app.get("/api/v1/customer/projects/{project_id}/download")
def get_customer_project_zip_download(
    project_id: str,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Download a ZIP archive of the completed project owned by the customer."""
    project = db.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.customer_account_id == account.id,
            Project.status != "REMOVED",
        )
    )
    if not project:
        raise HTTPException(404, "Project not found")
    human_admin = db.scalar(
        select(Actor.id).where(
            Actor.project_id == project.id,
            Actor.role == "human_admin",
            Actor.status == "ACTIVE",
        )
    )
    if not human_admin:
        raise HTTPException(409, "Project release actor is unavailable.")
    return _download_project_zip(db, project.id, human_admin)


@app.post("/api/v1/customer/projects/{project_id}/review")
def post_customer_human_review(
    project_id: str,
    body: CustomerHumanReviewInput,
    request: Request,
    account: CustomerAccount = Depends(require_customer),
    db: Session = Depends(get_db),
):
    """Allow the owning customer to resolve a NEEDS_HUMAN_REVIEW validation gate."""
    validate_same_origin(request)
    project = db.get(Project, project_id)
    if not project or project.customer_account_id != account.id or project.status == "REMOVED":
        raise HTTPException(404, "Project not found.")
    dept = db.scalar(
        select(Department)
        .where(
            Department.project_id == project_id,
            Department.department_code == project.current_stage,
        )
        .with_for_update()
    )
    if dept is None:
        raise HTTPException(409, "Current department not found.")
    latest_val = db.scalar(
        select(ValidationRun)
        .where(ValidationRun.department_id == dept.id)
        .order_by(ValidationRun.created_at.desc())
    )
    if latest_val is None or latest_val.status != "NEEDS_HUMAN_REVIEW":
        raise HTTPException(409, "No validation check is currently awaiting human review.")

    # Guard against double-clicks / concurrent requests creating duplicate rework plans.
    if body.decision != "APPROVE":
        open_rp = db.scalar(
            select(ReworkPlan).where(
                ReworkPlan.project_id == project.id,
                ReworkPlan.status.in_(
                    ["PLAN_PROPOSED", "PLAN_AUTHORIZED", "EXECUTING", "INTEGRATION", "REVALIDATION"]
                ),
            )
        )
        if open_rp is not None:
            raise HTTPException(409, "A rework plan is already in progress for this project.")

    note = body.comment.strip() or "Reviewed by project owner."
    if body.decision == "APPROVE":
        # Preserve original finding text while marking NEEDS_HUMAN_REVIEW resolved by human.
        # Deterministic FAIL findings cannot be overridden here.
        findings = [dict(f) for f in (latest_val.findings or []) if isinstance(f, dict)]
        if any(f.get("method") == "deterministic" and f.get("status") == "FAIL" for f in findings):
            raise HTTPException(
                409, "Deterministic validation failures cannot be approved; request rework instead."
            )
        for f in findings:
            if f.get("status") == "NEEDS_HUMAN_REVIEW":
                f["status"] = "PASS"
                f["human_reviewed"] = True
                f["human_note"] = note[:500]
        latest_val.findings = findings
        latest_val.status = "PASS"
        if dept.status != "APPROVED":
            transition_department(dept, "APPROVED")
        for rp in db.scalars(
            select(ReworkPlan).where(
                ReworkPlan.project_id == project.id,
                ReworkPlan.status == "HUMAN_REVIEW_REQUIRED",
            )
        ).all():
            rp.status = "CLOSED"
        db.add(
            AuditEvent(
                actor_id=account.id,
                action="customer_human_review_approve",
                resource_type="validation_run",
                resource_id=latest_val.id,
                project_id=project.id,
                decision="ALLOW",
                reason=note[:500],
            )
        )
        db.commit()
        return {
            "status": "APPROVED",
            "validation_id": latest_val.id,
            "stage": project.current_stage,
            "message": "Review approved. The pipeline will now advance to the next stage.",
        }

    # REQUEST_CHANGES: create, human-approve, and authorize a Judge rework plan.
    actors = list(
        db.scalars(
            select(Actor).where(Actor.project_id == project.id, Actor.status == "ACTIVE")
        ).all()
    )
    by_role = {a.role: a.id for a in actors}
    judge_id = by_role.get("judge_agent")
    human_admin = by_role.get("human_admin")
    main_mgr = by_role.get("main_manager")
    if not judge_id or not human_admin or not main_mgr:
        raise HTTPException(409, "Project governance actors are unavailable.")

    tasks = project_tasks(db, project.id, project.current_stage)
    task_ids = [t.id for t in tasks]
    if not task_ids:
        raise HTTPException(409, "No tasks available to rework in the current stage.")

    evidence = [
        {"kind": "customer_review", "description": note[:800]},
        *[
            {
                "kind": "validation_finding",
                "check_id": str(f.get("check_id", "")),
                "description": str(f.get("description", ""))[:500],
            }
            for f in (latest_val.findings or [])
            if isinstance(f, dict) and f.get("status") in {"NEEDS_HUMAN_REVIEW", "FAIL"}
        ],
    ]
    plan = create_rework_plan(db, project.id, judge_id, task_ids, {}, evidence)
    review_judge_report(db, plan.id, human_admin, "APPROVE", note[:500])
    authorize_rework_plan(db, plan.id, main_mgr)
    db.add(
        AuditEvent(
            actor_id=account.id,
            action="customer_human_review_rework",
            resource_type="rework_plan",
            resource_id=plan.id,
            project_id=project.id,
            decision="ALLOW",
            reason=note[:500],
        )
    )
    db.commit()
    return {
        "status": "REWORK_AUTHORIZED",
        "rework_plan_id": plan.id,
        "stage": project.current_stage,
        "message": "Rework requested. Workers will re-run this stage with your feedback.",
    }


@app.get("/api/v1/projects/{project_id}")
def get_project(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    return project


@app.get("/api/v1/projects/{project_id}/actors", response_model=list[ActorOut])
def get_project_actors(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    return list(
        db.scalars(select(Actor).where(Actor.project_id == project_id).order_by(Actor.role)).all()
    )


@app.get("/api/v1/projects/{project_id}/status")
def get_status(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    depts = db.scalars(
        select(Department).where(Department.project_id == project_id).order_by(Department.sequence)
    ).all()
    db.commit()
    return {
        "project_id": project_id,
        "status": project.status,
        "current_stage": project.current_stage,
        "departments": [{"code": d.department_code, "status": d.status} for d in depts],
    }


@app.post("/api/v1/projects/{project_id}/start")
def post_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        tasks = start_project(db, project_id, x_actor_id)
        db.commit()
        return {"tasks": tasks}
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/departments/planning/start")
def post_planning_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        result = start_planning(db, project_id, x_actor_id)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/departments/system-design/start")
def post_system_design_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        result = start_system_design(db, project_id, x_actor_id)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/departments/development/start")
def post_development_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        result = start_development(db, project_id, x_actor_id)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/build")
def post_build_project(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
    run_sandbox: bool = False,
):
    """Export accepted Development outputs; optional isolated sandbox check."""
    try:
        result = build_and_persist_project(
            db,
            project_id,
            x_actor_id,
            run_sandbox=run_sandbox,
            generated_project_root=get_settings().generated_project_root,
        )
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="build",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except OSError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from e
    except ValueError as e:
        db.rollback()
        msg = str(e)
        if any(
            marker in msg
            for marker in (
                "validation gate",
                "manager-accepted",
                "accepted submission",
                "invalid development output",
            )
        ):
            raise HTTPException(409, msg) from e
        raise HTTPException(422, msg) from e


@app.get("/api/v1/projects/{project_id}/builds", response_model=list[ProjectBuildOut])
def get_project_builds(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    return list(
        db.scalars(
            select(ProjectBuild)
            .where(ProjectBuild.project_id == project_id)
            .order_by(ProjectBuild.created_at.desc())
        ).all()
    )


@app.post(
    "/api/v1/projects/{project_id}/builds/{build_id}/verify",
    response_model=ProjectBuildOut,
)
def post_verify_build(
    project_id: str,
    build_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        build = verify_existing_build(db, project_id, build_id, x_actor_id)
        db.commit()
        return build
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="build",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from e


def _download_project_zip(
    db: Session, project_id: str, actor_id: str, build_id: str | None = None
) -> FileResponse:
    try:
        zip_path, download_name = ensure_completed_project_zip(
            db,
            project_id,
            actor_id,
            build_id=build_id,
            generated_project_root=get_settings().generated_project_root,
        )
        db.commit()
        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            filename=download_name,
        )
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except OSError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from e
    except ValueError as e:
        db.rollback()
        msg = str(e)
        if "RELEASE_READY" in msg or "validation gate" in msg or "manager-accepted" in msg:
            raise HTTPException(409, msg) from e
        raise HTTPException(422, msg) from e


@app.get("/api/v1/projects/{project_id}/download")
def get_project_zip_download(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    """Download a ZIP archive of the completed customer product."""
    return _download_project_zip(db, project_id, x_actor_id)


@app.get("/api/v1/projects/{project_id}/builds/{build_id}/download")
def get_build_zip_download(
    project_id: str,
    build_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    """Download a ZIP archive of a specific materialized build."""
    return _download_project_zip(db, project_id, x_actor_id, build_id=build_id)


@app.post("/api/v1/projects/{project_id}/departments/testing/start")
def post_testing_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        result = start_testing(db, project_id, x_actor_id)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/departments/deployment/start")
def post_deployment_start(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        result = start_deployment(db, project_id, x_actor_id)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="start",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.get("/api/v1/projects/{project_id}/departments")
def get_departments(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    return db.scalars(
        select(Department).where(Department.project_id == project_id).order_by(Department.sequence)
    ).all()


def _serialize_project_tasks(db: Session, project_id: str, tasks: list[Task]) -> list[TaskOut]:
    wp_depts = {
        wp_id: (dept_id, dept_code)
        for wp_id, dept_id, dept_code in db.execute(
            select(WorkPackage.id, Department.id, Department.department_code)
            .join(Department, WorkPackage.department_id == Department.id)
            .where(Department.project_id == project_id)
        ).all()
    }
    serialized: list[TaskOut] = []
    for task in tasks:
        dept_id, dept_code = wp_depts.get(task.work_package_id, (None, None))
        out = TaskOut.model_validate(task)
        out.department_id = dept_id
        out.department_code = dept_code
        serialized.append(out)
    return serialized


@app.get("/api/v1/projects/{project_id}/tasks", response_model=list[TaskOut])
def get_tasks(
    project_id: str,
    department_code: str | None = None,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    actor = db.get(Actor, x_actor_id)
    if not actor:
        _deny_and_commit(
            db,
            PermissionError("Unknown actor"),
            actor_id=x_actor_id,
            action="read_tasks",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    dept_filter = (
        department_code.strip().upper()
        if department_code and department_code.strip().upper() != "ALL"
        else None
    )
    if "_worker_" in actor.role:
        if actor.status != "ACTIVE":
            _deny_and_commit(
                db,
                PermissionError("Inactive actor"),
                actor_id=x_actor_id,
                action="read_tasks",
                resource_type="project",
                resource_id=project_id,
                project_id=project_id,
            )
        assigned = set(
            db.scalars(
                select(TaskAssignment.task_id).where(
                    TaskAssignment.actor_id == actor.id,
                    TaskAssignment.ended_at.is_(None),
                    TaskAssignment.delivery_status == "DELIVERED",
                )
            ).all()
        )
        all_assigned = [task for task in project_tasks(db, project_id) if task.id in assigned]
        if not all_assigned:
            db.add(
                AuditEvent(
                    actor_id=actor.id,
                    project_id=project_id,
                    action="read_tasks",
                    resource_type="project",
                    resource_id=project_id,
                    decision="DENY",
                    reason="no assigned task in project",
                )
            )
            db.commit()
            raise HTTPException(403, "No task access in project")
        if dept_filter:
            dept_task_ids = {t.id for t in project_tasks(db, project_id, dept_filter)}
            rows = [t for t in all_assigned if t.id in dept_task_ids]
        else:
            rows = all_assigned
        db.add(
            AuditEvent(
                actor_id=actor.id,
                project_id=project_id,
                action="read_tasks",
                resource_type="project",
                resource_id=project_id,
                decision="ALLOW",
                reason="assigned task context",
            )
        )
        db.commit()
        return _serialize_project_tasks(db, project_id, rows)
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    return _serialize_project_tasks(db, project_id, project_tasks(db, project_id, dept_filter))


@app.get("/api/v1/tasks/{task_id}")
def get_task(
    task_id: str, x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    try:
        authorize(db, x_actor_id, "read_task", task_id=task_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read_task",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    return task


@app.post("/api/v1/tasks/{task_id}/dependencies", status_code=201, response_model=TaskDependencyOut)
def post_task_dependency(
    task_id: str,
    body: TaskDependencyInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        dep = add_dependency(
            db,
            task_id,
            body.depends_on_task_id,
            body.dependency_type,
            actor_id=x_actor_id,
        )
        db.commit()
        return dep
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="create_task",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, "Task dependency conflict") from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.get("/api/v1/tasks/{task_id}/submissions")
def get_task_submissions(
    task_id: str, x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    try:
        authorize(db, x_actor_id, "review", task_id=task_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="review",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )

    rows = db.execute(
        select(Submission, TaskAttempt)
        .join(TaskAttempt, Submission.attempt_id == TaskAttempt.id)
        .where(TaskAttempt.task_id == task_id)
        .order_by(TaskAttempt.attempt_number)
    ).all()
    return [
        {
            "id": submission.id,
            "attempt_id": attempt.id,
            "attempt_number": attempt.attempt_number,
            "summary": submission.summary,
            "result": submission.result,
            "artifact_version_ids": db.scalars(
                select(SubmissionArtifact.artifact_version_id)
                .where(SubmissionArtifact.submission_id == submission.id)
                .order_by(SubmissionArtifact.artifact_version_id)
            ).all(),
            "created_at": submission.created_at,
        }
        for submission, attempt in rows
    ]


@app.post("/api/v1/tasks/{task_id}/submit", status_code=201)
def post_submit(
    task_id: str,
    body: SubmitTask,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        submission = submit_task(
            db, task_id, x_actor_id, body.summary, body.result, body.artifact_version_ids
        )
        db.commit()
        return submission
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="submit",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/tasks/{task_id}/block")
def post_block(
    task_id: str,
    body: ClarificationInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        task = block_task(db, task_id, x_actor_id, body.question)
        db.commit()
        return task
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read_task",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/tasks/{task_id}/clarification", status_code=201)
def post_clarification(
    task_id: str,
    body: ClarificationInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        message = request_clarification(db, task_id, x_actor_id, body.question)
        db.commit()
        return message
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read_task",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/tasks/{task_id}/clarification/answer", status_code=201)
def post_clarification_answer(
    task_id: str,
    body: ClarificationReply,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        message = answer_clarification(db, task_id, x_actor_id, body.response)
        db.commit()
        return message
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="review",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/tasks/{task_id}/review")
def post_review(
    task_id: str,
    body: ReviewInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    sub = db.scalar(
        select(Submission)
        .join(TaskAttempt)
        .where(TaskAttempt.task_id == task_id)
        .order_by(TaskAttempt.attempt_number.desc())
    )
    if not sub:
        raise HTTPException(404, "Submission not found")
    try:
        result = review_submission(db, sub.id, x_actor_id, body.decision, body.feedback)
        db.commit()
        return result
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="review",
            resource_type="task",
            resource_id=task_id,
            task_id=task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/projects/{project_id}/validate")
def post_validate(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(404, "Project not found")
        run = validate_department(db, project_id, project.current_stage, x_actor_id)
        db.commit()
        return run
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="validate",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, "Validation persistence conflict") from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.get("/api/v1/projects/{project_id}/validations", response_model=list[ValidationRunOut])
def get_project_validations(
    project_id: str,
    department_code: str | None = None,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    stmt = (
        select(ValidationRun, Department.department_code)
        .join(Department, ValidationRun.department_id == Department.id)
        .where(Department.project_id == project_id)
    )
    if department_code:
        stmt = stmt.where(Department.department_code == department_code.upper())
    rows = db.execute(stmt.order_by(ValidationRun.created_at.desc())).all()
    return [
        ValidationRunOut(
            id=run.id,
            department_id=run.department_id,
            department_code=code,
            validator_version=run.validator_version,
            status=run.status,
            input_versions=list(run.input_versions or []),
            findings=list(run.findings or []),
            created_at=run.created_at,
            completed_at=run.completed_at,
        )
        for run, code in rows
    ]


@app.post("/api/v1/projects/{project_id}/transition")
def post_transition(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
    body: TransitionInput | None = None,
):
    try:
        project = transition_stage(
            db, project_id, x_actor_id, approval_id=body.approval_id if body else None
        )
        db.commit()
        return project
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="transition",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/artifacts", status_code=201)
def post_artifact(
    body: ArtifactInput,
    x_actor_id: str = Depends(require_operator_actor),
    project_id: str = Header(),
    db: Session = Depends(get_db),
):
    try:
        artifact, version = create_artifact_version(
            db,
            project_id,
            x_actor_id,
            body.logical_name,
            body.artifact_type,
            body.content,
            body.artifact_id,
            body.parent_version_id,
            body.task_id,
        )
        db.commit()
        return {"artifact": artifact, "version": version}
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="create_artifact",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
            task_id=body.task_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, "Artifact logical_name already exists in project") from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.get("/api/v1/projects/{project_id}/artifacts", response_model=list[ArtifactOut])
def get_project_artifacts(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    artifacts = list(
        db.scalars(
            select(Artifact)
            .where(Artifact.project_id == project_id)
            .order_by(Artifact.created_at.desc())
        ).all()
    )
    out: list[ArtifactOut] = []
    for art in artifacts:
        latest = db.scalar(
            select(ArtifactVersion)
            .where(ArtifactVersion.artifact_id == art.id)
            .order_by(ArtifactVersion.version_number.desc())
        )
        out.append(
            ArtifactOut(
                id=art.id,
                project_id=art.project_id,
                created_by_task_id=art.created_by_task_id,
                artifact_type=art.artifact_type,
                logical_name=art.logical_name,
                owner_department_id=art.owner_department_id,
                created_at=art.created_at,
                updated_at=art.updated_at,
                latest_version=ArtifactVersionOut.model_validate(latest) if latest else None,
            )
        )
    return out


@app.get("/api/v1/artifacts/{artifact_id}", response_model=ArtifactDetailOut)
def get_artifact_detail(
    artifact_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    artifact = db.get(Artifact, artifact_id)
    if not artifact:
        raise HTTPException(404, "Artifact not found")
    try:
        authorize(db, x_actor_id, "read", artifact.project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=artifact.project_id,
            project_id=artifact.project_id,
        )
    versions = list(
        db.scalars(
            select(ArtifactVersion)
            .where(ArtifactVersion.artifact_id == artifact_id)
            .order_by(ArtifactVersion.version_number)
        ).all()
    )
    latest = versions[-1] if versions else None
    art_out = ArtifactOut(
        id=artifact.id,
        project_id=artifact.project_id,
        created_by_task_id=artifact.created_by_task_id,
        artifact_type=artifact.artifact_type,
        logical_name=artifact.logical_name,
        owner_department_id=artifact.owner_department_id,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
        latest_version=ArtifactVersionOut.model_validate(latest) if latest else None,
    )
    return ArtifactDetailOut(
        artifact=art_out,
        versions=[ArtifactVersionOut.model_validate(v) for v in versions],
    )


@app.get("/api/v1/artifacts/{artifact_id}/content", response_model=ArtifactContentOut)
def get_artifact_content(
    artifact_id: str,
    version_id: str | None = None,
    version_number: int | None = None,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    artifact = db.get(Artifact, artifact_id)
    if not artifact:
        raise HTTPException(404, "Artifact not found")
    try:
        authorize(db, x_actor_id, "read", artifact.project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=artifact.project_id,
            project_id=artifact.project_id,
        )
    if version_id:
        version = db.scalar(
            select(ArtifactVersion).where(
                ArtifactVersion.artifact_id == artifact_id,
                ArtifactVersion.id == version_id,
            )
        )
    elif version_number is not None:
        version = db.scalar(
            select(ArtifactVersion).where(
                ArtifactVersion.artifact_id == artifact_id,
                ArtifactVersion.version_number == version_number,
            )
        )
    else:
        version = db.scalar(
            select(ArtifactVersion)
            .where(ArtifactVersion.artifact_id == artifact_id)
            .order_by(ArtifactVersion.version_number.desc())
        )
    if not version:
        raise HTTPException(404, "Artifact version not found")
    try:
        raw = LocalArtifactStore(get_settings().artifact_root.resolve()).get(version.storage_key)
    except OSError as exc:
        raise HTTPException(422, f"Unable to read stored artifact content: {exc}") from exc
    return ArtifactContentOut(
        artifact_id=artifact.id,
        logical_name=artifact.logical_name,
        version_id=version.id,
        version_number=version.version_number,
        content_hash=version.content_hash,
        status=version.status,
        content=raw.decode("utf-8", errors="replace"),
    )


@app.get("/api/v1/artifacts/{artifact_id}/versions")
def get_artifact_versions(
    artifact_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    artifact = db.get(Artifact, artifact_id)
    if not artifact:
        raise HTTPException(404, "Artifact not found")
    try:
        authorize(db, x_actor_id, "read", artifact.project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=artifact.project_id,
            project_id=artifact.project_id,
        )
    return db.scalars(
        select(ArtifactVersion)
        .where(ArtifactVersion.artifact_id == artifact_id)
        .order_by(ArtifactVersion.version_number)
    ).all()


@app.get("/api/v1/validations/{validation_id}")
def get_validation(
    validation_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    result = db.get(ValidationRun, validation_id)
    if not result:
        raise HTTPException(404, "Validation not found")
    dept = db.get(Department, result.department_id)
    if dept is None:
        raise HTTPException(404, "Validation department not found")
    try:
        authorize(db, x_actor_id, "read", dept.project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=dept.project_id,
            project_id=dept.project_id,
        )
    return result


@app.get("/api/v1/approvals/pending")
def get_pending_approvals(
    x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    actor = db.get(Actor, x_actor_id)
    if not actor or actor.role != "human_admin" or actor.status != "ACTIVE":
        _deny_and_commit(
            db,
            PermissionError(
                "Only an active human project administrator can view pending approvals"
            ),
            actor_id=x_actor_id,
            action="read_pending_approvals",
            resource_type="project",
            resource_id=actor.project_id if actor and actor.project_id else "unknown",
            project_id=actor.project_id if actor else None,
        )
    rows = db.scalars(
        select(Approval).where(
            Approval.project_id == actor.project_id,
            Approval.approver_id == actor.id,
            Approval.status == "PENDING",
        )
    ).all()
    db.add(
        AuditEvent(
            actor_id=actor.id,
            project_id=actor.project_id,
            action="read_pending_approvals",
            resource_type="project",
            resource_id=actor.project_id or "unknown",
            decision="ALLOW",
            reason="project-scoped approvals",
        )
    )
    db.commit()
    return rows


@app.post("/api/v1/projects/{project_id}/approvals", status_code=201)
def post_approval(
    project_id: str,
    body: ApprovalRequest,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        approval = request_approval(
            db,
            project_id,
            x_actor_id,
            body.action_type,
            body.target_resource_id,
            body.target_version,
            body.approver_id,
            body.request_payload,
        )
        db.commit()
        return approval
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="request_approval",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/approvals/{approval_id}/decision")
def post_approval_decision(
    approval_id: str,
    body: ApprovalDecision,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        approval = decide_approval(
            db, approval_id, x_actor_id, body.decision, body.target_version, body.reason
        )
        db.commit()
        return approval
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="decide_approval",
            resource_type="approval",
            resource_id=approval_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


def _serialize_rework_plan(db: Session, plan: ReworkPlan) -> ReworkPlanOut:
    items = list(
        db.scalars(
            select(ReworkPlanTask)
            .where(ReworkPlanTask.rework_plan_id == plan.id)
            .order_by(ReworkPlanTask.id)
        ).all()
    )
    return ReworkPlanOut(
        id=plan.id,
        project_id=plan.project_id,
        requested_by=plan.requested_by,
        judge_report=dict(plan.judge_report or {}),
        strategy=plan.strategy,
        status=plan.status,
        authorized_by=plan.authorized_by,
        created_at=plan.created_at,
        tasks=[ReworkPlanTaskOut.model_validate(item) for item in items],
    )


@app.get("/api/v1/projects/{project_id}/rework-plans", response_model=list[ReworkPlanOut])
def get_project_rework_plans(
    project_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    plans = list(
        db.scalars(
            select(ReworkPlan)
            .where(ReworkPlan.project_id == project_id)
            .order_by(ReworkPlan.created_at.desc())
        ).all()
    )
    return [_serialize_rework_plan(db, plan) for plan in plans]


@app.get("/api/v1/rework-plans/{plan_id}", response_model=ReworkPlanOut)
def get_rework_plan(
    plan_id: str, x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    plan = db.get(ReworkPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Rework plan not found")
    try:
        authorize(db, x_actor_id, "read", plan.project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="rework_plan",
            resource_id=plan_id,
            project_id=plan.project_id,
        )
    return _serialize_rework_plan(db, plan)


@app.post("/api/v1/projects/{project_id}/rework-requests", status_code=201)
def post_rework(
    project_id: str,
    body: ReworkInput,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        plan = create_rework_plan(
            db, project_id, x_actor_id, body.task_ids, body.dependencies, body.evidence
        )
        db.commit()
        return plan
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="rework",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/rework-plans/{plan_id}/human-review")
def post_judge_review(
    plan_id: str,
    body: JudgeReview,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    try:
        plan = review_judge_report(db, plan_id, x_actor_id, body.decision, body.reason)
        db.commit()
        return plan
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="review_judge_report",
            resource_type="rework_plan",
            resource_id=plan_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/rework-plans/{plan_id}/authorize")
def post_authorize_rework(
    plan_id: str, x_actor_id: str = Depends(require_operator_actor), db: Session = Depends(get_db)
):
    try:
        plan = authorize_rework_plan(db, plan_id, x_actor_id)
        db.commit()
        return plan
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="rework",
            resource_type="rework_plan",
            resource_id=plan_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.post("/api/v1/rework-plans/{plan_id}/close", response_model=ReworkPlanOut)
def post_close_rework(
    plan_id: str,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
    body: ReworkCloseInput | None = None,
):
    try:
        plan = close_rework_plan(
            db, plan_id, x_actor_id, validation_id=body.validation_id if body else None
        )
        db.commit()
        return _serialize_rework_plan(db, plan)
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="rework",
            resource_type="rework_plan",
            resource_id=plan_id,
        )
    except LookupError as e:
        db.rollback()
        raise HTTPException(404, str(e)) from e
    except (ValueError, ValidationError) as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@app.get("/api/v1/projects/{project_id}/messages", response_model=list[MessageOut])
def get_project_messages(
    project_id: str,
    task_id: str | None = None,
    message_type: str | None = None,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
        db.commit()
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    stmt = select(Message).where(Message.project_id == project_id)
    if task_id:
        stmt = stmt.where(Message.correlation_id == task_id)
    if message_type:
        stmt = stmt.where(Message.message_type == message_type)
    return list(db.scalars(stmt.order_by(Message.created_at.asc())).all())


@app.get("/api/v1/projects/{project_id}/audit")
def get_audit(
    project_id: str,
    decision: str | None = None,
    limit: int = 200,
    x_actor_id: str = Depends(require_operator_actor),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        authorize(db, x_actor_id, "read", project_id)
    except (Denied, PermissionError) as e:
        _deny_and_commit(
            db,
            e,
            actor_id=x_actor_id,
            action="read",
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
        )
    rows = get_project_audit_events(db, project_id, decision=decision, limit=limit)
    db.commit()
    return rows
