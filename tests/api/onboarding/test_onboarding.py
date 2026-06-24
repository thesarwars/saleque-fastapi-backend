"""Unit tests for onboarding routes (EPIC-16 STORY-059).

Routes under test:
  POST /api/internal/onboarding/complete
  GET  /api/internal/onboarding/state

All tests are unit tests that mock the DB session and dependencies.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_access_claims, get_current_user, get_db
from app.core.security import AccessClaims
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from app.modules.organization.models import Workspace

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_user(onboarding_status: str = "pending") -> User:
    u = MagicMock(spec=User)
    u.id = _USER_ID
    u.status = "active"
    u.onboarding_status = onboarding_status
    u.onboarding_skipped_steps = None
    return u


def _make_claims() -> AccessClaims:
    return AccessClaims(
        sub=str(_USER_ID),
        org_id=str(_ORG_ID),
        workspace_id=str(_WS_ID),
        roles=["owner"],
        jti=str(uuid.uuid7()),
    )


def _make_workspace(sells_description: str | None = None) -> Workspace:
    ws = MagicMock(spec=Workspace)
    ws.id = _WS_ID
    ws.organization_id = _ORG_ID
    ws.sells_description = sells_description
    return ws


def _make_auth_service() -> AuthService:
    """Return a mock AuthService whose complete_onboarding mutates user.onboarding_status."""
    svc = MagicMock(spec=AuthService)

    async def _complete_onboarding(user, *, status, skipped_steps, organization_id, ip_address=None):
        user.onboarding_status = status
        user.onboarding_skipped_steps = skipped_steps

    svc.complete_onboarding = AsyncMock(side_effect=_complete_onboarding)
    return svc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def onboarding_app():
    """App fixture with auth mocked; session is a real AsyncMock but get_workspace
    is patched via dependency override on get_db."""
    app = create_app()
    user = _make_user()
    claims = _make_claims()
    auth_service = _make_auth_service()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_claims] = lambda: claims
    app.dependency_overrides[get_auth_service] = lambda: auth_service
    yield app, user, claims, auth_service
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Tests — GET /api/internal/onboarding/state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_state_no_auth_returns_401() -> None:
    app = create_app()

    async def _mock_db():
        session = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/internal/onboarding/state")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_onboarding_state_returns_pending_when_fresh(onboarding_app) -> None:
    app, user, _claims, _auth = onboarding_app
    user.onboarding_status = "pending"
    user.onboarding_skipped_steps = None

    workspace = _make_workspace(sells_description=None)

    async def _mock_db():
        session = AsyncMock()
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db

    import app.modules.onboarding.api.internal as onboarding_api

    original_repo_class = onboarding_api.OrganizationRepository

    class _MockRepo:
        def __init__(self, session):
            pass

        async def get_workspace(self, workspace_id):
            return workspace

    onboarding_api.OrganizationRepository = _MockRepo
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/onboarding/state")
    finally:
        onboarding_api.OrganizationRepository = original_repo_class

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    assert data["skipped_steps"] == []
    assert data["sells_description"] is None


@pytest.mark.asyncio
async def test_onboarding_state_returns_sells_description(onboarding_app) -> None:
    app, user, _claims, _auth = onboarding_app
    user.onboarding_status = "completed"
    user.onboarding_skipped_steps = None

    workspace = _make_workspace(sells_description="B2B SaaS CRM tools")

    async def _mock_db():
        session = AsyncMock()
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db

    import app.modules.onboarding.api.internal as onboarding_api

    original_repo_class = onboarding_api.OrganizationRepository

    class _MockRepo:
        def __init__(self, session):
            pass

        async def get_workspace(self, workspace_id):
            return workspace

    onboarding_api.OrganizationRepository = _MockRepo
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/internal/onboarding/state")
    finally:
        onboarding_api.OrganizationRepository = original_repo_class

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert data["sells_description"] == "B2B SaaS CRM tools"


# ---------------------------------------------------------------------------
# Tests — POST /api/internal/onboarding/complete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_complete_no_auth_returns_401() -> None:
    app = create_app()

    async def _mock_db():
        session = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/internal/onboarding/complete", json={})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_onboarding_complete_without_sells_description(onboarding_app) -> None:
    app, user, _claims, auth_service = onboarding_app

    async def _mock_db():
        session = AsyncMock()
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/internal/onboarding/complete", json={})

    assert response.status_code == 200
    data = response.json()
    assert data["onboarding_status"] == "completed"
    assert data["skipped_steps"] == []
    assert data["sells_description"] is None
    # Verify the shared method was called with org attribution
    auth_service.complete_onboarding.assert_called_once()
    call_kwargs = auth_service.complete_onboarding.call_args
    assert call_kwargs.kwargs["organization_id"] == _ORG_ID
    assert call_kwargs.kwargs["status"] == "completed"
    # Verify the user model was mutated by the mock side_effect
    assert user.onboarding_status == "completed"


@pytest.mark.asyncio
async def test_onboarding_complete_persists_sells_description(onboarding_app) -> None:
    app, user, _claims, auth_service = onboarding_app

    workspace = _make_workspace(sells_description=None)

    async def _mock_db():
        session = AsyncMock()
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db

    import app.modules.onboarding.api.internal as onboarding_api

    original_repo_class = onboarding_api.OrganizationRepository

    class _MockRepo:
        def __init__(self, session):
            pass

        async def get_workspace(self, workspace_id):
            assert workspace_id == _WS_ID
            return workspace

    onboarding_api.OrganizationRepository = _MockRepo
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/onboarding/complete",
                json={"sells_description": "Enterprise HR software"},
            )
    finally:
        onboarding_api.OrganizationRepository = original_repo_class

    assert response.status_code == 200
    data = response.json()
    assert data["onboarding_status"] == "completed"
    assert data["sells_description"] == "Enterprise HR software"
    # Verify the workspace model was mutated
    assert workspace.sells_description == "Enterprise HR software"
    assert user.onboarding_status == "completed"
    # Verify org attribution was passed to complete_onboarding
    call_kwargs = auth_service.complete_onboarding.call_args
    assert call_kwargs.kwargs["organization_id"] == _ORG_ID


@pytest.mark.asyncio
async def test_onboarding_complete_workspace_not_found_raises_404(onboarding_app) -> None:
    """When the JWT workspace_id is invalid, a 404 should be returned."""
    app, _user, _claims, _auth = onboarding_app

    async def _mock_db():
        session = AsyncMock()
        session.commit = AsyncMock()
        session.flush = AsyncMock()
        yield session

    app.dependency_overrides[get_db] = _mock_db

    import app.modules.onboarding.api.internal as onboarding_api

    original_repo_class = onboarding_api.OrganizationRepository

    class _MockRepo:
        def __init__(self, session):
            pass

        async def get_workspace(self, workspace_id):
            return None  # workspace not found

    onboarding_api.OrganizationRepository = _MockRepo
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/internal/onboarding/complete",
                json={"sells_description": "Something"},
            )
    finally:
        onboarding_api.OrganizationRepository = original_repo_class

    assert response.status_code == 404
