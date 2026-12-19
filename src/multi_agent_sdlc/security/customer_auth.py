"""Password hashing and revocable customer sessions for the customer portal."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.session import get_db
from multi_agent_sdlc.domain.models import CustomerAccount, CustomerSession, CustomerToken

SESSION_COOKIE = "sdlc_customer_session"
SESSION_DAYS = 30


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$" + salt.hex() + "$" + derived.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, n, r, p, salt_hex, digest_hex = stored.split("$")
        if algorithm != "scrypt":
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(bytes.fromhex(digest_hex)),
        )
        return hmac.compare_digest(derived.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_session(db: Session, account: CustomerAccount) -> str:
    token = secrets.token_urlsafe(32)
    db.add(
        CustomerSession(
            customer_account_id=account.id,
            token_hash=token_digest(token),
            expires_at=datetime.now(UTC) + timedelta(days=SESSION_DAYS),
        )
    )
    return token


def get_optional_customer(
    request: Request, db: Annotated[Session, Depends(get_db)]
) -> CustomerAccount | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    now = datetime.now(UTC)
    session = db.scalar(
        select(CustomerSession).where(
            CustomerSession.token_hash == token_digest(token),
            CustomerSession.revoked_at.is_(None),
            CustomerSession.expires_at > now,
        )
    )
    if session is None:
        return None
    account = db.get(CustomerAccount, session.customer_account_id)
    return account if account and account.status == "ACTIVE" else None


def require_customer(
    account: Annotated[CustomerAccount | None, Depends(get_optional_customer)],
) -> CustomerAccount:
    if account is None:
        raise HTTPException(401, "Please sign in to continue.")
    return account


def validate_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    actual, expected = urlsplit(origin), urlsplit(str(request.base_url))
    if (actual.scheme, actual.netloc) == (expected.scheme, expected.netloc):
        return
    allowed = {
        (urlsplit(o).scheme, urlsplit(o).netloc) for o in get_settings().parsed_cors_origins()
    }
    if (actual.scheme, actual.netloc) in allowed:
        return
    raise HTTPException(403, "Cross-origin request rejected.")


def issue_customer_token(
    db: Session,
    account: CustomerAccount,
    token_type: str,
    *,
    ttl_minutes: int = 30,
) -> str:
    """Create a single-use verification or password-reset token."""
    raw_token = secrets.token_urlsafe(32)
    db.add(
        CustomerToken(
            customer_account_id=account.id,
            token_type=token_type,
            token_hash=token_digest(raw_token),
            expires_at=datetime.now(UTC) + timedelta(minutes=ttl_minutes),
        )
    )
    return raw_token


def consume_customer_token(db: Session, raw_token: str, token_type: str) -> CustomerAccount | None:
    """Validate and consume a single-use token; returns the owning active account or None."""
    now = datetime.now(UTC)
    record = db.scalar(
        select(CustomerToken).where(
            CustomerToken.token_hash == token_digest(raw_token),
            CustomerToken.token_type == token_type,
            CustomerToken.used_at.is_(None),
            CustomerToken.expires_at > now,
        )
    )
    if record is None:
        return None
    record.used_at = now
    account = db.get(CustomerAccount, record.customer_account_id)
    if account is None or account.status != "ACTIVE":
        return None
    return account


def revoke_all_customer_sessions(db: Session, account_id: str) -> None:
    """Revoke all active sessions for a customer account (e.g. on password reset)."""
    now = datetime.now(UTC)
    sessions = db.scalars(
        select(CustomerSession).where(
            CustomerSession.customer_account_id == account_id,
            CustomerSession.revoked_at.is_(None),
        )
    ).all()
    for session in sessions:
        session.revoked_at = now
