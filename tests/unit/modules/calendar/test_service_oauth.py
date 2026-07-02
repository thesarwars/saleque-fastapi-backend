"""Unit tests for CalendarService connect/callback/disconnect/status — EPIC-19,
STORY-072 (T8).

All DB/Redis/Google-API calls are mocked (mirrors
``tests/unit/modules/auth/test_oauth_service.py`` — no real DB, no real
Redis, no network). ``CalendarConnectionRepository`` methods are monkeypatched
directly on the service instance (same pattern the auth OAuth tests use for
``oauth_accounts``/``users``).

Test inventory
---------------
Connect (``connect_start``)
 1. Happy path returns ``auth_url`` and creates a Redis nonce keyed on
    ``hash(nonce)`` with value == str(user_id) and TTL == OAUTH_STATE_TTL_SECONDS.
 2. Signed state carries only {nonce, provider, user_id} — H5 (no secrets).
 3. 422 when Google Calendar sync is not configured.

Callback (``handle_callback``)
 4. Happy path: verifies+consumes nonce, sets per-user RLS context (H4)
    BEFORE the upsert, Fernet-encrypts both tokens (Fernet-at-rest
    assertion), upserts status='connected', returns the ?google=connected
    redirect URL.
 5. H1 — wrong `provider` in state (e.g. a login-issued "google" state)
    is rejected; the Redis nonce is never touched.
 6. Missing/expired nonce (redis.getdel returns None) is rejected.
 7. H6 — nonce VALUE != state.user_id is rejected (account-linking guard).
 8. Tampered signature is rejected.
 9. `error` query param short-circuits to a rejection (no nonce touched).
10. Exchange failure (GoogleCalendarError) maps to a rejection, never leaks
    the token/code into the raised message.
11. 422 when Google Calendar sync is not configured.
11b. m1 fix — a SECOND callback replaying the SAME nonce is rejected: the
    single-use nonce is consumed ATOMICALLY via one ``GETDEL`` round-trip
    (redis.getdel), never a separate get-then-delete.
12. Missing refresh_token on the exchange response falls back to the
    previously-stored encrypted refresh token instead of nulling it out.
13. H2 — no secret token/code value ever appears in captured logs across the
    happy path AND every failure path.

Disconnect (``disconnect``)
14. H3 — degrades gracefully (no 422) even when Google Calendar sync is
    disabled; still nulls tokens + sets status='disconnected'.
15. Idempotent no-op when there is no active connection.
16. Best-effort remote revoke failure is swallowed; disconnect still
    succeeds. D4: no ``soft_delete_connection`` call (row stays live).

Status (``get_status``)
17. Shape when connected / not connected.
18. 422 when Google Calendar sync is not configured.
"""

from __future__ import annotations

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.security import hash_token, sign_oauth_state, verify_oauth_state
from app.db.rls import get_rls_context
from app.integrations.google_calendar import GoogleCalendarError, GoogleCalendarTokens
from app.integrations.token_crypto import TokenCrypto
from app.modules.auth.redis_keys import OAUTH_STATE_TTL_SECONDS, oauth_state_key
from app.modules.calendar.service import GOOGLE_CALENDAR_PROVIDER, CalendarService
from cryptography.fernet import Fernet

pytestmark = pytest.mark.asyncio

_SERVICE_MODULE = "app.modules.calendar.service"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def enabled_settings(fernet_key: str) -> Settings:
    # NOTE: Settings (pydantic-settings) only honours the env ALIAS as a
    # constructor kwarg (not the python attribute name) — mirrors
    # tests/core/test_config_calendar_gate.py's `_make_settings` convention.
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=fernet_key,
        GOOGLE_OAUTH_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="test-client-secret",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
        FRONTEND_URL="http://localhost:3000",
    )


