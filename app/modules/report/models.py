"""ORM model for the report module — EPIC-21."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Tenanted, Timestamped, UUIDPrimaryKey


class Report(Base, UUIDPrimaryKey, Tenanted, Timestamped, SoftDelete):
    """Saved report definition.

    Columns
    -------
    id              uuid7 PK (via UUIDPrimaryKey mixin — app-side generate_uuid7)
    organization_id org scope (via Tenanted mixin)
    workspace_id    workspace scope / RLS scope (via Tenanted mixin)
    owner_user_id   user who owns this report (FK users.id ON DELETE SET NULL)
    name            human-readable report name
    definition      JSONB report definition (filters, columns, sort, etc.)
    visibility      'private' | 'workspace'
    created_at      (via Timestamped mixin)
    updated_at      (via Timestamped mixin)
    deleted_at      soft-delete timestamp (via SoftDelete mixin)
    purged_at       purge timestamp (via SoftDelete mixin)
    """

    __tablename__ = "reports"
    __table_args__ = (
        CheckConstraint(
            "visibility IN ('private', 'workspace')",
            name="ck_reports_visibility",
        ),
        Index("ix_reports_ws_deleted", "workspace_id", "deleted_at"),
    )

    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="private",
        server_default="'private'",
    )
