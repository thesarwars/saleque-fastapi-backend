from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service, get_current_session_id, get_current_user
from app.modules.auth.models import User
from app.modules.auth.schemas import RefreshOut, SessionsOut, SignOutOthersOut
from app.modules.auth.service import AuthService, RefreshInternalResult
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def session_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)
    user = User(
        id=uuid.uuid7(),
        email="user@example.com",
        first_name="Test",
        last_name="",
        full_name="Test",
        password_hash="x",
        status="active",
    )
    session_id = uuid.uuid7()
    mock_service.refresh.return_value = RefreshInternalResult(
        response=RefreshOut(access_token="new-access"),
        session_id=session_id,
        raw_refresh_token="new-refresh",
    )
    mock_service.list_sessions.return_value = SessionsOut(sessions=[])
    mock_service.sign_out_others.return_value = SignOutOthersOut(revoked_count=2)
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_session_id] = lambda: session_id
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_refresh_endpoint(session_app) -> None:
    app, _mock_service = session_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/refresh",
            cookies={"__Host-refresh": f"{uuid.uuid7()}.refresh-token"},
        )

    assert response.status_code == 200
    assert response.json()["access_token"] == "new-access"
    assert "__Host-refresh" in response.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_logout_clears_cookie(session_app) -> None:
    app, mock_service = session_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/logout",
            headers={"Authorization": "Bearer fake-token"},
            cookies={"__Host-refresh": f"{uuid.uuid7()}.token"},
        )

    assert response.status_code == 204
    mock_service.logout.assert_awaited_once()
    cookie_header = response.headers.get("set-cookie", "").lower()
    assert "max-age=0" in cookie_header or "__host-refresh=" in cookie_header


@pytest.mark.asyncio
async def test_list_sessions(session_app) -> None:
    app, mock_service = session_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/internal/auth/sessions",
            headers={"Authorization": "Bearer fake-token"},
            cookies={"__Host-refresh": f"{uuid.uuid7()}.token"},
        )

    assert response.status_code == 200
    mock_service.list_sessions.assert_awaited_once()


@pytest.mark.asyncio
async def test_sign_out_others(session_app) -> None:
    app, mock_service = session_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/sessions/sign-out-others",
            headers={"Authorization": "Bearer fake-token"},
            cookies={"__Host-refresh": f"{uuid.uuid7()}.token"},
        )

    assert response.status_code == 200
    assert response.json()["revoked_count"] == 2
