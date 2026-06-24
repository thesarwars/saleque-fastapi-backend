"""Unit tests — trash lifecycle methods on lead/account/deal/task/activity services.

EPIC-16 / STORY-061 / T6

All repos and sessions are mocked (no DB required). Tests verify:
  1. list_trash — only soft-deleted rows returned (by checking repo call args)
  2. restore — deleted_at cleared + cascade children restored + audit row written
  3. hard_delete — rows gone + cascade + audit

Note on patching: each service method uses deferred (local) imports for
cross-service and AuditLogService references to avoid circular imports.
We patch the source module name so the import inside the function picks up
the mock.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers / factories
# ---------------------------------------------------------------------------


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_lead(**over) -> SimpleNamespace:
    now = _utcnow()
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        full_name="Alice Smith",
        company_name=None,
        title=None,
        email=None,
        phone=None,
        linkedin_url=None,
        status="Natural",
        source=None,
        deal_potential_cents=None,
        currency="USD",
        notes=None,
        next_action=None,
        image_url=None,
        last_activity_at=None,
        account_id=None,
        created_at=now,
        updated_at=now,
        deleted_at=now,  # soft-deleted
    )
    base.update(over)
    return SimpleNamespace(**base)


def _make_account(**over) -> SimpleNamespace:
    now = _utcnow()
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        name="Acme Corp",
        region=None,
        industry=None,
        segment=None,
        status="Seed",
        size_employees=None,
        revenue_cents=None,
        email=None,
        phone=None,
        website=None,
        address=None,
        image_url=None,
        last_activity_at=None,
        created_at=now,
        updated_at=now,
        deleted_at=now,  # soft-deleted
    )
    base.update(over)
    return SimpleNamespace(**base)


def _make_deal(**over) -> SimpleNamespace:
    now = _utcnow()
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        account_id=None,
        linked_lead_id=None,
        name="Big Deal",
        amount_cents=0,
        currency="USD",
        pipeline_id=uuid.uuid7(),
        stage_id=uuid.uuid7(),
        priority="Medium",
        source=None,
        contact_name=None,
        contact_email=None,
        close_date=None,
        closed_at=None,
        close_reason=None,
        win_probability=None,
        last_activity_at=None,
        created_at=now,
        updated_at=now,
        deleted_at=now,  # soft-deleted
    )
    base.update(over)
    return SimpleNamespace(**base)


def _make_task(**over) -> SimpleNamespace:
    now = _utcnow()
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        owner_user_id=uuid.uuid7(),
        assignee_user_id=None,
        parent_kind="deal",
        parent_id=uuid.uuid7(),
        name="Follow-up call",
        description=None,
        priority="Medium",
        pipeline_id=uuid.uuid7(),
        stage_id=uuid.uuid7(),
        due_at=None,
        estimate_seconds=None,
        spent_seconds=0,
        completed_at=None,
        recurring_rule=None,
        created_at=now,
        updated_at=now,
        deleted_at=now,  # soft-deleted
    )
    base.update(over)
    return SimpleNamespace(**base)


def _make_activity(**over) -> SimpleNamespace:
    now = _utcnow()
    base = dict(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        actor_user_id=uuid.uuid7(),
        parent_kind="lead",
        parent_id=uuid.uuid7(),
        kind="note",
        direction=None,
        subject=None,
        body="Test note",
        payload=None,
        occurred_at=now,
        created_at=now,
        updated_at=now,
        deleted_at=now,  # soft-deleted
    )
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.delete = AsyncMock()
    return session


def _mock_audit_svc():
    """Return a mock AuditLogService instance whose record() is an AsyncMock."""
    m = AsyncMock()
    m.record = AsyncMock()
    return m


def _mock_activity_svc():
    """Return a mock ActivityService instance with trash methods as AsyncMocks."""
    m = AsyncMock()
    m.restore_cascade_for_parent = AsyncMock()
    m.hard_delete_cascade_for_parent = AsyncMock()
    return m


def _mock_task_svc():
    """Return a mock TaskService instance with cascade trash methods as AsyncMocks."""
    m = AsyncMock()
    m.restore_cascade_for_parent = AsyncMock()
    m.hard_delete_cascade_for_parent = AsyncMock()
    return m


# ---------------------------------------------------------------------------
# ActivityService trash tests
# ---------------------------------------------------------------------------


class TestActivityTrash:
    """ActivityService trash lifecycle — leaf node, no children."""

    def _make_svc(self, session):
        from app.modules.activity.service import ActivityService
        svc = ActivityService(session)
        svc._repo = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_list_trash_calls_repo(self, mock_session):
        svc = self._make_svc(mock_session)
        ws = uuid.uuid7()
        activity = _make_activity(workspace_id=ws)
        svc._repo.list_soft_deleted = AsyncMock(return_value=([activity], 1))

        rows, total = await svc.list_trash(ws, limit=10, offset=0)

        svc._repo.list_soft_deleted.assert_called_once_with(
            workspace_id=ws, limit=10, offset=0
        )
        assert rows == [activity]
        assert total == 1

    @pytest.mark.asyncio
    async def test_restore_clears_deleted_at_and_audits(self, mock_session):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        actor = uuid.uuid7()
        activity = _make_activity(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=activity)
        restored = _make_activity(id=activity.id, workspace_id=ws, deleted_at=None)
        svc._repo.restore_row = AsyncMock(return_value=restored)

        audit_instance = _mock_audit_svc()

        with patch(
            "app.modules.audit_log.service.AuditLogService",
            return_value=audit_instance,
        ):
            result = await svc.restore(
                activity.id,
                workspace_id=ws,
                organization_id=org,
                actor_user_id=actor,
            )

        svc._repo.get_soft_deleted.assert_called_once_with(activity.id, workspace_id=ws)
        svc._repo.restore_row.assert_called_once_with(activity)
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "activity.restored"
        assert kwargs["resource_type"] == "activity"
        assert kwargs["resource_id"] == str(activity.id)
        assert result is restored

    @pytest.mark.asyncio
    async def test_restore_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        ws = uuid.uuid7()
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.restore(
                uuid.uuid7(),
                workspace_id=ws,
                organization_id=uuid.uuid7(),
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_hard_delete_deletes_row_and_audits(self, mock_session):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        actor = uuid.uuid7()
        activity = _make_activity(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=activity)
        svc._repo.hard_delete_row = AsyncMock()

        audit_instance = _mock_audit_svc()

        with patch(
            "app.modules.audit_log.service.AuditLogService",
            return_value=audit_instance,
        ):
            await svc.hard_delete(
                activity.id,
                workspace_id=ws,
                organization_id=org,
                actor_user_id=actor,
            )

        svc._repo.hard_delete_row.assert_called_once_with(activity)
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "activity.purged"
        assert kwargs["resource_type"] == "activity"

    @pytest.mark.asyncio
    async def test_hard_delete_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        ws = uuid.uuid7()
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.hard_delete(
                uuid.uuid7(),
                workspace_id=ws,
                organization_id=uuid.uuid7(),
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_restore_cascade_for_parent_restores_all_activities(self, mock_session):
        ws = uuid.uuid7()
        parent_id = uuid.uuid7()
        act1 = _make_activity(workspace_id=ws, parent_kind="lead", parent_id=parent_id)
        act2 = _make_activity(workspace_id=ws, parent_kind="lead", parent_id=parent_id)

        svc = self._make_svc(mock_session)
        svc._repo.list_soft_deleted_for_parent = AsyncMock(return_value=[act1, act2])
        svc._repo.restore_row = AsyncMock(side_effect=lambda a: a)

        await svc.restore_cascade_for_parent(
            workspace_id=ws, parent_kind="lead", parent_id=parent_id
        )

        svc._repo.list_soft_deleted_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="lead", parent_id=parent_id
        )
        assert svc._repo.restore_row.call_count == 2

    @pytest.mark.asyncio
    async def test_hard_delete_cascade_for_parent_deletes_all_activities(self, mock_session):
        ws = uuid.uuid7()
        parent_id = uuid.uuid7()
        act1 = _make_activity(workspace_id=ws, parent_kind="deal", parent_id=parent_id)

        svc = self._make_svc(mock_session)
        svc._repo.list_soft_deleted_for_parent = AsyncMock(return_value=[act1])
        svc._repo.hard_delete_row = AsyncMock()

        await svc.hard_delete_cascade_for_parent(
            workspace_id=ws, parent_kind="deal", parent_id=parent_id
        )

        svc._repo.hard_delete_row.assert_called_once_with(act1)


# ---------------------------------------------------------------------------
# LeadService trash tests
# ---------------------------------------------------------------------------


class TestLeadTrash:
    """LeadService trash lifecycle — cascades to activities."""

    def _make_svc(self, session):
        from app.modules.lead.service import LeadService
        svc = LeadService(session)
        svc._repo = AsyncMock()
        svc._tag_repo = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_list_trash_returns_soft_deleted_leads(self, mock_session):
        svc = self._make_svc(mock_session)
        ws = uuid.uuid7()
        lead = _make_lead(workspace_id=ws)
        svc._repo.list_soft_deleted = AsyncMock(return_value=([lead], 1))

        rows, total = await svc.list_trash(ws, limit=5, offset=0)

        svc._repo.list_soft_deleted.assert_called_once_with(
            workspace_id=ws, limit=5, offset=0
        )
        assert rows == [lead]
        assert total == 1

    @pytest.mark.asyncio
    async def test_restore_restores_lead_parent_only(self, mock_session):
        """restore() restores ONLY the lead row; does NOT cascade-restore child activities."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        actor = uuid.uuid7()
        lead = _make_lead(workspace_id=ws, organization_id=org)
        restored_lead = _make_lead(id=lead.id, workspace_id=ws, deleted_at=None)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=lead)
        svc._repo.restore_row = AsyncMock(return_value=restored_lead)

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            result = await svc.restore(
                lead.id,
                workspace_id=ws,
                organization_id=org,
                actor_user_id=actor,
            )

        svc._repo.restore_row.assert_called_once_with(lead)
        # Child activities must NOT be cascade-restored (independently-deleted children
        # must stay in trash — they were deleted by user action before parent delete).
        activity_instance.restore_cascade_for_parent.assert_not_called()
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "lead.restored"
        assert kwargs["resource_type"] == "lead"
        assert result is restored_lead

    @pytest.mark.asyncio
    async def test_restore_does_not_resurrect_independently_deleted_child(self, mock_session):
        """A child (activity) deleted independently before the parent lead is NOT restored.

        The repo is never asked to restore activities when the parent is restored.
        """
        ws = uuid.uuid7()
        org = uuid.uuid7()
        lead = _make_lead(workspace_id=ws, organization_id=org)
        restored_lead = _make_lead(id=lead.id, workspace_id=ws, deleted_at=None)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=lead)
        svc._repo.restore_row = AsyncMock(return_value=restored_lead)

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.restore(
                lead.id,
                workspace_id=ws,
                organization_id=org,
            )

        # Confirm the activity service was never asked to restore children.
        activity_instance.restore_cascade_for_parent.assert_not_called()

    @pytest.mark.asyncio
    async def test_restore_raises_404_when_lead_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.restore(
                uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                organization_id=uuid.uuid7(),
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_hard_delete_cascades_activities_then_deletes_lead(self, mock_session):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        lead = _make_lead(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=lead)
        svc._repo.hard_delete_row = AsyncMock()

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(
                lead.id,
                workspace_id=ws,
                organization_id=org,
            )

        activity_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="lead", parent_id=lead.id
        )
        svc._repo.hard_delete_row.assert_called_once_with(lead)
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "lead.purged"

    @pytest.mark.asyncio
    async def test_hard_delete_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError):
            await svc.hard_delete(
                uuid.uuid7(),
                workspace_id=uuid.uuid7(),
                organization_id=uuid.uuid7(),
            )


