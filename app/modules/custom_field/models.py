from __future__ import annotations

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.mixins import SoftDelete, Timestamped, UUIDPrimaryKey


class CustomField(Base, UUIDPrimaryKey, Timestamped, SoftDelete):
    __tablename__ = "custom_fields"
    __table_args__ = (
        Index("ix_custom_fields_ws", "workspace_id", "deleted_at"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    field_type: Mapped[str] = mapped_column(Text, nullable=False)
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    applies_to: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    options: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class CustomFieldValue(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "custom_field_values"
    __table_args__ = (
        UniqueConstraint(
            "custom_field_id", "record_kind", "record_id",
            name="uq_custom_field_values_unique",
        ),
        Index("ix_cfv_ws_record", "workspace_id", "record_kind", "record_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    custom_field_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("custom_fields.id", ondelete="CASCADE"),
        nullable=False,
    )
    record_kind: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    value: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    field: Mapped[CustomField] = relationship("CustomField", lazy="raise")
