"""Pydantic schemas for the integration module — EPIC-24, STORY-075.

All schemas use Pydantic v2 style (model_config dict, ConfigDict).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class IntegrationCard(BaseModel):
    """Per-integration status card returned in list and detail endpoints.

    Attributes
    ----------
    kind                 : provider identifier ('slack' | 'stripe' | 'google')
    display_name         : human-readable provider name
    description          : short marketing description
    category             : UI grouping (e.g. 'communication', 'payments', 'productivity')
    status               : current connection state ('connected' | 'disconnected' |
                           'error' | 'coming_soon')
    connectable          : True when provider credentials are configured in settings
                           and the user can initiate a connection
    degraded             : True when the provider API is known to be degraded/unreachable
    external_account_name: provider-side account or team name when connected; None otherwise
    """

    model_config = ConfigDict(from_attributes=True)

    kind: str
    display_name: str
    description: str
    category: str
    status: str
    connectable: bool
    degraded: bool
    external_account_name: str | None = None


class IntegrationListResponse(BaseModel):
    """Ordered list of IntegrationCard objects for all known providers."""

    items: list[IntegrationCard]


class ConnectResponse(BaseModel):
    """Result of an adapter.connect() or service.connect() call.

    ``auth_url`` is set for OAuth-based integrations (Slack, Google) — the
    caller should redirect the user to this URL to begin the OAuth flow.
    For API-key integrations (Stripe) ``auth_url`` is None and ``status``
    reflects the outcome directly (e.g. 'connected').
    """

    auth_url: str | None = None
    status: str


class ConfigResponse(BaseModel):
    """Integration configuration as seen by the API layer.

    ``config`` is the raw JSONB dict stored in the WorkspaceIntegration row.
    For Slack this includes the ``channel_map`` key.
    """

    kind: str
    config: dict[str, Any]


class ConfigPatchRequest(BaseModel):
    """Partial PATCH body for integration configuration.

    ``config`` is a generic JSON bag merged into the stored config.
    ``channel_map`` maps event-kind strings to Slack channel objects of the
    form ``{"channel_id": "C...", "channel_name": "#general"}``; when supplied
    it is merged into the stored config under the ``channel_map`` key by the
    Slack adapter.

    Use ``model_dump(exclude_unset=True)`` in callers so that omitted fields
    are distinguishable from explicitly set None values.
    """

    config: dict[str, Any] | None = None
    channel_map: dict[str, Any] | None = None
