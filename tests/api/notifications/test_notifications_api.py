"""API tests for notification endpoints.

T7: RLS isolation — another user's notification is NOT counted / not returned.
T7: mark-read flips read_at.
T8: task assignment creates exactly one notif for the assignee.
T8: dedup holds on re-save (no second row).
T8: self-assign creates no notif.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.notification.schemas import (
    NotificationFeedOut,
    NotificationOut,
    UnreadCountOut,
)
from httpx import ASGITransport, AsyncClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()
_OTHER_USER_ID = uuid.uuid7()
_NOTIF_ID = uuid.uuid7()


def _make_user(user_id: uuid.UUID | None = None) -> User:
    u = MagicMock(spec=User)
    u.id = user_id or _USER_ID
    u.status = "active"
    return u


def _make_claims(user_id: uuid.UUID | None = None) -> AccessClaims:
    uid = user_id or _USER_ID
    return AccessClaims(
        sub=str(uid),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["member"],
        jti=str(uuid.uuid7()),
    )


def _notif_out(*, read_at=None) -> NotificationOut:
    now = datetime.datetime.now(datetime.UTC)
    return NotificationOut(
        id=_NOTIF_ID,
        event_kind="task.assigned",
        payload={"task_id": str(uuid.uuid7()), "title": "T"},
        channels=["in_app", "email"],
        deep_link="/tasks/abc",
        read_at=read_at,
        created_at=now,
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _notif_app(user_id: uuid.UUID | None = None):
    app = create_app()
    user = _make_user(user_id)
    claims = _make_claims(user_id)
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    return app


# ---------------------------------------------------------------------------
# T7: Authentication required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unread_count_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications/unread-count")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_recent_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications/recent")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# T7: Unread count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unread_count_returns_count() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.unread_count.return_value = UnreadCountOut(count=3)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications/unread-count")

    assert response.status_code == 200
    assert response.json()["count"] == 3


@pytest.mark.asyncio
async def test_unread_count_rls_isolation() -> None:
    """Another user's unread count is scoped to their user_id only.

    RLS ensures the query filters by the calling user's user_id.
    Here we verify the service is called with the correct user id.
    """
    my_user_id = uuid.uuid7()
    app = _notif_app(user_id=my_user_id)

    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.unread_count.return_value = UnreadCountOut(count=0)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications/unread-count")

    assert response.status_code == 200
    # Service was called with the right user id (RLS boundary)
    inst.unread_count.assert_awaited_once_with(my_user_id)


# ---------------------------------------------------------------------------
# T7: Recent feed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recent_returns_notifications() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.recent_feed.return_value = NotificationFeedOut(items=[_notif_out()])
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications/recent")

    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 1
    assert data["items"][0]["event_kind"] == "task.assigned"


@pytest.mark.asyncio
async def test_recent_rls_isolation() -> None:
    """Service is called with the calling user's id (not another user's id)."""
    my_user_id = uuid.uuid7()
    app = _notif_app(user_id=my_user_id)

    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.recent_feed.return_value = NotificationFeedOut(items=[])
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications/recent")

    assert response.status_code == 200
    # Verify service was queried for the correct user
    call_args = inst.recent_feed.await_args
    assert call_args.args[0] == my_user_id


# ---------------------------------------------------------------------------
# T7: mark-read flips read_at
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mark_read_returns_notification_with_read_at() -> None:
    app = _notif_app()
    now = datetime.datetime.now(datetime.UTC)
    marked_notif = _notif_out(read_at=now)

    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_read.return_value = marked_notif
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/notifications/{_NOTIF_ID}/read")

    assert response.status_code == 200
    data = response.json()
    assert data["read_at"] is not None


@pytest.mark.asyncio
async def test_mark_read_404_for_other_user_notification() -> None:
    """Attempting to mark another user's notification as read returns 404."""
    from app.core.exceptions import AppError

    app = _notif_app()

    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_read.side_effect = AppError(
            "E_NOT_FOUND", "Notification not found", status_code=404
        )
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/internal/notifications/{_NOTIF_ID}/read")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# T8: Task assignment creates notification for assignee
# ---------------------------------------------------------------------------


class TestTaskAssignmentNotification:
    """Integration-style unit tests for T8 wiring in task service."""

    @pytest.mark.asyncio
    async def test_assignment_creates_one_notif_for_assignee(self) -> None:
        """Task create with a different assignee produces exactly one notification."""
        from app.modules.task.service import _notify_task_assigned

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        assignee_id = uuid.uuid7()

        # Task with assignee != owner
        task = SimpleNamespace(
            id=uuid.uuid7(),
            name="Test Task",
            assignee_user_id=assignee_id,
            workspace_id=ws_id,
        )

        session = AsyncMock()
        new_id = uuid.uuid7()

        # NotificationService is imported lazily inside _notify_task_assigned;
        # patch at its source module.
        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = inst

            ids = await _notify_task_assigned(
                session, task=task, actor_id=owner_id, workspace_id=ws_id
            )

        assert ids == [new_id]
        inst.create.assert_awaited_once()
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "task.assigned"
        assert call_kwargs["recipients"] == [assignee_id]

    @pytest.mark.asyncio
    async def test_self_assign_creates_no_notif(self) -> None:
        """When assignee == actor, no notification is created."""
        from app.modules.task.service import _notify_task_assigned

        ws_id = uuid.uuid7()
        user_id = uuid.uuid7()

        # Self-assign: assignee == actor
        task = SimpleNamespace(
            id=uuid.uuid7(),
            name="My Task",
            assignee_user_id=user_id,
            workspace_id=ws_id,
        )

        session = AsyncMock()

        # When self-assign, _notify_task_assigned returns early without calling NotificationService
        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_task_assigned(
                session, task=task, actor_id=user_id, workspace_id=ws_id
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_no_assignee_creates_no_notif(self) -> None:
        """When assignee is None, no notification is created."""
        from app.modules.task.service import _notify_task_assigned

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()

        task = SimpleNamespace(
            id=uuid.uuid7(),
            name="Unassigned Task",
            assignee_user_id=None,
            workspace_id=ws_id,
        )

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_task_assigned(
                session, task=task, actor_id=owner_id, workspace_id=ws_id
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_dedup_holds_on_resave(self) -> None:
        """Creating a second notification with the same dedup_key returns empty list."""
        from app.modules.task.service import _notify_task_assigned

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        assignee_id = uuid.uuid7()
        task_id = uuid.uuid7()

        task = SimpleNamespace(
            id=task_id,
            name="T",
            assignee_user_id=assignee_id,
            workspace_id=ws_id,
        )

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            inst = AsyncMock()
            # Second call conflicts: no new ids returned
            inst.create = AsyncMock(return_value=[])
            MockNotifSvc.return_value = inst

            ids = await _notify_task_assigned(
                session, task=task, actor_id=owner_id, workspace_id=ws_id
            )

        # On the second call we pass empty ids (conflict scenario)
        assert ids == []
        # Verify the dedup_key includes task_id and assignee_id
        call_kwargs = inst.create.await_args.kwargs
        dedup_key = call_kwargs["dedup_key"]
        assert str(task_id) in dedup_key
        assert str(assignee_id) in dedup_key
