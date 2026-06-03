from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import OAuthStartOut
from app.modules.auth.service import AuthService, OAuthCallbackInternalResult
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def oauth_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)
    mock_service.oauth_start.return_value = OAuthStartOut(
        auth_url="https://accounts.google.com/o/oauth2/v2/auth?state=test",
        state="signed-state",
    )
    mock_service.oauth_callback.return_value = OAuthCallbackInternalResult(
        access_token="oauth-access",
        session_id=uuid.uuid4(),
        raw_refresh_token="oauth-refresh",
    )
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_oauth_start_endpoint(oauth_app) -> None:
    app, mock_service = oauth_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/internal/auth/oauth/google/start")

    assert response.status_code == 200
    data = response.json()
    assert "auth_url" in data
    assert data["state"] == "signed-state"
    mock_service.oauth_start.assert_awaited_once_with("google")


@pytest.mark.asyncio
async def test_oauth_callback_redirects_with_cookie(oauth_app) -> None:
    app, mock_service = oauth_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/internal/auth/oauth/google/callback",
            params={"code": "abc", "state": "xyz"},
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert "access_token=oauth-access" in response.headers["location"]
    assert "__Host-refresh" in response.headers.get("set-cookie", "")
    mock_service.oauth_callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_oauth_callback_error_redirect(oauth_app) -> None:
    app, mock_service = oauth_app
    mock_service.oauth_callback.side_effect = AppError(
        "E_OAUTH_DENIED",
        "OAuth authorization was denied",
        status_code=403,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/internal/auth/oauth/google/callback",
            params={"error": "access_denied"},
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert "error=E_OAUTH_DENIED" in response.headers["location"]
