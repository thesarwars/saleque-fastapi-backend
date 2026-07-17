from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import Timestamped, UUIDPrimaryKey


class Attachment(Base, UUIDPrimaryKey, Timestamped):
    """A stored file.  ``is_temporary=True`` until attached to a parent record."""

    __tablename__ = "attachments"
    __table_args__ = (
        Index("ix_attachments_ws_deleted", "workspace_id", "deleted_at"),
        Index("ix_attachments_tmp_created", "is_temporary", "created_at"),
        UniqueConstraint("storage_key", name="uq_attachments_storage_key"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    mime_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    storage_backend: Mapped[str] = mapped_column(
        Text, nullable=False, default="local", server_default="local"
    )
    source: Mapped[str] = mapped_column(
        Text, nullable=False, default="user_upload", server_default="user_upload"
    )
    is_temporary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    attached_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class AttachmentLink(Base, UUIDPrimaryKey):
    """Maps one attachment to a parent record (lead / account / deal / task /
    activity / mail_message — the last added by migration
    040_attachment_mail_message, STORY-080)."""

    __tablename__ = "attachment_links"
    __table_args__ = (
        CheckConstraint(
            "parent_kind IN ('lead', 'account', 'deal', 'task', 'activity', 'mail_message')",
            name="ck_attachment_links_parent_kind",
        ),
        Index(
            "ix_attachment_links_ws_parent",
            "workspace_id",
            "parent_kind",
            "parent_id",
        ),
        UniqueConstraint(
            "attachment_id",
            "parent_kind",
            "parent_id",
            "usage",
            name="uq_attachment_links_attach_parent_usage",
        ),
    )

    attachment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("attachments.id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_kind: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    usage: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="''")
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="now()",
    )