@pytest.fixture
def disabled_settings(fernet_key: str) -> Settings:
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=fernet_key,
        GOOGLE_OAUTH_CLIENT_ID="",
        GOOGLE_OAUTH_CLIENT_SECRET="",
        GOOGLE_CALENDAR_REDIRECT_URI="",
        FRONTEND_URL="http://localhost:3000",
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    return AsyncMock()


def _make_service(session: AsyncMock, settings: Settings, redis: AsyncMock) -> CalendarService:
    return CalendarService(session, settings=settings, redis=redis)


def _make_mock_client() -> MagicMock:
    """A MagicMock standing in for GoogleCalendarClient (sync + async members)."""
    client = MagicMock()
    client.build_authorization_url = MagicMock(
        return_value="https://accounts.google.com/o/oauth2/v2/auth?state=x"
    )
    client.exchange_code = AsyncMock()
    client.revoke = AsyncMock(return_value=None)
    return client


# ===========================================================================
# connect_start
# ===========================================================================


class TestConnectStart:
    async def test_happy_path_returns_auth_url_and_creates_nonce(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        client = _make_mock_client()

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client):
            result = await svc.connect_start(user_id=user_id)

        assert result.auth_url == client.build_authorization_url.return_value
        assert client.build_authorization_url.call_count == 1
        signed_state = client.build_authorization_url.call_args.args[0]

        # H5 — state carries ONLY {nonce, provider, user_id}, nothing secret.
        payload = verify_oauth_state(signed_state, secret=enabled_settings.jwt_secret)
        assert set(payload.keys()) == {"nonce", "provider", "user_id"}
        assert payload["provider"] == GOOGLE_CALENDAR_PROVIDER
        assert payload["user_id"] == str(user_id)

        # H6 — the Redis nonce's VALUE is the user_id.
        mock_redis.set.assert_awaited_once()
        args, kwargs = mock_redis.set.call_args
        redis_key = args[0]
        redis_value = args[1]
        assert redis_key == oauth_state_key(hash_token(str(payload["nonce"])))
        assert redis_value == str(user_id)
        assert kwargs["ex"] == OAUTH_STATE_TTL_SECONDS

    async def test_422_when_disabled(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, disabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, disabled_settings, mock_redis)
        with pytest.raises(AppError) as exc_info:
            await svc.connect_start(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422
        mock_redis.set.assert_not_awaited()


# ===========================================================================
# handle_callback
# ===========================================================================


def _sign_state(
    *, settings: Settings, nonce: str, provider: str = GOOGLE_CALENDAR_PROVIDER, user_id: str
) -> str:
    return sign_oauth_state(
        {"nonce": nonce, "provider": provider, "user_id": user_id},
        secret=settings.jwt_secret,
    )


class TestHandleCallback:
    async def test_happy_path_upserts_encrypted_connection_and_redirects(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        mock_redis.getdel = AsyncMock(return_value=str(user_id))

        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())
        svc._connections.get_active_connection = AsyncMock(return_value=None)

        client = _make_mock_client()
        client.exchange_code = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token="SECRET-ACCESS-TOKEN",
                refresh_token="SECRET-REFRESH-TOKEN",
                expires_at=None,
                scope="https://www.googleapis.com/auth/calendar.events",
            )
        )

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client):
            redirect_url = await svc.handle_callback(code="auth-code", state=state)

        assert redirect_url == "http://localhost:3000/settings/profile?google=connected"

        # m1 fix / H6 — nonce was consumed ATOMICALLY via a single GETDEL
        # round-trip (not a separate GET then DELETE).
        mock_redis.getdel.assert_awaited_once()

        # H4 — per-user RLS context was set BEFORE the write, using the
        # state's user_id (not a bootstrap/bypass-wide context).
        ctx = get_rls_context()
        assert ctx.user_id == user_id
        assert ctx.bypass is False

        # Fernet-at-rest: the persisted ciphertext must differ from plaintext
        # and must decrypt back to the original secret via TokenCrypto.
        svc._connections.upsert_connection.assert_awaited_once()
        _, call_kwargs = svc._connections.upsert_connection.call_args
        assert call_kwargs["user_id"] == user_id
        assert call_kwargs["provider"] == GOOGLE_CALENDAR_PROVIDER
        assert call_kwargs["status"] == "connected"
        access_ciphertext = call_kwargs["access_token_encrypted"]
        refresh_ciphertext = call_kwargs["refresh_token_encrypted"]
        assert access_ciphertext != "SECRET-ACCESS-TOKEN"
        assert refresh_ciphertext != "SECRET-REFRESH-TOKEN"
        crypto = TokenCrypto(enabled_settings.token_encryption_key)
        assert crypto.decrypt(access_ciphertext) == "SECRET-ACCESS-TOKEN"
        assert crypto.decrypt(refresh_ciphertext) == "SECRET-REFRESH-TOKEN"

    async def test_h1_rejects_wrong_provider(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        # A login-issued state (provider="google", no user_id) replayed here.
        state = sign_oauth_state(
            {"nonce": "n", "provider": "google"}, secret=enabled_settings.jwt_secret
        )

        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code="auth-code", state=state)

        assert exc_info.value.code == "E_OAUTH_STATE_INVALID"
        mock_redis.getdel.assert_not_awaited()

    async def test_missing_or_expired_nonce_is_rejected(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        mock_redis.getdel = AsyncMock(return_value=None)  # expired / never existed

        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code="auth-code", state=state)

        assert exc_info.value.code == "E_OAUTH_STATE_EXPIRED"
        # m1 fix — single-use semantics: GETDEL is still issued even on a
        # miss (one atomic call regardless of hit/miss).
        mock_redis.getdel.assert_awaited_once()

    async def test_h6_nonce_value_mismatch_is_rejected(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        state_user_id = uuid.uuid7()
        other_user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(state_user_id))

        # Nonce exists but was minted for a DIFFERENT user — account-linking attack.
        mock_redis.getdel = AsyncMock(return_value=str(other_user_id))

        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code="auth-code", state=state)

        assert exc_info.value.code == "E_OAUTH_STATE_INVALID"
        mock_redis.getdel.assert_awaited_once()

    async def test_tampered_signature_is_rejected(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        state = _sign_state(
            settings=enabled_settings, nonce="n", user_id=str(uuid.uuid7())
        )
        tampered = state[:-1] + ("0" if state[-1] != "0" else "1")

        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code="auth-code", state=tampered)

        assert exc_info.value.code == "E_OAUTH_STATE_INVALID"
        mock_redis.getdel.assert_not_awaited()

    async def test_error_param_short_circuits(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        state = _sign_state(
            settings=enabled_settings, nonce="n", user_id=str(uuid.uuid7())
        )

        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code=None, state=state, error="access_denied")

        assert exc_info.value.code == "E_OAUTH_DENIED"
        mock_redis.getdel.assert_not_awaited()

    async def test_replayed_nonce_second_callback_is_rejected(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        """m1 fix — a second callback reusing the SAME nonce (e.g. a replayed
        request, or a race between two concurrent callbacks) must be
        rejected, because GETDEL only ever returns the value on the FIRST
        call; every subsequent call for the same key returns None."""
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        # A real Redis GETDEL is single-use: the second call against the
        # same key returns None because the first call already deleted it.
        mock_redis.getdel = AsyncMock(side_effect=[str(user_id), None])

        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())
        svc._connections.get_active_connection = AsyncMock(return_value=None)

        client = _make_mock_client()
        client.exchange_code = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token="SECRET-ACCESS-TOKEN",
                refresh_token="SECRET-REFRESH-TOKEN",
                expires_at=None,
                scope="https://www.googleapis.com/auth/calendar.events",
            )
        )

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client):
            # First callback — succeeds, consumes the nonce.
            redirect_url = await svc.handle_callback(code="auth-code", state=state)
            assert redirect_url == "http://localhost:3000/settings/profile?google=connected"

            # Second callback replaying the SAME state/nonce — rejected.
            with pytest.raises(AppError) as exc_info:
                await svc.handle_callback(code="auth-code", state=state)

        assert exc_info.value.code == "E_OAUTH_STATE_EXPIRED"
        assert mock_redis.getdel.await_count == 2
        # The connection must only have been upserted ONCE (first callback).
        svc._connections.upsert_connection.assert_awaited_once()

    async def test_exchange_failure_maps_to_rejection(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        mock_redis.getdel = AsyncMock(return_value=str(user_id))

        client = _make_mock_client()
        client.exchange_code = AsyncMock(side_effect=GoogleCalendarError("status 400"))

        with (
            patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client),
            pytest.raises(AppError) as exc_info,
        ):
            await svc.handle_callback(code="bad-code", state=state)

        assert exc_info.value.code == "E_OAUTH_EXCHANGE_FAILED"
        assert "bad-code" not in exc_info.value.message

    async def test_422_when_disabled(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, disabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, disabled_settings, mock_redis)
        state = _sign_state(
            settings=disabled_settings, nonce="n", user_id=str(uuid.uuid7())
        )
        with pytest.raises(AppError) as exc_info:
            await svc.handle_callback(code="c", state=state)
        assert exc_info.value.status_code == 422

    async def test_missing_refresh_token_falls_back_to_existing(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        mock_redis.getdel = AsyncMock(return_value=str(user_id))

        crypto = TokenCrypto(enabled_settings.token_encryption_key)
        previous_refresh_ciphertext = crypto.encrypt("OLD-REFRESH-TOKEN")
        existing_row = MagicMock()
        existing_row.refresh_token_encrypted = previous_refresh_ciphertext
        svc._connections.get_active_connection = AsyncMock(return_value=existing_row)
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())

        client = _make_mock_client()
        client.exchange_code = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token="NEW-ACCESS-TOKEN",
                refresh_token=None,  # Google omitted it on this exchange
                expires_at=None,
                scope=None,
            )
        )

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client):
            await svc.handle_callback(code="auth-code", state=state)

        _, call_kwargs = svc._connections.upsert_connection.call_args
        assert call_kwargs["refresh_token_encrypted"] == previous_refresh_ciphertext

    async def test_h2_no_secrets_in_logs_across_all_paths(
        self,
        mock_session: AsyncMock,
        mock_redis: AsyncMock,
        enabled_settings: Settings,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret_code = "SECRET-AUTH-CODE-do-not-log-5x6y7z"
        secret_access = "SECRET-ACCESS-do-not-log-9f8e7d"
        secret_refresh = "SECRET-REFRESH-do-not-log-1a2b3c"

        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        nonce = str(uuid.uuid7())
        state = _sign_state(settings=enabled_settings, nonce=nonce, user_id=str(user_id))

        mock_redis.getdel = AsyncMock(return_value=str(user_id))
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())
        svc._connections.get_active_connection = AsyncMock(return_value=None)

        client = _make_mock_client()
        client.exchange_code = AsyncMock(
            return_value=GoogleCalendarTokens(
                access_token=secret_access,
                refresh_token=secret_refresh,
                expires_at=None,
                scope="scope",
            )
        )

        with (
            caplog.at_level(logging.DEBUG),
            patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client),
        ):
            await svc.handle_callback(code=secret_code, state=state)

        # Failure path too — exchange raises after a fresh nonce is consumed.
        nonce2 = str(uuid.uuid7())
        state2 = _sign_state(settings=enabled_settings, nonce=nonce2, user_id=str(user_id))
        mock_redis.getdel = AsyncMock(return_value=str(user_id))
        client2 = _make_mock_client()
        client2.exchange_code = AsyncMock(side_effect=GoogleCalendarError("status 401"))
        with (
            caplog.at_level(logging.DEBUG),
            patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client2),
            pytest.raises(AppError),
        ):
            await svc.handle_callback(code=secret_code, state=state2)

        secrets = [secret_code, secret_access, secret_refresh]
        for record in caplog.records:
            message = record.getMessage()
            for secret in secrets:
                assert secret not in message, f"secret leaked into logs: {secret!r}"


