from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service, get_current_user
from app.modules.auth.models import User
from app.modules.auth.schemas import ChangePasswordOut
from app.modules.auth.service import AuthService
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def change_password_app():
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
    mock_service.change_password.return_value = ChangePasswordOut()
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    app.dependency_overrides[get_current_user] = lambda: user
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_change_password_success(change_password_app) -> None:
    app, mock_service = change_password_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/change",
            headers={"Authorization": "Bearer fake-token"},
            json={"current_password": "old-password1", "new_password": "newpassword123"},
        )

    assert response.status_code == 200
    mock_service.change_password.assert_awaited_once()


@pytest.mark.asyncio
async def test_change_password_weak_new_password_returns_422(change_password_app) -> None:
    app, mock_service = change_password_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/password/change",
            headers={"Authorization": "Bearer fake-token"},
            json={"current_password": "old-password1", "new_password": "short1"},
        )

    assert response.status_code == 422
    mock_service.change_password.assert_not_awaited()
