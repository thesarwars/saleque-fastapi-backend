from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from app.modules.auth.models import User
from app.modules.organization.context import resolve_active_context
from app.modules.organization.models import Membership, Organization, Workspace, WorkspaceMember
from app.modules.role.models import Role


def _user(*, last_active_workspace_id: uuid.UUID | None = None) -> User:
    return User(
        id=uuid.uuid7(),
        email="user@example.com",
        first_name="Test",
        last_name="User",
        full_name="Test User",
        status="active",
        last_active_workspace_id=last_active_workspace_id,
    )


def _membership(*, organization_id: uuid.UUID, role_id: uuid.UUID) -> Membership:
    return Membership(
        id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        organization_id=organization_id,
        role_id=role_id,
        status="active",
        joined_at=datetime.now(UTC),
    )


def _organization(org_id: uuid.UUID) -> Organization:
    return Organization(id=org_id, name="Org", slug="org", owner_user_id=uuid.uuid7())


def _workspace(*, workspace_id: uuid.UUID, organization_id: uuid.UUID) -> Workspace:
    return Workspace(
        id=workspace_id, organization_id=organization_id, name="Default", slug="default"
    )


def _role(*, name: str) -> Role:
    return Role(id=uuid.uuid7(), name=name, display_name=name)


@pytest.mark.asyncio
async def test_resolve_active_context_uses_workspace_role_when_present() -> None:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    org_role = _role(name="member")
    workspace_role = _role(name="workspace_admin")
    membership = _membership(organization_id=org_id, role_id=org_role.id)
    user = _user(last_active_workspace_id=ws_id)
    workspace = _workspace(workspace_id=ws_id, organization_id=org_id)
    workspace_member = WorkspaceMember(
        id=uuid.uuid7(),
        membership_id=membership.id,
        workspace_id=ws_id,
        role_id=workspace_role.id,
        created_at=datetime.now(UTC),
    )

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership
    mock_repo.get_membership_by_org.return_value = membership
    mock_repo.get_organization.return_value = _organization(org_id)
    mock_repo.get_role.side_effect = lambda role_id: (
        workspace_role if role_id == workspace_role.id else org_role
    )
    mock_repo.get_workspace.return_value = workspace
    mock_repo.has_workspace_restrictions.return_value = True
    mock_repo.get_workspace_member.return_value = workspace_member

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.roles == ["workspace_admin"]
    assert context.workspace_id == ws_id


@pytest.mark.asyncio
async def test_resolve_active_context_falls_back_to_org_role_without_workspace_role() -> None:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    org_role = _role(name="member")
    membership = _membership(organization_id=org_id, role_id=org_role.id)
    user = _user(last_active_workspace_id=ws_id)
    workspace = _workspace(workspace_id=ws_id, organization_id=org_id)

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership
    mock_repo.get_membership_by_org.return_value = membership
    mock_repo.get_organization.return_value = _organization(org_id)
    mock_repo.get_role.return_value = org_role
    mock_repo.get_workspace.return_value = workspace
    mock_repo.has_workspace_restrictions.return_value = False
    mock_repo.get_workspace_member.return_value = None

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.roles == ["member"]
    assert context.workspace_id == ws_id


@pytest.mark.asyncio
async def test_resolve_active_context_anchors_to_org_owning_last_active_workspace() -> None:
    """User joined org A first, then org B; last_active_workspace_id is in org
    B. The active context must be org B, not org A (the refresh-path bug)."""
    org_a_id = uuid.uuid7()
    org_b_id = uuid.uuid7()
    ws_b_id = uuid.uuid7()
    role = _role(name="member")
    membership_a = _membership(organization_id=org_a_id, role_id=role.id)
    membership_b = _membership(organization_id=org_b_id, role_id=role.id)
    user = _user(last_active_workspace_id=ws_b_id)
    workspace_b = _workspace(workspace_id=ws_b_id, organization_id=org_b_id)

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership_a
    mock_repo.get_membership_by_org.return_value = membership_b
    mock_repo.get_organization.return_value = _organization(org_b_id)
    mock_repo.get_role.return_value = role
    mock_repo.get_workspace.return_value = workspace_b
    mock_repo.has_workspace_restrictions.return_value = False
    mock_repo.get_workspace_member.return_value = None

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.organization_id == org_b_id
    assert context.workspace_id == ws_b_id
    assert context.membership_id == membership_b.id
    mock_repo.get_membership_by_org.assert_awaited_with(user.id, org_b_id)


@pytest.mark.asyncio
async def test_resolve_active_context_falls_back_when_no_last_active_workspace() -> None:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    role = _role(name="member")
    membership = _membership(organization_id=org_id, role_id=role.id)
    user = _user(last_active_workspace_id=None)
    default_workspace = _workspace(workspace_id=ws_id, organization_id=org_id)

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership
    mock_repo.get_organization.return_value = _organization(org_id)
    mock_repo.get_role.return_value = role
    mock_repo.list_workspaces_for_org.return_value = [default_workspace]
    mock_repo.get_workspace_member.return_value = None

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.organization_id == org_id
    assert context.workspace_id == ws_id
    mock_repo.get_workspace.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_active_context_falls_back_when_last_active_workspace_not_a_member() -> None:
    """last_active_workspace_id points at a workspace in an org the user is no
    longer (or never was) a member of — must fall back to the first-joined
    org's default workspace, not grant access to org B."""
    org_a_id = uuid.uuid7()
    org_b_id = uuid.uuid7()
    ws_a_id = uuid.uuid7()
    ws_b_id = uuid.uuid7()
    role = _role(name="member")
    membership_a = _membership(organization_id=org_a_id, role_id=role.id)
    user = _user(last_active_workspace_id=ws_b_id)
    workspace_b = _workspace(workspace_id=ws_b_id, organization_id=org_b_id)
    default_workspace_a = _workspace(workspace_id=ws_a_id, organization_id=org_a_id)

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership_a
    mock_repo.get_membership_by_org.return_value = None
    mock_repo.get_organization.return_value = _organization(org_a_id)
    mock_repo.get_role.return_value = role
    mock_repo.get_workspace.return_value = workspace_b
    mock_repo.list_workspaces_for_org.return_value = [default_workspace_a]
    mock_repo.get_workspace_member.return_value = None

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.organization_id == org_a_id
    assert context.workspace_id == ws_a_id


@pytest.mark.asyncio
async def test_resolve_active_context_falls_back_when_last_active_workspace_deleted() -> None:
    """last_active_workspace_id points at a workspace that no longer exists
    (soft-deleted) — must fall back safely rather than error."""
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    role = _role(name="member")
    membership = _membership(organization_id=org_id, role_id=role.id)
    user = _user(last_active_workspace_id=uuid.uuid7())
    default_workspace = _workspace(workspace_id=ws_id, organization_id=org_id)

    mock_repo = AsyncMock()
    mock_repo.get_first_membership.return_value = membership
    mock_repo.get_organization.return_value = _organization(org_id)
    mock_repo.get_role.return_value = role
    mock_repo.get_workspace.return_value = None
    mock_repo.list_workspaces_for_org.return_value = [default_workspace]
    mock_repo.get_workspace_member.return_value = None

    with patch("app.modules.organization.context.OrganizationRepository", return_value=mock_repo):
        context = await resolve_active_context(AsyncMock(), user)

    assert context.organization_id == org_id
    assert context.workspace_id == ws_id
    mock_repo.get_membership_by_org.assert_not_awaited()
