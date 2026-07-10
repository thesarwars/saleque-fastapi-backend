from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import ResetPasswordOut
from app.modules.auth.service import AuthService
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def password_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_forgot_password_always_202(password_app) -> None:
    app, mock_service = password_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/forgot",
            json={"email": "anyone@example.com"},
        )

    assert response.status_code == 202
    mock_service.forgot_password_from_body.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_password_success(password_app) -> None:
    app, mock_service = password_app
    mock_service.reset_password_from_body.return_value = ResetPasswordOut()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/reset",
            json={"token": "abc", "new_password": "newpassword123"},
        )

    assert response.status_code == 200
    mock_service.reset_password_from_body.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("weak_password", ["short1", "nodigitsatall", "1234567890"])
async def test_reset_password_weak_password_returns_422(password_app, weak_password: str) -> None:
    app, mock_service = password_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/reset",
            json={"token": "abc", "new_password": weak_password},
        )

    assert response.status_code == 422
    mock_service.reset_password_from_body.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_expired(password_app) -> None:
    app, mock_service = password_app
    mock_service.reset_password_from_body.side_effect = AppError(
        "E_TOKEN_EXPIRED",
        "Password reset link has expired or is invalid",
        status_code=410,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/reset",
            json={"token": "expired", "new_password": "newpassword123"},
        )

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "E_TOKEN_EXPIRED"
