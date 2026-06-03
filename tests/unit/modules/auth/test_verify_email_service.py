from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from app.core.exceptions import AppError
from app.modules.auth.models import User
from app.modules.auth.service import AuthService


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def auth_service(mock_session: AsyncMock, mock_redis: AsyncMock) -> AuthService:
    return AuthService(mock_session, redis=mock_redis)


@pytest.mark.asyncio
async def test_verify_email_expired_token(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    mock_redis.get.return_value = None

    with pytest.raises(AppError) as exc_info:
        await auth_service.verify_email("expired-token")

    assert exc_info.value.code == "E_TOKEN_EXPIRED"
    assert exc_info.value.status_code == 410


@pytest.mark.asyncio
async def test_verify_email_success(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email="u@example.com",
        full_name="User",
        password_hash="x",
        status="pending_verification",
    )
    mock_redis.get.return_value = str(user_id)
    auth_service.users.get_by_id = AsyncMock(return_value=user)
    auth_service.audit.record = AsyncMock()

    result = await auth_service.verify_email("valid-token")

    assert result.verified is True
    assert result.already_verified is False
    assert user.email_verified_at is not None
    assert user.status == "active"
    mock_redis.delete.assert_awaited_once()
    auth_service.audit.record.assert_awaited_once()


@pytest.mark.asyncio
async def test_verify_email_empty_token(auth_service: AuthService) -> None:
    with pytest.raises(AppError) as exc_info:
        await auth_service.verify_email("   ")

    assert exc_info.value.code == "E_VALIDATION"
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_verify_email_idempotent_already_verified(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email="u@example.com",
        full_name="User",
        password_hash="x",
        status="active",
        email_verified_at=datetime.now(UTC),
    )
    mock_redis.get.return_value = str(user_id)
    auth_service.users.get_by_id = AsyncMock(return_value=user)

    result = await auth_service.verify_email("valid-token")

    assert result.verified is True
    assert result.already_verified is True
    mock_redis.delete.assert_awaited_once()
