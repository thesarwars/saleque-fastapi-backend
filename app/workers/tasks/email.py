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
        f"Hi {full_name},\n\nVerify your email: {verify_url}\n\nThis link expires in 24 hours."
    )
    send_email(
        settings,
        to=email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )


@celery_app.task(name="email.send_login_lockout")
def send_login_lockout_email(user_id: str, email: str, full_name: str) -> None:
    settings = get_settings()
    subject = "Saleque account temporarily locked"
    html_body = (
        f"<p>Hi {full_name},</p>"
        "<p>Your account was temporarily locked due to multiple failed login attempts.</p>"
        f"<p>If this wasn't you, reset your password: "
        f"{settings.frontend_url.rstrip('/')}/forgot-password</p>"
    )
    text_body = (
        f"Hi {full_name},\n\n"
        "Your account was temporarily locked due to multiple failed login attempts.\n"
        f"If this wasn't you, visit {settings.frontend_url.rstrip('/')}/forgot-password"
    )
    send_email(
        settings,
        to=email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )


@celery_app.task(name="email.send_invite")
def send_invite_email(
    invite_id: str,
    raw_token: str,
    email: str,
    inviter_name: str,
) -> None:
    settings = get_settings()
    accept_url = f"{settings.frontend_url.rstrip('/')}/accept-invite/{raw_token}"
    subject = f"{inviter_name} invited you to join"
    html_body = (
        f"<p>Hi,</p>"
        f"<p><strong>{inviter_name}</strong> has invited you to join their workspace.</p>"
        f'<p><a href="{accept_url}">Accept invitation</a></p>'
        f"<p>This invitation expires in 7 days.</p>"
        f"<p>If you did not expect this invitation, you can ignore this email.</p>"
    )
    text_body = (
        f"{inviter_name} has invited you to join their workspace.\n\n"
        f"Accept invitation: {accept_url}\n\nThis invitation expires in 7 days."
    )
    send_email(
        settings,
        to=email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )


@celery_app.task(name="email.send_password_reset")
def send_password_reset_email(
    user_id: str,
    raw_token: str,
    email: str,
    full_name: str,
) -> None:
    settings = get_settings()
    reset_url = f"{settings.frontend_url.rstrip('/')}/reset-password?token={raw_token}"
    subject = "Reset your Saleque password"
    html_body = (
        f"<p>Hi {full_name},</p>"
        "<p>We received a request to reset your password. Click the link below:</p>"
        f'<p><a href="{reset_url}">Reset password</a></p>'
        "<p>This link expires in 1 hour.</p>"
        "<p>If you did not request this, you can ignore this email.</p>"
    )
    text_body = (
        f"Hi {full_name},\n\nReset your password: {reset_url}\n\nThis link expires in 1 hour."
    )
    send_email(
        settings,
        to=email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
