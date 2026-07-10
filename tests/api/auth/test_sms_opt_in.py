"""Tests for SMS opt-in / opt-out endpoints (STORY-045 T3)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from app.core.dependencies import get_db
from app.main import create_app
from app.modules.auth.dependencies import get_auth_service, get_current_user
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from httpx import ASGITransport, AsyncClient


async def _mock_get_db():
    session = AsyncMock()
    session.commit = AsyncMock()
    yield session


@pytest.fixture
def sms_app():
    """App fixture with mocked auth service and an authenticated user."""
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db

    mock_service = AsyncMock(spec=AuthService)
    # set_sms_opt_in returns None — default AsyncMock return value is fine
    mock_service.set_sms_opt_in = AsyncMock(return_value=None)

    # Attach a mock audit object so tests can inspect audit.record calls
    mock_audit = AsyncMock()
    mock_audit.record = AsyncMock(return_value=None)
    mock_service.audit = mock_audit

    user = User(
        id=uuid.uuid7(),
        email="smsuser@example.com",
        first_name="SMS",
        last_name="User",
        full_name="SMS User",
        password_hash="x",
        status="active",
    )

    app.dependency_overrides[get_auth_service] = lambda: mock_service
    app.dependency_overrides[get_current_user] = lambda: user

    yield app, mock_service, user
    app.dependency_overrides.clear()


@pytest.fixture
def unauthed_app():
    """App fixture with NO current_user override — triggers 401."""
    app = create_app()
    app.dependency_overrides[get_db] = _mock_get_db
    yield app
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Test: opt-in returns 200 {sms_opt_in: true} and service is called correctly
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sms_opt_in_returns_200(sms_app) -> None:
    app, mock_service, user = sms_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/me/sms/opt-in",
            headers={"Authorization": "Bearer fake-token"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["sms_opt_in"] is True

    # Service must have been called with value=True
    mock_service.set_sms_opt_in.assert_awaited_once()
    call_args = mock_service.set_sms_opt_in.call_args
    assert call_args.args[0] == user.id
    assert call_args.args[1] is True


# ---------------------------------------------------------------------------
# Test: opt-out returns 200 {sms_opt_in: false}
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sms_opt_out_returns_200(sms_app) -> None:
    app, mock_service, user = sms_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # First opt in
        await client.post(
            "/api/internal/auth/me/sms/opt-in",
            headers={"Authorization": "Bearer fake-token"},
        )
        # Then opt out
        response = await client.post(
            "/api/internal/auth/me/sms/opt-out",
            headers={"Authorization": "Bearer fake-token"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["sms_opt_in"] is False

    # Called twice total: once True, once False
    assert mock_service.set_sms_opt_in.await_count == 2
    opt_out_call = mock_service.set_sms_opt_in.call_args_list[1]
    assert opt_out_call.args[0] == user.id
    assert opt_out_call.args[1] is False


# ---------------------------------------------------------------------------
# Test: service receives ip_address kwarg (audit written with ip_address)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sms_opt_in_passes_ip_address(sms_app) -> None:
    app, mock_service, _user = sms_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/me/sms/opt-in",
            headers={
                "Authorization": "Bearer fake-token",
                "X-Forwarded-For": "10.0.0.1",
            },
        )

    assert response.status_code == 200
    call_kwargs = mock_service.set_sms_opt_in.call_args.kwargs
    # ip_address is passed as keyword argument
    assert call_kwargs.get("ip_address") == "10.0.0.1"


# ---------------------------------------------------------------------------
# Test: opt-out audit action is "notification.sms_opt_out"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sms_opt_out_audit_action(sms_app) -> None:
    """Verify the service layer is asked with value=False (audit action derives from value)."""
    app, mock_service, user = sms_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/internal/auth/me/sms/opt-out",
            headers={"Authorization": "Bearer fake-token"},
        )

    assert response.status_code == 200
    call_args = mock_service.set_sms_opt_in.call_args
    assert call_args.args[1] is False


# ---------------------------------------------------------------------------
# Test: unauthenticated request returns 401
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sms_opt_in_unauthenticated(unauthed_app) -> None:
    app = unauthed_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/internal/auth/me/sms/opt-in")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_sms_opt_out_unauthenticated(unauthed_app) -> None:
    app = unauthed_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/internal/auth/me/sms/opt-out")

    assert response.status_code == 401
