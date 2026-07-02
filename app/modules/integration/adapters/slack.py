"""Slack integration adapter — EPIC-24, STORY-075 (T5).

Implements the OAuth connect flow, token revocation on disconnect, channel-map
configuration, and deal-event notification routing for the Slack integration.

Tokens are NEVER logged.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlencode

from app.core.exceptions import AppError
from app.core.redis import get_redis
from app.core.security import hash_token, sign_oauth_state
from app.db.uuid import generate_uuid7
from app.integrations.slack_client import SlackClient
from app.modules.auth.redis_keys import OAUTH_STATE_TTL_SECONDS, oauth_state_key
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.events import SLACK_DISPATCHABLE_EVENTS
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse
from app.modules.notification.channels.slack import deliver_workspace

_SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
# Scopes required by the Slack app: message posting + channel discovery + team info.
_SLACK_SCOPES = "chat:write,channels:read,team:read"

logger = logging.getLogger(__name__)


class SlackAdapter(Adapter):
    """OAuth-based Slack integration adapter.

    Implements the full Adapter contract for Slack:
      - connect   : OAuth CSRF state + Slack authorize redirect URL.
      - disconnect: Best-effort token revocation then credential clear.
      - config    : Exposes the channel_map from the JSONB config column.
      - update_config: Validates and persists per-event channel mappings.
      - notify    : Posts Block Kit messages for mapped deal events.

    Tokens are NEVER logged.
    """

    @property
    def kind(self) -> str:
        return "slack"

    @property
    def display(self) -> dict[str, Any]:
        return {
            "name": "Slack",
            "description": (
                "Connect Slack to receive real-time deal notifications "
                "directly in your team channels."
            ),
            "category": "messaging",
            "connectable": True,
            "degraded": False,
        }

    # ------------------------------------------------------------------
    # connect
    # ------------------------------------------------------------------

    async def connect(self, ctx: AdapterContext) -> ConnectResponse:
        """Build a Slack OAuth authorize URL and store a CSRF nonce in Redis.

        Raises AppError(422, E_NOT_AVAILABLE) when Slack credentials are absent
        from settings (i.e. ``settings.slack_enabled`` is False).

        The returned ``ConnectResponse.auth_url`` should be surfaced to the
        browser so the user can complete the OAuth flow.  Row status remains
        ``'disconnected'`` until the OAuth callback (T8) exchanges the code.
        """
        if not ctx.settings.slack_enabled:
            raise AppError(
                code="E_NOT_AVAILABLE",
                message=(
                    "Slack integration is not configured. "
                    "Contact your administrator to set up Slack credentials."
                ),
                status_code=422,
            )

        # Build a signed CSRF state token and store a nonce in Redis.
        # workspace_id and organization_id are embedded so the OAuth callback
        # (T8) can scope the row update without a separate auth token.
        state = sign_oauth_state(
            {
                "nonce": str(generate_uuid7()),
                "provider": "slack",
                "workspace_id": str(ctx.workspace_id),
                "organization_id": str(ctx.organization_id),
            },
            secret=ctx.settings.jwt_secret,
        )
        redis = get_redis()
        await redis.set(
            oauth_state_key(hash_token(state)),
            "1",
            ex=OAUTH_STATE_TTL_SECONDS,
        )

        params = urlencode(
            {
                "client_id": ctx.settings.slack_client_id,
                "scope": _SLACK_SCOPES,
                "redirect_uri": ctx.settings.slack_oauth_redirect_uri,
                "state": state,
            }
        )
        auth_url = f"{_SLACK_AUTHORIZE_URL}?{params}"
        return ConnectResponse(auth_url=auth_url, status="disconnected")

    # ------------------------------------------------------------------
    # disconnect
    # ------------------------------------------------------------------

    async def disconnect(self, ctx: AdapterContext) -> None:
        """Revoke the bot token and reset the row to disconnected.

        Step 1: Best-effort call to auth.revoke using the stored bot token.
                Errors are swallowed — revocation failure must never block
                the disconnect flow.
        Step 2: Clear ``access_token_encrypted``, ``refresh_token_encrypted``,
                ``scopes``, ``external_account_id``, ``external_account_name``
                and set ``status='disconnected'`` via the repository.

        The ``WorkspaceIntegration`` row is NOT soft-deleted here; that is a
        separate admin operation.  Tokens are NEVER logged.
        """
        row = ctx.row
        if row is None:
            # Service guarantees this is non-None; defensive guard.
            return

        # Step 1: best-effort revocation.
        if row.access_token_encrypted:
            try:
                bot_token = ctx.crypto.decrypt(row.access_token_encrypted)
                slack = SlackClient(
                    client_id=ctx.settings.slack_client_id,
                    client_secret=ctx.settings.slack_client_secret,
                )
                await slack.revoke(bot_token)
            except Exception:
                logger.warning(
                    "slack.disconnect: revocation failed for workspace=%s (swallowed)",
                    ctx.workspace_id,
                )

        # Step 2: clear credentials and reset status.
        await ctx.repository.update(
            row,
            access_token_encrypted=None,
            refresh_token_encrypted=None,
            scopes=None,
            external_account_id=None,
            external_account_name=None,
            status="disconnected",
        )

    # ------------------------------------------------------------------
    # config
    # ------------------------------------------------------------------

    async def config(self, ctx: AdapterContext) -> dict[str, Any]:
        """Return the current config dict from the stored row.

        Returns an empty dict when the integration is not yet installed
        (``ctx.row is None``), so the endpoint can respond gracefully without
        raising.
        """
        if ctx.row is None:
            return {}
        return dict(ctx.row.config) if ctx.row.config else {}

    # ------------------------------------------------------------------
    # update_config
    # ------------------------------------------------------------------

    async def update_config(
        self,
        ctx: AdapterContext,
        patch: ConfigPatchRequest,
    ) -> dict[str, Any]:
        """Merge a config patch into the stored JSONB config and persist it.

        For Slack the primary patch surface is ``patch.channel_map``, which
        maps event-kind strings to ``{channel_id, channel_name}`` dicts.
        Only event kinds listed in ``SLACK_DISPATCHABLE_EVENTS`` are accepted;
        unknown keys raise ``AppError(422, E_VALIDATION)``.

        ``patch.config`` is merged shallowly on top of the existing config
        before the channel_map merge so callers can update both in one call.
        """
        row = ctx.row
        if row is None:
            # Service raises 404 before this point; defensive guard.
            return {}

        current_config: dict[str, Any] = dict(row.config) if row.config else {}

        # Apply generic config key patches first.
        if patch.config:
            current_config.update(patch.config)

        # Apply channel_map patches with event-kind validation.
        if patch.channel_map is not None:
            invalid = set(patch.channel_map.keys()) - set(SLACK_DISPATCHABLE_EVENTS)
            if invalid:
                raise AppError(
                    code="E_VALIDATION",
                    message=(
                        f"Invalid channel_map event kinds: {sorted(invalid)!r}. "
                        f"Allowed: {SLACK_DISPATCHABLE_EVENTS!r}"
                    ),
                    status_code=422,
                )
            current_channel_map: dict[str, Any] = dict(
                current_config.get("channel_map", {})
            )
            current_channel_map.update(patch.channel_map)
            current_config["channel_map"] = current_channel_map

        await ctx.repository.update(row, config=current_config)
        return current_config

    # ------------------------------------------------------------------
    # notify
    # ------------------------------------------------------------------

    async def notify(
        self,
        ctx: AdapterContext,
        event_kind: str,
        payload: dict[str, Any],
    ) -> None:
        """Post a Block Kit deal notification to the mapped Slack channel.

        Looks up ``event_kind`` in ``ctx.row.config['channel_map']``.
        If no mapping exists this is a no-op.  Otherwise:
          1. Extracts the target ``channel_id`` from the mapping.
          2. Decrypts the stored bot token via ``ctx.crypto``.
          3. Delegates formatting + delivery to ``deliver_workspace``.

        All errors are caught and logged at WARNING — this method NEVER raises
        into the caller.  Tokens are NEVER logged.
        """
        row = ctx.row
        if row is None:
            return

        channel_map: dict[str, Any] = (row.config or {}).get("channel_map", {})
        channel_entry: Any = channel_map.get(event_kind)
        if not channel_entry:
            return

        # Resolve the channel_id from the mapping entry.
        channel_id: str = (
            str(channel_entry.get("channel_id", ""))
            if isinstance(channel_entry, dict)
            else str(channel_entry)
        )
        if not channel_id:
            return

        if not row.access_token_encrypted:
            logger.warning(
                "slack.notify: no access token stored; workspace=%s event_kind=%s",
                ctx.workspace_id,
                event_kind,
            )
            return

        try:
            bot_token = ctx.crypto.decrypt(row.access_token_encrypted)
            await deliver_workspace(
                bot_token=bot_token,
                channel_id=channel_id,
                event_kind=event_kind,
                payload=payload,
            )
        except Exception:
            logger.warning(
                "slack.notify: delivery failed; workspace=%s event_kind=%s channel=%s",
                ctx.workspace_id,
                event_kind,
                channel_id,
            )
