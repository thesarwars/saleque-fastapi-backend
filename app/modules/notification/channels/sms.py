"""SMS notification channel.

Renders a short text message from event_kind + payload and delivers it via
integrations.twilio.send_sms.

Raises on failure so the Celery task can retry.
"""

from __future__ import annotations

import logging

from app.core.config import get_settings
from app.integrations.twilio import send_sms

logger = logging.getLogger(__name__)


def _render_text(event_kind: str, payload: dict) -> str:
    """Render a concise SMS body for the event."""
    titles: dict[str, str] = {
        "task.assigned": "You have a new task assigned",
        "deal.stage_changed": "A deal stage has changed",
    }
    title = titles.get(event_kind, f"Saleque: {event_kind.replace('.', ' ')}")

    # Include key payload fields concisely
    parts = [title]
    if "title" in payload:
        parts.append(f"'{payload['title']}'")
    elif "name" in payload:
        parts.append(f"'{payload['name']}'")
    return " ".join(parts)


def deliver(notification: object, recipient_ctx: dict) -> None:
    """Render and send an SMS notification.

    recipient_ctx must contain "phone".
    Raises on send failure (so the Celery task retries).
    """
    phone: str | None = recipient_ctx.get("phone")
    if not phone:
        logger.warning(
            "sms channel: no phone number for notification %s — skipping",
            getattr(notification, "id", None),
        )
        return

    event_kind: str = getattr(notification, "event_kind", "")
    payload: dict = getattr(notification, "payload", {})
    body = _render_text(event_kind, payload)

    settings = get_settings()
    send_sms(settings, to=phone, body=body)
    logger.info(
        "sms channel: sent notification %s to %s",
        getattr(notification, "id", None),
        phone,
    )
