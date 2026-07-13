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


class TestMentionInNoteNotification:
    """Unit tests for the mention_in_note producer (mirrors TestTaskAssignmentNotification).

    _notify_mention_in_note lives in app/modules/activity/service.py — it is
    the @mention-in-a-note counterpart to _notify_task_assigned.
    """

    @pytest.mark.asyncio
    async def test_mention_creates_one_notif_per_recipient(self) -> None:
        """A note @mentioning two other users produces one notification each."""
        from app.modules.activity.service import _notify_mention_in_note

        ws_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        user_a = uuid.uuid7()
        user_b = uuid.uuid7()
        activity = SimpleNamespace(id=uuid.uuid7(), parent_kind="lead", parent_id=uuid.uuid7())

        session = AsyncMock()
        new_ids = [uuid.uuid7(), uuid.uuid7()]

        # NotificationService is imported lazily inside _notify_mention_in_note;
        # patch at its source module.
        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=new_ids)
            MockNotifSvc.return_value = inst

            ids = await _notify_mention_in_note(
                session,
                activity=activity,
                mentions=[str(user_a), str(user_b)],
                actor_id=actor_id,
                workspace_id=ws_id,
            )

        assert ids == new_ids
        inst.create.assert_awaited_once()
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "mention_in_note"
        assert call_kwargs["recipients"] == [user_a, user_b]

    @pytest.mark.asyncio
    async def test_self_mention_creates_no_notif(self) -> None:
        """When the actor @mentions themselves, no notification is created."""
        from app.modules.activity.service import _notify_mention_in_note

        ws_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        activity = SimpleNamespace(id=uuid.uuid7(), parent_kind="lead", parent_id=uuid.uuid7())

        session = AsyncMock()

        # Self-mention only → _notify_mention_in_note returns early without
        # calling NotificationService.
        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_mention_in_note(
                session,
                activity=activity,
                mentions=[str(actor_id)],
                actor_id=actor_id,
                workspace_id=ws_id,
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_no_mentions_creates_no_notif(self) -> None:
        """When there are no mentions, no notification is created."""
        from app.modules.activity.service import _notify_mention_in_note

        ws_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        activity = SimpleNamespace(id=uuid.uuid7(), parent_kind="lead", parent_id=uuid.uuid7())

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_mention_in_note(
                session,
                activity=activity,
                mentions=[],
                actor_id=actor_id,
                workspace_id=ws_id,
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_dedup_key_includes_activity_id(self) -> None:
        """dedup_key carries the activity id (per-recipient grain is appended
        by NotificationService.create itself, same as task.assigned)."""
        from app.modules.activity.service import _notify_mention_in_note

        ws_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        user_id = uuid.uuid7()
        activity_id = uuid.uuid7()
        activity = SimpleNamespace(id=activity_id, parent_kind="lead", parent_id=uuid.uuid7())

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[])
            MockNotifSvc.return_value = inst

            await _notify_mention_in_note(
                session,
                activity=activity,
                mentions=[str(user_id)],
                actor_id=actor_id,
                workspace_id=ws_id,
            )

        call_kwargs = inst.create.await_args.kwargs
        assert str(activity_id) in call_kwargs["dedup_key"]


class TestDealStageChangedNotification:
    """Unit tests for the deal.stage_changed producer (mirrors TestTaskAssignmentNotification).

    _notify_deal_stage_changed lives in app/modules/deal/service.py — it is
    the deal-stage-change counterpart to _notify_task_assigned.
    """

    @pytest.mark.asyncio
    async def test_stage_change_notifies_owner(self) -> None:
        """A stage change by someone other than the owner notifies the owner."""
        from app.modules.deal.service import _notify_deal_stage_changed

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        deal = SimpleNamespace(
            id=uuid.uuid7(), name="Acme Deal", stage_id=uuid.uuid7(), owner_user_id=owner_id
        )

        session = AsyncMock()
        new_id = uuid.uuid7()

        # NotificationService is imported lazily inside _notify_deal_stage_changed;
        # patch at its source module.
        with patch(
            "app.modules.notification.service.NotificationService"
        ) as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = inst

            ids = await _notify_deal_stage_changed(
                session, deal=deal, actor_id=actor_id, workspace_id=ws_id
            )

        assert ids == [new_id]
        inst.create.assert_awaited_once()
        call_kwargs = inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "deal.stage_changed"
        assert call_kwargs["recipients"] == [owner_id]
        assert call_kwargs["workspace_id"] == ws_id
        assert str(deal.id) in call_kwargs["dedup_key"]
        assert str(deal.stage_id) in call_kwargs["dedup_key"]

    @pytest.mark.asyncio
    async def test_actor_is_owner_creates_no_notif(self) -> None:
        """When the actor IS the deal owner, no self-notification fires."""
        from app.modules.deal.service import _notify_deal_stage_changed

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        deal = SimpleNamespace(
            id=uuid.uuid7(), name="My Deal", stage_id=uuid.uuid7(), owner_user_id=owner_id
        )

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_deal_stage_changed(
                session, deal=deal, actor_id=owner_id, workspace_id=ws_id
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_no_owner_creates_no_notif(self) -> None:
        """Defensive guard: a deal with no owner produces no notification.

        deals.owner_user_id is NOT NULL in the schema — this only guards
        against a malformed stand-in object, mirroring _notify_task_assigned's
        ``assignee is None`` check.
        """
        from app.modules.deal.service import _notify_deal_stage_changed

        ws_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        deal = SimpleNamespace(
            id=uuid.uuid7(), name="Orphan Deal", stage_id=uuid.uuid7(), owner_user_id=None
        )

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_deal_stage_changed(
                session, deal=deal, actor_id=actor_id, workspace_id=ws_id
            )
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_dedup_key_includes_deal_and_stage(self) -> None:
        """dedup_key carries deal id + new stage id (per-recipient grain is
        appended by NotificationService.create itself, same as task.assigned)."""
        from app.modules.deal.service import _notify_deal_stage_changed

        ws_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        actor_id = uuid.uuid7()
        deal_id = uuid.uuid7()
        stage_id = uuid.uuid7()
        deal = SimpleNamespace(id=deal_id, name="Deal", stage_id=stage_id, owner_user_id=owner_id)

        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            inst = AsyncMock()
            inst.create = AsyncMock(return_value=[])
            MockNotifSvc.return_value = inst

            await _notify_deal_stage_changed(
                session, deal=deal, actor_id=actor_id, workspace_id=ws_id
            )

        call_kwargs = inst.create.await_args.kwargs
        dedup_key = call_kwargs["dedup_key"]
        assert str(deal_id) in dedup_key
        assert str(stage_id) in dedup_key


class TestBillingPaymentFailedNotification:
    """Unit tests for the billing.payment_failed producer.

    _notify_billing_payment_failed lives in app/modules/subscription/service.py.
    It is a SYSTEM notification (Stripe webhook context — no acting user to
    exclude); recipient is the org owner, resolved via ``org.owner_user_id``.
    Unlike the other producers it also lazily resolves a workspace to scope
    the notification to (billing is org-level; notifications are workspace-
    scoped) via a lazily-imported OrganizationService.
    """

    @pytest.mark.asyncio
    async def test_payment_failed_notifies_owner(self) -> None:
        from app.modules.subscription.service import _notify_billing_payment_failed

        org_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        ws_id = uuid.uuid7()
        org = SimpleNamespace(id=org_id, owner_user_id=owner_id)
        workspace = SimpleNamespace(id=ws_id, is_default=True)

        session = AsyncMock()
        new_id = uuid.uuid7()

        with (
            patch("app.modules.organization.service.OrganizationService") as MockOrgSvc,
            patch("app.modules.notification.service.NotificationService") as MockNotifSvc,
        ):
            org_inst = AsyncMock()
            org_inst.list_workspaces_for_org = AsyncMock(return_value=[workspace])
            MockOrgSvc.return_value = org_inst

            notif_inst = AsyncMock()
            notif_inst.create = AsyncMock(return_value=[new_id])
            MockNotifSvc.return_value = notif_inst

            ids = await _notify_billing_payment_failed(session, org=org, invoice_id="in_1")

        assert ids == [new_id]
        notif_inst.create.assert_awaited_once()
        call_kwargs = notif_inst.create.await_args.kwargs
        assert call_kwargs["event_kind"] == "billing.payment_failed"
        assert call_kwargs["recipients"] == [owner_id]
        assert call_kwargs["workspace_id"] == ws_id
        assert call_kwargs["dedup_key"] == "billing.payment_failed:in_1"

    @pytest.mark.asyncio
    async def test_no_owner_creates_no_notif(self) -> None:
        """Defensive guard: an org with no owner produces no notification."""
        from app.modules.subscription.service import _notify_billing_payment_failed

        org = SimpleNamespace(id=uuid.uuid7(), owner_user_id=None)
        session = AsyncMock()

        with patch("app.modules.notification.service.NotificationService") as MockNotifSvc:
            ids = await _notify_billing_payment_failed(session, org=org, invoice_id="in_2")
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_no_workspace_creates_no_notif(self) -> None:
        """Defensive guard: an org with no workspace produces no notification."""
        from app.modules.subscription.service import _notify_billing_payment_failed

        org = SimpleNamespace(id=uuid.uuid7(), owner_user_id=uuid.uuid7())
        session = AsyncMock()

        with (
            patch("app.modules.organization.service.OrganizationService") as MockOrgSvc,
            patch("app.modules.notification.service.NotificationService") as MockNotifSvc,
        ):
            org_inst = AsyncMock()
            org_inst.list_workspaces_for_org = AsyncMock(return_value=[])
            MockOrgSvc.return_value = org_inst

            ids = await _notify_billing_payment_failed(session, org=org, invoice_id="in_3")
            MockNotifSvc.assert_not_called()

        assert ids == []

    @pytest.mark.asyncio
    async def test_picks_default_workspace_when_multiple(self) -> None:
        """The org's default workspace is chosen when it has more than one."""
        from app.modules.subscription.service import _notify_billing_payment_failed

        org_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        default_ws_id = uuid.uuid7()
        other_ws_id = uuid.uuid7()
        org = SimpleNamespace(id=org_id, owner_user_id=owner_id)
        other_ws = SimpleNamespace(id=other_ws_id, is_default=False)
        default_ws = SimpleNamespace(id=default_ws_id, is_default=True)
        session = AsyncMock()

        with (
            patch("app.modules.organization.service.OrganizationService") as MockOrgSvc,
            patch("app.modules.notification.service.NotificationService") as MockNotifSvc,
        ):
            org_inst = AsyncMock()
            org_inst.list_workspaces_for_org = AsyncMock(return_value=[other_ws, default_ws])
            MockOrgSvc.return_value = org_inst

            notif_inst = AsyncMock()
            notif_inst.create = AsyncMock(return_value=[])
            MockNotifSvc.return_value = notif_inst

            await _notify_billing_payment_failed(session, org=org, invoice_id="in_5")

        call_kwargs = notif_inst.create.await_args.kwargs
        assert call_kwargs["workspace_id"] == default_ws_id

    @pytest.mark.asyncio
    async def test_dedup_key_idempotent_on_invoice_id(self) -> None:
        """A retried webhook for the SAME invoice reuses the same dedup_key —
        NotificationRepository.bulk_insert_dedup then no-ops on the retry
        (ON CONFLICT DO NOTHING), so no duplicate notification is created."""
        from app.modules.subscription.service import _notify_billing_payment_failed

        org_id = uuid.uuid7()
        owner_id = uuid.uuid7()
        ws_id = uuid.uuid7()
        org = SimpleNamespace(id=org_id, owner_user_id=owner_id)
        workspace = SimpleNamespace(id=ws_id, is_default=True)

        dedup_keys: list[str] = []

        for _ in range(2):
            session = AsyncMock()
            with (
                patch("app.modules.organization.service.OrganizationService") as MockOrgSvc,
                patch("app.modules.notification.service.NotificationService") as MockNotifSvc,
            ):
                org_inst = AsyncMock()
                org_inst.list_workspaces_for_org = AsyncMock(return_value=[workspace])
                MockOrgSvc.return_value = org_inst

                notif_inst = AsyncMock()
                notif_inst.create = AsyncMock(return_value=[])
                MockNotifSvc.return_value = notif_inst

                await _notify_billing_payment_failed(
                    session, org=org, invoice_id="in_retry_1"
                )
                dedup_keys.append(notif_inst.create.await_args.kwargs["dedup_key"])

        assert dedup_keys[0] == dedup_keys[1]


# ---------------------------------------------------------------------------
# STORY-046: GET /notifications (paginated feed)
# ---------------------------------------------------------------------------


def _page_out(items=None, next_cursor=None):
    from app.modules.notification.schemas import NotificationPageOut

    return NotificationPageOut(items=items or [], next_cursor=next_cursor)


@pytest.mark.asyncio
async def test_feed_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_feed_default_params_200() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out(items=[_notif_out()])
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications")

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    assert body["next_cursor"] is None


@pytest.mark.asyncio
async def test_feed_returns_next_cursor_when_full_page() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out(items=[_notif_out()], next_cursor="abc123")
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications?limit=1")

    assert response.status_code == 200
    assert response.json()["next_cursor"] == "abc123"


@pytest.mark.asyncio
async def test_feed_filter_assignments_forwarded_to_service() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications?filter=assignments")

    assert response.status_code == 200
    inst.feed.assert_awaited_once()
    call_kwargs = inst.feed.await_args.kwargs
    assert call_kwargs["filter_value"] == "assignments"


@pytest.mark.asyncio
async def test_feed_filter_mentions_forwarded_to_service() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications?filter=mentions")

    assert response.status_code == 200
    call_kwargs = inst.feed.await_args.kwargs
    assert call_kwargs["filter_value"] == "mentions"


@pytest.mark.asyncio
async def test_feed_filter_system_forwarded_to_service() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications?filter=system")

    assert response.status_code == 200
    call_kwargs = inst.feed.await_args.kwargs
    assert call_kwargs["filter_value"] == "system"


@pytest.mark.asyncio
async def test_feed_invalid_filter_422() -> None:
    """An invalid filter value should be rejected at the schema level (422)."""
    app = _notif_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications?filter=bogus")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_feed_cursor_forwarded_to_service() -> None:
    app = _notif_app()
    test_cursor = "dGVzdC1jdXJzb3I="
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                f"/api/internal/notifications?cursor={test_cursor}"
            )

    assert response.status_code == 200
    call_kwargs = inst.feed.await_args.kwargs
    assert call_kwargs["cursor"] == test_cursor


@pytest.mark.asyncio
async def test_feed_limit_out_of_range_422() -> None:
    """limit > 50 or < 1 must be rejected."""
    app = _notif_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications?limit=0")
    assert response.status_code == 422

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/notifications?limit=51")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_feed_rls_uses_authenticated_user_id() -> None:
    my_user_id = uuid.uuid7()
    app = _notif_app(user_id=my_user_id)
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out()
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications")

    assert response.status_code == 200
    call_args = inst.feed.await_args
    assert call_args.args[0] == my_user_id


@pytest.mark.asyncio
async def test_feed_empty_state() -> None:
    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.feed.return_value = _page_out(items=[], next_cursor=None)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/notifications")

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["next_cursor"] is None


# ---------------------------------------------------------------------------
# STORY-046: POST /notifications/read-all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_all_no_auth_401() -> None:
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/internal/notifications/read-all")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_read_all_marks_unread_and_returns_count() -> None:
    from app.modules.notification.schemas import MarkAllReadOut

    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_all_read.return_value = MarkAllReadOut(updated=4)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/internal/notifications/read-all")

    assert response.status_code == 200
    assert response.json()["updated"] == 4
    inst.mark_all_read.assert_awaited_once_with(_USER_ID)


@pytest.mark.asyncio
async def test_read_all_zero_when_nothing_unread() -> None:
    from app.modules.notification.schemas import MarkAllReadOut

    app = _notif_app()
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_all_read.return_value = MarkAllReadOut(updated=0)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/internal/notifications/read-all")

    assert response.status_code == 200
    assert response.json()["updated"] == 0


@pytest.mark.asyncio
async def test_read_all_calls_session_commit() -> None:
    """After mark_all_read, the endpoint must commit the session."""
    from app.modules.notification.schemas import MarkAllReadOut

    committed = []
    session_mock = AsyncMock()
    session_mock.commit = AsyncMock(side_effect=lambda: committed.append(True))

    async def _mock_db():
        yield session_mock

    app = create_app()
    user = _make_user()
    claims = _make_claims()
    app.dependency_overrides[get_db] = _mock_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims

    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_all_read.return_value = MarkAllReadOut(updated=2)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/internal/notifications/read-all")

    assert response.status_code == 200
    assert len(committed) == 1


@pytest.mark.asyncio
async def test_read_all_rls_uses_authenticated_user_id() -> None:
    from app.modules.notification.schemas import MarkAllReadOut

    my_user_id = uuid.uuid7()
    app = _notif_app(user_id=my_user_id)
    with patch("app.modules.notification.api.internal.NotificationService") as MockSvc:
        inst = AsyncMock()
        inst.mark_all_read.return_value = MarkAllReadOut(updated=1)
        MockSvc.return_value = inst

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/internal/notifications/read-all")

    assert response.status_code == 200
    inst.mark_all_read.assert_awaited_once_with(my_user_id)
