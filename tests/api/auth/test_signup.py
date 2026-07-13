from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import SignupOut
from app.modules.auth.service import AuthService, SignupInternalResult
from httpx import AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def signup_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)
    org_id = uuid.uuid7()
    workspace_id = uuid.uuid7()
    user_id = uuid.uuid7()
    mock_service.signup.return_value = SignupInternalResult(
        response=SignupOut(
            user_id=user_id,
            org_id=org_id,
            workspace_id=workspace_id,
            access_token="test-access-token",
            email_sent=False,
        ),
        verification_token="verify-token",
        user_email="test@example.com",
        user_id=user_id,
    )
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_signup_endpoint_returns_201(signup_app) -> None:
    app, _mock_service = signup_app
    from httpx import ASGITransport

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        with patch("app.modules.auth.api.internal.send_verification_email") as mock_email:
            mock_email.delay.return_value = None
            response = await client.post(
                "/api/internal/auth/signup",
                json={
                    "email": "test@example.com",
                    "password": "password123",
                    "first_name": "Test",
                    "last_name": "User",
                },
            )

    assert response.status_code == 201
    data = response.json()
    assert data["access_token"] == "test-access-token"
    assert data["email_sent"] is True
    mock_email.delay.assert_called_once()


@pytest.mark.asyncio
async def test_signup_endpoint_duplicate_email(signup_app) -> None:
    app, mock_service = signup_app
    mock_service.signup.side_effect = AppError(
        "E_EMAIL_TAKEN",
        "An account with this email already exists",
        status_code=409,
    )
    from httpx import ASGITransport

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/signup",
            json={
                "email": "taken@example.com",
                "password": "password123",
                "first_name": "Test",
                "last_name": "User",
            },
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "E_EMAIL_TAKEN"


@pytest.mark.asyncio
@pytest.mark.parametrize("weak_password", ["short1", "nodigitsatall", "1234567890"])
async def test_signup_endpoint_weak_password_returns_422(signup_app, weak_password: str) -> None:
    app, mock_service = signup_app
    from httpx import ASGITransport

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/signup",
            json={
                "email": "test@example.com",
                "password": weak_password,
                "first_name": "Test",
                "last_name": "User",
            },
        )

    assert response.status_code == 422
    mock_service.signup.assert_not_awaited()


@pytest.mark.asyncio
async def test_resend_verification_returns_202(signup_app) -> None:
    app, mock_service = signup_app
    from httpx import ASGITransport

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/verify-email/resend",
            json={"email": "test@example.com"},
        )

    assert response.status_code == 202
    mock_service.resend_verification.assert_awaited_once()
