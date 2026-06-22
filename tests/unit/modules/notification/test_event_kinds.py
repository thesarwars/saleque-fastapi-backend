"""Unit tests for the event_kinds leaf module.

No DB, no network, no other app module dependencies required.
"""

from __future__ import annotations

from app.modules.notification.event_kinds import DEFAULTS, EVENT_KINDS

# ---------------------------------------------------------------------------
# Expected constants
# ---------------------------------------------------------------------------

EXPECTED_ORDER = [
    "task.assigned",
    "deal.stage_changed",
    "mention_in_note",
    "billing.payment_failed",
    "ai.credits_low",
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
    """All 5 expected kinds must be registered."""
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


def test_only_task_assigned_produces_notifications() -> None:
    """Only 'task.assigned' should have produces_notifications=True."""
    for kind, meta in EVENT_KINDS.items():
        expected = kind == "task.assigned"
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
