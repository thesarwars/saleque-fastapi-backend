"""Adapter ABC and AdapterContext — EPIC-24, STORY-075.

Defines the contract every integration adapter must implement.

To add a new integration:
  1. Create ``adapters/<kind>.py`` with a concrete subclass of ``Adapter``.
  2. Add one entry to ``adapters/registry.py::ADAPTERS``.

No other files need to change.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.token_crypto import TokenCrypto
from app.modules.integration.models import WorkspaceIntegration
from app.modules.integration.repository import IntegrationRepository
from app.modules.integration.schemas import ConfigPatchRequest, ConnectResponse


@dataclass
class AdapterContext:
    """Runtime context passed to every adapter method.

    The service layer constructs this object once per request and passes it
    through to the adapter.  Adapters must not resolve sessions, crypto, or
    settings independently — they receive everything they need here.

    Attributes
    ----------
    session         : SQLAlchemy async session (same transaction as the request)
    workspace_id    : workspace scope for this operation
    organization_id : org scope for this operation
    repository      : pre-constructed IntegrationRepository bound to ``session``
    crypto          : Fernet TokenCrypto for encrypting/decrypting tokens at rest.
                      Adapters MUST use this for all token storage; NEVER log
                      decrypted values.
    row             : the live WorkspaceIntegration ORM row for this (workspace, kind)
                      pair; None when the integration has not been installed yet
                      (e.g. the first call to connect())
    settings        : app Settings instance; supplies provider client_id / secrets
                      and OAuth redirect URIs without hard-coding them in adapters
    user_id         : the acting user, when known; required for per-user
                      integrations (e.g. Google Calendar's live_status()) and
                      None for workspace-scoped-only call sites (e.g. the Slack
                      OAuth callback, background notify()).
    """

    session: AsyncSession
    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    repository: IntegrationRepository
    crypto: TokenCrypto
    row: WorkspaceIntegration | None
    settings: Settings
    user_id: uuid.UUID | None = None


class Adapter(ABC):
    """Abstract base for all integration adapters.

    Each concrete adapter handles exactly one third-party provider.  The
    ``kind`` property must match the value stored in
    ``WorkspaceIntegration.kind`` and the key used in the registry.

    All async methods receive an ``AdapterContext``.  Adapters are designed
    as stateless singletons: they hold no instance state; all mutable state
    lives in the ``WorkspaceIntegration`` row accessed via ``ctx.repository``.
    """

    @property
    @abstractmethod
    def kind(self) -> str:
        """Provider identifier matching WorkspaceIntegration.kind (e.g. 'slack').

        Must be one of: 'slack' | 'stripe' | 'google'.
        """

    @property
    @abstractmethod
    def display(self) -> dict[str, Any]:
        """Static metadata for the integration catalogue (no DB access).

        Must return a dict with the following keys:

        name           : str   — human-readable display name, e.g. 'Slack'
        description    : str   — one-line marketing copy
        category       : str   — UI grouping, e.g. 'communication' | 'payments'
                                 | 'productivity'
        connectable    : bool  — True when provider credentials are present in
                                 ``settings`` and the integration can be initiated
        degraded       : bool  — True when the provider's API is known to be
                                 degraded; callers surface a warning badge in the UI
        default_status : str   — (optional) status to show when no row exists;
                                 defaults to 'disconnected' if omitted.
                                 Use 'coming_soon' for integrations not yet live.

        This method is intentionally synchronous because it reads only from
        ``self`` and ``settings`` — never from the database.
        """

    @abstractmethod
    async def connect(self, ctx: AdapterContext) -> ConnectResponse:
        """Initiate or resume the connection / OAuth flow.

        OAuth-based adapters (Slack, Google):
          - Generate the provider's OAuth authorisation URL using
            ``ctx.settings.slack_client_id`` etc.
          - Return ``ConnectResponse(auth_url=<url>, status='disconnected')``
            — the row status is not changed until the OAuth callback completes.

        API-key adapters (Stripe):
          - Read the API key from ``ctx`` (injected by the endpoint layer),
            encrypt it via ``ctx.crypto.encrypt(key)``, store it in ``ctx.row``
            via ``ctx.repository.update(ctx.row, access_token_encrypted=...,
            status='connected')``, and return
            ``ConnectResponse(auth_url=None, status='connected')``.

        ``ctx.row`` is the existing WorkspaceIntegration row (created by the
        service before calling this method), so adapters always have a valid
        row to update when needed.
        """

    @abstractmethod
    async def disconnect(self, ctx: AdapterContext) -> None:
        """Revoke access and reset the stored row to 'disconnected'.

        Adapters should:
          1. Optionally call the provider's token-revocation API.
          2. Clear ``access_token_encrypted``, ``refresh_token_encrypted``,
             ``scopes``, ``external_account_id``, ``external_account_name``
             on ``ctx.row`` via ``ctx.repository.update()``.
          3. Set status to 'disconnected'.

        The WorkspaceIntegration row is NOT soft-deleted here; row lifecycle
        is managed by the service layer (``soft_delete`` is a separate operation
        available to admins — not part of a normal disconnect flow).

        ``ctx.row`` is guaranteed to be non-None when this method is called
        (the service raises 404 before calling disconnect when no row exists).
        """

    @abstractmethod
    async def config(self, ctx: AdapterContext) -> dict[str, Any]:
        """Return the current integration configuration as a plain dict.

        For Slack this returns the full config JSONB content including the
        ``channel_map`` key.  For other providers it returns whatever is
        stored in ``ctx.row.config``.

        When ``ctx.row`` is None (integration not installed), adapters should
        return an empty dict ``{}``.
        """

    @abstractmethod
    async def update_config(
        self,
        ctx: AdapterContext,
        patch: ConfigPatchRequest,
    ) -> dict[str, Any]:
        """Apply a partial config update and return the merged config dict.

        Adapters are responsible for:
          - Merging ``patch.config`` into ``ctx.row.config`` (shallow merge).
          - Merging ``patch.channel_map`` into ``ctx.row.config["channel_map"]``
            (Slack-specific; other adapters may ignore this field).
          - Validating channel_map keys against ``SLACK_DISPATCHABLE_EVENTS``
            (Slack adapter only).
          - Persisting the updated config via
            ``ctx.repository.update(ctx.row, config=new_config)``.
          - Returning the post-merge config dict.

        ``ctx.row`` is guaranteed to be non-None when this method is called
        (the service raises 404 before calling update_config when no row exists).
        """

    @abstractmethod
    async def notify(
        self,
        ctx: AdapterContext,
        event_kind: str,
        payload: dict[str, Any],
    ) -> None:
        """Dispatch an event notification through this integration.

        For Slack:
          - Look up the target channel for ``event_kind`` in
            ``ctx.row.config.get("channel_map", {})``.
          - If a channel is mapped, decrypt the access token via
            ``ctx.crypto.decrypt(ctx.row.access_token_encrypted)`` and post
            a formatted message via the Slack API.
          - If no channel is mapped, this is a no-op.

        For integrations that do not support event routing this method must be
        a no-op (just ``return``).

        Adapters MUST:
          - Never log decrypted tokens (log only the channel_id or event_kind).
          - Never raise for transient provider errors — catch, log at WARNING
            level, and return.

        ``ctx.row`` is guaranteed to be non-None when this method is called
        (the service skips notify when row is None or status != 'connected').
        """

    async def live_status(self, ctx: AdapterContext) -> str | None:
        """Optionally compute status from live external state (subscription,
        calendar connection). Return None to fall back to the stored row
        status / default_status. Default: no override.
        """
        return None
