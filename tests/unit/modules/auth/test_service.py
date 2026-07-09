from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.exceptions import AppError
from app.modules.auth.models import User
from app.modules.auth.schemas import SignupIn
from app.modules.auth.service import AuthService
from app.modules.organization.service import BootstrapResult


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    redis = AsyncMock()
    redis.incr.return_value = 1
    redis.ttl.return_value = 3600
    return redis


@pytest.fixture
def auth_service(mock_session: AsyncMock, mock_redis: AsyncMock) -> AuthService:
    return AuthService(mock_session, redis=mock_redis)


@pytest.mark.asyncio
async def test_signup_rejects_duplicate_email(auth_service: AuthService) -> None:
    auth_service.users.get_by_email_any = AsyncMock(return_value=User(email="taken@example.com"))
    payload = SignupIn(
        email="taken@example.com", password="password123", first_name="Test", last_name="User"
    )

    with pytest.raises(AppError) as exc_info:
        await auth_service.signup(payload)

    assert exc_info.value.code == "E_EMAIL_TAKEN"
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_signup_rejects_invalid_phone(auth_service: AuthService) -> None:
    auth_service.users.get_by_email_any = AsyncMock(return_value=None)
    payload = SignupIn(
        email="new@example.com",
        password="password123",
        first_name="Test",
        last_name="User",
        phone="not-a-phone",
    )

    with pytest.raises(AppError) as exc_info:
        await auth_service.signup(payload)

    assert exc_info.value.code == "E_VALIDATION"
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_signup_success(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    auth_service.users.get_by_email_any = AsyncMock(return_value=None)

    async def _create_user(u: User) -> User:
        u.id = uuid.uuid7()
        return u

    auth_service.users.create = AsyncMock(side_effect=_create_user)

    org_id = uuid.uuid7()
    workspace_id = uuid.uuid7()
    auth_service.organizations.bootstrap_for_user = AsyncMock(
        return_value=BootstrapResult(organization_id=org_id, workspace_id=workspace_id, membership_id=uuid.uuid7())
    )
    auth_service.audit.record = AsyncMock()

    payload = SignupIn(
        email="new@example.com", password="password123", first_name="Test", last_name="User"
    )
    result = await auth_service.signup(payload, ip_address="127.0.0.1")

    assert result.response.user_id is not None
    assert result.response.org_id == org_id
    assert result.response.workspace_id == workspace_id
    assert result.response.access_token
    assert result.verification_token
    mock_redis.set.assert_awaited_once()
    auth_service.audit.record.assert_awaited_once()


@pytest.mark.asyncio
async def test_signup_composes_full_name_from_parts(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    auth_service.users.get_by_email_any = AsyncMock(return_value=None)

    created_users: list[User] = []

    async def _create_user(u: User) -> User:
        u.id = uuid.uuid7()
        created_users.append(u)
        return u

    auth_service.users.create = AsyncMock(side_effect=_create_user)
    auth_service.organizations.bootstrap_for_user = AsyncMock(
        return_value=BootstrapResult(
            organization_id=uuid.uuid7(), workspace_id=uuid.uuid7(), membership_id=uuid.uuid7()
        )
    )
    auth_service.audit.record = AsyncMock()

    payload = SignupIn(
        email="parts@example.com",
        password="password123",
        first_name="Jane",
        middle_name="Q",
        last_name="Doe",
    )
    await auth_service.signup(payload, ip_address="127.0.0.1")

    assert len(created_users) == 1
    user = created_users[0]
    assert user.first_name == "Jane"
    assert user.middle_name == "Q"
    assert user.last_name == "Doe"
    assert user.full_name == "Jane Q Doe"


@pytest.mark.asyncio
async def test_signup_composes_full_name_without_middle(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    auth_service.users.get_by_email_any = AsyncMock(return_value=None)

    created_users: list[User] = []

    async def _create_user(u: User) -> User:
        u.id = uuid.uuid7()
        created_users.append(u)
        return u

    auth_service.users.create = AsyncMock(side_effect=_create_user)
    auth_service.organizations.bootstrap_for_user = AsyncMock(
        return_value=BootstrapResult(
            organization_id=uuid.uuid7(), workspace_id=uuid.uuid7(), membership_id=uuid.uuid7()
        )
    )
    auth_service.audit.record = AsyncMock()

    payload = SignupIn(
        email="nomiddle@example.com", password="password123", first_name="Jane", last_name="Doe"
    )
    await auth_service.signup(payload, ip_address="127.0.0.1")

    user = created_users[0]
    assert user.middle_name is None
    assert user.full_name == "Jane Doe"


@pytest.mark.asyncio
async def test_resend_rate_limit(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    mock_redis.incr.return_value = 4

    with pytest.raises(AppError) as exc_info:
        await auth_service.resend_verification("user@example.com")

    assert exc_info.value.code == "E_RATE_LIMITED"
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 3600


@pytest.mark.asyncio
async def test_resend_skips_unknown_or_verified(auth_service: AuthService) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=None)

    with patch("app.workers.tasks.email.send_verification_email") as mock_task:
        await auth_service.resend_verification("missing@example.com")
        mock_task.delay.assert_not_called()

    verified = User(
        email="ok@example.com", first_name="Ok", last_name="", full_name="Ok", status="active"
    )
    verified.email_verified_at = MagicMock()
    auth_service.users.get_by_email = AsyncMock(return_value=verified)

    with patch("app.workers.tasks.email.send_verification_email") as mock_task:
        await auth_service.resend_verification("ok@example.com")
        mock_task.delay.assert_not_called()


@pytest.mark.asyncio
async def test_resend_queues_email_for_pending_user(auth_service: AuthService) -> None:
    user = User(
        email="pending@example.com",
        first_name="Pending",
        last_name="",
        full_name="Pending",
        password_hash="x",
        status="pending_verification",
    )
    auth_service.users.get_by_email = AsyncMock(return_value=user)

    with patch("app.workers.tasks.email.send_verification_email") as mock_task:
        await auth_service.resend_verification("pending@example.com")
        mock_task.delay.assert_called_once()
