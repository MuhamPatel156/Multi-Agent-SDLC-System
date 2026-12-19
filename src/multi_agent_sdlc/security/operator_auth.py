"""Signed operator token and session authentication.

In development/test mode, X-Actor-Id continues to work for local workflows.
In production mode (APP_ENV=production), raw X-Actor-Id is rejected and an
HMAC-SHA256 signed Bearer token or HttpOnly operator session cookie is required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from fastapi import Header, HTTPException, Request

from multi_agent_sdlc.core.settings import Settings, get_settings

OPERATOR_COOKIE = "sdlc_operator_session"


def _signing_key(settings: Settings) -> bytes:
    secret = settings.operator_auth_secret.strip()
    if not secret:
        if settings.app_env.lower() == "production":
            raise HTTPException(500, "Operator authentication is not configured.")
        secret = "dev-insecure-operator-secret-do-not-use-in-prod"
    return secret.encode("utf-8")


def issue_operator_token(actor_id: str, settings: Settings | None = None) -> str:
    """Create a signed, expiring operator token for the given actor_id."""
    cfg = settings or get_settings()
    payload = {
        "sub": actor_id,
        "exp": int(time.time()) + max(60, cfg.operator_token_ttl_seconds),
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_signing_key(cfg), raw, hashlib.sha256).hexdigest()
    return f"{raw.decode('ascii')}.{sig}"


def verify_operator_token(token: str, settings: Settings | None = None) -> str | None:
    """Verify signature and expiry; return actor_id or None."""
    cfg = settings or get_settings()
    try:
        raw_part, sig_part = token.split(".", 1)
        expected = hmac.new(_signing_key(cfg), raw_part.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_part, expected):
            return None
        # Add padding if stripped
        padded = raw_part + "=" * (-len(raw_part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        sub = payload.get("sub")
        return str(sub) if isinstance(sub, str) and sub else None
    except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _extract_token(request: Request, authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    cookie_token = request.cookies.get(OPERATOR_COOKIE)
    return cookie_token.strip() if cookie_token else None


def optional_operator_actor(
    request: Request,
    x_actor_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> str | None:
    """Resolve the current operator actor_id if credentials are provided."""
    settings = get_settings()
    token = _extract_token(request, authorization)
    if token:
        actor_id = verify_operator_token(token, settings)
        if not actor_id:
            raise HTTPException(401, "Invalid or expired operator token.")
        return actor_id
    if settings.app_env.lower() == "production":
        if x_actor_id:
            raise HTTPException(
                401,
                "Raw X-Actor-Id header is disabled in production; "
                "use Bearer token or operator login.",
            )
        return None
    return x_actor_id


def require_operator_actor(
    request: Request,
    x_actor_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> str:
    """Require an authenticated operator actor_id (token in prod, token or X-Actor-Id in dev)."""
    actor_id = optional_operator_actor(request, x_actor_id=x_actor_id, authorization=authorization)
    if not actor_id:
        raise HTTPException(401, "Operator authentication required.")
    return actor_id
