"""Web Push (VAPID) notification channel — EPIC-26 / STORY-070.

Sends a single encrypted Web Push message to a browser endpoint using the
VAPID keys configured in :class:`~app.core.config.Settings`.  ``pywebpush`` is
imported lazily so the rest of the app (and the test suite) does not hard-depend
on it being installed/configured.

The push service returns ``404``/``410`` when a subscription is permanently
gone (browser uninstalled, permission revoked).  We surface that as
:class:`PushGone` so the caller can prune the dead ``web_push_subscriptions``
row.
"""

from __future__ import annotations

import json
import logging

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class PushGone(Exception):
    """The push endpoint is permanently gone (404/410) — prune the subscription."""


def build_subscription_info(sub: object) -> dict:
    """Build the browser PushSubscription dict from a WebPushSubscription row."""
    return {
        "endpoint": sub.endpoint,  # type: ignore[attr-defined]
        "keys": {
            "p256dh": sub.p256dh,  # type: ignore[attr-defined]
            "auth": sub.auth,  # type: ignore[attr-defined]
        },
    }


def send_one(subscription_info: dict, payload: dict) -> None:
    """Send one Web Push message (blocking I/O).

    Raises:
        PushGone: the endpoint returned 404/410 and must be pruned.
        Exception: any other transport/encryption error (caller decides whether
            to retry or swallow).
    """
    from pywebpush import WebPushException, webpush

    settings = get_settings()
    try:
        webpush(
            subscription_info=subscription_info,
            data=json.dumps(payload),
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": settings.vapid_subject},
            timeout=10,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            raise PushGone(str(exc)) from exc
        raise
