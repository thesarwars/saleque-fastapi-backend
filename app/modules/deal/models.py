from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Timestamped, UUIDPrimaryKey


class Deal(Base, UUIDPrimaryKey, Timestamped, SoftDelete):
    __tablename__ = "deals"
    __table_args__ = (
        CheckConstraint(
            "win_probability IS NULL OR (win_probability >= 0 AND win_probability <= 100)",
            name="ck_deals_win_probability",
        ),
        Index("ix_deals_ws_deleted", "workspace_id", "deleted_at"),
        Index("ix_deals_ws_pipeline_stage", "workspace_id", "pipeline_id", "stage_id"),
        Index("ix_deals_ws_owner", "workspace_id", "owner_user_id"),
        Index("ix_deals_ws_close_date", "workspace_id", "close_date"),
        # NOTE: ix_deals_fts is a GIN expression index on
        # to_tsvector('english', name || ' ' || coalesce(contact_name, ''))
        # created in migration 011_epic06_deals. It is NOT declared here because
        # SQLAlchemy cannot represent expression-based GIN indexes in __table_args__
        # without an actual column to index — the migration is the sole source of truth.
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    linked_lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("leads.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    amount_cents: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    currency: Mapped[str] = mapped_column(
        Text, nullable=False, default="USD", server_default="USD"
    )
    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("pipelines.id", ondelete="RESTRICT"),
        nullable=False,
    )
    stage_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("pipeline_stages.id", ondelete="RESTRICT"),
        nullable=False,
    )
    priority: Mapped[str] = mapped_column(
        Text, nullable=False, default="Medium", server_default="Medium"
    )
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    contact_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    contact_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    close_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    closed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    close_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    win_probability: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    last_activity_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
