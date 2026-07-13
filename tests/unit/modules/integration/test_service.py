"""Unit tests for IntegrationService — EPIC-24, STORY-075.

Test inventory
--------------
 1.  test_list_merges_adapter_catalog_with_rows  — list() joins adapter catalog + stored rows.
 2.  test_list_no_rows_returns_disconnected      — list() with no stored rows uses adapter defaults.
 3.  test_get_returns_card_for_known_kind        — get() returns IntegrationCard for known kind.
 4.  test_get_raises_404_for_unknown_kind        — get() raises AppError(404) for unknown kind.
 5.  test_connect_creates_row_when_absent        — connect() calls repo.create when no row exists.
 6.  test_connect_uses_existing_row              — connect() reuses existing row; no new create.
 7.  test_disconnect_raises_404_when_no_row      — disconnect() raises AppError(404) when row=None.
 8.  test_disconnect_soft_deletes_row            — repo.soft_delete called after adapter.disconnect.
 9.  test_patch_config_raises_404_when_not_connected — patch_config() raises 404; no row.
10.  test_patch_config_delegates_to_adapter      — patch_config() calls adapter.update_config.
11.  test_notify_skips_when_row_missing          — notify() silently skips; no row in workspace.
12.  test_notify_skips_when_status_not_connected — notify() skips when status != 'connected'.
13.  test_notify_calls_adapter_when_connected    — notify() calls adapter.notify when connected.
14.  test_notify_skips_unknown_kind              — notify() silently skips unknown kind.
15.  test_complete_slack_oauth_valid_state       — valid state → 'connected', team name stored.
16.  test_complete_slack_oauth_invalid_state     — bad HMAC → AppError(400, E_OAUTH_STATE_INVALID).
17.  test_complete_slack_oauth_expired_nonce     — used nonce → AppError(400, STATE_EXPIRED).
18.  test_complete_slack_oauth_slack_error       — SlackAPIError → AppError(400) OAUTH_FAILED.
19.  test_complete_slack_oauth_not_configured    — disabled → AppError(422, E_NOT_AVAILABLE).
20.  test_complete_slack_oauth_updates_existing_row — existing row → repo.update called.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.security import sign_oauth_state
from app.modules.integration.models import WorkspaceIntegration
from app.modules.integration.repository import IntegrationRepository
from app.modules.integration.schemas import (
    ConfigPatchRequest,
    ConfigResponse,
    ConnectResponse,
    IntegrationCard,
    IntegrationListResponse,
)
from app.modules.integration.service import IntegrationService
from cryptography.fernet import Fernet

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_TEST_FERNET_KEY = Fernet.generate_key().decode()
_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_USER_ID = uuid.uuid7()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "TOKEN_ENCRYPTION_KEY": _TEST_FERNET_KEY,
        "JWT_SECRET": "test-jwt-secret",
        "FRONTEND_URL": "http://localhost:3000",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_row(
    *,
    kind: str = "slack",
    status: str = "connected",
    access_token_encrypted: str | None = None,
    external_account_name: str | None = "TestTeam",
    config: dict[str, Any] | None = None,
) -> MagicMock:
    row = MagicMock(spec=WorkspaceIntegration)
    row.id = uuid.uuid7()
    row.workspace_id = _WS_ID
    row.organization_id = _ORG_ID
    row.kind = kind
    row.status = status
    row.access_token_encrypted = access_token_encrypted
    row.refresh_token_encrypted = None
    row.scopes = None
    row.external_account_id = None
    row.external_account_name = external_account_name
    row.config = config or {}
    return row


def _make_service(
    *,
    settings: Settings | None = None,
    repo: AsyncMock | None = None,
) -> IntegrationService:
    session = AsyncMock()
    _settings = settings or _make_settings()
    svc = IntegrationService(session, settings=_settings)
    if repo is not None:
        svc._repo = repo
    return svc


def _make_mock_repo(
    *,
    rows: list[MagicMock] | None = None,
    row: MagicMock | None = None,
) -> AsyncMock:
    mock_repo = AsyncMock(spec=IntegrationRepository)
    mock_repo.list_for_workspace = AsyncMock(return_value=rows or [])
    mock_repo.get_by_kind = AsyncMock(return_value=row)
    new_row = _make_row()
    mock_repo.create = AsyncMock(return_value=new_row)
    mock_repo.update = AsyncMock(return_value=row or new_row)
    mock_repo.soft_delete = AsyncMock(return_value=None)
    return mock_repo


def _make_adapter_mock(kind: str = "slack", *, live_status: str | None = None) -> MagicMock:
    adapter = MagicMock()
    adapter.kind = kind
    adapter.display = {
        "name": kind.title(),
        "description": f"{kind} integration",
        "category": "messaging",
        "connectable": True,
        "degraded": False,
    }
    adapter.connect = AsyncMock(
        return_value=ConnectResponse(auth_url="http://slack.com/auth", status="disconnected")
    )
    adapter.disconnect = AsyncMock(return_value=None)
    adapter.config = AsyncMock(return_value={})
    adapter.update_config = AsyncMock(return_value={"channel_map": {}})
    adapter.notify = AsyncMock(return_value=None)
    # Default: no live-status override (falls back to row/default_status) —
    # mirrors Adapter.live_status()'s default of None.
    adapter.live_status = AsyncMock(return_value=live_status)
    return adapter


# ===========================================================================
# list()
# ===========================================================================


class TestIntegrationServiceList:
    @pytest.mark.asyncio
    async def test_list_merges_adapter_catalog_with_rows(self) -> None:
        slack_row = _make_row(kind="slack", status="connected", external_account_name="MyTeam")
        repo = _make_mock_repo(rows=[slack_row])
        svc = _make_service(repo=repo)

        mock_slack_adapter = _make_adapter_mock("slack")
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"slack": mock_slack_adapter},
            clear=True,
        ):
            result = await svc.list(_WS_ID, _ORG_ID, _USER_ID)

        assert isinstance(result, IntegrationListResponse)
        assert len(result.items) == 1
        card = result.items[0]
        assert card.kind == "slack"
        assert card.status == "connected"
        assert card.external_account_name == "MyTeam"

    @pytest.mark.asyncio
    async def test_list_no_rows_returns_disconnected(self) -> None:
        repo = _make_mock_repo(rows=[])
        svc = _make_service(repo=repo)

        mock_slack_adapter = _make_adapter_mock("slack")
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"slack": mock_slack_adapter},
            clear=True,
        ):
            result = await svc.list(_WS_ID, _ORG_ID, _USER_ID)

        assert result.items[0].status == "disconnected"
        assert result.items[0].external_account_name is None

    @pytest.mark.asyncio
    async def test_list_stripe_status_reflects_live_status_connected(self) -> None:
        """Stripe card status reflects live_status() when the org is paid."""
        repo = _make_mock_repo(rows=[])
        svc = _make_service(repo=repo)

        mock_stripe_adapter = _make_adapter_mock("stripe", live_status="connected")
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"stripe": mock_stripe_adapter},
            clear=True,
        ):
            result = await svc.list(_WS_ID, _ORG_ID, _USER_ID)

        assert result.items[0].status == "connected"
        mock_stripe_adapter.live_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_list_google_status_reflects_live_status_connected(self) -> None:
        """Google card status reflects live_status() when the user is connected."""
        repo = _make_mock_repo(rows=[])
        svc = _make_service(repo=repo)

        mock_google_adapter = _make_adapter_mock("google", live_status="connected")
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"google": mock_google_adapter},
            clear=True,
        ):
            result = await svc.list(_WS_ID, _ORG_ID, _USER_ID)

        assert result.items[0].status == "connected"

    @pytest.mark.asyncio
    async def test_list_slack_uses_row_status_no_live_override(self) -> None:
        """Slack has no live_status() override; card status still comes from the row."""
        slack_row = _make_row(kind="slack", status="connected")
        repo = _make_mock_repo(rows=[slack_row])
        svc = _make_service(repo=repo)

        mock_slack_adapter = _make_adapter_mock("slack", live_status=None)
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"slack": mock_slack_adapter},
            clear=True,
        ):
            result = await svc.list(_WS_ID, _ORG_ID, _USER_ID)

        assert result.items[0].status == "connected"


# ===========================================================================
# get()
# ===========================================================================


class TestIntegrationServiceGet:
    @pytest.mark.asyncio
    async def test_get_returns_card_for_known_kind(self) -> None:
        slack_row = _make_row(kind="slack", status="connected")
        repo = _make_mock_repo(row=slack_row)
        svc = _make_service(repo=repo)

        mock_slack_adapter = _make_adapter_mock("slack")
        with patch.dict(
            "app.modules.integration.adapters.registry.ADAPTERS",
            {"slack": mock_slack_adapter},
            clear=True,
        ), patch(
            "app.modules.integration.service.get_adapter",
            return_value=mock_slack_adapter,
        ):
            card = await svc.get(_WS_ID, _ORG_ID, "slack", user_id=_USER_ID)

        assert isinstance(card, IntegrationCard)
        assert card.kind == "slack"
        assert card.status == "connected"

    @pytest.mark.asyncio
    async def test_get_raises_404_for_unknown_kind(self) -> None:
        repo = _make_mock_repo()
        svc = _make_service(repo=repo)

        # get_adapter is not patched so it uses the real registry
        with pytest.raises(AppError) as exc_info:
            await svc.get(_WS_ID, _ORG_ID, "nonexistent_provider")
        assert exc_info.value.status_code == 404


# ===========================================================================
# connect()
# ===========================================================================


class TestIntegrationServiceConnect:
    @pytest.mark.asyncio
    async def test_connect_creates_row_when_absent(self) -> None:
        repo = _make_mock_repo(row=None)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.connect(_WS_ID, _ORG_ID, "slack", installed_by=_USER_ID)

        repo.create.assert_awaited_once()
        create_kwargs = repo.create.call_args.kwargs
        assert create_kwargs["kind"] == "slack"
        assert create_kwargs["status"] == "disconnected"
        assert create_kwargs["installed_by"] == _USER_ID

    @pytest.mark.asyncio
    async def test_connect_uses_existing_row(self) -> None:
        existing_row = _make_row(kind="slack", status="disconnected")
        repo = _make_mock_repo(row=existing_row)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.connect(_WS_ID, _ORG_ID, "slack")

        # create() must NOT be called when a row already exists
        repo.create.assert_not_awaited()
        mock_adapter.connect.assert_awaited_once()


# ===========================================================================
# disconnect()
# ===========================================================================


class TestIntegrationServiceDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_raises_404_when_no_row(self) -> None:
        repo = _make_mock_repo(row=None)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ), pytest.raises(AppError) as exc_info:
            await svc.disconnect(_WS_ID, _ORG_ID, "slack")

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "E_INTEGRATION_NOT_CONNECTED"

    @pytest.mark.asyncio
    async def test_disconnect_soft_deletes_row(self) -> None:
        existing_row = _make_row(kind="slack", status="connected")
        repo = _make_mock_repo(row=existing_row)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.disconnect(_WS_ID, _ORG_ID, "slack")

        mock_adapter.disconnect.assert_awaited_once()
        repo.soft_delete.assert_awaited_once_with(existing_row)


# ===========================================================================
# patch_config()
# ===========================================================================


class TestIntegrationServicePatchConfig:
    @pytest.mark.asyncio
    async def test_patch_config_raises_404_when_not_connected(self) -> None:
        repo = _make_mock_repo(row=None)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ), pytest.raises(AppError) as exc_info:
            await svc.patch_config(_WS_ID, _ORG_ID, "slack", ConfigPatchRequest())

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "E_INTEGRATION_NOT_CONNECTED"

    @pytest.mark.asyncio
    async def test_patch_config_delegates_to_adapter(self) -> None:
        existing_row = _make_row(kind="slack", status="connected")
        repo = _make_mock_repo(row=existing_row)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        mock_adapter.update_config = AsyncMock(
            return_value={"channel_map": {"deal.won": {"channel_id": "C1"}}}
        )
        patch_req = ConfigPatchRequest(
            channel_map={"deal.won": {"channel_id": "C1"}}
        )

        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            result = await svc.patch_config(_WS_ID, _ORG_ID, "slack", patch_req)

        assert isinstance(result, ConfigResponse)
        assert result.kind == "slack"
        mock_adapter.update_config.assert_awaited_once()


# ===========================================================================
# notify()
# ===========================================================================


class TestIntegrationServiceNotify:
    @pytest.mark.asyncio
    async def test_notify_skips_when_row_missing(self) -> None:
        repo = _make_mock_repo(row=None)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.notify(_WS_ID, _ORG_ID, "slack", "deal.won", {})

        mock_adapter.notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_notify_skips_when_status_not_connected(self) -> None:
        row = _make_row(kind="slack", status="disconnected")
        repo = _make_mock_repo(row=row)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.notify(_WS_ID, _ORG_ID, "slack", "deal.won", {})

        mock_adapter.notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_notify_calls_adapter_when_connected(self) -> None:
        row = _make_row(kind="slack", status="connected")
        repo = _make_mock_repo(row=row)
        svc = _make_service(repo=repo)

        mock_adapter = _make_adapter_mock("slack")
        with patch(
            "app.modules.integration.service.get_adapter", return_value=mock_adapter
        ):
            await svc.notify(_WS_ID, _ORG_ID, "slack", "deal.won", {"deal_name": "Acme"})

        mock_adapter.notify.assert_awaited_once()
        call_args = mock_adapter.notify.call_args
        assert call_args.args[1] == "deal.won"
        assert call_args.args[2]["deal_name"] == "Acme"

    @pytest.mark.asyncio
    async def test_notify_skips_unknown_kind(self) -> None:
        repo = _make_mock_repo(row=None)
        svc = _make_service(repo=repo)
        # notify must silently skip unknown kinds (no AppError raised)
        await svc.notify(_WS_ID, _ORG_ID, "nonexistent_provider", "deal.won", {})


# ===========================================================================
# complete_slack_oauth()
# ===========================================================================


class TestCompleteSlackOauth:
    def _make_settings_with_slack(self) -> Settings:
        return _make_settings(
            SLACK_CLIENT_ID="client-id",
            SLACK_CLIENT_SECRET="client-secret",
            SLACK_OAUTH_REDIRECT_URI="http://localhost/callback",
            FRONTEND_URL="http://localhost:3000",
        )

    def _make_valid_state(self, settings: Settings) -> str:
        return sign_oauth_state(
            {
                "nonce": str(uuid.uuid7()),
                "provider": "slack",
                "workspace_id": str(_WS_ID),
                "organization_id": str(_ORG_ID),
            },
            secret=settings.jwt_secret,
        )

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_valid_state(self) -> None:
        settings = self._make_settings_with_slack()
        state = self._make_valid_state(settings)

        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=1)

        token_response = {
            "ok": True,
            "access_token": "xoxb-real-token",
            "team": {"id": "T123", "name": "TestTeam"},
            "scope": "chat:write",
        }
        mock_slack = AsyncMock()
        mock_slack.exchange_code = AsyncMock(return_value=token_response)

        repo = _make_mock_repo(row=None)
        svc = _make_service(settings=settings, repo=repo)

        with (
            patch("app.core.redis.get_redis", return_value=mock_redis),
            patch(
                "app.integrations.slack_client.SlackClient", return_value=mock_slack
            ),
        ):
            redirect = await svc.complete_slack_oauth(code="auth-code", state=state)

        assert "settings/integrations?slack=connected" in redirect
        repo.create.assert_awaited_once()
        create_kwargs = repo.create.call_args.kwargs
        assert create_kwargs["status"] == "connected"
        assert create_kwargs["external_account_name"] == "TestTeam"
        assert create_kwargs["external_account_id"] == "T123"
        # Token must be encrypted; raw token must not appear in the stored value
        stored_encrypted = create_kwargs["access_token_encrypted"]
        assert stored_encrypted is not None
        assert "xoxb-real-token" not in stored_encrypted

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_invalid_state(self) -> None:
        settings = self._make_settings_with_slack()
        repo = _make_mock_repo(row=None)
        svc = _make_service(settings=settings, repo=repo)

        with pytest.raises(AppError) as exc_info:
            await svc.complete_slack_oauth(code="code", state="forged.invalidsig")

        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "E_OAUTH_STATE_INVALID"

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_expired_nonce(self) -> None:
        settings = self._make_settings_with_slack()
        state = self._make_valid_state(settings)

        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=0)  # nonce already consumed

        repo = _make_mock_repo(row=None)
        svc = _make_service(settings=settings, repo=repo)

        with (
            patch("app.core.redis.get_redis", return_value=mock_redis),
            pytest.raises(AppError) as exc_info,
        ):
            await svc.complete_slack_oauth(code="code", state=state)

        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "E_OAUTH_STATE_EXPIRED"

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_slack_error(self) -> None:
        from app.integrations.slack_client import SlackAPIError

        settings = self._make_settings_with_slack()
        state = self._make_valid_state(settings)

        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=1)

        mock_slack = AsyncMock()
        mock_slack.exchange_code = AsyncMock(
            side_effect=SlackAPIError("invalid_code")
        )

        repo = _make_mock_repo(row=None)
        svc = _make_service(settings=settings, repo=repo)

        with (
            patch("app.core.redis.get_redis", return_value=mock_redis),
            patch(
                "app.integrations.slack_client.SlackClient", return_value=mock_slack
            ),
            pytest.raises(AppError) as exc_info,
        ):
            await svc.complete_slack_oauth(code="bad-code", state=state)

        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "E_SLACK_OAUTH_FAILED"

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_not_configured(self) -> None:
        # slack_enabled=False because no SLACK_CLIENT_ID/SECRET
        settings = _make_settings()  # no slack creds
        state = self._make_valid_state(settings)

        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=1)

        repo = _make_mock_repo(row=None)
        svc = _make_service(settings=settings, repo=repo)

        with (
            patch("app.core.redis.get_redis", return_value=mock_redis),
            pytest.raises(AppError) as exc_info,
        ):
            await svc.complete_slack_oauth(code="code", state=state)

        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_complete_slack_oauth_updates_existing_row(self) -> None:
        settings = self._make_settings_with_slack()
        state = self._make_valid_state(settings)

        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=1)

        token_response = {
            "ok": True,
            "access_token": "xoxb-new-token",
            "team": {"id": "T456", "name": "NewTeam"},
            "scope": "chat:write",
        }
        mock_slack = AsyncMock()
        mock_slack.exchange_code = AsyncMock(return_value=token_response)

        existing_row = _make_row(kind="slack", status="disconnected")
        repo = _make_mock_repo(row=existing_row)
        svc = _make_service(settings=settings, repo=repo)

        with (
            patch("app.core.redis.get_redis", return_value=mock_redis),
            patch(
                "app.integrations.slack_client.SlackClient", return_value=mock_slack
            ),
        ):
            redirect = await svc.complete_slack_oauth(code="auth-code", state=state)

        assert "settings/integrations?slack=connected" in redirect
        # create() must NOT be called; update() must be called on existing row
        repo.create.assert_not_awaited()
        repo.update.assert_awaited_once()
        update_kwargs = repo.update.call_args.kwargs
        assert update_kwargs.get("status") == "connected"
        assert update_kwargs.get("external_account_name") == "NewTeam"
