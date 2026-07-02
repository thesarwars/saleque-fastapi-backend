"""Registry assertions for the EPIC-19 `calendar.disconnected` event kind.

Pure unit test against the `event_kinds` leaf module — no DB, no network,
no other app-module dependencies. Mirrors the assertion style used in
`tests/unit/modules/notification/test_event_kinds.py`.

Presentation note
------------------
`EVENT_KINDS` intentionally carries only `label` / `produces_notifications` /
`category` metadata (see the module docstring in `app/modules/notification/
event_kinds.py`). Deep links, notification titles, and email bodies are NOT
stored in this registry — they are supplied by the *producing* module at the
call site, the same way `app/modules/task/service.py::_notify_task_assigned`
passes `deep_link="/tasks/{task.id}"` into `NotificationService.create()` for
"task.assigned". For "calendar.disconnected" the equivalent call site is the
calendar module's disconnect/auto-disconnect flow (STORY-072 T10), which is
expected to pass `deep_link="/settings/profile"` and an explanatory payload
(e.g. "Google Calendar disconnected" / reconnect-from-Settings copy) when it
calls `NotificationService.create(event_kind="calendar.disconnected", ...)`.
This test only asserts the registry side of that contract.
"""

from __future__ import annotations

from app.modules.notification.event_kinds import (
    EVENT_KINDS,
    event_kinds_for_category,
    filter_to_event_kinds,
)

KIND = "calendar.disconnected"


def test_calendar_disconnected_is_registered() -> None:
    """The kind must exist in the registry."""
    assert KIND in EVENT_KINDS


def test_calendar_disconnected_produces_notifications() -> None:
    """calendar.disconnected must fan out (in-app + email), not be a stub kind."""
    assert EVENT_KINDS[KIND]["produces_notifications"] is True


def test_calendar_disconnected_category_is_system() -> None:
    """Category must be 'system' (not assignment/mention) — matches sibling
    system kinds such as billing.payment_failed / ai.credits_low."""
    assert EVENT_KINDS[KIND]["category"] == "system"


def test_calendar_disconnected_has_nonempty_label() -> None:
    """Human-readable label must be present (used by preference-matrix UI)."""
    label = EVENT_KINDS[KIND].get("label", "")
    assert isinstance(label, str) and label


def test_calendar_disconnected_included_in_system_category_helper() -> None:
    """event_kinds_for_category('system') must include the new kind so the
    inbox 'system' filter surfaces calendar-disconnect notifications."""
    assert KIND in event_kinds_for_category("system")


def test_calendar_disconnected_included_in_system_filter() -> None:
    """filter_to_event_kinds('system') must include the new kind (mirrors
    event_kinds_for_category, exercised via the inbox filter query param)."""
    result = filter_to_event_kinds("system")
    assert result is not None
    assert KIND in result


def test_calendar_disconnected_no_stray_keys() -> None:
    """Registry entries only carry the three documented metadata keys —
    deep-link/title/body presentation is NOT stored here (see module
    docstring above); it is supplied by the calendar module's producing
    call site (STORY-072 T10), mirroring task.assigned/_notify_task_assigned."""
    assert set(EVENT_KINDS[KIND].keys()) == {"label", "produces_notifications", "category"}
