"""STORY-045 T4: NotificationPreferenceService — matrix + guarded update."""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.notification.event_kinds import EVENT_KINDS
from app.modules.notification.schemas import PreferenceUpdateIn
from app.modules.notification.service import NotificationPreferenceService


def _row(event_kind: str, **over) -> SimpleNamespace:
    base = dict(
        id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        event_kind=event_kind,
        in_app=True,
        email=True,
        sms=False,
        push=False,
        quiet_hours_start=None,
        quiet_hours_end=None,
        timezone="UTC",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _svc() -> NotificationPreferenceService:
    svc = NotificationPreferenceService(MagicMock())
    svc._pref_repo = AsyncMock()
    svc._audit = AsyncMock()
    return svc


# ── get_matrix ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_matrix_returns_all_registry_kinds_with_defaults() -> None:
    svc = _svc()
    svc._pref_repo.list_for_user = AsyncMock(return_value=[])

    # push_available mirrors VAPID config (EPIC-26 / STORY-070); pin it off here.
    with patch(
        "app.modules.notification.service.get_settings",
        return_value=SimpleNamespace(push_enabled=False),
    ):
        matrix = await svc.get_matrix(uuid.uuid7(), sms_opt_in=False)

    assert len(matrix.items) == len(EVENT_KINDS)
    assert {i.event_kind for i in matrix.items} == set(EVENT_KINDS)
    assert matrix.sms_opt_in is False
    task = next(i for i in matrix.items if i.event_kind == "task.assigned")
    # Defaults applied when no stored row.
    assert (task.in_app, task.email, task.sms, task.push) == (True, True, False, False)
    assert task.produces_notifications is True
    assert task.push_available is False


@pytest.mark.asyncio
async def test_matrix_push_available_reflects_vapid_configured() -> None:
    """When VAPID is configured, push_available flips to True (STORY-070)."""
    svc = _svc()
    svc._pref_repo.list_for_user = AsyncMock(return_value=[])

    with patch(
        "app.modules.notification.service.get_settings",
        return_value=SimpleNamespace(push_enabled=True),
    ):
        matrix = await svc.get_matrix(uuid.uuid7(), sms_opt_in=False)

    task = next(i for i in matrix.items if i.event_kind == "task.assigned")
    assert task.push_available is True


@pytest.mark.asyncio
async def test_matrix_reflects_stored_override() -> None:
    svc = _svc()
    svc._pref_repo.list_for_user = AsyncMock(
        return_value=[_row("task.assigned", email=False, timezone="Asia/Dhaka")]
    )

    matrix = await svc.get_matrix(uuid.uuid7(), sms_opt_in=True)

    task = next(i for i in matrix.items if i.event_kind == "task.assigned")
    assert task.email is False
    assert task.timezone == "Asia/Dhaka"
    assert matrix.sms_opt_in is True


# ── update guards ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_toggle_sms_without_opt_in_blocked() -> None:
    """Spec scenario 1: toggling SMS on without opt-in is blocked."""
    svc = _svc()
    with pytest.raises(AppError) as ei:
        await svc.update(
            uuid.uuid7(),
            "task.assigned",
            PreferenceUpdateIn(sms=True),
            sms_opt_in=False,
        )
    assert ei.value.status_code == 409
    assert ei.value.code == "E_SMS_OPT_IN_REQUIRED"
    svc._pref_repo.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_toggle_sms_with_opt_in_succeeds_and_audits() -> None:
    svc = _svc()
    svc._pref_repo.upsert = AsyncMock(return_value=_row("task.assigned", sms=True))

    out = await svc.update(
        uuid.uuid7(),
        "task.assigned",
        PreferenceUpdateIn(sms=True),
        sms_opt_in=True,
        organization_id=uuid.uuid7(),
        ip_address="1.2.3.4",
    )

    assert out.sms is True
    svc._pref_repo.upsert.assert_awaited_once()
    svc._audit.record.assert_awaited_once()
    assert svc._audit.record.call_args.kwargs["action"] == "notification.preference_updated"


@pytest.mark.asyncio
async def test_push_toggle_rejected_when_vapid_unconfigured() -> None:
    svc = _svc()
    with (
        patch(
            "app.modules.notification.service.get_settings",
            return_value=SimpleNamespace(push_enabled=False),
        ),
        pytest.raises(AppError) as ei,
    ):
        await svc.update(
            uuid.uuid7(), "task.assigned", PreferenceUpdateIn(push=True), sms_opt_in=True
        )
    assert ei.value.status_code == 422
    assert ei.value.code == "E_PUSH_UNAVAILABLE"
    svc._pref_repo.upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_toggle_accepted_when_vapid_configured() -> None:
    """With VAPID configured, enabling push persists the preference (STORY-070)."""
    svc = _svc()
    svc._pref_repo.upsert = AsyncMock(return_value=_row("task.assigned", push=True))

    with patch(
        "app.modules.notification.service.get_settings",
        return_value=SimpleNamespace(push_enabled=True),
    ):
        out = await svc.update(
            uuid.uuid7(),
            "task.assigned",
            PreferenceUpdateIn(push=True),
            sms_opt_in=True,
            organization_id=uuid.uuid7(),
            ip_address="1.2.3.4",
        )

    assert out.push is True
    svc._pref_repo.upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_event_kind_404() -> None:
    svc = _svc()
    with pytest.raises(AppError) as ei:
        await svc.update(
            uuid.uuid7(), "nope.nonexistent", PreferenceUpdateIn(email=False), sms_opt_in=True
        )
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_quiet_hours_update_persists_and_audits() -> None:
    svc = _svc()
    svc._pref_repo.upsert = AsyncMock(
        return_value=_row(
            "task.assigned",
            quiet_hours_start=datetime.time(22, 0),
            quiet_hours_end=datetime.time(7, 0),
        )
    )

    out = await svc.update(
        uuid.uuid7(),
        "task.assigned",
        PreferenceUpdateIn(
            quiet_hours_start=datetime.time(22, 0), quiet_hours_end=datetime.time(7, 0)
        ),
        sms_opt_in=False,
        ip_address="9.9.9.9",
    )

    assert out.quiet_hours_start == datetime.time(22, 0)
    # Audit metadata must be JSON-serialisable (times → isoformat strings).
    meta = svc._audit.record.call_args.kwargs["metadata"]
    assert meta["changed"]["quiet_hours_start"] == "22:00:00"
