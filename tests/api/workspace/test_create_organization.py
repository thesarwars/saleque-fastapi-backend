"""Tests for POST /api/internal/organizations (manage:org gate).

The endpoint is self-service "add another org" (caller becomes owner of a
brand-new org), but per EPIC-02 it is "org-level admin only; rare" — gated
on the caller's *current* org role via the `manage:org` permission, which
only the `owner` role holds (via the wildcard).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.models import User
from app.modules.organization.models import Organization
from app.modules.organization.service import BootstrapResult
from httpx import ASGITransport, AsyncClient

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


def _make_user() -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    return u


def _make_claims(roles: list[str]) -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=roles,
        jti=str(uuid.uuid7()),
    )


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


def _make_app(roles: list[str]):
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    app.dependency_overrides[get_current_user] = lambda: _make_user()
    app.dependency_overrides[get_access_claims] = lambda: _make_claims(roles)
    return app


@pytest.mark.asyncio
async def test_create_organization_403_for_member_role() -> None:
    """A `member` lacks `manage:org` — creating another org is forbidden."""
    app = _make_app(roles=["member"])
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/organizations",
            json={"name": "Side Project"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_organization_403_for_admin_role() -> None:
    """`admin` manages the current org's workspace/members but not org creation."""
    app = _make_app(roles=["admin"])
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/organizations",
            json={"name": "Side Project"},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_organization_201_for_owner_role() -> None:
    """`owner` holds the wildcard permission and may self-service create another org."""
    app = _make_app(roles=["owner"])
    new_org_id = uuid.uuid7()
    new_org = Organization(
        id=new_org_id, name="Side Project", slug="side-project", owner_user_id=_USER_ID
    )

    mock_repo = AsyncMock()
    mock_repo.get_organization.return_value = new_org
    mock_repo.list_workspaces_for_org.return_value = []

    with (
        patch(
            "app.modules.organization.service.OrganizationService.create_for_user",
            new=AsyncMock(
                return_value=BootstrapResult(
                    organization_id=new_org_id,
                    workspace_id=uuid.uuid7(),
                    membership_id=uuid.uuid7(),
                )
            ),
        ),
        patch("app.modules.organization.repository.OrganizationRepository", return_value=mock_repo),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/internal/organizations",
                json={"name": "Side Project"},
            )

    assert response.status_code == 201
    assert response.json()["id"] == str(new_org_id)
