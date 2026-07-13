"""Unit tests for EPIC-24 integration adapters — STORY-075.

Test inventory
--------------
SlackAdapter
 1.  test_slack_connect_raises_422_when_disabled    — raises E_NOT_AVAILABLE when disabled.
 2.  test_slack_connect_returns_auth_url            — returns auth_url when enabled.
 3.  test_slack_connect_stores_nonce_in_redis       — nonce key stored in Redis with TTL.
 4.  test_slack_disconnect_clears_creds             — repo.update called with all creds=None.
 5.  test_slack_disconnect_swallows_revoke_error    — revoke failure swallowed; creds cleared.
 6.  test_slack_disconnect_no_op_when_row_none      — returns immediately when row is None.
 7.  test_slack_config_returns_dict                 — config returns row.config dict.
 8.  test_slack_config_empty_when_no_row            — config returns {} when row is None.
 9.  test_slack_update_config_rejects_bad_kind      — raises E_VALIDATION (422) on bad key.
10.  test_slack_update_config_merges_valid_keys     — valid channel_map merged into config.
11.  test_slack_update_config_merges_generic_config — patch.config shallow-merged first.
12.  test_slack_notify_noop_when_no_channel_mapped  — returns silently when event unmapped.
13.  test_slack_notify_posts_via_deliver_workspace  — calls deliver_workspace correctly.
14.  test_slack_notify_never_raises_on_error        — catches deliver error and returns.
15.  test_slack_notify_noop_when_no_token           — logs warning and returns; no token.

StripeAdapter
16.  test_stripe_connect_raises_422                 — connect raises E_NOT_AVAILABLE (422).
17.  test_stripe_disconnect_raises_422              — disconnect raises E_NOT_AVAILABLE (422).
18.  test_stripe_update_config_raises_422           — update_config raises E_NOT_AVAILABLE.
19.  test_stripe_config_returns_free_plan_when_org_has_no_plan — config plan='free' fallback.
27.  test_stripe_config_returns_real_paid_plan       — config returns the org's real plan_id.
28.  test_stripe_live_status_connected_for_paid_plan — silver/gold plan → 'connected'.
29.  test_stripe_live_status_disconnected_for_free_or_none_plan — free/None → 'disconnected'.

GoogleAdapter
20.  test_google_connect_raises_422                 — connect raises E_NOT_AVAILABLE (422).
21.  test_google_disconnect_raises_422              — disconnect raises E_NOT_AVAILABLE (422).
22.  test_google_update_config_raises_422           — update_config raises E_NOT_AVAILABLE.
23.  test_google_config_raises_422                  — config raises E_NOT_AVAILABLE (422).
24.  test_google_default_status_disconnected        — default_status is 'disconnected'.
25.  test_google_notify_is_noop                     — notify returns without raising.
26.  test_stripe_notify_is_noop                     — notify returns without raising.
30.  test_google_live_status_none_when_no_user       — user_id=None → None (fallback).
31.  test_google_live_status_connected_when_active_connection — active conn → 'connected'.
32.  test_google_live_status_disconnected_when_no_active_connection — none → 'disconnected'.
33.  test_google_live_status_none_when_calendar_not_configured — 422 gate → None (fallback).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.integrations.token_crypto import TokenCrypto
from app.modules.calendar.schemas import CalendarStatusResponse
from app.modules.integration.adapters.base import AdapterContext
from app.modules.integration.adapters.google import GoogleAdapter
from app.modules.integration.adapters.slack import SlackAdapter
from app.modules.integration.adapters.stripe import StripeAdapter
from app.modules.integration.events import DEAL_LOST, DEAL_STAGE_CHANGED, DEAL_WON
from app.modules.integration.models import WorkspaceIntegration
from app.modules.integration.repository import IntegrationRepository
from app.modules.integration.schemas import ConfigPatchRequest
from cryptography.fernet import Fernet

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

_TEST_FERNET_KEY = Fernet.generate_key().decode()
_ORG_ID = uuid.uuid7()
_WS_ID = uuid.uuid7()
_ORG_SVC = "app.modules.organization.service.OrganizationService"
_SUB_SVC = "app.modules.subscription.service.SubscriptionService"
_CAL_SVC = "app.modules.calendar.service.CalendarService"


def _fake_billing_summary(*, plan_id, price_cents, cycle, invoices=()):
    """Minimal stand-in for SubscriptionService.get_billing_summary()."""
    return SimpleNamespace(
        plan=SimpleNamespace(plan_id=plan_id, price_cents=price_cents, cycle=cycle),
        invoices=list(invoices),
    )


def _make_settings(*, slack_enabled: bool = False) -> Settings:
    if slack_enabled:
        return Settings(
            SLACK_CLIENT_ID="test-client-id",
            SLACK_CLIENT_SECRET="test-client-secret",
            SLACK_OAUTH_REDIRECT_URI="http://localhost:8000/slack/callback",
            TOKEN_ENCRYPTION_KEY=_TEST_FERNET_KEY,
            JWT_SECRET="test-jwt-secret",
        )
    return Settings(TOKEN_ENCRYPTION_KEY=_TEST_FERNET_KEY)


def _make_row(
    *,
    status: str = "connected",
    access_token_encrypted: str | None = None,
    config: dict[str, Any] | None = None,
) -> MagicMock:
    row = MagicMock(spec=WorkspaceIntegration)
    row.id = uuid.uuid7()
    row.workspace_id = _WS_ID
    row.organization_id = _ORG_ID
    row.status = status
    row.access_token_encrypted = access_token_encrypted
    row.refresh_token_encrypted = None
    row.scopes = None
    row.external_account_id = None
    row.external_account_name = None
    row.config = config or {}
    return row


def _make_ctx(
    *,
    settings: Settings | None = None,
    row: WorkspaceIntegration | None = None,
    crypto: TokenCrypto | None = None,
    session: AsyncMock | None = None,
    user_id: uuid.UUID | None = None,
) -> AdapterContext:
    _session = session if session is not None else AsyncMock()
    repo = AsyncMock(spec=IntegrationRepository)
    repo.update = AsyncMock(return_value=row)
    _settings = settings or _make_settings()
    _crypto = crypto or TokenCrypto(_TEST_FERNET_KEY)
    return AdapterContext(
        session=_session,
        workspace_id=_WS_ID,
        organization_id=_ORG_ID,
        repository=repo,
        crypto=_crypto,
        row=row,
        settings=_settings,
        user_id=user_id,
    )


# ===========================================================================
# SlackAdapter
# ===========================================================================


class TestSlackAdapterConnect:
    @pytest.mark.asyncio
    async def test_slack_connect_raises_422_when_disabled(self) -> None:
        adapter = SlackAdapter()
        ctx = _make_ctx(settings=_make_settings(slack_enabled=False), row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.connect(ctx)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_slack_connect_returns_auth_url(self) -> None:
        adapter = SlackAdapter()
        settings = _make_settings(slack_enabled=True)
        ctx = _make_ctx(settings=settings, row=_make_row())
        mock_redis = AsyncMock()
        mock_redis.set = AsyncMock(return_value=True)
        with patch("app.modules.integration.adapters.slack.get_redis", return_value=mock_redis):
            result = await adapter.connect(ctx)
        assert result.auth_url is not None
        assert "slack.com/oauth/v2/authorize" in result.auth_url
        assert "test-client-id" in result.auth_url
        assert result.status == "disconnected"

    @pytest.mark.asyncio
    async def test_slack_connect_stores_nonce_in_redis(self) -> None:
        adapter = SlackAdapter()
        settings = _make_settings(slack_enabled=True)
        ctx = _make_ctx(settings=settings, row=_make_row())
        mock_redis = AsyncMock()
        mock_redis.set = AsyncMock(return_value=True)
        with patch("app.modules.integration.adapters.slack.get_redis", return_value=mock_redis):
            await adapter.connect(ctx)
        mock_redis.set.assert_called_once()
        # The key must be in the oauth:state: namespace
        call_args = mock_redis.set.call_args
        key = call_args.args[0] if call_args.args else call_args.kwargs.get("name", "")
        assert "oauth:state:" in str(key)


class TestSlackAdapterDisconnect:
    @pytest.mark.asyncio
    async def test_slack_disconnect_clears_creds(self) -> None:
        adapter = SlackAdapter()
        crypto = TokenCrypto(_TEST_FERNET_KEY)
        encrypted = crypto.encrypt("xoxb-real-token")
        row = _make_row(status="connected", access_token_encrypted=encrypted)
        ctx = _make_ctx(row=row, crypto=crypto)

        mock_slack = AsyncMock()
        mock_slack.revoke = AsyncMock(return_value=None)
        with patch("app.modules.integration.adapters.slack.SlackClient", return_value=mock_slack):
            await adapter.disconnect(ctx)

        ctx.repository.update.assert_awaited_once_with(
            row,
            access_token_encrypted=None,
            refresh_token_encrypted=None,
            scopes=None,
            external_account_id=None,
            external_account_name=None,
            status="disconnected",
        )

    @pytest.mark.asyncio
    async def test_slack_disconnect_swallows_revoke_error(self) -> None:
        adapter = SlackAdapter()
        crypto = TokenCrypto(_TEST_FERNET_KEY)
        encrypted = crypto.encrypt("xoxb-real-token")
        row = _make_row(status="connected", access_token_encrypted=encrypted)
        ctx = _make_ctx(row=row, crypto=crypto)

        mock_slack = AsyncMock()
        mock_slack.revoke = AsyncMock(side_effect=Exception("Slack API error"))
        with patch("app.modules.integration.adapters.slack.SlackClient", return_value=mock_slack):
            # Must not raise
            await adapter.disconnect(ctx)

        # Credentials still cleared despite revoke failure
        ctx.repository.update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_slack_disconnect_no_op_when_row_none(self) -> None:
        adapter = SlackAdapter()
        ctx = _make_ctx(row=None)
        # Should return immediately without error
        await adapter.disconnect(ctx)
        ctx.repository.update.assert_not_awaited()


class TestSlackAdapterConfig:
    @pytest.mark.asyncio
    async def test_slack_config_returns_dict(self) -> None:
        adapter = SlackAdapter()
        stored_config = {"channel_map": {DEAL_WON: {"channel_id": "C123"}}}
        row = _make_row(config=stored_config)
        ctx = _make_ctx(row=row)
        result = await adapter.config(ctx)
        assert result == stored_config

    @pytest.mark.asyncio
    async def test_slack_config_empty_when_no_row(self) -> None:
        adapter = SlackAdapter()
        ctx = _make_ctx(row=None)
        result = await adapter.config(ctx)
        assert result == {}


class TestSlackAdapterUpdateConfig:
    @pytest.mark.asyncio
    async def test_slack_update_config_rejects_bad_kind(self) -> None:
        adapter = SlackAdapter()
        row = _make_row(config={})
        ctx = _make_ctx(row=row)
        patch_req = ConfigPatchRequest(
            channel_map={"deal.unknown_event": {"channel_id": "C123"}}
        )
        with pytest.raises(AppError) as exc_info:
            await adapter.update_config(ctx, patch_req)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_VALIDATION"

    @pytest.mark.asyncio
    async def test_slack_update_config_merges_valid_keys(self) -> None:
        adapter = SlackAdapter()
        row = _make_row(config={})
        ctx = _make_ctx(row=row)
        channel_entry = {"channel_id": "C123", "channel_name": "#deals"}
        patch_req = ConfigPatchRequest(channel_map={DEAL_STAGE_CHANGED: channel_entry})
        result = await adapter.update_config(ctx, patch_req)
        assert result["channel_map"][DEAL_STAGE_CHANGED] == channel_entry
        ctx.repository.update.assert_awaited_once_with(row, config=result)

    @pytest.mark.asyncio
    async def test_slack_update_config_merges_generic_config(self) -> None:
        adapter = SlackAdapter()
        row = _make_row(config={"some_key": "old_value"})
        ctx = _make_ctx(row=row)
        patch_req = ConfigPatchRequest(config={"some_key": "new_value", "extra": "data"})
        result = await adapter.update_config(ctx, patch_req)
        assert result["some_key"] == "new_value"
        assert result["extra"] == "data"

    @pytest.mark.asyncio
    async def test_slack_update_config_all_valid_event_kinds(self) -> None:
        adapter = SlackAdapter()
        row = _make_row(config={})
        ctx = _make_ctx(row=row)
        channel_map = {
            DEAL_STAGE_CHANGED: {"channel_id": "C1"},
            DEAL_WON: {"channel_id": "C2"},
            DEAL_LOST: {"channel_id": "C3"},
        }
        patch_req = ConfigPatchRequest(channel_map=channel_map)
        result = await adapter.update_config(ctx, patch_req)
        assert result["channel_map"][DEAL_WON] == {"channel_id": "C2"}
        assert result["channel_map"][DEAL_LOST] == {"channel_id": "C3"}


class TestSlackAdapterNotify:
    @pytest.mark.asyncio
    async def test_slack_notify_noop_when_no_channel_mapped(self) -> None:
        adapter = SlackAdapter()
        row = _make_row(config={"channel_map": {}})
        ctx = _make_ctx(row=row)
        with patch(
            "app.modules.integration.adapters.slack.deliver_workspace"
        ) as mock_deliver:
            await adapter.notify(ctx, DEAL_WON, {"deal_name": "Test"})
        mock_deliver.assert_not_called()

    @pytest.mark.asyncio
    async def test_slack_notify_posts_via_deliver_workspace(self) -> None:
        adapter = SlackAdapter()
        crypto = TokenCrypto(_TEST_FERNET_KEY)
        encrypted = crypto.encrypt("xoxb-bot-token")
        config = {
            "channel_map": {
                DEAL_WON: {"channel_id": "C0123456789", "channel_name": "#wins"}
            }
        }
        row = _make_row(config=config, access_token_encrypted=encrypted)
        ctx = _make_ctx(row=row, crypto=crypto)

        with patch(
            "app.modules.integration.adapters.slack.deliver_workspace",
            new=AsyncMock(return_value=None),
        ) as mock_deliver:
            await adapter.notify(ctx, DEAL_WON, {"deal_name": "Acme Corp"})

        mock_deliver.assert_awaited_once()
        call_kwargs = mock_deliver.call_args.kwargs
        assert call_kwargs["channel_id"] == "C0123456789"
        assert call_kwargs["event_kind"] == DEAL_WON
        assert call_kwargs["payload"]["deal_name"] == "Acme Corp"
        # bot_token must be the decrypted value, never the ciphertext
        assert call_kwargs["bot_token"] == "xoxb-bot-token"

    @pytest.mark.asyncio
    async def test_slack_notify_never_raises_on_error(self) -> None:
        adapter = SlackAdapter()
        crypto = TokenCrypto(_TEST_FERNET_KEY)
        encrypted = crypto.encrypt("xoxb-bot-token")
        config = {
            "channel_map": {DEAL_STAGE_CHANGED: {"channel_id": "C123"}}
        }
        row = _make_row(config=config, access_token_encrypted=encrypted)
        ctx = _make_ctx(row=row, crypto=crypto)

        with patch(
            "app.modules.integration.adapters.slack.deliver_workspace",
            new=AsyncMock(side_effect=Exception("Slack is down")),
        ):
            # Must not propagate the exception
            await adapter.notify(ctx, DEAL_STAGE_CHANGED, {"deal_name": "Test"})

    @pytest.mark.asyncio
    async def test_slack_notify_noop_when_no_token(self) -> None:
        adapter = SlackAdapter()
        config = {"channel_map": {DEAL_WON: {"channel_id": "C123"}}}
        row = _make_row(config=config, access_token_encrypted=None)
        ctx = _make_ctx(row=row)

        with patch(
            "app.modules.integration.adapters.slack.deliver_workspace"
        ) as mock_deliver:
            await adapter.notify(ctx, DEAL_WON, {"deal_name": "Test"})

        mock_deliver.assert_not_called()

    @pytest.mark.asyncio
    async def test_slack_notify_noop_when_row_is_none(self) -> None:
        adapter = SlackAdapter()
        ctx = _make_ctx(row=None)

        with patch(
            "app.modules.integration.adapters.slack.deliver_workspace"
        ) as mock_deliver:
            await adapter.notify(ctx, DEAL_WON, {"deal_name": "Test"})

        mock_deliver.assert_not_called()


# ===========================================================================
# StripeAdapter
# ===========================================================================


class TestStripeAdapter:
    @pytest.mark.asyncio
    async def test_stripe_connect_raises_422(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.connect(ctx)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_stripe_disconnect_raises_422(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.disconnect(ctx)
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_stripe_update_config_raises_422(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.update_config(ctx, ConfigPatchRequest())
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_stripe_config_all_none_when_org_missing(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        with patch(_ORG_SVC) as MockOrgSvc:
            instance = AsyncMock()
            instance.get_organization = AsyncMock(return_value=None)
            MockOrgSvc.return_value = instance
            result = await adapter.config(ctx)
        assert result == {
            "plan": "free",
            "mrr": None,
            "last_invoice": None,
            "billing_portal_url": None,
        }

    @pytest.mark.asyncio
    async def test_stripe_config_free_plan_has_zero_mrr(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        fake_org = SimpleNamespace(plan_id="free")
        summary = _fake_billing_summary(plan_id="free", price_cents=0, cycle=None)
        with patch(_ORG_SVC) as MockOrgSvc, patch(_SUB_SVC) as MockSubSvc:
            org_inst = AsyncMock()
            org_inst.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = org_inst
            sub_inst = AsyncMock()
            sub_inst.get_billing_summary = AsyncMock(return_value=summary)
            MockSubSvc.return_value = sub_inst
            result = await adapter.config(ctx)
        assert result["plan"] == "free"
        assert result["mrr"] == 0.0
        assert result["last_invoice"] is None

    @pytest.mark.asyncio
    async def test_stripe_config_returns_real_mrr_and_last_invoice(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        fake_org = SimpleNamespace(plan_id="gold")
        invoice = SimpleNamespace(
            amount_cents=4900, issued_at=datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
        )
        summary = _fake_billing_summary(
            plan_id="gold", price_cents=4900, cycle="monthly", invoices=[invoice]
        )
        with patch(_ORG_SVC) as MockOrgSvc, patch(_SUB_SVC) as MockSubSvc:
            org_inst = AsyncMock()
            org_inst.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = org_inst
            sub_inst = AsyncMock()
            sub_inst.get_billing_summary = AsyncMock(return_value=summary)
            MockSubSvc.return_value = sub_inst
            result = await adapter.config(ctx)
        assert result["plan"] == "gold"
        assert result["mrr"] == 49.0
        assert result["last_invoice"].startswith("$49.00")
        assert "2026" in result["last_invoice"]

    @pytest.mark.asyncio
    async def test_stripe_config_yearly_plan_mrr_is_monthly_equivalent(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        fake_org = SimpleNamespace(plan_id="gold")
        # $588/yr -> $49/mo
        summary = _fake_billing_summary(plan_id="gold", price_cents=58800, cycle="yearly")
        with patch(_ORG_SVC) as MockOrgSvc, patch(_SUB_SVC) as MockSubSvc:
            org_inst = AsyncMock()
            org_inst.get_organization = AsyncMock(return_value=fake_org)
            MockOrgSvc.return_value = org_inst
            sub_inst = AsyncMock()
            sub_inst.get_billing_summary = AsyncMock(return_value=summary)
            MockSubSvc.return_value = sub_inst
            result = await adapter.config(ctx)
        assert result["mrr"] == 49.0

    @pytest.mark.asyncio
    async def test_stripe_notify_is_noop(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=_make_row())
        # Must return without raising
        await adapter.notify(ctx, DEAL_WON, {"deal_name": "Test"})


class TestStripeAdapterLiveStatus:
    @pytest.mark.asyncio
    async def test_stripe_live_status_connected_for_paid_plan(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=None)
        for plan in ("silver", "gold"):
            fake_org = SimpleNamespace(plan_id=plan)
            with patch(_ORG_SVC) as MockOrgSvc:
                instance = AsyncMock()
                instance.get_organization = AsyncMock(return_value=fake_org)
                MockOrgSvc.return_value = instance
                result = await adapter.live_status(ctx)
            assert result == "connected", f"plan={plan!r} should be connected"

    @pytest.mark.asyncio
    async def test_stripe_live_status_disconnected_for_free_or_none_plan(self) -> None:
        adapter = StripeAdapter()
        ctx = _make_ctx(row=None)
        for fake_org in (SimpleNamespace(plan_id="free"), None):
            with patch(_ORG_SVC) as MockOrgSvc:
                instance = AsyncMock()
                instance.get_organization = AsyncMock(return_value=fake_org)
                MockOrgSvc.return_value = instance
                result = await adapter.live_status(ctx)
            assert result == "disconnected", f"org={fake_org!r} should be disconnected"


# ===========================================================================
# GoogleAdapter
# ===========================================================================


class TestGoogleAdapter:
    @pytest.mark.asyncio
    async def test_google_connect_raises_422(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.connect(ctx)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "E_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_google_disconnect_raises_422(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.disconnect(ctx)
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_google_update_config_raises_422(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.update_config(ctx, ConfigPatchRequest())
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_google_config_raises_422(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=_make_row())
        with pytest.raises(AppError) as exc_info:
            await adapter.config(ctx)
        assert exc_info.value.status_code == 422

    def test_google_default_status_disconnected(self) -> None:
        adapter = GoogleAdapter()
        assert adapter.display.get("default_status") == "disconnected"
        assert adapter.display["connectable"] is False

    @pytest.mark.asyncio
    async def test_google_notify_is_noop(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=_make_row())
        # Must return without raising
        await adapter.notify(ctx, DEAL_WON, {"deal_name": "Test"})


class TestGoogleAdapterLiveStatus:
    @pytest.mark.asyncio
    async def test_google_live_status_none_when_no_user(self) -> None:
        adapter = GoogleAdapter()
        ctx = _make_ctx(row=None, user_id=None)
        result = await adapter.live_status(ctx)
        assert result is None

    @pytest.mark.asyncio
    async def test_google_live_status_connected_when_active_connection(self) -> None:
        adapter = GoogleAdapter()
        user_id = uuid.uuid7()
        ctx = _make_ctx(row=None, user_id=user_id)
        status_resp = CalendarStatusResponse(connected=True)
        with patch(_CAL_SVC) as MockCalSvc:
            instance = AsyncMock()
            instance.get_status = AsyncMock(return_value=status_resp)
            MockCalSvc.return_value = instance
            result = await adapter.live_status(ctx)
        assert result == "connected"
        instance.get_status.assert_awaited_once_with(user_id=user_id)

    @pytest.mark.asyncio
    async def test_google_live_status_disconnected_when_no_active_connection(self) -> None:
        adapter = GoogleAdapter()
        user_id = uuid.uuid7()
        ctx = _make_ctx(row=None, user_id=user_id)
        status_resp = CalendarStatusResponse(connected=False)
        with patch(_CAL_SVC) as MockCalSvc:
            instance = AsyncMock()
            instance.get_status = AsyncMock(return_value=status_resp)
            MockCalSvc.return_value = instance
            result = await adapter.live_status(ctx)
        assert result == "disconnected"

    @pytest.mark.asyncio
    async def test_google_live_status_none_when_calendar_not_configured(self) -> None:
        adapter = GoogleAdapter()
        user_id = uuid.uuid7()
        ctx = _make_ctx(row=None, user_id=user_id)
        with patch(_CAL_SVC) as MockCalSvc:
            instance = AsyncMock()
            instance.get_status = AsyncMock(
                side_effect=AppError(
                    code="E_NOT_AVAILABLE",
                    message="Google Calendar sync is not configured.",
                    status_code=422,
                )
            )
            MockCalSvc.return_value = instance
            result = await adapter.live_status(ctx)
        assert result is None
