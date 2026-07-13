from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from app.core.dependencies import get_current_user, get_db
from app.main import create_app
from app.modules.auth.models import User
from app.modules.organization.models import Membership, Workspace, WorkspaceMember
from app.modules.role.models import Role
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def switch_workspace_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    user = User(
        id=uuid.uuid7(),
        email="user@example.com",
        first_name="Test",
        last_name="User",
        full_name="Test User",
        password_hash="x",
        status="active",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    yield app, user
    app.dependency_overrides.clear()


def _workspace(*, workspace_id: uuid.UUID, organization_id: uuid.UUID) -> Workspace:
    return Workspace(
        id=workspace_id,
        organization_id=organization_id,
        name="Default",
        slug="default",
        is_default=True,
        timezone="UTC",
        currency="USD",
        locale="en-US",
        date_format="YYYY-MM-DD",
    )


def _membership(
    *, user_id: uuid.UUID, organization_id: uuid.UUID, role_id: uuid.UUID
) -> Membership:
    return Membership(
        id=uuid.uuid7(),
        user_id=user_id,
        organization_id=organization_id,
        role_id=role_id,
        status="active",
        joined_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_switch_workspace_uses_workspace_role_when_present(switch_workspace_app) -> None:
    app, user = switch_workspace_app
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    org_role = Role(id=uuid.uuid7(), name="member", display_name="Member")
    workspace_role = Role(id=uuid.uuid7(), name="workspace_admin", display_name="Workspace Admin")
    membership = _membership(user_id=user.id, organization_id=org_id, role_id=org_role.id)
    workspace = _workspace(workspace_id=ws_id, organization_id=org_id)
    workspace_member = WorkspaceMember(
        id=uuid.uuid7(),
        membership_id=membership.id,
        workspace_id=ws_id,
        role_id=workspace_role.id,
        created_at=datetime.now(UTC),
    )

    mock_repo = AsyncMock()
    mock_repo.get_workspace.return_value = workspace
    mock_repo.get_membership_by_org.return_value = membership
    mock_repo.has_workspace_restrictions.return_value = True
    mock_repo.get_workspace_member.return_value = workspace_member
    mock_repo.get_role.side_effect = lambda role_id: (
        workspace_role if role_id == workspace_role.id else org_role
    )

    captured_claims = {}

    def _fake_create_access_token(claims, **_kwargs):
        captured_claims["roles"] = claims.roles
        return "fake-access-token"

    transport = ASGITransport(app=app)
    with (
        patch("app.modules.organization.repository.OrganizationRepository", return_value=mock_repo),
        patch(
            "app.modules.workspace.api.internal.create_access_token",
            side_effect=_fake_create_access_token,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/internal/workspaces/switch",
                headers={"Authorization": "Bearer fake-token"},
                json={"workspace_id": str(ws_id)},
            )

    assert response.status_code == 200
    assert captured_claims["roles"] == ["workspace_admin"]


@pytest.mark.asyncio
async def test_switch_workspace_falls_back_to_org_role_without_workspace_role(
    switch_workspace_app,
) -> None:
    app, user = switch_workspace_app
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    org_role = Role(id=uuid.uuid7(), name="member", display_name="Member")
    membership = _membership(user_id=user.id, organization_id=org_id, role_id=org_role.id)
    workspace = _workspace(workspace_id=ws_id, organization_id=org_id)

    mock_repo = AsyncMock()
    mock_repo.get_workspace.return_value = workspace
    mock_repo.get_membership_by_org.return_value = membership
    mock_repo.has_workspace_restrictions.return_value = False
    mock_repo.get_workspace_member.return_value = None
    mock_repo.get_role.return_value = org_role

    captured_claims = {}

    def _fake_create_access_token(claims, **_kwargs):
        captured_claims["roles"] = claims.roles
        return "fake-access-token"

    transport = ASGITransport(app=app)
    with (
        patch("app.modules.organization.repository.OrganizationRepository", return_value=mock_repo),
        patch(
            "app.modules.workspace.api.internal.create_access_token",
            side_effect=_fake_create_access_token,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/internal/workspaces/switch",
                headers={"Authorization": "Bearer fake-token"},
                json={"workspace_id": str(ws_id)},
            )

    assert response.status_code == 200
    assert captured_claims["roles"] == ["member"]
