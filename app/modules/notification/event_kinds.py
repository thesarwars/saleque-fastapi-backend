"""Notification event-kind registry and channel defaults.

This is a dependency-free leaf module — it imports nothing from other
app modules and may be imported anywhere without risk of circular imports.

EVENT_KINDS
-----------
Ordered mapping of event_kind string -> metadata dict:
    label               : human-readable display name
    produces_notifications: whether the event currently fans-out to users.
                            False signals "coming soon" kinds that are
                            registered for forward-compatibility but do not
                            yet trigger notifications.

DEFAULTS
--------
Canonical default values for a NotificationPreference row when no explicit
preference has been saved.  These values MUST stay in sync with the
_LazyPref class inside app/workers/tasks/notifications.py.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Event-kind registry
# ---------------------------------------------------------------------------

EVENT_KINDS: dict[str, dict] = {
    "task.assigned": {
        "label": "Task assigned",
        "produces_notifications": True,
    },
    "deal.stage_changed": {
        "label": "Deal stage changed",
        "produces_notifications": False,
    },
    "mention_in_note": {
        "label": "Mention in note",
        "produces_notifications": False,
    },
    "billing.payment_failed": {
        "label": "Payment failed",
        "produces_notifications": False,
    },
    "ai.credits_low": {
        "label": "AI credits low",
        "produces_notifications": False,
    },
}

# ---------------------------------------------------------------------------
# Canonical preference defaults
# Must match _LazyPref in app/workers/tasks/notifications.py exactly.
# ---------------------------------------------------------------------------

DEFAULTS: dict[str, object] = {
    "in_app": True,
    "email": True,
    "sms": False,
    "push": False,
    "quiet_hours_start": None,
    "quiet_hours_end": None,
    "timezone": "UTC",
}
