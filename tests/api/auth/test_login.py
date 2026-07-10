from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import LoginOut, OrganizationOut, UserOut, WorkspaceOut
from app.modules.auth.service import AuthService, LoginInternalResult
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def login_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)

    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    user_id = uuid.uuid7()
    mock_service.login_from_body.return_value = LoginInternalResult(
        response=LoginOut(
            access_token="access-token",
            user=UserOut(
                id=user_id,
                email="user@example.com",
                first_name="Test",
                last_name="User",
                full_name="Test User",
                status="active",
            ),
            organization=OrganizationOut(id=org_id, name="Org", slug="org"),
            workspace=WorkspaceOut(
                id=ws_id,
                name="Default",
                slug="default",
                organization_id=org_id,
            ),
            verification_required=False,
        ),
        session_id=uuid.uuid7(),
        raw_refresh_token="refresh-token",
    )
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_login_sets_refresh_cookie(login_app) -> None:
    app, _mock_service = login_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/login",
            json={"email": "user@example.com", "password": "password123"},
        )

    assert response.status_code == 200
    assert response.json()["access_token"] == "access-token"
    cookie_header = response.headers.get("set-cookie", "")
    assert "__Host-refresh" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "Path=/api/internal/auth" in cookie_header


@pytest.mark.asyncio
async def test_login_bad_credentials(login_app) -> None:
    app, mock_service = login_app
    mock_service.login_from_body.side_effect = AppError(
        "E_BAD_CREDENTIALS",
        "Invalid email or password",
        status_code=401,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/login",
            json={"email": "user@example.com", "password": "wrong"},
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_BAD_CREDENTIALS"


@pytest.mark.asyncio
async def test_login_locked_returns_retry_after(login_app) -> None:
    app, mock_service = login_app
    mock_service.login_from_body.side_effect = AppError(
        "E_LOGIN_LOCKED",
        "Too many failed login attempts. Try again later.",
        status_code=429,
        retry_after=900,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/login",
            json={"email": "user@example.com", "password": "wrong"},
        )

    assert response.status_code == 429
    assert response.headers.get("retry-after") == "900"
