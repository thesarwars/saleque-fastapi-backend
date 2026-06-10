from __future__ import annotations

import datetime
import uuid

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import SoftDelete, Timestamped, UUIDPrimaryKey


class Tag(Base, UUIDPrimaryKey, Timestamped, SoftDelete):
    __tablename__ = "tags"
    __table_args__ = (
        Index("ix_tags_ws", "workspace_id", "deleted_at"),
        Index(
            "ix_tags_ws_name_unique",
            "workspace_id",
            "name",
            unique=True,
            postgresql_where="deleted_at IS NULL",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    color: Mapped[str | None] = mapped_column(String(32), nullable=True)


class RecordTag(Base, UUIDPrimaryKey):
    __tablename__ = "record_tags"
    __table_args__ = (
        UniqueConstraint("tag_id", "record_kind", "record_id", name="uq_record_tags_unique"),
        Index("ix_record_tags_ws_record", "workspace_id", "record_kind", "record_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tags.id", ondelete="CASCADE"),
        nullable=False,
    )
    record_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
