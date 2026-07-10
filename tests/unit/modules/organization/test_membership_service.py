from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from app.modules.invite.models import Invite
from app.modules.organization.membership_service import MembershipService
from app.modules.role.models import Role


@pytest.fixture
def service() -> MembershipService:
    svc = MembershipService(AsyncMock())
    svc._org_repo = AsyncMock()
    svc._invite_repo = AsyncMock()
    svc._roles = AsyncMock()
    return svc


def _invite(workspace_id: uuid.UUID | None) -> Invite:
    now = datetime.now(UTC)
    return Invite(
        id=uuid.uuid7(),
        organization_id=uuid.uuid7(),
        workspace_id=workspace_id,
        email="invitee@example.com",
        role_id=uuid.uuid7(),
        token_hash="hash",
        invited_by=uuid.uuid7(),
        status="pending",
        expires_at=now,
        created_at=now,
    )


@pytest.mark.asyncio
async def test_list_members_uses_workspace_scoped_query(service: MembershipService) -> None:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    service._org_repo.list_memberships_for_workspace.return_value = []
    service._invite_repo.list_pending_for_org.return_value = []

    await service.list_members(organization_id=org_id, workspace_id=ws_id)

    # Members must be scoped to the active workspace, not the whole org.
    service._org_repo.list_memberships_for_workspace.assert_awaited_once_with(org_id, ws_id)
    service._org_repo.list_memberships_for_org.assert_not_called()


@pytest.mark.asyncio
async def test_list_members_filters_invites_by_workspace(service: MembershipService) -> None:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    other_ws_id = uuid.uuid7()

    this_ws = _invite(ws_id)
    org_wide = _invite(None)
    other_ws = _invite(other_ws_id)

    service._org_repo.list_memberships_for_workspace.return_value = []
    service._invite_repo.list_pending_for_org.return_value = [this_ws, org_wide, other_ws]
    service._roles.get_by_id.return_value = Role(
        id=uuid.uuid7(), name="member", display_name="Member"
    )

    result = await service.list_members(organization_id=org_id, workspace_id=ws_id)

    invite_ids = {inv.invite_id for inv in result.invites}
    # This-workspace and org-wide (null) invites show; another workspace's invite does not.
    assert this_ws.id in invite_ids
    assert org_wide.id in invite_ids
    assert other_ws.id not in invite_ids
