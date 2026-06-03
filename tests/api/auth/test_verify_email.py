from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.schemas import VerifyEmailOut
from app.modules.auth.service import AuthService
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def verify_app():
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    mock_service = AsyncMock(spec=AuthService)
    mock_service.verify_email.return_value = VerifyEmailOut(verified=True, already_verified=False)
    app.dependency_overrides[get_auth_service] = lambda: mock_service
    yield app, mock_service
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_verify_email_endpoint(verify_app) -> None:
    app, mock_service = verify_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/verify-email",
            json={"token": "abc123"},
        )

    assert response.status_code == 200
    assert response.json() == {"verified": True, "already_verified": False}
    mock_service.verify_email.assert_awaited_once()
    call_kwargs = mock_service.verify_email.await_args
    assert call_kwargs is not None
    assert call_kwargs.args[0] == "abc123"


@pytest.mark.asyncio
async def test_verify_email_expired(verify_app) -> None:
    app, mock_service = verify_app
    mock_service.verify_email.side_effect = AppError(
        "E_TOKEN_EXPIRED",
        "Verification link has expired or is invalid",
        status_code=410,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/verify-email",
            json={"token": "expired"},
        )

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "E_TOKEN_EXPIRED"
