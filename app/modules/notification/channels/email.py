"""Email notification channel.

Renders a lightweight HTML email from event_kind + payload and delivers it via
integrations.email.send_email.

Note: MJML-based templating is deferred to epic-level follow-up work.
"""

from __future__ import annotations

import logging

from app.core.config import get_settings
from app.integrations.email import send_email

logger = logging.getLogger(__name__)


def _render_html(event_kind: str, payload: dict) -> str:
    """Render a simple light-HTML body for the given event."""
    title = _event_title(event_kind)
    lines = []
    for key, value in payload.items():
        lines.append(f"<li><strong>{key}:</strong> {value}</li>")
    detail_list = f"<ul>{''.join(lines)}</ul>" if lines else ""
    return (
        "<html><body>"
        f"<h2 style='color:#1a1a2e'>{title}</h2>"
        f"{detail_list}"
        "<p style='color:#666;font-size:12px'>Saleque CRM</p>"
        "</body></html>"
    )


def _render_text(event_kind: str, payload: dict) -> str:
    """Plain-text fallback."""
    title = _event_title(event_kind)
    details = "\n".join(f"  {k}: {v}" for k, v in payload.items())
    return f"{title}\n\n{details}\n\n-- Saleque CRM"


def _event_title(event_kind: str) -> str:
    """Human-readable title for well-known event kinds."""
    titles: dict[str, str] = {
        "task.assigned": "You have been assigned a task",
        "deal.stage_changed": "A deal stage has changed",
        "calendar.disconnected": "Your Google Calendar was disconnected",
    }
    return titles.get(event_kind, f"Notification: {event_kind.replace('.', ' ').title()}")


def deliver(notification: object, recipient_ctx: dict) -> None:
    """Render and send an email notification.

    recipient_ctx must contain "email".
    Raises on send failure (so the Celery task retries).
    """
    to_email: str | None = recipient_ctx.get("email")
    if not to_email:
        logger.warning(
            "email channel: no email address for notification %s — skipping",
            getattr(notification, "id", None),
        )
        return

    event_kind: str = getattr(notification, "event_kind", "")
    payload: dict = getattr(notification, "payload", {})

    subject = _event_title(event_kind)
    html_body = _render_html(event_kind, payload)
    text_body = _render_text(event_kind, payload)

    settings = get_settings()
    send_email(settings, to=to_email, subject=subject, html_body=html_body, text_body=text_body)
    logger.info(
        "email channel: sent notification %s to %s",
        getattr(notification, "id", None),
        to_email,
    )
