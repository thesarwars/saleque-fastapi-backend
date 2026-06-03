"""Celery tasks for transactional email."""

from __future__ import annotations

from app.core.config import get_settings
from app.integrations.email import send_email
from app.workers.celery_app import celery_app


@celery_app.task(name="email.send_verification")
def send_verification_email(
    user_id: str,
    raw_token: str,
    email: str,
    full_name: str,
) -> None:
    settings = get_settings()
    verify_url = f"{settings.frontend_url.rstrip('/')}/verify-email?token={raw_token}"
    subject = "Verify your Saleque account"
    html_body = (
        f"<p>Hi {full_name},</p>"
        f"<p>Please verify your email by clicking the link below:</p>"
        f'<p><a href="{verify_url}">Verify email</a></p>'
        f"<p>This link expires in 24 hours.</p>"
        f"<p>If you did not create an account, you can ignore this email.</p>"
    )
    text_body = (
        f"Hi {full_name},\n\n"
        f"Verify your email: {verify_url}\n\n"
        f"This link expires in 24 hours."
    )
    send_email(
        settings,
        to=email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
