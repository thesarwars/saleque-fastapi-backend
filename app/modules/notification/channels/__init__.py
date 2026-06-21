"""Notification channel delivery handlers.

Each channel module exposes:
    deliver(notification, recipient_ctx) -> None

Where `recipient_ctx` is a dict carrying channel-specific addressing info
(e.g. {"email": "user@example.com", "phone": "+15550001234"}).
"""
