"""Email delivery — Resend (when configured) or SMTP / Mailhog."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage

import httpx

from app.core.config import Settings

RESEND_API_URL = "https://api.resend.com/emails"


def send_email(
    settings: Settings,
    *,
    to: str,
    subject: str,
    html_body: str,
    text_body: str | None = None,
) -> None:
    if settings.resend_api_key:
        _send_via_resend(
            settings,
            to=to,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
    else:
        _send_via_smtp(
            settings,
            to=to,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )


def _send_via_resend(
    settings: Settings,
    *,
    to: str,
    subject: str,
    html_body: str,
    text_body: str | None,
) -> None:
    payload: dict[str, object] = {
        "from": settings.email_from_address,
        "to": [to],
        "subject": subject,
        "html": html_body,
    }
    if text_body:
        payload["text"] = text_body

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30.0,
    )
    response.raise_for_status()


def _send_via_smtp(
    settings: Settings,
    *,
    to: str,
    subject: str,
    html_body: str,
    text_body: str | None,
) -> None:
    msg = EmailMessage()
    msg["From"] = settings.email_from_address
    msg["To"] = to
    msg["Subject"] = subject
    if text_body:
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(html_body, subtype="html")

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port) as smtp:
        smtp.send_message(msg)
