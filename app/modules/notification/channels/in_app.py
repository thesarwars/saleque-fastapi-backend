"""In-app notification channel.

The notification row in the `notifications` table IS the in-app notification.
Delivery here is a no-op confirmation; the bell-count endpoint reads the row
directly.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def deliver(notification: object, recipient_ctx: dict) -> None:  # noqa: ARG001
    """No-op delivery: the DB row is the in-app notification.

    Logs confirmation for observability.
    """
    notif_id = getattr(notification, "id", None)
    user_id = getattr(notification, "user_id", None)
    logger.info(
        "in_app: notification confirmed in-app for user=%s notif_id=%s",
        user_id,
        notif_id,
    )
