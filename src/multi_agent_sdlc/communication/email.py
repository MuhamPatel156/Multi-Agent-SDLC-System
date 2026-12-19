"""SMTP email delivery service with safe local/test fallback."""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage

from multi_agent_sdlc.core.settings import Settings, get_settings

email_logger = logging.getLogger("multi_agent_sdlc.email")


@dataclass(frozen=True)
class OutboundEmail:
    to_email: str
    subject: str
    body_text: str


# In-memory capture used when smtp_host is unset (development/test).
_dev_outbox: list[OutboundEmail] = []


def get_dev_outbox() -> list[OutboundEmail]:
    return list(_dev_outbox)


def clear_dev_outbox() -> None:
    _dev_outbox.clear()


def send_email(
    to_email: str,
    subject: str,
    body_text: str,
    *,
    settings: Settings | None = None,
) -> bool:
    """Send an email via SMTP when configured; otherwise record safely in dev outbox.

    Returns True when sent via SMTP, False when recorded in dev fallback.
    """
    cfg = settings or get_settings()
    if not cfg.smtp_host.strip():
        _dev_outbox.append(OutboundEmail(to_email=to_email, subject=subject, body_text=body_text))
        if len(_dev_outbox) > 100:
            del _dev_outbox[:-100]
        email_logger.info(
            "SMTP_HOST not configured; email recorded in local dev outbox (subject=%r).",
            subject,
        )
        return False

    msg = EmailMessage()
    msg["From"] = cfg.smtp_from
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body_text)

    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=10) as client:
        if cfg.smtp_use_tls:
            client.starttls()
        if cfg.smtp_username:
            client.login(cfg.smtp_username, cfg.smtp_password)
        client.send_message(msg)
    email_logger.info("Sent email via SMTP (subject=%r).", subject)
    return True
