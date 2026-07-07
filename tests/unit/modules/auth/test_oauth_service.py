from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.security import sign_oauth_state
from app.integrations.google_oauth import GoogleTokenResponse, GoogleUserInfo
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from app.modules.organization.context import ActiveContext
from app.modules.organization.service import BootstrapResult
from cryptography.fernet import Fernet


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    redis = AsyncMock()
    redis.exists.return_value = 1
    return redis


@pytest.fixture
def oauth_settings() -> Settings:
    return Settings(
        jwt_secret="test-jwt-secret-32chars-minimum!!",
        token_encryption_key=Fernet.generate_key().decode(),
        google_oauth_client_id="test-client-id",
        google_oauth_client_secret="test-client-secret",
        google_oauth_redirect_uri="http://localhost:8000/callback",
    )


@pytest.fixture
def auth_service(
    mock_session: AsyncMock, mock_redis: AsyncMock, oauth_settings: Settings
) -> AuthService:
    return AuthService(mock_session, redis=mock_redis, settings=oauth_settings)


@pytest.mark.asyncio
async def test_oauth_start_returns_url(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    with patch.object(auth_service, "_google_client") as mock_client_factory:
        mock_client = MagicMock()
        mock_client.build_authorization_url.return_value = "https://accounts.google.com/auth"
        mock_client_factory.return_value = mock_client

        result = await auth_service.oauth_start("google")

    assert result.auth_url.startswith("https://")
    assert result.state
    mock_redis.set.assert_awaited_once()


@pytest.mark.asyncio
async def test_oauth_callback_new_user(auth_service: AuthService, mock_redis: AsyncMock) -> None:
    auth_service.users.get_by_email = AsyncMock(return_value=None)
    auth_service.oauth_accounts.get_by_provider_user = AsyncMock(return_value=None)
    auth_service.oauth_accounts.get_for_user_provider = AsyncMock(return_value=None)
    auth_service.oauth_accounts.create = AsyncMock()

    async def _create_user(u: User) -> User:
        u.id = uuid.uuid7()
        return u

    auth_service.users.create = AsyncMock(side_effect=_create_user)
    auth_service.organizations.bootstrap_for_user = AsyncMock(
        return_value=BootstrapResult(organization_id=uuid.uuid7(), workspace_id=uuid.uuid7(), membership_id=uuid.uuid7())
    )

    async def _create_session(row: object) -> object:
        row.id = uuid.uuid7()  # type: ignore[attr-defined]
        return row

    auth_service.sessions.create = AsyncMock(side_effect=_create_session)
    auth_service.audit.record = AsyncMock()

    token_response = GoogleTokenResponse(
        access_token="access",
        refresh_token="refresh",
        expires_in=3600,
        id_token=None,
    )
    profile = GoogleUserInfo(
        sub="google-sub-1",
        email="oauth@example.com",
        email_verified=True,
        name="OAuth User",
        given_name=None,
        family_name=None,
        picture=None,
    )

    mock_crypto = MagicMock()
    mock_crypto.encrypt.side_effect = lambda value: f"enc:{value}"

    with (
        patch.object(auth_service, "_google_client") as mock_client_factory,
        patch.object(auth_service, "_token_crypto", return_value=mock_crypto),
        patch(
            "app.modules.auth.service.resolve_active_context",
            new_callable=AsyncMock,
        ) as mock_context,
    ):
        mock_client = MagicMock()
        mock_client.exchange_code = AsyncMock(return_value=token_response)
        mock_client.fetch_userinfo = AsyncMock(return_value=profile)
        mock_client_factory.return_value = mock_client
        org_id = uuid.uuid7()
        ws_id = uuid.uuid7()
        mock_context.return_value = ActiveContext(
            organization_id=org_id,
            organization_name="Org",
            organization_slug="org",
            workspace_id=ws_id,
            workspace_name="Default",
            workspace_slug="default",
            membership_id=uuid.uuid7(),
            roles=["owner"],
        )
        state = sign_oauth_state(
            {"nonce": "n", "provider": "google"},
            secret=auth_service._settings.jwt_secret,
        )

        result = await auth_service.oauth_callback("google", code="auth-code", state=state)

    assert result.access_token
    auth_service.oauth_accounts.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_oauth_callback_new_user_splits_profile_name(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    """A new OAuth user's profile.name is split into first/middle/last and
    full_name is recomposed from those parts (app.core.name_utils)."""
    auth_service.users.get_by_email = AsyncMock(return_value=None)
    auth_service.oauth_accounts.get_by_provider_user = AsyncMock(return_value=None)
    auth_service.oauth_accounts.get_for_user_provider = AsyncMock(return_value=None)
    auth_service.oauth_accounts.create = AsyncMock()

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

    token_response = GoogleTokenResponse(
        access_token="access", refresh_token="refresh", expires_in=3600, id_token=None
    )
    profile = GoogleUserInfo(
        sub="google-sub-2",
        email="mary@example.com",
        email_verified=True,
        name="Mary Jane Watson",
        given_name=None,
        family_name=None,
        picture=None,
    )

    mock_crypto = MagicMock()
    mock_crypto.encrypt.side_effect = lambda value: f"enc:{value}"

    with (
        patch.object(auth_service, "_google_client") as mock_client_factory,
        patch.object(auth_service, "_token_crypto", return_value=mock_crypto),
        patch(
            "app.modules.auth.service.resolve_active_context",
            new_callable=AsyncMock,
        ) as mock_context,
    ):
        mock_client = MagicMock()
        mock_client.exchange_code = AsyncMock(return_value=token_response)
        mock_client.fetch_userinfo = AsyncMock(return_value=profile)
        mock_client_factory.return_value = mock_client
        mock_context.return_value = ActiveContext(
            organization_id=uuid.uuid7(),
            organization_name="Org",
            organization_slug="org",
            workspace_id=uuid.uuid7(),
            workspace_name="Default",
            workspace_slug="default",
            membership_id=uuid.uuid7(),
            roles=["owner"],
        )
        state = sign_oauth_state(
            {"nonce": "n", "provider": "google"},
            secret=auth_service._settings.jwt_secret,
        )
        await auth_service.oauth_callback("google", code="auth-code", state=state)

    assert len(created_users) == 1
    user = created_users[0]
    assert user.first_name == "Mary"
    assert user.middle_name == "Jane"
    assert user.last_name == "Watson"
    assert user.full_name == "Mary Jane Watson"


@pytest.mark.asyncio
async def test_oauth_callback_unverified_email(auth_service: AuthService) -> None:
    with (
        patch.object(auth_service, "_consume_oauth_state", new_callable=AsyncMock),
        patch.object(auth_service, "_google_client") as mock_client_factory,
        pytest.raises(AppError) as exc_info,
    ):
        mock_client = MagicMock()
        mock_client.exchange_code = AsyncMock(
            return_value=GoogleTokenResponse("a", None, None, None)
        )
        mock_client.fetch_userinfo = AsyncMock(
            return_value=GoogleUserInfo(
                sub="sub",
                email="u@example.com",
                email_verified=False,
                name="U",
                given_name=None,
                family_name=None,
                picture=None,
            )
        )
        mock_client_factory.return_value = mock_client
        await auth_service.oauth_callback("google", code="c", state="s")

    assert exc_info.value.code == "E_OAUTH_EMAIL_UNVERIFIED"


@pytest.mark.asyncio
async def test_oauth_callback_invalid_state(
    auth_service: AuthService, mock_redis: AsyncMock
) -> None:
    mock_redis.exists.return_value = 0

    state = sign_oauth_state(
        {"nonce": "n", "provider": "google"},
        secret=auth_service._settings.jwt_secret,
    )
    with pytest.raises(AppError) as exc_info:
        await auth_service.oauth_callback("google", code="c", state=state)

    assert exc_info.value.code == "E_OAUTH_STATE_INVALID"
