from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from app.core.exceptions import AppError
from app.core.security import hash_password
from app.modules.auth.models import User
from app.modules.auth.schemas import LoginIn
from app.modules.auth.service import AuthService
from app.modules.organization.context import ActiveContext


@pytest.fixture
def mock_redis() -> AsyncMock:
    redis = AsyncMock()
    redis.exists.return_value = 0
    redis.incr.return_value = 1
    redis.get.return_value = None
    return redis


@pytest.fixture
def auth_service(mock_session: AsyncMock, mock_redis: AsyncMock) -> AuthService:
    return AuthService(mock_session, redis=mock_redis)


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def active_user() -> User:
    return User(
        id=uuid.uuid7(),
        email="user@example.com",
        password_hash=hash_password("correct-password"),
        first_name="Test",
        last_name="User",
        full_name="Test User",
        status="active",
        email_verified_at=datetime.now(UTC),
    )


@pytest.fixture
def active_context() -> ActiveContext:
    org_id = uuid.uuid7()
    ws_id = uuid.uuid7()
    return ActiveContext(
        organization_id=org_id,
        organization_name="Org",
        organization_slug="org",
        workspace_id=ws_id,
        workspace_name="Default",
        workspace_slug="default",
        membership_id=uuid.uuid7(),
        roles=["owner"],
    )


@pytest.mark.asyncio
async def test_login_bad_credentials_unknown_email(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=None)

    with pytest.raises(AppError) as exc_info:
        await auth_service.login("unknown@example.com", "wrong")

    assert exc_info.value.code == "E_BAD_CREDENTIALS"
    mock_redis.incr.assert_awaited()


@pytest.mark.asyncio
async def test_login_bad_password(
    auth_service: AuthService, active_user: User, mock_redis: AsyncMock
) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=active_user)

    with pytest.raises(AppError) as exc_info:
        await auth_service.login("user@example.com", "wrong-password")

    assert exc_info.value.code == "E_BAD_CREDENTIALS"


@pytest.mark.asyncio
async def test_login_suspended_user(auth_service: AuthService, active_user: User) -> None:
    active_user.status = "suspended"
    auth_service.users.get_by_email = AsyncMock(return_value=active_user)

    with pytest.raises(AppError) as exc_info:
        await auth_service.login("user@example.com", "correct-password")

    assert exc_info.value.code == "E_USER_SUSPENDED"


@pytest.mark.asyncio
async def test_login_locked_before_attempt(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    mock_redis.exists.return_value = 1
    mock_redis.ttl.return_value = 600

    with pytest.raises(AppError) as exc_info:
        await auth_service.login("user@example.com", "any")

    assert exc_info.value.code == "E_LOGIN_LOCKED"
    assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_login_lockout_on_fifth_failure(
    auth_service: AuthService, active_user: User, mock_redis: AsyncMock
) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=active_user)
    mock_redis.incr.return_value = 5
    auth_service.audit.record = AsyncMock()

    with (
        patch("app.workers.tasks.email.send_login_lockout_email"),
        pytest.raises(AppError) as exc_info,
    ):
        await auth_service.login("user@example.com", "wrong-password")

    assert exc_info.value.code == "E_LOGIN_LOCKED"


@pytest.mark.asyncio
async def test_login_success(
    auth_service: AuthService,
    active_user: User,
    active_context: ActiveContext,
    mock_redis: AsyncMock,
) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=active_user)

    async def _create_session(row: object) -> object:
        row.id = uuid.uuid7()  # type: ignore[attr-defined]
        return row

    auth_service.sessions.create = AsyncMock(side_effect=_create_session)
    auth_service.audit.record = AsyncMock()

    with patch(
        "app.modules.auth.service.resolve_active_context",
        new_callable=AsyncMock,
        return_value=active_context,
    ):
        result = await auth_service.login_from_body(
            LoginIn(email="user@example.com", password="correct-password"),
            ip_address="127.0.0.1",
        )

    assert result.response.access_token
    assert result.raw_refresh_token
    assert result.response.user.email == "user@example.com"
    mock_redis.delete.assert_awaited()