# ---------------------------------------------------------------------------
# AccountService trash tests
# ---------------------------------------------------------------------------


class TestAccountTrash:
    """AccountService trash lifecycle — cascades to activities."""

    def _make_svc(self, session):
        from app.modules.account.service import AccountService
        svc = AccountService(session)
        svc._repo = AsyncMock()
        svc._tag_repo = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_list_trash_returns_soft_deleted_accounts(self, mock_session):
        svc = self._make_svc(mock_session)
        ws = uuid.uuid7()
        account = _make_account(workspace_id=ws)
        svc._repo.list_soft_deleted = AsyncMock(return_value=([account], 1))

        rows, total = await svc.list_trash(ws, limit=10, offset=0)

        svc._repo.list_soft_deleted.assert_called_once_with(
            workspace_id=ws, limit=10, offset=0
        )
        assert rows == [account]
        assert total == 1

    @pytest.mark.asyncio
    async def test_restore_restores_account_parent_only(self, mock_session):
        """restore() restores ONLY the account row; does NOT cascade-restore children."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        account = _make_account(workspace_id=ws, organization_id=org)
        restored_account = _make_account(id=account.id, workspace_id=ws, deleted_at=None)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=account)
        svc._repo.restore_row = AsyncMock(return_value=restored_account)

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            result = await svc.restore(
                account.id,
                workspace_id=ws,
                organization_id=org,
            )

        svc._repo.restore_row.assert_called_once_with(account)
        # Child activities must NOT be cascade-restored.
        activity_instance.restore_cascade_for_parent.assert_not_called()
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "account.restored"
        assert result is restored_account

    @pytest.mark.asyncio
    async def test_restore_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.restore(
                uuid.uuid7(), workspace_id=uuid.uuid7(), organization_id=uuid.uuid7()
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_hard_delete_cascades_tasks_and_activities_then_deletes_account(
        self, mock_session
    ):
        """hard_delete() purges tasks(parent_kind='account') + direct activities + account row.

        FK-safe order: tasks (and their child activities) first, then direct account
        activities, then the account row.
        """
        ws = uuid.uuid7()
        org = uuid.uuid7()
        account = _make_account(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=account)
        svc._repo.hard_delete_row = AsyncMock()

        activity_instance = _mock_activity_svc()
        task_instance = _mock_task_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.task.service.TaskService",
                return_value=task_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(account.id, workspace_id=ws, organization_id=org)

        # Tasks with parent_kind="account" must be cascade-purged first
        task_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="account", parent_id=account.id
        )
        # Direct activities on the account must also be purged
        activity_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="account", parent_id=account.id
        )
        svc._repo.hard_delete_row.assert_called_once_with(account)
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "account.purged"

    @pytest.mark.asyncio
    async def test_hard_delete_account_cascade_order_tasks_before_activities_before_row(
        self, mock_session
    ):
        """Verify deletion order: tasks(+their activities) → direct activities → account row."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        account = _make_account(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=account)

        call_order: list[str] = []

        task_instance = AsyncMock()
        task_instance.hard_delete_cascade_for_parent = AsyncMock(
            side_effect=lambda **_: call_order.append("tasks") or None
        )
        activity_instance = AsyncMock()
        activity_instance.hard_delete_cascade_for_parent = AsyncMock(
            side_effect=lambda **_: call_order.append("activities") or None
        )

        async def _hard_delete_row(_row):
            call_order.append("account")

        svc._repo.hard_delete_row = AsyncMock(side_effect=_hard_delete_row)
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.task.service.TaskService",
                return_value=task_instance,
            ),
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(account.id, workspace_id=ws, organization_id=org)

        assert call_order == ["tasks", "activities", "account"]


