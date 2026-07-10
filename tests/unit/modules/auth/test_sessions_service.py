from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from app.core.cookies import build_refresh_cookie_value
from app.core.exceptions import AppError
from app.core.security import generate_opaque_token, hash_token
from app.modules.auth.models import User, UserSession
from app.modules.auth.service import AuthService
from app.modules.organization.context import ActiveContext


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def auth_service(mock_session: AsyncMock, mock_redis: AsyncMock) -> AuthService:
    return AuthService(mock_session, redis=mock_redis)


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


def _make_session(
    *,
    user_id: uuid.UUID | None = None,
    raw_token: str | None = None,
) -> tuple[UserSession, str]:
    raw = raw_token or generate_opaque_token()
    now = datetime.now(UTC)
    row = UserSession(
        id=uuid.uuid7(),
        user_id=user_id or uuid.uuid7(),
        family_id=uuid.uuid7(),
        refresh_token_hash=hash_token(raw),
        expires_at=now + timedelta(days=30),
        created_at=now,
        updated_at=now,
    )
    return row, raw


@pytest.mark.asyncio
async def test_refresh_rotates_session(
    auth_service: AuthService, active_context: ActiveContext
) -> None:
    user = User(
        id=uuid.uuid7(),
        email="u@example.com",
        first_name="User",
        last_name="",
        full_name="User",
        password_hash="x",
        status="active",
    )
    session_row, raw_token = _make_session(user_id=user.id)
    auth_service.sessions.get_by_id = AsyncMock(return_value=session_row)
    auth_service.sessions.revoke = AsyncMock()
    auth_service.users.get_by_id = AsyncMock(return_value=user)
    auth_service.audit.record = AsyncMock()

    async def _create(row: UserSession) -> UserSession:
        row.id = uuid.uuid7()
        return row

    auth_service.sessions.create = AsyncMock(side_effect=_create)

    cookie = build_refresh_cookie_value(str(session_row.id), raw_token)
    with patch(
        "app.modules.auth.service.resolve_active_context",
        new_callable=AsyncMock,
        return_value=active_context,
    ):
        result = await auth_service.refresh(cookie)

    assert result.response.access_token
    auth_service.sessions.revoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_reuse_revokes_family(auth_service: AuthService) -> None:
    session_row, _raw = _make_session()
    auth_service.sessions.get_by_id = AsyncMock(return_value=session_row)
    auth_service.sessions.revoke_family = AsyncMock()
    auth_service.audit.record = AsyncMock()

    cookie = build_refresh_cookie_value(str(session_row.id), "wrong-token")
    with pytest.raises(AppError) as exc_info:
        await auth_service.refresh(cookie)

    assert exc_info.value.status_code == 401
    auth_service.sessions.revoke_family.assert_awaited_once()
    auth_service.audit.record.assert_awaited_once()


@pytest.mark.asyncio
async def test_logout_revokes_owned_session(auth_service: AuthService) -> None:
    user_id = uuid.uuid7()
    session_row, _ = _make_session(user_id=user_id)
    auth_service.sessions.get_by_id = AsyncMock(return_value=session_row)
    auth_service.sessions.revoke = AsyncMock()
    auth_service.audit.record = AsyncMock()

    await auth_service.logout(user_id, session_row.id)
    auth_service.sessions.revoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_sessions_marks_current(auth_service: AuthService) -> None:
    user_id = uuid.uuid7()
    current_id = uuid.uuid7()
    other_id = uuid.uuid7()
    now = datetime.now(UTC)
    sessions = [
        UserSession(
            id=current_id,
            user_id=user_id,
            family_id=uuid.uuid7(),
            refresh_token_hash="a",
            expires_at=now + timedelta(days=1),
            created_at=now,
            updated_at=now,
            ip_address="127.0.0.1",
        ),
        UserSession(
            id=other_id,
            user_id=user_id,
            family_id=uuid.uuid7(),
            refresh_token_hash="b",
            expires_at=now + timedelta(days=1),
            created_at=now,
            updated_at=now,
        ),
    ]
    auth_service.sessions.list_active_for_user = AsyncMock(return_value=sessions)

    result = await auth_service.list_sessions(user_id, current_id)
    assert len(result.sessions) == 2
    assert sum(1 for s in result.sessions if s.is_current) == 1


@pytest.mark.asyncio
async def test_sign_out_others(auth_service: AuthService) -> None:
    user_id = uuid.uuid7()
    current_id = uuid.uuid7()
    other = _make_session(user_id=user_id)[0]
    auth_service.sessions.list_active_for_user = AsyncMock(return_value=[other])
    auth_service.sessions.revoke_all_for_user_except = AsyncMock()

    result = await auth_service.sign_out_others(user_id, current_id)
    assert result.revoked_count == 1
    auth_service.sessions.revoke_all_for_user_except.assert_awaited_once()
