"""IntegrationService — EPIC-24, STORY-075.

Orchestrates integration operations; delegates provider-specific logic to
concrete Adapter implementations.

Responsibilities
----------------
- Workspace-scoped repository access
- AdapterContext construction (session + crypto + row + settings)
- Adapter dispatch via the registry
- Business-rule guards (e.g. 404 when no row exists for disconnect/config)

Non-responsibilities (owned by adapters)
-----------------------------------------
- OAuth URL generation
- Token encryption / decryption  (crypto is in ctx; adapters call ctx.crypto)
- Provider API calls (notify, revoke, etc.)
- Row-level config merging
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.integrations.token_crypto import TokenCrypto, get_token_crypto
from app.modules.integration.adapters.base import Adapter, AdapterContext
from app.modules.integration.adapters.registry import ADAPTERS, get_adapter
from app.modules.integration.models import WorkspaceIntegration
from app.modules.integration.repository import IntegrationRepository
from app.modules.integration.schemas import (
    ConfigPatchRequest,
    ConfigResponse,
    ConnectResponse,
    IntegrationCard,
    IntegrationListResponse,
)


class IntegrationService:
    """Service layer for the integration module.

    Instantiated per-request by the dependency injection layer (T7/T8); the
    caller supplies the async session and optionally a pre-built Settings
    instance (defaults to the cached singleton from get_settings()).
    """

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._settings: Settings = settings or get_settings()
        self._repo = IntegrationRepository(session)
        self._crypto: TokenCrypto = get_token_crypto(self._settings.token_encryption_key)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_ctx(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        row: WorkspaceIntegration | None,
        user_id: uuid.UUID | None = None,
    ) -> AdapterContext:
        """Build an AdapterContext for the given workspace scope and row."""
        return AdapterContext(
            session=self._session,
            workspace_id=workspace_id,
            organization_id=organization_id,
            repository=self._repo,
            crypto=self._crypto,
            row=row,
            settings=self._settings,
            user_id=user_id,
        )

    @staticmethod
    async def _resolve_status(
        adapter: Adapter,
        ctx: AdapterContext,
        row: WorkspaceIntegration | None,
    ) -> str:
        """Resolve the card status for *adapter*, in precedence order:

          1. ``adapter.live_status(ctx)`` — live external state (subscription,
             calendar connection) when the adapter overrides it (Stripe, Google).
          2. Stored row status when a live row exists (Slack today).
          3. ``display["default_status"]`` when the adapter declares a custom
             default (e.g. 'coming_soon' for integrations not yet live).
          4. 'disconnected' otherwise.
        """
        live = await adapter.live_status(ctx)
        if live is not None:
            return live
        if row is not None:
            return row.status
        return adapter.display.get("default_status", "disconnected")

    @staticmethod
    def _card_from_adapter_and_row(
        adapter: Adapter,
        row: WorkspaceIntegration | None,
        status: str,
    ) -> IntegrationCard:
        """Build an IntegrationCard from adapter display data, the stored row,
        and an already-resolved ``status`` (see ``_resolve_status``).
        """
        disp = adapter.display

        return IntegrationCard(
            kind=adapter.kind,
            display_name=disp["name"],
            description=disp["description"],
            category=disp["category"],
            status=status,
            connectable=disp["connectable"],
            degraded=disp["degraded"],
            external_account_name=row.external_account_name if row else None,
        )

    # ------------------------------------------------------------------
    # List — merges adapter catalog with stored rows
    # ------------------------------------------------------------------

    async def list(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        user_id: uuid.UUID | None,
    ) -> IntegrationListResponse:
        """Return a card for every registered integration kind.

        Fetches stored rows once, then merges them with the adapter catalog.
        When ``ADAPTERS`` is empty (before T5/T6 register entries) an empty
        list is returned — this is the expected state during development.

        Each card's status reflects ``adapter.live_status(ctx)`` when the
        adapter overrides it (e.g. Stripe reads the org's subscription plan,
        Google reads *user_id*'s Calendar connection) — see
        ``_resolve_status``. ``organization_id``/``user_id`` are needed to
        build that context even though the previous (pre-live-status)
        implementation only needed the stored rows.

        Result order follows ADAPTERS insertion order (dict is ordered in
        Python 3.7+; T5/T6 control ordering by the order they register).
        """
        stored: dict[str, WorkspaceIntegration] = {
            row.kind: row
            for row in await self._repo.list_for_workspace(workspace_id)
        }

        cards: list[IntegrationCard] = []
        for kind, adapter in ADAPTERS.items():
            row = stored.get(kind)
            ctx = self._make_ctx(workspace_id, organization_id, row, user_id)
            status = await self._resolve_status(adapter, ctx, row)
            cards.append(self._card_from_adapter_and_row(adapter, row, status))

        return IntegrationListResponse(items=cards)

    # ------------------------------------------------------------------
    # Get single
    # ------------------------------------------------------------------

    async def get(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
        user_id: uuid.UUID | None = None,
    ) -> IntegrationCard:
        """Return the card for a single integration kind.

        Raises AppError(404) when *kind* is not a registered adapter.
        Does NOT raise when the integration is not yet installed (row is None)
        — it returns a card with status='disconnected' or adapter default
        (subject to ``adapter.live_status()`` override — see
        ``_resolve_status``).
        """
        adapter = get_adapter(kind)
        row = await self._repo.get_by_kind(workspace_id, kind)
        ctx = self._make_ctx(workspace_id, organization_id, row, user_id)
        status = await self._resolve_status(adapter, ctx, row)
        return self._card_from_adapter_and_row(adapter, row, status)

    # ------------------------------------------------------------------
    # Connect
    # ------------------------------------------------------------------

    async def connect(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
        installed_by: uuid.UUID | None = None,
    ) -> ConnectResponse:
        """Initiate the connection / OAuth flow for *kind*.

        Ensures a WorkspaceIntegration row exists (creates one if absent) then
        delegates to ``adapter.connect(ctx)``.  The adapter is responsible for
        generating the OAuth URL or storing the API key and updating the row.

        OAuth adapters (Slack, Google) return a non-None ``auth_url`` without
        changing the row status — the status is updated to 'connected' in the
        OAuth callback handler (T7/T8).
        """
        adapter = get_adapter(kind)
        row = await self._repo.get_by_kind(workspace_id, kind)
        if row is None:
            row = await self._repo.create(
                organization_id=organization_id,
                workspace_id=workspace_id,
                kind=kind,
                status="disconnected",
                installed_by=installed_by,
            )
        ctx = self._make_ctx(workspace_id, organization_id, row)
        return await adapter.connect(ctx)

    # ------------------------------------------------------------------
    # Disconnect
    # ------------------------------------------------------------------

    async def disconnect(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
    ) -> None:
        """Revoke access, clear credentials, and soft-delete the integration row.

        Raises AppError(404) when the integration has no live row (i.e. was
        never connected or has already been soft-deleted).

        Sequence
        --------
        1. Adapter clears token columns, revokes the provider token, and sets
           ``status='disconnected'`` on the row.
        2. Service soft-deletes the row (sets ``deleted_at``) so the partial
           unique index ``(workspace_id, kind) WHERE deleted_at IS NULL`` is
           freed for a fresh connect/reconnect.

        Reconnect path: ``connect()`` calls ``get_by_kind`` which filters
        ``deleted_at IS NULL`` → returns None after disconnect → creates a
        NEW row without violating the partial unique constraint.

        No code path ever hard-deletes the row (no-permanent-deletes rule).
        """
        adapter = get_adapter(kind)
        row = await self._repo.get_by_kind(workspace_id, kind)
        if row is None:
            raise AppError(
                code="E_INTEGRATION_NOT_CONNECTED",
                message=f"Integration {kind!r} is not connected in this workspace.",
                status_code=404,
            )
        ctx = self._make_ctx(workspace_id, organization_id, row)
        await adapter.disconnect(ctx)
        # Row lifecycle is managed here, not in the adapter.  Soft-delete frees
        # the partial unique index so a subsequent connect() can insert a fresh row.
        await self._repo.soft_delete(row)

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    async def get_config(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
    ) -> ConfigResponse:
        """Return the current integration configuration.

        When no row exists (integration not installed), delegates to the adapter
        which should return an empty dict rather than raising.
        """
        adapter = get_adapter(kind)
        row = await self._repo.get_by_kind(workspace_id, kind)
        ctx = self._make_ctx(workspace_id, organization_id, row)
        cfg = await adapter.config(ctx)
        return ConfigResponse(kind=kind, config=cfg)

    async def patch_config(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
        patch: ConfigPatchRequest,
    ) -> ConfigResponse:
        """Apply a partial config update and return the merged config.

        Raises AppError(404) when the integration has no live row — config
        cannot be patched before the integration is connected.
        """
        adapter = get_adapter(kind)
        row = await self._repo.get_by_kind(workspace_id, kind)
        if row is None:
            raise AppError(
                code="E_INTEGRATION_NOT_CONNECTED",
                message=f"Integration {kind!r} is not connected in this workspace.",
                status_code=404,
            )
        ctx = self._make_ctx(workspace_id, organization_id, row)
        cfg = await adapter.update_config(ctx, patch)
        return ConfigResponse(kind=kind, config=cfg)

    # ------------------------------------------------------------------
    # Complete Slack OAuth (T8 — OAuth callback handler)
    # ------------------------------------------------------------------

    async def complete_slack_oauth(
        self,
        *,
        code: str,
        state: str,
    ) -> str:
        """Verify the Slack OAuth callback, exchange the code, and persist tokens.

        Steps
        -----
        1. Verify the HMAC signature on ``state`` via ``verify_oauth_state``.
        2. Confirm the Redis nonce exists (CSRF guard) and delete it atomically.
        3. Extract ``workspace_id`` and ``organization_id`` from the state payload.
        4. Exchange the authorization ``code`` for a bot token via SlackClient.
        5. Encrypt the token and upsert the workspace_integrations row to
           ``status='connected'``.
        6. Return the frontend redirect URL for the browser.

        Tokens are NEVER logged.

        Raises
        ------
        AppError(400) : Invalid state signature, expired nonce, or Slack error.
        """
        from app.core.redis import get_redis
        from app.core.security import hash_token, verify_oauth_state
        from app.integrations.slack_client import SlackAPIError, SlackClient
        from app.modules.auth.redis_keys import oauth_state_key

        # Step 1: Verify HMAC signature.
        try:
            payload = verify_oauth_state(state, secret=self._settings.jwt_secret)
        except ValueError as exc:
            raise AppError(
                code="E_OAUTH_STATE_INVALID",
                message="Invalid OAuth state.",
                status_code=400,
            ) from exc

        # Step 2: Check and atomically delete the Redis nonce (CSRF guard).
        redis = get_redis()
        nonce_key = oauth_state_key(hash_token(state))
        deleted = await redis.delete(nonce_key)
        if not deleted:
            raise AppError(
                code="E_OAUTH_STATE_EXPIRED",
                message="OAuth state expired or already used.",
                status_code=400,
            )

        # Step 3: Extract scoped IDs from the signed payload.
        try:
            workspace_id = uuid.UUID(str(payload["workspace_id"]))
            organization_id = uuid.UUID(str(payload["organization_id"]))
        except (KeyError, ValueError) as exc:
            raise AppError(
                code="E_OAUTH_STATE_INVALID",
                message="OAuth state payload missing workspace context.",
                status_code=400,
            ) from exc

        # Step 4: Exchange the code for a bot token.
        if not self._settings.slack_enabled:
            raise AppError(
                code="E_NOT_AVAILABLE",
                message="Slack integration is not configured.",
                status_code=422,
            )
        slack = SlackClient(
            client_id=self._settings.slack_client_id,
            client_secret=self._settings.slack_client_secret,
        )
        try:
            token_response = await slack.exchange_code(
                code=code,
                redirect_uri=self._settings.slack_oauth_redirect_uri,
            )
        except SlackAPIError as exc:
            raise AppError(
                code="E_SLACK_OAUTH_FAILED",
                message="Slack OAuth code exchange failed.",
                status_code=400,
            ) from exc

        # Extract fields from the Slack response — never log the raw token.
        access_token: str = str(token_response.get("access_token", ""))
        team: Any = token_response.get("team", {})
        team_id: str = str(team.get("id", ""))
        team_name: str = str(team.get("name", ""))
        scopes: str = str(token_response.get("scope", ""))

        # Step 5: Encrypt token and upsert the row.
        access_token_encrypted = self._crypto.encrypt(access_token)
        row = await self._repo.get_by_kind(workspace_id, "slack")
        if row is None:
            await self._repo.create(
                organization_id=organization_id,
                workspace_id=workspace_id,
                kind="slack",
                status="connected",
                access_token_encrypted=access_token_encrypted,
                scopes=scopes,
                external_account_id=team_id,
                external_account_name=team_name,
            )
        else:
            await self._repo.update(
                row,
                status="connected",
                access_token_encrypted=access_token_encrypted,
                scopes=scopes,
                external_account_id=team_id,
                external_account_name=team_name,
            )

        # Step 6: Return the frontend redirect URL.
        return f"{self._settings.frontend_url}/settings/integrations?slack=connected"

    # ------------------------------------------------------------------
    # Notify (called by deal event handlers — T8 / async workers)
    # ------------------------------------------------------------------

    async def notify(
        self,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        kind: str,
        event_kind: str,
        payload: dict[str, Any],
    ) -> None:
        """Dispatch an event notification to a single integration if connected.

        Silently skips when:
          - *kind* is not a registered adapter (no AppError raised; this
            allows callers to fire-and-forget without guarding against unknown
            integration kinds).
          - The integration row does not exist in the workspace.
          - The stored row status is not 'connected'.

        Adapters must not raise for transient provider errors (they log and
        return).  The caller can therefore treat this as fire-and-forget.
        """
        try:
            adapter = get_adapter(kind)
        except AppError:
            # Unknown kind — silently skip rather than propagating.
            return

        row = await self._repo.get_by_kind(workspace_id, kind)
        if row is None or row.status != "connected":
            return

        ctx = self._make_ctx(workspace_id, organization_id, row)
        await adapter.notify(ctx, event_kind, payload)
