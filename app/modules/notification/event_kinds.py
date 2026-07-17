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
    category            : inbox filter category ("assignment" | "mention" | "system").
                          Used by event_kinds_for_category() to build IN clauses.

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
        "category": "assignment",
    },
    "deal.stage_changed": {
        "label": "Deal stage changed",
        "produces_notifications": True,
        "category": "system",
    },
    "mention_in_note": {
        "label": "Mention in note",
        "produces_notifications": True,
        "category": "mention",
    },
    "billing.payment_failed": {
        "label": "Payment failed",
        "produces_notifications": True,
        "category": "system",
    },
    "ai.credits_low": {
        "label": "AI credits low",
        "produces_notifications": False,
        "category": "system",
    },
    "calendar.disconnected": {
        "label": "Calendar disconnected",
        "produces_notifications": True,
        "category": "system",
    },
    "csv.import_completed": {
        "label": "CSV import completed",
        "produces_notifications": True,
        "category": "system",
    },
    "csv.import_failed": {
        "label": "CSV import failed",
        "produces_notifications": True,
        "category": "system",
    },
    "mail.message_received": {
        "label": "New mail received",
        "produces_notifications": True,
        "category": "system",
    },
    "mail.scheduled_send_failed": {
        "label": "Scheduled email failed to send",
        "produces_notifications": True,
        "category": "system",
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

# ---------------------------------------------------------------------------
# Category helper
# ---------------------------------------------------------------------------

_FILTER_TO_CATEGORY: dict[str, str] = {
    "assignments": "assignment",
    "mentions": "mention",
    "system": "system",
}


def event_kinds_for_category(category: str) -> list[str]:
    """Return the list of event_kind strings that belong to *category*.

    *category* must be one of the values stored in EVENT_KINDS[...]["category"]
    (e.g. "assignment", "mention", "system").  Pass the *filter* query param
    value through _FILTER_TO_CATEGORY first, or call with the raw category value.

    Returns an empty list when no kinds match (safe for use in SQL IN clauses —
    callers should treat an empty list as "match nothing").
    """
    return [kind for kind, meta in EVENT_KINDS.items() if meta.get("category") == category]


def filter_to_event_kinds(filter_value: str) -> list[str] | None:
    """Map an inbox filter query-param value to a list of event_kind strings.

    Returns None for "all" (no filter), or a list for the named category.
    Callers should omit the WHERE clause entirely when None is returned.
    """
    if filter_value == "all":
        return None
    category = _FILTER_TO_CATEGORY.get(filter_value)
    if category is None:
        return []
    return event_kinds_for_category(category)
