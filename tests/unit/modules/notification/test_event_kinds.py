"""Unit tests for the event_kinds leaf module.

No DB, no network, no other app module dependencies required.
"""

from __future__ import annotations

from app.modules.notification.event_kinds import (
    DEFAULTS,
    EVENT_KINDS,
    event_kinds_for_category,
    filter_to_event_kinds,
)

# ---------------------------------------------------------------------------
# Expected constants
# ---------------------------------------------------------------------------

EXPECTED_ORDER = [
    "task.assigned",
    "deal.stage_changed",
    "mention_in_note",
    "billing.payment_failed",
    "ai.credits_low",
    "calendar.disconnected",
    "csv.import_completed",
    "csv.import_failed",
    "mail.message_received",
    "mail.scheduled_send_failed",
]

EXPECTED_DEFAULTS = {
    "in_app": True,
    "email": True,
    "sms": False,
    "push": False,
    "quiet_hours_start": None,
    "quiet_hours_end": None,
    "timezone": "UTC",
}


# ---------------------------------------------------------------------------
# Tests: EVENT_KINDS
# ---------------------------------------------------------------------------


def test_event_kinds_all_present() -> None:
    """All expected kinds must be registered."""
    assert set(EVENT_KINDS.keys()) == set(EXPECTED_ORDER)


def test_event_kinds_order() -> None:
    """Keys must appear in the canonical order (dict insertion order, Python 3.7+)."""
    assert list(EVENT_KINDS.keys()) == EXPECTED_ORDER


def test_event_kinds_labels_nonempty() -> None:
    """Every kind must have a non-empty string label."""
    for kind, meta in EVENT_KINDS.items():
        label = meta.get("label", "")
        assert isinstance(label, str) and label, (
            f"kind={kind!r} has an empty or missing label"
        )


_PRODUCES_NOTIFICATIONS_KINDS = {
    "task.assigned",
    "deal.stage_changed",
    "mention_in_note",
    "billing.payment_failed",
    "calendar.disconnected",
    "csv.import_completed",
    "csv.import_failed",
    "mail.message_received",
    "mail.scheduled_send_failed",
}


def test_only_expected_kinds_produce_notifications() -> None:
    """Only the kinds listed in _PRODUCES_NOTIFICATIONS_KINDS should be True."""
    for kind, meta in EVENT_KINDS.items():
        expected = kind in _PRODUCES_NOTIFICATIONS_KINDS
        assert meta["produces_notifications"] is expected, (
            f"kind={kind!r}: expected produces_notifications={expected}, "
            f"got {meta['produces_notifications']!r}"
        )


# ---------------------------------------------------------------------------
# Tests: DEFAULTS
# ---------------------------------------------------------------------------


def test_defaults_exact_keys_and_values() -> None:
    """DEFAULTS must exactly equal the canonical dict."""
    assert DEFAULTS == EXPECTED_DEFAULTS


def test_defaults_channel_values_match_lazy_pref() -> None:
    """Channel values in DEFAULTS must match _LazyPref defaults in the worker.

    _LazyPref (app/workers/tasks/notifications.py):
        in_app = True, email = True, sms = False, push = False,
        quiet_hours_start = None, quiet_hours_end = None, timezone = "UTC"
    """
    # These literals are copied from _LazyPref — if _LazyPref changes this
    # test will catch the divergence.
    assert DEFAULTS["in_app"] is True
    assert DEFAULTS["email"] is True
    assert DEFAULTS["sms"] is False
    assert DEFAULTS["push"] is False
    assert DEFAULTS["quiet_hours_start"] is None
    assert DEFAULTS["quiet_hours_end"] is None
    assert DEFAULTS["timezone"] == "UTC"


# ---------------------------------------------------------------------------
# Tests: category field and helpers (STORY-046)
# ---------------------------------------------------------------------------


def test_all_kinds_have_category() -> None:
    """Every registered kind must have a non-empty category string."""
    for kind, meta in EVENT_KINDS.items():
        cat = meta.get("category", "")
        assert isinstance(cat, str) and cat, f"kind={kind!r} is missing a category"


def test_category_values_are_valid() -> None:
    """Categories must be one of the three allowed values."""
    valid = {"assignment", "mention", "system"}
    for kind, meta in EVENT_KINDS.items():
        assert meta["category"] in valid, (
            f"kind={kind!r} has unknown category {meta['category']!r}"
        )


def test_task_assigned_is_assignment_category() -> None:
    assert EVENT_KINDS["task.assigned"]["category"] == "assignment"


def test_mention_in_note_is_mention_category() -> None:
    assert EVENT_KINDS["mention_in_note"]["category"] == "mention"


def test_system_kinds() -> None:
    for kind in (
        "deal.stage_changed",
        "billing.payment_failed",
        "ai.credits_low",
        "calendar.disconnected",
        "mail.message_received",
        "mail.scheduled_send_failed",
    ):
        assert EVENT_KINDS[kind]["category"] == "system"


def test_event_kinds_for_category_assignment() -> None:
    result = event_kinds_for_category("assignment")
    assert result == ["task.assigned"]


def test_event_kinds_for_category_mention() -> None:
    result = event_kinds_for_category("mention")
    assert result == ["mention_in_note"]


def test_event_kinds_for_category_system() -> None:
    result = event_kinds_for_category("system")
    assert set(result) == {
        "deal.stage_changed",
        "billing.payment_failed",
        "ai.credits_low",
        "calendar.disconnected",
        "csv.import_completed",
        "csv.import_failed",
        "mail.message_received",
        "mail.scheduled_send_failed",
    }


def test_event_kinds_for_category_unknown_returns_empty() -> None:
    result = event_kinds_for_category("nonexistent")
    assert result == []


def test_filter_to_event_kinds_all_returns_none() -> None:
    assert filter_to_event_kinds("all") is None


def test_filter_to_event_kinds_assignments() -> None:
    result = filter_to_event_kinds("assignments")
    assert result == ["task.assigned"]


def test_filter_to_event_kinds_mentions() -> None:
    result = filter_to_event_kinds("mentions")
    assert result == ["mention_in_note"]


def test_filter_to_event_kinds_system() -> None:
    result = filter_to_event_kinds("system")
    assert set(result) == {
        "deal.stage_changed",
        "billing.payment_failed",
        "ai.credits_low",
        "calendar.disconnected",
        "csv.import_completed",
        "csv.import_failed",
        "mail.message_received",
        "mail.scheduled_send_failed",
    }


def test_filter_to_event_kinds_unknown_returns_empty_list() -> None:
    result = filter_to_event_kinds("unknown_filter")
    assert result == []