# ---------------------------------------------------------------------------
# TaskService trash tests
# ---------------------------------------------------------------------------


class TestTaskTrash:
    """TaskService trash lifecycle — cascades to activities."""

    def _make_svc(self, session):
        from app.modules.task.service import TaskService
        svc = TaskService(session)
        svc._repo = AsyncMock()
        svc._te_repo = AsyncMock()
        svc._tag_repo = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_list_trash_returns_soft_deleted_tasks(self, mock_session):
        svc = self._make_svc(mock_session)
        ws = uuid.uuid7()
        task = _make_task(workspace_id=ws)
        svc._repo.list_soft_deleted = AsyncMock(return_value=([task], 1))

        rows, total = await svc.list_trash(ws, limit=20, offset=0)

        svc._repo.list_soft_deleted.assert_called_once_with(
            workspace_id=ws, limit=20, offset=0
        )
        assert rows == [task]
        assert total == 1

    @pytest.mark.asyncio
    async def test_restore_restores_task_parent_only(self, mock_session):
        """restore() restores ONLY the task row; does NOT cascade-restore child activities."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        task = _make_task(workspace_id=ws, organization_id=org)
        restored_task = _make_task(id=task.id, workspace_id=ws, deleted_at=None)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=task)
        svc._repo.restore_row = AsyncMock(return_value=restored_task)

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            result = await svc.restore(
                task.id,
                workspace_id=ws,
                organization_id=org,
            )

        svc._repo.restore_row.assert_called_once_with(task)
        # Child activities must NOT be cascade-restored.
        activity_instance.restore_cascade_for_parent.assert_not_called()
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "task.restored"
        assert result is restored_task

    @pytest.mark.asyncio
    async def test_restore_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.restore(
                uuid.uuid7(), workspace_id=uuid.uuid7(), organization_id=uuid.uuid7()
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_hard_delete_cascades_activities_then_deletes_task(self, mock_session):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        task = _make_task(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=task)
        svc._repo.hard_delete_row = AsyncMock()

        activity_instance = _mock_activity_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(task.id, workspace_id=ws, organization_id=org)

        activity_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="task", parent_id=task.id
        )
        svc._repo.hard_delete_row.assert_called_once_with(task)
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "task.purged"

    @pytest.mark.asyncio
    async def test_restore_cascade_for_parent_restores_tasks_and_their_activities(
        self, mock_session
    ):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        deal_id = uuid.uuid7()
        task1 = _make_task(workspace_id=ws, parent_kind="deal", parent_id=deal_id)
        task2 = _make_task(workspace_id=ws, parent_kind="deal", parent_id=deal_id)

        svc = self._make_svc(mock_session)
        svc._repo.list_soft_deleted_for_parent = AsyncMock(return_value=[task1, task2])
        svc._repo.restore_row = AsyncMock(side_effect=lambda t: t)

        activity_instance = _mock_activity_svc()

        with patch(
            "app.modules.activity.service.ActivityService",
            return_value=activity_instance,
        ):
            await svc.restore_cascade_for_parent(
                workspace_id=ws,
                parent_kind="deal",
                parent_id=deal_id,
                organization_id=org,
            )

        assert svc._repo.restore_row.call_count == 2
        # restore_cascade_for_parent called once per task
        assert activity_instance.restore_cascade_for_parent.call_count == 2

    @pytest.mark.asyncio
    async def test_hard_delete_cascade_for_parent_deletes_tasks_and_their_activities(
        self, mock_session
    ):
        ws = uuid.uuid7()
        deal_id = uuid.uuid7()
        task1 = _make_task(workspace_id=ws, parent_kind="deal", parent_id=deal_id)

        svc = self._make_svc(mock_session)
        svc._repo.list_soft_deleted_for_parent = AsyncMock(return_value=[task1])
        svc._repo.hard_delete_row = AsyncMock()

        activity_instance = _mock_activity_svc()

        with patch(
            "app.modules.activity.service.ActivityService",
            return_value=activity_instance,
        ):
            await svc.hard_delete_cascade_for_parent(
                workspace_id=ws,
                parent_kind="deal",
                parent_id=deal_id,
            )

        activity_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="task", parent_id=task1.id
        )
        svc._repo.hard_delete_row.assert_called_once_with(task1)


# ---------------------------------------------------------------------------
# DealService trash tests
# ---------------------------------------------------------------------------


class TestDealTrash:
    """DealService trash lifecycle — cascades to activities AND tasks."""

    def _make_svc(self, session):
        from app.modules.deal.service import DealService
        svc = DealService(session)
        svc._repo = AsyncMock()
        svc._tag_repo = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_list_trash_returns_soft_deleted_deals(self, mock_session):
        svc = self._make_svc(mock_session)
        ws = uuid.uuid7()
        deal = _make_deal(workspace_id=ws)
        svc._repo.list_soft_deleted = AsyncMock(return_value=([deal], 1))

        rows, total = await svc.list_trash(ws, limit=10, offset=0)

        svc._repo.list_soft_deleted.assert_called_once_with(
            workspace_id=ws, limit=10, offset=0
        )
        assert rows == [deal]
        assert total == 1

    @pytest.mark.asyncio
    async def test_restore_restores_deal_parent_only(self, mock_session):
        """restore() restores ONLY the deal row; no cascade to activities or tasks."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        deal = _make_deal(workspace_id=ws, organization_id=org)
        restored_deal = _make_deal(id=deal.id, workspace_id=ws, deleted_at=None)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=deal)
        svc._repo.restore_row = AsyncMock(return_value=restored_deal)

        activity_instance = _mock_activity_svc()
        task_instance = _mock_task_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.task.service.TaskService",
                return_value=task_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            result = await svc.restore(
                deal.id,
                workspace_id=ws,
                organization_id=org,
            )

        svc._repo.restore_row.assert_called_once_with(deal)
        # Child activities and tasks must NOT be cascade-restored.
        activity_instance.restore_cascade_for_parent.assert_not_called()
        task_instance.restore_cascade_for_parent.assert_not_called()
        audit_instance.record.assert_called_once()
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "deal.restored"
        assert result is restored_deal

    @pytest.mark.asyncio
    async def test_restore_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError) as exc_info:
            await svc.restore(
                uuid.uuid7(), workspace_id=uuid.uuid7(), organization_id=uuid.uuid7()
            )
        assert exc_info.value.code == "E_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_hard_delete_cascades_activities_tasks_then_deletes_deal(self, mock_session):
        ws = uuid.uuid7()
        org = uuid.uuid7()
        deal = _make_deal(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=deal)
        svc._repo.hard_delete_row = AsyncMock()

        activity_instance = _mock_activity_svc()
        task_instance = _mock_task_svc()
        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.task.service.TaskService",
                return_value=task_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(deal.id, workspace_id=ws, organization_id=org)

        activity_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="deal", parent_id=deal.id
        )
        task_instance.hard_delete_cascade_for_parent.assert_called_once_with(
            workspace_id=ws, parent_kind="deal", parent_id=deal.id
        )
        svc._repo.hard_delete_row.assert_called_once_with(deal)
        kwargs = audit_instance.record.call_args.kwargs
        assert kwargs["action"] == "deal.purged"

    @pytest.mark.asyncio
    async def test_hard_delete_raises_404_when_not_found(self, mock_session):
        from app.core.exceptions import AppError
        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=None)

        with pytest.raises(AppError):
            await svc.hard_delete(
                uuid.uuid7(), workspace_id=uuid.uuid7(), organization_id=uuid.uuid7()
            )

    @pytest.mark.asyncio
    async def test_hard_delete_activity_cascade_before_task_cascade_before_deal_row(
        self, mock_session
    ):
        """Verify the cascade order: deal activities, then tasks, then deal row."""
        ws = uuid.uuid7()
        org = uuid.uuid7()
        deal = _make_deal(workspace_id=ws, organization_id=org)

        svc = self._make_svc(mock_session)
        svc._repo.get_soft_deleted = AsyncMock(return_value=deal)

        call_order: list[str] = []

        activity_instance = AsyncMock()
        activity_instance.hard_delete_cascade_for_parent = AsyncMock(
            side_effect=lambda **_: call_order.append("activities") or None
        )
        task_instance = AsyncMock()
        task_instance.hard_delete_cascade_for_parent = AsyncMock(
            side_effect=lambda **_: call_order.append("tasks") or None
        )

        async def _hard_delete_deal(_deal):
            call_order.append("deal")

        svc._repo.hard_delete_row = AsyncMock(side_effect=_hard_delete_deal)

        audit_instance = _mock_audit_svc()

        with (
            patch(
                "app.modules.activity.service.ActivityService",
                return_value=activity_instance,
            ),
            patch(
                "app.modules.task.service.TaskService",
                return_value=task_instance,
            ),
            patch(
                "app.modules.audit_log.service.AuditLogService",
                return_value=audit_instance,
            ),
        ):
            await svc.hard_delete(deal.id, workspace_id=ws, organization_id=org)

        assert call_order == ["activities", "tasks", "deal"]