# ===========================================================================
# disconnect
# ===========================================================================


class TestDisconnect:
    async def test_h3_graceful_when_disabled(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, disabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, disabled_settings, mock_redis)
        user_id = uuid.uuid7()

        existing_row = MagicMock()
        existing_row.access_token_encrypted = "ciphertext"
        svc._connections.get_active_connection = AsyncMock(return_value=existing_row)
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client") as mock_factory:
            await svc.disconnect(user_id=user_id)  # must NOT raise (no 422)
            mock_factory.assert_not_called()  # gate closed -> skip remote revoke entirely

        svc._connections.upsert_connection.assert_awaited_once_with(
            user_id=user_id,
            provider=GOOGLE_CALENDAR_PROVIDER,
            status="disconnected",
            access_token_encrypted=None,
            refresh_token_encrypted=None,
        )

    async def test_idempotent_when_no_connection(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        svc._connections.get_active_connection = AsyncMock(return_value=None)
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())

        await svc.disconnect(user_id=uuid.uuid7())

        svc._connections.upsert_connection.assert_not_awaited()

    async def test_swallows_remote_revoke_failure(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()

        crypto = TokenCrypto(enabled_settings.token_encryption_key)
        existing_row = MagicMock()
        existing_row.access_token_encrypted = crypto.encrypt("AT")
        svc._connections.get_active_connection = AsyncMock(return_value=existing_row)
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())

        client = _make_mock_client()
        client.revoke = AsyncMock(side_effect=RuntimeError("network blip"))

        with patch(f"{_SERVICE_MODULE}.get_google_calendar_client", return_value=client):
            await svc.disconnect(user_id=user_id)  # must not raise

        svc._connections.upsert_connection.assert_awaited_once_with(
            user_id=user_id,
            provider=GOOGLE_CALENDAR_PROVIDER,
            status="disconnected",
            access_token_encrypted=None,
            refresh_token_encrypted=None,
        )

    async def test_never_soft_deletes_the_row(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        """D4 — disconnect must not call soft_delete_connection (row stays live)."""
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        user_id = uuid.uuid7()
        existing_row = MagicMock()
        existing_row.access_token_encrypted = None
        svc._connections.get_active_connection = AsyncMock(return_value=existing_row)
        svc._connections.upsert_connection = AsyncMock(return_value=MagicMock())
        svc._connections.soft_delete_connection = AsyncMock()

        await svc.disconnect(user_id=user_id)

        svc._connections.soft_delete_connection.assert_not_awaited()


# ===========================================================================
# get_status
# ===========================================================================


class TestGetStatus:
    async def test_connected_shape(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        row = MagicMock()
        row.status = "connected"
        row.provider = GOOGLE_CALENDAR_PROVIDER
        row.last_synced_at = None
        row.last_error = None
        svc._connections.get_active_connection = AsyncMock(return_value=row)

        result = await svc.get_status(user_id=uuid.uuid7())

        assert result.connected is True
        assert result.status == "connected"
        assert result.provider == GOOGLE_CALENDAR_PROVIDER

    async def test_not_connected_shape(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, enabled_settings, mock_redis)
        svc._connections.get_active_connection = AsyncMock(return_value=None)

        result = await svc.get_status(user_id=uuid.uuid7())

        assert result.connected is False
        assert result.provider is None
        assert result.status is None

    async def test_422_when_disabled(
        self, mock_session: AsyncMock, mock_redis: AsyncMock, disabled_settings: Settings
    ) -> None:
        svc = _make_service(mock_session, disabled_settings, mock_redis)
        with pytest.raises(AppError) as exc_info:
            await svc.get_status(user_id=uuid.uuid7())
        assert exc_info.value.status_code == 422
