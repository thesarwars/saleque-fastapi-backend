"""Unit tests for the notifications.fanout Celery worker.

T6: fanout — per-channel sub-task isolation (a failing channel retries
    independently without re-sending already-succeeded channels).
T6: quiet-hours skips SMS but still delivers in_app+email.
T6: SMS suppressed when sms_opt_in is False.
T6: lazy-default prefs path when no preference row exists.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_PREF_REPO = "NotificationPreferenceRepository"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _notif(channels=None, user_id=None, event_kind="task.assigned"):
    return SimpleNamespace(
        id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        user_id=user_id or uuid.uuid7(),
        event_kind=event_kind,
        payload={"task_id": str(uuid.uuid7()), "title": "T"},
        channels=channels or ["in_app", "email"],
        deep_link=None,
        read_at=None,
        created_at=datetime.datetime.now(datetime.UTC),
    )


def _pref(
    *,
    in_app=True,
    email=True,
    sms=False,
    push=False,
    quiet_hours_start=None,
    quiet_hours_end=None,
    timezone="UTC",
):
    return SimpleNamespace(
        in_app=in_app,
        email=email,
        sms=sms,
        push=push,
        quiet_hours_start=quiet_hours_start,
        quiet_hours_end=quiet_hours_end,
        timezone=timezone,
    )


def _build_session_mock():
    """Build the async context manager that async_session_factory returns.

    The worker uses the combined form:
        async with async_session_factory() as session, session.begin():
    so we need async_session_factory() to return an async CM that yields a session,
    and session.begin() to also return an async CM.
    """
    mock_session = AsyncMock()
    mock_begin_cm = AsyncMock()
    mock_begin_cm.__aenter__ = AsyncMock(return_value=None)
    mock_begin_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=mock_begin_cm)

    mock_factory_cm = AsyncMock()
    mock_factory_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_factory_cm.__aexit__ = AsyncMock(return_value=False)
    return mock_factory_cm, mock_session


# ---------------------------------------------------------------------------
# T6: lazy-default prefs path
# ---------------------------------------------------------------------------


class TestLazyDefaults:
    @pytest.mark.asyncio
    async def test_in_app_delivered_when_no_pref_row(self) -> None:
        """When no preference row exists, in_app=True by lazy default."""
        from app.workers.tasks import notifications as notif_worker

        user_id = uuid.uuid7()
        notif = _notif(channels=["in_app"], user_id=user_id)

        mock_task = MagicMock()
        mock_task.retry = MagicMock(side_effect=Exception("should not retry"))

        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=None)  # No pref row
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=False)

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(
                notif_worker,
                _PREF_REPO,
                return_value=mock_pref_repo,
            ),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch("app.modules.notification.channels.in_app.deliver") as mock_in_app,
        ):
            result = await notif_worker._deliver_channel_async(
                str(notif.id), "in_app", task=mock_task
            )

        mock_in_app.assert_called_once()
        assert result["delivered"] is True

    @pytest.mark.asyncio
    async def test_email_delivered_when_no_pref_row(self) -> None:
        """When no preference row, email=True by lazy default."""
        from app.workers.tasks import notifications as notif_worker

        user_id = uuid.uuid7()
        notif = _notif(channels=["email"], user_id=user_id)

        mock_task = MagicMock()
        mock_task.retry = MagicMock(side_effect=Exception("should not retry"))

        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=None)
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=False)

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(
                notif_worker,
                _PREF_REPO,
                return_value=mock_pref_repo,
            ),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch("app.modules.notification.channels.email.deliver") as mock_email,
        ):
            result = await notif_worker._deliver_channel_async(
                str(notif.id), "email", task=mock_task
            )

        mock_email.assert_called_once()
        assert result["delivered"] is True


# ---------------------------------------------------------------------------
# T6: SMS suppressed when sms_opt_in is False
# ---------------------------------------------------------------------------


class TestSmsSuppressedWhenOptIn:
    @pytest.mark.asyncio
    async def test_sms_skipped_when_opt_in_false(self) -> None:
        from app.workers.tasks import notifications as notif_worker

        user_id = uuid.uuid7()
        notif = _notif(channels=["sms"], user_id=user_id)

        mock_task = MagicMock()
        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=_pref(sms=True))
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=False)  # opt-in=False
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(
                notif_worker,
                _PREF_REPO,
                return_value=mock_pref_repo,
            ),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch("app.modules.notification.channels.sms.deliver") as mock_sms,
        ):
            result = await notif_worker._deliver_channel_async(
                str(notif.id), "sms", task=mock_task
            )

        mock_sms.assert_not_called()
        assert result["skipped"] is True
        assert result["reason"] == "sms_opt_in_false"


# ---------------------------------------------------------------------------
# T6: Quiet hours skips SMS but not in_app / email
# ---------------------------------------------------------------------------


class TestQuietHours:
    @pytest.mark.asyncio
    async def test_quiet_hours_skip_sms(self) -> None:
        from app.workers.tasks import notifications as notif_worker
        from app.workers.tasks.notifications import _is_in_quiet_hours

        # Build a pref where quiet hours covers the entire day
        pref = _pref(
            sms=True,
            quiet_hours_start=datetime.time(0, 0),
            quiet_hours_end=datetime.time(23, 59),
            timezone="UTC",
        )

        assert _is_in_quiet_hours(pref) is True

        user_id = uuid.uuid7()
        notif_sms = _notif(channels=["sms"], user_id=user_id)

        mock_task = MagicMock()
        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif_sms])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=pref)
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=True)
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(
                notif_worker,
                _PREF_REPO,
                return_value=mock_pref_repo,
            ),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch("app.modules.notification.channels.sms.deliver") as mock_sms_del,
        ):
            result = await notif_worker._deliver_channel_async(
                str(notif_sms.id), "sms", task=mock_task
            )

        # SMS should be skipped (quiet hours)
        mock_sms_del.assert_not_called()
        assert result["skipped"] is True
        assert result["reason"] == "quiet_hours"

    @pytest.mark.asyncio
    async def test_in_app_not_affected_by_quiet_hours(self) -> None:
        from app.workers.tasks import notifications as notif_worker

        pref = _pref(
            in_app=True,
            quiet_hours_start=datetime.time(0, 0),
            quiet_hours_end=datetime.time(23, 59),
            timezone="UTC",
        )

        user_id = uuid.uuid7()
        notif = _notif(channels=["in_app"], user_id=user_id)
        mock_task = MagicMock()
        mock_task.retry = MagicMock(side_effect=Exception("should not retry"))

        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=pref)
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=True)
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(
                notif_worker,
                _PREF_REPO,
                return_value=mock_pref_repo,
            ),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch("app.modules.notification.channels.in_app.deliver") as mock_in_app,
        ):
            result = await notif_worker._deliver_channel_async(
                str(notif.id), "in_app", task=mock_task
            )

        mock_in_app.assert_called_once()
        assert result["delivered"] is True


# ---------------------------------------------------------------------------
# T6: per-channel sub-task isolation — a channel failure retries independently
# ---------------------------------------------------------------------------


class TestPerChannelRetryIsolation:
    """Verify option (a): deliver_channel is dispatched once per (notif, channel)
    so failures on one channel do not affect other channels."""

    @pytest.mark.asyncio
    async def test_fanout_dispatches_one_sub_task_per_channel(self) -> None:
        from app.workers.tasks import notifications as notif_worker

        user_id = uuid.uuid7()
        notif = _notif(channels=["in_app", "email", "sms"], user_id=user_id)
        notif_id = str(notif.id)

        dispatched_calls: list[tuple] = []

        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])

        mock_deliver_channel = MagicMock()

        def _record_dispatch(n_id, ch):
            dispatched_calls.append((n_id, ch))

        mock_deliver_channel.delay = MagicMock(side_effect=_record_dispatch)

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker,
                "NotificationRepository",
                return_value=mock_notif_repo,
            ),
            patch.object(notif_worker, "deliver_channel", mock_deliver_channel),
        ):
            result = await notif_worker._fanout_async([notif_id])

        # Expect 3 sub-task dispatches — one per channel
        assert result["dispatched"] == 3
        channels_dispatched = {ch for _, ch in dispatched_calls}
        assert channels_dispatched == {"in_app", "email", "sms"}

        # Each dispatch is independent — proving per-channel isolation.
        # If one channel fails, only that (notif_id, channel) pair is retried.
        for n_id, _ in dispatched_calls:
            assert n_id == notif_id

    @pytest.mark.asyncio
    async def test_failed_channel_retries_without_resending_siblings(self) -> None:
        """A failing SMS delivery retries the SMS sub-task and NEVER invokes the
        email channel — the AC's "channel-specific" retry guarantee (architect
        Required Change 5). Because deliver_channel runs one channel per task,
        the email send cannot be duplicated by an SMS retry.
        """
        from app.workers.tasks import notifications as notif_worker

        class _Retry(Exception):
            """Stand-in for celery.exceptions.Retry raised by task.retry()."""

        user_id = uuid.uuid7()
        notif = _notif(channels=["email", "sms"], user_id=user_id)

        mock_task = MagicMock()
        mock_task.retry = MagicMock(side_effect=_Retry())

        mock_cm, _ = _build_session_mock()
        mock_notif_repo = MagicMock()
        mock_notif_repo.get_by_ids = AsyncMock(return_value=[notif])
        mock_pref_repo = MagicMock()
        mock_pref_repo.get = AsyncMock(return_value=_pref(sms=True))  # no quiet hours
        mock_auth_svc = MagicMock()
        mock_auth_svc.get_sms_opt_in = AsyncMock(return_value=True)
        mock_auth_svc.get_user_phone = AsyncMock(return_value="+15551234567")
        mock_auth_svc.get_user_email = AsyncMock(return_value="u@x.com")

        with (
            patch.object(notif_worker, "async_session_factory", return_value=mock_cm),
            patch.object(notif_worker, "set_rls_bypass", return_value=MagicMock()),
            patch.object(notif_worker, "reset_rls_context"),
            patch.object(
                notif_worker, "NotificationRepository", return_value=mock_notif_repo
            ),
            patch.object(notif_worker, _PREF_REPO, return_value=mock_pref_repo),
            patch.object(notif_worker, "AuthService", return_value=mock_auth_svc),
            patch(
                "app.modules.notification.channels.sms.deliver",
                side_effect=RuntimeError("twilio down"),
            ) as mock_sms,
            patch("app.modules.notification.channels.email.deliver") as mock_email,
        ):
            # Delivering ONLY the sms channel; its failure must trigger retry.
            with pytest.raises(_Retry):
                await notif_worker._deliver_channel_async(
                    str(notif.id), "sms", task=mock_task
                )

        mock_sms.assert_called_once()        # the failing channel was attempted
        mock_email.assert_not_called()       # sibling channel untouched by sms failure
        mock_task.retry.assert_called_once()  # exactly one retry, scoped to sms
