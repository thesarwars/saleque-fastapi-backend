"""ORM model for the integration module — EPIC-24."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Tenanted, Timestamped, UUIDPrimaryKey


class WorkspaceIntegration(Base, UUIDPrimaryKey, Tenanted, Timestamped, SoftDelete):
    """Tracks a third-party integration installed in a workspace.

    Columns
    -------
    id                      uuid7 PK (via UUIDPrimaryKey mixin)
    organization_id         org scope (via Tenanted mixin)
    workspace_id            workspace scope / RLS scope (via Tenanted mixin)
    installed_by            user who installed the integration
                            (FK users.id ON DELETE SET NULL, nullable)
    kind                    integration provider: 'slack' | 'stripe' | 'google'
    status                  connection state: 'connected' | 'disconnected' | 'error' | 'coming_soon'
    access_token_encrypted  Fernet ciphertext of the provider access token (nullable)
    refresh_token_encrypted Fernet ciphertext of the provider refresh token (nullable)
    scopes                  space-separated OAuth scopes granted (nullable)
    external_account_id     provider-side account/team identifier (nullable)
    external_account_name   human-readable provider account name (nullable)
    config                  JSONB bag: channel_map (event_kind -> {channel_id, channel_name}), etc.
    created_at              (via Timestamped mixin)
    updated_at              (via Timestamped mixin)
    deleted_at              soft-delete timestamp (via SoftDelete mixin)
    purged_at               purge timestamp (via SoftDelete mixin)
    """

    __tablename__ = "workspace_integrations"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('slack', 'stripe', 'google')",
            name="ck_workspace_integrations_kind",
        ),
        CheckConstraint(
            "status IN ('connected', 'disconnected', 'error', 'coming_soon')",
            name="ck_workspace_integrations_status",
        ),
        Index("ix_workspace_integrations_ws_kind", "workspace_id", "kind"),
        Index(
            "uq_workspace_integrations_ws_kind_active",
            "workspace_id",
            "kind",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    installed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="disconnected",
        server_default="'disconnected'",
    )
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_account_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_account_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'"),
    )
