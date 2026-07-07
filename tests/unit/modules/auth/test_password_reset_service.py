from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.core.exceptions import AppError
from app.core.security import hash_password
from app.modules.auth.models import User
from app.modules.auth.schemas import ForgotPasswordIn, ResetPasswordIn
from app.modules.auth.service import AuthService


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    redis = AsyncMock()
    redis.incr.return_value = 1
    redis.get.return_value = None
    return redis


@pytest.fixture
def auth_service(mock_session: AsyncMock, mock_redis: AsyncMock) -> AuthService:
    return AuthService(mock_session, redis=mock_redis)


@pytest.mark.asyncio
async def test_forgot_password_no_enumeration(auth_service: AuthService) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=None)

    with patch("app.workers.tasks.email.send_password_reset_email") as mock_email:
        await auth_service.forgot_password("missing@example.com")
        mock_email.delay.assert_not_called()


@pytest.mark.asyncio
async def test_forgot_password_sends_email(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    user = User(
        id=uuid.uuid7(),
        email="user@example.com",
        first_name="User",
        last_name="",
        full_name="User",
        password_hash=hash_password("old"),
        status="active",
    )
    auth_service.users.get_by_email = AsyncMock(return_value=user)

    with patch("app.workers.tasks.email.send_password_reset_email") as mock_email:
        await auth_service.forgot_password("user@example.com")
        mock_email.delay.assert_called_once()
    mock_redis.set.assert_awaited()


@pytest.mark.asyncio
async def test_forgot_password_rate_limit(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    mock_redis.incr.return_value = 4
    mock_redis.ttl.return_value = 1800

    with pytest.raises(AppError) as exc_info:
        await auth_service.forgot_password_from_body(
            ForgotPasswordIn(email="user@example.com"),
            ip_address="127.0.0.1",
        )

    assert exc_info.value.code == "E_RATE_LIMITED"
    assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_reset_password_expired_token(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    mock_redis.get.return_value = None

    with pytest.raises(AppError) as exc_info:
        await auth_service.reset_password("bad-token", "newpassword123")

    assert exc_info.value.code == "E_TOKEN_EXPIRED"
    assert exc_info.value.status_code == 410


@pytest.mark.asyncio
async def test_reset_password_success(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    user_id = uuid.uuid7()
    user = User(
        id=user_id,
        email="user@example.com",
        first_name="User",
        last_name="",
        full_name="User",
        password_hash=hash_password("old"),
        status="active",
    )
    mock_redis.get.return_value = str(user_id)
    auth_service.users.get_by_id = AsyncMock(return_value=user)
    auth_service.sessions.revoke_all_for_user = AsyncMock()
    auth_service.audit.record = AsyncMock()

    result = await auth_service.reset_password_from_body(
        ResetPasswordIn(token="reset-token", new_password="newpassword123")
    )

    assert result.message
    mock_redis.delete.assert_awaited()
    auth_service.sessions.revoke_all_for_user.assert_awaited_once()
    auth_service.audit.record.assert_awaited_once()
