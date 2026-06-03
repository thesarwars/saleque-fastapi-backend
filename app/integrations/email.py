"""Email delivery adapter (SMTP / Mailhog for local dev)."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage

from app.core.config import Settings


def send_email(
    settings: Settings,
    *,
    to: str,
    subject: str,
    html_body: str,
    text_body: str | None = None,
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
